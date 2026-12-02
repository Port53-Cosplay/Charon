"""The harvest runs once a day; the later stages are never held back. Also:
a crossing launched outside the dashboard (nightly timer, hand-run CLI) is
adopted so the page shows it and nobody starts a second one."""

import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from charon import crossing, dashboard
from charon.db import add_discovery, get_connection


@pytest.fixture(autouse=True)
def _reset(tmp_path, monkeypatch):
    monkeypatch.setenv("CHARON_CROSSING_STATUS", str(tmp_path / "crossing.json"))
    dashboard._ferry_state.clear()
    dashboard._ferry_state.update(dashboard._fresh_ferry_state())
    dashboard._crossing_proc = None
    for state in (dashboard._gather_state, dashboard._cull_state,
                  dashboard._enrich_state, dashboard._judge_state):
        state["running"] = False
    monkeypatch.setattr(dashboard, "_CROSSING_POLL_SECS", 0.01)
    yield
    dashboard._ferry_state.clear()
    dashboard._ferry_state.update(dashboard._fresh_ferry_state())
    dashboard._crossing_proc = None


def _seed_row(discovered_at: str, last_seen_at: str | None = None) -> int:
    rid = add_discovery(ats="greenhouse", slug="s", company="C", role="R",
                        url=f"https://x/{discovered_at}", dedupe_hash=f"h-{discovered_at}")
    conn = get_connection()
    try:
        conn.execute("UPDATE discoveries SET discovered_at = ?, last_seen_at = ? WHERE id = ?",
                     (discovered_at, last_seen_at, rid))
        conn.commit()
    finally:
        conn.close()
    return rid


def _iso(hours_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


class TestCooldownMath:
    def test_no_history_is_open(self):
        cd = dashboard._harvest_cooldown(None)
        assert cd == {"last_harvest_at": None, "age_hours": None, "blocked": False, "next_at": None}

    def test_inside_window_is_blocked_with_next_time(self):
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        last = (now - timedelta(hours=3)).isoformat()
        cd = dashboard._harvest_cooldown(last, now=now)
        assert cd["blocked"] is True
        assert cd["age_hours"] == 3.0
        assert cd["next_at"] == (now + timedelta(hours=21)).isoformat()

    def test_after_window_is_open(self):
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        cd = dashboard._harvest_cooldown((now - timedelta(hours=24.5)).isoformat(), now=now)
        assert cd["blocked"] is False
        assert cd["age_hours"] == 24.5

    def test_garbage_timestamp_is_open(self):
        assert dashboard._harvest_cooldown("not a date")["blocked"] is False

    def test_naive_timestamp_is_read_as_utc(self):
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        cd = dashboard._harvest_cooldown("2026-12-01T10:00:00", now=now)
        assert cd["age_hours"] == 2.0 and cd["blocked"]


class TestLastHarvest:
    def test_empty_db(self):
        assert dashboard._last_harvest_at() is None

    def test_last_seen_counts_as_a_harvest(self):
        """A harvest that found nothing new still touches last_seen_at."""
        old = _iso(100)
        recent = _iso(2)
        _seed_row(old, last_seen_at=recent)
        assert dashboard._last_harvest_at() == recent

    def test_newest_of_either_column(self):
        _seed_row(_iso(30), last_seen_at=_iso(29))
        newest = _iso(1)
        _seed_row(newest, last_seen_at=None)
        assert dashboard._last_harvest_at() == newest


class TestStartFerryGuard:
    def test_fresh_harvest_refused_inside_24h(self, monkeypatch):
        _seed_row(_iso(3))
        spawned = []
        monkeypatch.setattr(dashboard, "_spawn_crossing", lambda *a: spawned.append(a))
        with pytest.raises(dashboard.DashboardError, match="Harvested 3h ago"):
            dashboard._start_ferry()
        assert spawned == []
        assert dashboard._ferry_status_snapshot()["running"] is False

    def test_force_bypasses(self, monkeypatch):
        _seed_row(_iso(3))

        class _Done:
            def __init__(self, st, path, run_id):
                w = crossing.StatusWriter(path, crossing.fresh_state(st, run_id))
                w.update(lambda s: s.update({"phase": "done", "running": False}), force=True)
                self.returncode = 0

            def poll(self):
                return 0

        monkeypatch.setattr(dashboard, "_spawn_crossing", lambda st, p, r: _Done(st, p, r))
        snap = dashboard._start_ferry("gather", force=True)
        assert snap["running"] is True

    def test_later_stages_are_never_held(self, monkeypatch):
        _seed_row(_iso(1))
        seen = []

        class _Done:
            def __init__(self, st, path, run_id):
                seen.append(st)
                w = crossing.StatusWriter(path, crossing.fresh_state(st, run_id))
                w.update(lambda s: s.update({"phase": "done", "running": False}), force=True)
                self.returncode = 0

            def poll(self):
                return 0

        monkeypatch.setattr(dashboard, "_spawn_crossing", lambda st, p, r: _Done(st, p, r))
        dashboard._start_ferry("cull")
        assert seen == ["cull"]

    def test_open_after_24h(self, monkeypatch):
        _seed_row(_iso(25))
        seen = []

        class _Done:
            def __init__(self, st, path, run_id):
                seen.append(st)
                w = crossing.StatusWriter(path, crossing.fresh_state(st, run_id))
                w.update(lambda s: s.update({"phase": "done", "running": False}), force=True)
                self.returncode = 0

            def poll(self):
                return 0

        monkeypatch.setattr(dashboard, "_spawn_crossing", lambda st, p, r: _Done(st, p, r))
        dashboard._start_ferry()
        assert seen == ["gather"]


class TestStatsFields:
    def test_stats_report_the_cooldown(self):
        _seed_row(_iso(5))
        s = dashboard._stats()
        assert s["harvest_blocked"] is True
        assert s["harvest_age_hours"] == pytest.approx(5.0, abs=0.1)
        assert s["harvest_next_at"]
        assert s["last_harvest_at"] == s["last_gather"]

    def test_stats_open_when_quiet(self):
        _seed_row(_iso(48))
        s = dashboard._stats()
        assert s["harvest_blocked"] is False
        assert s["harvest_next_at"] is None


class TestAdoptForeignCrossing:
    def _write(self, tmp_path, **over):
        doc = crossing.fresh_state("gather", "timer-run")
        doc.update(over)
        (tmp_path / "crossing.json").write_text(json.dumps(doc), encoding="utf-8")

    def test_running_foreign_crossing_blocks_a_new_one(self, tmp_path, monkeypatch):
        monkeypatch.setattr(crossing, "pid_alive", lambda pid: True)
        self._write(tmp_path, running=True, pid=4242, phase="cull")
        with pytest.raises(dashboard.DashboardError, match="already crossing"):
            dashboard._start_ferry("cull")
        snap = dashboard._ferry_status_snapshot()
        assert snap["running"] is True
        assert snap["run_id"] == "timer-run"
        assert snap["phase"] == "cull"

    def test_dead_pid_is_not_adopted(self, tmp_path, monkeypatch):
        monkeypatch.setattr(crossing, "pid_alive", lambda pid: False)
        self._write(tmp_path, running=True, pid=4242)
        assert dashboard._adopt_foreign_crossing() is False
        assert dashboard._ferry_status_snapshot()["running"] is False

    def test_finished_file_is_not_adopted(self, tmp_path, monkeypatch):
        monkeypatch.setattr(crossing, "pid_alive", lambda pid: True)
        self._write(tmp_path, running=False, phase="done")
        assert dashboard._adopt_foreign_crossing() is False

    def test_own_run_is_not_readopted(self, tmp_path, monkeypatch):
        monkeypatch.setattr(crossing, "pid_alive", lambda pid: True)
        self._write(tmp_path, running=True, pid=4242)
        with dashboard._ferry_lock:
            dashboard._ferry_state["run_id"] = "timer-run"
        assert dashboard._adopt_foreign_crossing() is False

    def test_adopted_run_settles_when_it_ends(self, tmp_path, monkeypatch):
        alive = {"v": True}
        monkeypatch.setattr(crossing, "pid_alive", lambda pid: alive["v"])
        monkeypatch.setattr(dashboard, "_count_judgeable", lambda: 2)
        self._write(tmp_path, running=True, pid=4242, phase="enrich")
        assert dashboard._adopt_foreign_crossing() is True
        doc = crossing.read_status(tmp_path / "crossing.json")
        doc.update({"phase": "awaiting_judge", "running": False, "judgeable_count": 2})
        (tmp_path / "crossing.json").write_text(json.dumps(doc), encoding="utf-8")
        alive["v"] = False
        import time
        for _ in range(200):
            snap = dashboard._ferry_status_snapshot()
            if not snap["running"]:
                break
            time.sleep(0.02)
        assert snap["phase"] == "awaiting_judge"
        assert snap["judgeable_count"] == 2
        assert snap["cost_low"] == pytest.approx(2 * dashboard._JUDGE_COST_LOW)
