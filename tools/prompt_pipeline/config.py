"""Loads and checks everything a batch needs, and reports every problem at once."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from tools.garage._common import GarageError, sha256_bytes, sha256_file, strict_json_load_file
from tools.garage.card_linter import PROFILE_A_AUTHORING, LeakageLinter

from . import PipelineError, contract
from .components import is_expected
from .models import (
    ADAPTER, ELISION_ON, PROXIED, PROXY_VARIABLE, address_accepted, declared_model, is_placeholder,
    is_plain_url, select, with_model,
)
from .proof import RULE_WEIGHTS

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO_ROOT / "runs" / "prompt_pipeline" / "config.json"
PROMPT_PATH = "harness/prompts/system_baseline.txt"
PIN_PATH = "harness/agent.py"
MANIFEST_PATH = "submission.yaml"
OFFICIAL_REPO = "google-research/ple"
PRACTICE = "practice"
FIXTURE = "offline-fixture"
GATES = ("data-permission", "runtime-location", "model-access-budget")
# The rule `proof` rebuilds. A scorer that documents another one is refused.
OFFICIAL_RULES = "docs/rules.md"
OFFICIAL_RULE_LINES = (b"s = 0.4 p + 0.6 G O'", b"O' = clip((O - O_naive) / (1 - O_naive), 0, 1)")
# The official runner starts its own verifiers, so "at most two verifiers per
# host" can only be promised by never having more than two runs.
MAX_ACTIVE_CEILING = 2
# CHK-6 also lists tasks that report one ready-made total. Comparing a total with
# itself proves nothing, so those are refused before anything is spent.
TOTAL_ONLY_WEIGHTS = [1.0, 0.0, 0.0]
MAX_PROMPT_BYTES = 256 * 1024
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _hex(length: int) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


def _whole(low: int, high: int = 10**9) -> Callable[[Any], bool]:
    return lambda value: type(value) is int and low <= value <= high


def _positive(value: Any) -> bool:
    return type(value) in (int, float) and value > 0


def _argv(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(_text(item) for item in value)


def _texts(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(_text(item) for item in value)


def _pointer(value: Any) -> bool:
    return isinstance(value, str) and (value == "" or value.startswith("/"))


def _below(value: Any) -> bool:
    return _text(value) and not value.startswith("/") and not {"..", "\\", ":"} & {*value.split("/"), *value}


def _plain_below(value: Any) -> bool:
    """A path below some folder, with every step spelled out."""
    return _below(value) and "**" not in value and not {"", "."} & set(value.split("/"))


def _result_glob(value: Any) -> bool:
    # The folder that holds result.json is the trial: its name finds the run's
    # containers and its files are the proof, so it must be a real folder.
    return _plain_below(value) and value.endswith("/result.json")


def _kept_file(value: Any) -> bool:
    """Only these files of a trial are kept as proof; see `proof.seal`."""
    return _plain_below(value) and (value == "result.json" or value.startswith("verifier/"))


def _addresses(value: Any) -> bool:
    return isinstance(value, dict) and bool(value) and all(_text(k) and _text(v) for k, v in value.items())


def _or_null(check: Callable[[Any], bool]) -> Callable[[Any], bool]:
    return lambda value: value is None or check(value)


def _utc_time(value: Any) -> bool:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except (AttributeError, ValueError):
        return False


def _env(value: Any) -> bool:
    return isinstance(value, dict) and all(_text(k) and isinstance(v, str) for k, v in value.items())


# Where this task's grader saves each graded item. Read it from the approved
# local grader; nothing here is guessed.
_ITEM_SHAPE: dict[str, Any] = {
    "file": _kept_file,
    "items": _pointer,
    "gate": _pointer,
    "objective": _pointer,
    "naive_objective": _or_null(_pointer),
}
# Items by ID with named checks, held against the checks that must be there. Ready
# counts and lists of items without IDs are refused: neither can show that a name is
# missing. Only a task without forfeits may leave out the record of them.
SCORE_MAP_SHAPE = (
    {
        **_ITEM_SHAPE, "gate": _or_null(_pointer), "checks": _pointer, "registered": _pointer,
        "expected": lambda v: is_expected(v, forfeits=True),
    },
    {
        **_ITEM_SHAPE, "gate": _or_null(_pointer), "checks": _pointer, "registered": lambda v: v is None,
        "expected": lambda v: is_expected(v, forfeits=False),
    },
)

ROUTE_SHAPE: dict[str, Any] = {"env_file": _or_null(_text), "model_base_url": _or_null(_text)}
# One entry of the optional `models` table: what `--model` may choose from.
OTHER_MODEL_SHAPE: dict[str, Any] = {"served_as": _text, **ROUTE_SHAPE}

CONFIG_SHAPE: dict[str, Any] = {
    "evidence": lambda v: v in (PRACTICE, FIXTURE),
    "authorization": _text,
    "state_dir": _text,
    "entry": {"repo": _text, "revision": _hex(40)},
    "model": {"id": _text, "served_as": _text, "reasoning_effort": _text},
    "task": {
        "id": _text,
        "grading": lambda v: v == "checks",
        "score_weights": lambda v: v in (RULE_WEIGHTS, TOTAL_ONLY_WEIGHTS),
        "verifier_peak_mib": _whole(1),
    },
    "input": {
        "source": _text, "revision": _text, "path": _text, "sha256": _hex(64), "instruction": _text,
    },
    "leakage_index": {"path": _text, "sha256": _hex(64)},
    "scorer": {
        "checkout": _text, "revision": _hex(40), "launcher": _argv, "env": _env,
        "result_glob": _result_glob, "served_models_pointer": _pointer,
        "score_map": SCORE_MAP_SHAPE,
    },
    "route": ROUTE_SHAPE,
    "repeats": _whole(1, 100),
    "limits": {
        "max_active": _whole(1, MAX_ACTIVE_CEILING), "run_timeout_sec": _whole(1),
        "batch_wall_sec": _whole(1), "admission_wait_sec": _whole(0), "lock_wait_sec": _whole(0),
        "claim_grace_sec": _whole(1), "poll_sec": _positive,
    },
    "budget": {"meter": _text, "credits_per_attempt": _positive},
    "resources": {"probe": _or_null(_argv), "docker": _argv, "min_free_disk_mib": _whole(1)},
}

AUTHORIZATION_SHAPE: dict[str, Any] = {
    "decision": lambda v: v == "approved",
    "approved_by": _text,
    "reference": _text,
    "expires_utc": _utc_time,
    "evidence": lambda v: v in (PRACTICE, FIXTURE),
    "entry_revision": _hex(40),
    "scorer_revision": _hex(40),
    "input_source": _text,
    "input_revision": _text,
    "task_ids": _texts,
    "models": _addresses,  # each approved model with the one address it may use
    "max_repeats": _whole(1),
    "max_active": _whole(1),
    "max_attempts": _whole(1),
    "max_credits": _positive,
    "meter": _text,
    "gates": {gate: lambda v: v == "confirmed" for gate in GATES},
}


def _is_utf8(value: Any) -> bool:
    """False for half a surrogate pair: JSON can spell it, but it cannot be saved or fingerprinted."""
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def check_shape(value: Any, shape: dict[str, Any] | tuple[dict[str, Any], ...], where: str) -> list[str]:
    if isinstance(shape, tuple):  # alternatives: report on the closest one
        return min((check_shape(value, one, where) for one in shape), key=len)
    if not isinstance(value, dict):
        return [f"{where}: must be a JSON object"]
    # An unknown name is not repeated: in the wrong place, it could be a private one.
    problems = [f"{where}: has an unknown setting"] if set(value) - set(shape) else []
    for key, check in shape.items():
        name = f"{where}.{key}"
        if key not in value:
            problems.append(f"{name}: missing")
        elif isinstance(check, (dict, tuple)):
            problems += check_shape(value[key], check, name)
        elif not check(value[key]) or not _is_utf8(value[key]):
            problems.append(f"{name}: not an accepted value")
    return problems


def tree_sha256(path: Path) -> str:
    """Digest of one file, or of every file name and content under a directory."""
    if path.is_file():
        return sha256_file(path)
    digest = hashlib.sha256()
    files = sorted((p.relative_to(path).as_posix(), p) for p in path.rglob("*") if p.is_file())
    if not files:
        raise PipelineError("input_missing", "no files at the input path")
    for name, file in files:
        digest.update(f"{name}\0{sha256_file(file)}\n".encode())
    return digest.hexdigest()


def git(*args: str, cwd: Path) -> bytes:
    done = subprocess.run(
        ["git", "-c", "core.autocrlf=false", *args],
        cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if done.returncode:
        raise PipelineError("git_failed", f"git {args[0]} exited {done.returncode}")
    return done.stdout


def is_official_origin(url: str) -> bool:
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([^/]+/[^/]+?)(?:\.git)?/?", url.strip())
    return match is not None and match.group(1).lower() == OFFICIAL_REPO


@dataclass(frozen=True)
class Prompt:
    name: str
    data: bytes

    @property
    def sha256(self) -> str:
        return sha256_bytes(self.data)


@dataclass
class Settings:
    raw: dict[str, Any]
    base: Path
    authorization: dict[str, Any]
    authorization_sha256: str
    baseline: Prompt | None
    linter: LeakageLinter | None

    def path(self, value: str) -> Path:
        return (self.base / value).resolve()

    @property
    def state_dir(self) -> Path:
        return self.path(self.raw["state_dir"])

    def submission_blockers(self) -> list[str]:
        """Reasons not to start new work. Work already started is still settled."""
        blockers = []
        if _expired(self.authorization["expires_utc"]):
            blockers.append("authorization.expires_utc: the approval has expired")
        if (self.state_dir / "STOP").exists():
            blockers.append("state_dir/STOP: the stop file is present")
        needed = self.raw["resources"]["min_free_disk_mib"]
        if not _can_keep_files(self.state_dir, needed):
            blockers.append(f"state_dir: must be writable with {needed} MiB free, or results could not be kept")
        return blockers

    def launch_blocker(self) -> str | None:
        """What changed on disk since the batch was checked. Ask right before each run."""
        try:
            if tree_sha256(self.path(self.raw["input"]["path"])) != self.raw["input"]["sha256"]:
                return "input_changed"
        except (OSError, PipelineError):
            return "input_changed"
        route = self.raw["route"]
        env_file = self.path(route["env_file"]) if route["env_file"] else None
        if not _keeps_address(self.raw["model"]["id"], env_file, route["model_base_url"]):
            return "route_changed"
        return None


def _keeps_address(model: str, env_file: Path | None, address: str) -> bool:
    """False when the key file could send this model somewhere else.

    The official runner lets that file win over the environment. So it may leave
    the address out or repeat it on one plain line, and nothing else.
    """
    if env_file is None or not model.startswith(PROXIED):
        return True
    try:
        text = env_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return False
    named = [line.strip() for line in re.split(r"[\r\n]+", text) if PROXY_VARIABLE in line]
    return named in ([], [f"{PROXY_VARIABLE}={address}"])


def _can_keep_files(state: Path, needed_mib: int) -> bool:
    try:
        state.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=state):
            return shutil.disk_usage(state).free >= needed_mib * 1024 * 1024
    except OSError:
        return False


def in_memory_only(path: Path, mounts: str) -> bool:
    """True when `/proc/mounts` puts `path` on a disk that a shutdown erases."""
    best, kind = -1, ""
    for line in mounts.splitlines():
        _, where, fs, *_ = line.split(" ")
        where = where.replace("\\040", " ")
        if (path == Path(where) or path.is_relative_to(where)) and len(where) >= best:
            best, kind = len(where), fs
    return kind in ("tmpfs", "ramfs")


def _expired(value: str) -> bool:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) <= datetime.now(timezone.utc)


def _load_json(path: Path, where: str, problems: list[str]) -> Any:
    try:
        return strict_json_load_file(path)
    except FileNotFoundError:
        problems.append(f"{where}: file not found")
    except (OSError, GarageError, UnicodeDecodeError):
        problems.append(f"{where}: not readable as strict JSON")
    return None


def _check_authorization(raw: dict[str, Any], auth: dict[str, Any], problems: list[str]) -> None:
    exact = {
        "evidence": raw["evidence"],
        "entry_revision": raw["entry"]["revision"],
        "scorer_revision": raw["scorer"]["revision"],
        "input_source": raw["input"]["source"],
        "input_revision": raw["input"]["revision"],
        "meter": raw["budget"]["meter"],
    }
    problems += [f"authorization.{key}: does not match the config" for key, v in exact.items() if auth[key] != v]
    if raw["task"]["id"] not in auth["task_ids"]:
        problems.append("authorization.task_ids: does not cover the configured task")
    if raw["model"]["id"] not in auth["models"]:
        problems.append("authorization.models: does not cover the model of this batch")
    elif raw["route"]["model_base_url"] != auth["models"][raw["model"]["id"]]:
        problems.append("authorization.models: approves this model at another address than the configured one")
    if raw["repeats"] > auth["max_repeats"]:
        problems.append("authorization.max_repeats: lower than config.repeats")
    if raw["limits"]["max_active"] > auth["max_active"]:
        problems.append("authorization.max_active: lower than config.limits.max_active")


def _check_entry(raw: dict[str, Any], repo: Path, chosen: bool, problems: list[str]) -> Prompt | None:
    revision = raw["entry"]["revision"]
    try:
        manifest = git("show", f"{revision}:{MANIFEST_PATH}", cwd=repo).decode("utf-8")
        prompt = git("show", f"{revision}:{PROMPT_PATH}", cwd=repo)
        pins = git("show", f"{revision}:{PIN_PATH}", cwd=repo).decode("utf-8")
    except (OSError, PipelineError):
        problems.append("entry: the pinned revision or its frozen files are not available locally")
        return None
    declared, wanted = declared_model(manifest), raw["model"]["id"]
    effort = re.search(r"^\s+REASONING_EFFORT:\s*[\"']?([^\"'\s]+)", manifest, re.MULTILINE)
    if declared is None:
        problems.append(f"entry: {MANIFEST_PATH} does not declare exactly one model")
    elif declared != wanted and not chosen:
        problems.append("model.id: the pinned entry declares a different model; name it with --model to run it anyway")
    elif not address_accepted(with_model(manifest, wanted, raw["route"]["model_base_url"] or ""), wanted):
        problems.append(
            f"entry: the official runner would refuse the model_base_url in {MANIFEST_PATH}; {ADAPTER} models "
            f"need https on a public DNS name there, or an approved address at http://localhost or http://127.0.0.1; "
            f"{PROXIED} models need none"
        )
    if wanted.startswith(ADAPTER) and ELISION_ON.search(manifest):
        problems.append("entry: turns on HARNESS_OVERFLOW_ELISION, which the adapter refuses")
    if not effort or effort.group(1) != raw["model"]["reasoning_effort"]:
        problems.append("model.reasoning_effort: the pinned entry declares a different effort")
    baseline = Prompt("baseline", prompt)
    if pins.count(baseline.sha256) != 1:
        problems.append(f"entry: {PIN_PATH} does not pin the frozen prompt exactly once")
    return baseline


def _check_scorer(raw: dict[str, Any], checkout: Path, problems: list[str]) -> None:
    try:
        git("cat-file", "-e", f"{raw['scorer']['revision']}:eval/run.py", cwd=checkout)
        origin = git("config", "--get", "remote.origin.url", cwd=checkout).decode()
    except (OSError, PipelineError):
        problems.append("scorer: the pinned official checkout is not available locally")
        return
    try:
        documented = b" ".join(git("show", f"{raw['scorer']['revision']}:{OFFICIAL_RULES}", cwd=checkout).split())
    except (OSError, PipelineError):
        documented = b""
    if not all(line in documented for line in OFFICIAL_RULE_LINES):
        problems.append("scorer.revision: does not document the scoring rule this pipeline can verify")
    if raw["evidence"] == PRACTICE and not is_official_origin(origin):
        problems.append(f"scorer.checkout: practice evidence needs a {OFFICIAL_REPO} checkout")


def _declared_grading(task: Path) -> Any:
    """How the task says it is graded. The official runner goes by this alone."""
    try:
        metadata = tomllib.loads((task / "task.toml").read_text(encoding="utf-8")).get("metadata")
    except (OSError, ValueError):
        return None
    return metadata.get("grading") if isinstance(metadata, dict) else None


def _check_input(raw: dict[str, Any], path: Path, linter: LeakageLinter | None, problems: list[str]) -> None:
    try:
        if tree_sha256(path) != raw["input"]["sha256"]:
            problems.append("input.sha256: the local input does not match its approved digest")
        instruction = sha256_file(path / raw["input"]["instruction"])
    except (OSError, PipelineError):
        problems.append("input: the approved local input is missing or unreadable")
        return
    # The official runner is pointed at this very folder and finds it by task ID.
    if path.name != raw["task"]["id"] or not (path / "task.toml").is_file():
        problems.append("input.path: must be the task's own folder, named after the task ID and holding task.toml")
    elif _declared_grading(path) != raw["task"]["grading"]:
        problems.append("task.grading: the task's own task.toml must say `checks` under [metadata]; no judge is allowed")
    if linter and linter.is_holdout_instruction_hash(instruction):
        problems.append("input.instruction: this is a holdout task")


def _ignored_or_outside(path: Path) -> bool:
    if not path.is_relative_to(REPO_ROOT):
        return True
    return subprocess.run(
        ["git", "check-ignore", "-q", str(path / "x")],
        cwd=REPO_ROOT, stdin=subprocess.DEVNULL, capture_output=True, check=False,
    ).returncode == 0


def load_settings(config_path: Path, problems: list[str], model: str | None = None) -> Settings | None:
    """Checks configuration without starting anything. Appends every problem found.

    `model` is an explicit choice for the whole batch. Without it, the batch runs
    on the configured model, which must be the one the pinned entry declares.
    """
    raw = _load_json(config_path, "config", problems)
    if raw is None:
        return None
    others = raw.pop("models", {}) if isinstance(raw, dict) else {}
    shape_problems = check_shape(raw, CONFIG_SHAPE, "config")
    if isinstance(others, dict):
        for number, other in enumerate(others.values(), start=1):
            shape_problems += check_shape(other, OTHER_MODEL_SHAPE, f"config.models entry {number}")
        if not shape_problems and raw["model"]["id"] in others:
            shape_problems.append("config.models: repeats the model that config.model already sets up")
    else:
        shape_problems.append("config.models: must be a JSON object")
    base = config_path.resolve().parent
    auth = None
    auth_sha256 = ""
    if isinstance(raw, dict) and _text(raw.get("authorization")):
        auth_path = (base / raw["authorization"]).resolve()
        auth = _load_json(auth_path, "authorization", problems)
        if auth is not None:
            auth_problems = check_shape(auth, AUTHORIZATION_SHAPE, "authorization")
            problems += auth_problems
            auth_sha256 = sha256_file(auth_path)
            if auth_problems:
                auth = None
    problems += shape_problems
    if shape_problems:
        return None

    def resolve(value: str) -> Path:
        return (base / value).resolve()

    if model is not None:
        select(raw, others, model, problems)
    if auth is not None:
        _check_authorization(raw, auth, problems)
    baseline = _check_entry(raw, resolve(raw["entry"]["repo"]), model is not None, problems)
    _check_scorer(raw, resolve(raw["scorer"]["checkout"]), problems)

    linter = None
    index_path = resolve(raw["leakage_index"]["path"])
    try:
        if sha256_file(index_path) != raw["leakage_index"]["sha256"]:
            problems.append("leakage_index.sha256: does not match the file")
        linter = LeakageLinter.from_file(index_path)
    except (OSError, GarageError, KeyError, AttributeError, UnicodeDecodeError):
        problems.append("leakage_index: missing or not a valid index")
    if linter:
        task = raw["task"]["id"]
        if linter.is_holdout_task_id(task):
            problems.append("task.id: holdout tasks are confirmation-only")
        elif not linter.is_non_holdout_dev_task_id(task):
            problems.append("task.id: not a known non-holdout dev task")
    _check_input(raw, resolve(raw["input"]["path"]), linter, problems)
    problems += contract.problems(raw, resolve(raw["input"]["path"]))

    env_file = raw["route"]["env_file"]
    if env_file and not resolve(env_file).is_file():
        problems.append("route.env_file: file not found")
    url = raw["route"]["model_base_url"]
    if not raw["model"]["id"].startswith((ADAPTER, PROXIED)):
        problems.append(f"model.id: only {PROXIED} and {ADAPTER} models can be held to an approved address")
    if not url:
        problems.append("route.model_base_url: the exact address of the model is required")
    elif not is_plain_url(url):
        problems.append("route.model_base_url: must be a plain http(s) URL without credentials")
    elif is_placeholder(url):
        problems.append("route.model_base_url: is only a placeholder; name the real address of the model")
    elif env_file and resolve(env_file).is_file() and not _keeps_address(raw["model"]["id"], resolve(env_file), url):
        problems.append(f"route.env_file: may set {PROXY_VARIABLE} only to route.model_base_url, on one plain line")
    if any(SECRET_NAME.search(name) for name in raw["scorer"]["env"]):
        problems.append("scorer.env: looks like a secret; keep secrets in route.env_file")
    if not _ignored_or_outside(resolve(raw["state_dir"])):
        problems.append("state_dir: must be gitignored or outside the repository")
    mounts = Path("/proc/mounts")
    if mounts.exists() and in_memory_only(resolve(raw["state_dir"]), mounts.read_text(encoding="utf-8")):
        problems.append("state_dir: is kept in memory only and would be lost at shutdown")
    if raw["task"]["score_weights"] == TOTAL_ONLY_WEIGHTS:
        problems.append("task.score_weights: this task reports one total and no items, so its score cannot be proven")
    if raw["resources"]["probe"] is None and not sys.platform.startswith("linux"):
        problems.append("resources.probe: required when the host is not Linux")

    if auth is None:
        return None
    # The baseline or linter is None only together with a reported problem.
    return Settings(raw, base, auth, auth_sha256, baseline, linter)


def _prompt_items(source: str, problems: list[str]) -> list[tuple[str, bytes]]:
    path = Path(source)
    if path.is_dir():
        files = sorted(p for p in path.iterdir() if p.suffix in (".txt", ".md") and p.is_file())
        return [(p.stem, p.read_bytes()) for p in files]
    if not path.is_file():
        problems.append("prompts: a given path was not found")
        return []
    if path.suffix != ".json":
        return [(path.stem, path.read_bytes())]
    rows = _load_json(path, "prompts", problems)
    if rows is None:
        return []
    items = []
    for row in rows if isinstance(rows, list) else [None]:
        if isinstance(row, str):
            row = {"name": "prompt", "prompt": row}
        if not (isinstance(row, dict) and set(row) == {"name", "prompt"} and all(isinstance(v, str) for v in row.values())):
            problems.append("prompts: a .json file must be a list of strings or {name, prompt} objects")
            return []
        # surrogatepass keeps a lone surrogate visible to the UTF-8 check below.
        items.append((row["name"], row["prompt"].encode("utf-8", "surrogatepass")))
    return items


def load_prompts(sources: Sequence[str], linter: LeakageLinter | None, problems: list[str]) -> list[Prompt]:
    """Reads the whole collection. The number of prompts is whatever is there."""
    items = [item for source in sources for item in _prompt_items(source, problems)]
    if not items and not any(p.startswith("prompts:") for p in problems):
        problems.append("prompts: the collection is empty")
    prompts = []
    for index, (label, data) in enumerate(items, start=1):
        name = f"{index:02d}-{re.sub(r'[^A-Za-z0-9._-]+', '-', label)[:60]}"
        try:
            text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            problems.append(f"prompts: number {index} is not UTF-8 text")
            continue
        if not text.strip():
            problems.append(f"prompts: number {index} is empty")
        elif "\0" in text:
            problems.append(f"prompts: number {index} contains a NUL character")
        elif len(text.encode("utf-8")) > MAX_PROMPT_BYTES:
            problems.append(f"prompts: number {index} is larger than {MAX_PROMPT_BYTES} bytes")
        elif linter and not linter.lint_text(text, profile=PROFILE_A_AUTHORING).passed:
            problems.append(f"prompts: number {index} failed the leakage check")
        prompts.append(Prompt(name, text.encode("utf-8")))
    return prompts


def describe(problems: Sequence[str]) -> str:
    return json.dumps({"status": "not_ready", "compute_started": False, "problems": list(problems)}, indent=2)
