@echo off
REM Builds dist\AudiobookCleaner\AudiobookCleaner.exe and a zip to share.
setlocal
cd /d "%~dp0"
where py >nul 2>nul || (echo Python not found. Install Python 3.14 from python.org. & exit /b 1)
if not exist venv (py -3.14 -m venv venv || exit /b 1)
set PY=venv\Scripts\python.exe
%PY% -m pip install -q --disable-pip-version-check -r requirements.txt || exit /b 1
%PY% assets\make_version_info.py || exit /b 1
%PY% -m PyInstaller --noconfirm --clean --windowed --onedir --name AudiobookCleaner ^
  --icon assets\icon.ico --version-file version_info.txt --add-data "assets;assets" ^
  --collect-all customtkinter --collect-all tkinterdnd2 --collect-data certifi app.py || exit /b 1
copy /y LICENSE dist\AudiobookCleaner\LICENSE.txt >nul || exit /b 1
del selftest.txt 2>nul
start /wait "" dist\AudiobookCleaner\AudiobookCleaner.exe --selftest "%CD%\selftest.txt"
findstr /x "ok" selftest.txt >nul 2>nul || (echo The built app failed its self-test: & type selftest.txt & exit /b 1)
%PY% -c "import shutil,version; print('Done:', shutil.make_archive('dist/AudiobookCleaner-v'+version.APP_VERSION+'-windows','zip','dist','AudiobookCleaner'))" || exit /b 1
endlocal
