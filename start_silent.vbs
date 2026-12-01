' CAMPUS Watcher - start in background without a console window.
' The web panel opens automatically in your default browser.
' To stop it: end the pythonw.exe process in Task Manager,
' or run stop.bat if present.

On Error Resume Next
Dim sh, fso
Set sh  = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
sh.CurrentDirectory = fso.GetParentFolderName(WScript.ScriptFullName)

' Prefer the bundled no-install runtime (python\pythonw.exe) when present.
If fso.FileExists(sh.CurrentDirectory & "\python\pythonw.exe") Then
    sh.Run "python\pythonw.exe campus_watcher.py", 0, False
Else
    sh.Run "pythonw campus_watcher.py", 0, False
End If

If Err.Number <> 0 Then
    Err.Clear
    sh.Run "python campus_watcher.py", 7, False
End If

If Err.Number <> 0 Then
    MsgBox "Could not start Python. Please install Python 3.8+ from https://www.python.org/downloads/ and check 'Add Python to PATH'.", 16, "CAMPUS Watcher"
End If
