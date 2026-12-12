import csv
import json
from pathlib import Path
import subprocess
import sys


def test_b2_fault_evidence_exports_six_reproducible_scenarios(tmp_path):
    output = tmp_path / "evidence"
    script = Path(__file__).resolve().parents[1] / "examples" / "b2_fault_evidence.py"
    subprocess.run([sys.executable, str(script), "--output", str(output)], check=True,
                   capture_output=True, text=True)

    lines = [json.loads(line) for line in (output / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
    metadata, *run_lines = lines
    assert metadata["record_type"] == "metadata"
    assert metadata["base_commit"] and metadata["source_sha256"]["examples/b2_fault_evidence.py"]
    assert isinstance(metadata["working_tree_dirty"], bool)
    assert metadata["run_count"] == metadata["passed_count"] == 6
    records = {record["scenario"]: record for record in run_lines}
    assert set(records) == {
        "unapproved_write",
        "duplicate_approval",
        "response_loss_verified",
        "response_loss_insufficient_evidence",
        "timeout_before_environment_update",
        "subprocess_exit_after_commit",
    }
    assert all(record["passed"] and record["target_hit"] for record in records.values())
    assert all(record["run_id"] and record["operation_id"] and record["environment_id"]
               for record in records.values())

    assert records["unapproved_write"]["actual_write_count"] == 0
    assert records["duplicate_approval"]["approvals"] == [0, 0]
    assert records["duplicate_approval"]["actual_write_count"] == 1
    assert records["response_loss_verified"]["verification_result"] == "verified"
    assert records["response_loss_insufficient_evidence"]["verification_result"] == "insufficient_evidence"
    assert records["response_loss_insufficient_evidence"]["terminal_status"] == "paused/needs_review"
    timeout = records["timeout_before_environment_update"]
    assert timeout["environment_update_requests"] == 0
    assert timeout["actual_write_count"] == 0
    assert len(timeout["runtime_segments"]) == 3
    assert timeout["runtime_segments"][1]["stats"]["tool_timeouts"] == 1
    assert timeout["runtime_segments"][2]["stop_reason"] == "needs_review"
    insufficient = records["response_loss_insufficient_evidence"]
    assert len(insufficient["runtime_segments"]) == 3
    assert insufficient["runtime_segments"][2]["stop_reason"] == "needs_review"
    assert records["subprocess_exit_after_commit"]["process_exit_code"] == 42
    assert records["subprocess_exit_after_commit"]["gateway_after_child_exit"][0]["state"] == "in_flight"
    assert records["subprocess_exit_after_commit"]["environment_after_child_exit"]["write_count"] == 1

    assert len((output / "runs.jsonl").read_text(encoding="utf-8").splitlines()) == 7
    with (output / "runs.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 6
    assert {row["run_id"] for row in rows} == {record["run_id"] for record in records.values()}
