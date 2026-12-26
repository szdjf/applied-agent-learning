"""逆向每日一题记账相关的单测：标题解析、台账写入/去重/锁、历史排除、回填扫描。

全部在 tmp_path 里造迷你的 xlsx / plans，不碰真实 E:\\逆向练习记录\\ 下的任何文件。
"""

from datetime import date, timedelta
from pathlib import Path

import openpyxl
import pytest

import config
from app import reverse_pick
from app.backfill_reverse_done import collect_checked_picks

DONE_HEADER = ["网址", "名称", "难易度", "加密算法+备注", "代码完成情况", "是否做笔记", "是否做dy"]
CAT_HEADER = ["网址", "名称", "难易度", "加密算法", None]


def _make_xlsx(path: Path, header: list, rows: list[tuple]) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(header)
    for row in rows:
        ws.append(list(row) + [None] * (len(header) - len(row)))
    wb.save(path)
    wb.close()


def _rows(path: Path) -> list[tuple]:
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        return list(wb.active.iter_rows(values_only=True))
    finally:
        wb.close()


def _pick_line(name: str, diff: str, algo: str, url: str, checked: bool = True) -> str:
    mark = "x" if checked else " "
    return f"- [{mark}] [逆向] 今日一题·{name}｜{diff}｜{algo}｜{url} (15min)\n"


def test_parse_pick_title():
    info = reverse_pick.parse_pick_title(
        "今日一题·图虫网｜简单1｜RSA加盐（密码）｜https://tuchong.com/community"
    )
    assert info == {
        "name": "图虫网",
        "diff": "简单1",
        "algo": "RSA加盐（密码）",
        "url": "https://tuchong.com/community",
    }
    # 站名里带竖线也不能把后面的字段切错
    info2 = reverse_pick.parse_pick_title("今日一题·A｜B站｜简单2｜AES｜https://a.com/x")
    assert info2["name"] == "A｜B站"
    assert info2["url"] == "https://a.com/x"
    assert reverse_pick.parse_pick_title("手动任务") is None
    assert reverse_pick.parse_pick_title("今日一题·缺字段") is None


def test_record_done_writes_and_is_idempotent(tmp_path):
    done = tmp_path / "已做.xlsx"
    catalog = tmp_path / "待做网站.xlsx"
    _make_xlsx(done, DONE_HEADER, [])
    _make_xlsx(catalog, CAT_HEADER, [("https://tuchong.com/community", "图虫网", "简单1", "RSA加盐（密码）")])

    status = reverse_pick.record_done(
        done, catalog,
        url="https://tuchong.com/community", name="图虫网", diff="简单1", algo="RSA加盐（密…",
    )
    assert status == "written"
    rows = _rows(done)
    assert len(rows) == 2
    assert rows[-1][0] == "https://tuchong.com/community"
    assert rows[-1][1] == "图虫网"
    assert rows[-1][2] == "简单1"
    assert rows[-1][3] == "RSA加盐（密码）【选题】"  # 用题库补齐，不用标题里截断的
    assert rows[-1][4] == "完成"

    # 同网址（带/不带尾斜杠、http/https 不同）再写：exists，不增行
    assert reverse_pick.record_done(done, catalog, url="https://tuchong.com/community/") == "exists"
    assert len(_rows(done)) == 2


def test_record_done_rejects_when_excel_open(tmp_path):
    done = tmp_path / "已做.xlsx"
    _make_xlsx(done, DONE_HEADER, [])
    (tmp_path / "~$已做.xlsx").write_text("lock", encoding="utf-8")
    with pytest.raises(reverse_pick.DoneLocked):
        reverse_pick.record_done(done, None, url="https://a.com", name="A")


def test_record_block_still_writes_mask(tmp_path):
    done = tmp_path / "已做.xlsx"
    _make_xlsx(done, DONE_HEADER, [])
    reverse_pick.record_block(done, url="https://a.com", name="A", difficulty="简单", algo="RSA")
    rows = _rows(done)
    assert rows[-1][3] == "RSA【屏蔽】"
    assert rows[-1][4] == "未做·站点屏蔽"


def test_pick_from_excludes_history_checked_urls():
    catalog = [
        {"url": "https://a.com", "name": "A", "diff": "简单1", "algo": "RSA", "local_path": ""},
        {"url": "https://b.com", "name": "B", "diff": "简单1", "algo": "AES", "local_path": ""},
    ]
    monday = date(2026, 10, 19)
    assert reverse_pick.pick_from(catalog, [], monday)["picked"]["name"] == "A"

    res = reverse_pick.pick_from(
        catalog, [], monday,
        extra_done_urls={reverse_pick.norm_url("https://a.com/")},
    )
    assert res["picked"]["name"] == "B"
    assert "历史已勾 1" in "；".join(res["hit_rules"])


def test_collect_checked_picks_dedupes_and_skips_future(tmp_path):
    plans = tmp_path / "plans"
    plans.mkdir()
    today = date.today()
    past = (today - timedelta(days=8)).isoformat()
    (plans / f"{today.isoformat()}.md").write_text(
        _pick_line("图虫网", "简单1", "RSA加盐（密码）", "https://tuchong.com/community"),
        encoding="utf-8",
    )
    (plans / f"{past}.md").write_text(
        _pick_line("图虫网", "简单1", "RSA加盐（密码）", "https://tuchong.com/community")
        + _pick_line("信融财富", "简单2", "RSA", "https://www.xinrong.com/2.0/login2.0.html")
        + _pick_line("没做", "简单1", "RSA", "https://todo.com", checked=False),
        encoding="utf-8",
    )
    future = (today + timedelta(days=1)).isoformat()
    (plans / f"{future}.md").write_text(
        _pick_line("未来题", "简单1", "RSA", "https://future.com"),
        encoding="utf-8",
    )

    picks = collect_checked_picks(plans)
    names = {info["name"] for _, info in picks}
    assert names == {"图虫网", "信融财富"}  # 图虫去重；未勾/未来都不算


def test_reverse_done_urls_from_plans(tmp_path, monkeypatch):
    plans = tmp_path / "plans"
    plans.mkdir()
    today = date.today()
    (plans / f"{today.isoformat()}.md").write_text(
        _pick_line("图虫网", "简单1", "RSA", "https://tuchong.com/community"),
        encoding="utf-8",
    )
    future = (today + timedelta(days=1)).isoformat()
    (plans / f"{future}.md").write_text(
        _pick_line("未来题", "简单1", "RSA", "https://future.com"),
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "PLANS_DIR", plans)

    from app import agent
    urls = agent.reverse_done_urls_from_plans()
    assert urls == {reverse_pick.norm_url("https://tuchong.com/community")}
