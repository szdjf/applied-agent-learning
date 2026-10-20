"""计划步骤写入的单测：拆解新步骤要跟随父任务的勾选态，同时保住旧进度。"""

from pathlib import Path

import config
from app import mdio


def _write_plan(root: Path, day: str, body: str) -> Path:
    path = root / f"{day}.md"
    path.write_text("# 2026-10-20 学习计划\n\n" + body, encoding="utf-8")
    return path


def test_set_plan_steps_inherits_parent_checked(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PLANS_DIR", tmp_path)
    day = "2026-10-20"
    path = _write_plan(tmp_path, day, "- [x] [爬虫] 大任务 (30min)\n  > 理由\n")

    mdio.set_plan_steps(day, 3, ["步骤一", "步骤二"])

    text = path.read_text(encoding="utf-8")
    assert "  - [x] 步骤一" in text
    assert "  - [x] 步骤二" in text


def test_set_plan_steps_keeps_old_check_but_new_unchecked(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PLANS_DIR", tmp_path)
    day = "2026-10-20"
    path = _write_plan(
        tmp_path, day,
        "- [ ] [爬虫] 大任务 (30min)\n  > 理由\n  - [x] 旧步骤\n",
    )

    mdio.set_plan_steps(day, 3, ["旧步骤", "新步骤"])

    text = path.read_text(encoding="utf-8")
    assert "  - [x] 旧步骤" in text      # 文字一样的旧进度保住
    assert "  - [ ] 新步骤" in text      # 父任务没勾，新步骤不勾
