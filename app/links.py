"""Opening a page in your normal browser."""
import os
import sys
import webbrowser


def open_link(url: str) -> None:
    """Asks Windows directly. Python's webbrowser first tries the BROWSER environment variable, which can
    point to something that never shows the page."""
    if not url.startswith(("https://", "http://", "mailto:")):
        raise ValueError("Not a web address")
    if sys.platform == "win32":
        os.startfile(url)
    else:
        webbrowser.open(url)
