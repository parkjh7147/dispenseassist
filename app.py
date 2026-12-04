import os
import sys


def hide_console_window():
    """python.exe/콘솔형 EXE로 실행해도 Windows 콘솔창을 즉시 숨긴다."""
    if os.name != 'nt':
        return
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass


hide_console_window()

from atc.app_core import ATCApplication

if __name__ == '__main__':
    ATCApplication().run()
