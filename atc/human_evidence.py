"""Minimum evidence for newly authored human tasks; no wire fields added.

This validates an actionable explanation, not the truth of an agent's claim.
Keep the CLI and plane copies aligned. Existing holds are never cleared here.
"""

import re

FIELDS = ("Action", "Why automation cannot", "Evidence", "Resume when")


def has_human_evidence(body: str) -> bool:
    sections = re.split(r"(?m)^## +", body)
    matches = [
        s for s in sections[1:] if s.partition("\n")[0].strip() == "Human intervention"
    ]
    if len(matches) != 1:
        return False
    section = re.split(r"(?m)^#{1,6} +", matches[0].split("\n", 1)[-1])[0]
    for field in FIELDS:
        values = re.findall(rf"(?m)^- {re.escape(field)}: (.+)$", section)
        if len(values) != 1:
            return False
        value = values[0].strip()
        if value.casefold() in {"", "none", "n/a", "tbd", "todo", "unknown", "..."}:
            return False
        if value.startswith("<") or not re.search(r"[^\W\d_]", value):
            return False
    return True
