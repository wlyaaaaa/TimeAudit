import ctypes as ct
from ipaddress import ip_address, ip_network
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from public_network import PublicNetworkSampler, _Descriptor, _SNAP_LENGTH, _physical_adapters, _public_bytes


def measured_bytes(frame, captured, sending, on_link):
    # Feed the same descriptor and native callback used by the live sampler.
    s = PublicNetworkSampler()
    s._networks = {7: (b'card', on_link)}
    s._adapters = {(b'card', None, None, 1): on_link}
    s._open_counter()
    try:
        data = ct.create_string_buffer(40 + captured)
        data[12], data[14], data[16] = (4 if sending else 3), 1, 7
        ct.memmove(ct.addressof(data) + 40, frame, len(frame))
        desc = _Descriptor(ct.addressof(data), len(data), 0, 40, captured, 0, 0)
        s._on_event(None, None, 0)
        with (patch("public_network.monotonic", side_effect=[1., 2.]),
              patch("public_network._interface_bytes", side_effect=[
                  {b'card': (0, 0)}, {b'card': (captured - 14, captured - 14)},
              ])):
            s.sample()
            s._callbacks.packet(s._callbacks.context, ct.byref(desc))
            return s.sample()[0 if sending else 1]
    finally:
        s.close()


class PublicNetworkTest(unittest.TestCase):
    def test_online_physical_adapters_are_rediscovered(self):
        wired, wireless, virtual = [
            SimpleNamespace(index=index, flags=hardware, status=(1,), guid=bytes([index]) * 16,
                            description=str(index), mac_length=6, mac=bytes([index]) * 6)
            for index, hardware in ((19, 1), (11, 1), (34, 0))
        ]
        for wired_up, wireless_up, expected in ((True, False, {19}), (True, True, {19, 11}), (False, True, {11})):
            wired.status = (1 if wired_up else 2,)
            wireless.status = (1 if wireless_up else 2,)
            with self.subTest(expected=expected), patch("public_network._ip_table", side_effect=((wired, wireless, virtual), ())):
                # No route-table rows are needed to discover either physical outlet.
                self.assertEqual({guid[0] for guid, *_ in _physical_adapters()}, expected)

    def test_uses_remote_endpoint_and_excludes_lan(self):
        lan = (ip_network("2001:4860:1234::/64"),)
        for source, destination, sending, expected in (
            ("192.168.1.2", "1.1.1.1", True, 1500),
            ("1.1.1.1", "192.168.1.2", False, 1500),
            ("192.168.1.2", "192.168.1.3", True, 0),
            ("192.168.1.2", "198.18.0.1", True, 0),
            ("192.168.1.2", "100.64.1.1", True, 0),
            ("192.168.1.2", "224.0.0.251", True, 0),
            ("2606:4700::1111", "2001:4860:1234::1", False, 1500),
            ("2001:4860:1234::2", "2001:4860:1234::1", False, 0),
        ):
            left, right = ip_address(source), ip_address(destination)
            if left.version == 4:
                frame = bytes(12) + b"\x08\x00\x45\x00\x05\xdc" + bytes(8) + left.packed + right.packed
            else:
                frame = bytes(12) + b"\x86\xdd\x60\x00\x00\x00\x05\xb4\x06\x40" + left.packed + right.packed
            with self.subTest(peer=destination if sending else source):
                self.assertEqual(measured_bytes(frame, 1514, sending, lan), expected)

    def test_lan_burst_does_not_hide_public_traffic_or_inflate_upload(self):
        self.assertEqual(_public_bytes(1000, 1020, 180, False), 150)
        self.assertEqual(_public_bytes(6600000, 600000, 328000000, True), 6000000)
        self.assertEqual(_public_bytes(6600000, 8000000, 0, False), 0)
        self.assertIsNone(_public_bytes(1000, 0, 0, True))
        self.assertIsNone(_public_bytes(-1, 5, 5, False))

    def test_offloaded_ipv4_uses_observed_length_or_marks_clipping(self):
        frame = bytes(12) + b"\x08\x00\x45" + bytes(15) + ip_address("1.1.1.1").packed
        self.assertEqual(measured_bytes(frame, 114, True, ()), 100)
        # An offloaded WAN packet cannot spoil a physical byte count.
        self.assertEqual(measured_bytes(frame, _SNAP_LENGTH, True, ()), _SNAP_LENGTH - 14)
        lan = frame[:-4] + ip_address("192.168.1.3").packed
        self.assertEqual(measured_bytes(lan, 114, True, ()), 0)
        self.assertIsNone(measured_bytes(lan, _SNAP_LENGTH, True, ()))
