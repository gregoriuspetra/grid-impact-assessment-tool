@echo off
echo Building GIAT (Grid Impact Assessment Tool) standalone executable...
"C:\Program Files\WindowsApps\PythonSoftwareFoundation.Python.3.12_3.12.2800.0_x64__qbz5n2kfra8p0\python3.12.exe" -m PyInstaller --clean --noconfirm GIAT.spec
if %ERRORLEVEL% NEQ 0 (
    echo Build failed!
    pause
    exit /b %ERRORLEVEL%
)
echo Build succeeded! Executable is at dist\GIAT\GIAT.exe
pause
