from ipaddress import ip_address, ip_network
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from public_network import _ETHERNET, _SNAP_LENGTH, _physical_adapters, _public_size


class PublicNetworkTest(unittest.TestCase):
    def test_online_physical_adapters_are_rediscovered(self):
        wired, wireless, virtual = [
            SimpleNamespace(index=index, flags=hardware, status=(1,), guid=bytes([index]) * 16,
                            mac_length=6, mac=bytes([index]) * 6)
            for index, hardware in ((19, 1), (11, 1), (34, 0))
        ]
        for wired_up, wireless_up, expected in ((True, False, {19}), (True, True, {19, 11}), (False, True, {11})):
            wired.status = (1 if wired_up else 2,)
            wireless.status = (1 if wireless_up else 2,)
            with self.subTest(expected=expected), patch("public_network._ip_table", side_effect=((wired, wireless, virtual), ())):
                # No route-table rows are needed to discover either physical outlet.
                self.assertEqual({guid[0] for guid, _ in _physical_adapters()}, expected)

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
                self.assertEqual(_public_size(_ETHERNET, frame, 1514, sending, lan), expected)

    def test_offloaded_ipv4_uses_observed_length_or_marks_clipping(self):
        frame = bytes(12) + b"\x08\x00\x45" + bytes(15) + ip_address("1.1.1.1").packed
        self.assertEqual(_public_size(_ETHERNET, frame, 4014, True, ()), 4000)
        self.assertIsNone(_public_size(_ETHERNET, frame, _SNAP_LENGTH, True, ()))
