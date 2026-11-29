' Silent launcher for the AEP tray controller.
' Window style 0 = hidden: no console window, no taskbar tile.
' All non-ASCII text is avoided; this file must stay ASCII-safe.
Option Explicit
Dim shell, fso, repo, script, pwsh, cmd

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
repo = fso.GetParentFolderName(WScript.ScriptFullName)
script = repo & "\scripts\aep-tray.ps1"

Function IsPwshExecutable(ByVal candidate)
  IsPwshExecutable = False
  If Len(candidate) = 0 Then Exit Function
  If LCase(fso.GetFileName(candidate)) <> "pwsh.exe" Then Exit Function
  IsPwshExecutable = fso.FileExists(candidate)
End Function

Function ResolvePwsh()
  Dim overridePath, candidates, candidate
  overridePath = shell.ExpandEnvironmentStrings("%AEP_PWSH%")
  If overridePath <> "%AEP_PWSH%" Then
    If IsPwshExecutable(overridePath) Then
      ResolvePwsh = overridePath
      Exit Function
    End If
  End If

  ' Prefer a machine installation, then the current user's execution alias.
  ' Do not hardcode a drive or assume the PowerShell 7 MSI layout exists.
  candidates = Array( _
    shell.ExpandEnvironmentStrings("%ProgramW6432%") & "\PowerShell\7\pwsh.exe", _
    shell.ExpandEnvironmentStrings("%ProgramFiles%") & "\PowerShell\7\pwsh.exe", _
    shell.ExpandEnvironmentStrings("%ProgramFiles%") & "\PowerShell\7-preview\pwsh.exe", _
    shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Microsoft\WindowsApps\pwsh.exe")
  For Each candidate In candidates
    If IsPwshExecutable(candidate) Then
      ResolvePwsh = candidate
      Exit Function
    End If
  Next
  ResolvePwsh = ""
End Function

pwsh = ResolvePwsh()

If Len(pwsh) = 0 Then
  MsgBox "PowerShell 7 (pwsh.exe) was not found. Set AEP_PWSH to an explicit pwsh.exe path.", 16, "AEP tray"
  WScript.Quit 1
End If
If Not fso.FileExists(script) Then
  MsgBox "Tray script not found: " & script, 16, "AEP tray"
  WScript.Quit 1
End If

cmd = """" & pwsh & """ -Sta -NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File """ & script & """"
shell.Run cmd, 0, False
Set shell = Nothing
Set fso = Nothing
