"""The final-review hold for hazards mandated by the pinned spec."""

from __future__ import annotations

import re

from atc.flows import rubric
from atc.github import issues

MARKER = "<!-- autop-spec-defect-hold -->"
NOTICE = (
    "Autop spec-defect hold: the reviewer reports that the pinned spec mandates "
    "a production hazard, so automatic repair is paused. Reply on this PR with "
    "the decision and what the coder should do."
)

_CITATION = re.compile(r"\(spec:\s*defect\)\s*$", re.IGNORECASE)


def blocking_defects(findings: str) -> int:
    return sum(
        finding.severity == "BLOCKING" and bool(_CITATION.search(finding.text))
        for finding in rubric.parse_findings(findings)
    )


def held(review_body: str) -> bool:
    return MARKER in review_body


def reason(count: int) -> issues.ReviewReason:
    noun = "finding" if count == 1 else "findings"
    return issues.ReviewReason(
        "spec-defect",
        "Autop Reviewer reports that the pinned spec mandates a production "
        f"hazard ({count} BLOCKING {noun} cited `spec: defect`). Automatic "
        "repair is paused until a person decides.",
        "Decide whether the spec or the change is right, then reply on this PR "
        "with the decision and what the coder should do.",
    )
