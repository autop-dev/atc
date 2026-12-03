"""JSON logging for the deployed plane (phase 6): shape, scrubbing, levels,
and the uvicorn entrypoint's arguments."""

from __future__ import annotations

import io
import json
import logging
import logging.config

import pytest

from atc import logconfig, serve


def _record(msg: str, *args, level=logging.INFO, name="atc.test", exc_info=None):
    return logging.LogRecord(name, level, __file__, 1, msg, args, exc_info)


def test_one_json_object_per_line_with_fixed_fields():
    line = logconfig.JsonFormatter().format(_record("fenced %d lease(s)", 2))
    entry = json.loads(line)
    assert set(entry) == {"ts", "level", "logger", "msg"}
    assert entry["msg"] == "fenced 2 lease(s)"
    assert entry["level"] == "INFO" and entry["logger"] == "atc.test"
    assert entry["ts"].endswith("+00:00")


def test_extra_fields_never_reach_the_line():
    record = _record("hello")
    record.payload = {"secret": "canary-extra"}
    assert "canary-extra" not in logconfig.JsonFormatter().format(record)


@pytest.mark.parametrize(
    "text",
    [
        "GET https://api.autop.dev/auth/github/callback?code=CANARYCODE&state=CANARYSTATE",
        "callback /auth/github/callback?code=CANARYCODE&state=CANARYSTATE failed",
        "redirect to https://github.com/login/oauth/authorize?client_id=x&state=CANARYSTATE#CANARYCODE",
    ],
)
def test_query_strings_are_dropped(text):
    line = logconfig.JsonFormatter().format(_record(text))
    assert "CANARYCODE" not in line and "CANARYSTATE" not in line
    assert "?[query]" in json.loads(line)["msg"]


@pytest.mark.parametrize(
    "secret",
    [
        "ghs_" + "A" * 36,
        "ghu_" + "B" * 36,
        "github_pat_" + "C" * 40,
        "autop_runner_" + "D" * 32,
        "autop_enroll_" + "E" * 32,
        "sk-ant-" + "F" * 40,
        "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxMjMifQ.c2lnbmF0dXJlc2lnbmF0dXJl",
    ],
)
def test_token_shapes_are_redacted(secret):
    line = logconfig.JsonFormatter().format(_record("token was %s", secret))
    assert secret not in line
    assert "[redacted]" in line


def test_tracebacks_are_scrubbed_and_bounded():
    secret = "ghs_" + "Z" * 36
    try:
        raise RuntimeError(f"boom {secret} " + "x" * 10_000)
    except RuntimeError:
        import sys

        record = _record("failed", level=logging.ERROR, exc_info=sys.exc_info())
    entry = json.loads(logconfig.JsonFormatter().format(record))
    assert secret not in entry["exc"]
    assert len(entry["exc"]) <= logconfig.MAX_TRACE + len("…[truncated]")


def test_long_messages_are_capped():
    entry = json.loads(logconfig.JsonFormatter().format(_record("y" * 50_000)))
    assert len(entry["msg"]) <= logconfig.MAX_MESSAGE + len("…[truncated]")


def test_levels_atc_info_visible_libraries_and_access_log_quiet(monkeypatch):
    """The phase-2 finding: `atc.*` INFO lines vanished under uvicorn's
    defaults. Under `LOGGING` they are emitted; httpx request lines (URLs) and
    uvicorn's access line (query strings, D25) are not."""
    buf = io.StringIO()
    monkeypatch.setattr("sys.stdout", buf)
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        logging.config.dictConfig(logconfig.LOGGING)
        logging.getLogger("atc.scheduler").info("sweep ran")
        logging.getLogger("httpx").info("HTTP Request: GET https://api.github.com/x")
        logging.getLogger("uvicorn.access").info('"GET /auth/github/callback?code=c"')
        logging.getLogger("uvicorn.error").info("Application startup complete.")
        for h in root.handlers:
            h.flush()
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
    lines = [json.loads(x) for x in buf.getvalue().splitlines()]
    assert [x["logger"] for x in lines] == ["atc.scheduler", "uvicorn.error"]


def test_serve_runs_uvicorn_with_json_logging_and_no_access_log(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        serve.uvicorn, "run", lambda app, **kw: seen.update(kw, app=app)
    )
    monkeypatch.setenv("ATC_WEB_CONCURRENCY", "2")
    serve.main()
    assert seen["app"] == "atc.app:app"
    assert seen["log_config"] is logconfig.LOGGING
    assert seen["access_log"] is False
    assert seen["workers"] == 2
    assert seen["port"] == 8000
