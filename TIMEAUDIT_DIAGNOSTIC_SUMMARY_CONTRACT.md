# TimeAudit diagnostic summary contract

TimeAudit owns telemetry collection and the read-only provider
`timeaudit_diagnostic_summary.py`. The provider supplies bounded historical
evidence for personal computer diagnosis; it does not diagnose causality and it
does not control the collector.

## Interface

```powershell
& E:\Projects\Tools\TimeAudit\.venv\Scripts\python.exe -B E:\Projects\Tools\TimeAudit\timeaudit_diagnostic_summary.py `
  --after-utc <exclusive-UTC-bound> `
  --until-utc <inclusive-UTC-bound>

# Quick relative window
& E:\Projects\Tools\TimeAudit\.venv\Scripts\python.exe -B E:\Projects\Tools\TimeAudit\timeaudit_diagnostic_summary.py --hours 3
```

With no bounds it reads the latest 24 hours. `--hours` is the fast path for a
relative window and cannot be combined with exact bounds. A request must be at most 168
hours. The command performs one aggregate-only query through `docker exec` and
the existing `audit-postgres` container, so the caller never receives or
provides a database password.

Successful output is `timeaudit.diagnostic-summary.v1` and includes:

- requested window, sample coverage, freshness, boundary gaps and the largest
  internal-or-boundary gap;
- aggregate CPU/GPU, memory, disk and network ranges;
- FPS uses non-overlapping RTSS or PresentMon counter windows entirely
  inside the request. The average divides `frame_count` by `covered_seconds`,
  including measured zero. Durations use monotonic seconds when available,
  otherwise the recorded endpoints. See [frame_minutes.sql](frame_minutes.sql).
  Independently recorded submissions can restore counts, never frame timing.
  Missing game windows stay null. Legacy multi-frame estimates are counted
  separately in `fps_estimated_samples` and supply the average only if no
  measured counter window exists. `mixed_estimate` flags their presence.
  `valid_frame_samples` counts usable rates, including confirmed zero.
  Frame-time spikes and rolling 1% Low use independent raw timing checks. A
  reciprocal can corroborate a frame duration but never supplies a rate.
- unioned active, idle, display-off, lock, sleep, foreground-hung, capture-unknown
  and collection-gap durations, plus uncovered and cross-state-overlap seconds;
- bounded threshold-occurrence signals and explicit interpretation limits;
- negative privacy flags proving that raw/private payload classes are absent.

Read the sample coverage and gaps before comparing signals. In `data_quality`,
`sample_coverage_pct` counts occupied one-second slots divided by requested
slots, expressed as a percentage. Slots start at the exclusive lower bound
and include their right edge. A final partial slot counts once. Repeated
samples in a slot cannot fill a hole elsewhere. The existing
`distinct_sample_seconds` counts calendar seconds. A fresh last sample can
follow a long gap. An uncovered interval can reflect sleep, power-off or
missing observations.

`cpu_full_load_occurrences` and `disk_full_load_occurrences` count readings
of exactly 100% before display rounding. The disk reading is the highest
active-time percentage among physical disks at that sample. The busiest
disk can change between samples. CPU usage and disk busy time each report
`full_load_pct_of_valid_samples` using their own valid sample count. With
no valid readings, the full-load count and percentage are null. A signal
records observations only. It cannot establish continuous saturation, a
duration or a cause. Disk latency remains a separate signal.

Memory readings report their own valid counts. Committed memory is in GiB.
The collector uses zero for unavailable commit readings, so those are
excluded. Page file usage is a percentage. The hard-page counter uses
Windows Pages Input/sec or the Page Reads/sec fallback. History does not
identify which counter supplied a reading. A high value alone cannot
establish memory exhaustion or hardware failure. Peaks can occur at
different times. User-space scheduler jitter does not measure kernel DPC
latency.

## Privacy and effects

The provider never returns raw samples, process names or paths, window titles,
command lines, remote addresses, credentials, or machine identifiers. It does
not call Grafana or PCConfig, write cursors/receipts, publish configuration,
start or restart Docker/TimeAudit, or mutate the database.

With `--live-output <JSON>` the same producer instead writes the project's small
website snapshot through `live_project_snapshot.py`; it selects counts, date
bounds and clipped interval unions, never clipboard payloads. The live snapshot
requires an exact 24-hour window and exports the peak working set in decimal MB.
It scans hardware once for sample coverage, gaps and peak memory, skipping frame
analysis while sharing the diagnostic interval unions and window boundaries.
The headline flags a timeout only when the process exceeds its deadline or
PostgreSQL explicitly reports a statement or lock timeout.
The diagnostic JSON reports the peak in MiB. `--live-static`
refreshes source size on the existing daily backup run. Its tracked snapshot
contains only source size; unchanged source retains its bytes and timestamps.
The same run writes slow exact counts (`hardware`, `lifecycle`, `registry`) and
the earliest activity/window dates to the configured runtime `retained_output`.
With `--land-live-output`, these measurements are saved before checking Git.
If the tracked snapshot has pending edits or the check is unavailable, the
static snapshot and its mirror stay untouched.
Both audience contracts read these facts and their measurement times from
`timeaudit.retained`, with the existing two-day freshness threshold. These exact
queries stay outside the live export's 35-second process bound.
The one-minute watchdog checks whether the last snapshot is still within
120 seconds. When due, an export has a 35-second process bound. The headline,
day history, activity counts, storage sizes and retention date use read-only
queries that can reuse the same local session. Both time windows use bound parameters. Missing
runtime support or configuration keeps the original container reader.
The headline and day history publish first. Successful activity, size and
retention reads publish together before local file reads, preserving each
source's observation time even if the final write cannot run.
The snapshot reads clipboard and dashboard files independently
of its bounded database reads. If an individual source fails, each audience
keeps its own last successful value and timestamp when available. Dashboard and
viewer definition dates come from the corresponding source files' Git history.
The viewer and both dashboard groups share one Git history read. If it fails,
the dashboard groups still read independently. Clipboard counts use event
metadata only, with the first and last event times taken from the existing index.
The private local snapshot alone keeps the file identity, last row number and
event ID alongside the observation time. The next read verifies the file, the
saved row and the matching count timestamps, then adds only newly appended
events. The anchor and counts share one read-only SQLite transaction. Row
numbers can have holes and event times can repeat. Missing or mismatched
evidence forces a full count. The cursor stays outside the displayed metrics
and both public copies.
Private paths and owner output locations come from ignored `live.local.json`
(a link to the private companion), or explicit `--live-config <JSON>`.
No new task or resident collector is installed. The regular diagnostic interface
above remains read-only and does not write a snapshot without this option.
Unchanged static values and source size retain the existing snapshot and times.

For the regular diagnostic read, missing Docker/PostgreSQL, a timeout or
invalid/oversized query output returns a bounded `status=unavailable` JSON
document and exit code 2. Invalid arguments return the same error form.

## Verification

```powershell
& .\.venv\Scripts\python.exe -B -m unittest -v test_timeaudit_diagnostic_summary.py
& .\.venv\Scripts\python.exe -B timeaudit_diagnostic_summary.py
# After committing source changes, with the private live.local.json available:
1..2 | ForEach-Object {
    & .\.venv\Scripts\python.exe -B timeaudit_diagnostic_summary.py --live-static --live-output docs\live.snapshot.json
    if ($LASTEXITCODE) { throw 'Static export failed' }
    if (git status --porcelain) { throw 'Static export dirtied the repository' }
}
```

## Additive quality and combined diagnosis

The v1 envelope includes data_quality: distinct sampling seconds, rapid adjacent samples, collector instance count, missing readings, legacy provenance, and observer-cost aggregates. Historical observer cost is the main process only, not total stack cost. FPS capture-state counts distinguish frames, idle, waiting and source failure. System_CollectionGap is an unknown observation gap, not confirmed sleep.

The collector adds measurement_quality, collector_instance_id and collector_sample_seq without rewriting old rows. Missing sensor readings remain null; a fresh LHM NVIDIA temperature list without a core Hot Spot sensor reports `gpu_hotspot_source=unsupported` rather than substituting Memory Junction. PostgreSQL is read-only with a 12-second statement timeout and 1-second lock timeout; the wrapper bounds the process to 14 seconds/output and rejects unexpected aggregate fields or numeric types. The single hardware aggregation reads exact samples for the requested window; `activity_system_hour` summarizes process activity, not these hardware and FPS fields.

The diagnostic `one_percent_low_fps_average` averages the rolling readings in
the hardware facts. Session `low_fps` and its first recorded date come from
the [smoothness history reader's frame distributions](ARCHITECTURE.md#游戏局内最低-1-与帧耗时分布).

PCConfig Get-ComputerStutterDiagnostic.ps1 combines history with native BLG, bounded Windows events and a short current snapshot only when appropriate. See DIAGNOSTICS_OPERATIONS.md for qualified interpreter paths, interpretation and backup verification levels.
