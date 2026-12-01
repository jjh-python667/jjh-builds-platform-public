Option Explicit
Dim ws, fs, script, rc, mode, shell
Set ws = CreateObject("WScript.Shell")
Set fs = CreateObject("Scripting.FileSystemObject")
script = fs.BuildPath(fs.GetParentFolderName(WScript.ScriptFullName), "tools\start_18767.ps1")
If Not fs.FileExists(script) Then
  WScript.Quit 2
End If
shell = fs.BuildPath(ws.ExpandEnvironmentStrings("%SystemRoot%"), "System32\WindowsPowerShell\v1.0\powershell.exe")
If Not fs.FileExists(shell) Then
  WScript.Quit 3
End If
mode = ""
If WScript.Arguments.Named.Exists("Service") Then mode = " -Service"
rc = ws.Run("""" & shell & """ -NoProfile -NonInteractive -ExecutionPolicy Bypass -File """ & script & """" & mode, 0, True)
WScript.Quit rc
