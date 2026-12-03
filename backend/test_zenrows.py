"""Manual ZenRows connectivity check.

Does not print the API key. The live request runs only when ZENROWS_RUN=1.
"""

import os

import requests
from dotenv import load_dotenv

def main() -> int:
    load_dotenv()
    apikey = os.getenv("ZENROWS_API_KEY")
    print("ZENROWS_API_KEY configured:", bool(apikey))

    if os.getenv("ZENROWS_RUN", "").strip().lower() not in {"1", "true", "yes", "on"}:
        print("Set ZENROWS_RUN=1 to send a test request.")
        return 0

    if not apikey:
        print("ZENROWS_API_KEY is missing.")
        return 1

    params = {
        "url": "https://www.amazon.es/",
        "apikey": apikey,
        "js_render": "true",
        "premium_proxy": "true",
    }

    try:
        response = requests.get(
            "https://api.zenrows.com/v1/",
            params=params,
            timeout=90,
        )
        print("STATUS:", response.status_code)
        print(response.text[:1000])
    except Exception as exc:
        print("ERROR:", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
