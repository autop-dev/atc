"""Tool versions pinned in two places (requirements-dev.txt and ci.yml); these
tests keep each pair from drifting."""

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _dev_pin(package: str) -> str:
    text = (ROOT / "requirements-dev.txt").read_text()
    m = re.search(rf"^{re.escape(package)}==(\S+)$", text, re.MULTILINE)
    assert m, f"requirements-dev.txt must pin {package} exactly"
    return m.group(1)


def _ci_pin(variable: str) -> str:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    m = re.search(
        rf"^\s*{re.escape(variable)}:\s*\"?([0-9][^\"\s]*)\"?", text, re.MULTILINE
    )
    assert m, f"ci.yml must declare {variable}"
    return m.group(1)


def test_ruff_pins_agree():
    assert _dev_pin("ruff") == _ci_pin("RUFF_VERSION")


def test_s1_4_pin_agreement_pytest_cov():
    assert _dev_pin("pytest-cov") == _ci_pin("PYTEST_COV_VERSION")
