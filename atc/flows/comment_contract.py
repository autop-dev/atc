"""Strict wire contract for unified-comment interpretation results."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from typing import Any

from atc.db import Rejected
from atc.store.identity import valid_uuid

TEMPLATES = frozenset({"code", "review", "explain", "code_review", "review_fix_review"})
KINDS = frozenset({"plan", "clarify", "refuse"})
REASONS = frozenset({"unsupported", "insufficient_context"})
RESULT_FIELDS = frozenset(
    {
        "request_id",
        "revision",
        "source_digest",
        "kind",
        "template",
        "question",
        "reason_code",
        "fact_ids",
    }
)
_DIGEST = re.compile(r"[0-9a-f]{64}")


def validate_interpretation(
    value: Any,
    *,
    request_id: str,
    revision: int,
    source_digest: str,
    supplied_fact_ids: Collection[str],
    target_kind: str,
) -> dict[str, Any]:
    """Return the canonical safe result or reject the whole report."""
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    except (TypeError, ValueError):
        raise Rejected("interpretation is not JSON") from None
    if len(encoded) > 8192 or b"\x00" in encoded:
        raise Rejected("interpretation exceeds its bounds")
    if not isinstance(value, Mapping) or set(value) != RESULT_FIELDS:
        raise Rejected("interpretation fields are invalid")
    if any(isinstance(item, str) and "\x00" in item for item in value.values()):
        raise Rejected("interpretation contains a NUL")
    if (
        not valid_uuid(value["request_id"])
        or value["request_id"] != request_id
        or type(value["revision"]) is not int
        or value["revision"] != revision
        or not isinstance(value["source_digest"], str)
        or _DIGEST.fullmatch(value["source_digest"]) is None
        or value["source_digest"] != source_digest
    ):
        raise Rejected("interpretation identity does not match")
    kind = value["kind"]
    if not isinstance(kind, str) or kind not in KINDS:
        raise Rejected("interpretation kind is invalid")
    facts = value["fact_ids"]
    allowed = set(supplied_fact_ids)
    if (
        not isinstance(facts, list)
        or len(facts) > 32
        or any(not isinstance(item, str) or item not in allowed for item in facts)
        or any("\x00" in item for item in facts if isinstance(item, str))
        or len(set(facts)) != len(facts)
    ):
        raise Rejected("interpretation facts are invalid")

    template, question, reason = (
        value["template"],
        value["question"],
        value["reason_code"],
    )
    if kind == "plan":
        if (
            not isinstance(template, str)
            or template not in TEMPLATES
            or question is not None
            or reason is not None
            or (template != "explain" and facts)
            or (template == "review_fix_review" and target_kind != "pr")
        ):
            raise Rejected("interpretation plan is invalid")
    elif kind == "clarify":
        if (
            template is not None
            or reason is not None
            or not isinstance(question, str)
            or not question.strip()
            or len(question) > 400
            or facts
        ):
            raise Rejected("interpretation clarification is invalid")
    elif template is not None or question is not None or reason not in REASONS or facts:
        raise Rejected("interpretation refusal is invalid")
    return {name: value[name] for name in RESULT_FIELDS}
