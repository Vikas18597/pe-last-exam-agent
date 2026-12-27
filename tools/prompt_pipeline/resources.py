"""Memory admission and task-container ownership (experiment-architecture §2, §8)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from . import PipelineError

HOST_PER_RUN_MIB = 450
SOLVER_MIB = 220
MIN_HOST_FREE_MIB = 2560
MIN_COMMIT_FREE = 0.20
MIN_DOCKER_FREE_MIB = 1024
TASK_CONTAINER = "__env-main-1"
_UNITS = {"B": 1 / 1024**2, "KIB": 1 / 1024, "MIB": 1, "GIB": 1024, "TIB": 1024**2}


def _output(argv: Sequence[str], timeout: float = 60) -> str:
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PipelineError("probe_failed", type(exc).__name__) from exc
    if done.returncode:
        raise PipelineError("probe_failed", f"{Path(argv[0]).name} exited {done.returncode}")
    return done.stdout


def memory(probe: Sequence[str] | None) -> dict[str, float]:
    keys = ("host_avail_mib", "commit_limit_mib", "commit_used_mib", "docker_avail_mib")
    if probe:
        try:
            row = json.loads(_output(probe))
            values = {key: float(row[key]) for key in keys}
        except (ValueError, KeyError, TypeError) as exc:
            raise PipelineError("probe_failed", "the probe did not report every memory value") from exc
    else:
        rows = dict(re.findall(r"^(\w+):\s+(\d+) kB$", Path("/proc/meminfo").read_text(), re.MULTILINE))
        available = int(rows["MemAvailable"]) / 1024
        values = dict(zip(keys, (available, int(rows["CommitLimit"]) / 1024, int(rows["Committed_AS"]) / 1024, available)))
    if values["commit_limit_mib"] <= 0:
        raise PipelineError("probe_failed", "the commit limit must be positive")
    return values


def containers(docker: Sequence[str]) -> list[str]:
    return _output([*docker, "ps", "--filter", "name=__env-", "--format", "{{.Names}}"]).split()


def container_rss(docker: Sequence[str], names: Sequence[str]) -> dict[str, float]:
    if not names:
        return {}
    rows = _output([*docker, "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}", *names])
    usage = {}
    for row in rows.splitlines():
        match = re.match(r"(\S+)\t([\d.]+)\s*([KMGT]?i?B)", row)
        if match and match.group(3).upper() in _UNITS:
            usage[match.group(1)] = float(match.group(2)) * _UNITS[match.group(3).upper()]
    return usage


def compose_name(trial: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "-", trial.lower())


def owned(names: Iterable[str], trials: Iterable[str]) -> list[str]:
    prefixes = tuple(f"{compose_name(trial)}__env-" for trial in trials)
    return [name for name in names if prefixes and name.startswith(prefixes)]


def verifier_need_mib(peak_mib: int) -> int:
    return max(700, peak_mib + 50)


def admission(
    resources: dict[str, Any], peak_mib: int, active: Sequence[tuple[int, Callable[[], Sequence[str]]]]
) -> str | None:
    """None when one more run fits, otherwise why it has to wait.

    `active` has the verifier peak and a trial-name lookup for every unsettled run.
    Look names up only after listing containers: a run creates its trial folder
    first, so the other order would mistake its new container for a stranger's.
    We cannot see when the official runner starts a verifier, so each active run
    keeps its full verifier allowance reserved.
    """
    try:
        free = memory(resources["probe"])
        task_containers = [n for n in containers(resources["docker"]) if n.endswith(TASK_CONTAINER)]
        rss = container_rss(resources["docker"], task_containers)
    except PipelineError as exc:
        return exc.code
    reserve = 0.0
    unseen = 0
    ours: set[str] = set()
    for run_peak, trials in active:
        mine = owned(task_containers, trials())
        ours.update(mine)
        if not mine:
            unseen += 1
            reserve += SOLVER_MIB + verifier_need_mib(run_peak)
        for name in mine:
            reserve += max(0.0, verifier_need_mib(run_peak) - rss.get(name, 0.0))
    if set(task_containers) - ours:
        return "external_task_container"

    host = HOST_PER_RUN_MIB * (1 + unseen)
    if free["host_avail_mib"] - host < MIN_HOST_FREE_MIB:
        return "host_memory"
    limit = free["commit_limit_mib"]
    if (limit - free["commit_used_mib"] - host) / limit < MIN_COMMIT_FREE:
        return "commit_memory"
    if free["docker_avail_mib"] - (SOLVER_MIB + verifier_need_mib(peak_mib) + reserve) < MIN_DOCKER_FREE_MIB:
        return "docker_memory"
    return None


def stop(docker: Sequence[str], name: str) -> bool:
    try:
        _output([*docker, "stop", name], timeout=120)
    except PipelineError:
        return False
    return True
