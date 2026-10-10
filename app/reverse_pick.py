"""app/reverse_pick.py — 逆向"每天一题"确定性选题器（升级 B 的核心）

职责（纯代码，零模型）：
    pick_daily()   —— 给定今天日期 + 两张表数据，算出该做哪个站 + 命中的规则
    record_done()  —— 把做完的一题追加进 已做.xlsx（带 Excel 锁检测）

选题契约（2026-10-02 拍板，五条）：
    ① 难度档按 待做.xlsx 难易度前缀：简单|中等 = 工作日档；难|特别难 = 周末档（数字不看）
    ② 算法家族优先级：验证码|滑块 > vmp|wasm > webpack|混淆 > RSA|AES|MD5…；
       一行多家族时取优先级最高者作"主家族"用于轮换
    ③ 家族轮换看最近 N=3 题，避开它们的家族
    ④ 回填爬虫：每做满 K 道优先一道未做的签名类（软触发，靠 已做 备注里的【回填】计数；
       历史无标记时不强制，避免误伤——宁可不触发也不瞎触发）
    ⑤ 写台账前检测同目录 ~$已做.xlsx 锁；Excel 开着就拒写，绝不覆盖

去重：候选 = 待做 网址集合 − 已做 网址集合（规范化网址对齐），并排除"本地路径非空=已开坑"的行。
全程确定性，可复现——同一天、同一批表，跑一百次都是同一个站，出问题能倒推为什么选了它。
"""

import re
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

# ---------------------------------------------------------------- 纯规则（可单测、无 IO）

# 主家族优先级：从上往下，第一个在算法串里命中的家族即定为该行的"主家族"。
# 越靠前 = 越是这道题真正的拦路虎（滑块/vmp 比一个 RSA 难缠得多），轮换时按它记账。
FAMILY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("验证码/滑块", ("滑块", "验证码", "captcha", "geetest", "极验", "点选", "无感", "jigsaw", "nc_")),
    ("vmp/wasm", ("vmp", "wasm", "webassembly")),
    ("webpack/混淆", ("webpack", "混淆", "_0x", "obfusc", "乱码", "加密函数", "扣代码")),
    ("加密签名", ("rsa", "aes", "des", "3des", "sm2", "sm4", "国密", "md5", "sha",
                 "hash", "sign", "签名", "wbi", "_signature", "base64", "hexin")),
]

SIGNATURE_FAMILY = "加密签名"  # 回填爬虫时优先挑这一族（能沉淀成 crawlerkit 里的签名模块）

# 回填爬虫：每攒够这么多个"已做且带【回填】标记"之间的间隔，就再推一道签名类
BACKFILL_EVERY = 5


def norm_url(u: str | None) -> str:
    """规范化网址，作为去重对齐键。

    只认 主机名(小写)+路径(去尾斜杠)，丢掉协议(http/https 差异)、query、fragment——
    因为同一个站的题，来源表里可能 http/https 混写、带不同参数，这些不该被当成两道题。
    """
    if not u:
        return ""
    p = urlsplit(str(u).strip())
    return (p.netloc or "").lower() + (p.path or "").rstrip("/")


def diff_band(d: str | None) -> str:
    """难易度前缀 → 难度档。'特别难' 含 '难'，必须先判它。"""
    s = (d or "").strip()
    if "特别难" in s:
        return "hard"
    if "难" in s:
        return "hard"
    if "中等" in s or "简单" in s:
        return "easy"
    return "other"


def main_family(algo: str | None) -> str:
    """算法串 → 主家族（按 FAMILY_RULES 优先级取第一个命中的）。"""
    s = (algo or "").lower()
    for label, kws in FAMILY_RULES:
        for kw in kws:
            if kw in s:
                return label
    return "其他"


def target_band(today: date) -> str:
    """今天该练哪个难度档：周一~周五 easy，周六日 hard。"""
    return "hard" if today.weekday() >= 5 else "easy"


# ---------------------------------------------------------------- IO：读两张表

# 待做网站.xlsx 列序（第 5 列表头是空的，只能按序号认，别按表头名）
_CAT_URL, _CAT_NAME, _CAT_DIFF, _CAT_ALGO, _CAT_LOCAL = 0, 1, 2, 3, 4
# 已做.xlsx 列序
_DONE_URL, _DONE_NAME, _DONE_DIFF, _DONE_ALGO, _DONE_DONECOL = 0, 1, 2, 3, 4


def _cell(row, i: int) -> str:
    v = row[i] if i < len(row) else None
    return "" if v is None else str(v).strip()


def load_catalog(path: Path) -> list[dict]:
    """读待做表 → [{url,name,diff,algo,local_path}]，跳过空行与表头。只读，绝不写回。"""
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    out: list[dict] = []
    for r in rows[1:]:  # 跳表头
        url = _cell(r, _CAT_URL)
        if not url:
            continue  # 空分隔行
        out.append({
            "url": url,
            "name": _cell(r, _CAT_NAME),
            "diff": _cell(r, _CAT_DIFF),
            "algo": _cell(r, _CAT_ALGO),
            "local_path": _cell(r, _CAT_LOCAL),
        })
    return out


def load_done(path: Path) -> list[dict]:
    """读已做表 → [{url,name,diff,algo,note}]，按行序（越靠后越新）。"""
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    out: list[dict] = []
    for r in rows[1:]:
        url = _cell(r, _DONE_URL)
        if not url:
            continue
        out.append({
            "url": url,
            "name": _cell(r, _DONE_NAME),
            "diff": _cell(r, _DONE_DIFF),
            "algo": _cell(r, _DONE_ALGO),
            "note": _cell(r, _DONE_ALGO),  # 备注与算法同列（加密算法+备注）
        })
    return out


# ---------------------------------------------------------------- 选题主逻辑（吃数据，不做 IO）

def pick_from(catalog: list[dict], done: list[dict], today: date,
              rotation_n: int = 3) -> dict:
    """确定性选题。输入两张表已加载的数据 + 日期，输出 {picked, hit_rules, reason}。

    picked=None 时 reason 说明为什么（一般是待做表刷空了）。
    """
    hit: list[str] = []
    done_urls = {norm_url(e["url"]) for e in done}

    # 1. 候选 = 待做 − 已开坑 − 已做
    avail: list[dict] = []
    n_local = n_done = 0
    for r in catalog:
        if r["local_path"]:
            n_local += 1
            continue
        if norm_url(r["url"]) in done_urls:
            n_done += 1
            continue
        avail.append(r)
    hit.append(
        f"待做 {len(catalog)} 条 → 排除已开坑 {n_local}、已做 {n_done} → 候选 {len(avail)}"
    )
    if not avail:
        return {"picked": None, "hit_rules": hit,
                "reason": "待做表已全部刷完，请往 待做网站.xlsx 补新站"}

    # 2. 难度档
    band = target_band(today)
    label = "工作日 → 简单档(简单/中等)" if band == "easy" else "周末 → 难档(难/特别难)"
    tier = [r for r in avail if diff_band(r["diff"]) == band]
    if tier:
        hit.append(f"{label}：命中 {len(tier)} 条")
    else:
        tier = avail
        hit.append(f"{label}：本档无货，放宽到全部候选")

    # 3. 家族轮换（避开最近 N 题的主家族；若会掏空则不轮换）
    #    只看"每日选题系统记下的行"（备注含【选题】），不被更早阶段、与待做不相交的老台账污染。
    picks = _pick_rows(done)
    recent = {main_family(e["algo"]) for e in picks[-rotation_n:]} - {"其他"}
    rotated = [r for r in tier if main_family(r["algo"]) not in recent]
    if rotated:
        if len(rotated) < len(tier):
            hit.append(f"近 {rotation_n} 题家族 {sorted(recent)} 已避开")
        tier = rotated

    # 4. 回填爬虫（软触发，保守）：只有已做里出现过【回填】标记才敢计数，
    #    距上次回填攒够 BACKFILL_EVERY 道才优先推一道签名类；没历史就绝不瞎触发。
    tier = _maybe_prefer_backfill(tier, done, hit)

    # 5. 幸存者按待做行序取第一条
    picked = tier[0]
    hit.append(f"取候选行序第 1 条：{picked['name']}")
    return {"picked": picked, "hit_rules": hit, "reason": ""}


def _pick_rows(done: list[dict]) -> list[dict]:
    """从已做台账里挑出"由每日选题系统记录"的行（备注含【选题】）。老台账没有此标记，自动排除。"""
    return [e for e in done if "选题" in (e.get("note") or "")]


def _maybe_prefer_backfill(tier: list[dict], done: list[dict], hit: list[str]) -> list[dict]:
    """距上次【回填】攒够 BACKFILL_EVERY 道选题，就把这个难度档里最靠前的签名类提到队首。"""
    picks = _pick_rows(done)
    last = None
    for i, e in enumerate(picks):
        if "回填" in (e.get("note") or ""):
            last = i
    if last is None:
        hit.append("回填爬虫：暂无【回填】标记历史，本次不强制（待累积）")
        return tier
    since = len(picks) - last - 1
    if since < BACKFILL_EVERY:
        return tier
    for i, r in enumerate(tier):
        if main_family(r["algo"]) == SIGNATURE_FAMILY:
            hit.append(f"回填爬虫：距上次回填已 {since} 道 ≥ {BACKFILL_EVERY}，把签名类「{r['name']}」提前")
            return [r] + tier[:i] + tier[i + 1:]
    hit.append("回填爬虫：本轮到点，但本难度档无未做签名类，顺延")
    return tier


# ---------------------------------------------------------------- IO 封装：选题 + 回写

def pick_daily(today: date, catalog_path: Path, done_path: Path,
               rotation_n: int = 3) -> dict:
    """从真实两张表选今天的题。"""
    return pick_from(load_catalog(catalog_path), load_done(done_path), today, rotation_n)


class DoneLocked(Exception):
    """已做.xlsx 正被 Excel 打开——同目录有 ~$ 锁文件，写它会被覆盖或报 PermissionError。"""


def record_done(done_path: Path, *, url: str, name: str, algo: str,
                difficulty: str = "", completion: str = "完成",
                backfill: bool = False) -> None:
    """往 已做.xlsx 追加一行（7 列对齐）。程序只填：网址/名称/难易度(用户给的)/
    加密算法+备注/代码完成情况；是否做笔记、是否做dy 留空由用户自己补。

    写之前必查 ~$ 锁文件，开着就抛 DoneLocked，绝不硬写（宁可这条没记上也不能把
    Excel 里你手工维护的 72 行台账覆盖没了）。
    """
    import openpyxl

    lock = done_path.parent / f"~${done_path.name}"
    if lock.exists():
        raise DoneLocked(f"{done_path.name} 正被 Excel 打开，请先关闭再记录（检测到锁文件 {lock.name}）")

    wb = openpyxl.load_workbook(done_path)
    ws = wb.active
    note = f"{algo}【选题】".strip() if algo else "【选题】"
    if backfill:
        note += "【回填】"
    ws.append([url, name, difficulty, note, completion, "", ""])
    wb.save(done_path)
    wb.close()


def find_catalog_site(catalog_path: Path, query: str) -> dict | None:
    """在只读题库里按「网址或站名」子串匹配一个站点（大小写不敏感），命中返回该行 dict，否则 None。

    给对话的 reverse.block 动作用：用户/模型只报个站名，这里解析出它的真·网址，
    好写进已做台账（去重是按网址对齐的）。只读，绝不改题库。
    """
    q = (query or "").strip().lower()
    if not q:
        return None
    for row in load_catalog(catalog_path):
        if q in row["url"].lower() or q in row["name"].lower():
            return row
    return None


def record_block(done_path: Path, *, url: str, name: str,
                 difficulty: str = "", algo: str = "") -> None:
    """往 已做.xlsx 追加一条【屏蔽】行，让该站从此不进每日一题候选（候选=待做−已做）。

    非破坏：绝不删只读题库的行，只在台账记一笔「屏蔽」。备注用【屏蔽】而非【选题】，
    所以它不会污染回填计数。写前照例查 ~$ 锁文件，Excel 开着就抛 DoneLocked。
    """
    import openpyxl

    lock = done_path.parent / f"~${done_path.name}"
    if lock.exists():
        raise DoneLocked(f"{done_path.name} 正被 Excel 打开，请先关闭再屏蔽（检测到锁文件 {lock.name}）")

    wb = openpyxl.load_workbook(done_path)
    ws = wb.active
    note = f"{algo}【屏蔽】".strip() if algo else "【屏蔽】"
    ws.append([url, name, difficulty, note, "未做·站点屏蔽", "", ""])
    wb.save(done_path)
    wb.close()


# ---------------------------------------------------------------- 自测

if __name__ == "__main__":
    import os

    cat = Path(os.getenv("REVERSE_CATALOG_PATH") or r"E:\逆向练习记录\待做网站.xlsx")
    dn = Path(os.getenv("REVERSE_DONE_PATH") or r"E:\逆向练习记录\已做.xlsx")
    catalog, done = load_catalog(cat), load_done(dn)
    print(f"待做解析 {len(catalog)} 条 / 已做 {len(done)} 条\n" + "=" * 60)

    for d in [date(2026, 10, 2), date(2026, 10, 3), date(2026, 10, 4), date(2026, 10, 5)]:
        wk = "一二三四五六日"[d.weekday()]
        res = pick_from(catalog, done, d)
        p = res["picked"]
        print(f"\n[{d} 周{wk}] 主家族={main_family(p['algo']) if p else '-'}")
        print(f"  选中：{p['name']} | {p['diff']} | {p['algo']}")
        for h in res["hit_rules"]:
            print(f"    · {h}")
    print("\n" + "=" * 60, "\n（纯只读，未写任何文件）")
