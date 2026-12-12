from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path

import pytest

from agentos.cli import main
from agentos.queue import TaskQueue
from agentos.tool_gate import connect, note_dispatch


@pytest.fixture
def paused_note(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "examples"))
    import compare_fault_replay as replay

    def make(scenario="after_commit_response_loss", initial=replay.INITIAL):
        db = tmp_path / "runs.db"
        queue = TaskQueue(db)
        run_id = queue.submit(replay.TASK, executor="note-replay", root=tmp_path, world_url="simulated://notes")
        notes = replay.ObservedNotes(tmp_path, scenario)
        environment = notes.reset({replay.NOTE_ID: initial})
        world = replay.World(notes, tmp_path, run_id)
        dispatch = note_dispatch(db, owner_run_id=run_id, environment_id=environment,
                                 note_ids={replay.NOTE_ID}, notes=notes)
        assert replay.b2_worker(db, world, False)["stop"] == "needs_review"
        pause = queue.status(run_id)["result"]

        def segment(db, root, url, claimed_id, checkpoint_id, *, is_cancelled):
            assert claimed_id == run_id
            return replay.b2_segment(db, world, dispatch, checkpoint_id, is_cancelled)

        monkeypatch.setattr("agentos.note_replay.run_segment", segment)

        def resume_outside_queue():
            return replay.b2_segment(db, world, dispatch, pause["checkpoint_id"], queue.is_cancelled)

        return queue, pause, notes, resume_outside_queue

    return make


@pytest.mark.parametrize("scenario,expected,writes", [
    ("after_commit_response_loss", "task_completed", 1),
    ("before_write_timeout", "needs_review", 0),
])
def test_worker_persists_actual_review_result(paused_note, capsys, scenario, expected, writes):
    queue, pause, notes, _ = paused_note(scenario)
    run_id = pause["run_id"]
    cmd = ["--db", str(queue.path)]
    assert main([*cmd, "reconcile", run_id, "stale-checkpoint"]) == 1
    assert main([*cmd, "reconcile", run_id, pause["checkpoint_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "queued"
    assert main([*cmd, "worker", "--appworld-note"]) == 0
    record, = json.loads(capsys.readouterr().out)
    assert record["stop_reason"] == record["result"]["stop_reason"] == expected
    assert [s["stop_reason"] for s in record["segments"]] == ["needs_approval", "needs_review", expected]
    assert record["status"] == ("completed" if expected == "task_completed" else "paused")
    assert (record["finished_at"] is not None) == (record["status"] == "completed")
    assert main([*cmd, "reconcile", run_id, pause["checkpoint_id"]]) == 1
    assert queue.status(run_id) == record and notes.write_count == writes


@pytest.mark.parametrize("abandoned_claim", [False, True])
def test_completed_graph_is_adopted_without_another_worker(paused_note, abandoned_claim):
    queue, pause, notes, resume = paused_note()
    if abandoned_claim:
        queue.reconcile(pause["run_id"], pause["checkpoint_id"])
        claim = queue.claim(1, executor="note-replay")
        assert claim.checkpoint_id == pause["checkpoint_id"]
    checked = resume()
    assert checked["stop_reason"] == "task_completed"
    if abandoned_claim:
        queue._claims.pop(claim.run_id).close()
        assert queue.recover() == [claim.run_id]
    assert queue.status(pause["run_id"])["stop_reason"] == "needs_review"
    before = notes.write_log()
    record = queue.reconcile(pause["run_id"], pause["checkpoint_id"])
    assert record["status"] == "completed" and record["stop_reason"] == "task_completed"
    assert record["result"]["recovered_from_graph"] and record["result"]["stats"] == checked["stats"]
    assert len(record["segments"]) == 3 + int(abandoned_claim)
    assert len(before) == 1 and notes.write_log() == before
    assert queue.claim(1, executor="note-replay") is None


def test_legacy_unresolved_graph_cannot_be_rewound(paused_note):
    queue, pause, notes, resume = paused_note("before_write_timeout")
    assert resume()["stop_reason"] == "needs_review"
    with pytest.raises(ValueError, match="终态"):
        queue.reconcile(pause["run_id"], pause["checkpoint_id"])
    assert len(queue.status(pause["run_id"])["segments"]) == 2 and notes.write_count == 0


def test_verified_write_alone_cannot_complete_a_task(paused_note):
    queue, pause, notes, _ = paused_note()
    with closing(connect(queue.path)) as db:
        db.execute("UPDATE tool_operations SET state='done', result=? WHERE run_id=? AND op_id=?",
                   (json.dumps({"verified": True, "note_id": "wishlist"}), pause["run_id"], pause["operation_id"]))
    assert queue.reconcile(pause["run_id"], pause["checkpoint_id"])["status"] == "queued"
    assert notes.write_count == 1


def test_missing_prewrite_evidence_cannot_requeue(paused_note):
    queue, pause, notes, _ = paused_note(initial="学做菜：已完成")
    with pytest.raises(ValueError, match="写入记录"):
        queue.reconcile(pause["run_id"], pause["checkpoint_id"])
    assert queue.status(pause["run_id"])["stop_reason"] == "needs_review" and notes.write_count == 1


def test_only_one_review_request_wins_and_cancellation_prevents_resume(paused_note):
    queue, pause, notes, _ = paused_note()
    def request():
        try:
            return queue.reconcile(pause["run_id"], pause["checkpoint_id"])["status"]
        except ValueError:
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(request) for _ in range(2)]
    assert sorted(f.result() for f in attempts) == ["queued", "rejected"]
    queue.cancel(pause["run_id"])
    assert request() == "rejected" and queue.claim(1, executor="note-replay") is None
    assert notes.write_count == 1


def test_worker_restore_error_retains_review_checkpoint(paused_note):
    queue, pause, notes, _ = paused_note()
    queue.reconcile(pause["run_id"], pause["checkpoint_id"])

    def broken_worker(claim, cancelled):
        raise OSError("World unavailable")

    result = queue.run_one(broken_worker, max_concurrency=1, executor="note-replay")["result"]
    assert result["stop_reason"] == "needs_review" and result["error_type"] == "OSError"
    assert queue.reconcile(pause["run_id"], pause["checkpoint_id"])["status"] == "queued"
    assert notes.write_count == 1
