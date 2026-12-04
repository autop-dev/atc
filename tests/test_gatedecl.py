"""The shared version-1 gate declaration contract."""

import logging
import tomllib

import pytest

from atc.flows import gatedecl

EXAMPLE = """\
version = 1

[[gate]]
name = "lint"
run = "pnpm lint"

[[gate]]
name = "unit"
run = "pnpm test:unit"
where = "local"

[[gate]]
name = "functions"
run = "pnpm test:fns"
where = "ci"
ci_check = "Functions tests"
why = "Testcontainers needs a container runtime the runner does not have"
"""

LOCAL = 'version = 1\n[[gate]]\nname = "lint"\nrun = "lint"\n'
CI = (
    'version = 1\n[[gate]]\nname = "functions"\nrun = "test"\n'
    'where = "ci"\nci_check = "Functions tests"\n'
)


def _toml_error(text: str) -> str:
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return f"toml: {str(exc).splitlines()[0]}"
    raise AssertionError("the V12 fixture must not parse")


@pytest.mark.parametrize(
    ("case", "text", "expected"),
    [
        ("V1", EXAMPLE, None),
        ("V2", "", "version: required"),
        ("V3", LOCAL.replace("version = 1", "version = 2"), "version: unsupported 2"),
        ("V4", "version = 1\n", "gate: required"),
        ("V5", CI, "gate: at least one local gate is required"),
        (
            "V6",
            'version = 1\n[[gate]]\nname = "remote"\nrun = "test"\nwhere = "ci"\n',
            'gate[1].ci_check: required when where = "ci"',
        ),
        (
            "V7",
            LOCAL.replace('run = "lint"', 'run = "lint"\nci_check = "Lint"'),
            'gate[1].ci_check: only for where = "ci"',
        ),
        (
            "V8",
            LOCAL + '[[gate]]\nname = "Lint"\nrun = "other"\n',
            "gate[2].name: duplicate",
        ),
        (
            "V9",
            LOCAL.replace('run = "lint"', 'run = "lint"\nneeds = ["node"]'),
            "gate[1].needs: unknown key",
        ),
        (
            "V10",
            LOCAL.replace('run = "lint"', 'run = "lint"\nwhere = "remote"'),
            'gate[1].where: must be "local" or "ci"',
        ),
        (
            "V11",
            LOCAL.replace('run = "lint"', 'run = """one\ntwo"""'),
            "gate[1].run: must be one line",
        ),
        ("V12", "not TOML", _toml_error("not TOML")),
        (
            "V13",
            LOCAL + "#" + "x" * (16 * 1024) + "\n",
            "file: larger than 16 KiB",
        ),
    ],
    ids=lambda value: (
        value if isinstance(value, str) and value.startswith("V") else None
    ),
)
def test_validation_cases(case, text, expected):
    result = gatedecl.parse(text)
    if expected is not None:
        assert result == expected
        return
    assert isinstance(result, gatedecl.Declaration)
    assert [gate.name for gate in result.local()] == ["lint", "unit"]
    assert result.ci() == (
        gatedecl.Gate(
            "functions",
            "pnpm test:fns",
            "ci",
            "Functions tests",
            "Testcontainers needs a container runtime the runner does not have",
        ),
    )


def _gate(name="lint", run="lint", extra=""):
    return f'[[gate]]\nname = "{name}"\nrun = "{run}"\n{extra}'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("version = 1\ngate = []\n", "gate: required"),
        (
            "version = 1\n" + "".join(_gate(f"g{i}") for i in range(51)),
            "gate: at most 50 gates",
        ),
        ("version = 1\n" + _gate(name="  "), "gate[1].name: must not be empty"),
        (
            "version = 1\n" + _gate(name="n" * 81),
            "gate[1].name: must be at most 80 characters",
        ),
        (
            "version = 1\n" + _gate(run="r" * 501),
            "gate[1].run: must be at most 500 characters",
        ),
        ("version = 1\n" + _gate(run="a\\rb"), "gate[1].run: must be one line"),
        ("version = 1\n" + _gate(run="a\\u0000b"), "gate[1].run: must not contain NUL"),
        (
            "version = 1\n"
            + _gate()
            + _gate("f", "f", 'where = "ci"\nci_check = "' + "c" * 201 + '"\n'),
            "gate[2].ci_check: must be at most 200 characters",
        ),
        (
            "version = 1\n" + _gate(extra='why = "' + "w" * 201 + '"\n'),
            "gate[1].why: must be at most 200 characters",
        ),
    ],
)
def test_contract_limits(text, expected):
    assert gatedecl.parse(text) == expected


def test_contract_limits_are_inclusive_and_count_after_strip():
    text = (
        "version = 1\n"
        + "".join(_gate(f"g{i}") for i in range(49))
        + _gate(" " + "n" * 80 + " ", " " + "r" * 500 + " ")
    )

    result = gatedecl.parse(text)

    assert isinstance(result, gatedecl.Declaration)
    assert len(result.gates) == 50
    assert result.gates[-1].name == "n" * 80
    assert result.gates[-1].run == "r" * 500


def test_read_treats_absent_or_invalid_as_no_declaration(monkeypatch, caplog):
    reads = iter((None, "version = 2"))
    monkeypatch.setattr(
        gatedecl.queries, "repo_file", lambda *args, **kwargs: next(reads)
    )

    assert gatedecl.read({}, object(), 7, "acme/app", "main", token="scoped") is None
    with caplog.at_level(logging.DEBUG, logger="atc.flows.gatedecl"):
        assert (
            gatedecl.read({}, object(), 7, "acme/app", "main", token="scoped") is None
        )
    assert "version: unsupported 2" in caplog.text
