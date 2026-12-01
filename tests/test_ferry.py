"""Tests for the ferry — the crossing (gather → cull → enrich, in a child
process) → the judge gate → the in-process judge leg."""

import json
import threading
import time

import pytest

import charon.cull
import charon.db
import charon.enrich
import charon.gather
import charon.profile
import charon.screen
from charon import crossing, dashboard


@pytest.fixture(autouse=True)
def _reset_pipeline_state(tmp_path, monkeypatch):
    """Fresh ferry + legacy job state for every test, and a status file in tmp."""
    monkeypatch.setenv("CHARON_CROSSING_STATUS", str(tmp_path / "crossing.json"))
    dashboard._ferry_state.clear()
    dashboard._ferry_state.update(dashboard._fresh_ferry_state())
    dashboard._crossing_proc = None
    for state in (
        dashboard._gather_state,
        dashboard._cull_state,
        dashboard._enrich_state,
        dashboard._judge_state,
    ):
        state["running"] = False
    monkeypatch.setattr(dashboard, "_CROSSING_POLL_SECS", 0.01)
    yield
    dashboard._ferry_state.clear()
    dashboard._ferry_state.update(dashboard._fresh_ferry_state())
    dashboard._crossing_proc = None


def _mock_chain_stages(monkeypatch, *, judgeable=5):
    """Stub every stage the crossing calls."""
    monkeypatch.setattr(charon.profile, "load_profile", lambda: {})
    monkeypatch.setattr(
        charon.gather, "load_registry", lambda: {"greenhouse": [{"slug": "a", "name": "A"}]}
    )
    monkeypatch.setattr(
        charon.gather, "list_employers", lambda reg, ats=None, **kw: [("greenhouse", {"slug": "a"})]
    )

    def fake_gather(on_progress=None, **kw):
        if on_progress:
            on_progress({"new": 3, "dupes": 1, "error": None})
        return []

    monkeypatch.setattr(charon.gather, "gather_registry", fake_gather)
    monkeypatch.setattr(
        charon.db, "get_unculled_discoveries", lambda **kw: [{"id": 1}, {"id": 2}]
    )

    def fake_cull(rows, profile, *, on_result=None, **kw):
        for row in rows:
            if on_result:
                on_result(row, "passed", None)

    monkeypatch.setattr(charon.cull, "cull_batch", fake_cull)
    monkeypatch.setattr(
        charon.db, "get_enrichable_discoveries", lambda **kw: [{"id": 1}]
    )

    def fake_enrich(on_progress=None, **kw):
        if on_progress:
            on_progress({"tier": "jsonld"})
        return []

    monkeypatch.setattr(charon.enrich, "enrich_batch", fake_enrich)
    monkeypatch.setattr(dashboard, "_count_judgeable", lambda: judgeable)


class _FakeProc:
    """Stands in for the Popen: runs the real crossing in a thread."""

    def __init__(self, start_stage, status_path, run_id, *, before_exit=None):
        self.returncode = None
        self._before_exit = before_exit

        def _run():
            writer = crossing.StatusWriter(status_path, crossing.fresh_state(start_stage, run_id))
            writer.flush()
            crossing.run_crossing(start_stage, writer, count_judgeable=dashboard._count_judgeable)
            if self._before_exit:
                self._before_exit(writer)
            self.returncode = 0

        self._t = threading.Thread(target=_run, daemon=True)
        self._t.start()

    def poll(self):
        return self.returncode


def _fake_spawn(monkeypatch, **proc_kwargs):
    spawned = []

    def spawn(start_stage, status_path, run_id):
        proc = _FakeProc(start_stage, status_path, run_id, **proc_kwargs)
        spawned.append((start_stage, status_path, run_id, proc))
        return proc

    monkeypatch.setattr(dashboard, "_spawn_crossing", spawn)
    return spawned


def _wait_for_ferry_idle(timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        snap = dashboard._ferry_status_snapshot()
        if not snap["running"]:
            return snap
        time.sleep(0.02)
    return dashboard._ferry_status_snapshot()


# ── the crossing, through the dashboard ──────────────────────────────


def test_ferry_chain_pauses_at_judge_gate(monkeypatch):
    _mock_chain_stages(monkeypatch, judgeable=5)
    spawned = _fake_spawn(monkeypatch)
    first = dashboard._start_ferry()
    assert first["running"] is True
    assert first["phase"] == "gather"
    snap = _wait_for_ferry_idle()

    assert spawned[0][0] == "gather"
    assert spawned[0][2] == snap["run_id"]
    assert snap["phase"] == "awaiting_judge"
    assert snap["running"] is False
    assert snap["judgeable_count"] == 5
    assert snap["cost_low"] == pytest.approx(5 * dashboard._JUDGE_COST_LOW)
    assert snap["cost_high"] == pytest.approx(5 * dashboard._JUDGE_COST_HIGH)
    assert snap["est_minutes_low"] >= 1
    # Stage counters flowed through the status file
    assert snap["gather"]["total_new"] == 3
    assert snap["cull"]["processed"] == 2
    assert snap["cull"]["passed"] == 2
    assert snap["enrich"]["recovered"] == 1


def test_ferry_chain_zero_judgeable_goes_done(monkeypatch):
    _mock_chain_stages(monkeypatch, judgeable=0)
    _fake_spawn(monkeypatch)
    dashboard._start_ferry()
    snap = _wait_for_ferry_idle()
    assert snap["phase"] == "done"
    assert snap["running"] is False


def test_ferry_stage_error_runs_aground(monkeypatch):
    _mock_chain_stages(monkeypatch)

    def exploding_cull(rows, profile, **kw):
        raise RuntimeError("deepseek down")

    monkeypatch.setattr(charon.cull, "cull_batch", exploding_cull)
    _fake_spawn(monkeypatch)
    dashboard._start_ferry()
    snap = _wait_for_ferry_idle()

    assert snap["phase"] == "error"
    assert "deepseek down" in snap["error"]
    assert snap["running"] is False


def test_ferry_from_cull_skips_harvest(monkeypatch):
    _mock_chain_stages(monkeypatch, judgeable=3)

    def no_gather(**kw):
        raise AssertionError("gather must not run when starting from cull")

    monkeypatch.setattr(charon.gather, "gather_registry", no_gather)
    spawned = _fake_spawn(monkeypatch)
    dashboard._start_ferry("cull")
    snap = _wait_for_ferry_idle()

    assert spawned[0][0] == "cull"
    assert snap["phase"] == "awaiting_judge"
    assert snap["gather"]["completed_employers"] == 0    # untouched
    assert snap["cull"]["processed"] == 2                # cull + enrich still ran
    assert snap["enrich"]["recovered"] == 1


def test_ferry_from_judge_goes_straight_to_gate_without_a_child(monkeypatch):
    _mock_chain_stages(monkeypatch, judgeable=7)
    spawned = _fake_spawn(monkeypatch)
    snap = dashboard._start_ferry("judge")

    assert spawned == []                      # nothing launched
    assert snap["phase"] == "awaiting_judge"
    assert snap["running"] is False
    assert snap["judgeable_count"] == 7
    assert snap["cull"]["processed"] == 0


def test_child_killed_mid_stage_is_reported_not_swallowed(monkeypatch, tmp_path):
    """The memory-cap case: the child vanishes while a stage is running and
    never writes a terminal phase. The page must say so and name the stage."""
    _mock_chain_stages(monkeypatch)

    class _Dying:
        def __init__(self, start_stage, status_path, run_id):
            w = crossing.StatusWriter(status_path, crossing.fresh_state(start_stage, run_id))
            w.update(lambda s: s.__setitem__("phase", "enrich"), force=True)
            w.update(lambda s: s["gather"].__setitem__("total_new", 3098), force=True)
            self.returncode = -9

        def poll(self):
            return self.returncode

    monkeypatch.setattr(dashboard, "_spawn_crossing", lambda st, p, r: _Dying(st, p, r))
    dashboard._start_ferry()
    snap = _wait_for_ferry_idle()

    assert snap["phase"] == "error"
    assert snap["running"] is False
    assert "died during enrich" in snap["error"]
    assert "out of memory" in snap["error"]
    assert "start again from 'enrich'" in snap["error"]
    assert snap["gather"]["total_new"] == 3098           # what it had done is kept


def test_status_from_another_run_is_ignored(monkeypatch, tmp_path):
    """A hand-run `charon crossing`, or a stale file, must not masquerade
    as the dashboard's run."""
    _mock_chain_stages(monkeypatch, judgeable=2)
    status_path = tmp_path / "crossing.json"

    class _Silent:
        """Writes a status under the WRONG run id, then exits clean."""

        def __init__(self, start_stage, path, run_id):
            w = crossing.StatusWriter(path, crossing.fresh_state("cull", "someone-else"))
            w.update(lambda s: s.__setitem__("phase", "done"), force=True)
            w.update(lambda s: s.__setitem__("running", False), force=True)
            self.returncode = 0

        def poll(self):
            return self.returncode

    monkeypatch.setattr(dashboard, "_spawn_crossing", lambda st, p, r: _Silent(st, p, r))
    dashboard._start_ferry()
    snap = _wait_for_ferry_idle()

    # Nothing of ours was ever written, so the phase is still "gather" when
    # the child exits: that is a death, not a "done" borrowed from another run.
    assert snap["phase"] == "error"
    assert "died during gather" in snap["error"]
    assert status_path.exists()


def test_start_ferry_clears_the_previous_status_file(monkeypatch, tmp_path):
    _mock_chain_stages(monkeypatch, judgeable=1)
    status_path = tmp_path / "crossing.json"
    status_path.write_text(json.dumps({"run_id": "old", "phase": "awaiting_judge", "running": False}))
    seen = {}

    class _Peek:
        def __init__(self, start_stage, path, run_id):
            seen["existed_at_spawn"] = path.exists()
            w = crossing.StatusWriter(path, crossing.fresh_state(start_stage, run_id))
            crossing.run_crossing(start_stage, w, count_judgeable=dashboard._count_judgeable)
            self.returncode = 0

        def poll(self):
            return self.returncode

    monkeypatch.setattr(dashboard, "_spawn_crossing", lambda st, p, r: _Peek(st, p, r))
    dashboard._start_ferry()
    _wait_for_ferry_idle()
    assert seen["existed_at_spawn"] is False


def test_launch_failure_is_an_error_state(monkeypatch):
    _mock_chain_stages(monkeypatch)

    def cannot(st, p, r):
        raise OSError("no python here")

    monkeypatch.setattr(dashboard, "_spawn_crossing", cannot)
    snap = dashboard._start_ferry()
    assert snap["phase"] == "error"
    assert snap["running"] is False
    assert "could not launch" in snap["error"]


def test_start_ferry_rejects_unknown_stage():
    with pytest.raises(dashboard.DashboardError, match="Unknown ferry stage"):
        dashboard._start_ferry("teleport")


def test_ferry_refuses_while_legacy_job_runs():
    dashboard._cull_state["running"] = True
    with pytest.raises(dashboard.DashboardError, match="cull"):
        dashboard._start_ferry()


def test_legacy_jobs_refuse_while_ferry_runs():
    dashboard._ferry_state["running"] = True
    with pytest.raises(dashboard.DashboardError, match="ferry"):
        dashboard._start_cull_batch(10)
    with pytest.raises(dashboard.DashboardError, match="ferry"):
        dashboard._start_enrich_batch(10)
    with pytest.raises(dashboard.DashboardError, match="ferry"):
        dashboard._start_gather()
    with pytest.raises(dashboard.DashboardError, match="ferry"):
        dashboard._start_judge_batch(10)


# ── restoring state across a dashboard restart ────────────────────────


def _write_status(tmp_path, **overrides):
    doc = crossing.fresh_state(overrides.pop("start_stage", "gather"), overrides.pop("run_id", "r-old"))
    doc.update(overrides)
    (tmp_path / "crossing.json").write_text(json.dumps(doc), encoding="utf-8")
    return doc


def test_restore_brings_back_a_parked_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(dashboard, "_count_judgeable", lambda: 12)
    _write_status(tmp_path, phase="awaiting_judge", running=False, judgeable_count=12,
                  finished_at="2026-11-30T16:00:00+00:00")
    dashboard._restore_crossing_state()
    snap = dashboard._ferry_status_snapshot()
    assert snap["phase"] == "awaiting_judge"
    assert snap["running"] is False
    assert snap["judgeable_count"] == 12
    assert snap["cost_low"] == pytest.approx(12 * dashboard._JUDGE_COST_LOW)
    assert snap["run_id"] == "r-old"


def test_restore_reports_a_crossing_that_died_while_the_dashboard_was_down(monkeypatch, tmp_path):
    monkeypatch.setattr(crossing, "pid_alive", lambda pid: False)
    _write_status(tmp_path, phase="cull", running=True, pid=424242)
    dashboard._restore_crossing_state()
    snap = dashboard._ferry_status_snapshot()
    assert snap["phase"] == "error"
    assert snap["running"] is False
    assert "died during cull" in snap["error"]


def test_restore_adopts_a_crossing_that_is_still_running(monkeypatch, tmp_path):
    alive = {"v": True}
    monkeypatch.setattr(crossing, "pid_alive", lambda pid: alive["v"])
    monkeypatch.setattr(dashboard, "_count_judgeable", lambda: 0)
    _write_status(tmp_path, phase="enrich", running=True, pid=424242)
    dashboard._restore_crossing_state()
    assert dashboard._ferry_status_snapshot()["running"] is True
    assert dashboard._ferry_status_snapshot()["phase"] == "enrich"

    # The child finishes on its own and writes its final state; the watcher sees the pid go.
    doc = crossing.read_status(tmp_path / "crossing.json")
    doc.update({"phase": "done", "running": False, "finished_at": "2026-12-01T00:00:00+00:00"})
    (tmp_path / "crossing.json").write_text(json.dumps(doc), encoding="utf-8")
    alive["v"] = False
    snap = _wait_for_ferry_idle()
    assert snap["phase"] == "done"


def test_restore_with_no_file_is_a_noop(tmp_path):
    dashboard._restore_crossing_state()
    assert dashboard._ferry_status_snapshot()["phase"] == "idle"


def test_restore_never_clobbers_a_running_ferry(tmp_path):
    _write_status(tmp_path, phase="done", running=False)
    with dashboard._ferry_lock:
        dashboard._ferry_state["running"] = True
        dashboard._ferry_state["phase"] = "judge"
    dashboard._restore_crossing_state()
    assert dashboard._ferry_status_snapshot()["phase"] == "judge"


# ── the judge leg (in-process, unchanged) ─────────────────────────────


def test_ferry_judge_requires_the_gate(monkeypatch):
    monkeypatch.setattr(dashboard, "_count_judgeable", lambda: 3)
    canaries = []
    monkeypatch.setattr(dashboard, "_api_canary", lambda: canaries.append(1))
    with pytest.raises(dashboard.DashboardError, match="judge gate"):
        dashboard._start_ferry_judge()      # phase is 'idle'
    assert not canaries                     # no canary spend when not at the gate


def test_ferry_judge_canary_blocks_on_empty_balance(monkeypatch):
    monkeypatch.setattr(dashboard, "_count_judgeable", lambda: 3)

    def broke_canary():
        raise dashboard.DashboardError("Anthropic balance is empty — top up.")
    monkeypatch.setattr(dashboard, "_api_canary", broke_canary)

    with dashboard._ferry_lock:
        dashboard._ferry_state["phase"] = "awaiting_judge"
    with pytest.raises(dashboard.DashboardError, match="balance is empty"):
        dashboard._start_ferry_judge()
    snap = dashboard._ferry_status_snapshot()
    assert snap["running"] is False          # nothing launched
    assert snap["phase"] == "awaiting_judge"  # gate intact


def test_ferry_judge_leg_runs_to_done(monkeypatch):
    monkeypatch.setattr(dashboard, "_api_canary", lambda: None)
    # _count_judgeable: 2 at start, 0 after the batch drains the gate
    counts = iter([2, 0])
    monkeypatch.setattr(dashboard, "_count_judgeable", lambda: next(counts, 0))
    monkeypatch.setattr(charon.profile, "load_profile", lambda: {})

    def fake_judge_batch(*, profile, limit=None, on_progress=None, **kw):
        assert limit is None                    # full-gate batch passes no limit
        for i in (1, 2):
            if on_progress:
                on_progress({"screened_status": "ready" if i == 1 else "rejected"})
        return []

    monkeypatch.setattr(charon.screen, "judge_batch", fake_judge_batch)

    with dashboard._ferry_lock:
        dashboard._ferry_state["phase"] = "awaiting_judge"
    dashboard._start_ferry_judge()
    snap = _wait_for_ferry_idle()

    assert snap["phase"] == "done"
    assert snap["judge"]["limit"] == 2
    assert snap["judge"]["processed"] == 2
    assert snap["judge"]["ready_added"] == 1
    assert snap["judge"]["refused_added"] == 1


def test_ferry_judge_partial_batch_reparks_the_gate(monkeypatch):
    monkeypatch.setattr(dashboard, "_api_canary", lambda: None)
    # Gate holds 10; judge 3; 7 remain → back to awaiting_judge with fresh
    # estimates, and the batch limit reflects the partial size.
    counts = iter([10, 7])
    monkeypatch.setattr(dashboard, "_count_judgeable", lambda: next(counts, 7))
    monkeypatch.setattr(charon.profile, "load_profile", lambda: {})

    seen_limits = []

    def fake_judge_batch(*, profile, limit=None, on_progress=None, **kw):
        seen_limits.append(limit)
        for _ in range(limit):
            if on_progress:
                on_progress({"screened_status": "ready"})
        return []

    monkeypatch.setattr(charon.screen, "judge_batch", fake_judge_batch)

    with dashboard._ferry_lock:
        dashboard._ferry_state["phase"] = "awaiting_judge"
    dashboard._start_ferry_judge(3)
    snap = _wait_for_ferry_idle()

    assert seen_limits == [3]
    assert snap["phase"] == "awaiting_judge"     # re-parked, not done
    assert snap["judge"]["limit"] == 3
    assert snap["judge"]["processed"] == 3
    assert snap["judgeable_count"] == 7
    assert snap["cost_low"] == pytest.approx(7 * dashboard._JUDGE_COST_LOW)


def test_ferry_judge_rejects_bad_limit():
    with dashboard._ferry_lock:
        dashboard._ferry_state["phase"] = "awaiting_judge"
    with pytest.raises(dashboard.DashboardError, match="at least 1"):
        dashboard._start_ferry_judge(0)


def test_stats_cullable_counts_only_fresh_rows():
    from charon.db import add_discovery, get_connection

    ids = []
    for i in range(4):
        ids.append(add_discovery(
            ats="greenhouse", slug=f"s{i}", company=f"C{i}", role="Analyst",
            url=f"https://x/{i}", dedupe_hash=f"h{i}",
        ))

    conn = get_connection()
    try:
        # ids[1]: already culled; ids[2]: already judged; ids[3]: rejected
        conn.execute("UPDATE discoveries SET culled_at = '2026-01-01' WHERE id = ?", (ids[1],))
        conn.execute("UPDATE discoveries SET judged_at = '2026-01-01' WHERE id = ?", (ids[2],))
        conn.execute("UPDATE discoveries SET screened_status = 'rejected' WHERE id = ?", (ids[3],))
        conn.commit()
    finally:
        conn.close()

    assert dashboard._stats()["cullable"] == 1
