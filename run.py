"""Start Coldout and open it in the browser. Close this window to stop the app.

If Coldout is already running:
- same version  -> just open the browser on it
- outdated copy (Coldout was updated since it started) -> stop it and start the new version
"""
import json
import os
import signal
import socket
import sys
import threading
import time
import urllib.request
import webbrowser

import uvicorn

from app.config import HOST, PORT

URL = f"http://{HOST}:{PORT}"


def port_in_use() -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex((HOST, PORT)) == 0


def running_coldout() -> dict | None:
    """Ask the running copy who it is. None if it doesn't answer like Coldout."""
    try:
        with urllib.request.urlopen(f"{URL}/healthz", timeout=3) as response:
            info = json.loads(response.read())
        return info if info.get("app") == "coldout" else None
    except Exception:
        return None


def stop_old_copy(pid: int) -> bool:
    print(f"Coldout was updated — stopping the old copy (process {pid})…")
    try:
        os.kill(pid, signal.SIGTERM)  # on Windows this ends the process
    except OSError:
        pass
    for _ in range(50):  # wait up to 5 s for the port to be released
        if not port_in_use():
            return True
        time.sleep(0.1)
    return False


def main() -> int:
    if port_in_use():
        info = running_coldout()
        if info and not info.get("update_pending"):
            print(f"Coldout is already running — opening {URL}")
            webbrowser.open(URL)
            return 0
        if info is None or not stop_old_copy(int(info["pid"])):
            print(f"\nSomething else is using {URL}, or an old Coldout couldn't be stopped.")
            print("Close any other Coldout window (or restart the PC), then try again.")
            return 3
    print(f"Starting Coldout on {URL}  (close this window to stop it)")
    threading.Timer(1.5, lambda: webbrowser.open(URL)).start()
    uvicorn.run("app.main:app", host=HOST, port=PORT, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
