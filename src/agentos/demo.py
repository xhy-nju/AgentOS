"""Offline workflow used to check the development environment."""

import csv
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph


class DemoState(TypedDict, total=False):
    source: str
    tasks: list[tuple[str, str]]
    pending: list[str]
    total: int


def read_tasks(state: DemoState) -> dict:
    tasks = []
    with Path(state["source"]).open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, strict=True)
        if reader.fieldnames != ["title", "status"]:
            raise ValueError("CSV 表头应为 title,status")
        for row in reader:
            title = (row["title"] or "").strip()
            status = (row["status"] or "").strip()
            if None in row or not title or status not in {"todo", "done"}:
                raise ValueError(f"CSV 第 {reader.line_num} 行需要标题和 todo/done 状态")
            tasks.append((title, status))
    return {"tasks": tasks}


def summarize(state: DemoState) -> dict:
    tasks = state["tasks"]
    return {"total": len(tasks), "pending": [title for title, status in tasks if status == "todo"]}


def run_demo(source: Path) -> dict:
    graph = StateGraph(DemoState)
    graph.add_node("read_tasks", read_tasks)
    graph.add_node("summarize", summarize)
    graph.add_edge(START, "read_tasks")
    graph.add_edge("read_tasks", "summarize")
    graph.add_edge("summarize", END)
    result = graph.compile().invoke({"source": str(source)})
    return {"total": result["total"], "pending": result["pending"]}
