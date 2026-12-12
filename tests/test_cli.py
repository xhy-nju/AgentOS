import json

from agentos.cli import main


def test_demo_persists_pending_tasks(tmp_path, capsys):
    source = tmp_path / "tasks.csv"
    source.write_text('title,status\n"read, review",todo\nsubmit,done\n', encoding="utf-8-sig")
    db = ["--db", str(tmp_path / "state" / "runs.db")]
    assert main([*db, "demo", str(source)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["result"] == {"total": 2, "pending": ["read, review"]}
    assert record["status"] == "succeeded"
    assert main([*db, "show", record["id"]]) == 0
    assert json.loads(capsys.readouterr().out) == record


def test_invalid_input_leaves_inspectable_failure(tmp_path, capsys):
    source = tmp_path / "bad.csv"
    source.write_text("title,status\ndraft,typo\n", encoding="utf-8")
    db = ["--db", str(tmp_path / "runs.db")]
    assert main([*db, "demo", str(source)]) == 1
    record = json.loads(capsys.readouterr().out)
    assert main([*db, "show", record["id"]]) == 0
    failure = json.loads(capsys.readouterr().out)
    assert failure["status"] == "failed"
    assert failure["result"] is None
    assert "todo/done" in failure["error"]
