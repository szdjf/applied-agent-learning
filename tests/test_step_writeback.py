"""勾满小步骤要像直接点父任务一样自动回写学习路线（v4.27 修复"次日重复排"的回归测试）。

全内存/临时目录：不碰 data/study.db，也不碰真实 plans/、roadmaps/。
"""

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import config
from app.database import Base, get_db
from app.main import app
from app.models import Setting

PLAN = """# {day} 学习计划

## 主线

- [ ] [爬虫] 测试任务 (30min) <!-- src=测试路线.md:3 -->
  - [ ] 步骤一
  - [ ] 步骤二
"""

DOC = """# 测试路线

- [ ] 测试任务（30min）——练回写
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    monkeypatch.setattr(config, "PLANS_DIR", plans_dir)

    roadmap_dir = tmp_path / "roadmaps"
    roadmap_dir.mkdir()
    (roadmap_dir / "测试路线.md").write_text(DOC, encoding="utf-8")

    day = date.today().isoformat()
    (plans_dir / f"{day}.md").write_text(PLAN.format(day=day), encoding="utf-8")

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    seed = TestingSession()
    seed.add(Setting(key=config.DB_KEY_PLAN_DIR, value=str(roadmap_dir)))
    seed.commit()
    seed.close()

    def override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    try:
        yield client, day, plans_dir, roadmap_dir
    finally:
        app.dependency_overrides.pop(get_db, None)
        client.close()
        engine.dispose()


def _task_line(plans_dir, day):
    lines = (plans_dir / f"{day}.md").read_text(encoding="utf-8").splitlines()
    for i, ln in enumerate(lines, start=1):
        if ln.startswith("- ["):
            return i
    raise AssertionError("计划里没有任务行")


def test_checking_all_steps_writes_back_automatically(env):
    client, day, plans_dir, roadmap_dir = env
    line = _task_line(plans_dir, day)

    r0 = client.patch(f"/api/plans/{day}/tasks/{line}/steps/0")
    assert r0.status_code == 200
    # 只勾了一步：父任务没完成，不该回写
    assert r0.json()["writebacks"] == []
    assert "- [ ] 测试任务（30min）" in (roadmap_dir / "测试路线.md").read_text(encoding="utf-8")

    r1 = client.patch(f"/api/plans/{day}/tasks/{line}/steps/1")
    body = r1.json()
    assert r1.status_code == 200
    assert body["auto_checked"] is True
    assert body["suggest_writeback"] is False
    assert body["writebacks"][0]["status"] == "ok"

    doc = (roadmap_dir / "测试路线.md").read_text(encoding="utf-8")
    assert "- [x] 测试任务（30min）" in doc  # 路线这一行被自动勾上
    plan = (plans_dir / f"{day}.md").read_text(encoding="utf-8")
    assert "<!-- wb=测试路线.md:3 -->" in plan  # 计划行盖了回写标记


def test_unchecking_a_step_after_writeback_does_not_revert(env):
    client, day, plans_dir, roadmap_dir = env
    line = _task_line(plans_dir, day)
    client.patch(f"/api/plans/{day}/tasks/{line}/steps/0")
    client.patch(f"/api/plans/{day}/tasks/{line}/steps/1")  # 触发回写

    # 取消一步：任务已带 wb，父任务不反勾、路线不回退（避免误伤真源）
    r = client.patch(f"/api/plans/{day}/tasks/{line}/steps/0")
    assert r.json()["auto_checked"] is False
    assert r.json()["writebacks"] == []
    doc = (roadmap_dir / "测试路线.md").read_text(encoding="utf-8")
    assert "- [x] 测试任务（30min）" in doc
