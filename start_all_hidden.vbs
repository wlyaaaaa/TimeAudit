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
exitCode = shell.Run("cmd.exe /c """ & here & "\start_all.bat""", 0, True)
WScript.Quit exitCode

' The computer MCP's AI background desktop is a loopback RDP session whose client
' name is this computer. Windows runs logon tasks there too and logs it off after
' use, killing whatever started there. Find this script's own process by command
' line (WMI, no extra process) and check its session. Unsure means run.
Function InAiChildSession()
    Dim process, client, seen, i, line, match
    InAiChildSession = False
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
