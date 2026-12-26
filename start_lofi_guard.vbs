Option Explicit

Dim shell, fso, baseDir, scriptPath, pythonw, candidate, candidates, runCommand
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
scriptPath = baseDir & "\lofi_guard.py"
If Not fso.FileExists(scriptPath) Then
    MsgBox "lofi_guard.py was not found.", vbExclamation, "LofiGuard"
    WScript.Quit 1
End If

' Prefer a base Python pythonw.exe over the copy inside .venv (see README).
pythonw = FindPythonw("3.11")
If pythonw = "" Then pythonw = FindPythonw("3.12")

If pythonw = "" Then
    candidates = Array( _
        shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python311\pythonw.exe", _
        shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python312\pythonw.exe")
    For Each candidate In candidates
        If fso.FileExists(candidate) Then
            pythonw = candidate
            Exit For
        End If
    Next
End If

If pythonw = "" Then
    candidates = Array( _
        shell.ExpandEnvironmentStrings("%WINDIR%") & "\pyw.exe", _
        shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Launcher\pyw.exe")
    For Each candidate In candidates
        If fso.FileExists(candidate) Then
            pythonw = candidate
            Exit For
        End If
    Next
End If

If pythonw = "" Then
    MsgBox "No Python 3.11/3.12 pythonw.exe was found. Install Python 3.11 or run: python lofi_guard.py --install-autostart", vbExclamation, "LofiGuard"
    WScript.Quit 1
End If

If LCase(fso.GetFileName(pythonw)) = "pyw.exe" Then
    runCommand = """" & pythonw & """ -3.11 """ & scriptPath & """ --tray"
Else
    runCommand = """" & pythonw & """ """ & scriptPath & """ --tray"
End If
shell.Run runCommand, 0, False

Function FindPythonw(version)
    Dim roots, root, exePath, candidatePath
    roots = Array( _
        "HKCU\SOFTWARE\Python\PythonCore\" & version & "\InstallPath", _
        "HKLM\SOFTWARE\Python\PythonCore\" & version & "\InstallPath", _
        "HKLM\SOFTWARE\WOW6432Node\Python\PythonCore\" & version & "\InstallPath")
    FindPythonw = ""
    On Error Resume Next
    For Each root In roots
        Err.Clear
        exePath = shell.RegRead(root & "\ExecutablePath")
        If Err.Number = 0 And Len(exePath) > 0 Then
            candidatePath = fso.GetParentFolderName(exePath) & "\pythonw.exe"
            If fso.FileExists(candidatePath) Then
                FindPythonw = candidatePath
                Exit Function
            End If
        End If
        Err.Clear
        candidatePath = shell.RegRead(root & "\")
        If Err.Number = 0 And Len(candidatePath) > 0 Then
            candidatePath = candidatePath & "pythonw.exe"
            If fso.FileExists(candidatePath) Then
                FindPythonw = candidatePath
                Exit Function
            End If
        End If
    Next
    On Error GoTo 0
End Function
