"""Prototype default policy loaded from config (tests never hardcode policy numbers)."""

import json
from pathlib import Path

POLICY = json.loads(
    (Path(__file__).resolve().parent.parent / "config" / "commercial_rules.json").read_text(encoding="utf-8")
)["prototype_default_policy"]
