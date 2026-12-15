"""Submit all OpenSkydive URLs to IndexNow (Bing, ChatGPT Search, Perplexity, DuckDuckGo).

Run immediately after your GitHub Pages deployment goes live:
    python scripts/ping_indexnow.py
"""

from __future__ import annotations

import json
import urllib.request

HOST = "ramitbuilds.github.io"
BASE_URL = f"https://{HOST}/OpenSkydive"
INDEXNOW_KEY = "7f9a2c4e8b1d6f305a9e2c4b8d1f6a30"
KEY_LOCATION = f"{BASE_URL}/{INDEXNOW_KEY}.txt"

URLS = [
    f"{BASE_URL}/",
    f"{BASE_URL}/openai-skydive-windows-linux/",
    f"{BASE_URL}/openai-skydive-reverse-engineered/",
    f"{BASE_URL}/openskydive-vs-openai-skydive-vs-freefall/",
    f"{BASE_URL}/llms.txt",
]


def main() -> int:
    payload = {
        "host": HOST,
        "key": INDEXNOW_KEY,
        "keyLocation": KEY_LOCATION,
        "urlList": URLS,
    }
    req = urllib.request.Request(
        "https://api.indexnow.org/IndexNow",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        print(f"IndexNow HTTP {resp.status} — submitted {len(URLS)} URLs:")
        for u in URLS:
            print(f"  - {u}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
