"""bg_jobs 注册表的单测：去重、状态流转、异常收口、running 查询、消费标记。

全部用 sleep 极短的假任务，不碰模型、不碰数据库、不碰真实文件。
"""

import threading
import time

from app import bg_jobs


def _wait_done(job_id: str, timeout: float = 2.0) -> bg_jobs.BgJob:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = bg_jobs.get(job_id)
        if job and job.status != "running":
            return job
        time.sleep(0.02)
    raise AssertionError("job 超时未结束")


def test_start_runs_and_stores_result():
    job_id = bg_jobs.start("chat", "session:t1", lambda: {"answer": "ok"}, message="测试中")
    job = _wait_done(job_id)
    assert job.status == "done"
    assert job.result == {"answer": "ok"}
    assert job.error is None


def test_start_dedupes_same_key():
    gate = threading.Event()

    def slow():
        gate.wait(2)
        return {}

    first = bg_jobs.start("breakdown", "2026-10-20:8", slow)
    second = bg_jobs.start("breakdown", "2026-10-20:8", lambda: {"never": True})
    assert first == second, "同一目标在跑时应复用旧 job，不重复烧 token"
    assert bg_jobs.find_running("breakdown", "2026-10-20:8").id == first
    gate.set()
    _wait_done(first)


def test_error_is_captured_not_raised():
    def boom():
        raise RuntimeError("模型挂了")

    job = _wait_done(bg_jobs.start("chat", "session:t2", boom))
    assert job.status == "error"
    assert "模型挂了" in job.error


def test_running_of_lists_only_running():
    gate = threading.Event()

    def slow():
        gate.wait(2)
        return {}

    job_id = bg_jobs.start("breakdown", "2026-10-20:99", slow)
    running = [j for j in bg_jobs.running_of("breakdown") if j.key == "2026-10-20:99"]
    assert len(running) == 1
    gate.set()
    _wait_done(job_id)
    assert not [j for j in bg_jobs.running_of("breakdown") if j.key == "2026-10-20:99"]


def test_latest_and_consume():
    job_id = bg_jobs.start("chat", "session:t3", lambda: {"n": 1})
    _wait_done(job_id)
    assert bg_jobs.latest("chat", "session:t3").id == job_id
    bg_jobs.consume(job_id)
    assert bg_jobs.get(job_id).consumed is True


def test_forget_clears_only_target_key():
    keep = bg_jobs.start("chat", "session:keep", lambda: {})
    drop = bg_jobs.start("chat", "session:drop", lambda: {})
    _wait_done(keep)
    _wait_done(drop)

    bg_jobs.forget("chat", "session:drop")

    assert bg_jobs.get(drop) is None
    assert bg_jobs.get(keep).status == "done"
    bg_jobs.forget("chat", "session:keep")
