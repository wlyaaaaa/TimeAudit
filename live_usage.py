"""Read the evidence the live usage page needs, without rewriting old activity rows."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess


def read_idle_threshold_seconds():
    """Read the configured keyboard/mouse idle threshold from the collector."""
    try:
        source = Path(__file__).with_name('TimeAudit.ahk').read_text('utf-8-sig')
    except (OSError, UnicodeError):
        return None
    match = re.search(r'^[ \t]*global[ \t]+maxIdleTime[ \t]*:=[ \t]*([1-9][0-9]*)[ \t]*(?:;[^\n]*)?$', source, re.MULTILINE)
    return int(match[1]) / 1000 if match else None

def read_focus(query, start, end, grafana_sql):
    # Use the Grafana panel's CTEs as the single definition. Public and owner
    # page reads need no window title; return coverage even with zero sessions.
    core, boundary, _ = grafana_sql.partition("\n-- TimeAudit live focus result\n")
    if not boundary:
        raise ValueError("usage_focus_source_requires_updated_dashboard")
    core = core.replace("$__timeFrom()", ":'after_utc'").replace("$__timeTo()", ":'until_utc'")
    return query(core + """
SELECT jsonb_build_object(
  'rule', (SELECT to_jsonb(focus_contract) FROM focus_contract),
  'recorded_to', (SELECT max(e) FROM clipped WHERE app NOT IN ('unknown','idle','system_collectiongap')),
  'rows', COALESCE((SELECT jsonb_agg(s ORDER BY s."from" DESC) FROM
    (SELECT "from", "to", seconds, programs FROM focus_rows) s), '[]'::jsonb));
""", start, end)[0]


def _windows_power_events(start, end):
    def utc(t):
        return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    script = r"""
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$ErrorActionPreference='Stop'
$power="((Provider[@Name='Microsoft-Windows-Kernel-General'] and (EventID=12 or EventID=13)) or (Provider[@Name='Microsoft-Windows-Kernel-Power'] and (EventID=41 or EventID=42 or EventID=107 or EventID=506 or EventID=507)) or (Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1))"
function Read-PowerEvents($times, $options) {
  try { Get-WinEvent -LogName System -FilterXPath "*[System[TimeCreated[$times] and $power]]" @options }
  catch { if ($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound*') { throw } }
}
$events = @(Read-PowerEvents "@SystemTime >= 'START' and @SystemTime <= 'END'" @{})
# An edge can fall between a sleep/shutdown and its resume/boot. Keep a
# second neighbor for the unclean-boot or wake-time record accompanying it.
$events += @(Read-PowerEvents "@SystemTime < 'START'" @{MaxEvents=2})
$events += @(Read-PowerEvents "@SystemTime > 'END'" @{Oldest=$true;MaxEvents=2})
try { $oldest=Get-WinEvent -LogName System -Oldest -MaxEvents 1 }
catch { if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*') { $oldest=$null } else { throw } }
$rows=@(foreach ($e in $events) {
  $data = ([xml]$e.ToXml()).Event.EventData.Data
  $name = switch ($e.Id) { 12 {'StartTime'} 13 {'StopTime'} }
  $at = ($data | Where-Object Name -eq $name).InnerText
  $row = @{id=$e.Id; at=($at ?? $e.TimeCreated.ToUniversalTime().ToString('o'))}
  if ($e.Id -eq 41) { $row.bugcheck = [uint32](($data | Where-Object Name -eq 'BugcheckCode').InnerText) }
  if ($e.Id -eq 1) {
    $row.sleep_at = ($data | Where-Object Name -eq 'SleepTime').InnerText
    $row.wake_at = ($data | Where-Object Name -eq 'WakeTime').InnerText
  }
  $row
})
$retained = if ($oldest) { $oldest.TimeCreated.ToUniversalTime().ToString('o') }
$crashes = @(if (@($rows | Where-Object { $_.bugcheck -gt 0 }).Count) {
  # DUMP_HEADER64: only the signature, stop code and system time leave this read.
  $config = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\CrashControl' -ErrorAction SilentlyContinue
  $dirs = @("$env:SystemRoot\Minidump", $config.MinidumpDir) | Where-Object { $_ } | Select-Object -Unique
  $files = @(foreach ($dir in $dirs) {
    Get-ChildItem -LiteralPath ([Environment]::ExpandEnvironmentVariables($dir)) -Filter '*.dmp' -File -ErrorAction SilentlyContinue
  })
  $full = $config.DumpFile ?? "$env:SystemRoot\MEMORY.DMP"
  $files += @(Get-Item -LiteralPath ([Environment]::ExpandEnvironmentVariables($full)) -ErrorAction SilentlyContinue)
  foreach ($file in $files) {
    $stream = $null
    try {
      $stream = [IO.File]::OpenRead($file.FullName)
      $header = [byte[]]::new(0xfb0)
      $stream.ReadExactly($header)
      if ([Text.Encoding]::ASCII.GetString($header, 0, 8) -eq 'PAGEDU64') {
        @{at=[datetime]::FromFileTimeUtc([BitConverter]::ToInt64($header, 0xfa8)).ToString('o'); bugcheck=[BitConverter]::ToUInt32($header, 0x38)}
      }
    } catch [IO.IOException], [UnauthorizedAccessException], [ArgumentOutOfRangeException] {
      continue
    } finally { if ($stream) { $stream.Dispose() } }
  }
})
$log='Microsoft-Windows-TerminalServices-LocalSessionManager/Operational'
$logins=@()
try {
  $first=(Get-WinEvent -LogName $log -Oldest -MaxEvents 1).TimeCreated
  $boots=@($rows | Where-Object { $_.id -eq 12 -and [datetimeoffset]$_.at -ge $first })
  if ($boots.Count) {
    $logins=@(Get-WinEvent -FilterHashtable @{LogName=$log; Id=21; StartTime=($boots.at | Sort-Object | Select-Object -First 1)} |
      Where-Object { $_.Properties[2].Value -in '本地','LOCAL' } | ForEach-Object { $_.TimeCreated.ToUniversalTime().ToString('o') })
  }
} catch { $logins=@() }
ConvertTo-Json -Compress -InputObject @{events=$rows; retained_from=$retained; crashes=$crashes; logins=$logins}
""".replace('START', utc(start)).replace('END', utc(end))
    result = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
                            check=True, capture_output=True, encoding="utf-8", timeout=15,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(result.stdout)


def _sleep_evidence(rows, events, start, end):
    exact, matched, pending, sleeps, wakes = [], [], {}, set(), set()
    wake_boundaries = []
    left, right = start.timestamp(), end.timestamp()
    boots = [at.timestamp() for at, identity in events if identity in (12, 13, 41)]
    for row in rows:
        if row["id"] == 1:
            try:
                sleep, wake = (datetime.fromisoformat(row[k]) for k in ("sleep_at", "wake_at"))
                if sleep.tzinfo is None or wake.tzinfo is None:
                    raise ValueError("unqualified sleep timestamps")
                a, b = sleep.timestamp(), wake.timestamp()
                if not 0 < a < b:
                    raise ValueError("invalid recorded sleep bounds")
            except (KeyError, TypeError, ValueError):
                b = datetime.fromisoformat(row["at"]).timestamp()
                wakes.add(b)
            else:
                if any(a < stamp < b for stamp in boots):
                    continue
                if left < b and a < right:
                    exact.append((a, b))
                    sleeps.add(a)
                    wakes.add(b)
            # A wake outside the window still closes an earlier sleep. Event 1
            # may be logged late, so prefer its recorded WakeTime.
            wake_boundaries.append(b)
    for at, identity in events:
        stamp = at.timestamp()
        if identity in (42, 506):
            pending[identity] = stamp
            sleeps.add(stamp)
        elif identity in (107, 507):
            a = pending.pop({107: 42, 507: 506}[identity], None)
            if a is not None and a < stamp and not any(a < wake < stamp for wake in wake_boundaries):
                matched.append((a, stamp))
            wakes.add(stamp)
        elif identity in (12, 13, 41):
            pending.clear()
    intervals = exact + [(a, b) for a, b in matched if not any(a < y and b > x for x, y in exact)]
    spans = []
    for a, b in sorted((max(a, left), min(b, right)) for a, b in intervals if a < right and b > left):
        if spans and a <= spans[-1][1]:
            spans[-1] = spans[-1][0], max(b, spans[-1][1])
        else:
            spans.append((a, b))
    return dict(sleep_spans=spans, sleep_points=sorted(t for t in sleeps if left <= t <= right),
                wake_points=sorted(t for t in wakes if left <= t <= right))


def read_power(start, end, read=_windows_power_events):
    """Return window-clipped power evidence, or None if the System log cannot be read."""
    try:
        data = read(start, end)
        rows = data["events"]
        retained = datetime.fromisoformat(data["retained_from"]) if data["retained_from"] else None
        events = sorted({(datetime.fromisoformat(r["at"].replace("Z", "+00:00")), r["id"])
                         for r in rows})
        bugchecks = {datetime.fromisoformat(r["at"].replace("Z", "+00:00")): r["bugcheck"] for r in rows if r.get("bugcheck")}
        crashes = [(datetime.fromisoformat(r["at"].replace("Z", "+00:00")), r["bugcheck"]) for r in data.get("crashes", ())]
        if (retained is not None and retained.tzinfo is None) or any(at.tzinfo is None for at, _ in events + crashes):
            return None
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        return None
    spans, crash_spans, markers = [], [], []
    stop = boot = previous_boot = None
    for at, identity in events:
        if identity == 13:
            stop = at
        elif identity == 41:
            # Kernel-Power reports a restart, usually just after its kernel start event.
            restart = boot if boot is not None and (at - boot).total_seconds() <= 120 else at
            prior = previous_boot if restart == boot else boot
            if prior is not None and at in bugchecks:
                failed_at = max((t for t, code in crashes if code == bugchecks[at] and prior <= t < restart), default=None)
                if failed_at is not None:
                    crash_spans.append((failed_at.timestamp(), restart.timestamp()))
            if boot is None or (at - boot).total_seconds() > 120:
                markers.append(at.timestamp())
                previous_boot = boot
                stop, boot = None, at
            elif spans and spans[-1][1] == boot.timestamp():
                # The last stop was logged, but the following boot refutes a clean shutdown.
                spans.pop()
                markers.append(boot.timestamp())
        elif identity == 12:
            if stop is not None and stop < at:
                spans.append((stop.timestamp(), at.timestamp()))
            else:
                markers.append(at.timestamp())
            previous_boot, stop, boot = boot, None, at
    coverage = dict(status="complete" if retained is not None and retained <= start else "retention_insufficient",
                    retained_from=retained.timestamp() if retained is not None else None,
                    window_from=start.timestamp(), window_to=end.timestamp())
    left, right = coverage["window_from"], coverage["window_to"]
    restarts = set(markers) | {b for _, b in spans}
    pre_login = []
    pending_boot = None
    logins = [(datetime.fromisoformat(at), 21) for at in data.get("logins", ())]
    for at, identity in sorted(events + logins):
        if identity == 12:
            pending_boot = at.timestamp()
        elif identity in (13, 21):
            if identity == 21 and pending_boot is not None and max(left, pending_boot) < min(right, at.timestamp()):
                pre_login.append((max(left, pending_boot), min(right, at.timestamp())))
            pending_boot = None
    return dict(pre_login_spans=pre_login, spans=[(max(a, left), min(b, right)) for a, b in spans if a < right and b > left],
                crash_spans=[(max(a, left), min(b, right)) for a, b in crash_spans if a < right and b > left],
                markers=[t for t in markers if left <= t <= right],
                restart_points=sorted(t for t in restarts if left <= t <= right),
                coverage=coverage, **_sleep_evidence(rows, events, start, end))


def apply_power(segments, power):
    """Fill unknown time with paired Windows power evidence."""
    if not power:
        return segments
    spans = sorted([(a, b, "关机离线", "windows_power") for a, b in power["spans"]]
                   + [(a, b, "关机离线", "windows_bugcheck") for a, b in power.get("crash_spans", ())]
                   + [(a, b, "睡眠", "windows_power") for a, b in power.get("sleep_spans", ())])
    if not spans:
        return segments
    result, i = [], 0
    for segment in segments:
        start, end = segment["start"], segment["end"]
        while i < len(spans) and spans[i][1] <= start:
            i += 1
        if segment["state"] is not None:
            result.append(segment)
            continue
        for left, right, state, basis in spans[i:]:
            if left >= end:
                break
            a, b = max(start, left), min(end, right)
            if a >= b:
                continue
            if a > start:
                result.append(dict(segment, start=start, end=a))
            result.append(dict(start=a, end=b, state=state, basis=basis))
            start = b
        if start < end:
            result.append(dict(segment, start=start, end=end))
    return result
