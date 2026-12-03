"""Write the plane's OpenAPI document to `openapi.json` (control spec 007 S6.4).

web keeps a byte-identical copy in `tests/support/openapi.json` for its
contract check, and control's Nightly compares the two. Regenerate after any
change to an `/api` route or model:

    .venv/bin/python scripts/export_openapi.py

`tests/test_openapi_snapshot.py` fails while the committed file is stale.
"""

from __future__ import annotations

import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / "openapi.json"
# A minimal, valid environment: the document does not depend on any value.
ENV = {
    "ATC_PUBLIC_URL": "https://api.example.test",
    "ATC_WEB_ORIGIN": "https://app.example.test",
    "ATC_SESSION_SECRET": "openapi-export",
}


def render() -> str:
    sys.path.insert(0, str(ROOT))
    from atc.app import create_app
    from atc.settings import Settings

    document = create_app(Settings.from_env(ENV)).openapi()
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    SNAPSHOT.write_text(render(), encoding="utf-8")
    print(f"wrote {SNAPSHOT.relative_to(ROOT)}")
