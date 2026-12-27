// Windows x64. Build from the repository root with MinGW-w64:
// g++ -std=c++17 -O2 -shared -static -s -Wl,--no-insert-timestamp public_network.cpp -o TimeAuditNetwork.dll
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <array>
#include <cstdint>
#include <cstring>
#include <map>
#include <new>

#define API extern "C" __declspec(dllexport)

// PACKETMONITOR_STREAM_DATA_DESCRIPTOR from PacketMonitorCreateRealtimeStream.
struct Descriptor {
    const uint8_t *data;
    uint32_t size, meta, packet, length, missedWrites, missedReads;
};
struct Bytes { uint64_t up = 0, down = 0; uint8_t clipped = 0; };
using Address = std::array<uint8_t, 16>;
using Peer = std::pair<uint16_t, std::pair<uint8_t, Address>>;
struct Batch {
    std::map<Peer, Bytes> totals;
    bool missed = false;
};
struct Counter { SRWLOCK lock = SRWLOCK_INIT; Batch batch; };

API Counter *create_counter() { return new (std::nothrow) Counter; }
API void destroy_counter(Counter *c) { delete c; }

static unsigned be16(const uint8_t *p) { return (p[0] << 8) | p[1]; }
static uint16_t le16(const uint8_t *p) { return p[0] | (p[1] << 8); }

// Keep only the component, remote IP and byte totals. Never call Python on
// the PktMon reader thread, even on the first packet of a new connection.
static void add(Batch &batch, const Descriptor *d) {
    if (!d || !d->data || d->meta > d->size || d->size - d->meta < 28 ||
        d->packet > d->size || !d->length || d->length > d->size - d->packet) {
        batch.missed = true;
        return;
    }
    // The loss count refers to earlier packets, not this valid descriptor.
    if (d->missedWrites || d->missedReads) batch.missed = true;
    const auto *m = d->data + d->meta;
    unsigned dir = le16(m + 12), kind = le16(m + 14);
    if ((dir != 3 && dir != 4) || le16(m + 24) || le16(m + 26)) return;
    bool tx = dir == 4;
    const auto *p = d->data + d->packet;
    unsigned n = d->length, off = 0;
    if (kind != 3) {  // Ethernet, 802.11 data with LLC/SNAP, or raw IP.
        unsigned type = 12;
        if (kind == 1 && (p[0] & 1)) return;  // NIC totals exclude multicast/broadcast.
        if (kind == 2) {
            if (n < 2 || (p[0] & 12) != 8) return;
            unsigned llc = (p[1] & 3) == 3 ? 30 : 24;
            if (p[0] & 128) llc += (p[1] & 128) ? 6 : 2;
            if (n < llc + 6 || memcmp(p + llc, "\xaa\xaa\x03\0\0\0", 6)) return;
            type = llc + 6;
        } else if (kind != 1) return;
        while (n >= type + 2 && (be16(p+type) == 0x8100 || be16(p+type) == 0x88a8)) type += 4;
        if (n < type + 2 || (be16(p+type) != 0x0800 && be16(p+type) != 0x86dd)) return;
        off = type + 2;
    }
    if (n <= off) return;
    p += off;
    unsigned version = p[0] >> 4, observed = n - off;
    bool v4 = version == 4;
    unsigned minimum = v4 ? 20 : 40;
    if ((!v4 && version != 6) || observed < minimum) return;
    if (v4 ? (p[16] & 0xf0) == 0xe0 : p[24] == 255) return;
    uint8_t width = v4 ? 4 : 16;
    Address addr{};
    memcpy(addr.data(), p + (v4 ? 12 : 8) + (tx ? width : 0), width);
    auto &bytes = batch.totals[{le16(m + 16), {width, addr}}];
    unsigned size = v4 ? be16(p + 2) : be16(p + 4) + 40;
    if (size <= minimum) {
        size = minimum;
        if (observed > minimum && n > 60) {
            // Zero IP length is possible with send offload. A truncated
            // LAN batch is a gap, never a 128-byte upload.
            if (n >= 128) bytes.clipped |= tx ? 1 : 2;
            size = observed;
        }
    }
    (tx ? bytes.up : bytes.down) += size;
}

API void WINAPI count_packet(Counter *c, const Descriptor *d) {
    AcquireSRWLockExclusive(&c->lock);
    try { add(c->batch, d); }
    catch (const std::bad_alloc &) { c->batch.missed = true; }
    ReleaseSRWLockExclusive(&c->lock);
}

using Receive = int (WINAPI *)(uint16_t, const uint8_t *, uint8_t, uint64_t, uint64_t, uint8_t);
API int take_totals(Counter *c, Receive receive) {
    Batch ready;
    AcquireSRWLockExclusive(&c->lock);
    ready.totals.swap(c->batch.totals);
    ready.missed = c->batch.missed;
    c->batch.missed = false;
    ReleaseSRWLockExclusive(&c->lock);
    for (const auto &[peer, bytes] : ready.totals) {
        const auto &[width, addr] = peer.second;
        if (!receive(peer.first, addr.data(), width, bytes.up, bytes.down, bytes.clipped)) return 0;
    }
    return ready.missed ? 2 : 1;  // 0: invalid source, 1: complete, 2: partial
}
