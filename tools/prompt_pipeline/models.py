"""Which model a whole batch runs on, when that is chosen on the command line.

The choice replaces the entry's own model in every private copy, for the frozen
prompt and the new ones alike. The repository's entry is never written.
"""

from __future__ import annotations

import re
from typing import Any

from harness.model_rules import effort_for

ADAPTER = "openai-compatible/"
PROXIED = "google-cloud/"
# How the official runner is told the address of a `google-cloud/` model.
PROXY_VARIABLE = "MODEL_PROXY_URL"
# Models our harness and routes are known to handle. Opus 5.6 is left out: its
# provider may keep prompts, and the adapter needs a separate yes for that.
SUPPORTED = (
    "google-cloud/gemini-4-neon",
    "google-cloud/gemini-4-hydrogen",
    "google-cloud/claude-opus-5-5",
    ADAPTER + "claude-opus-5.5",
)
MODEL_LINE = re.compile(r"^model_api:[ \t]*(\S+)\s*$", re.MULTILINE)
# The adapter refuses a conversation whose earlier messages were rewritten.
ELISION_ON = re.compile(r"^\s+HARNESS_OVERFLOW_ELISION:\s*[\"']?true\b", re.MULTILINE)


def declared_model(manifest: str) -> str | None:
    found = MODEL_LINE.findall(manifest)
    keys = re.findall(r"^model_api[ \t]*:", manifest, re.MULTILINE)
    return found[0] if len(found) == len(keys) == 1 else None


def with_model(manifest: str, model: str) -> str:
    """The same manifest with only the value of its one model line replaced."""
    return MODEL_LINE.sub(lambda m: m.group(0).replace(m.group(1), model), manifest)


def _same_model(model: str, served_as: str) -> bool:
    """A dated release of the model still counts; any other name does not."""
    name = re.escape(model.rsplit("/", 1)[-1].replace(".", "-"))
    return re.fullmatch(name + r"([-@]\d{8})?", served_as.rsplit("/", 1)[-1].replace(".", "-")) is not None


def select(raw: dict[str, Any], others: dict[str, Any], model: str, problems: list[str]) -> None:
    """Makes `model` the one model of this batch, or says why it cannot be."""
    effort = raw["model"]["reasoning_effort"]
    if model != raw["model"]["id"]:
        chosen = others.get(model)
        raw["model"] = {**raw["model"], "id": model}
        if chosen:
            raw["model"]["served_as"] = chosen["served_as"]
            raw["route"] = {key: chosen[key] for key in ("env_file", "model_base_url")}
        elif model in SUPPORTED:
            problems.append("config.models: has no settings for the chosen model")
            raw["route"] = {"env_file": None, "model_base_url": None}
            return
    if model not in SUPPORTED:
        problems.append(f"--model: not supported; choose one of {', '.join(SUPPORTED)}")
        return
    if not _same_model(model, raw["model"]["served_as"]):
        problems.append("model.served_as: names another model than the chosen one")
    try:
        kept = effort_for(model, effort) == effort
    except ValueError:
        kept = False
    if not kept:
        problems.append("model.reasoning_effort: the harness would not keep this effort on the chosen model")
