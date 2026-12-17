"""DEOS Decoder Microservice (C-Engine & Packed Structs).

Consumes media-independent Pure Universal DEOS Transport Frame from `lora/rx/frame`
(L2 envelope and CRC16 having been verified and stripped by Linker).
Decodes frame headers via the C `deos_frame_decode` engine (`UniversalDeosFrame.decode`),
unpacks payloads via `deos_types.h` C structs (`payloads.py`), scales engineering values,
assembles list streams (BMS Cell Voltages/Temperatures/Balancing, Fault Lists), and publishes
JSON payloads to service-specific MQTT telemetry topics (including `telemetry/sensors` IMU).
"""

import json
import logging
import os
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional

import paho.mqtt.client as mqtt

from deos_core import (
    BmsBalancingPayload,
    BmsCellVoltagePayload,
    BmsCommand,
    BmsStatusPayload,
    BmsTemperaturePayload,
    BrakeCommand,
    BrakeStatusPayload,
    CalibrationCommand,
    ConfigCommand,
    DiagnosticCommand,
    DiagnosticFaultPayload,
    END_OF_FAULT_LIST,
    END_OF_LIST,
    FaultSeverity,
    FaultState,
    HardwareType,
    HeartbeatPayload,
    LightState,
    LightingCommand,
    LightingStatusPayload,
    MessageClass,
    Mode,
    NodeId,
    NodeInfoPayload,
    PingPongPayload,
    ResultCode,
    SensorImuPayload,
    SensorsCommand,
    ServiceId,
    State,
    SteeringCommand,
    SteeringStatusPayload,
    SubscribeReqPayload,
    SubscribeRespPayload,
    SystemCommand,
    SystemModePayload,
    SystemStatePayload,
    TractionCommand,
    TractionStatusPayload,
    UniversalDeosFrame,
    UnsubscribeReqPayload,
    c_fault_severity_name,
    get_fault_info,
    get_parameter_info,
    to_physical,
    unpack_parameter_payload,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [decoder] %(message)s",
)
logger = logging.getLogger("decoder")

MQTT_BROKER = os.getenv("MQTT_BROKER", "mosquitto")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
FRAME_LAYOUT = os.getenv("DEOS_FRAME_LAYOUT", "UNIVERSAL_9B")

TELEMETRY_ALLOWED_DESTINATIONS = (NodeId.GROUND_CONTROL, NodeId.GLOBAL_BROADCAST)
OUTGOING_MESSAGE_CLASSES = (MessageClass.REQUEST, MessageClass.COMMAND, MessageClass.CONFIG)

# List streaming accumulators per node (only mutated for telemetry-eligible GCS frames):
cell_voltages_acc: Dict[int, Dict[int, float]] = defaultdict(dict)
temperatures_acc: Dict[int, Dict[int, float]] = defaultdict(dict)
balancing_acc: Dict[int, Dict[int, bool]] = defaultdict(dict)
faults_acc: Dict[int, List[Dict[str, Any]]] = defaultdict(list)


def is_telemetry_eligible(frame: UniversalDeosFrame) -> bool:
    """Return True iff the decoded frame is an incoming GCS/broadcast telemetry or response."""
    return (
        frame.destination in TELEMETRY_ALLOWED_DESTINATIONS
        and frame.message_class not in OUTGOING_MESSAGE_CLASSES
    )


def _result_name(code: int) -> str:
    return ResultCode(code).name if code in ResultCode._value2member_map_ else "UNKNOWN"


def enrich_frame_metadata(event: Dict[str, Any], frame: UniversalDeosFrame) -> Dict[str, Any]:
    """Attach canonical frame addressing and classification metadata to a decoded event."""
    event.update({
        "source": int(frame.source),
        "source_name": frame.source_name,
        "destination": int(frame.destination),
        "destination_name": frame.destination_name,
        "message_class": int(frame.message_class),
        "class_name": frame.class_name,
        "service": int(frame.service),
        "service_name": frame.service_name,
        "command": int(frame.command),
        "command_name": frame.command_name,
        "sequence": int(frame.sequence),
    })
    return event


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        logger.info("Connected to Mosquitto Broker at %s:%d", MQTT_BROKER, MQTT_PORT)
        client.subscribe("lora/rx/frame")
        logger.info("Subscribed to topic: lora/rx/frame")
    else:
        logger.error("Failed to connect to broker, return code %d", rc)


def decode_system(frame: UniversalDeosFrame) -> Dict[str, Any]:
    cmd = frame.command
    payload = frame.payload
    msg_cls = frame.message_class
    is_outgoing = msg_cls in OUTGOING_MESSAGE_CLASSES

    if cmd == SystemCommand.HEARTBEAT:
        state = HeartbeatPayload.from_bytes(payload).current_state if len(payload) >= 1 else 0xFF
        state_name = State(state).name if state in State._value2member_map_ else "UNKNOWN"
        return enrich_frame_metadata({
            "type": "heartbeat",
            "state": state,
            "state_name": state_name,
        }, frame)

    elif cmd == SystemCommand.PING:
        res: Dict[str, Any] = {"type": "ping"}
        if len(payload) >= 4:
            res["ping_id"] = PingPongPayload.from_bytes(payload).ping_id
        return enrich_frame_metadata(res, frame)

    elif cmd == SystemCommand.PONG:
        ping_id = PingPongPayload.from_bytes(payload).ping_id if len(payload) >= 4 else 0
        return enrich_frame_metadata({
            "type": "pong",
            "ping_id": ping_id,
        }, frame)

    elif cmd == SystemCommand.GET_NODE_INFO:
        if is_outgoing:
            return enrich_frame_metadata({"type": "node_info_request"}, frame)
        if len(payload) >= NodeInfoPayload.byte_size():
            ni = NodeInfoPayload.from_bytes(payload)
            hw_type_name = (
                HardwareType(ni.hw_type).name
                if ni.hw_type in HardwareType._value2member_map_
                else "UNKNOWN"
            )
            services_list = [s.name for s in ServiceId if ni.supported_services & (1 << s.value)]

            return enrich_frame_metadata({
                "type": "node_info",
                "result_code": ni.result_code,
                "result_name": _result_name(ni.result_code),
                "node_id": ni.node_id,
                "hw_type": ni.hw_type,
                "hw_type_name": hw_type_name,
                "proto_version": f"0x{ni.proto_version:02X}",
                "fw_version": f"{ni.fw_version_major}.{ni.fw_version_minor}.{ni.fw_version_patch}",
                "git_hash": f"{ni.git_hash:08x}",
                "supported_services_mask": f"0x{ni.supported_services:08X}",
                "supported_services": services_list,
                "uptime_s": ni.uptime_s,
            }, frame)
        elif len(payload) >= 1:
            return enrich_frame_metadata({
                "type": "node_info_response",
                "result_code": payload[0],
                "result_name": _result_name(payload[0]),
            }, frame)

    elif cmd == SystemCommand.SUBSCRIBE:
        if is_outgoing:
            if len(payload) >= SubscribeReqPayload.byte_size():
                req = SubscribeReqPayload.from_bytes(payload)
                return enrich_frame_metadata({
                    "type": "subscribe_request",
                    "target_service": req.target_service,
                    "target_command": req.target_command,
                    "interval_ms": req.interval_ms,
                    "lease_ttl_s": req.lease_ttl_s,
                }, frame)
            return enrich_frame_metadata({"type": "subscribe_request", "raw": payload.hex()}, frame)
        if len(payload) >= SubscribeRespPayload.byte_size():
            sub = SubscribeRespPayload.from_bytes(payload)
            return enrich_frame_metadata({
                "type": "subscribe_response",
                "result_code": sub.result_code,
                "result_name": _result_name(sub.result_code),
                "target_service": sub.target_service,
                "target_command": sub.target_command,
                "actual_interval_ms": sub.actual_interval_ms,
            }, frame)
        elif len(payload) >= 1:
            return enrich_frame_metadata({
                "type": "subscribe_response",
                "result_code": payload[0],
                "result_name": _result_name(payload[0]),
            }, frame)

    elif cmd == SystemCommand.UNSUBSCRIBE:
        if is_outgoing:
            if len(payload) >= UnsubscribeReqPayload.byte_size():
                req = UnsubscribeReqPayload.from_bytes(payload)
                return enrich_frame_metadata({
                    "type": "unsubscribe_request",
                    "target_service": req.target_service,
                    "target_command": req.target_command,
                }, frame)
            return enrich_frame_metadata({"type": "unsubscribe_request", "raw": payload.hex()}, frame)
        if len(payload) >= 1:
            res = payload[0]
            return enrich_frame_metadata({
                "type": "unsubscribe_response",
                "result_code": res,
                "result_name": _result_name(res),
            }, frame)

    elif cmd == SystemCommand.GET_STATE:
        if is_outgoing:
            return enrich_frame_metadata({"type": "state_request"}, frame)
        if len(payload) >= 1:
            state = SystemStatePayload.from_bytes(payload).state
            return enrich_frame_metadata({
                "type": "state_response",
                "state": state,
                "state_name": State(state).name if state in State._value2member_map_ else "UNKNOWN",
            }, frame)

    elif cmd == SystemCommand.SET_STATE:
        if is_outgoing:
            set_req: Dict[str, Any] = {"type": "set_state_command"}
            if len(payload) >= 1:
                st = SystemStatePayload.from_bytes(payload).state
                set_req["target_state"] = st
                set_req["target_state_name"] = State(st).name if st in State._value2member_map_ else "UNKNOWN"
            return enrich_frame_metadata(set_req, frame)
        if len(payload) >= 1:
            state = SystemStatePayload.from_bytes(payload).state
            return enrich_frame_metadata({
                "type": "state_response",
                "state": state,
                "state_name": State(state).name if state in State._value2member_map_ else "UNKNOWN",
            }, frame)

    elif cmd == SystemCommand.GET_MODE:
        if is_outgoing:
            return enrich_frame_metadata({"type": "mode_request"}, frame)
        if len(payload) >= 1:
            mode = SystemModePayload.from_bytes(payload).mode
            return enrich_frame_metadata({
                "type": "mode_response",
                "mode": mode,
                "mode_name": Mode(mode).name if mode in Mode._value2member_map_ else "UNKNOWN",
            }, frame)

    elif cmd == SystemCommand.SET_MODE:
        if is_outgoing:
            mode_req: Dict[str, Any] = {"type": "set_mode_command"}
            if len(payload) >= 1:
                m = SystemModePayload.from_bytes(payload).mode
                mode_req["target_mode"] = m
                mode_req["target_mode_name"] = Mode(m).name if m in Mode._value2member_map_ else "UNKNOWN"
            return enrich_frame_metadata(mode_req, frame)
        if len(payload) >= 1:
            mode = SystemModePayload.from_bytes(payload).mode
            return enrich_frame_metadata({
                "type": "mode_response",
                "mode": mode,
                "mode_name": Mode(mode).name if mode in Mode._value2member_map_ else "UNKNOWN",
            }, frame)

    elif cmd == SystemCommand.RESET_NODE:
        if msg_cls == MessageClass.RESPONSE and len(payload) >= 1:
            return enrich_frame_metadata({
                "type": "reset_node_response",
                "result_code": payload[0],
                "result_name": _result_name(payload[0]),
            }, frame)
        if msg_cls in (MessageClass.COMMAND, MessageClass.SAFETY):
            rst_req: Dict[str, Any] = {"type": "reset_node_command"}
            if len(payload) >= 1:
                rst_req["subcommand"] = payload[0]
            return enrich_frame_metadata(rst_req, frame)

    return enrich_frame_metadata({"type": "system_generic", "raw": payload.hex()}, frame)


def decode_traction(frame: UniversalDeosFrame) -> Dict[str, Any]:
    cmd = frame.command
    payload = frame.payload

    if frame.message_class in OUTGOING_MESSAGE_CLASSES:
        ev_type = "traction_request" if frame.message_class == MessageClass.REQUEST else "traction_command"
        return enrich_frame_metadata({"type": ev_type, "raw": payload.hex()}, frame)

    if cmd == TractionCommand.STATUS and len(payload) >= 8:
        padded = payload if len(payload) >= TractionStatusPayload.byte_size() else payload.ljust(TractionStatusPayload.byte_size(), b"\x00")
        s = TractionStatusPayload.from_bytes(padded)
        slip = s.wheel_slip_state if len(payload) >= 10 else None

        return enrich_frame_metadata({
            "type": "status",
            "speed_mps": to_physical(s.current_speed, 0.01, decimals=2),
            "motor_current_a": to_physical(s.motor_current, 0.1, decimals=1),
            "inverter_temp_c": to_physical(s.inverter_temp, 0.1, decimals=1),
            "motor_temp_c": to_physical(s.motor_temp, 0.1, decimals=1),
            "wheel_slip": slip,
        }, frame)

    return enrich_frame_metadata({"type": "traction_generic", "raw": payload.hex()}, frame)


def decode_steering(frame: UniversalDeosFrame) -> Dict[str, Any]:
    cmd = frame.command
    payload = frame.payload

    if frame.message_class in OUTGOING_MESSAGE_CLASSES:
        ev_type = "steering_request" if frame.message_class == MessageClass.REQUEST else "steering_command"
        return enrich_frame_metadata({"type": ev_type, "raw": payload.hex()}, frame)

    if cmd == SteeringCommand.STATUS and len(payload) >= SteeringStatusPayload.byte_size():
        s = SteeringStatusPayload.from_bytes(payload)
        return enrich_frame_metadata({
            "type": "status",
            "angle_deg": to_physical(s.current_angle, 0.01, decimals=2),
            "motor_current_a": to_physical(s.motor_current, 0.1, decimals=1),
            "motor_temp_c": to_physical(s.motor_temp, 0.1, decimals=1),
            "chassis_yaw_rate_deg_s": to_physical(s.chassis_yaw_rate, 0.01, decimals=2),
            "is_tracking": bool(s.is_tracking_target),
        }, frame)

    return enrich_frame_metadata({"type": "steering_generic", "raw": payload.hex()}, frame)


def decode_brake(frame: UniversalDeosFrame) -> Dict[str, Any]:
    cmd = frame.command
    payload = frame.payload

    if frame.message_class in OUTGOING_MESSAGE_CLASSES:
        ev_type = "brake_request" if frame.message_class == MessageClass.REQUEST else "brake_command"
        return enrich_frame_metadata({"type": ev_type, "raw": payload.hex()}, frame)

    if cmd == BrakeCommand.STATUS and len(payload) >= BrakeStatusPayload.byte_size():
        s = BrakeStatusPayload.from_bytes(payload)
        return enrich_frame_metadata({
            "type": "status",
            "position_mm": to_physical(s.current_position, 0.01, decimals=2),
            "actuator_force_n": to_physical(s.actuator_force, 1.0, decimals=1),
            "motor_current_a": to_physical(s.motor_current, 0.1, decimals=1),
            "chassis_long_accel_mps2": to_physical(s.chassis_longitudinal_accel, 0.01, decimals=2),
            "brake_system_active": bool(s.brake_system_active),
            "park_brake_state": s.park_brake_state,
        }, frame)

    return enrich_frame_metadata({"type": "brake_generic", "raw": payload.hex()}, frame)


def decode_bms(frame: UniversalDeosFrame) -> List[Dict[str, Any]]:
    """Decode BMS frames using packed C structs, isolating GCS list accumulators."""
    cmd = frame.command
    payload = frame.payload
    src = frame.source
    events: List[Dict[str, Any]] = []

    if frame.message_class in OUTGOING_MESSAGE_CLASSES:
        return [enrich_frame_metadata({"type": "bms_request", "raw": payload.hex()}, frame)]

    accumulate = is_telemetry_eligible(frame)

    # 1. BMS STATUS (16 Bytes)
    if cmd == BmsCommand.STATUS and len(payload) >= BmsStatusPayload.byte_size():
        s = BmsStatusPayload.from_bytes(payload)
        events.append(enrich_frame_metadata({
            "type": "status",
            "pack_voltage_v": to_physical(s.pack_voltage, 0.01, decimals=2),
            "pack_current_a": to_physical(s.pack_current, 0.1, decimals=1),
            "soc_pct": to_physical(s.state_of_charge, 0.01, decimals=2),
            "bms_temp_c": to_physical(s.bms_temperature, 0.1, decimals=1),
            "min_cell_voltage_v": to_physical(s.minimum_cell_voltage, 0.001, decimals=3),
            "max_cell_voltage_v": to_physical(s.maximum_cell_voltage, 0.001, decimals=3),
            "nominal_pack_voltage_v": to_physical(s.nominal_pack_voltage, 0.01, decimals=2),
            "cell_count": s.cell_count,
            "temp_sensor_count": s.temperature_sensor_count,
        }, frame))

    # 2. Cell Voltage (3 Bytes) List Streaming (Index=0 -> END_OF_LIST)
    elif cmd == BmsCommand.CELL_VOLTAGE and len(payload) >= BmsCellVoltagePayload.byte_size():
        cell = BmsCellVoltagePayload.from_bytes(payload)
        if cell.cell_index != END_OF_LIST:
            v_phys = to_physical(cell.cell_voltage, 0.001, decimals=3)
            if accumulate:
                cell_voltages_acc[src][cell.cell_index] = v_phys
            events.append(enrich_frame_metadata({
                "type": "cell_voltage_item",
                "cell_index": cell.cell_index,
                "voltage_v": v_phys,
            }, frame))
        elif accumulate:
            all_cells = [
                {"index": idx, "voltage_v": val}
                for idx, val in sorted(cell_voltages_acc[src].items())
            ]
            events.append(enrich_frame_metadata({
                "type": "cell_voltages_complete",
                "total_cells": len(all_cells),
                "cells": all_cells,
            }, frame))
            cell_voltages_acc[src].clear()
        else:
            events.append(enrich_frame_metadata({"type": "cell_voltages_end"}, frame))

    # 3. Temperature (3 Bytes) List Streaming (Index=0 -> END_OF_LIST)
    elif cmd == BmsCommand.TEMPERATURE and len(payload) >= BmsTemperaturePayload.byte_size():
        temp = BmsTemperaturePayload.from_bytes(payload)
        if temp.sensor_index != END_OF_LIST:
            t_phys = to_physical(temp.temperature, 0.1, decimals=1)
            if accumulate:
                temperatures_acc[src][temp.sensor_index] = t_phys
            events.append(enrich_frame_metadata({
                "type": "temperature_item",
                "sensor_index": temp.sensor_index,
                "temperature_c": t_phys,
            }, frame))
        elif accumulate:
            all_temps = [
                {"index": idx, "temperature_c": val}
                for idx, val in sorted(temperatures_acc[src].items())
            ]
            events.append(enrich_frame_metadata({
                "type": "temperatures_complete",
                "total_sensors": len(all_temps),
                "sensors": all_temps,
            }, frame))
            temperatures_acc[src].clear()
        else:
            events.append(enrich_frame_metadata({"type": "temperatures_end"}, frame))

    # 4. Balancing (2 Bytes) List Streaming (Index=0 -> END_OF_LIST)
    elif cmd == BmsCommand.BALANCING and len(payload) >= BmsBalancingPayload.byte_size():
        bal = BmsBalancingPayload.from_bytes(payload)
        if bal.cell_index != END_OF_LIST:
            if accumulate:
                balancing_acc[src][bal.cell_index] = bool(bal.balancing_state)
            events.append(enrich_frame_metadata({
                "type": "balancing_item",
                "cell_index": bal.cell_index,
                "balancing": bool(bal.balancing_state),
            }, frame))
        elif accumulate:
            all_balancing = [
                {"index": idx, "balancing": val}
                for idx, val in sorted(balancing_acc[src].items())
            ]
            events.append(enrich_frame_metadata({
                "type": "balancing_complete",
                "total_cells": len(all_balancing),
                "cells": all_balancing,
            }, frame))
            balancing_acc[src].clear()
        else:
            events.append(enrich_frame_metadata({"type": "balancing_end"}, frame))

    if not events:
        events.append(enrich_frame_metadata({"type": "bms_generic", "raw": payload.hex()}, frame))

    return events


def decode_diagnostic(frame: UniversalDeosFrame) -> List[Dict[str, Any]]:
    """Decode DIAGNOSTIC frames (`GET_FAULTS` list streaming with `0x0000 END_OF_FAULT_LIST`)."""
    cmd = frame.command
    payload = frame.payload
    src = frame.source
    events: List[Dict[str, Any]] = []
    is_outgoing = frame.message_class in OUTGOING_MESSAGE_CLASSES
    accumulate = is_telemetry_eligible(frame)

    if cmd == DiagnosticCommand.GET_FAULTS:
        if is_outgoing:
            events.append(enrich_frame_metadata({"type": "get_faults_request"}, frame))
        elif len(payload) >= DiagnosticFaultPayload.byte_size():
            flt = DiagnosticFaultPayload.from_bytes(payload)
            if flt.fault_id != END_OF_FAULT_LIST:
                info = get_fault_info(src, flt.fault_id)
                sev_name = c_fault_severity_name(flt.severity)
                state_name = FaultState(flt.state).name if flt.state in FaultState._value2member_map_ else "UNKNOWN"
                record = {
                    "fault_id": flt.fault_id,
                    "fault_code": f"0x{flt.fault_id:04X}",
                    "name": info.name,
                    "description": info.description,
                    "severity": flt.severity,
                    "severity_name": sev_name,
                    "state": flt.state,
                    "state_name": state_name,
                    "occurrence_count": flt.occurrence_count,
                    "last_occurrence_ms": flt.last_occurrence_time,
                }
                if accumulate:
                    faults_acc[src].append(record)
                events.append(enrich_frame_metadata({
                    "type": "fault_item",
                    "fault": record,
                }, frame))
            elif accumulate:
                all_faults = list(faults_acc[src])
                events.append(enrich_frame_metadata({
                    "type": "faults_complete",
                    "total_faults": len(all_faults),
                    "faults": all_faults,
                }, frame))
                faults_acc[src].clear()
            else:
                events.append(enrich_frame_metadata({"type": "faults_end"}, frame))

    elif cmd == DiagnosticCommand.CLEAR_FAULTS:
        if is_outgoing:
            events.append(enrich_frame_metadata({"type": "clear_faults_command"}, frame))
        elif len(payload) >= 1:
            res = payload[0]
            events.append(enrich_frame_metadata({
                "type": "clear_faults_response",
                "result_code": res,
                "result_name": _result_name(res),
            }, frame))

    if not events:
        events.append(enrich_frame_metadata({"type": "diagnostic_generic", "raw": payload.hex()}, frame))

    return events


def decode_sensors(frame: UniversalDeosFrame) -> Dict[str, Any]:
    """Decode SENSORS service (0x07) 9-axis IMU telemetry (`deos_sensor_imu_payload`)."""
    cmd = frame.command
    payload = frame.payload

    if frame.message_class in OUTGOING_MESSAGE_CLASSES:
        ev_type = "sensors_request" if frame.message_class == MessageClass.REQUEST else "sensors_command"
        return enrich_frame_metadata({"type": ev_type, "raw": payload.hex()}, frame)

    if cmd == SensorsCommand.IMU_DATA and len(payload) >= SensorImuPayload.byte_size():
        imu = SensorImuPayload.from_bytes(payload)
        return enrich_frame_metadata({
            "type": "imu",
            "accel_mps2": {
                "x": to_physical(imu.accel_x, 0.01, decimals=2),
                "y": to_physical(imu.accel_y, 0.01, decimals=2),
                "z": to_physical(imu.accel_z, 0.01, decimals=2),
            },
            "gyro_deg_s": {
                "x": to_physical(imu.gyro_x, 0.01, decimals=2),
                "y": to_physical(imu.gyro_y, 0.01, decimals=2),
                "z": to_physical(imu.gyro_z, 0.01, decimals=2),
            },
            "mag_ut": {
                "x": to_physical(imu.mag_x, 1.0, decimals=1),
                "y": to_physical(imu.mag_y, 1.0, decimals=1),
                "z": to_physical(imu.mag_z, 1.0, decimals=1),
            },
        }, frame)

    return enrich_frame_metadata({"type": "sensors_generic", "raw": payload.hex()}, frame)


def decode_calibration(frame: UniversalDeosFrame) -> Dict[str, Any]:
    """Decode CALIBRATION service (0x05) commands and responses."""
    cmd = frame.command
    payload = frame.payload

    if frame.message_class in OUTGOING_MESSAGE_CLASSES:
        return enrich_frame_metadata({
            "type": "calibration_command",
            "raw": payload.hex(),
        }, frame)

    if frame.message_class == MessageClass.RESPONSE and len(payload) >= 1:
        res = payload[0]
        return enrich_frame_metadata({
            "type": "calibration_response",
            "result_code": res,
            "result_name": _result_name(res),
            "raw": payload.hex(),
        }, frame)

    return enrich_frame_metadata({"type": "calibration_generic", "raw": payload.hex()}, frame)


def decode_lighting(frame: UniversalDeosFrame) -> Dict[str, Any]:
    cmd = frame.command
    payload = frame.payload

    if frame.message_class in OUTGOING_MESSAGE_CLASSES:
        ev_type = "lighting_request" if frame.message_class == MessageClass.REQUEST else "lighting_command"
        return enrich_frame_metadata({"type": ev_type, "raw": payload.hex()}, frame)

    if cmd == LightingCommand.STATUS and len(payload) >= LightingStatusPayload.byte_size():
        ls = LightingStatusPayload.from_bytes(payload)
        return enrich_frame_metadata({
            "type": "status",
            "headlight": ls.headlight_state,
            "headlight_name": LightState(ls.headlight_state).name if ls.headlight_state in LightState._value2member_map_ else "UNKNOWN",
            "brake_light": ls.brake_light_state,
            "brake_light_name": LightState(ls.brake_light_state).name if ls.brake_light_state in LightState._value2member_map_ else "UNKNOWN",
            "turn_left": ls.turn_left_state,
            "turn_left_name": LightState(ls.turn_left_state).name if ls.turn_left_state in LightState._value2member_map_ else "UNKNOWN",
            "turn_right": ls.turn_right_state,
            "turn_right_name": LightState(ls.turn_right_state).name if ls.turn_right_state in LightState._value2member_map_ else "UNKNOWN",
            "hazard": ls.hazard_state,
            "hazard_name": LightState(ls.hazard_state).name if ls.hazard_state in LightState._value2member_map_ else "UNKNOWN",
            "fault_flags": f"0x{ls.fault_flags:02X}",
        }, frame)

    return enrich_frame_metadata({"type": "lighting_generic", "raw": payload.hex()}, frame)


def decode_config(frame: UniversalDeosFrame) -> Dict[str, Any]:
    cmd = frame.command
    payload = frame.payload
    is_outgoing = frame.message_class in OUTGOING_MESSAGE_CLASSES

    if cmd == ConfigCommand.GET_PARAMETER:
        if is_outgoing:
            if len(payload) >= 2:
                param_id, _ = unpack_parameter_payload(payload[:2], "uint16")
                param_info = get_parameter_info(frame.service, param_id)
                return enrich_frame_metadata({
                    "type": "get_parameter_request",
                    "param_id": param_id,
                    "name": param_info.name if param_info else f"PARAM_{hex(param_id)}",
                }, frame)
            return enrich_frame_metadata({"type": "get_parameter_request", "raw": payload.hex()}, frame)
        if len(payload) >= 2:
            param_id, _ = unpack_parameter_payload(payload[:2], "uint16")
            param_info = get_parameter_info(frame.service, param_id)
            data_type = param_info.data_type if param_info else "uint16"
            scale = param_info.scale if param_info else 1.0

            val = None
            raw_val = None
            if len(payload) > 2:
                _, raw_val = unpack_parameter_payload(payload, data_type)
                if raw_val is not None:
                    val = to_physical(raw_val, scale)

            return enrich_frame_metadata({
                "type": "parameter_value",
                "param_id": param_id,
                "name": param_info.name if param_info else f"PARAM_{hex(param_id)}",
                "value": val,
                "raw_value": raw_val,
                "unit": param_info.unit if param_info else "",
            }, frame)

    elif cmd == ConfigCommand.SET_PARAMETER:
        if is_outgoing:
            if len(payload) >= 2:
                param_id, _ = unpack_parameter_payload(payload[:2], "uint16")
                param_info = get_parameter_info(frame.service, param_id)
                data_type = param_info.data_type if param_info else "uint16"
                scale = param_info.scale if param_info else 1.0
                val = None
                raw_val = None
                if len(payload) > 2:
                    _, raw_val = unpack_parameter_payload(payload, data_type)
                    if raw_val is not None:
                        val = to_physical(raw_val, scale)
                return enrich_frame_metadata({
                    "type": "set_parameter_command",
                    "param_id": param_id,
                    "name": param_info.name if param_info else f"PARAM_{hex(param_id)}",
                    "value": val,
                    "raw_value": raw_val,
                    "unit": param_info.unit if param_info else "",
                }, frame)
            return enrich_frame_metadata({"type": "set_parameter_command", "raw": payload.hex()}, frame)
        if len(payload) >= 1:
            res = payload[0]
            return enrich_frame_metadata({
                "type": "set_parameter_response",
                "result_code": res,
                "result_name": _result_name(res),
            }, frame)

    elif cmd == ConfigCommand.SAVE_PARAMETERS:
        if is_outgoing:
            return enrich_frame_metadata({"type": "save_parameters_command"}, frame)
        if len(payload) >= 1:
            res = payload[0]
            return enrich_frame_metadata({
                "type": "save_parameters_response",
                "result_code": res,
                "result_name": _result_name(res),
            }, frame)

    elif cmd == ConfigCommand.RESTORE_DEFAULTS:
        if is_outgoing:
            return enrich_frame_metadata({"type": "restore_defaults_command"}, frame)
        if len(payload) >= 1:
            res = payload[0]
            return enrich_frame_metadata({
                "type": "restore_defaults_response",
                "result_code": res,
                "result_name": _result_name(res),
            }, frame)

    return enrich_frame_metadata({"type": "config_generic", "raw": payload.hex()}, frame)


def on_message(client, userdata, msg):
    try:
        frame = UniversalDeosFrame.decode(msg.payload, layout=FRAME_LAYOUT)
    except Exception as e:
        logger.warning("Failed to decode frame from %s: %s (len=%d)", msg.topic, e, len(msg.payload))
        return

    srv = frame.service
    cmd = frame.command
    src = frame.source

    logger.debug(
        "Received Pure Frame: %s(0x%02X)->%s(0x%02X) Class=%s Svc=%s(0x%02X) Cmd=%s(0x%02X) Seq=%d",
        frame.source_name,
        src,
        frame.destination_name,
        frame.destination,
        frame.class_name,
        frame.service_name,
        srv,
        frame.command_name,
        cmd,
        frame.sequence,
    )

    telemetry_topic: Optional[str] = None
    events: List[Dict[str, Any]] = []

    # Generic Parameter Configuration commands (0xE0..0xE3) across services
    if cmd in (
        ConfigCommand.GET_PARAMETER,
        ConfigCommand.SET_PARAMETER,
        ConfigCommand.SAVE_PARAMETERS,
        ConfigCommand.RESTORE_DEFAULTS,
    ):
        telemetry_topic = "telemetry/config"
        events = [decode_config(frame)]

    elif srv == ServiceId.SYSTEM:
        telemetry_topic = "telemetry/system"
        events = [decode_system(frame)]

    elif srv == ServiceId.TRACTION:
        telemetry_topic = "telemetry/traction"
        events = [decode_traction(frame)]

    elif srv == ServiceId.STEERING:
        telemetry_topic = "telemetry/steering"
        events = [decode_steering(frame)]

    elif srv == ServiceId.BRAKE:
        telemetry_topic = "telemetry/brake"
        events = [decode_brake(frame)]

    elif srv == ServiceId.BMS:
        telemetry_topic = "telemetry/bms/aux" if src == NodeId.BMS_AUX else "telemetry/bms/main"
        events = decode_bms(frame)

    elif srv == ServiceId.CALIBRATION:
        telemetry_topic = "telemetry/calibration"
        events = [decode_calibration(frame)]

    elif srv == ServiceId.DIAGNOSTIC:
        telemetry_topic = "telemetry/diagnostic"
        events = decode_diagnostic(frame)

    elif srv == ServiceId.SENSORS:
        telemetry_topic = "telemetry/sensors"
        events = [decode_sensors(frame)]

    elif srv == ServiceId.LIGHTING:
        telemetry_topic = "telemetry/lighting"
        events = [decode_lighting(frame)]

    elif frame.message_class == MessageClass.RESPONSE and len(frame.payload) >= 1:
        res_code = frame.payload[0]
        telemetry_topic = "telemetry/system"
        events = [
            enrich_frame_metadata(
                {
                    "type": "generic_response",
                    "result_code": res_code,
                    "result_name": _result_name(res_code),
                },
                frame,
            )
        ]

    else:
        events = [
            enrich_frame_metadata(
                {"type": "unhandled_frame", "raw": frame.payload.hex()},
                frame,
            )
        ]

    eligible = is_telemetry_eligible(frame)
    for ev in events:
        enrich_frame_metadata(ev, frame)
        encoded = json.dumps(ev)
        client.publish("bus/trace", encoded)
        if telemetry_topic and eligible:
            client.publish(telemetry_topic, encoded)


def main():
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="deos_decoder")
    client.on_connect = on_connect
    client.on_message = on_message

    while True:
        try:
            logger.info("Connecting to broker %s:%d...", MQTT_BROKER, MQTT_PORT)
            client.connect(MQTT_BROKER, MQTT_PORT, keepalive=60)
            break
        except Exception as e:
            logger.warning("Broker not ready (%s), retrying in 2 seconds...", e)
            time.sleep(2)

    client.loop_forever()


if __name__ == "__main__":
    main()
