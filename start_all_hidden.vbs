' Hidden launcher for TimeAudit_AutoStart.
' WindowStyle=0 keeps the batch file from opening a foreground console.
Dim fso, here, shell, exitCode
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
Set shell = CreateObject("WScript.Shell")
' The logon trigger also fires for the computer MCP's AI background desktop, a
' loopback RDP session (client name = this computer) that is logged off after
' use and would kill this start (0x40010004). Skip it.
If InAiChildSession() Then WScript.Quit 0
StartBootCounters
exitCode = shell.Run("cmd.exe /c """ & here & "\start_all.bat""", 0, True)
WScript.Quit exitCode

' Cover Python cold start with native Windows counters. Only main.py submits samples.
Sub StartBootCounters()
    Dim bootFile, env
    On Error Resume Next
    If Not fso.FolderExists(here & "\log") Then fso.CreateFolder here & "\log"
    bootFile = here & "\log\boot-" & fso.GetTempName
    Set env = shell.Environment("PROCESS")
    env("TIMEAUDIT_BOOT_FILE") = bootFile
    shell.Run "%ComSpec% /d /c """"%SystemRoot%\System32\typeperf.exe"" ""\Memory\Available Bytes"" ""\Processor(_Total)\% Processor Time"" -sc 120 >""" & bootFile & """""", 0, False
End Sub

' The computer MCP's AI background desktop is a loopback RDP session whose client
' name is this computer. Windows runs logon tasks there too and logs it off after
' use, killing whatever started there. Find this script's own process by command
' line (WMI, no extra process) and check its session. Unsure means run.
Function InAiChildSession()
    Dim process, client, seen, i, line, match
    InAiChildSession = False
    If LCase(shell.ExpandEnvironmentStrings("%SESSIONNAME%")) = "console" Then Exit Function
    seen = False
    On Error Resume Next
    For Each process In GetObject("winmgmts:\\.\root\cimv2").ExecQuery( _
            "SELECT SessionId, CommandLine FROM Win32_Process WHERE Name='wscript.exe' OR Name='cscript.exe'")
        line = LCase(process.CommandLine & "")
        match = InStr(line, LCase(WScript.ScriptFullName)) > 0
        For i = 0 To WScript.Arguments.Count - 1
            If InStr(line, LCase(WScript.Arguments(i))) = 0 Then match = False
        Next
        If match Then
            client = ""
            client = CreateObject("WScript.Shell").RegRead("HKCU\Volatile Environment\" & process.SessionId & "\CLIENTNAME")
            Err.Clear
            If process.SessionId = 0 Or LCase(client) <> LCase(CreateObject("WScript.Network").ComputerName) Then Exit Function
            seen = True
        End If
    Next
    InAiChildSession = seen
End Function
