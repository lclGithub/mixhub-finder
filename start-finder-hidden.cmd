@echo off
setlocal
set "ROOT=F:\opencode\mixhub-finder"
set "PY=F:\opencode\hkbrigge\.tools\python312\python.exe"
if not exist "%PY%" set "PY=python"
if not exist "%ROOT%\data" mkdir "%ROOT%\data"
powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 'http://127.0.0.1:8895/api/health'; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; exit 1"
if not errorlevel 1 exit /b 0
powershell -NoProfile -Command "Start-Process -FilePath '%PY%' -ArgumentList '-u','-X','utf8','server.py' -WorkingDirectory '%ROOT%' -WindowStyle Hidden -RedirectStandardOutput '%ROOT%\data\finder.out.log' -RedirectStandardError '%ROOT%\data\finder.err.log'"
exit /b 0
