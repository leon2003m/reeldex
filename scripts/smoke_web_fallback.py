"""Read-only smoke check of the geocode web fallback against the REAL SearXNG, Photon and LLM.

    PYTHONPATH=src python scripts/smoke_web_fallback.py [ENV_FILE] [SEARCH_URL]

Uses the settings from ENV_FILE (default deploy/dev/.env) with `search_url` set (default
http://172.18.0.11:8080). Never touches the database.
"""

import sys
from pathlib import Path

from reeldex import geocode
from reeldex.config import Settings

CASES = [
    {"name": "Giesinger Stehausschank", "city": "München", "country": "Germany", "kind": "bar",
     "summary": "A standing pub serving Giesinger beer."},
    {"name": "Los Dente", "city": "München", "country": "Germany", "kind": "bar",
     "summary": "A student bar in Maxvorstadt."},
]  # fmt: skip


def main() -> int:
    env = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("deploy/dev/.env")
    search = sys.argv[2] if len(sys.argv) > 2 else "http://172.18.0.11:8080"
    s = Settings(_env_file=str(env), geocoder="photon", search_url=search)
    for payload in CASES:
        print(f"== {payload['name']} ({payload['city']})")
        base = s.photon_url_for("de")
        base_res = geocode.resolve(s, payload)
        print("photon only:", base_res)
        web = geocode.web_fallback(s, base, "de", payload)
        print("web fallback:", web)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
