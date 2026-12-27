"""Physical unicast counters minus LAN traffic. No per-packet Python or disk I/O."""

import ctypes as ct
from ctypes import wintypes
from functools import lru_cache
from ipaddress import ip_address, ip_network
import logging
import socket
from pathlib import Path
from threading import Lock
from time import monotonic

_P, _U32, _U16, _U8, _U64 = ct.c_void_p, ct.c_uint32, ct.c_uint16, ct.c_uint8, ct.c_uint64
_SNAP_LENGTH = 128  # IP headers supply the length without filling the ring with payloads.
_PeerTotals = ct.WINFUNCTYPE(ct.c_int, _U16, _P, _U8, _U64, _U64, _U8)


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


class _Route(ct.Structure):  # MIB_IPFORWARD_ROW2
    _fields_ = [
        ("luid", _U64), ("index", _U32),
        ("destination", _U32 * 7), ("prefix", _U8),  # SOCKADDR_INET, prefix bits.
        ("next_hop", _U32 * 7), ("site_prefix", _U8),
        ("lifetimes_metric_protocol", _U32 * 4), ("flags", _U8 * 4),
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
    """Discover online hardware interfaces and their on-link prefixes."""
    iphlp = ct.windll.iphlpapi
    adapters = []
    for row in _ip_table(iphlp.GetIfTable2, _Interface):
        if row.flags & 1 and row.status[0] == 1:  # HardwareInterface and IfOperStatusUp.
            mac = bytes(row.mac[:row.mac_length])
            adapters.append((bytes(row.guid), mac, row.description, row.index))
    prefixes = {index: set() for *_, index in adapters}
    for route in _ip_table(iphlp.GetIpForwardTable2, _Route, socket.AF_UNSPEC):
        if route.index in prefixes and route.prefix and _socket_address(bytes(route.next_hop)).is_unspecified:
            destination = _socket_address(bytes(route.destination))
            if destination.is_global and not destination.is_multicast:
                prefixes[route.index].add(ip_network((destination, route.prefix), strict=False))
    return {identity: frozenset(prefixes[identity[-1]]) for identity in adapters}


def _interface_bytes(adapters):
    totals = {}
    for guid, _, _, index in adapters:
        row = _Interface(index=index)
        status = ct.windll.iphlpapi.GetIfEntry2(ct.byref(row))
        if status:
            raise ct.WinError(status)
        if bytes(row.guid) != guid or row.status[0] != 1:
            raise OSError("network adapter changed")
        c = row.link_speeds_and_counters
        # NDIS unicast octets include the Ethernet header, IP sizes do not.
        totals[guid] = (c[16] - 14 * c[12], c[8] - 14 * c[3])
    return totals


def _public_bytes(total, local, public, incomplete):
    """Charge only the NIC's unicast delta. Estimate the LAN part on the same clock."""
    if total < 0:
        return None
    if not total:
        return 0
    if not (local or public):
        # A complete interval without IP frames (e.g. ARP) has no public traffic.
        return None if incomplete else 0
    if public > total and local <= total:
        # Outbound indications can exceed physical output by orders of magnitude.
        # Discard that implausible public count and use the measured LAN bytes.
        return total - local
    # Normalize the measured LAN share to the NIC interval. A few packets
    # straddling the boundary must not wipe out a small concurrent upload.
    return total * public / (local + public)


@lru_cache(maxsize=2048)
def _local_peer(packed, on_link):
    peer = ip_address(packed)
    peer = getattr(peer, "ipv4_mapped", None) or peer
    return not peer.is_multicast and (not peer.is_global or any(peer in subnet for subnet in on_link))


@lru_cache(maxsize=1)
def _counter_library():
    lib = ct.WinDLL(str(Path(__file__).with_name("TimeAuditNetwork.dll")))
    lib.create_counter.argtypes, lib.create_counter.restype = [], _P
    lib.destroy_counter.argtypes, lib.destroy_counter.restype = [_P], None
    lib.take_totals.argtypes = [_P, _PeerTotals]
    lib.take_totals.restype = ct.c_int
    return lib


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
        self._baseline = None
        self._missed = False
        self._callbacks = None
        self._receive = _PeerTotals(self._receive_totals)

    def _receive_totals(self, component, peer, width, up, down, clipped):
        source = self._networks.get(component)
        if source is None:
            return 0
        guid, networks = source
        if _local_peer(ct.string_at(peer, width), networks):
            bucket = self._local[guid]
            self._clipped |= clipped
        else:
            bucket = self._public[guid]
        bucket[0] += up
        bucket[1] += down
        return 1

    def _open_counter(self):
        lib = _counter_library()
        packet = _Packet(("count_packet", lib))
        callbacks = _StreamConfig(None, _Event(self._on_event), packet, 10, _SNAP_LENGTH)
        callbacks.context = lib.create_counter()
        if not callbacks.context:
            raise OSError("Could not allocate network counters")
        self._callbacks = callbacks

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
        sources = (ct.POINTER(_Source) * count).from_buffer(buffer, ct.sizeof(_P))
        roots = [src for src in sources if not src.contents.parent]
        for (guid, mac, description, _), networks in adapters.items():
            for source in roots:
                spec = source.contents
                detail = bytes(spec.detail)
                if (spec.present & 1 and detail == guid) or (
                    spec.present & 8 and len(mac) == 6 and detail[:6] == mac
                ):
                    break
            else:
                # A randomized Wi-Fi MAC can differ from the one PktMon saved.
                matches = [src for src in roots if src.contents.description == description]
                if len(matches) != 1:
                    raise OSError("no unique Packet Monitor source for active network adapter")
                source = matches[0]
            roots.remove(source)
            yield source, (guid, networks)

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
            self._dll = ct.WinDLL("pktmonapi.dll")
            pp = ct.POINTER(_P)
            self._call("Initialize", [_U32, _P, pp], 0x10000, None, ct.byref(self._driver))
            self._call("CreateLiveSession", [_P, wintypes.LPCWSTR, pp],
                       self._driver, "TimeAudit Public Network", ct.byref(self._session))
            networks = {}
            for source, card in self._sources(adapters):
                self._call("AddSingleDataSourceToSession", [_P, ct.POINTER(_Source)], self._session, source)
                networks[source.contents.id] = networks[source.contents.secondary] = card
            if not networks:
                raise OSError("no Packet Monitor physical interfaces")
            self._networks = networks
            self._open_counter()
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
                self._missed = True

    def reset(self):
        with self._lock:
            self._baseline = None

    def sample(self):
        try:
            adapters = self._adapters
            counters = _interface_bytes(adapters)
        except OSError:
            self.reset()
            return None, None
        with self._lock:
            if not self._callbacks or not self._healthy or adapters is not self._adapters:
                return None, None
            now, previous = monotonic(), self._baseline
            self._baseline = (now, counters)
            missed, self._missed = self._missed, False
            self._local = {guid: [0, 0] for guid in counters}
            self._public = {guid: [0, 0] for guid in counters}
            self._clipped = 0
            quality = _counter_library().take_totals(self._callbacks.context, self._receive)
            if not quality or not previous or now <= previous[0]:
                return None, None
            old = previous[1]
            if not counters or counters.keys() != old.keys():
                return None, None
            rates = [0., 0.]
            for guid, row in counters.items():
                for i in (0, 1):
                    delta = row[i] - old[guid][i]
                    amount = _public_bytes(delta, self._local[guid][i], self._public[guid][i],
                                           missed or quality == 2)
                    if self._clipped & (1 << i) or amount is None:
                        rates[i] = None
                    elif rates[i] is not None:
                        rates[i] += amount / (now - previous[0])
            return tuple(rates)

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
            if self._callbacks:
                _counter_library().destroy_counter(self._callbacks.context)
                self._callbacks = None
