"""Bounded, secret-free task journal for crash and restart recovery.

Only metadata needed to reason about interrupted work is written: tenant,
session id, action kind, node selector, origin, redacted URL and lifecycle
status.  Leases, approval ids, typed values, cookies, verification predicates
and page content are never stored.  A lease or approval therefore cannot
survive a restart, and an effect whose dispatch was started but never resolved
is reported as ``uncertain`` instead of being replayed.

The file is append-only JSONL and is rewritten atomically when it grows past
the retention cap.  Loading tolerates a torn final line and compacts duplicate
records by ``entry_id``.  On load, every unfinished effect or job is marked
``uncertain``: restart requires a new semantic decision, never an automatic
retry of a possibly-committed effect.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .redaction import redact_url

__all__ = ["TaskJournal"]

# Statuses after which an entry needs no further decision. ``uncertain`` is
# deliberately not here: an unreviewed ambiguous effect must survive compaction
# until an operator acknowledges it, otherwise ordinary traffic silently clears
# the recovery gate.
_TERMINAL = frozenset({"ok", "unverified", "blocked", "failed", "cancelled"})
_ACTIVE_EFFECT = frozenset({"intent", "dispatched"})
_ACTIVE_JOB = frozenset({"queued", "running"})
_MAX_LABEL = 200

# All TaskJournal instances over the same path in one process share a lock so
# an append/compact in one worker cannot erase another worker's live record.
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _clean(value: object, limit: int = _MAX_LABEL) -> str:
    """Strip control characters and cap a journal string.

    Journal fields are metadata, not content.  A page is free to put a secret
    in a URL or an element label, so URLs are redacted by the caller and every
    free-form field is bounded here.
    """
    text = "".join(ch for ch in str(value or "") if ch >= " " and ch != "\x7f")
    return text[:limit]


class TaskJournal:
    """Append-only metadata journal with explicit uncertain-effect reporting."""

    def __init__(
        self,
        path: str | Path,
        *,
        max_entries: int = 500,
        clock: Callable[[], float] | None = None,
    ):
        self.path = Path(path)
        self.max_entries = max(20, int(max_entries))
        self._clock = clock or time.time
        self._lock = _lock_for(self.path)
        self._entries: dict[str, dict[str, Any]] = {}
        self._recovered: list[dict[str, Any]] = []
        self._line_count = 0
        self._load()

    # -- disk --------------------------------------------------------------

    def _read_disk(self) -> tuple[dict[str, dict[str, Any]], int, bool]:
        """Read entries from disk without mutating them.

        Tolerates a torn final line and compacts duplicate records by
        ``entry_id``. An unreadable path raises: a journal that cannot be read
        must be visible to the operator, not silently reported healthy.
        """
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return {}, 0, False
        lines = raw.splitlines()
        entries: dict[str, dict[str, Any]] = {}
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except (ValueError, TypeError):
                # A process can die mid-write; one torn line must not make the
                # whole journal unrecoverable.
                continue
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("entry_id") or "")
            if not entry_id:
                continue
            entries[entry_id] = entry
        torn_tail = bool(raw) and not raw.endswith("\n")
        return entries, len(lines), torn_tail

    def _refresh_from_disk(self) -> None:
        """Merge records appended by another instance before this one writes."""
        try:
            disk, line_count, _torn = self._read_disk()
        except OSError:
            return
        merged = dict(disk)
        for entry_id, entry in self._entries.items():
            merged.setdefault(entry_id, entry)
        self._entries = merged
        self._line_count = line_count

    def _load(self) -> None:
        if not self.path.exists():
            return
        entries, line_count, torn_tail = self._read_disk()
        self._entries = entries
        self._line_count = line_count

        now = float(self._clock())
        changed = False
        for entry_id, entry in list(self._entries.items()):
            entry_type = entry.get("entry_type")
            status = str(entry.get("status") or "")
            active = (entry_type == "effect" and status in _ACTIVE_EFFECT) or (
                entry_type == "job" and status in _ACTIVE_JOB
            )
            if not active:
                continue
            old = dict(entry)
            entry = dict(entry)
            entry["status"] = "uncertain"
            entry["updated_at"] = now
            entry["recovered"] = True
            entry["error"] = "interrupted before the outcome was recorded; review and decide again"
            self._entries[entry_id] = entry
            self._recovered.append(old | {"entry_id": entry_id})
            changed = True

        if changed or torn_tail or line_count > self.max_entries * 4:
            try:
                self._compact(self._entries)
            except OSError:
                # Leaving the old file in place is safe: the next load marks the
                # same unfinished entries uncertain again. The runtime detects
                # unusable paths on read/write and reports them.
                pass

    def _compact(self, entries: dict[str, dict[str, Any]] | None = None) -> None:
        with self._lock:
            source = entries if entries is not None else self._entries
            ordered = sorted(source.values(), key=lambda e: (e.get("updated_at", 0), e.get("entry_id", "")))
            uncertain = [e for e in ordered if e.get("status") == "uncertain"]
            active = [e for e in ordered if e.get("status") not in _TERMINAL and e.get("status") != "uncertain"][
                -self.max_entries :
            ]
            resolved = [e for e in ordered if e.get("status") in _TERMINAL][-self.max_entries :]
            keep = sorted(
                uncertain + active + resolved,
                key=lambda e: (e.get("updated_at", 0), e.get("entry_id", "")),
            )
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            payload = "".join(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n" for entry in keep)
            try:
                with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                # The journal records URLs and job state; keep it private to
                # the process owner (best-effort on filesystems without POSIX
                # mode bits).
                with contextlib.suppress(OSError):
                    os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
                with contextlib.suppress(OSError):
                    os.chmod(self.path, 0o600)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
            self._line_count = len(keep)
            self._entries = {str(e["entry_id"]): e for e in keep}

    def _append(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._refresh_from_disk()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
            with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            with contextlib.suppress(OSError):
                os.chmod(self.path, 0o600)
            self._entries[str(entry["entry_id"])] = entry
            self._line_count += 1
            if self._line_count > self.max_entries * 4:
                self._compact()

    def _update(self, entry_id: str, **changes: Any) -> None:
        if not entry_id:
            return
        with self._lock:
            existing = self._entries.get(entry_id)
            if existing is None:
                return
            updated = dict(existing)
            updated.update(changes)
            updated["updated_at"] = float(self._clock())
            self._append(updated)

    # -- effects -----------------------------------------------------------

    def effect_intent(
        self,
        *,
        tenant: str,
        session_id: str,
        action_hash: str,
        kind: str,
        node: str = "",
        origin: str = "",
        url: str = "",
        sensitive: bool = False,
        requires_approval: bool = False,
        has_predicate: bool = False,
    ) -> str:
        """Record an effect *before* dispatch.  Returns its journal id.

        ``action_hash`` is omitted for sensitive actions: the hash covers a
        digest of the secret value, and a journal is deliberately not the place
        to keep even a derived form of it.
        """
        entry_id = "fx_" + secrets.token_hex(10)
        now = float(self._clock())
        entry: dict[str, Any] = {
            "entry_id": entry_id,
            "entry_type": "effect",
            "tenant": _clean(tenant),
            "session_id": _clean(session_id),
            "action_hash": "" if sensitive else _clean(action_hash, 80),
            "kind": _clean(kind, 40),
            "node": _clean(node),
            "origin": _clean(origin, 120),
            "url": redact_url(str(url or ""))[:400],
            "sensitive": bool(sensitive),
            "requires_approval": bool(requires_approval),
            "has_predicate": bool(has_predicate),
            "dispatched": False,
            "verified": False,
            "status": "intent",
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        self._append(entry)
        return entry_id

    def effect_dispatched(self, entry_id: str) -> None:
        self._update(entry_id, status="dispatched", dispatched=True)

    def effect_outcome(
        self,
        entry_id: str,
        *,
        status: str,
        verified: bool = False,
        dispatched: bool = True,
        error: str = "",
    ) -> None:
        self._update(
            entry_id,
            status=_clean(status, 40) or "uncertain",
            verified=bool(verified),
            dispatched=bool(dispatched),
            error=_clean(error),
        )

    # -- jobs --------------------------------------------------------------

    def job_start(self, job_id: str, *, tenant: str, session_id: str, total_steps: int) -> str:
        """Record a queued job.  The goal text is not stored: it can contain
        user data and is not needed to know that an effect was interrupted."""
        now = float(self._clock())
        entry = {
            "entry_id": _clean(job_id, 80),
            "entry_type": "job",
            "tenant": _clean(tenant),
            "session_id": _clean(session_id),
            "total_steps": max(0, int(total_steps)),
            "completed_steps": 0,
            "status": "queued",
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        self._append(entry)
        return str(entry["entry_id"])

    def job_update(
        self,
        job_id: str,
        *,
        status: str,
        completed_steps: int = 0,
        error: str = "",
    ) -> None:
        self._update(
            job_id,
            status=_clean(status, 40) or "uncertain",
            completed_steps=max(0, int(completed_steps)),
            error=_clean(error),
        )

    # -- recovery ----------------------------------------------------------

    def uncertain_effects(self, tenant: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                dict(entry)
                for entry in self._entries.values()
                if entry.get("entry_type") == "effect"
                and entry.get("status") == "uncertain"
                and (tenant is None or entry.get("tenant") == tenant)
            ]
        rows.sort(key=lambda e: e.get("updated_at", 0), reverse=True)
        return rows

    def interrupted_jobs(self, tenant: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                dict(entry)
                for entry in self._entries.values()
                if entry.get("entry_type") == "job"
                and entry.get("status") == "uncertain"
                and (tenant is None or entry.get("tenant") == tenant)
            ]
        rows.sort(key=lambda e: e.get("updated_at", 0), reverse=True)
        return rows

    def recovery_report(self, tenant: str | None = None) -> dict[str, Any]:
        effects = self.uncertain_effects(tenant)
        jobs = self.interrupted_jobs(tenant)
        return {
            "journal_enabled": True,
            "uncertain_effects": effects,
            "interrupted_jobs": jobs,
            "counts": {
                "uncertain_effects": len(effects),
                "interrupted_jobs": len(jobs),
            },
        }
