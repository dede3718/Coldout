"""Put a Google key in place, so that "Sign in with Gmail" works. Run: python tools/google_key.py path/to/client_secret_....json

The file comes from Google's "Download JSON" button. Coldout keeps the key encrypted for this Windows user in data/.
A Personal mode key only opens the mailbox of the account that made it. To connect a second address, run this again
with that address's key: addresses that are already connected keep their own.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services import google_auth, oauth  # noqa: E402

if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        google_auth.account.save_key(google_auth.read_key_file(Path(sys.argv[1]).read_bytes()))
    except (OSError, oauth.ServiceUnavailable) as e:
        sys.exit(str(e))
    print("Done. Sign in with Gmail in Coldout's Settings.")
