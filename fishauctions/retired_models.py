"""OpenAI's retired model ids and the replacements it names, so a .env naming an old model keeps working."""

import re

OPENAI_BASE_URL = "https://api.openai.com/v1"

#: Switched off on 2026-12-11. Dated snapshots (``gpt-5-nano-2025-08-07``) follow their base.
RETIRED_OPENAI_MODELS = {
    "gpt-5-nano": "gpt-6-luna",
    "gpt-5-mini": "gpt-6.1-terra",
    "gpt-5": "gpt-6.2-sol",
}


def current_openai_model(model, base_url=""):
    """``model``, or OpenAI's replacement for it if OpenAI has retired it.

    Left alone behind another OpenAI-compatible endpoint, which may serve its own model by an old name.
    """
    if base_url and base_url.rstrip("/") != OPENAI_BASE_URL:
        return model
    base = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model or "")
    return RETIRED_OPENAI_MODELS.get(base, model)
