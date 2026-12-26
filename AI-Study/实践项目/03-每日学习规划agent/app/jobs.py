"""生成任务的内存 job 表 + 后台执行。

三步管线要几十秒，同步请求会让页面一直转圈，所以用「内存 job + 轮询」：
比 SSE 简单，也不引入额外依赖。不做业务判断。
"""

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import config
from app import agent

STEP_MESSAGES = {1: "正在分析进度…", 2: "正在挑选任务…", 3: "正在做可行性自检…"}


@dataclass
class JobInfo:
    """一次生成任务的状态。"""

    job_id: str
    date: str
    status: str = "running"  # running / done / error
    step: int = 1
    total_steps: int = 3
    message: str = STEP_MESSAGES[1]
    result: dict | None = None
    created_at: float = field(default_factory=time.time)


_jobs: dict[str, JobInfo] = {}
_lock = threading.Lock()


def is_running(day: str) -> bool:
    """同一天是否已有生成任务在跑（页面据此返回 409）。"""
    with _lock:
        return any(j.date == day and j.status == "running" for j in _jobs.values())


def find_running_job_id(day: str) -> str | None:
    """某天正在跑的生成 job id。页面切走又切回来时靠它续上轮询。"""
    with _lock:
        _cleanup()
        for j in sorted(_jobs.values(), key=lambda x: x.created_at, reverse=True):
            if j.date == day and j.status == "running":
                return j.id
    return None


def get_job(job_id: str) -> JobInfo | None:
    """取 job 状态，顺便清理超过 1 小时的旧 job，防止内存无限增长。"""
    with _lock:
        _cleanup()
        return _jobs.get(job_id)


def _cleanup() -> None:
    """清掉过期 job（调用方需已持锁）。"""
    deadline = time.time() - config.JOB_KEEP_SECONDS
    for job_id in [k for k, v in _jobs.items() if v.created_at < deadline]:
        _jobs.pop(job_id, None)


def _update(job_id: str, **fields) -> None:
    """更新 job 字段（线程安全）。"""
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        for key, value in fields.items():
            setattr(job, key, value)


def start_job(
    day: str,
    available_hours: float,
    plan_dir: Path,
    mat: agent.Materials,
    directions: dict[str, str],
    llm: agent.LLMConfig,
    finalize: Callable[[agent.PlanResult, float], dict],
) -> str:
    """起一个后台线程跑三步管线，立即返回 job_id。

    输入：日期、可用时长、规划文档目录、素材、方向映射、用哪套模型、
          finalize（落盘并组装 PlanDetail）。
    输出：job_id。
    finalize 由 main.py 提供——jobs.py 不碰数据库、不写文件。
    llm 也由 main.py 从数据库查好再传进来：线程里不再回头读库，配置就是"发起那一刻"的那份。
    """
    job_id = uuid.uuid4().hex[:8]
    with _lock:
        _cleanup()
        _jobs[job_id] = JobInfo(job_id=job_id, date=day)

    thread = threading.Thread(
        target=_run,
        args=(job_id, plan_dir, mat, available_hours, directions, llm, finalize),
        daemon=True,
    )
    thread.start()
    return job_id


def _run(
    job_id: str,
    plan_dir: Path,
    mat: agent.Materials,
    available_hours: float,
    directions: dict[str, str],
    llm: agent.LLMConfig,
    finalize: Callable[[agent.PlanResult, float], dict],
) -> None:
    """后台执行体：跑管线 → 落盘 → 写状态。任何异常都变成 job 的 error 状态。"""

    def on_step(step: int, message: str) -> None:
        _update(job_id, step=step, message=message)

    try:
        # 记账旁路的场景标签：后台线程里 contextvar 是独立的，得在这条链上现开一个
        with agent.scene("生成"):
            result = agent.generate_plan(
                plan_dir, mat, available_hours, directions, llm, on_step=on_step
            )
        plan = finalize(result, available_hours)
        _update(
            job_id,
            status="done",
            step=3,
            message="完成",
            result={
                "plan": plan,
                "warnings": result.warnings,
                "truncated": result.truncated,
                "degraded": result.degraded,
            },
        )
    except Exception as e:  # 大模型超时 / JSON 不合法 / 写文件失败，统一给页面中文原因
        _update(job_id, status="error", message=str(e))