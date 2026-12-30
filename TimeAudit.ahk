#Requires AutoHotkey v2.0
#SingleInstance Force
#Include %A_ScriptDir%\timeaudit_state.ahk

; Interactive desktop session required: Session 0 (S4U/service) breaks GetLastInputInfo() and GetForegroundWindow().
if (DllCall("kernel32\ProcessIdToSessionId", "UInt", DllCall("kernel32\GetCurrentProcessId", "UInt"), "UInt*", &sessionId := 0) && sessionId == 0) {
    try {
        DirCreate(A_ScriptDir "\log")
        FileAppend(A_NowUTC " TimeAudit.ahk refused to run in Session 0 (non-interactive)" Chr(10), A_ScriptDir "\log\telemetry.log")
    }
    ExitApp(2)
}

Persistent

; A scheduled launch can lower CPU, disk and memory priorities independently.
DllCall("SetPriorityClass", "Ptr", -1, "UInt", 0x20) ; NORMAL_PRIORITY_CLASS
DllCall("ntdll\NtSetInformationProcess", "Ptr", -1, "Int", 33, "UInt*", &ioNormal := 2, "UInt", 4)
DllCall("ntdll\NtSetInformationProcess", "Ptr", -1, "Int", 39, "UInt*", &memoryNormal := 5, "UInt", 4)

global logPath := "E:\Projects\Tools\TimeAudit\log\buffer.csv"
global ahkHeartbeatPath := "E:\Projects\Tools\TimeAudit\log\ahk_heartbeat"
global healthPath := A_ScriptDir . "\log\ahk_health.json"
global maxIdleTime := 120000
global lastGamepadInput := 0
global isScreenOff := false
global isLocked := false
global suspended := false
global captureErrors := 0
global captureFailing := false
global focus := {hwnd: 0, pid: 0, active: "null", process: "", sample: "", since: "", lockStarts: []}
DirCreate(A_ScriptDir . "\log")
global spool := TimeAuditSpool(logPath)
global tracker := TimeAuditState(ObjBindMethod(spool, "Write"), A_NowUTC, DllCall("GetTickCount64", "UInt64"))
global GUID_CONSOLE_DISPLAY_STATE := Buffer(16)
NumPut("UInt", 0x6FE69556, "UShort", 0x704A, "UShort", 0x47A0,
    "UChar", 0x8F, "UChar", 0x24, "UChar", 0xC2, "UChar", 0x8D,
    "UChar", 0x93, "UChar", 0x6F, "UChar", 0xDA, "UChar", 0x47,
    GUID_CONSOLE_DISPLAY_STATE)
global hPowerNotify := DllCall("RegisterPowerSettingNotification", "Ptr", A_ScriptHwnd, "Ptr", GUID_CONSOLE_DISPLAY_STATE, "UInt", 0, "Ptr")
global sessionNotify := DllCall("Wtsapi32\WTSRegisterSessionNotification", "Ptr", A_ScriptHwnd, "UInt", 0)
OnMessage(0x0218, WindowPowerEventHook)
OnMessage(0x02B1, SessionEventHook)
OnExit(SafeExitHandler)
SetTimer(SampleGamepadInput, 50)
SetTimer(CaptureActiveWindow, -2000, 1)

; AHK v2 equivalent of #MenuMaskKey vkE8.
A_MenuMaskKey := "vkE8"
global quickExe := "E:\Tools\TimeAuditQuickClipboard\QuickClipboard.exe"
EnsureQuickClipboard()
SetTimer(EnsureQuickClipboard, 30000)

#UseHook
^#b:: {
    static last := -3000
    tick := DllCall("GetTickCount64", "UInt64")
    if tick - last < 3000 {
        KeyWait("b")
        return
    }
    last := tick
    DllCall("GetSystemTimeAsFileTime", "Int64*", &stamp := 0)
    try Run('"' A_ScriptDir '\.venv\Scripts\pythonw.exe" -B -m diagnostics.stutter_blackbox --filetime ' stamp, A_ScriptDir, "Hide")
    catch {
        try FileAppend(A_NowUTC " blackbox launch failed" Chr(10), A_ScriptDir "\log\telemetry.log")
    }
    KeyWait("b")
}
#UseHook False

EnsureQuickClipboard() {
    global quickExe
    static lastLaunchTick := 0
    static nextAllowedTick := 0
    static rapidRestarts := 0
    if !FileExist(quickExe)
        return
    now := DllCall("GetTickCount64", "UInt64")
    if ProcessExist("QuickClipboard.exe") {
        if (lastLaunchTick && now - lastLaunchTick >= 60000)
            rapidRestarts := 0
        return
    }
    if (now < nextAllowedTick)
        return
    if (lastLaunchTick && now - lastLaunchTick < 90000)
        rapidRestarts += 1
    else
        rapidRestarts := 1
    lastLaunchTick := now
    nextAllowedTick := now + (rapidRestarts >= 3 ? 300000 : 30000)
    try Run('"' quickExe '"', A_ScriptDir)
    catch {
        try FileAppend(A_NowUTC " QuickClipboard launch failed" Chr(10), A_ScriptDir "\log\telemetry.log")
    }
}

SampleGamepadInput() {
    global lastGamepadInput, suspended
    static xinput := DllCall("LoadLibrary", "Str", A_WinDir "\System32\xinput1_4.dll", "Ptr")
    static getState := xinput ? DllCall("GetProcAddress", "Ptr", xinput, "AStr", "XInputGetState", "Ptr") : 0
    static state := Buffer(16), nextProbe := [0, 0, 0, 0]
    if (suspended || !getState)
        return
    now := DllCall("GetTickCount64", "UInt64")
    Loop 4 {
        if (now < nextProbe[A_Index])
            continue
        if DllCall(getState, "UInt", A_Index - 1, "Ptr", state, "UInt") {
            nextProbe[A_Index] := now + 1000
            continue
        }
        leftX := NumGet(state, 8, "Short"), leftY := NumGet(state, 10, "Short")
        rightX := NumGet(state, 12, "Short"), rightY := NumGet(state, 14, "Short")
        ; XInput's standard stick dead zones and trigger threshold filter resting noise.
        if (NumGet(state, 4, "UShort") || NumGet(state, 6, "UChar") > 30 || NumGet(state, 7, "UChar") > 30
            || leftX * leftX + leftY * leftY > 7849 ** 2 || rightX * rightX + rightY * rightY > 8689 ** 2) {
            lastGamepadInput := now
            return
        }
    }
}

CaptureActiveWindow() {
    global captureErrors, captureFailing
    Critical(true)
    ; Start the next two-second wait now so a slow flush doesn't add another wait.
    SetTimer(CaptureActiveWindow, -2000, 1)
    try {
        CaptureActiveWindowCore()
        captureFailing := false
    } catch {
        captureErrors += 1
        captureFailing := true
    }
    finally {
        WriteAhkHeartbeat()
        WriteAhkHealth()
        Critical(false)
    }
}

CaptureActiveWindowCore() {
    global tracker, isScreenOff, isLocked, suspended, maxIdleTime, lastGamepadInput, focus, captureFailing
    if suspended
        return
    activeHWND := isLocked ? 0 : DllCall("GetForegroundWindow", "Ptr")
    ; 2. 【层级漏斗状态机】动态判定当前这一秒电脑到底属于什么工时状态
    currentProcess := ""
    currentTitle := ""
    
    ; #UseHook 只装键盘钩子，A_TimeIdlePhysical 会忽略鼠标与 Sunshine/Moonlight 串流注入输入，
    ; 必须使用基于 GetLastInputInfo() 的 A_TimeIdle（勿改回 A_TimeIdlePhysical）。
    ; 键鼠（含串流）和手柄均无操作达到门槛后，再查音频豁免。
    isIdleState := (A_TimeIdle >= maxIdleTime
        && (!lastGamepadInput || DllCall("GetTickCount64", "UInt64") - lastGamepadInput >= maxIdleTime))
    if (!isLocked && isIdleState && IsSystemAudioPlaying()) {
        isIdleState := false
    }
    
    if (isLocked) {
        currentProcess := "System_LockScreen"
        currentTitle := "Windows session locked"
    }
    else if (isScreenOff) {
        currentProcess := "System_DisplayOff"
        currentTitle := "🖥️ 显示器已熄灭 / 操作系统处于伪睡眠或锁屏状态"
    } 
    else if (isIdleState) {
        currentProcess := "System_Idle"
        currentTitle := "用户暂离/无键鼠或手柄操作"
    } 
    else {
        currentProcess := "Idle"
        currentTitle := "屏幕无聚焦响应"
        try {
            if activeHWND {
                ; 🛡️【非阻塞内核预检】兼顾“数据采集”与“脚本防死锁”的双重诉求
                if DllCall("IsHungAppWindow", "Ptr", activeHWND, "Int") {
                    currentProcess := "System_Hung"
                    currentTitle := "⚠️ 聚焦应用卡死重置中(灰屏期)"
                } else {
                    ; 缓存密集型探测：大幅削减 WinGetProcessName 底层系统调用开销
                    currentProcess := WinGetProcessName(activeHWND)
                    currentTitle := WinGetTitle(activeHWND)
                    
                    ; 📊 操作系统底层组件状态清洗
                    if (currentProcess == "explorer.exe") {
                        currentTitle := (currentTitle == "") ? "Windows 桌面 / 壁纸层" : "文件管理器: " . currentTitle
                    } else if (currentProcess == "SystemSettings.exe") {
                        currentTitle := "Windows 系统设置中心"
                    } else if (currentProcess == "Taskmgr.exe") {
                        currentTitle := "Windows 任务管理器"
                    } else if (currentProcess == "cmd.exe" || currentProcess == "powershell.exe") {
                        currentTitle := "系统控制台终端: " . currentTitle
                    } else if (currentProcess == "LockApp.exe" || currentProcess == "LogonUI.exe") {
                        ; 精确清洗 Windows 锁屏阶段，防止锁屏后的数据污染
                        currentProcess := "System_LockScreen"
                        currentTitle := "🖥️ 操作系统处于锁屏/登录状态"
                    }
                }
            }
        } catch {
            currentProcess := "Unknown"
            currentTitle := "无法获取聚焦窗口"
        }
    }

    now := A_NowUTC
    sampled := now . "." . A_MSec
    tracker.Step(now, DllCall("GetTickCount64", "UInt64"), currentProcess, currentTitle)
    pid := 0
    if activeHWND
        DllCall("GetWindowThreadProcessId", "Ptr", activeHWND, "UInt*", &pid)
    active := (currentProcess = "Unknown" || currentProcess = "System_Hung") ? "null"
        : (pid && RegExMatch(currentProcess, "i)\.exe$") ? "true" : "false")
    if (captureFailing || focus.sample = "" || activeHWND != focus.hwnd || pid != focus.pid
        || active != focus.active || DateDiff(now, SubStr(focus.sample, 1, 14), "Seconds") > 6 || sampled < focus.sample)
        focus.since := sampled
    focus.hwnd := activeHWND, focus.pid := pid, focus.active := active, focus.sample := sampled
    focus.process := active = "true" ? currentProcess : ""
}

WriteAhkHeartbeat() {
    global ahkHeartbeatPath
    heartbeatTemp := ahkHeartbeatPath . "." . DllCall("GetCurrentProcessId") . ".tmp"
    try {
        if FileExist(heartbeatTemp)
            FileDelete(heartbeatTemp)
        FileAppend(A_NowUTC, heartbeatTemp, "UTF-8-RAW")
        FileMove(heartbeatTemp, ahkHeartbeatPath, 1)
    }
}

WriteAhkHealth() {
    global tracker, healthPath, captureErrors, captureFailing, spool, isLocked, isScreenOff, suspended, focus
    status := tracker.pending.Length || tracker.overflowStart != "" || captureFailing ? "degraded" : "healthy"
    ; A long lock still needs its original start if the foreground reader stalls.
    while (focus.lockStarts.Length && focus.lockStarts[1].ended != ""
        && DateDiff(A_NowUTC, focus.lockStarts[1].ended, "Seconds") > 15)
        focus.lockStarts.RemoveAt(1)
    locks := ""
    for item in focus.lockStarts
        locks .= (locks = "" ? "" : ",") . '"' . item.started . '"'
    ; 驾驶舱通知读这三项判断人在不在电脑前，见 PCConfig docs/runtime/cockpit-notify.md
    ; 保留键名 idle_physical_ms 兼容既有 schema；值必须取 A_TimeIdle（GetLastInputInfo），
    ; 避免 #UseHook 启用时丢失鼠标与 Sunshine/Moonlight 串流注入输入（勿改回 A_TimeIdlePhysical）。
    payload := '{"schema":"timeaudit.ahk-health.v1","state":"' . status
        . '","idle_physical_ms":' . A_TimeIdle
        . ',"locked":' . (isLocked ? "true" : "false")
        . ',"lock_starts_utc":[' . locks . ']'
        . ',"screen_off":' . (isScreenOff ? "true" : "false")
        . ',"focus_sample_utc":"' . (captureFailing || suspended ? "" : focus.sample)
        . '","focus_since_utc":"' . focus.since
        . '","focus_pid":' . focus.pid . ',"focus_active":' . focus.active
        . ',"focus_process":"' . focus.process . '"'
        . ',"pending_events":' . tracker.pending.Length
        . ',"pending_chars":' . tracker.pendingChars
        . ',"write_failures":' . tracker.writeFailures
        . ',"overflow_events":' . tracker.overflowEvents
        . ',"clock_adjustments":' . tracker.clockAdjustments
        . ',"capture_errors":' . captureErrors
        . ',"committed_until_utc":"' . tracker.committedUntil
        . '","published_segments":' . spool.sequence . '}'
    temp := healthPath . ".tmp"
    try {
        if FileExist(temp)
            FileDelete(temp)
        FileAppend(payload, temp, "UTF-8-RAW")
        FileMove(temp, healthPath, 1)
    }
}

; Kept for source consumers: new records are UTC, including across timezone changes.
GetUtcOffsetSuffix() => "+0000"

WindowPowerEventHook(wParam, lParam, *) {
    Critical(true)
    global tracker, suspended, isScreenOff, GUID_CONSOLE_DISPLAY_STATE
    if (wParam = 4) { ; PBT_APMSUSPEND is evidence, a timer stall is not.
        tracker.Step(A_NowUTC, DllCall("GetTickCount64", "UInt64"), "System_Sleep", "Windows suspend notification")
        suspended := true
    } else if (wParam = 18 || wParam = 7) {
        tracker.Step(A_NowUTC, DllCall("GetTickCount64", "UInt64"), "", "")
        suspended := false
        SetTimer(CaptureActiveWindow, -1, 1)
    } else if (wParam = 0x8013 && lParam) {
        if (NumGet(lParam, 0, "UInt64") = NumGet(GUID_CONSOLE_DISPLAY_STATE, 0, "UInt64")
            && NumGet(lParam, 8, "UInt64") = NumGet(GUID_CONSOLE_DISPLAY_STATE, 8, "UInt64")
            && NumGet(lParam, 16, "UInt") >= 4)
            isScreenOff := NumGet(lParam, 20, "UInt") = 0
    }
    return true
}

SessionEventHook(wParam, *) {
    global isLocked, suspended, focus
    Critical(true)
    if ((wParam != 7 && wParam != 8) || isLocked = (wParam = 7))
        return
    isLocked := wParam = 7
    if isLocked
        focus.lockStarts.Push({started: A_NowUTC . "." . A_MSec, ended: ""})
    else if focus.lockStarts.Length
        focus.lockStarts[-1].ended := A_NowUTC
    if suspended
        return
    ; A lock and its unlock can both occur between ordinary two-second samples.
    CaptureActiveWindow()
}

SafeExitHandler(ExitReason, *) {
    Critical(true)
    global tracker, hPowerNotify, sessionNotify, focus
    SetTimer(EnsureQuickClipboard, 0)
    SetTimer(SampleGamepadInput, 0)
    SetTimer(CaptureActiveWindow, 0)
    tracker.Finish(A_NowUTC, DllCall("GetTickCount64", "UInt64"))
    focus.sample := ""
    WriteAhkHealth()
    if hPowerNotify
        DllCall("UnregisterPowerSettingNotification", "Ptr", hPowerNotify)
    if sessionNotify
        DllCall("Wtsapi32\WTSUnRegisterSessionNotification", "Ptr", A_ScriptHwnd)
    return 0
}

IsSystemAudioPlaying() {
    static IID_IAudioMeterInformation := "{C02216F6-8C67-4B5B-9D00-D008E73E0064}"
    static audioMeter := ""
    static tickCount := 0
    try {
        tickCount++
        ; 每 30 次调用（约 60 秒）强行清空一次句柄，确保音频输出物理设备切换时完美重连自愈
        if (tickCount > 30) {
            audioMeter := ""
            tickCount := 0
        }

        if (audioMeter == "") {
            rawPtr := SoundGetInterface(IID_IAudioMeterInformation)
            if (rawPtr) {
                ; 包装为 IUnknown (13) 智能 COM 包装器，由 AHK 垃圾回收器自动回收，避免引用计数泄露
                audioMeter := ComValue(13, rawPtr)
            }
        }
        if (audioMeter) {
            peak := 0.0
            ; 接口索引 3 对应 IAudioMeterInformation::GetPeakValue 
            ComCall(3, audioMeter, "float*", &peak)
            return peak > 0.001
        }
    } catch {
        audioMeter := ""
        tickCount := 0
    }
    return false
}
