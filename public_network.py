"""Physical-interface public traffic from Windows Packet Monitor's in-memory stream."""

import ctypes as ct
from ctypes import wintypes
from functools import lru_cache
from ipaddress import ip_address, ip_network
import logging
import socket
import struct
from threading import Lock
from time import monotonic

_P, _U32, _U16, _U8, _U64 = ct.c_void_p, ct.c_uint32, ct.c_uint16, ct.c_uint8, ct.c_uint64
_SNAP_LENGTH = 9000
_RX, _TX = 3, 4
_ETHERNET, _WIFI, _IP = 1, 2, 3
_METADATA = struct.Struct("<4H4xI")  # From DirectionName through DropReason.


class _Source(ct.Structure):
    _fields_ = [
        ("kind", _U32), ("name", ct.c_wchar * 64), ("description", ct.c_wchar * 128),
        ("id", _U32), ("secondary", _U32), ("parent", _U32), ("present", _U32),
        ("detail", _U64 * 2),
    ]


class _Descriptor(ct.Structure):
    _fields_ = [
        ("data", _P), ("size", _U32), ("metadata", _U32), ("packet", _U32),
        ("length", _U32), ("lost_writes", _U32), ("lost_reads", _U32),
    ]


_Event = ct.WINFUNCTYPE(None, _P, _P, _U32)
_Packet = ct.WINFUNCTYPE(None, _P, ct.POINTER(_Descriptor))


class _StreamConfig(ct.Structure):
    _fields_ = [
        ("context", _P), ("event", _Event), ("packet", _Packet),
        ("buffer_multiplier", _U16), ("snap_length", _U16),
    ]


class _Interface(ct.Structure):  # MIB_IF_ROW2
    _fields_ = [
        ("luid", _U64), ("index", _U32), ("guid", _U8 * 16),
        ("alias", ct.c_wchar * 257), ("description", ct.c_wchar * 257),
        ("mac_length", _U32), ("mac", _U8 * 32), ("permanent_mac", _U8 * 32),
        ("medium", _U32 * 7),  # MTU, interface, tunnel, medium, physical medium, access, direction.
        ("flags", _U8), ("status", _U32 * 3), ("network_guid", _U8 * 16),
        ("connection_type", _U32), ("link_speeds_and_counters", _U64 * 20),
    ]


class _IpInterface(ct.Structure):  # MIB_IPINTERFACE_ROW, including 8-byte alignment.
    _fields_ = [
        ("family", _U16), ("luid", _U64), ("index", _U32), ("before_metric", _U8 * 128),
        ("metric", _U32), ("after_metric", _U8 * 14), ("disable_default_routes", _U8),
    ]


class _Route(ct.Structure):  # MIB_IPFORWARD_ROW2
    _fields_ = [
        ("luid", _U64), ("index", _U32),
        ("destination", _U32 * 7), ("prefix", _U8),  # SOCKADDR_INET, prefix bits.
        ("next_hop", _U32 * 7), ("site_prefix", _U8),
        ("lifetimes", _U32 * 2), ("metric", _U32), ("protocol", _U32), ("flags", _U8 * 4),
        ("age", _U32), ("origin", _U32),
    ]


def _ip_table(function, row_type, *args):
    table = _P()
    result = function(*args, ct.byref(table))
    if result:
        raise ct.WinError(result)
    try:
        count = _U32.from_address(table.value).value
        for row in (row_type * count).from_address(table.value + ct.alignment(row_type)):
            yield row
    finally:
        ct.windll.iphlpapi.FreeMibTable(table)


def _socket_address(raw):
    family = int.from_bytes(raw[:2], "little")
    return ip_address(raw[8:24] if family == socket.AF_INET6 else raw[4:8])


def _physical_adapters():
    iphlp = ct.windll.iphlpapi
    adapters = {}
    for row in _ip_table(iphlp.GetIfTable2, _Interface):
        if row.flags & 1 and row.status[0] == 1:  # HardwareInterface and IfOperStatusUp.
            mac = bytes(row.mac[:row.mac_length])
            adapters[(bytes(row.guid), mac)] = row.index
    prefixes = {index: set() for index in adapters.values()}
    metrics = {
        (row.index, row.family): row.metric
        for row in _ip_table(iphlp.GetIpInterfaceTable, _IpInterface, socket.AF_UNSPEC)
        if not row.disable_default_routes
    }
    defaults = {}
    for route in _ip_table(iphlp.GetIpForwardTable2, _Route, socket.AF_UNSPEC):
        if route.index not in prefixes:
            continue
        destination = _socket_address(bytes(route.destination))
        if route.prefix:
            if destination.is_global and not destination.is_multicast and _socket_address(bytes(route.next_hop)).is_unspecified:
                prefixes[route.index].add(ip_network((destination, route.prefix), strict=False))
            continue
        metric = metrics.get((route.index, route.destination[0] & 0xFFFF))
        if metric is not None and route.metric != 0xFFFFFFFF:
            candidate = (metric + route.metric, route.index)
            defaults[destination.version] = min(defaults.get(destination.version, candidate), candidate)
    versions = {}
    for version, (_, index) in defaults.items():
        versions.setdefault(index, set()).add(version)
    return {identity: (frozenset(versions[index]), frozenset(prefixes[index]))
            for identity, index in adapters.items() if index in versions}


@lru_cache(maxsize=2048)
def _public_peer(packed, on_link):
    peer = ip_address(packed)
    peer = getattr(peer, "ipv4_mapped", None) or peer
    return peer.is_global and not peer.is_multicast and not any(peer in subnet for subnet in on_link)


def _ip_packet(frame_type, header):
    if frame_type == _IP:
        return header, 0
    type_offset = 12
    if frame_type == _WIFI:
        control = int.from_bytes(header[:2], "little")
        if control & 0x0C != 0x08:  # Only 802.11 data frames carry IP.
            return b"", 0
        llc_offset = 30 if control & 0x0300 == 0x0300 else 24
        if control & 0x80:
            llc_offset += 6 if control & 0x8000 else 2
        if header[llc_offset:llc_offset + 6] != b"\xaa\xaa\x03\x00\x00\x00":
            return b"", 0
        type_offset = llc_offset + 6
    while header[type_offset:type_offset + 2] in (b"\x81\x00", b"\x88\xa8"):  # VLAN tags.
        type_offset += 4
    if header[type_offset:type_offset + 2] in (b"\x08\x00", b"\x86\xdd"):
        return header[type_offset + 2:], type_offset + 2
    return b"", 0


def _public_size(frame_type, header, captured, sending, versions, on_link):
    """Return IP bytes, or None if a classified public frame's length was truncated."""
    packet, offset = _ip_packet(frame_type, header)
    if not packet:
        return 0
    version = packet[0] >> 4
    if version == 4 and version in versions and len(packet) >= 20:
        peer = packet[16:20] if sending else packet[12:16]
        ip_size = int.from_bytes(packet[2:4], "big")
        min_size = 20
    elif version == 6 and version in versions and len(packet) >= 40:
        peer = packet[24:40] if sending else packet[8:24]
        ip_size = int.from_bytes(packet[4:6], "big") + 40
        min_size = 40
    else:
        return 0
    if not _public_peer(peer, on_link):
        return 0
    # LSOv2 can leave the IP length zero. Use the observed full L3 size when
    # available, and report a gap if PktMon clipped a public offload batch.
    observed = captured - offset
    if ip_size <= min_size and observed > max(min_size, 60 - offset):
        return observed if captured < _SNAP_LENGTH else None
    return max(ip_size, min_size)


class PublicNetworkSampler:
    """One native stream in TimeAudit. Refresh/close belong to the background worker."""

    def __init__(self):
        self._driver, self._session, self._stream = _P(), _P(), _P()
        self._dll = None
        self._adapters = self._networks = {}
        self._healthy = False
        self._next_refresh = 0.0
        self._error = None
        self._lock = Lock()
        self._totals = [0, 0, 0]
        self._baseline = None
        self._callbacks = _StreamConfig(None, _Event(self._on_event), _Packet(self._on_packet),
                                        10, _SNAP_LENGTH)

    def _call(self, name, types, *args, result=ct.c_long):
        function = getattr(self._dll, "PacketMonitor" + name)
        function.argtypes, function.restype = types, result
        status = function(*args)
        if status:
            raise OSError(f"PacketMonitor{name} (0x{status & 0xFFFFFFFF:08X})")

    def _sources(self, adapters):
        needed = ct.c_size_t()
        args = [_P, _U32, _U8, ct.c_size_t, ct.POINTER(ct.c_size_t), _P]
        self._call("EnumDataSources", args, self._driver, 1, False, 0, ct.byref(needed), None)
        buffer = ct.create_string_buffer(needed.value)
        self._call("EnumDataSources", args, self._driver, 1, False, len(buffer), ct.byref(needed), buffer)
        count = _U32.from_buffer(buffer).value
        for source in (ct.POINTER(_Source) * count).from_buffer(buffer, ct.sizeof(_P)):
            spec = source.contents
            if spec.parent:
                continue
            detail = bytes(spec.detail)
            for (guid, mac), networks in adapters.items():
                if (spec.present & 1 and detail == guid) or (
                    spec.present & 8 and len(mac) == 6 and detail[:6] == mac
                ):
                    yield source, networks
                    break

    def refresh(self):
        now = monotonic()
        if now < self._next_refresh:
            return
        self._next_refresh = now + (5.0 if self._healthy else 15.0)
        try:
            adapters = _physical_adapters()
            if self._healthy and adapters == self._adapters:
                return
            self.close()
            self._adapters = adapters
            if not adapters:
                raise OSError("no active physical default route")
            self._dll = ct.WinDLL("pktmonapi.dll")
            pp = ct.POINTER(_P)
            self._call("Initialize", [_U32, _P, pp], 0x10000, None, ct.byref(self._driver))
            self._call("CreateLiveSession", [_P, wintypes.LPCWSTR, pp],
                       self._driver, "TimeAudit Public Network", ct.byref(self._session))
            networks = {}
            for source, scope in self._sources(adapters):
                self._call("AddSingleDataSourceToSession", [_P, ct.POINTER(_Source)], self._session, source)
                networks[source.contents.id] = networks[source.contents.secondary] = scope
            if not networks:
                raise OSError("no Packet Monitor physical interfaces")
            self._networks = networks
            self._call("CreateRealtimeStream", [_P, ct.POINTER(_StreamConfig), pp],
                       self._driver, ct.byref(self._callbacks), ct.byref(self._stream))
            self._call("AttachOutputToSession", [_P, _P], self._session, self._stream)
            self._call("SetSessionActive", [_P, _U8], self._session, True)
            self._error = None
        except (OSError, AttributeError) as error:
            self.close()
            if str(error) != self._error:
                logging.getLogger(__name__).warning("Public network unavailable: %s", error)
                self._error = str(error)

    def _on_event(self, _context, _info, kind):
        with self._lock:
            if kind in (0, 1, 2):  # Started, stopped, fatal error.
                self._healthy = kind == 0
                self._baseline = None
            else:  # Windows detected a stream processing error or warning.
                self._totals[2] += 1

    def _on_packet(self, _context, descriptor):
        if not descriptor:
            with self._lock:
                self._totals[2] += 1
            return
        raw = descriptor.contents
        valid = (raw.data and raw.metadata + 12 + _METADATA.size <= raw.size
                 and raw.packet + raw.length <= raw.size and raw.length)
        if not valid or raw.lost_reads or raw.lost_writes:
            with self._lock:
                self._totals[2] += 1
        if not valid:
            return
        direction, kind, component, _edge, dropped = _METADATA.unpack(
            ct.string_at(raw.data + raw.metadata + 12, _METADATA.size)
        )
        networks = self._networks.get(component)
        # PktMon's NIC boundary uses Rx/Tx (edge 1 on this host). Filter and
        # protocol boundaries use In/Out, and switch boundaries use their own tags.
        if direction not in (_RX, _TX) or dropped or networks is None or kind not in (_ETHERNET, _WIFI, _IP):
            return
        header = ct.string_at(raw.data + raw.packet, min(raw.length, 84))
        size = _public_size(kind, header, raw.length, direction == _TX, *networks)
        if size is None:
            with self._lock:
                self._totals[2] += 1
        elif size:
            with self._lock:
                self._totals[0 if direction == _TX else 1] += size

    def reset(self):
        with self._lock:
            self._baseline = None

    def sample(self):
        with self._lock:
            now = monotonic()
            previous = self._baseline
            current = tuple(self._totals)
            healthy = self._healthy
            self._baseline = (now, current) if healthy else None
        if previous and healthy and current[2] == previous[1][2]:
            elapsed = now - previous[0]
            if elapsed > 0:
                return (current[0] - previous[1][0]) / elapsed, (current[1] - previous[1][1]) / elapsed
        return None, None

    def close(self):
        # Closing the output joins its callback thread. Don't hold _lock here.
        if self._stream:
            self._call("CloseRealtimeStream", [_P], self._stream, result=None)
        if self._session:
            self._call("CloseSessionHandle", [_P], self._session, result=None)
        if self._driver:
            self._call("Uninitialize", [_P], self._driver, result=None)
        self._driver, self._session, self._stream = _P(), _P(), _P()
        with self._lock:
            self._healthy = False
            self._baseline = None
