"""The crossing as its own process: harvest -> cull -> enrich, then the gate.

Until 2026-11-30 the crossing ran as a thread inside the dashboard's web
process. A big harvest could push that one process past its memory cap,
at which point the kernel killed the dashboard along with the crossing
and the page went dark. Now the dashboard launches `charon crossing` as
a child process and watches a small JSON status file this module writes.
If the child runs out of memory, the kernel takes the child; the page
stays up and can say what happened. The memory the crossing used goes
back when the child exits, and a parked judge gate survives a restart
because the status is on disk.

The judge leg (the paid one) still runs inside the dashboard, by choice.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

STAGES = ("gather", "cull", "enrich")
STATUS_FILENAME = "crossing.json"
LOG_FILENAME = "crossing.log"

# How often the child rewrites the status file while a stage is busy.
# Every progress callback would be thousands of fsyncs on a big harvest.
WRITE_INTERVAL_SECS = 0.5


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_status_path() -> Path:
    """Where the crossing writes its progress.

    `CHARON_CROSSING_STATUS` overrides; otherwise it sits next to the
    database, so a CHARON_DB_PATH dev setup gets its own file too.
    """
    override = os.environ.get("CHARON_CROSSING_STATUS")
    if override:
        return Path(override).expanduser()
    from charon.db import DB_PATH

    return Path(DB_PATH).parent / STATUS_FILENAME


def fresh_state(start_stage: str, run_id: str | None = None) -> dict[str, Any]:
    """The status document a crossing starts from. Keys mirror the
    dashboard's ferry state so the page needs no translation."""
    if start_stage not in STAGES:
        raise ValueError(f"Unknown crossing stage: {start_stage!r}")
    return {
        "run_id": run_id or uuid.uuid4().hex,
        "pid": os.getpid(),
        "running": True,
        "phase": start_stage,  # gather|cull|enrich|awaiting_judge|done|error
        "started_at": _now_iso(),
        "finished_at": None,
        "error": None,
        "gather": {
            "completed_employers": 0,
            "total_employers": 0,
            "total_new": 0,
            "total_dupes": 0,
            "total_errors": 0,
        },
        "cull": {"limit": 0, "processed": 0, "passed": 0, "refused": 0, "errors": 0},
        "enrich": {
            "limit": 0,
            "processed": 0,
            "recovered": 0,
            "paid": 0,
            "closed": 0,
            "failed": 0,
        },
        "judgeable_count": 0,
    }


class StatusWriter:
    """Owns the status dict and writes it to disk atomically and not too often.

    Stage callbacks arrive from worker threads, so every mutation goes
    through `update` under a lock. `flush` forces a write; stage changes
    and the final state always flush.
    """

    def __init__(self, path: Path, state: dict[str, Any]):
        self.path = Path(path)
        self.state = state
        self._lock = threading.Lock()
        self._last_write = 0.0

    def update(self, mutate: Callable[[dict[str, Any]], None], *, force: bool = False) -> None:
        with self._lock:
            mutate(self.state)
            if force or time.monotonic() - self._last_write >= WRITE_INTERVAL_SECS:
                self._write_locked()

    def flush(self) -> None:
        with self._lock:
            self._write_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self.state))

    def _write_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
        self._last_write = time.monotonic()


def read_status(path: Path) -> dict[str, Any] | None:
    """The last status the crossing wrote, or None if there isn't a usable one.

    A half-written or missing file is treated as "nothing to report";
    `os.replace` in the writer makes that rare, but the reader must never
    raise into the dashboard.
    """
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("phase"), str):
        return None
    return doc


def count_judgeable() -> int:
    """COUNT of what the judge picker will grab: past the cull, usable text,
    not yet judged. The gate count and the gate price both ride on this, so
    it must not drift from the picker's predicate."""
    from charon.db import HAS_USABLE_TEXT_SQL, PAST_CULL_SQL, get_connection

    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT COUNT(*) FROM discoveries WHERE judged_at IS NULL "
            f"AND {PAST_CULL_SQL} AND {HAS_USABLE_TEXT_SQL}"
        )
        return cur.fetchone()[0]
    finally:
        conn.close()


def run_crossing(
    start_stage: str,
    writer: StatusWriter,
    *,
    count_judgeable: Callable[[], int] = count_judgeable,
) -> dict[str, Any]:
    """Harvest -> cull -> enrich, then stop at the judge gate.

    `start_stage` skips the earlier stages, so working the queue never
    forces a full harvest. Per-row errors inside a stage only bump
    counters (each batch function isolates them); a stage-level exception
    runs the crossing aground with phase 'error'. Returns the final state.
    """
    from charon.cull import cull_batch
    from charon.db import get_enrichable_discoveries, get_unculled_discoveries
    from charon.enrich import enrich_batch
    from charon.gather import gather_registry, list_employers, load_registry
    from charon.profile import load_profile

    if start_stage not in STAGES:
        raise ValueError(f"Unknown crossing stage: {start_stage!r}")
    start_idx = STAGES.index(start_stage)

    def fail(msg: str) -> dict[str, Any]:
        def _m(s: dict[str, Any]) -> None:
            s["phase"] = "error"
            s["error"] = msg
            s["running"] = False
            s["finished_at"] = _now_iso()

        writer.update(_m, force=True)
        return writer.snapshot()

    def set_phase(phase: str) -> None:
        writer.update(lambda s: s.__setitem__("phase", phase), force=True)

    try:
        profile = load_profile()
    except Exception as e:  # noqa: BLE001
        return fail(f"profile load failed: {e}")

    # -- gather --
    def on_gather(summary: dict[str, Any]) -> None:
        def _m(s: dict[str, Any]) -> None:
            g = s["gather"]
            g["completed_employers"] += 1
            g["total_new"] += int(summary.get("new", 0) or 0)
            g["total_dupes"] += int(summary.get("dupes", 0) or 0)
            if summary.get("error"):
                g["total_errors"] += 1

        writer.update(_m)

    if start_idx <= 0:
        set_phase("gather")
        try:
            registry = load_registry()
            pairs = list_employers(registry)
            writer.update(
                lambda s: s["gather"].__setitem__("total_employers", len(pairs)), force=True
            )
            gather_registry(on_progress=on_gather)
        except Exception as e:  # noqa: BLE001
            return fail(f"gather: {type(e).__name__}: {e}")

    # -- cull --
    def on_cull(row: dict, outcome: str | None, error: Exception | None) -> None:
        def _m(s: dict[str, Any]) -> None:
            c = s["cull"]
            c["processed"] += 1
            if error is not None:
                c["errors"] += 1
            elif outcome == "refused":
                c["refused"] += 1
            else:
                c["passed"] += 1

        writer.update(_m)

    if start_idx <= 1:
        set_phase("cull")
        try:
            rows = get_unculled_discoveries()
            writer.update(lambda s: s["cull"].__setitem__("limit", len(rows)), force=True)
            cull_batch(rows, profile, on_result=on_cull)
        except Exception as e:  # noqa: BLE001
            return fail(f"cull: {type(e).__name__}: {e}")

    # -- enrich --
    def on_enrich(result: dict[str, Any]) -> None:
        tier = result.get("tier")

        def _m(s: dict[str, Any]) -> None:
            en = s["enrich"]
            en["processed"] += 1
            if tier == "closed":
                en["closed"] += 1
            elif tier == "failed" or result.get("error"):
                en["failed"] += 1
            else:
                en["recovered"] += 1
                if tier == "ai_fallback":
                    en["paid"] += 1

        writer.update(_m)

    if start_idx <= 2:
        set_phase("enrich")
        try:
            targets = get_enrichable_discoveries()
            writer.update(lambda s: s["enrich"].__setitem__("limit", len(targets)), force=True)
            enrich_batch(include_failed=True, profile=profile, on_progress=on_enrich)
        except Exception as e:  # noqa: BLE001
            return fail(f"enrich: {type(e).__name__}: {e}")

    # -- the judge gate --
    try:
        n = count_judgeable()
    except Exception as e:  # noqa: BLE001
        return fail(f"judge count failed: {type(e).__name__}: {e}")

    def _finish(s: dict[str, Any]) -> None:
        s["judgeable_count"] = n
        s["phase"] = "awaiting_judge" if n > 0 else "done"
        s["running"] = False
        s["finished_at"] = _now_iso()

    writer.update(_finish, force=True)
    return writer.snapshot()


def pid_alive(pid: int) -> bool:
    """Is a process with this id still running? Never signals it.

    os.kill(pid, 0) is the POSIX idiom; on Windows os.kill terminates, so
    the check goes through OpenProcess/GetExitCodeProcess instead.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
