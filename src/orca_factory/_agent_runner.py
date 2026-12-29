"""Minimal tool-set and model-resolution helpers for agent runners."""

from __future__ import annotations

import json
import os

READ_ONLY_TOOLS = "read,grep,find,ls"
EXEC_TOOLS = "read,grep,find,ls,bash"
WRITE_TOOLS = "read,edit,write,grep,find,ls,bash"


def _load_json_map(env_name: str) -> dict[str, str]:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): str(v) for k, v in parsed.items() if isinstance(k, str) and isinstance(v, str)}


def resolve_model(model: str | None) -> str | None:
    """Resolve an optional model alias via FACTORY_MODEL_ALIASES (JSON object)."""
    if not model:
        return model
    cleaned = model.strip()
    if not cleaned:
        return None
    aliases = _load_json_map("FACTORY_MODEL_ALIASES")
    return aliases.get(cleaned, cleaned)


def default_effort_for(model: str | None, fallback: str) -> str:
    """Return a configured default effort override from FACTORY_MODEL_EFFORTS."""
    resolved = resolve_model(model)
    if not resolved:
        return fallback
    efforts = _load_json_map("FACTORY_MODEL_EFFORTS")
    return efforts.get(resolved, fallback)
