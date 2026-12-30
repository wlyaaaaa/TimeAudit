# Upstream Source & Local Patches

- **Upstream repository**: `ayangweb/EcoPaste`
- **Upstream version / commit**: `v2.4.1` (`9d44a06`)
- **Upstream license**: Apache-2.0 (see `LICENSE` and `NOTICE` in this directory)

## Local Thin-Fork Patches (TimeAudit Integration)

1. **Win32 PasswordCenter & secret exclusion (`internal/native/windows/clipboard.go`, `internal/clipboard/secrets.go`, `internal/clipboard/secrets_timeaudit.go`)**:
   - Checks `ExcludeClipboardContentFromMonitorProcessing`, `Clipboard Viewer Ignore`, and `CanIncludeInClipboardHistory == 0` BEFORE reading any clipboard payload (allowing `CanUploadToCloudClipboard == 0`).
   - Ports TimeAudit's BitLocker recovery key (8×6 digits), explicit `password=`/`passwd:`/`secret=`/`token=`/`api_key=` assignment patterns, Google `AIza` / shorter vendor prefixes, and standalone high-entropy password heuristic into `ContainsSecret`.
2. **Owner UX & hotkey defaults (`internal/shortcut/scope.go`, `internal/settings/settings.go`, `internal/settings/shortcuts.go`, `cmd/ecopaste/nsgo.yaml`, `internal/native/windows/keystroke.go`, `internal/native/windows/panel_focus.go`, `internal/desktopui/panel_list.go`, `internal/desktopui/panel_keys.go`, `internal/desktopui/panel_search_keys.go`, `internal/desktopapp/run.go`, `internal/app/appearance.go`)**:
   - Default global hotkey `Control+Alt+V`; `WinV = false` (native `Win+V` untouched); `AutoPaste = singleClickPaste`; `Sensitive.Handling = skip`; `AutoStart = false`; `AutoCheckUpdate = false`; `Language = zh-CN`; `Theme = light` (unset/unknown themes also default to `AppearanceLight`, while `"dark"` / `"auto"` remain selectable in Settings); `#00A650` primary accent.
   - Bounded modifier-release wait (up to 350ms, polling `GetAsyncKeyState` every 10ms for Ctrl/Alt/Shift/LWin/RWin) before `SendInput(Ctrl+V)` in `SendPaste()`, failing closed if Alt or Win remains held.
   - Disables manual upstream update checks (`onCheckUpdates = nil`, `checkUpdates = nil`) so the patched TimeAudit build cannot be overwritten by an upstream binary.
   - Ensures CJK IME real-activation focus restoration always runs when closing, and suspends `KeyAlways` shortcuts (`Esc`, `Backspace`, `Delete`, `Up`/`Down`, `PageUp`/`PageDown`, `Enter` submit) during active IME composition in search, group-name, and note inputs.
3. **E-drive private storage & first-run read-only seed (`internal/storage/base_windows.go`, `internal/desktopapp/windows_seed.go`)**:
   - Windows storage resolution: `ECOPASTE_HOME` → `PERSONALOS_CLIPBOARD_DATA_ROOT\ecopaste` → `clipboard_history_data_root` from `E:\PCConfig\registries\password_center_machine.json` + `\ecopaste` → `%LOCALAPPDATA%\PersonalOS\ClipboardHistory\ecopaste`.
   - One-time non-destructive read-only seed (`?mode=ro&immutable=0`) of up to 60 pinned + recent text/image items (including pinned images) from sibling `..\clipboard_history.sqlite3` on first active personal lease (guarded by `.timeaudit-seed-v1.done` marker and `dataMu`).
4. **Personal-data lock gate (`internal/native/windows/personal_lease.go`, `internal/desktopapp/windows_personal_lock.go`, `internal/desktopapp/windows_backup.go`, `internal/desktopui/panel_personal_lock.go`)**:
   - Enforces PCConfig `pcconfig.personal-environment-state.v9` unlocked lease (boot time + wall clock + monotonic `QueryPerformanceCounter` clock) with no env-var bypasses.
   - Clears visible rows, preview, search results, groups, and overlays immediately on lock/expiry; disables toolbar/group/settings private actions and backup export/import/data-dir actions while locked; offers an in-panel "解锁个人资料" trigger calling `Invoke-SecretBroker.ps1 -Action VerifyPersonalEnvironment`.
5. **Cross-device transfer bridge (`internal/desktopapp/windows_transfer.go`, `internal/desktopui/panel_transfer.go`, `internal/desktopui/panel_footer.go`, `internal/desktopui/panel_row_menu.go`)**:
   - Invokes `clipboard_history.quick_transfer` over stdin/stdout JSON (never argv) with `CREATE_NO_WINDOW`, 120s timeout, and pre/post lease re-validation.
   - Adds compact `发给笔记本`, `发给手机`, and `取手机新图` actions to the panel footer and row context menu with toast status feedback.
