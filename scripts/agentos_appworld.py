"""WSL environment server with a run-scoped bridge to official snapshots."""

from pathlib import Path
import re
import shutil

from appworld.serve import environment
from fastapi import Body, HTTPException

app = environment.app


@app.post("/agentos/load_snapshot")
async def load_snapshot(task_id: str = Body(...), run_id: str = Body(...), state_id: str = Body(...),
                        source_experiment: str | None = Body(None)):
    world = environment.world
    if not all(re.fullmatch(r"[a-f0-9]{32}", value) for value in (run_id, state_id)):
        raise HTTPException(400, "Invalid run or snapshot ID")
    original = f"agentos-{run_id}"
    segment_pattern = original + r"-(?:resume|segment)-[a-f0-9]{32}"
    if (world is None or world.task_id != task_id or
            not re.fullmatch(segment_pattern, world.experiment_name)):
        raise HTTPException(409, "Active world does not belong to the resumed run")
    # Later B2 pauses may save their snapshots in a previous resume segment.
    segment = original if source_experiment is None else source_experiment
    if (segment != original and not re.fullmatch(segment_pattern, segment)) or segment == world.experiment_name:
        raise HTTPException(400, "Invalid source experiment")
    source = Path(world.base_output_directory).parent / segment / "tasks" / task_id / "checkpoints" / state_id
    if not source.is_dir():
        raise HTTPException(404, "World snapshot missing")
    shutil.copytree(source, Path(world.output_checkpoints_directory) / state_id)
    # As in the official endpoints, access the SQLite world on the event-loop
    # thread. In 0.1.3.post1 load_state closes the task's clock as well.
    try:
        world.load_state(state_id)
    finally:
        if world.time_freezer_id not in world.id_to_time_freezer:
            world._set_datetime()
    # The resumed agent may stop before making another call to execute().
    # Keep the scorer's on-disk end state in sync with the restored databases.
    world._save_state(world.output_db_home_path_on_disk)
    return {"output": state_id}
