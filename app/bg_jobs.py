# -*- coding: utf-8 -*-
"""
bg_jobs: 通用后台任务注册表（内存）

提供：
- start(kind, key, fn, message)：起 daemon 线程跑 fn；同 kind+key 已有 running 直接复用旧 id（幂等）
- get(job_id)：查单个 job（顺带清理过期）
- find_running(kind, key)：查某目标当前在跑的 job（前端刷新后恢复进度）
- running_of(kind)：查某类全部在跑的 job（如"这一天有哪些任务正在拆解"）
- latest(kind, key)：查最近一个 job（含已完成未消费的，刷新后取回结果）
- consume(job_id)：标记结果已被前端取走，避免重复回放
- forget(kind, key)：删掉某目标的历史 job（会话删除后清掉，防止 id 复用时翻出旧结果）

边界：只存内存，服务重启即丢（本期不做持久化队列）；业务规则全在调用方，
这里只管线程、状态和过期清理。fn 必须自己开数据库会话（线程不能借请求 session）。
"""

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

import config


@dataclass
class BgJob:
    """一次后台任务的状态与结果。result 是可直接 JSON 化的 dict。"""

    id: str
    kind: str  # chat / chat_actions / breakdown
    key: str  # 目标标识：session:{id} / {date}:{line}
    status: str = "running"  # running / done / error
    message: str = ""  # 给页面看的中文状态
    result: dict | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    consumed: bool = False


_jobs: dict[str, BgJob] = {}
_lock = threading.Lock()


def _cleanup_locked() -> None:
    """清掉超期的非运行 job（调用方需已持锁）。"""
    deadline = time.time() - config.BG_JOB_KEEP_SECONDS
    for job_id in [
        k for k, v in _jobs.items() if v.status != "running" and v.created_at < deadline
    ]:
        _jobs.pop(job_id, None)


def start(kind: str, key: str, fn: Callable[[], dict], message: str = "") -> str:
    """起后台任务，返回 job_id。同 kind+key 已有 running → 直接返回旧 id。

    去重是刻意的：用户在页面上重复点发送/重新拆解，不该多烧一次 token。
    fn 抛任何异常都收进 job.error，不外泄——前端拿到的永远是可轮询的状态。
    """
    with _lock:
        _cleanup_locked()
        for job in _jobs.values():
            if job.kind == kind and job.key == key and job.status == "running":
                return job.id
        job = BgJob(id=uuid.uuid4().hex[:8], kind=kind, key=key, message=message)
        _jobs[job.id] = job

    def _run() -> None:
        try:
            result = fn()
            with _lock:
                job.status = "done"
                job.result = result
        except Exception as e:  # 模型超时 / 写文件失败 → job 变 error，页面给中文原因
            with _lock:
                job.status = "error"
                job.error = str(e)

    threading.Thread(target=_run, daemon=True).start()
    return job.id


def get(job_id: str) -> BgJob | None:
    with _lock:
        _cleanup_locked()
        return _jobs.get(job_id)


def find_running(kind: str, key: str) -> BgJob | None:
    with _lock:
        _cleanup_locked()
        for job in sorted(_jobs.values(), key=lambda j: j.created_at, reverse=True):
            if job.kind == kind and job.key == key and job.status == "running":
                return job
    return None


def running_of(kind: str) -> list[BgJob]:
    """某类当前在跑的全部 job（如"这一天有哪些任务正在拆解"）。"""
    with _lock:
        _cleanup_locked()
        return [j for j in _jobs.values() if j.kind == kind and j.status == "running"]


def latest(kind: str, key: str) -> BgJob | None:
    """最近一个 job（含 done/error）。前端刷新后靠它取回还没消费的结果。"""
    with _lock:
        _cleanup_locked()
        for job in sorted(_jobs.values(), key=lambda j: j.created_at, reverse=True):
            if job.kind == kind and job.key == key:
                return job
    return None


def consume(job_id: str) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job:
            job.consumed = True


def forget(kind: str, key: str) -> None:
    """清掉某目标的全部历史 job。

    会话被删除后必须调用：SQLite 的 INTEGER PRIMARY KEY 在删掉最大 id 后
    可能把同一个 id 发给下一条新会话；不清掉旧 job，新会话一打开就会被
    上一任的已完成结果"续上"。只清内存，不动正在跑的线程（调用方先挡在跑）。
    """
    with _lock:
        for job_id in [
            j.id for j in _jobs.values() if j.kind == kind and j.key == key
        ]:
            _jobs.pop(job_id, None)
