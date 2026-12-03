"""The committed OpenAPI snapshot matches the routes the plane serves.

web mocks the plane from its copy of this file and control's Nightly compares
the copies (control spec 007 S6.4, FR-018); a stale snapshot would let web's
contract check pass against routes atc no longer serves.
"""

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _export():
    spec = importlib.util.spec_from_file_location(
        "export_openapi", ROOT / "scripts" / "export_openapi.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_committed_openapi_snapshot_is_current():
    export = _export()
    committed = export.SNAPSHOT.read_text(encoding="utf-8")
    assert committed == export.render(), (
        "openapi.json is stale: run `.venv/bin/python scripts/export_openapi.py` "
        "and copy it to web's tests/support/openapi.json"
    )


def test_the_snapshot_documents_both_apis():
    paths = set(__import__("json").loads(_export().render())["paths"])
    assert any(p.startswith("/api/v1/") for p in paths)
    assert any(p.startswith("/api/runner/v1/") for p in paths)
