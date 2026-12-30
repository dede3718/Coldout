"""Opening a page in your normal browser."""
import os
import sys
import webbrowser


def open_link(url: str) -> None:
    """Asks Windows directly. Python's webbrowser first tries the BROWSER setting, and a launcher can point that at a
    helper that only notes Coldout's own address: a Google or Gmail page would then never appear."""
    if not url.startswith(("https://", "http://", "mailto:")):
        raise ValueError("Not a web address")
    if sys.platform == "win32":
        os.startfile(url)
    else:
        webbrowser.open(url)
