"""Which model a whole batch runs on, when that is chosen on the command line.

The choice replaces the entry's own model in every private copy, for the frozen
prompt and the new ones alike. The repository's entry is never written.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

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
ADDRESS_LINE = re.compile(r"^model_base_url:[ \t]*([\"']?)(https?://[^\s\"'\\#]+)\1[ \t]*$\n?", re.MULTILINE)
PUBLIC_HOST = re.compile(r"(?=.{1,253}$)(?:(?!-)[a-z0-9-]{1,63}(?<!-)\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
LOCAL_HOSTS = ("localhost", "127.0.0.1")
# Fills the manifest's required field when the approved address is on this computer.
# `.invalid` names never resolve (RFC 6761), so no request can reach it.
PLACEHOLDER_ADDRESS = "https://local-adapter-placeholder.invalid/v1"
# The adapter refuses a conversation whose earlier messages were rewritten.
ELISION_ON = re.compile(r"^\s+HARNESS_OVERFLOW_ELISION:\s*[\"']?true\b", re.MULTILINE)


def declared_model(manifest: str) -> str | None:
    found = MODEL_LINE.findall(manifest)
    keys = re.findall(r"^model_api[ \t]*:", manifest, re.MULTILINE)
    return found[0] if len(found) == len(keys) == 1 else None


def with_model(manifest: str, model: str, address: str) -> str:
    """The manifest for a run on `model`; the same one when it already names it.

    Only the model line and `model_base_url` differ. The official runner requires
    that field for an adapter model and refuses it for a `google-cloud/` one. It
    also refuses a local address there, so the field then holds a placeholder. The
    run itself always goes to `--model-base-url`, the approved address.
    """
    if declared_model(manifest) == model:
        return manifest
    field = PLACEHOLDER_ADDRESS if _local_address(address) else address
    value = f'{model}\nmodel_base_url: "{field}"' if model.startswith(ADAPTER) else model
    return MODEL_LINE.sub(lambda m: m.group(0).replace(m.group(1), value), ADDRESS_LINE.sub("", manifest))


def is_plain_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https") and bool(parts.hostname) and port != 0
        and re.search(r"[@?#$\s]", url) is None
    )


def _host(url: str, scheme: str) -> str:
    """The host of a usable base address with this scheme, or nothing."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ""
    usable = (
        url.isascii() and url.isprintable() and parts.scheme == scheme
        and not {"@", "?"} & set(url) and port != 0 and not parts.netloc.endswith(":")
        and not parts.path.rstrip("/").endswith("/chat/completions")
    )
    return parts.hostname or "" if usable else ""


def _local_address(url: str) -> bool:
    return _host(url, "http") in LOCAL_HOSTS


def _public_address(url: str) -> bool:
    """The rule for `model_base_url` in the official `kit/models.py`."""
    host = _host(url, "https")
    return PUBLIC_HOST.fullmatch(host) is not None and not host.endswith((".local", ".internal", ".localhost"))


def is_placeholder(url: str) -> bool:
    return urlsplit(url).hostname == urlsplit(PLACEHOLDER_ADDRESS).hostname


def address_accepted(manifest: str, model: str) -> bool:
    """Whether the official runner takes the manifest's `model_base_url`, or its absence."""
    found = [match.group(2) for match in ADDRESS_LINE.finditer(manifest)]
    if len(found) != len(re.findall(r"^model_base_url[ \t]*:", manifest, re.MULTILINE)):
        return False
    if model.startswith(ADAPTER):
        return len(found) == 1 and _public_address(found[0])
    return not found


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
