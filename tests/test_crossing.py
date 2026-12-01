"""The crossing as its own process: status file, stage sequence, liveness."""

import json
import os
import threading

import pytest

import charon.cull
import charon.db
import charon.enrich
import charon.gather
import charon.profile
from charon import crossing
from charon.crossing import (
    StatusWriter,
    default_status_path,
    fresh_state,
    pid_alive,
    read_status,
    run_crossing,
)


def _stub_stages(monkeypatch):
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
            on_progress({"new": 0, "dupes": 0, "error": "boom"})
        return []

    monkeypatch.setattr(charon.gather, "gather_registry", fake_gather)
    monkeypatch.setattr(charon.db, "get_unculled_discoveries", lambda **kw: [{"id": 1}, {"id": 2}])

    def fake_cull(rows, profile, *, on_result=None, **kw):
        if on_result:
            on_result(rows[0], "passed", None)
            on_result(rows[1], "refused", None)

    monkeypatch.setattr(charon.cull, "cull_batch", fake_cull)
    monkeypatch.setattr(charon.db, "get_enrichable_discoveries", lambda **kw: [{"id": 1}])

    def fake_enrich(on_progress=None, **kw):
        if on_progress:
            on_progress({"tier": "ai_fallback"})
        return []

    monkeypatch.setattr(charon.enrich, "enrich_batch", fake_enrich)


class TestStatusFile:
    def test_default_path_sits_next_to_the_db(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CHARON_CROSSING_STATUS", raising=False)
        monkeypatch.setattr(charon.db, "DB_PATH", tmp_path / "x" / "charon.db")
        assert default_status_path() == tmp_path / "x" / "crossing.json"

    def test_env_override(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CHARON_CROSSING_STATUS", str(tmp_path / "elsewhere.json"))
        assert default_status_path() == tmp_path / "elsewhere.json"

    def test_fresh_state_rejects_unknown_stage(self):
        with pytest.raises(ValueError, match="Unknown crossing stage"):
            fresh_state("judge")

    def test_writer_round_trips_atomically(self, tmp_path):
        path = tmp_path / "crossing.json"
        w = StatusWriter(path, fresh_state("cull", run_id="abc"))
        w.flush()
        doc = read_status(path)
        assert doc["run_id"] == "abc"
        assert doc["phase"] == "cull"
        assert doc["pid"] == os.getpid()
        assert not path.with_name("crossing.json.tmp").exists()

    def test_writer_throttles_then_forces(self, tmp_path):
        path = tmp_path / "crossing.json"
        w = StatusWriter(path, fresh_state("gather"))
        w.flush()
        w.update(lambda s: s["gather"].__setitem__("total_new", 5))  # inside the interval
        assert read_status(path)["gather"]["total_new"] == 0
        w.update(lambda s: s["gather"].__setitem__("total_new", 6), force=True)
        assert read_status(path)["gather"]["total_new"] == 6

    def test_read_status_tolerates_garbage(self, tmp_path):
        assert read_status(tmp_path / "missing.json") is None
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        assert read_status(bad) is None
        bad.write_text(json.dumps([1, 2]), encoding="utf-8")
        assert read_status(bad) is None
        bad.write_text(json.dumps({"phase": 7}), encoding="utf-8")
        assert read_status(bad) is None


class TestRunCrossing:
    def test_full_crossing_parks_at_the_gate(self, tmp_path, monkeypatch):
        _stub_stages(monkeypatch)
        w = StatusWriter(tmp_path / "c.json", fresh_state("gather", run_id="r1"))
        final = run_crossing("gather", w, count_judgeable=lambda: 4)

        assert final["phase"] == "awaiting_judge"
        assert final["running"] is False
        assert final["finished_at"]
        assert final["judgeable_count"] == 4
        assert final["gather"] == {
            "completed_employers": 2, "total_employers": 1,
            "total_new": 3, "total_dupes": 1, "total_errors": 1,
        }
        assert final["cull"]["limit"] == 2
        assert final["cull"]["passed"] == 1 and final["cull"]["refused"] == 1
        assert final["enrich"]["recovered"] == 1 and final["enrich"]["paid"] == 1
        # And the file on disk is the same final document.
        assert read_status(tmp_path / "c.json") == final

    def test_zero_judgeable_is_done(self, tmp_path, monkeypatch):
        _stub_stages(monkeypatch)
        w = StatusWriter(tmp_path / "c.json", fresh_state("gather"))
        assert run_crossing("gather", w, count_judgeable=lambda: 0)["phase"] == "done"

    def test_from_cull_skips_the_harvest(self, tmp_path, monkeypatch):
        _stub_stages(monkeypatch)

        def no_gather(**kw):
            raise AssertionError("gather must not run")

        monkeypatch.setattr(charon.gather, "gather_registry", no_gather)
        w = StatusWriter(tmp_path / "c.json", fresh_state("cull"))
        final = run_crossing("cull", w, count_judgeable=lambda: 1)
        assert final["phase"] == "awaiting_judge"
        assert final["gather"]["completed_employers"] == 0
        assert final["cull"]["processed"] == 2
        assert final["enrich"]["processed"] == 1

    def test_from_enrich_skips_cull_too(self, tmp_path, monkeypatch):
        _stub_stages(monkeypatch)
        monkeypatch.setattr(
            charon.cull, "cull_batch", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("cull ran"))
        )
        w = StatusWriter(tmp_path / "c.json", fresh_state("enrich"))
        final = run_crossing("enrich", w, count_judgeable=lambda: 0)
        assert final["phase"] == "done"
        assert final["cull"]["processed"] == 0
        assert final["enrich"]["processed"] == 1

    def test_stage_error_runs_aground_and_is_on_disk(self, tmp_path, monkeypatch):
        _stub_stages(monkeypatch)

        def exploding_cull(rows, profile, **kw):
            raise RuntimeError("deepseek down")

        monkeypatch.setattr(charon.cull, "cull_batch", exploding_cull)
        w = StatusWriter(tmp_path / "c.json", fresh_state("gather"))
        final = run_crossing("gather", w)
        assert final["phase"] == "error"
        assert "deepseek down" in final["error"]
        assert final["running"] is False
        assert read_status(tmp_path / "c.json")["phase"] == "error"

    def test_profile_failure_is_an_error_not_a_crash(self, tmp_path, monkeypatch):
        def bad_profile():
            raise charon.profile.ProfileError("no profile")

        monkeypatch.setattr(charon.profile, "load_profile", bad_profile)
        w = StatusWriter(tmp_path / "c.json", fresh_state("gather"))
        final = run_crossing("gather", w)
        assert final["phase"] == "error"
        assert "profile" in final["error"]

    def test_unknown_stage_rejected(self, tmp_path):
        w = StatusWriter(tmp_path / "c.json", fresh_state("gather"))
        with pytest.raises(ValueError):
            run_crossing("judge", w)

    def test_progress_from_worker_threads_is_safe(self, tmp_path, monkeypatch):
        """Callbacks arrive from pool threads in real stages; the writer must
        serialize them. 200 concurrent bumps end at exactly 200."""
        _stub_stages(monkeypatch)
        w = StatusWriter(tmp_path / "c.json", fresh_state("gather"))

        def bump(_s):
            _s["gather"]["total_new"] += 1

        threads = [threading.Thread(target=lambda: [w.update(bump) for _ in range(20)]) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert w.snapshot()["gather"]["total_new"] == 200


class TestPidAlive:
    def test_own_pid_is_alive(self):
        assert pid_alive(os.getpid())

    def test_nonsense_pids_are_dead(self):
        assert not pid_alive(0)
        assert not pid_alive(-1)
        assert not pid_alive("7")  # type: ignore[arg-type]

    def test_finished_child_is_dead(self):
        import subprocess
        import sys

        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        assert not pid_alive(proc.pid)


def test_count_judgeable_matches_the_judge_predicate():
    """A row counts only once it is past the cull with usable text and unjudged."""
    from charon.db import add_discovery, get_connection

    a = add_discovery(ats="greenhouse", slug="s", company="C", role="R", url="https://x/1",
                      dedupe_hash="h1", description="x" * 600)
    b = add_discovery(ats="greenhouse", slug="s", company="C", role="R", url="https://x/2",
                      dedupe_hash="h2", description="short")
    c = add_discovery(ats="greenhouse", slug="s", company="C", role="R", url="https://x/3",
                      dedupe_hash="h3", description="x" * 600)
    conn = get_connection()
    try:
        conn.execute("UPDATE discoveries SET culled_at = '2026-01-01' WHERE id IN (?, ?, ?)", (a, b, c))
        conn.execute("UPDATE discoveries SET judged_at = '2026-01-01' WHERE id = ?", (c,))
        conn.commit()
    finally:
        conn.close()
    assert crossing.count_judgeable() == 1
