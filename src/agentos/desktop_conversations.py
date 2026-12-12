"""Conversation views over persisted desktop runs and their verified results."""

from contextlib import closing
import json

from .tool_gate import connect


def recent_conversations(rows):
    # workspace_runs is newest-turn first. The first instruction names the conversation.
    latest = {}
    for row in rows:
        key = row["conversation_id"]
        if key not in latest:
            latest[key] = dict(row)
        latest[key]["task_id"] = row["task_id"]
    return sorted(latest.values(), key=lambda row: row["updated_at"], reverse=True)[:20]


def result_text(output):
    if output["kind"] in {"tasks", "workspace_action", "zip_list"}:
        return f'{output["title"]} · {output.get("path", "任务板")}\n{output["preview"]}'
    if output["kind"] == "message":
        return output["text"]
    if output["kind"] == "search":
        hits = [f'{c["source"]} 第 {c["line"]} 行 · {c["text"]}' for c in output["citations"][:12]]
        return "\n".join(
            [
                f'在 {output["folder"]} 搜索“{output["query"]}”，{output["count"]} 行匹配。',
                f'已读 {output["scanned"]} 个文件，跳过 {output["skipped"]} 个。'
                + ("已达到文件扫描上限。" if output["capped"] else ""),
                *hits,
            ]
        )
    path = output["path"]
    if output["kind"] == "stats":
        lines = [
            f'{g["label"] or "（空值）"} · {g["rows"]} 条'
            + (f' · {output["sum_column"]}合计 {g["sum"]}' if output["sum_column"] else "")
            for g in output["groups"][:20]
        ]
        return "\n".join(
            [
                f'{path} · {output["matched"]}/{output["total"]} 行 · 分组列 {output["group_by"] or "全部"}',
                *(f'{f["column"]} = {" / ".join(f["values"])}' for f in output["filters"]),
                *lines,
            ]
        )
    if output["kind"] == "table":
        rows = [
            " · ".join(str(row.get(c, "")) for c in output["columns"]) for row in output["rows"][:12]
        ]
        conditions = [f'{f["column"]} = {" / ".join(f["values"])}' for f in output.get("filters", [])]
        if output.get("sort_by"):
            conditions.append(output["sort_by"] + ("降序" if output.get("descending") else "升序"))
        return "\n".join(
            [
                f'{path} · {output["count"]} 条匹配',
                "，".join(conditions),
                " · ".join(output["columns"]),
                *rows,
            ]
        )
    if output["kind"] == "file":
        if output.get("action") == "export_csv":
            meta = output["metadata"]
            return f'已从 {meta["source"]} 导出 {meta["count"]} 条到 {path}\n{output["preview"]}'
        return f'已写入 {path}\n{output.get("preview", "")}'
    return f'{path}\n{output["preview"]}'


def conversation_turns(path, run_id, *, for_model=False):
    # Limit the model context independently from the transcript visible to the user.
    query = """SELECT q.run_id, q.task_id, q.queued_at, q.status, q.stop_reason,
                      json_extract(q.result,'$.detail') AS detail, o.payload
               FROM queue_runs anchor JOIN queue_runs q
                 ON q.conversation_id=anchor.conversation_id AND q.root=anchor.root
               LEFT JOIN local_results o ON o.run_id=q.run_id
               WHERE anchor.run_id=? AND q.executor='local-files'"""
    if for_model:
        query += " AND q.sequence < anchor.sequence ORDER BY q.sequence DESC LIMIT 12"
    else:
        query += " ORDER BY q.sequence"
    turns = []
    remaining = 12000
    with closing(connect(path)) as db:
        for row in db.execute(query, (run_id,)):
            output = (
                json.loads(row["payload"]) if row["payload"] and row["status"] == "completed" else None
            )
            text = result_text(output) if output else str(row["detail"] or row["stop_reason"] or "")
            if for_model:
                if remaining <= 0:
                    break
                instruction = row["task_id"][: min(2000, remaining)]
                answer = text[: min(3000, remaining - len(instruction))]
                turns.append({"user": instruction, "status": row["status"], "assistant": answer})
                remaining -= len(instruction) + len(answer)
            else:
                turns.append(
                    {
                        "run_id": row["run_id"],
                        "task_id": row["task_id"],
                        "queued_at": row["queued_at"],
                        "status": row["status"],
                        "stop_reason": row["stop_reason"],
                        "reply": text if output and output["kind"] == "message" else text[:1200],
                    }
                )
    return turns[::-1] if for_model else turns
