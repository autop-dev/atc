from atc.flows import spec_defect


def test_blocking_defects_counts_only_blocking_spec_defect_findings():
    findings = "\n".join(
        [
            "- [BLOCKING] app.py:1 — first hazard (spec: defect)",
            "- [BLOCKING] app.py:2 — case and space (SPEC:   DEFECT)" + "   ",
            "- [BLOCKING] app.py:3 — ordinary bug (spec: FR-007)",
            "- [SHOULD] app.py:4 — suggestion (spec: defect)",
            "- [NIT] app.py:5 — wording (spec: defect)",
            "- Resolved: [BLOCKING] app.py:6 — fixed (spec: defect)",
            "```",
            "- [BLOCKING] app.py:7 — quoted example (spec: defect)",
            "```",
        ]
    )
    assert spec_defect.blocking_defects(findings) == 2


def test_reason_key_and_text():
    one = spec_defect.reason(1)
    assert one.key == "spec-defect"
    assert one.text == (
        "Autop Reviewer reports that the pinned spec mandates a production "
        "hazard (1 BLOCKING finding cited `spec: defect`). Automatic repair "
        "is paused until a person decides."
    )
    assert one.action == (
        "Decide whether the spec or the change is right, then reply on this PR "
        "with the decision and what the coder should do."
    )
    assert "2 BLOCKING findings" in spec_defect.reason(2).text
