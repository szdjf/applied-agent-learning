"""backfill_reverse_done: 把历史计划里已勾选的「今日一题」补进 已做.xlsx

提供：
- collect_checked_picks()：扫今天及以前的计划，按网址去重，返回 [(日期, 解析后的题信息)]
- main()：默认 dry-run 只预览；加 --apply 才真写台账

用法（项目根目录）：
    python -m app.backfill_reverse_done          # 预览
    python -m app.backfill_reverse_done --apply  # 真写

安全性：只追加、不删不改已有行；record_done 自带网址去重与 Excel 锁检测。
"""

import argparse
from datetime import date
from pathlib import Path

import config
from app import mdio, reverse_pick


def collect_checked_picks(plans_dir: Path | None = None) -> list[tuple[str, dict]]:
    """扫描计划文件，收集已勾选「今日一题」，同一网址只留第一次出现的。"""
    root = Path(plans_dir or config.PLANS_DIR)
    if not root.exists():
        return []

    today = date.today().isoformat()
    seen: set[str] = set()
    out: list[tuple[str, dict]] = []
    for path in sorted(root.glob("*.md")):
        day = path.stem
        try:
            if date.fromisoformat(day).isoformat() > today:
                continue  # 未来计划代表"打算做"，不能当完成证据
        except ValueError:
            continue  # 文件名不是日期，跳过
        for task in mdio.parse_plan(path.read_text(encoding="utf-8")):
            if not task.checked:
                continue
            info = reverse_pick.parse_pick_title(task.title)
            if not info:
                continue
            key = reverse_pick.norm_url(info["url"])
            if key in seen:
                continue
            seen.add(key)
            out.append((day, info))
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="回填历史已勾选的今日一题到 已做.xlsx")
    parser.add_argument("--apply", action="store_true", help="真的写台账；不加只预览")
    args = parser.parse_args()

    if not config.REVERSE_DONE_PATH.exists():
        print(f"台账不存在：{config.REVERSE_DONE_PATH}")
        return 1

    picks = collect_checked_picks()
    if not picks:
        print("没有找到已勾选的「今日一题」。")
        return 0

    done = {reverse_pick.norm_url(e["url"]) for e in reverse_pick.load_done(config.REVERSE_DONE_PATH)}
    todo = 0
    written = 0
    for day, info in picks:
        key = reverse_pick.norm_url(info["url"])
        if key in done:
            print(f"[{day}] {info['name']} 已在台账，跳过")
            continue
        todo += 1
        print(f"[{day}] {info['name']} | {info['diff']} | {info['algo']} | {info['url']}")
        if not args.apply:
            continue
        try:
            status = reverse_pick.record_done(
                config.REVERSE_DONE_PATH,
                config.REVERSE_CATALOG_PATH,
                url=info["url"],
                name=info["name"],
                diff=info["diff"],
                algo=info["algo"],
            )
        except reverse_pick.DoneLocked as e:
            print(f"  写入失败：{e}")
            return 1
        print(f"  → {status}")
        done.add(key)
        if status == "written":
            written += 1

    if args.apply:
        print(f"\n完成：新增 {written} 行；台账：{config.REVERSE_DONE_PATH}")
    else:
        print(f"\n预览：将补写 {todo} 行（未落盘）。确认无误后加 --apply。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
