"""DEOS Ground Station Web UI Backend (FastAPI + WebSocket + MQTT Bridge).

Connects to Mosquitto, bridges `telemetry/#` and `command/status` to WebSocket clients,
and exposes REST endpoints for issuing commands and fetching registry definitions.
"""

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, Set

import paho.mqtt.client as mqtt
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from deos_core import (
    NodeId,
    ServiceId,
    SystemCommand,
    TractionCommand,
    SteeringCommand,
    BrakeCommand,
    BmsCommand,
    CalibrationCommand,
    DiagnosticCommand,
    SensorsCommand,
    LightingCommand,
    ConfigCommand,
    PARAMETERS,
    COMMON_FAULTS,
    NODE_FAULTS,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [web-ui] %(message)s",
)
logger = logging.getLogger("web-ui")

MQTT_BROKER = os.getenv("MQTT_BROKER", "mosquitto")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))

connected_websockets: Set[WebSocket] = set()
event_loop: asyncio.AbstractEventLoop = None
mqtt_client: mqtt.Client = None
last_hardware_status: Optional[Dict[str, Any]] = None
node_presence: Dict[int, Dict[str, Any]] = {}


def _build_nodes_snapshot() -> List[Dict[str, Any]]:
    """Return cached node presence entries with server-relative age_ms."""
    now_ms = int(time.time() * 1000)
    snapshot: List[Dict[str, Any]] = []
    for entry in node_presence.values():
        snapshot.append({
            "node_id": entry["node_id"],
            "state_name": entry.get("state_name"),
            "age_ms": max(0, now_ms - entry["last_seen_ms"]),
        })
    return snapshot


def on_mqtt_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        logger.info("Web UI connected to MQTT broker at %s:%d", MQTT_BROKER, MQTT_PORT)
        client.subscribe("telemetry/#")
        client.subscribe("command/status")
        client.subscribe("bus/trace")
        logger.info("Subscribed to telemetry/#, command/status, bus/trace")
    else:
        logger.error("Failed to connect to broker, rc=%d", rc)


def on_mqtt_message(client, userdata, msg):
    global event_loop, last_hardware_status
    topic = msg.topic
    try:
        payload = json.loads(msg.payload.decode("utf-8"))
    except Exception:
        payload = {"raw": msg.payload.hex()}

    if topic == "telemetry/hardware":
        last_hardware_status = payload
    elif (
        topic.startswith("telemetry/")
        and isinstance(payload, dict)
        and isinstance(payload.get("source"), int)
        and not isinstance(payload.get("source"), bool)
    ):
        src = payload["source"]
        entry = node_presence.setdefault(src, {"node_id": src, "state_name": None, "last_seen_ms": 0})
        entry["last_seen_ms"] = int(time.time() * 1000)
        if topic == "telemetry/system" and payload.get("type") in ("heartbeat", "state_response"):
            if payload.get("state_name"):
                entry["state_name"] = payload["state_name"]

    event = {
        "topic": topic,
        "data": payload,
    }

    if event_loop and event_loop.is_running() and connected_websockets:
        message_str = json.dumps(event)
        for ws in list(connected_websockets):
            asyncio.run_coroutine_threadsafe(ws.send_text(message_str), event_loop)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global event_loop, mqtt_client
    event_loop = asyncio.get_running_loop()

    mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="deos_web_ui")
    mqtt_client.on_connect = on_mqtt_connect
    mqtt_client.on_message = on_mqtt_message

    try:
        mqtt_client.connect(MQTT_BROKER, MQTT_PORT, keepalive=60)
        mqtt_client.loop_start()
    except Exception as e:
        logger.warning("Could not connect immediately to MQTT: %s", e)

    yield

    if mqtt_client:
        mqtt_client.loop_stop()
        mqtt_client.disconnect()


app = FastAPI(title="DEOS Ground Station", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def disable_static_cache(request: Request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

STATIC_DIR = os.getenv("STATIC_DIR", os.path.join(os.path.dirname(__file__), "static"))

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def root():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    connected_websockets.add(websocket)
    logger.info("WebSocket client connected (%d active)", len(connected_websockets))

    # Send cached hardware status immediately on connection
    if last_hardware_status:
        try:
            await websocket.send_text(json.dumps({
                "topic": "telemetry/hardware",
                "data": last_hardware_status
            }))
        except Exception:
            pass

    if node_presence:
        try:
            await websocket.send_text(json.dumps({
                "topic": "system/nodes_snapshot",
                "data": _build_nodes_snapshot(),
            }))
        except Exception:
            pass

    try:
        while True:
            # Keepalive / listen for possible incoming ping
            await websocket.receive_text()
    except WebSocketDisconnect:
        connected_websockets.remove(websocket)
        logger.info("WebSocket client disconnected (%d active)", len(connected_websockets))


def _default_hardware_status() -> Dict[str, Any]:
    return {
        "connected": False,
        "port": None,
        "baud": 115200,
        "mode": "UNKNOWN",
        "selection_mode": "AUTO",
        "selected_port": None,
        "available_ports": [],
    }


def _is_valid_port_path(port: Any) -> bool:
    if not isinstance(port, str) or not port or ".." in port:
        return False
    if not (port.startswith("/dev/tty") or port.startswith("/dev/rfcomm")):
        return False
    return all(ch.isprintable() and not ch.isspace() for ch in port)


@app.get("/api/hardware/status")
async def get_hardware_status():
    """Return latest cached hardware status."""
    return last_hardware_status or _default_hardware_status()


@app.get("/api/hardware/ports")
async def get_hardware_ports():
    """Return discovered serial ports along with current connection and selection state."""
    status = last_hardware_status or _default_hardware_status()
    return {
        "connected": status.get("connected", False),
        "port": status.get("port"),
        "baud": status.get("baud", 115200),
        "mode": status.get("mode", "UNKNOWN"),
        "selection_mode": status.get("selection_mode", "AUTO"),
        "selected_port": status.get("selected_port"),
        "error": status.get("error"),
        "available_ports": status.get("available_ports", []),
    }


@app.post("/api/hardware/ports/scan")
async def scan_hardware_ports():
    """Trigger an immediate serial port rescan on the linker service."""
    if not mqtt_client:
        raise HTTPException(status_code=503, detail="MQTT client not ready")
    try:
        mqtt_client.publish("hardware/control", json.dumps({"action": "scan"}))
        return {"status": "SUCCESS", "message": "Serial port scan requested"}
    except Exception as e:
        logger.error("Failed requesting serial port scan: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/hardware/select")
async def select_hardware_port(req: Dict[str, Any]):
    """Select a specific serial port, switch to AUTO discovery, or disconnect."""
    if not mqtt_client:
        raise HTTPException(status_code=503, detail="MQTT client not ready")

    raw_port = req.get("port")
    raw_action = req.get("action")
    if raw_action is None:
        action = "auto" if str(raw_port or "").strip().lower() == "auto" else "select"
    else:
        action = str(raw_action).strip().lower()

    if action not in ("select", "auto", "disconnect"):
        raise HTTPException(status_code=400, detail="Invalid action; expected 'select', 'auto', or 'disconnect'")

    payload: Dict[str, Any] = {"action": action}

    if action == "select":
        if not _is_valid_port_path(raw_port):
            raise HTTPException(
                status_code=400,
                detail="Invalid serial port path; expected /dev/tty* or /dev/rfcomm*",
            )
        payload["port"] = raw_port

    if "baud" in req and req["baud"] is not None:
        raw_baud = req["baud"]
        if isinstance(raw_baud, bool):
            raise HTTPException(status_code=400, detail="Invalid baud rate")
        try:
            baud_val = int(raw_baud)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid baud rate")
        if baud_val < 300 or baud_val > 4000000:
            raise HTTPException(status_code=400, detail="Baud rate out of range (300..4000000)")
        payload["baud"] = baud_val

    try:
        mqtt_client.publish("hardware/control", json.dumps(payload))
        logger.info("Published to hardware/control: %s", payload)
        return {"status": "SUCCESS", "control": payload}
    except Exception as e:
        logger.error("Failed publishing hardware control: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/nodes/status")
async def get_nodes_status():
    """Return latest cached node presence and state snapshot."""
    return {"nodes": _build_nodes_snapshot()}


@app.post("/api/command")
async def send_command(cmd: Dict[str, Any]):
    """Publish command request to MQTT topic `command/request`."""
    if not mqtt_client:
        raise HTTPException(status_code=503, detail="MQTT client not ready")

    try:
        payload = json.dumps(cmd)
        mqtt_client.publish("command/request", payload)
        logger.info("Published to command/request: %s", payload)
        return {"status": "SUCCESS", "message": "Command submitted to encoder"}
    except Exception as e:
        logger.error("Failed to publish command: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/registry")
async def get_registry():
    """Return dictionary of available parameters, faults, nodes, and services."""
    nodes = [{"id": n.value, "name": n.name} for n in NodeId]
    services = [{"id": s.value, "name": s.name} for s in ServiceId]

    parameters_list = []
    for (srv, pid), p in PARAMETERS.items():
        parameters_list.append({
            "service_id": srv,
            "param_id": pid,
            "param_id_hex": f"0x{pid:04X}",
            "name": p.name,
            "data_type": p.data_type,
            "scale": p.scale,
            "unit": p.unit,
            "description": p.description,
            "default_val": p.default_val,
            "min_val": p.min_val,
            "max_val": p.max_val,
        })

    faults_list = []
    for fid, f in COMMON_FAULTS.items():
        faults_list.append({
            "node_id": None,
            "fault_id": fid,
            "fault_code": f"0x{fid:04X}",
            "name": f.name,
            "description": f.description,
            "severity": f.default_severity.value,
        })
    for (nid, fid), f in NODE_FAULTS.items():
        faults_list.append({
            "node_id": nid,
            "fault_id": fid,
            "fault_code": f"0x{fid:04X}",
            "name": f.name,
            "description": f.description,
            "severity": f.default_severity.value,
        })

    commands_map = {
        "SYSTEM": [{"id": c.value, "name": c.name} for c in SystemCommand],
        "TRACTION": [{"id": c.value, "name": c.name} for c in TractionCommand if c != TractionCommand.SET_GEAR],
        "STEERING": [{"id": c.value, "name": c.name} for c in SteeringCommand],
        "BRAKE": [{"id": c.value, "name": c.name} for c in BrakeCommand],
        "BMS": [{"id": c.value, "name": c.name} for c in BmsCommand],
        "CALIBRATION": [{"id": c.value, "name": c.name} for c in CalibrationCommand],
        "DIAGNOSTIC": [{"id": c.value, "name": c.name} for c in DiagnosticCommand],
        "SENSORS": [{"id": c.value, "name": c.name} for c in SensorsCommand],
        "LIGHTING": [{"id": c.value, "name": c.name} for c in LightingCommand],
        "CONFIG": [{"id": c.value, "name": c.name} for c in ConfigCommand],
    }

    return {
        "nodes": nodes,
        "services": services,
        "parameters": parameters_list,
        "faults": faults_list,
        "commands": commands_map,
    }
