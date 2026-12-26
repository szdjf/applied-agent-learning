"""会话管理接口的单测：消息数、批量删除、正在回复的会话保护。

用内存 SQLite + 依赖覆盖，不碰 data/study.db，也不调模型。
"""

import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import bg_jobs
from app.database import Base, get_db
from app.main import app
from app.models import ChatMessage, ChatSession


@pytest.fixture
def api():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    try:
        yield client, TestingSession
    finally:
        app.dependency_overrides.pop(get_db, None)
        client.close()
        engine.dispose()


def _add_messages(TestingSession, session_id: int, count: int) -> None:
    db = TestingSession()
    try:
        for i in range(count):
            db.add(
                ChatMessage(
                    session_id=session_id,
                    day="2026-10-25",
                    role="user" if i % 2 == 0 else "assistant",
                    content=f"消息 {i}",
                )
            )
        db.commit()
    finally:
        db.close()


def test_list_includes_message_count(api):
    client, TestingSession = api
    first = client.post("/api/chat/sessions").json()
    second = client.post("/api/chat/sessions").json()
    _add_messages(TestingSession, first["id"], 3)

    sessions = client.get("/api/chat/sessions").json()["sessions"]
    by_id = {s["id"]: s for s in sessions}
    assert by_id[first["id"]]["message_count"] == 3
    assert by_id[second["id"]]["message_count"] == 0
    assert by_id[first["id"]]["running"] is False


def test_batch_delete_removes_sessions_and_messages(api):
    client, TestingSession = api
    first = client.post("/api/chat/sessions").json()
    second = client.post("/api/chat/sessions").json()
    _add_messages(TestingSession, first["id"], 2)
    _add_messages(TestingSession, second["id"], 1)

    res = client.post(
        "/api/chat/sessions/batch-delete",
        json={"ids": [first["id"], second["id"], second["id"]]},
    )
    assert res.status_code == 200
    assert res.json() == {"deleted": 2, "skipped_running": 0}
    assert client.get("/api/chat/sessions").json()["sessions"] == []

    db = TestingSession()
    try:
        assert db.query(ChatMessage).count() == 0
        assert db.query(ChatSession).count() == 0
    finally:
        db.close()


def test_running_session_is_not_deleted(api):
    client, TestingSession = api
    sess = client.post("/api/chat/sessions").json()
    session_id = sess["id"]
    gate = threading.Event()

    def slow_reply():
        gate.wait(2)
        return {"messages": []}

    job_id = bg_jobs.start("chat", f"session:{session_id}", slow_reply)
    try:
        sessions = client.get("/api/chat/sessions").json()["sessions"]
        assert next(s for s in sessions if s["id"] == session_id)["running"] is True

        single = client.delete(f"/api/chat/sessions/{session_id}")
        assert single.status_code == 409

        batch = client.post(
            "/api/chat/sessions/batch-delete", json={"ids": [session_id]}
        )
        assert batch.json() == {"deleted": 0, "skipped_running": 1}
        assert any(s["id"] == session_id for s in client.get("/api/chat/sessions").json()["sessions"])
    finally:
        gate.set()
        deadline = time.time() + 2
        while time.time() < deadline:
            job = bg_jobs.get(job_id)
            if job and job.status != "running":
                break
            time.sleep(0.02)
        bg_jobs.forget("chat", f"session:{session_id}")
