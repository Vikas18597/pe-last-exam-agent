"""Durable single-writer state: an OS lock and an append-only attempt ledger."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable

from tools.garage._common import (
    append_jsonl_chained,
    atomic_write_json,
    fsync_dir_best_effort,
    read_jsonl,
    strict_json_load_file,
    utc_now_iso,
    verify_jsonl_chain,
)

from . import PipelineError


SHARING_RETRY_SEC = 10


def when_free(action: Callable[[], Any]) -> Any:
    """Windows refuses to open a file while another process swaps it in, and the
    other way round. That passes in moments, so only a lasting refusal is real."""
    deadline = time.monotonic() + SHARING_RETRY_SEC
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def write_json(path: Path, value: Any) -> str:
    return when_free(lambda: atomic_write_json(path, value))


def read_json(path: Path) -> Any:
    """The parsed file, or None when there is no such file."""
    try:
        return when_free(lambda: strict_json_load_file(path))
    except FileNotFoundError:
        return None


class OsLock:
    """An advisory lock the operating system drops when its holder dies.

    Unlike a PID file it cannot go stale, so two restarts can never both decide
    that a dead owner's lock is theirs.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fh: Any = None

    def try_acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def acquire(self, timeout_sec: float, poll_sec: float = 0.1) -> bool:
        deadline = time.monotonic() + timeout_sec
        while not self.try_acquire():
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_sec)
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self._fh.close()
            self._fh = None


def is_held(path: Path) -> bool:
    """True when a live process holds the lock at `path`."""
    lock = OsLock(path)
    if lock.try_acquire():
        lock.release()
        return False
    return True


def create_exclusive(path: Path, data: bytes) -> bool:
    """Creates `path` once. Exactly one of any number of callers gets True."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0))
    except FileExistsError:
        return False
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    fsync_dir_best_effort(path.parent)
    return True


class Ledger:
    """Append-only, hash-chained events. The caller must hold the state lock."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._drop_torn_tail()
        ok, errors = verify_jsonl_chain(self.path)
        if not ok:
            raise PipelineError("ledger_corrupt", f"{self.path}: {errors[0]}")
        self.batches: dict[str, dict[str, Any]] = {}
        self.attempts: dict[str, dict[str, Any]] = {}
        self.denied_authorizations: set[str] = set()
        for row in read_jsonl(self.path):
            self._fold(row)

    def _drop_torn_tail(self) -> None:
        # An event is acted on only after its append returns, so a line without
        # its newline describes something that never happened.
        if not self.path.exists():
            return
        data = self.path.read_bytes()
        if not data or data.endswith(b"\n"):
            return
        keep = data.rfind(b"\n") + 1
        with open(self.path, "r+b") as fh:
            fh.truncate(keep)
            fh.flush()
            os.fsync(fh.fileno())

    def append(self, event: str, **fields: Any) -> dict[str, Any]:
        row = append_jsonl_chained(self.path, {"event": event, "at": utc_now_iso(), **fields})
        self._fold(row)
        return row

    def _fold(self, row: dict[str, Any]) -> None:
        event = row["event"]
        if event == "batch_planned":
            self.batches[row["batch"]] = row
            for attempt in row["attempts"]:
                self.attempts.setdefault(
                    attempt["id"], {**attempt, "batch": row["batch"], "launches": 0, "state": "planned"}
                )
            return
        if event == "access_denied":  # written by earlier versions only
            self.denied_authorizations.add(row["authorization_sha256"])
            return
        attempt = self.attempts[row["attempt"]]
        if event == "reserved":
            attempt.update(
                state="reserved",
                launches=row["launch"],
                authorization=row["authorization"],
                authorization_sha256=row["authorization_sha256"],
                reserved_credits=row["credits"],
                contract_sha256=row.get("contract_sha256"),
            )
        elif event == "accepted":
            attempt.update(state="accepted", accepted_at=row["at"], worker_pid=row["worker_pid"])
        elif event == "started":
            attempt.update(state="started", job_id=row["job_id"], started_at=row["started_at"])
        elif event == "launch_voided":
            attempt.update(state="planned")
        elif event == "uncertain":
            attempt.update(state="uncertain", reason=row["reason"])
        elif event == "finished":
            attempt.update(
                state="finished", outcome=row["outcome"], evidence_sha256=row["evidence_sha256"],
                score_check=row.get("score_check"),
            )
            # One event carries both facts, so no crash can keep the result and
            # forget that this approval lost its access.
            if row["outcome"] == "access_denied":
                self.denied_authorizations.add(attempt["authorization_sha256"])
        elif event == "rechecked":
            attempt.update(score_check=row["score_check"])
        elif event == "released":
            attempt.setdefault("released", []).extend(row["containers"])
