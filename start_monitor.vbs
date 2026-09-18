' start_monitor.vbs - startup-folder launcher for Battery Monitor.
' Just kicks off start_all.ps1 hidden; all real logic lives in the PowerShell
' script (robust pythonw discovery, stop/start, tunnel, email).
Set WshShell = CreateObject("WScript.Shell")
strDir = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
WshShell.Run "powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & strDir & "\start_all.ps1""", 0, False
