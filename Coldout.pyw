"""Opens Coldout in its own window, without a console. The Desktop shortcut runs this.

Closing the window stops Coldout. The window is Microsoft Edge's "app" window (part of Windows): no tabs,
no address bar. Without Edge, Coldout opens in the default browser instead.
If Coldout can't start, a message says so; details are in data/coldout.log.
"""
import ctypes
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))


def tell(message: str) -> None:
    ctypes.windll.user32.MessageBoxW(0, message, "Coldout", 0x30)


def write_output_to_log() -> None:
    """Without a console there is nowhere to print, so errors go to a file."""
    from app.config import SETTINGS_FILE
    log = SETTINGS_FILE.parent / "coldout.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    too_big = log.exists() and log.stat().st_size > 1_000_000
    sys.stdout = sys.stderr = open(log, "w" if too_big else "a", encoding="utf-8", buffering=1)


def edge() -> Path | None:
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        path = Path(base or "") / "Microsoft/Edge/Application/msedge.exe"
        if base and path.exists():
            return path
    return None


def open_window(url: str) -> None:
    browser = edge()
    if browser:
        subprocess.Popen([str(browser), f"--app={url}", "--window-size=1280,800"])
    else:
        webbrowser.open(url)


def show_open_window() -> bool:
    """Bring a Coldout window that is already open to the front."""
    import win32con
    import win32gui
    found = []

    def check(handle, _):
        # In a browser tab the title goes on after "Coldout" (" - Brave"), so only our own window matches.
        if (win32gui.IsWindowVisible(handle) and win32gui.GetClassName(handle) == "Chrome_WidgetWin_1"
                and win32gui.GetWindowText(handle).endswith("· Coldout")):
            found.append(handle)

    win32gui.EnumWindows(check, None)
    if not found:
        return False
    try:
        if win32gui.IsIconic(found[0]):
            win32gui.ShowWindow(found[0], win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(found[0])
    except win32gui.error:
        pass  # Windows refused to switch windows; its taskbar button blinks instead
    return True


def main() -> None:
    write_output_to_log()
    import uvicorn

    import run
    from app import presence
    from app.config import HOST, PORT

    give_up = time.monotonic() + 8  # a Coldout that is just closing gets a few seconds to finish
    while run.port_in_use():
        info = run.running_coldout()
        if info and not info.get("update_pending"):
            if not show_open_window():
                urllib.request.urlopen(f"{run.URL}/healthz?opening=1", timeout=3).close()
                open_window(run.URL)
            return
        if info:
            run.stop_old_copy(int(info["pid"]))
        if time.monotonic() > give_up:
            tell(f"Coldout can't start: another program is using its address ({run.URL}).\n\n"
                 "Restart the PC, then try again.")
            return
        time.sleep(0.3)

    server = uvicorn.Server(uvicorn.Config("app.main:app", host=HOST, port=PORT, log_level="warning",
                                           timeout_graceful_shutdown=3))

    def follow_window():
        while not server.started:
            time.sleep(0.1)
        open_window(run.URL)
        presence.wait_until_closed()
        server.should_exit = True

    threading.Thread(target=follow_window, daemon=True).start()
    server.run()


if __name__ == "__main__":
    try:
        main()
    except (Exception, SystemExit) as error:
        if isinstance(error, SystemExit) and not error.code:
            raise
        if sys.stderr:
            traceback.print_exc()
        hint = "\n\nRun setup.bat again, then retry." if isinstance(error, ImportError) else ""
        tell(f"Coldout couldn't start.\n\n{error}{hint}\n\nDetails are in data\\coldout.log.")
        sys.exit(1)
