"""Atomic JSON store and schema validator for AI-Study learning state."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
STATE_DIR = ROOT_DIR / "状态数据"
DAILY_DIR = ROOT_DIR / "每日记录"
MISTAKES_DIR = ROOT_DIR / "错题本"
SUMMARY_WEEKLY_DIR = ROOT_DIR / "总结" / "每周"
SUMMARY_STAGE_DIR = ROOT_DIR / "总结" / "阶段"
LIBRARY_DIR = ROOT_DIR / "资料库"

SYSTEM_STATE_PATH = STATE_DIR / "system-state.json"
ROADMAP_PATH = STATE_DIR / "roadmap.json"
DASHBOARD_DATA_PATH = STATE_DIR / "dashboard-data.json"

VALID_STATES = {
    "not_onboarded",
    "planning",
    "ready",
    "in_session",
    "awaiting_exercise",
    "grading",
    "day_closed",
    "paused",
    "cycle_completed",
}

VALID_TASK_STATUSES = {
    "pending",
    "active",
    "completed",
    "review",
    "skipped",
}

REQUIRED_TASK_FIELDS = {
    "id",
    "stage_id",
    "topic",
    "title",
    "learning_outcome",
    "estimated_minutes",
    "planned_date",
    "prerequisites",
    "status",
    "difficulty",
    "mastery",
    "actual_completed_date",
    "actual_minutes",
    "adjustment_reason",
    "exercises",
    "mistake_refs",
    "domain_layer",
    "resources",
    "post_study_output",
}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON to disk using a temporary file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.stem}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)
        raise


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object.")
    return data


def validate_system_state(data: dict[str, Any]) -> None:
    """Validate system-state.json structure and allowed state machine values."""
    required = {
        "schema_version",
        "state",
        "onboarding_completed",
        "current_topic",
        "current_date",
        "active_task_id",
        "updated_at",
    }
    missing = required - set(data.keys())
    if missing:
        raise ValueError(f"system-state missing fields: {sorted(missing)}")
    if data["state"] not in VALID_STATES:
        raise ValueError(f"Invalid state: {data['state']!r}. Expected one of {sorted(VALID_STATES)}")
    if not isinstance(data["onboarding_completed"], bool):
        raise ValueError("onboarding_completed must be a boolean")


def validate_roadmap(data: dict[str, Any]) -> None:
    """Validate roadmap.json structure and per-task required fields."""
    required = {
        "schema_version",
        "long_term_goal",
        "current_cycle",
        "stages",
        "tasks",
        "final_project",
        "updated_at",
    }
    missing = required - set(data.keys())
    if missing:
        raise ValueError(f"roadmap missing fields: {sorted(missing)}")
    if not isinstance(data["stages"], list) or not isinstance(data["tasks"], list):
        raise ValueError("stages and tasks must be lists")
    seen_ids: set[str] = set()
    for idx, task in enumerate(data["tasks"]):
        if not isinstance(task, dict):
            raise ValueError(f"tasks[{idx}] must be an object")
        t_missing = REQUIRED_TASK_FIELDS - set(task.keys())
        if t_missing:
            raise ValueError(f"tasks[{idx}] ({task.get('id')}) missing fields: {sorted(t_missing)}")
        tid = task["id"]
        if not isinstance(tid, str) or not tid:
            raise ValueError(f"tasks[{idx}].id must be a non-empty string")
        if tid in seen_ids:
            raise ValueError(f"Duplicate task id: {tid}")
        seen_ids.add(tid)
        if task["status"] not in VALID_TASK_STATUSES:
            raise ValueError(
                f"Task {tid} invalid status {task['status']!r}; expected {sorted(VALID_TASK_STATUSES)}"
            )


def read_system_state() -> dict[str, Any]:
    data = _read_json(SYSTEM_STATE_PATH)
    validate_system_state(data)
    return data


def write_system_state(data: dict[str, Any]) -> dict[str, Any]:
    payload = dict(data)
    payload["updated_at"] = _now_iso()
    validate_system_state(payload)
    _atomic_write_json(SYSTEM_STATE_PATH, payload)
    return payload


def update_system_state(**updates: Any) -> dict[str, Any]:
    current = read_system_state()
    current.update(updates)
    return write_system_state(current)


def read_roadmap() -> dict[str, Any]:
    data = _read_json(ROADMAP_PATH)
    validate_roadmap(data)
    return data


def write_roadmap(data: dict[str, Any]) -> dict[str, Any]:
    payload = dict(data)
    payload["updated_at"] = _now_iso()
    validate_roadmap(payload)
    _atomic_write_json(ROADMAP_PATH, payload)
    return payload


def refresh_dashboard() -> dict[str, Any]:
    """Recompute dashboard-data.json from system-state, roadmap, and markdown logs."""
    state = read_system_state()
    roadmap = read_roadmap()
    tasks = roadmap["tasks"]

    status_counts = {s: 0 for s in sorted(VALID_TASK_STATUSES)}
    for task in tasks:
        status_counts[task["status"]] = status_counts.get(task["status"], 0) + 1

    total = len(tasks)
    completed = status_counts["completed"]
    completion_rate = round(completed / total, 4) if total else 0.0

    daily_logs = sorted(p.name for p in DAILY_DIR.glob("*.md")) if DAILY_DIR.exists() else []
    mistake_files = sorted(p.name for p in MISTAKES_DIR.glob("*.md")) if MISTAKES_DIR.exists() else []

    dashboard = {
        "schema_version": "1.0.0",
        "generated_at": _now_iso(),
        "system_state": state,
        "goal": roadmap["long_term_goal"],
        "current_cycle": roadmap["current_cycle"],
        "stats": {
            "total_tasks": total,
            "completed_tasks": completed,
            "completion_rate": completion_rate,
            "status_counts": status_counts,
            "daily_log_count": len(daily_logs),
            "mistake_topic_count": len(mistake_files),
        },
        "recent_daily_logs": daily_logs[-7:],
        "mistake_topics": mistake_files,
    }
    _atomic_write_json(DASHBOARD_DATA_PATH, dashboard)
    return dashboard


def init_workspace(topic: str = "Agent 开发") -> dict[str, Any]:
    """Create required directories and initialize JSON truth files if missing."""
    for directory in (
        STATE_DIR,
        DAILY_DIR,
        MISTAKES_DIR,
        SUMMARY_WEEKLY_DIR,
        SUMMARY_STAGE_DIR,
        LIBRARY_DIR,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    if not SYSTEM_STATE_PATH.exists():
        write_system_state(
            {
                "schema_version": "1.0.0",
                "state": "not_onboarded",
                "onboarding_completed": False,
                "current_topic": topic,
                "current_date": datetime.now().strftime("%Y-%m-%d"),
                "active_task_id": None,
                "session_id": None,
                "last_completed_date": None,
                "updated_at": _now_iso(),
            }
        )

    if not ROADMAP_PATH.exists():
        write_roadmap(
            {
                "schema_version": "1.0.0",
                "long_term_goal": {
                    "raw_goal": topic,
                    "verifiable_outcomes": {
                        "knowledge": [],
                        "application": [],
                        "artifacts": [],
                        "time_boundary": "",
                        "acceptance_criteria": "",
                    },
                },
                "current_cycle": {
                    "cycle_id": "cycle-1",
                    "title": "",
                    "start_date": "",
                    "end_date": "",
                    "daily_minutes": 0,
                },
                "domain_map": {
                    "knowledge_map": [],
                    "tool_map": [],
                    "runtime_model": "",
                },
                "stages": [],
                "tasks": [],
                "final_project": {},
                "updated_at": _now_iso(),
            }
        )

    return refresh_dashboard()


def _main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="AI-Study JSON data store CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    init_cmd = sub.add_parser("init", help="Initialize directories and JSON files")
    init_cmd.add_argument("--topic", default="Agent 开发")

    sub.add_parser("status", help="Print current system-state and dashboard summary")
    sub.add_parser("refresh-dashboard", help="Refresh dashboard-data.json")
    sub.add_parser("validate", help="Validate system-state.json and roadmap.json")

    state_cmd = sub.add_parser("set-state", help="Update system-state fields")
    state_cmd.add_argument("--state", choices=sorted(VALID_STATES))
    state_cmd.add_argument("--onboarding-completed", choices=["true", "false"])
    state_cmd.add_argument("--active-task-id")
    state_cmd.add_argument("--current-date")

    args = parser.parse_args()
    if args.command == "init":
        result = init_workspace(topic=args.topic)
    elif args.command == "status":
        result = refresh_dashboard()
    elif args.command == "refresh-dashboard":
        result = refresh_dashboard()
    elif args.command == "validate":
        read_system_state()
        read_roadmap()
        result = {"valid": True}
    elif args.command == "set-state":
        updates: dict[str, Any] = {}
        if args.state is not None:
            updates["state"] = args.state
        if args.onboarding_completed is not None:
            updates["onboarding_completed"] = args.onboarding_completed == "true"
        if args.active_task_id is not None:
            updates["active_task_id"] = args.active_task_id or None
        if args.current_date is not None:
            updates["current_date"] = args.current_date
        result = update_system_state(**updates)
        refresh_dashboard()
    else:
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
