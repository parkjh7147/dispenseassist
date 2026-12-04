@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -m pip install -r requirements.txt
python -m pip install pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --windowed --name "조제검수_보조" --icon "assets\dispensing.ico" --paths "." --collect-submodules atc --collect-all certifi --hidden-import pystray._win32 --hidden-import PIL.ImageTk --add-data "web;web" --add-data "assets;assets" --add-data "reference;reference" --add-data "약품DB_입력템플릿.xlsx;." --add-data "약위치_입력템플릿.xlsx;." app.py

certutil -hashfile "dist\조제검수_보조.exe" SHA256 > "dist\조제검수_보조.exe.sha256.txt"

echo.
echo 빌드 완료: dist\조제검수_보조.exe
echo.
echo v5.1부터 EXE 하나만 프로그램 파일로 배포할 수 있습니다.
echo 실제 사용자 데이터는 EXE 옆 userdata 폴더에 분리 저장됩니다.
echo GitHub Release에는 조제검수_보조.exe와 조제검수_보조.exe.sha256.txt를 올리고 userdata는 절대 올리지 마세요.
pause
