' ============================================================
' Personal Workbench - Silent windowless launcher (proxy mode)
' Runs local_server.py via pythonw without any console window
' Logs are saved to logs\local_server.log
' ============================================================
Option Explicit

Dim sh, fso, baseDir, cmd
Set sh  = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = baseDir
cmd = "pythonw """ & baseDir & "\local_server.py"" --mode proxy --open"
sh.Run cmd, 0, False
