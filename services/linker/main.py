"""DEOS Linker Microservice (Stateful Transport & Hardware Layer).

Manages:
1. Physical / Virtual UART connection to LoRa module (Ebyte E220-900T22D / /dev/ttyUSB0)
2. LoRa L2 Wire Framing & Deframing:
   - [0xAA 0x55] [Flag: 1B] [Length: 1B] [Saf DEOS Frame / ACK Payload] [CRC16-CCITT: 2B LE]
3. Stop-and-Wait ARQ for outgoing Flag=0x01 (Reliable) packets:
   - Timeout (500-1000 ms, default 600 ms)
   - Max Retries (default 3)
   - Publishes status to `command/status` (SENT, ACKED, RETRYING, TIMEOUT)
4. Automatic Flag=0x02 (ACK) response for incoming Flag=0x01 packets from the vehicle.
5. Peeling (Deframing): Strips 0xAA 0x55, Flag, Length, and CRC16; publishes pure DEOS frame to `lora/rx/frame`.
"""

import glob
import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import paho.mqtt.client as mqtt
import serial
from serial.tools import list_ports

from deos_core import (
    LoraFlag,
    c_class_name,
    c_command_name,
    c_decode_frame,
    c_node_name,
    c_service_name,
    create_lora_ack,
    unwrap_lora_stream,
    wrap_lora_packet,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [linker] %(message)s",
)
logger = logging.getLogger("linker")

MQTT_BROKER = os.getenv("MQTT_BROKER", "mosquitto")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
SERIAL_PORT = os.getenv("SERIAL_PORT", "auto").strip()
BAUD_RATE = int(os.getenv("BAUD_RATE", "9600"))
ACK_TIMEOUT_MS = int(os.getenv("ACK_TIMEOUT_MS", "1200"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))
SERIAL_MOCK = os.getenv("SERIAL_MOCK", "false").lower() in ("true", "1", "yes")
MOCK_AUTO_ACK = os.getenv("MOCK_AUTO_ACK", "false").lower() in ("true", "1", "yes")

TTY_SCAN_PREFIXES = ("/dev/ttyUSB", "/dev/ttyACM", "/dev/ttyAMA", "/dev/rfcomm")
TTY_GLOB_PATTERNS = ("/dev/ttyUSB*", "/dev/ttyACM*", "/dev/ttyAMA*", "/dev/rfcomm*")


def is_valid_serial_port_path(port: Any) -> bool:
    """Validate that a user-supplied serial port path targets /dev/tty* or /dev/rfcomm* safely."""
    if not isinstance(port, str):
        return False
    if not port or ".." in port:
        return False
    if not (port.startswith("/dev/tty") or port.startswith("/dev/rfcomm")):
        return False
    return all(ch.isprintable() and not ch.isspace() for ch in port)


def scan_serial_ports() -> List[Dict[str, Any]]:
    """Scan available TTY serial ports (USB, ACM, AMA, RFCOMM, and real hardware UARTs)."""
    ports_by_device: Dict[str, Dict[str, Any]] = {}

    for p in list_ports.comports(include_links=False):
        device = getattr(p, "device", None)
        if not device:
            continue
        hwid = getattr(p, "hwid", None) or ""
        vid = getattr(p, "vid", None)
        pid = getattr(p, "pid", None)
        has_real_hwid = bool(hwid) and hwid.lower() != "n/a"
        if not (device.startswith(TTY_SCAN_PREFIXES) or has_real_hwid or vid is not None):
            continue

        ports_by_device[device] = {
            "device": device,
            "description": getattr(p, "description", None) or os.path.basename(device),
            "manufacturer": getattr(p, "manufacturer", None) or "",
            "product": getattr(p, "product", None) or "",
            "serial_number": getattr(p, "serial_number", None) or "",
            "hwid": hwid,
            "vid": f"0x{vid:04X}" if vid is not None else None,
            "pid": f"0x{pid:04X}" if pid is not None else None,
        }

    for pattern in TTY_GLOB_PATTERNS:
        for device in glob.glob(pattern):
            if device not in ports_by_device and os.path.exists(device):
                ports_by_device[device] = {
                    "device": device,
                    "description": os.path.basename(device),
                    "manufacturer": "",
                    "product": "",
                    "serial_number": "",
                    "hwid": "",
                    "vid": None,
                    "pid": None,
                }

    return [ports_by_device[dev] for dev in sorted(ports_by_device)]


def build_frame_info(deos_frame: bytes) -> Optional[Dict[str, Any]]:
    """Decode pure DEOS frame metadata and resolve official C symbolic names."""
    if len(deos_frame) < 9:
        return None

    try:
        decoded = c_decode_frame(deos_frame)
        return {
            "dest": f"0x{decoded.destination:02X}",
            "dest_name": decoded.destination_name,
            "src": f"0x{decoded.source:02X}",
            "src_name": decoded.source_name,
            "priority": decoded.priority,
            "version": f"0x{decoded.version:02X}",
            "message_class": decoded.message_class,
            "class_name": decoded.class_name,
            "service": f"0x{decoded.service:02X}",
            "service_name": decoded.service_name,
            "command": f"0x{decoded.command:02X}",
            "command_name": decoded.command_name,
            "sequence": decoded.sequence,
            "payload": " ".join(f"{b:02X}" for b in decoded.payload),
        }
    except ValueError:
        dest, src, prio, ver, msg_cls, srv, cmd, seq, plen = deos_frame[:9]
        payload_bytes = deos_frame[9 : 9 + plen] if len(deos_frame) >= 9 + plen else deos_frame[9:]
        return {
            "dest": f"0x{dest:02X}",
            "dest_name": c_node_name(dest),
            "src": f"0x{src:02X}",
            "src_name": c_node_name(src),
            "priority": prio,
            "version": f"0x{ver:02X}",
            "message_class": msg_cls,
            "class_name": c_class_name(msg_cls),
            "service": f"0x{srv:02X}",
            "service_name": c_service_name(srv),
            "command": f"0x{cmd:02X}",
            "command_name": c_command_name(srv, cmd),
            "sequence": seq,
            "payload": " ".join(f"{b:02X}" for b in payload_bytes),
        }


class PendingARQ:
    def __init__(self, crc: int, wire_packet: bytes, max_retries: int = MAX_RETRIES):
        self.crc = crc
        self.wire_packet = wire_packet
        self.attempts = 1
        self.max_retries = max_retries
        self.last_sent_time = time.monotonic()


class LinkerService:
    def __init__(self):
        self.mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="deos_linker")
        self.mqtt_client.on_connect = self.on_mqtt_connect
        self.mqtt_client.on_message = self.on_mqtt_message

        self.ser: Optional[serial.Serial] = None
        self.ser_lock = threading.Lock()
        self.config_lock = threading.Lock()
        self.reconnect_event = threading.Event()
        self.rx_buffer = bytearray()

        self.pending_arq: Dict[int, PendingARQ] = {}
        self.arq_lock = threading.Lock()

        self.running = True
        self.is_mock = SERIAL_MOCK
        self.is_connected = False
        self.last_port_missing_logged = False
        self._last_published_hw_state = None

        self.baud_rate: int = BAUD_RATE
        self.active_port: Optional[str] = None
        self.available_ports: List[Dict[str, Any]] = []
        if not SERIAL_PORT or SERIAL_PORT.lower() == "auto":
            self.selection_mode = "AUTO"
            self.target_port: Optional[str] = None
        else:
            self.selection_mode = "MANUAL"
            self.target_port = SERIAL_PORT
        self._port_change_requested = False
        self._last_hw_mode = "DISCONNECTED"
        self._last_hw_error: Optional[str] = None

    def refresh_available_ports(self) -> List[Dict[str, Any]]:
        """Scan host TTY nodes and update cached available_ports list."""
        ports = scan_serial_ports()
        with self.config_lock:
            self.available_ports = ports
        return ports

    def resolve_target_port(self, ports: List[Dict[str, Any]]) -> Tuple[Optional[str], str, Optional[str]]:
        """Determine which serial port should be opened based on current selection mode."""
        if self.is_mock:
            return None, "MOCK", None

        with self.config_lock:
            selection_mode = self.selection_mode
            target_port = self.target_port

        if selection_mode == "DISCONNECTED":
            return None, "DISCONNECTED", "Disconnected by user"

        if selection_mode == "MANUAL":
            port_devices = {p["device"] for p in ports}
            if target_port and (target_port in port_devices or os.path.exists(target_port)):
                return target_port, "CONNECTING", None
            return None, "DISCONNECTED", f"Selected device {target_port} not found"

        if selection_mode == "AUTO":
            if len(ports) == 0:
                return None, "DISCONNECTED", "No serial devices found"
            if len(ports) == 1:
                return ports[0]["device"], "CONNECTING", None
            return (
                None,
                "SELECT_PORT",
                f"Multiple serial ports detected ({len(ports)}) — please select a port",
            )

        return None, "DISCONNECTED", None

    def publish_hardware_status(
        self,
        connected: bool,
        mode: str = "HARDWARE",
        error: Optional[str] = None,
        force: bool = False,
    ):
        """Publish transceiver hardware health and discovered ports to `telemetry/hardware` on state change."""
        with self.config_lock:
            selection_mode = self.selection_mode
            target_port = self.target_port
            baud = self.baud_rate
            active_port = self.active_port
            ports_snapshot = list(self.available_ports)
            self._last_hw_mode = mode
            self._last_hw_error = error

        port = active_port if (connected and active_port) else target_port
        ports_signature = tuple((p["device"], p.get("description", "")) for p in ports_snapshot)
        state_key = (connected, port, baud, mode, selection_mode, target_port, error, ports_signature)
        if not force and self._last_published_hw_state == state_key:
            return
        self._last_published_hw_state = state_key
        self.is_connected = connected
        msg = {
            "connected": connected,
            "port": port,
            "baud": baud,
            "mode": mode,
            "selection_mode": selection_mode,
            "selected_port": target_port,
            "available_ports": ports_snapshot,
            "error": error,
            "timestamp": time.time(),
        }
        try:
            self.mqtt_client.publish("telemetry/hardware", json.dumps(msg), retain=True)
            logger.info(
                "Published hardware status: connected=%s, port=%s, mode=%s, selection=%s, ports=%d, error=%s",
                connected,
                port,
                mode,
                selection_mode,
                len(ports_snapshot),
                error,
            )
        except Exception as e:
            logger.warning("Failed publishing hardware status: %s", e)

    def on_mqtt_connect(self, client, userdata, flags, rc, properties=None):
        if rc == 0:
            logger.info("Connected to Mosquitto Broker at %s:%d", MQTT_BROKER, MQTT_PORT)
            client.subscribe("lora/tx/reliable")
            client.subscribe("lora/tx/unreliable")
            client.subscribe("hardware/control")
            logger.info("Subscribed to: lora/tx/reliable, lora/tx/unreliable, hardware/control")
            ports = self.refresh_available_ports()
            with self.ser_lock:
                is_open = (self.ser is not None and self.ser.is_open)
            if self.is_mock:
                mode, err = "MOCK", None
            elif is_open:
                mode, err = "HARDWARE", None
            else:
                _port, resolved_mode, err = self.resolve_target_port(ports)
                mode = "DISCONNECTED" if resolved_mode == "CONNECTING" else resolved_mode
            self.publish_hardware_status(
                connected=is_open or self.is_mock,
                mode=mode,
                error=err,
                force=True,
            )
        else:
            logger.error("Failed to connect to broker, return code %d", rc)

    def handle_hardware_control(self, raw_payload: bytes):
        """Handle runtime serial port scan/select/auto/disconnect commands from `hardware/control`."""
        try:
            cmd = json.loads(raw_payload.decode("utf-8"))
        except Exception as e:
            logger.warning("Invalid JSON on hardware/control: %s", e)
            return

        if not isinstance(cmd, dict):
            logger.warning("Ignoring non-dict payload on hardware/control")
            return

        action = str(cmd.get("action", "")).strip().lower()

        new_baud: Optional[int] = None
        if "baud" in cmd and cmd["baud"] is not None:
            raw_baud = cmd["baud"]
            if isinstance(raw_baud, bool):
                logger.warning("Invalid baud rate on hardware/control: %r", raw_baud)
                return
            try:
                baud_val = int(raw_baud)
            except (TypeError, ValueError):
                logger.warning("Invalid baud rate on hardware/control: %r", raw_baud)
                return
            if baud_val < 300 or baud_val > 4000000:
                logger.warning("Out-of-range baud rate on hardware/control: %d", baud_val)
                return
            new_baud = baud_val

        if action == "scan":
            ports = self.refresh_available_ports()
            with self.ser_lock:
                is_open = (self.ser is not None and self.ser.is_open)
            if self.is_mock:
                mode, err = "MOCK", None
            elif is_open:
                mode, err = "HARDWARE", None
            else:
                _port, resolved_mode, err = self.resolve_target_port(ports)
                mode = "DISCONNECTED" if resolved_mode == "CONNECTING" else resolved_mode
            self.publish_hardware_status(
                connected=is_open or self.is_mock,
                mode=mode,
                error=err,
                force=True,
            )
            return

        if action == "select":
            port = cmd.get("port")
            if not is_valid_serial_port_path(port):
                logger.warning("Rejected invalid serial port path on hardware/control: %r", port)
                return
            with self.config_lock:
                self.selection_mode = "MANUAL"
                self.target_port = port
                if new_baud is not None:
                    self.baud_rate = new_baud
                self._port_change_requested = True
                self.last_port_missing_logged = False
                self._last_hw_error = None
            logger.info("Hardware control: select port=%s baud=%s", port, new_baud or self.baud_rate)
            self.reconnect_event.set()
            return

        if action == "auto":
            with self.config_lock:
                self.selection_mode = "AUTO"
                self.target_port = None
                if new_baud is not None:
                    self.baud_rate = new_baud
                self._port_change_requested = True
                self.last_port_missing_logged = False
                self._last_hw_error = None
            logger.info("Hardware control: switched to AUTO port discovery")
            self.reconnect_event.set()
            return

        if action == "disconnect":
            with self.config_lock:
                self.selection_mode = "DISCONNECTED"
                self.target_port = None
                self._port_change_requested = True
                self.last_port_missing_logged = False
                self._last_hw_error = "Disconnected by user"
            logger.info("Hardware control: disconnected serial transceiver by user request")
            self.reconnect_event.set()
            return

        logger.warning("Unknown hardware/control action: %r", action)

    def on_mqtt_message(self, client, userdata, msg):
        topic = msg.topic
        if topic == "hardware/control":
            self.handle_hardware_control(msg.payload)
            return

        deos_frame = msg.payload

        if not deos_frame:
            return

        is_reliable = topic.endswith("reliable")
        flag = LoraFlag.ACK_REQ if is_reliable else LoraFlag.NONE

        wire_packet = wrap_lora_packet(flag, deos_frame)
        packet_crc = int.from_bytes(wire_packet[-2:], byteorder="little")

        # Guard: Check if physical hardware is ready or explicit mock mode is active
        if not (self.ser and self.ser.is_open) and not self.is_mock:
            port_label = self.active_port or self.target_port or SERIAL_PORT
            logger.error("TX DROPPED: Serial port %s is disconnected! Packet CRC=0x%04X", port_label, packet_crc)
            self.mqtt_client.publish(
                "command/status",
                json.dumps({
                    "status": "ERROR_NO_HARDWARE",
                    "crc": f"0x{packet_crc:04X}",
                    "error": f"LoRa USB transceiver ({port_label}) is disconnected! Please connect or select a device.",
                }),
            )
            return

        frame_info = build_frame_info(deos_frame)
        sym_summary = ""
        if frame_info:
            sym_summary = (
                f" | {frame_info['src_name']}({frame_info['src']}) -> "
                f"{frame_info['dest_name']}({frame_info['dest']}) "
                f"Class={frame_info['class_name']}({frame_info['message_class']}) "
                f"Svc={frame_info['service_name']}({frame_info['service']}) "
                f"Cmd={frame_info['command_name']}({frame_info['command']}) "
                f"Seq={frame_info['sequence']}"
            )

        logger.info(
            "TX [%s]: Flag=0x%02X Len=%d CRC=0x%04X (Total wire=%d bytes)%s",
            "RELIABLE" if is_reliable else "UNRELIABLE",
            flag,
            len(deos_frame),
            packet_crc,
            len(wire_packet),
            sym_summary,
        )

        if is_reliable:
            with self.arq_lock:
                self.pending_arq[packet_crc] = PendingARQ(packet_crc, wire_packet, MAX_RETRIES)

        self.write_to_serial(wire_packet)

        # Report TX status to command/status
        status_msg = {
            "status": "SENT_AWAITING_ACK" if is_reliable else "SENT_NO_ACK_REQUIRED",
            "crc": f"0x{packet_crc:04X}",
            "flag": flag,
            "attempt": 1 if is_reliable else None,
            "length": len(deos_frame),
            "wire_hex": " ".join(f"{b:02X}" for b in wire_packet),
            "deos_hex": " ".join(f"{b:02X}" for b in deos_frame),
            "frame_info": frame_info,
        }
        self.mqtt_client.publish("command/status", json.dumps(status_msg))

    def write_to_serial(self, data: bytes):
        """Write raw bytes to UART port or mock buffer."""
        with self.ser_lock:
            if self.ser and self.ser.is_open:
                try:
                    self.ser.write(data)
                    self.ser.flush()
                    logger.info("UART TX (%d bytes): %s", len(data), data.hex())
                    return
                except Exception as e:
                    logger.error("Failed writing to serial: %s", e)
            elif self.is_mock:
                logger.info("[MOCK SERIAL] Wrote %d bytes: %s", len(data), data.hex())
                if MOCK_AUTO_ACK and len(data) >= 6 and data[2] == LoraFlag.ACK_REQ:
                    packet_crc = int.from_bytes(data[-2:], "little")
                    threading.Timer(0.1, self._simulate_mock_ack, args=[packet_crc]).start()
            else:
                logger.warning("Serial port is not open; dropped %d bytes", len(data))

    def _simulate_mock_ack(self, packet_crc: int):
        logger.info("[MOCK SERIAL] Simulating vehicle ACK response for CRC=0x%04X...", packet_crc)
        ack_wire = create_lora_ack(packet_crc)
        packets = unwrap_lora_stream(bytearray(ack_wire))
        for flag, length, payload_bytes, rx_crc in packets:
            self.handle_incoming_packet(flag, length, payload_bytes, rx_crc)

    def handle_incoming_packet(self, flag: int, length: int, payload_bytes: bytes, rx_crc: int):
        """Process verified incoming packet from LoRa UART."""
        # 1. Received an ACK from vehicle (Flag=0x02, Length=2)
        if flag == LoraFlag.IS_ACK and length == 2:
            acked_crc = int.from_bytes(payload_bytes[:2], byteorder="little")
            logger.info("RX IS_ACK received! Acknowledged CRC=0x%04X", acked_crc)

            with self.arq_lock:
                if acked_crc in self.pending_arq:
                    del self.pending_arq[acked_crc]
                    logger.info("ARQ for CRC=0x%04X confirmed and timer stopped.", acked_crc)
                    self.mqtt_client.publish(
                        "command/status",
                        json.dumps({
                            "status": "ACKED",
                            "crc": f"0x{acked_crc:04X}",
                        }),
                    )
                else:
                    logger.debug("Received ACK for unknown/expired CRC 0x%04X", acked_crc)

        # 2. Received a Data Packet from vehicle (Flag=0x00 or Flag=0x01)
        else:
            # If the vehicle requests an ACK (Flag=0x01), immediately reply with Flag=0x02 ACK
            if flag == LoraFlag.ACK_REQ:
                logger.info("Vehicle requested ACK for CRC=0x%04X. Sending automatic ACK...", rx_crc)
                ack_packet = create_lora_ack(rx_crc)
                self.write_to_serial(ack_packet)

            # Strip L2 Envelope: payload_bytes is the pure DEOS Universal Frame!
            rx_info = build_frame_info(payload_bytes)
            rx_summary = ""
            if rx_info:
                rx_summary = (
                    f" | {rx_info['src_name']}({rx_info['src']}) -> "
                    f"{rx_info['dest_name']}({rx_info['dest']}) "
                    f"Class={rx_info['class_name']} Svc={rx_info['service_name']} "
                    f"Cmd={rx_info['command_name']} Seq={rx_info['sequence']}"
                )
            logger.info(
                "Deframed pure DEOS frame (%d bytes)%s, publishing to lora/rx/frame",
                len(payload_bytes),
                rx_summary,
            )
            self.mqtt_client.publish("lora/rx/frame", payload_bytes)

    def arq_watchdog_loop(self):
        """Background thread checking for ARQ retransmissions, timeouts, and periodic hardware status heartbeat."""
        timeout_sec = ACK_TIMEOUT_MS / 1000.0
        last_hw_heartbeat = 0.0

        while self.running:
            now = time.monotonic()

            # Periodic hardware health heartbeat & port hotplug scan (every 2.0s)
            if now - last_hw_heartbeat >= 2.0:
                last_hw_heartbeat = now
                ports = self.refresh_available_ports()
                with self.ser_lock:
                    is_open = (self.ser is not None and self.ser.is_open)
                if self.is_mock:
                    mode, err = "MOCK", None
                elif is_open:
                    mode, err = "HARDWARE", None
                else:
                    _port, resolved_mode, err = self.resolve_target_port(ports)
                    if resolved_mode == "CONNECTING":
                        mode = self._last_hw_mode or "DISCONNECTED"
                        err = self._last_hw_error
                    else:
                        mode = resolved_mode
                self.publish_hardware_status(
                    connected=is_open or self.is_mock,
                    mode=mode,
                    error=err,
                )

            to_retry = []
            to_timeout = []

            with self.arq_lock:
                for crc, arq in list(self.pending_arq.items()):
                    if now - arq.last_sent_time >= timeout_sec:
                        if arq.attempts < arq.max_retries:
                            arq.attempts += 1
                            arq.last_sent_time = now
                            to_retry.append((crc, arq.wire_packet, arq.attempts))
                        else:
                            to_timeout.append(crc)
                            del self.pending_arq[crc]

            for crc, packet, attempt in to_retry:
                logger.warning(
                    "ARQ Timeout for CRC=0x%04X. Retrying attempt %d/%d...",
                    crc,
                    attempt,
                    MAX_RETRIES,
                )
                self.write_to_serial(packet)
                self.mqtt_client.publish(
                    "command/status",
                    json.dumps({
                        "status": "RETRYING",
                        "crc": f"0x{crc:04X}",
                        "attempt": attempt,
                    }),
                )

            for crc in to_timeout:
                logger.error("ARQ Max retries exhausted for CRC=0x%04X. TIMEOUT!", crc)
                self.mqtt_client.publish(
                    "command/status",
                    json.dumps({
                        "status": "TIMEOUT",
                        "crc": f"0x{crc:04X}",
                        "retries_exhausted": True,
                    }),
                )

            time.sleep(0.05)

    def _close_serial_locked(self):
        """Close active serial port cleanly; caller must NOT hold self.ser_lock."""
        with self.ser_lock:
            if self.ser:
                try:
                    self.ser.close()
                except Exception:
                    pass
                self.ser = None
            self.active_port = None
            self.rx_buffer.clear()

    def serial_rx_loop(self):
        """Background thread scanning ports, managing UART connection, and unwrapping LoRa frames."""
        backoff = 1.0

        while self.running:
            with self.config_lock:
                change_requested = self._port_change_requested
                if change_requested:
                    self._port_change_requested = False

            if change_requested:
                self._close_serial_locked()
                backoff = 1.0

            if not self.ser or not self.ser.is_open:
                ports = self.refresh_available_ports()
                port_to_open, status_mode, err_msg = self.resolve_target_port(ports)

                if status_mode == "MOCK":
                    self.is_mock = True
                    self.publish_hardware_status(connected=True, mode="MOCK")
                    self.reconnect_event.wait(1.0)
                    self.reconnect_event.clear()
                    continue

                if port_to_open is None:
                    if not self.last_port_missing_logged:
                        logger.warning(
                            "Serial port waiting (%s): %s",
                            status_mode,
                            err_msg or "No port selected",
                        )
                        self.last_port_missing_logged = True
                    self.is_mock = False
                    self.publish_hardware_status(
                        connected=False,
                        mode=status_mode,
                        error=err_msg,
                    )
                    self.reconnect_event.wait(backoff)
                    self.reconnect_event.clear()
                    backoff = min(backoff * 1.5, 5.0)
                    continue

                with self.config_lock:
                    current_baud = self.baud_rate

                try:
                    logger.info("Opening serial port %s at %d baud...", port_to_open, current_baud)
                    ser_conn = serial.Serial(
                        port=port_to_open,
                        baudrate=current_baud,
                        timeout=0.1,
                    )
                    with self.ser_lock:
                        self.ser = ser_conn
                        self.active_port = port_to_open
                    self.is_mock = False
                    self.last_port_missing_logged = False
                    backoff = 1.0
                    logger.info("Successfully opened %s", port_to_open)
                    self.publish_hardware_status(connected=True, mode="HARDWARE")
                except Exception as e:
                    logger.warning("Failed opening serial port %s (%s). Retrying in %.1fs...", port_to_open, e, backoff)
                    self.active_port = None
                    self.publish_hardware_status(connected=False, mode="ERROR", error=str(e))
                    self.reconnect_event.wait(backoff)
                    self.reconnect_event.clear()
                    backoff = min(backoff * 1.5, 5.0)
                    continue

            with self.config_lock:
                if self._port_change_requested:
                    continue

            # Read available bytes from serial
            try:
                incoming = self.ser.read(self.ser.in_waiting or 1)
                if incoming:
                    logger.info("UART RX (%d bytes): %s", len(incoming), incoming.hex())
                    self.rx_buffer.extend(incoming)
                    packets = unwrap_lora_stream(self.rx_buffer)
                    for flag, length, payload_bytes, rx_crc in packets:
                        self.handle_incoming_packet(flag, length, payload_bytes, rx_crc)
            except Exception as e:
                logger.error("Error reading from serial port: %s", e)
                self._close_serial_locked()
                self.refresh_available_ports()
                self.publish_hardware_status(connected=False, mode="DISCONNECTED", error=str(e))
                self.reconnect_event.wait(1.0)
                self.reconnect_event.clear()

    def run(self):
        # Connect to MQTT
        while True:
            try:
                logger.info("Connecting to broker %s:%d...", MQTT_BROKER, MQTT_PORT)
                self.mqtt_client.connect(MQTT_BROKER, MQTT_PORT, keepalive=60)
                break
            except Exception as e:
                logger.warning("Broker not ready (%s), retrying in 2 seconds...", e)
                time.sleep(2)

        self.mqtt_client.loop_start()

        # Start RX and ARQ background threads
        rx_thread = threading.Thread(target=self.serial_rx_loop, daemon=True)
        arq_thread = threading.Thread(target=self.arq_watchdog_loop, daemon=True)
        rx_thread.start()
        arq_thread.start()

        logger.info("Linker service running.")
        try:
            while self.running:
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("Stopping linker service...")
            self.running = False


def main():
    service = LinkerService()
    service.run()


if __name__ == "__main__":
    main()

