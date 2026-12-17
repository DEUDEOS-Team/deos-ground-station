"""Symmetrical Encoder and Decoder tests.

Tests pure media-independent Universal DEOS frame interaction between Encoder and Decoder.
Verifies:
- Absence of 29-bit CAN IDs or CAN frames
- Pydantic v2 validation rules (Unicast restrictions, BMS routing, Lighting routing)
- Scaling and payload packing/unpacking symmetry across all services
- List streaming assembly (BMS 100 ms index=0x00, Diagnostic fault 0x0000)
- Subscription engine (SUBSCRIBE 6B, RESPONSE 5B, 0xFFFF On-Change)
"""

import json
import unittest
import sys
import os
import struct
import importlib.util

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../shared")))

from pydantic import ValidationError

from deos_core import (
    NodeId,
    MessageClass,
    Mode,
    ResultCode,
    ServiceId,
    State,
    SystemCommand,
    TractionCommand,
    SteeringCommand,
    BrakeCommand,
    BmsCommand,
    DiagnosticCommand,
    LightingCommand,
    ConfigCommand,
    SensorImuPayload,
    SensorsCommand,
    UniversalDeosFrame,
    DEOS_INTERVAL_ON_CHANGE,
    END_OF_FAULT_LIST,
    END_OF_LIST,
)
from deos_core.models import CommandRequest

# Load encoder and decoder modules independently to avoid sys.modules collision
def load_module_from_path(module_name, file_path):
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

encoder_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "../services/encoder/main.py"))
decoder_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "../services/decoder/main.py"))

encoder_mod = load_module_from_path("encoder_service", encoder_path)
decoder_mod = load_module_from_path("decoder_service", decoder_path)


class TestEncoderDecoderSymmetry(unittest.TestCase):
    def test_icd_unicast_validation_rules(self):
        # 1. PING to broadcast must fail validation
        with self.assertRaises(ValidationError):
            CommandRequest(destination=NodeId.GLOBAL_BROADCAST, service=ServiceId.SYSTEM, command=SystemCommand.PING)

        with self.assertRaises(ValidationError):
            CommandRequest(destination=NodeId.CAN_BROADCAST, service=ServiceId.SYSTEM, command=SystemCommand.PING)

        # 2. GET_NODE_INFO to broadcast must fail
        with self.assertRaises(ValidationError):
            CommandRequest(destination=NodeId.GLOBAL_BROADCAST, service=ServiceId.SYSTEM, command=SystemCommand.GET_NODE_INFO)

        # 3. SUBSCRIBE to broadcast must fail
        with self.assertRaises(ValidationError):
            CommandRequest(destination=NodeId.GLOBAL_BROADCAST, service=ServiceId.SYSTEM, command=SystemCommand.SUBSCRIBE)

        # 4. BMS service cannot target BMS_GATEWAY (0x30)
        with self.assertRaises(ValidationError):
            CommandRequest(destination=NodeId.BMS_GATEWAY, service=ServiceId.BMS, command=BmsCommand.GET_STATUS)

        # 5. Lighting service must target MAIN_STM32 (0x03)
        with self.assertRaises(ValidationError):
            CommandRequest(destination=NodeId.TRACTION, service=ServiceId.LIGHTING, command=LightingCommand.TURN_ON)

        # Valid cases pass cleanly
        req_ping = CommandRequest(destination=NodeId.MAIN_STM32, service=ServiceId.SYSTEM, command=SystemCommand.PING)
        self.assertEqual(req_ping.destination, 0x03)

        req_bms = CommandRequest(destination=NodeId.BMS_MAIN, service=ServiceId.BMS, command=BmsCommand.GET_STATUS)
        self.assertEqual(req_bms.destination, 0x20)

        req_light = CommandRequest(destination=NodeId.MAIN_STM32, service=ServiceId.LIGHTING, command=LightingCommand.TURN_ON)
        self.assertEqual(req_light.destination, 0x03)

    def test_system_subscription_symmetry(self):
        # Pack SUBSCRIBE request (6 Bytes: <BBHH)
        params = {
            "target_service": ServiceId.BMS,
            "target_command": BmsCommand.STATUS,
            "interval_ms": DEOS_INTERVAL_ON_CHANGE,  # 0xFFFF
            "lease_ttl_s": 60,
        }
        packed_payload = encoder_mod.pack_payload(ServiceId.SYSTEM, SystemCommand.SUBSCRIBE, params)
        self.assertEqual(len(packed_payload), 6)
        srv, cmd, interval, ttl = struct.unpack("<BBHH", packed_payload)
        self.assertEqual(srv, ServiceId.BMS)
        self.assertEqual(cmd, BmsCommand.STATUS)
        self.assertEqual(interval, 0xFFFF)
        self.assertEqual(ttl, 60)

        # Simulate SUBSCRIBE response from vehicle (5 Bytes: <BBBH)
        resp_payload = struct.pack("<BBBH", 0x00, ServiceId.BMS, BmsCommand.STATUS, 0xFFFF)
        resp_frame = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.BMS_MAIN,
            priority=0x05,
            message_class=0x05,
            service=ServiceId.SYSTEM,
            command=SystemCommand.SUBSCRIBE,
            sequence=1,
            payload=resp_payload,
        )
        decoded = decoder_mod.decode_system(resp_frame)
        self.assertEqual(decoded["type"], "subscribe_response")
        self.assertEqual(decoded["result_code"], 0)
        self.assertEqual(decoded["result_name"], "SUCCESS")
        self.assertEqual(decoded["target_service"], ServiceId.BMS)
        self.assertEqual(decoded["actual_interval_ms"], 0xFFFF)

    def test_system_node_info_response(self):
        # 20 Bytes standard response (<BBBBBBBBIII)
        resp_payload = struct.pack(
            "<BBBBBBBBIII",
            0x00,       # result_code SUCCESS
            0x03,       # node_id MAIN_STM32
            0x01,       # hw_type STM32H5
            0x12,       # proto_version v1.2
            1, 2, 0,    # fw 1.2.0
            0,          # reserved
            0xABCD1234,# git_hash
            0x00000101,# supported_services bitmask (SYSTEM + LIGHTING)
            12345,      # uptime_s
        )
        frame = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.MAIN_STM32,
            priority=0x05,
            message_class=0x05,
            service=ServiceId.SYSTEM,
            command=SystemCommand.GET_NODE_INFO,
            sequence=2,
            payload=resp_payload,
        )
        decoded = decoder_mod.decode_system(frame)
        self.assertEqual(decoded["type"], "node_info")
        self.assertEqual(decoded["node_id"], 0x03)
        self.assertEqual(decoded["hw_type_name"], "STM32H5")
        self.assertEqual(decoded["fw_version"], "1.2.0")
        self.assertEqual(decoded["uptime_s"], 12345)
        self.assertIn("SYSTEM", decoded["supported_services"])
        self.assertIn("LIGHTING", decoded["supported_services"])

    def test_traction_speed_symmetry(self):
        # Encoder: SET_TARGET_SPEED 8.5 m/s with omitted accel -> fixed 4B deos_traction_target_payload
        payload_no_acc = encoder_mod.pack_payload(ServiceId.TRACTION, TractionCommand.SET_TARGET_SPEED, {"target_speed": 8.5})
        self.assertEqual(len(payload_no_acc), 4)
        spd0, acc0 = struct.unpack("<Hh", payload_no_acc)
        self.assertEqual(spd0, 850)
        self.assertEqual(acc0, 0)

        # Encoder: SET_TARGET_SPEED 8.5 m/s with negative accel -2.5 m/s² (regen)
        params = {"target_speed": 8.5, "target_accel": -2.5}
        payload = encoder_mod.pack_payload(ServiceId.TRACTION, TractionCommand.SET_TARGET_SPEED, params)
        self.assertEqual(len(payload), 4)
        spd_raw, acc_raw = struct.unpack("<Hh", payload)
        self.assertEqual(spd_raw, 850)
        self.assertEqual(acc_raw, -250)

        # Decoder: STATUS (10 bytes: speed, current, inverter_temp, motor_temp, gear, slip)
        status_payload = struct.pack("<HHhhBB", 850, 150, 420, 550, 1, 0)
        frame = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.TRACTION,
            priority=0x03,
            message_class=0x02,
            service=ServiceId.TRACTION,
            command=TractionCommand.STATUS,
            sequence=3,
            payload=status_payload,
        )
        decoded = decoder_mod.decode_traction(frame)
        self.assertEqual(decoded["speed_mps"], 8.5)
        self.assertEqual(decoded["motor_current_a"], 15.0)
        self.assertEqual(decoded["inverter_temp_c"], 42.0)
        self.assertEqual(decoded["motor_temp_c"], 55.0)
        self.assertNotIn("gear", decoded)
        self.assertEqual(decoded["wheel_slip"], 0)

    def test_bms_list_streaming_assembly(self):
        # Reset accumulator for BMS Main (0x20)
        decoder_mod.cell_voltages_acc[NodeId.BMS_MAIN].clear()

        # Cell 1: 3.651 V (3651 raw)
        c1 = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.BMS_MAIN,
            priority=0x03,
            message_class=0x05,
            service=ServiceId.BMS,
            command=BmsCommand.CELL_VOLTAGE,
            sequence=10,
            payload=struct.pack("<BH", 1, 3651),
        )
        ev1 = decoder_mod.decode_bms(c1)
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0]["type"], "cell_voltage_item")
        self.assertEqual(ev1[0]["cell_index"], 1)
        self.assertEqual(ev1[0]["voltage_v"], 3.651)

        # Cell 2: 3.648 V (3648 raw)
        c2 = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.BMS_MAIN,
            priority=0x03,
            message_class=0x05,
            service=ServiceId.BMS,
            command=BmsCommand.CELL_VOLTAGE,
            sequence=11,
            payload=struct.pack("<BH", 2, 3648),
        )
        ev2 = decoder_mod.decode_bms(c2)
        self.assertEqual(ev2[0]["cell_index"], 2)
        self.assertEqual(ev2[0]["voltage_v"], 3.648)

        # End of List marker: Cell Index = 0x00
        c_end = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.BMS_MAIN,
            priority=0x03,
            message_class=0x05,
            service=ServiceId.BMS,
            command=BmsCommand.CELL_VOLTAGE,
            sequence=12,
            payload=struct.pack("<BH", END_OF_LIST, 0),
        )
        ev_end = decoder_mod.decode_bms(c_end)
        self.assertEqual(len(ev_end), 1)
        self.assertEqual(ev_end[0]["type"], "cell_voltages_complete")
        self.assertEqual(ev_end[0]["total_cells"], 2)
        self.assertEqual(ev_end[0]["cells"][0]["voltage_v"], 3.651)
        self.assertEqual(ev_end[0]["cells"][1]["voltage_v"], 3.648)

    def test_diagnostic_fault_streaming_assembly(self):
        # Reset accumulator for Steering (0x11)
        decoder_mod.faults_acc[NodeId.STEERING].clear()

        # Fault 1: 0x0100 (STEER_ENCODER_COMM_LOST)
        f1_payload = struct.pack("<HBBHI", 0x0100, 4, 1, 3, 5000)
        f1 = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.STEERING,
            priority=0x03,
            message_class=0x05,
            service=ServiceId.DIAGNOSTIC,
            command=DiagnosticCommand.GET_FAULTS,
            sequence=20,
            payload=f1_payload,
        )
        ev1 = decoder_mod.decode_diagnostic(f1)
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0]["type"], "fault_item")
        self.assertEqual(ev1[0]["fault"]["fault_id"], 0x0100)
        self.assertEqual(ev1[0]["fault"]["name"], "STEER_ENCODER_COMM_LOST")

        # End of fault list: 0x0000 (END_OF_FAULT_LIST)
        f_end_payload = struct.pack("<HBBHI", END_OF_FAULT_LIST, 0, 0, 0, 0)
        f_end = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.STEERING,
            priority=0x03,
            message_class=0x05,
            service=ServiceId.DIAGNOSTIC,
            command=DiagnosticCommand.GET_FAULTS,
            sequence=21,
            payload=f_end_payload,
        )
        ev_end = decoder_mod.decode_diagnostic(f_end)
        self.assertEqual(len(ev_end), 1)
        self.assertEqual(ev_end[0]["type"], "faults_complete")
        self.assertEqual(ev_end[0]["total_faults"], 1)
        self.assertEqual(ev_end[0]["faults"][0]["fault_id"], 0x0100)

        # Global SSOT faults: BMS (0x0400) & BMS Gateway (0x0500)
        decoder_mod.faults_acc[NodeId.BMS_MAIN].clear()
        g_bms = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.BMS_MAIN,
            priority=0x03,
            message_class=0x05,
            service=ServiceId.DIAGNOSTIC,
            command=DiagnosticCommand.GET_FAULTS,
            sequence=22,
            payload=struct.pack("<HBBHI", 0x0400, 4, 1, 2, 7500),
        )
        ev_gbms = decoder_mod.decode_diagnostic(g_bms)
        self.assertEqual(ev_gbms[0]["fault"]["name"], "BMS_PACK_OVERVOLTAGE")
        self.assertEqual(ev_gbms[0]["fault"]["severity_name"], "CRITICAL")

        decoder_mod.faults_acc[NodeId.BMS_GATEWAY].clear()
        g_gw = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.BMS_GATEWAY,
            priority=0x03,
            message_class=0x05,
            service=ServiceId.DIAGNOSTIC,
            command=DiagnosticCommand.GET_FAULTS,
            sequence=23,
            payload=struct.pack("<HBBHI", 0x0500, 4, 1, 1, 9000),
        )
        ev_ggw = decoder_mod.decode_diagnostic(g_gw)
        self.assertEqual(ev_ggw[0]["fault"]["name"], "GW_MAIN_COMM_LOST")
        self.assertEqual(ev_ggw[0]["fault"]["severity_name"], "CRITICAL")

    def test_steering_and_brake_symmetry(self):
        # Steering command with target_angular_velocity
        str_payload = encoder_mod.pack_payload(ServiceId.STEERING, SteeringCommand.SET_TARGET_ANGLE, {"target_angle": -15.5, "target_angular_velocity": 45.0})
        self.assertEqual(len(str_payload), 4)
        ang_raw, vel_raw = struct.unpack("<hH", str_payload)
        self.assertEqual(ang_raw, -1550)
        self.assertEqual(vel_raw, 4500)

        # Steering command with omitted velocity -> fixed 4B deos_steering_target_payload
        str_no_vel = encoder_mod.pack_payload(ServiceId.STEERING, SteeringCommand.SET_TARGET_ANGLE, {"target_angle": 10.0})
        self.assertEqual(len(str_no_vel), 4)
        self.assertEqual(struct.unpack("<hH", str_no_vel), (1000, 0))

        # Steering status (9 bytes: <hHhhB)
        str_status = struct.pack("<hHhhB", -1550, 85, 380, 120, 1)
        f_str = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.STEERING,
            priority=0x03,
            message_class=0x02,
            service=ServiceId.STEERING,
            command=SteeringCommand.STATUS,
            sequence=30,
            payload=str_status,
        )
        d_str = decoder_mod.decode_steering(f_str)
        self.assertEqual(d_str["angle_deg"], -15.5)
        self.assertEqual(d_str["motor_current_a"], 8.5)
        self.assertEqual(d_str["motor_temp_c"], 38.0)
        self.assertEqual(d_str["chassis_yaw_rate_deg_s"], 1.2)
        self.assertTrue(d_str["is_tracking"])

        # Brake command: 4B deos_brake_target_payload (demand 75%, default decel 0)
        brk_payload = encoder_mod.pack_payload(ServiceId.BRAKE, BrakeCommand.SET_TARGET, {"target_brake_demand": 75.0})
        self.assertEqual(len(brk_payload), 4)
        self.assertEqual(struct.unpack("<Hh", brk_payload), (7500, 0))

        # Brake command with negative deceleration (-3.2 m/s²)
        brk_decel = encoder_mod.pack_payload(
            ServiceId.BRAKE,
            BrakeCommand.SET_TARGET,
            {"target_brake_demand": 60.0, "target_deceleration": -3.2},
        )
        self.assertEqual(len(brk_decel), 4)
        self.assertEqual(struct.unpack("<Hh", brk_decel), (6000, -320))

        # Brake status (10 bytes: <HHHhBB)
        brk_status = struct.pack("<HHHhBB", 1250, 1800, 120, -250, 1, 1)
        f_brk = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.BRAKE,
            priority=0x03,
            message_class=0x02,
            service=ServiceId.BRAKE,
            command=BrakeCommand.STATUS,
            sequence=31,
            payload=brk_status,
        )
        d_brk = decoder_mod.decode_brake(f_brk)
        self.assertEqual(d_brk["position_mm"], 12.5)
        self.assertEqual(d_brk["actuator_force_n"], 1800.0)
        self.assertEqual(d_brk["motor_current_a"], 12.0)
        self.assertEqual(d_brk["chassis_long_accel_mps2"], -2.5)
        self.assertTrue(d_brk["brake_system_active"])
        self.assertEqual(d_brk["park_brake_state"], 1)

    def test_lighting_and_config_symmetry(self):
        # Lighting turn on headlight
        l_on = encoder_mod.pack_payload(ServiceId.LIGHTING, LightingCommand.TURN_ON, {"light_id": 1})
        self.assertEqual(l_on, b"\x01")

        # Lighting status (6 bytes: <BBBBBB)
        l_status = struct.pack("<BBBBBB", 1, 0, 2, 0, 0, 0)
        f_l = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.MAIN_STM32,
            priority=0x03,
            message_class=0x02,
            service=ServiceId.LIGHTING,
            command=LightingCommand.STATUS,
            sequence=40,
            payload=l_status,
        )
        d_l = decoder_mod.decode_lighting(f_l)
        self.assertEqual(d_l["headlight"], 1)
        self.assertEqual(d_l["headlight_name"], "ON")
        self.assertEqual(d_l["turn_left_name"], "BLINKING")

        # Config: SET_PARAMETER PID_KP (0x0001) for Steering (scale 0.01)
        cfg_set = encoder_mod.pack_payload(ServiceId.STEERING, ConfigCommand.SET_PARAMETER, {"param_id": 0x0001, "value": 2.5})
        self.assertEqual(len(cfg_set), 4)
        pid, raw_val = struct.unpack("<HH", cfg_set)
        self.assertEqual(pid, 0x0001)
        self.assertEqual(raw_val, 250)

        # Config: GET_PARAMETER response
        cfg_resp = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.STEERING,
            priority=0x04,
            message_class=0x05,
            service=ServiceId.STEERING,
            command=ConfigCommand.GET_PARAMETER,
            sequence=41,
            payload=struct.pack("<HH", 0x0001, 250),
        )
        d_cfg = decoder_mod.decode_config(cfg_resp)
        self.assertEqual(d_cfg["param_id"], 0x0001)
        self.assertEqual(d_cfg["name"], "PID_KP")
        self.assertEqual(d_cfg["value"], 2.5)

    def test_sensors_imu_telemetry_decoding(self):
        imu_payload = SensorImuPayload(
            accel_x=-125, accel_y=45, accel_z=981,
            gyro_x=-250, gyro_y=15, gyro_z=1234,
            mag_x=-320, mag_y=410, mag_z=180,
        ).to_bytes()
        frame = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.IMU,
            priority=0x03,
            message_class=0x02,
            service=ServiceId.SENSORS,
            command=SensorsCommand.IMU_DATA,
            sequence=55,
            payload=imu_payload,
        )
        decoded = decoder_mod.decode_sensors(frame)
        self.assertEqual(decoded["type"], "imu")
        self.assertEqual(decoded["source"], int(NodeId.IMU))
        self.assertEqual(decoded["source_name"], "IMU")
        self.assertEqual(decoded["accel_mps2"], {"x": -1.25, "y": 0.45, "z": 9.81})
        self.assertEqual(decoded["gyro_deg_s"], {"x": -2.5, "y": 0.15, "z": 12.34})
        self.assertEqual(decoded["mag_ut"], {"x": -320.0, "y": 410.0, "z": 180.0})

    def test_message_class_separation_for_system_and_config(self):
        # 1. GET_STATE REQUEST (0 bytes) must decode as state_request, NOT state_response / INIT
        f_get_state_req = UniversalDeosFrame(
            destination=NodeId.BMS_AUX,
            source=NodeId.MAIN_STM32,
            priority=0x05,
            message_class=MessageClass.REQUEST,
            service=ServiceId.SYSTEM,
            command=SystemCommand.GET_STATE,
            sequence=16,
            payload=b"",
        )
        d_req = decoder_mod.decode_system(f_get_state_req)
        self.assertEqual(d_req["type"], "state_request")
        self.assertNotIn("state", d_req)
        self.assertEqual(d_req["source"], int(NodeId.MAIN_STM32))
        self.assertEqual(d_req["destination"], int(NodeId.BMS_AUX))
        self.assertEqual(d_req["message_class"], int(MessageClass.REQUEST))

        # GET_STATE RESPONSE (1 byte) decodes as state_response
        f_get_state_resp = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.MAIN_STM32,
            priority=0x05,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.SYSTEM,
            command=SystemCommand.GET_STATE,
            sequence=17,
            payload=bytes([State.ACTIVE]),
        )
        d_resp = decoder_mod.decode_system(f_get_state_resp)
        self.assertEqual(d_resp["type"], "state_response")
        self.assertEqual(d_resp["state_name"], "ACTIVE")

        # 2. SET_STATE COMMAND vs RESPONSE
        f_set_state_cmd = UniversalDeosFrame(
            destination=NodeId.MAIN_STM32,
            source=NodeId.GROUND_CONTROL,
            priority=0x01,
            message_class=MessageClass.COMMAND,
            service=ServiceId.SYSTEM,
            command=SystemCommand.SET_STATE,
            sequence=18,
            payload=bytes([State.READY]),
        )
        d_set_cmd = decoder_mod.decode_system(f_set_state_cmd)
        self.assertEqual(d_set_cmd["type"], "set_state_command")
        self.assertEqual(d_set_cmd["target_state"], int(State.READY))
        self.assertEqual(d_set_cmd["target_state_name"], "READY")

        # 3. GET_MODE / SET_MODE REQUEST/COMMAND vs RESPONSE
        f_get_mode_req = UniversalDeosFrame(
            destination=NodeId.MAIN_STM32,
            source=NodeId.GROUND_CONTROL,
            priority=0x05,
            message_class=MessageClass.REQUEST,
            service=ServiceId.SYSTEM,
            command=SystemCommand.GET_MODE,
            sequence=19,
            payload=b"",
        )
        self.assertEqual(decoder_mod.decode_system(f_get_mode_req)["type"], "mode_request")

        f_set_mode_cmd = UniversalDeosFrame(
            destination=NodeId.MAIN_STM32,
            source=NodeId.GROUND_CONTROL,
            priority=0x01,
            message_class=MessageClass.COMMAND,
            service=ServiceId.SYSTEM,
            command=SystemCommand.SET_MODE,
            sequence=20,
            payload=bytes([Mode.AUTONOMOUS]),
        )
        d_set_mode = decoder_mod.decode_system(f_set_mode_cmd)
        self.assertEqual(d_set_mode["type"], "set_mode_command")
        self.assertEqual(d_set_mode["target_mode_name"], "AUTONOMOUS")

        f_mode_resp = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.MAIN_STM32,
            priority=0x05,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.SYSTEM,
            command=SystemCommand.GET_MODE,
            sequence=21,
            payload=bytes([Mode.AUTONOMOUS]),
        )
        d_mode_resp = decoder_mod.decode_system(f_mode_resp)
        self.assertEqual(d_mode_resp["type"], "mode_response")
        self.assertEqual(d_mode_resp["mode_name"], "AUTONOMOUS")

        # 4. SUBSCRIBE REQUEST (6B) vs RESPONSE (5B)
        f_sub_req = UniversalDeosFrame(
            destination=NodeId.IMU,
            source=NodeId.DIAG_TOOL,
            priority=0x05,
            message_class=MessageClass.REQUEST,
            service=ServiceId.SYSTEM,
            command=SystemCommand.SUBSCRIBE,
            sequence=22,
            payload=struct.pack("<BBHH", ServiceId.SENSORS, SensorsCommand.IMU_DATA, 100, 10),
        )
        d_sub_req = decoder_mod.decode_system(f_sub_req)
        self.assertEqual(d_sub_req["type"], "subscribe_request")
        self.assertEqual(d_sub_req["target_service"], int(ServiceId.SENSORS))
        self.assertEqual(d_sub_req["target_command"], int(SensorsCommand.IMU_DATA))
        self.assertEqual(d_sub_req["interval_ms"], 100)
        self.assertEqual(d_sub_req["lease_ttl_s"], 10)
        self.assertNotIn("result_code", d_sub_req)

        # 5. UNSUBSCRIBE REQUEST (2B) vs RESPONSE (1B)
        f_unsub_req = UniversalDeosFrame(
            destination=NodeId.IMU,
            source=NodeId.DIAG_TOOL,
            priority=0x05,
            message_class=MessageClass.REQUEST,
            service=ServiceId.SYSTEM,
            command=SystemCommand.UNSUBSCRIBE,
            sequence=23,
            payload=struct.pack("<BB", ServiceId.SENSORS, SensorsCommand.IMU_DATA),
        )
        d_unsub_req = decoder_mod.decode_system(f_unsub_req)
        self.assertEqual(d_unsub_req["type"], "unsubscribe_request")
        self.assertEqual(d_unsub_req["target_service"], int(ServiceId.SENSORS))
        self.assertEqual(d_unsub_req["target_command"], int(SensorsCommand.IMU_DATA))

        f_unsub_resp = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.IMU,
            priority=0x05,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.SYSTEM,
            command=SystemCommand.UNSUBSCRIBE,
            sequence=24,
            payload=bytes([ResultCode.SUCCESS]),
        )
        d_unsub_resp = decoder_mod.decode_system(f_unsub_resp)
        self.assertEqual(d_unsub_resp["type"], "unsubscribe_response")
        self.assertEqual(d_unsub_resp["result_name"], "SUCCESS")

        # 6. CONFIG REQUEST/CONFIG vs RESPONSE separation
        f_get_param_req = UniversalDeosFrame(
            destination=NodeId.STEERING,
            source=NodeId.DIAG_TOOL,
            priority=0x04,
            message_class=MessageClass.REQUEST,
            service=ServiceId.STEERING,
            command=ConfigCommand.GET_PARAMETER,
            sequence=25,
            payload=struct.pack("<H", 0x0001),
        )
        d_gp_req = decoder_mod.decode_config(f_get_param_req)
        self.assertEqual(d_gp_req["type"], "get_parameter_request")
        self.assertEqual(d_gp_req["name"], "PID_KP")

        f_set_param_cmd = UniversalDeosFrame(
            destination=NodeId.STEERING,
            source=NodeId.DIAG_TOOL,
            priority=0x04,
            message_class=MessageClass.CONFIG,
            service=ServiceId.STEERING,
            command=ConfigCommand.SET_PARAMETER,
            sequence=26,
            payload=struct.pack("<HH", 0x0001, 250),
        )
        d_sp_cmd = decoder_mod.decode_config(f_set_param_cmd)
        self.assertEqual(d_sp_cmd["type"], "set_parameter_command")
        self.assertEqual(d_sp_cmd["value"], 2.5)
        self.assertNotIn("result_code", d_sp_cmd)

        f_save_cmd = UniversalDeosFrame(
            destination=NodeId.STEERING,
            source=NodeId.DIAG_TOOL,
            priority=0x04,
            message_class=MessageClass.CONFIG,
            service=ServiceId.STEERING,
            command=ConfigCommand.SAVE_PARAMETERS,
            sequence=27,
            payload=b"",
        )
        self.assertEqual(decoder_mod.decode_config(f_save_cmd)["type"], "save_parameters_command")

        f_restore_cmd = UniversalDeosFrame(
            destination=NodeId.STEERING,
            source=NodeId.DIAG_TOOL,
            priority=0x04,
            message_class=MessageClass.CONFIG,
            service=ServiceId.STEERING,
            command=ConfigCommand.RESTORE_DEFAULTS,
            sequence=28,
            payload=b"",
        )
        self.assertEqual(decoder_mod.decode_config(f_restore_cmd)["type"], "restore_defaults_command")

        f_restore_resp = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.STEERING,
            priority=0x04,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.STEERING,
            command=ConfigCommand.RESTORE_DEFAULTS,
            sequence=29,
            payload=bytes([ResultCode.SUCCESS]),
        )
        d_restore_resp = decoder_mod.decode_config(f_restore_resp)
        self.assertEqual(d_restore_resp["type"], "restore_defaults_response")
        self.assertEqual(d_restore_resp["result_name"], "SUCCESS")

    def test_on_message_bus_trace_vs_strict_telemetry_filtering(self):
        published = []

        class FakeMqttClient:
            def publish(self, topic, payload):
                published.append((topic, json.loads(payload)))

        class FakeMsg:
            def __init__(self, frame):
                self.topic = "lora/rx/frame"
                self.payload = frame.encode(layout="UNIVERSAL_9B")

        client = FakeMqttClient()

        # A. Foreign STATUS (IMU -> DIAG_TOOL 0xF0) -> bus/trace ONLY, never telemetry/*
        imu_to_diag = UniversalDeosFrame(
            destination=NodeId.DIAG_TOOL,
            source=NodeId.IMU,
            priority=0x03,
            message_class=MessageClass.STATUS,
            service=ServiceId.SENSORS,
            command=SensorsCommand.IMU_DATA,
            sequence=1,
            payload=SensorImuPayload(10, 20, 981, 0, 0, 0, 0, 0, 0).to_bytes(),
        )
        decoder_mod.on_message(client, None, FakeMsg(imu_to_diag))

        # B. Foreign RESPONSE (IMU -> DIAG_TOOL 0xF0 SUBSCRIBE) -> bus/trace ONLY
        sub_resp_to_diag = UniversalDeosFrame(
            destination=NodeId.DIAG_TOOL,
            source=NodeId.IMU,
            priority=0x05,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.SYSTEM,
            command=SystemCommand.SUBSCRIBE,
            sequence=2,
            payload=struct.pack("<BBBH", 0, ServiceId.SENSORS, SensorsCommand.IMU_DATA, 100),
        )
        decoder_mod.on_message(client, None, FakeMsg(sub_resp_to_diag))

        # C. Outgoing REQUEST mirrored onto bus even if GCS-related (MAIN_STM32 -> BMS_AUX GET_STATE) -> bus/trace ONLY
        get_state_req = UniversalDeosFrame(
            destination=NodeId.BMS_AUX,
            source=NodeId.MAIN_STM32,
            priority=0x05,
            message_class=MessageClass.REQUEST,
            service=ServiceId.SYSTEM,
            command=SystemCommand.GET_STATE,
            sequence=3,
            payload=b"",
        )
        decoder_mod.on_message(client, None, FakeMsg(get_state_req))

        # Verify zero leaks to telemetry/* so far, and 3 enriched events in bus/trace
        telemetry_so_far = [p for p in published if p[0].startswith("telemetry/")]
        self.assertEqual(telemetry_so_far, [])
        bus_traces = [p[1] for p in published if p[0] == "bus/trace"]
        self.assertEqual(len(bus_traces), 3)
        for ev in bus_traces:
            for key in (
                "source", "source_name", "destination", "destination_name",
                "message_class", "class_name", "service", "service_name",
                "command", "command_name", "sequence",
            ):
                self.assertIn(key, ev)
        self.assertEqual(bus_traces[2]["type"], "state_request")

        # D. GCS-destined incoming RESPONSE -> both bus/trace AND telemetry/system
        published.clear()
        gcs_state_resp = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.MAIN_STM32,
            priority=0x05,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.SYSTEM,
            command=SystemCommand.GET_STATE,
            sequence=4,
            payload=bytes([State.ACTIVE]),
        )
        decoder_mod.on_message(client, None, FakeMsg(gcs_state_resp))
        self.assertEqual([p[0] for p in published], ["bus/trace", "telemetry/system"])

        # E. GLOBAL_BROADCAST incoming NETWORK heartbeat -> both bus/trace AND telemetry/system
        published.clear()
        bcast_hb = UniversalDeosFrame(
            destination=NodeId.GLOBAL_BROADCAST,
            source=NodeId.MAIN_STM32,
            priority=0x05,
            message_class=MessageClass.NETWORK,
            service=ServiceId.SYSTEM,
            command=SystemCommand.HEARTBEAT,
            sequence=5,
            payload=bytes([State.READY]),
        )
        decoder_mod.on_message(client, None, FakeMsg(bcast_hb))
        self.assertEqual([p[0] for p in published], ["bus/trace", "telemetry/system"])
        self.assertEqual(published[1][1]["state_name"], "READY")

    def test_accumulator_isolation_from_diag_tool_traffic(self):
        # 1. Start GCS-bound BMS cell stream for BMS_MAIN (0x20)
        decoder_mod.cell_voltages_acc[NodeId.BMS_MAIN].clear()
        gcs_cell_1 = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.BMS_MAIN,
            priority=0x03,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.BMS,
            command=BmsCommand.CELL_VOLTAGE,
            sequence=1,
            payload=struct.pack("<BH", 1, 3700),
        )
        decoder_mod.decode_bms(gcs_cell_1)
        self.assertEqual(decoder_mod.cell_voltages_acc[NodeId.BMS_MAIN], {1: 3.7})

        # Interleave DIAG_TOOL (0xF0) cell item + END_OF_LIST from the same source node
        diag_cell = UniversalDeosFrame(
            destination=NodeId.DIAG_TOOL,
            source=NodeId.BMS_MAIN,
            priority=0x03,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.BMS,
            command=BmsCommand.CELL_VOLTAGE,
            sequence=2,
            payload=struct.pack("<BH", 99, 4100),
        )
        decoder_mod.decode_bms(diag_cell)
        diag_end = UniversalDeosFrame(
            destination=NodeId.DIAG_TOOL,
            source=NodeId.BMS_MAIN,
            priority=0x03,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.BMS,
            command=BmsCommand.CELL_VOLTAGE,
            sequence=3,
            payload=struct.pack("<BH", END_OF_LIST, 0),
        )
        ev_diag_end = decoder_mod.decode_bms(diag_end)
        self.assertEqual(ev_diag_end[0]["type"], "cell_voltages_end")

        # GCS accumulator must NOT have cell 99 and must NOT have been cleared!
        self.assertEqual(decoder_mod.cell_voltages_acc[NodeId.BMS_MAIN], {1: 3.7})

        # Finish GCS stream
        gcs_end = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.BMS_MAIN,
            priority=0x03,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.BMS,
            command=BmsCommand.CELL_VOLTAGE,
            sequence=4,
            payload=struct.pack("<BH", END_OF_LIST, 0),
        )
        ev_gcs_end = decoder_mod.decode_bms(gcs_end)
        self.assertEqual(ev_gcs_end[0]["type"], "cell_voltages_complete")
        self.assertEqual(ev_gcs_end[0]["cells"], [{"index": 1, "voltage_v": 3.7}])

        # 2. Same isolation test for Diagnostic fault streaming
        decoder_mod.faults_acc[NodeId.STEERING].clear()
        gcs_f1 = UniversalDeosFrame(
            destination=NodeId.GROUND_CONTROL,
            source=NodeId.STEERING,
            priority=0x03,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.DIAGNOSTIC,
            command=DiagnosticCommand.GET_FAULTS,
            sequence=10,
            payload=struct.pack("<HBBHI", 0x0100, 4, 1, 1, 1000),
        )
        decoder_mod.decode_diagnostic(gcs_f1)
        self.assertEqual(len(decoder_mod.faults_acc[NodeId.STEERING]), 1)

        diag_f1 = UniversalDeosFrame(
            destination=NodeId.DIAG_TOOL,
            source=NodeId.STEERING,
            priority=0x03,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.DIAGNOSTIC,
            command=DiagnosticCommand.GET_FAULTS,
            sequence=11,
            payload=struct.pack("<HBBHI", 0x0101, 2, 1, 2, 2000),
        )
        decoder_mod.decode_diagnostic(diag_f1)
        diag_f_end = UniversalDeosFrame(
            destination=NodeId.DIAG_TOOL,
            source=NodeId.STEERING,
            priority=0x03,
            message_class=MessageClass.RESPONSE,
            service=ServiceId.DIAGNOSTIC,
            command=DiagnosticCommand.GET_FAULTS,
            sequence=12,
            payload=struct.pack("<HBBHI", END_OF_FAULT_LIST, 0, 0, 0, 0),
        )
        ev_diag_f_end = decoder_mod.decode_diagnostic(diag_f_end)
        self.assertEqual(ev_diag_f_end[0]["type"], "faults_end")
        self.assertEqual(len(decoder_mod.faults_acc[NodeId.STEERING]), 1)
        self.assertEqual(decoder_mod.faults_acc[NodeId.STEERING][0]["fault_id"], 0x0100)


if __name__ == "__main__":
    unittest.main()

