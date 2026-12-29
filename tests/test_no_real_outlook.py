"""Neither the tests nor the demo can reach, or even open, the real Outlook on this PC (see conftest.py)."""
import subprocess
import sys

import pytest

from app.config import BASE_DIR
from app.services import outlook


@pytest.mark.parametrize("reach", [
    lambda: outlook.OutlookComSource(),
    lambda: outlook.open_compose_window("a@x.example", "Hi", "Text"),
    lambda: outlook.open_reply_window(None, "a@x.example", "Hi", "Text"),
    lambda: outlook.send_email("a@x.example", "Hi", "Text", "me@x.example"),
])
def test_the_connector_is_blocked(reach):
    assert all(sys.modules[m] is None for m in ("win32com", "win32com.client", "pythoncom"))  # else stop right here
    with pytest.raises(outlook.OutlookUnavailable):
        reach()


def test_the_demo_blocks_it_too():
    code = ("import sys; sys.path.insert(0, 'tools'); import demo; "
            "print(all(sys.modules[m] is None for m in ('win32com', 'win32com.client', 'pythoncom')))")
    done = subprocess.run([sys.executable, "-c", code], cwd=BASE_DIR, capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "True"
