#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

#include "PluginInterface.h"

#ifdef TIMEAUDIT_NO_CRT_STARTUP
extern "C" { int _fltused = 0; }
#endif

namespace {
constexpr wchar_t mapping_name[] = L"Local\\TimeAudit.LiveMetrics.v2";
constexpr uint64_t max_age_ms = 3500;
constexpr wchar_t missing[] = L"--";

enum Metric {
    Upload, Download, Cpu, Memory, CpuClock, CpuPower, GpuClock, GpuPower,
    GpuMemoryClock, CpuTemperature, GpuTemperature, Ping, MetricCount
};

struct Snapshot {
    uint64_t timestamp_ms;
    double values[MetricCount];
};

struct Mapping {
    uint32_t sequence;
    uint32_t padding;
    Snapshot snapshot;
};

static_assert(sizeof(Mapping) == 112 && offsetof(Mapping, snapshot) == 8);

// The monitor thread updates the snapshot. TrafficMonitor draws on its UI thread.
SRWLOCK snapshot_lock = SRWLOCK_INIT;
Snapshot latest{};

Snapshot ReadSnapshot() {
    HANDLE mapping = OpenFileMappingW(FILE_MAP_READ, FALSE, mapping_name);
    if (!mapping) return {};

    auto* view = static_cast<const volatile Mapping*>(
        MapViewOfFile(mapping, FILE_MAP_READ, 0, 0, sizeof(Mapping)));
    CloseHandle(mapping);
    if (!view) return {};

    Snapshot snapshot{};
    for (int attempt = 0; attempt < 3; ++attempt) {
        const uint32_t seq = view->sequence;
        if (seq & 1)
            continue;
        MemoryBarrier();
        snapshot.timestamp_ms = view->snapshot.timestamp_ms;
        for (int i = 0; i < MetricCount; ++i)
            snapshot.values[i] = view->snapshot.values[i];
        MemoryBarrier();
        if (seq == view->sequence)
            break;
        snapshot.timestamp_ms = 0;
    }
    UnmapViewOfFile(const_cast<const Mapping*>(view));
    return snapshot;
}

class Row final : public IPluginItem {
public:
    constexpr Row(const wchar_t* id, const wchar_t* name, const wchar_t* prefix,
                  const wchar_t* sample, Metric metric)
        : id_(id), name_(name), prefix_(prefix), sample_(sample), metric_(metric) {}

    const wchar_t* GetItemId() const override { return id_; }
    const wchar_t* GetItemName() const override { return name_; }
    const wchar_t* GetItemLableText() const override { return L""; }
    const wchar_t* GetItemValueSampleText() const override { return sample_; }

    const wchar_t* GetItemValueText() const override {
        AcquireSRWLockShared(&snapshot_lock);
        const uint64_t timestamp = latest.timestamp_ms;
        const double value = latest.values[metric_];
        ReleaseSRWLockShared(&snapshot_lock);

        const uint64_t now = GetTickCount64();
        if (!timestamp || now < timestamp || now - timestamp > max_age_ms || !_finite(value))
            return Format(L"%ls--");

        switch (metric_) {
        case Upload:
        case Download:
            if (value >= 1e9)
                return Format(L"%ls%.2f GB/s", value / 1e9);
            if (value >= 1e6)
                return Format(L"%ls%.2f MB/s", value / 1e6);
            if (value >= 1e3)
                return Format(L"%ls%.0f KB/s", value / 1e3);
            return Format(L"%ls%.0f B/s", value);
        case Cpu:
        case Memory:
            return Format(L"%ls%.0f%%", value);
        case CpuClock:
        case GpuClock:
            return Format(L"%ls%.2f GHz", value / 1e3);
        case GpuMemoryClock:
            return Format(L"%ls%.1f GHz", value / 1e3);
        case CpuPower:
        case GpuPower:
            return Format(L"%ls%.0f W", value);
        case CpuTemperature:
        case GpuTemperature:
            return Format(L"%ls%.0f°C", value);
        case Ping:
            return Format(L"%ls%.0f ms", value);
        case MetricCount:
            return missing;
        }
        return missing;
    }

private:
    const wchar_t* Format(const wchar_t* format, double value = 0) const {
        return _snwprintf_s(text_, _countof(text_), _TRUNCATE, format, prefix_, value) > 0
            ? text_ : missing;
    }

    const wchar_t* id_;
    const wchar_t* name_;
    const wchar_t* prefix_;
    const wchar_t* sample_;
    Metric metric_;
    mutable wchar_t text_[64]{};
};

constinit Row rows[] = {
    {L"timeaudit.upload", L"上传", L"↑ ", L"↑ 99.00 MB/s", Upload},
    {L"timeaudit.download", L"下载", L"↓ ", L"↓ 99.00 MB/s", Download},
    {L"timeaudit.ping", L"网络延迟", L"延迟 ", L"延迟 200 ms", Ping},
    {L"timeaudit.cpu", L"CPU 占用", L"CPU ", L"CPU 100%", Cpu},
    {L"timeaudit.cpu_clock", L"CPU 频率", L"", L"5.70 GHz", CpuClock},
    {L"timeaudit.cpu_power", L"CPU 功耗", L"", L"200 W", CpuPower},
    {L"timeaudit.gpu_clock", L"显卡频率", L"显卡 ", L"显卡 2.80 GHz", GpuClock},
    {L"timeaudit.gpu_power", L"显卡功耗", L"", L"400 W", GpuPower},
    {L"timeaudit.gpu_memory_clock", L"显存频率", L"显存 ", L"显存 14.0 GHz", GpuMemoryClock},
    {L"timeaudit.memory", L"内存占用", L"内存 ", L"内存 100%", Memory},
    {L"timeaudit.cpu_temp", L"CPU 温度", L"CPU ", L"CPU 100°C", CpuTemperature},
    {L"timeaudit.gpu_temp", L"显卡温度", L"显卡 ", L"显卡 100°C", GpuTemperature},
};

class TimeAuditPlugin final : public ITMPlugin {
public:
    IPluginItem* GetItem(int index) override {
        return index >= 0 && index < static_cast<int>(_countof(rows)) ? &rows[index] : nullptr;
    }

    void DataRequired() override {
        Snapshot snapshot = ReadSnapshot();
        AcquireSRWLockExclusive(&snapshot_lock);
        latest = snapshot;
        ReleaseSRWLockExclusive(&snapshot_lock);
    }

    const wchar_t* GetInfo(PluginInfoIndex index) override {
        constexpr const wchar_t* info[] = {
            L"TimeAudit", L"TimeAudit 实时数据", L"TimeAudit", L"", L"2.0", L""
        };
        return index >= 0 && index < TMI_MAX ? info[index] : L"";
    }
};

constinit TimeAuditPlugin plugin;
}

extern "C" __declspec(dllexport) ITMPlugin* TMPluginGetInstance() {
    return &plugin;
}
