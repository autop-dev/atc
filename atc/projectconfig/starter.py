"""Explicit, editable settings saved for a project created without config.

Keep values in starter.json so onboarding does not assemble a second set of
hidden defaults. Existing and explicitly supplied configs retain their semantics.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from atc.projectconfig import identity
from atc.settings import AppSettings


def with_default_cadence(config: dict[str, Any]) -> dict[str, Any]:
    out = dict(config)
    if "scheduler" not in out:
        out["scheduler"] = {"poll_minutes": 5}
    elif isinstance(out["scheduler"], dict) and "poll_minutes" not in out["scheduler"]:
        out["scheduler"] = {**out["scheduler"], "poll_minutes": 5}
    return out


def new_config(coder: AppSettings) -> dict[str, Any]:
    config = json.loads(Path(__file__).with_name("starter.json").read_text())
    config["git_identity"] = identity.resolve(
        {}, slug=coder.slug, bot_user_id=coder.bot_user_id
    )
    return config
