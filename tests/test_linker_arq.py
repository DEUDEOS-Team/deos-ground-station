"""Unit tests for Linker L2 transport wrapping, deframing, and ARQ mechanism."""

import json
import unittest
import sys
import os
import time
import importlib.util
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../shared")))

from deos_core import (
    LoraFlag,
    MessageClass,
    NodeId,
    Priority,
    ServiceId,
    SystemCommand,
    UniversalDeosFrame,
    wrap_lora_packet,
    create_lora_ack,
    unwrap_lora_stream,
    crc16_ccitt,
)

def load_module_from_path(module_name, file_path):
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

linker_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "../services/linker/main.py"))
linker_mod = load_module_from_path("linker_service", linker_path)


class TestLinkerArq(unittest.TestCase):
    def setUp(self):
        self.linker = linker_mod.LinkerService()
        self.linker.is_mock = True
        self.sent_serial_bytes = []
        self.linker.write_to_serial = lambda data: self.sent_serial_bytes.append(data)
        self.published_mqtt = []
        self.linker.mqtt_client.publish = lambda topic, payload: self.published_mqtt.append((topic, payload))

    def test_tx_reliable_creates_arq_entry(self):
        sample_frame = b"\x03\x02\x05\x12\x07\x00\x08\x01\x04\x12\x34\x56\x78"

        class DummyMsg:
            topic = "lora/tx/reliable"
            payload = sample_frame

        self.linker.on_mqtt_message(None, None, DummyMsg())

        # Check serial transmission
        self.assertEqual(len(self.sent_serial_bytes), 1)
        wire = self.sent_serial_bytes[0]
        self.assertEqual(wire[:2], b"\xaa\x55")
        self.assertEqual(wire[2], LoraFlag.ACK_REQ)
        self.assertEqual(wire[3], len(sample_frame))

        crc = int.from_bytes(wire[-2:], "little")
        # ARQ should now be pending for this CRC
        self.assertIn(crc, self.linker.pending_arq)

        # Receive matching ACK from vehicle: Flag=0x02, Length=2, Payload=CRC_LE
        ack_wire = create_lora_ack(crc)
        ack_packets = unwrap_lora_stream(bytearray(ack_wire))
        self.assertEqual(len(ack_packets), 1)
        flag, length, payload_bytes, rx_crc = ack_packets[0]

        self.linker.handle_incoming_packet(flag, length, payload_bytes, rx_crc)

        # Pending ARQ should now be removed
        self.assertNotIn(crc, self.linker.pending_arq)
        # Should have published status "ACKED"
        statuses = [p[1] for p in self.published_mqtt if p[0] == "command/status"]
        self.assertTrue(any("ACKED" in s for s in statuses))

    def test_vehicle_flag_01_triggers_automatic_ack(self):
        # A critical packet from the vehicle (Flag=0x01)
        vehicle_pure_frame = b"\x02\x03\x01\x12\x00\x00\x05\x01\x01\x01"
        vehicle_wire_packet = wrap_lora_packet(LoraFlag.ACK_REQ, vehicle_pure_frame)
        vehicle_crc = int.from_bytes(vehicle_wire_packet[-2:], "little")

        packets = unwrap_lora_stream(bytearray(vehicle_wire_packet))
        self.assertEqual(len(packets), 1)
        flag, length, payload_bytes, rx_crc = packets[0]

        # Linker processes vehicle packet
        self.linker.handle_incoming_packet(flag, length, payload_bytes, rx_crc)

        # 1. Automatic ACK must have been written to serial immediately!
        self.assertEqual(len(self.sent_serial_bytes), 1)
        ack_sent = self.sent_serial_bytes[0]
        self.assertEqual(ack_sent[:2], b"\xaa\x55")
        self.assertEqual(ack_sent[2], LoraFlag.IS_ACK)  # Flag=0x02
        self.assertEqual(ack_sent[3], 0x02)  # Length=2
        acked_crc = int.from_bytes(ack_sent[4:6], "little")
        self.assertEqual(acked_crc, vehicle_crc)

        # 2. Pure DEOS frame (peeled) must have been published to lora/rx/frame
        rx_published = [p[1] for p in self.published_mqtt if p[0] == "lora/rx/frame"]
        self.assertEqual(len(rx_published), 1)
        self.assertEqual(rx_published[0], vehicle_pure_frame)

    def test_tx_dropped_when_hardware_disconnected(self):
        # Set linker to non-mock mode with no open serial port
        self.linker.is_mock = False
        self.linker.ser = None

        class DummyMsg:
            topic = "lora/tx/reliable"
            payload = b"\x03\x02\x05\x12\x00\x00\x08\x01\x04\x12\x34\x56\x78"

        self.linker.on_mqtt_message(None, None, DummyMsg())

        # No serial writes should occur!
        self.assertEqual(len(self.sent_serial_bytes), 0)
        # No ARQ should be pending!
        self.assertEqual(len(self.linker.pending_arq), 0)
        # Should publish ERROR_NO_HARDWARE to command/status!
        statuses = [p[1] for p in self.published_mqtt if p[0] == "command/status"]
        self.assertTrue(any("ERROR_NO_HARDWARE" in s for s in statuses))

    def test_tx_status_includes_c_symbolic_frame_info(self):
        set_state_frame = UniversalDeosFrame(
            destination=NodeId.MAIN_STM32,
            source=NodeId.GROUND_CONTROL,
            priority=Priority.CRITICAL_CONTROL,
            message_class=MessageClass.COMMAND,
            service=ServiceId.SYSTEM,
            command=SystemCommand.SET_STATE,
            sequence=9,
            payload=b"\x05",
        ).encode(layout="UNIVERSAL_9B")

        class DummyMsg:
            topic = "lora/tx/reliable"
            payload = set_state_frame

        self.linker.on_mqtt_message(None, None, DummyMsg())

        statuses = [json.loads(p[1]) for p in self.published_mqtt if p[0] == "command/status"]
        self.assertEqual(len(statuses), 1)
        info = statuses[0]["frame_info"]
        self.assertIsNotNone(info)
        self.assertEqual(info["dest_name"], "MAIN_STM32")
        self.assertEqual(info["src_name"], "GROUND_CONTROL")
        self.assertEqual(info["class_name"], "COMMAND")
        self.assertEqual(info["service_name"], "SYSTEM")
        self.assertEqual(info["command_name"], "SET_STATE")
        self.assertEqual(info["payload"], "05")


class TestLinkerPortSelection(unittest.TestCase):
    def setUp(self):
        self.linker = linker_mod.LinkerService()
        self.linker.is_mock = False
        self.published_mqtt = []
        self.linker.mqtt_client.publish = lambda topic, payload, **kwargs: self.published_mqtt.append(
            (topic, payload, kwargs)
        )

    def test_scan_serial_ports_filters_phantom_ttys_and_includes_usb_acm_ama(self):
        fake_comports = [
            SimpleNamespace(
                device="/dev/ttyS0",
                description="n/a",
                manufacturer=None,
                product=None,
                serial_number=None,
                hwid="n/a",
                vid=None,
                pid=None,
            ),
            SimpleNamespace(
                device="/dev/ttyS4",
                description="PCI Serial Card",
                manufacturer="Exar",
                product="XR17V352",
                serial_number="SN01",
                hwid="PCI VEN_13A8&DEV_0352",
                vid=None,
                pid=None,
            ),
            SimpleNamespace(
                device="/dev/ttyACM2",
                description="DEOS Bridge CDC-ACM",
                manufacturer="DEUDEOS",
                product="DEOS Active Diagnostic Node",
                serial_number="3836",
                hwid="USB VID:PID=2FE3:0004",
                vid=0x2FE3,
                pid=0x0004,
            ),
            SimpleNamespace(
                device="/dev/ttyUSB0",
                description="CP2102 USB to UART",
                manufacturer="Silicon Labs",
                product="CP2102",
                serial_number="0001",
                hwid="USB VID:PID=10C4:EA60",
                vid=0x10C4,
                pid=0xEA60,
            ),
        ]

        def fake_glob(pattern):
            if pattern == "/dev/ttyAMA*":
                return ["/dev/ttyAMA0"]
            if pattern == "/dev/ttyUSB*":
                return ["/dev/ttyUSB0"]
            return []

        with patch.object(linker_mod.list_ports, "comports", return_value=fake_comports), \
             patch.object(linker_mod.glob, "glob", side_effect=fake_glob), \
             patch.object(linker_mod.os.path, "exists", return_value=True):
            ports = linker_mod.scan_serial_ports()

        devices = [p["device"] for p in ports]
        self.assertNotIn("/dev/ttyS0", devices)
        self.assertIn("/dev/ttyS4", devices)
        self.assertIn("/dev/ttyACM2", devices)
        self.assertIn("/dev/ttyUSB0", devices)
        self.assertIn("/dev/ttyAMA0", devices)

        acm_entry = next(p for p in ports if p["device"] == "/dev/ttyACM2")
        self.assertEqual(acm_entry["vid"], "0x2FE3")
        self.assertEqual(acm_entry["pid"], "0x0004")

    def test_is_valid_serial_port_path(self):
        self.assertTrue(linker_mod.is_valid_serial_port_path("/dev/ttyUSB0"))
        self.assertTrue(linker_mod.is_valid_serial_port_path("/dev/ttyACM2"))
        self.assertTrue(linker_mod.is_valid_serial_port_path("/dev/rfcomm0"))

        self.assertFalse(linker_mod.is_valid_serial_port_path("/etc/passwd"))
        self.assertFalse(linker_mod.is_valid_serial_port_path("/dev/ttyUSB0/../foo"))
        self.assertFalse(linker_mod.is_valid_serial_port_path("/dev/ttyUSB0\n"))
        self.assertFalse(linker_mod.is_valid_serial_port_path(""))
        self.assertFalse(linker_mod.is_valid_serial_port_path(None))

    def test_resolve_target_port_modes(self):
        # AUTO with 0 ports -> DISCONNECTED
        self.linker.selection_mode = "AUTO"
        self.linker.target_port = None
        port, mode, _err = self.linker.resolve_target_port([])
        self.assertIsNone(port)
        self.assertEqual(mode, "DISCONNECTED")

        # AUTO with 1 port -> connects to that port
        single_port = [{"device": "/dev/ttyACM2", "description": "CDC"}]
        port, mode, _err = self.linker.resolve_target_port(single_port)
        self.assertEqual(port, "/dev/ttyACM2")
        self.assertEqual(mode, "CONNECTING")

        # AUTO with 2+ ports -> asks user to pick (SELECT_PORT)
        multi_ports = [
            {"device": "/dev/ttyACM0", "description": "STLINK"},
            {"device": "/dev/ttyACM2", "description": "DEOS Bridge"},
        ]
        port, mode, _err = self.linker.resolve_target_port(multi_ports)
        self.assertIsNone(port)
        self.assertEqual(mode, "SELECT_PORT")

        # MANUAL with existing port
        self.linker.selection_mode = "MANUAL"
        self.linker.target_port = "/dev/ttyACM2"
        port, mode, _err = self.linker.resolve_target_port(multi_ports)
        self.assertEqual(port, "/dev/ttyACM2")
        self.assertEqual(mode, "CONNECTING")

        # MANUAL with missing port
        self.linker.target_port = "/dev/ttyUSB9"
        with patch.object(linker_mod.os.path, "exists", return_value=False):
            port, mode, _err = self.linker.resolve_target_port(multi_ports)
        self.assertIsNone(port)
        self.assertEqual(mode, "DISCONNECTED")

        # DISCONNECTED mode
        self.linker.selection_mode = "DISCONNECTED"
        self.linker.target_port = None
        port, mode, _err = self.linker.resolve_target_port(single_port)
        self.assertIsNone(port)
        self.assertEqual(mode, "DISCONNECTED")

    def test_handle_hardware_control_commands(self):
        fake_ports = [
            {"device": "/dev/ttyACM0", "description": "STLINK-V3"},
            {"device": "/dev/ttyACM2", "description": "DEOS Bridge"},
        ]

        # Valid select updates state and signals reconnect_event
        self.linker.reconnect_event.clear()
        self.linker.handle_hardware_control(
            json.dumps({"action": "select", "port": "/dev/ttyACM2", "baud": 230400}).encode("utf-8")
        )
        self.assertEqual(self.linker.selection_mode, "MANUAL")
        self.assertEqual(self.linker.target_port, "/dev/ttyACM2")
        self.assertEqual(self.linker.baud_rate, 230400)
        self.assertTrue(self.linker._port_change_requested)
        self.assertTrue(self.linker.reconnect_event.is_set())

        # Invalid path is ignored
        self.linker.reconnect_event.clear()
        self.linker.handle_hardware_control(
            json.dumps({"action": "select", "port": "/etc/passwd"}).encode("utf-8")
        )
        self.assertEqual(self.linker.target_port, "/dev/ttyACM2")
        self.assertFalse(self.linker.reconnect_event.is_set())

        # Scan refreshes ports and publishes hardware status payload
        with patch.object(linker_mod, "scan_serial_ports", return_value=fake_ports):
            self.linker.handle_hardware_control(json.dumps({"action": "scan"}).encode("utf-8"))

        hw_msgs = [json.loads(p[1]) for p in self.published_mqtt if p[0] == "telemetry/hardware"]
        self.assertTrue(len(hw_msgs) >= 1)
        latest = hw_msgs[-1]
        self.assertEqual(latest["selection_mode"], "MANUAL")
        self.assertEqual(latest["selected_port"], "/dev/ttyACM2")
        self.assertEqual(latest["available_ports"], fake_ports)

        # Auto command
        self.linker.reconnect_event.clear()
        self.linker.handle_hardware_control(json.dumps({"action": "auto", "baud": 115200}).encode("utf-8"))
        self.assertEqual(self.linker.selection_mode, "AUTO")
        self.assertIsNone(self.linker.target_port)
        self.assertEqual(self.linker.baud_rate, 115200)
        self.assertTrue(self.linker.reconnect_event.is_set())

        # Disconnect command
        self.linker.reconnect_event.clear()
        self.linker.handle_hardware_control(json.dumps({"action": "disconnect"}).encode("utf-8"))
        self.assertEqual(self.linker.selection_mode, "DISCONNECTED")
        self.assertIsNone(self.linker.target_port)
        self.assertTrue(self.linker.reconnect_event.is_set())


if __name__ == "__main__":
    unittest.main()

