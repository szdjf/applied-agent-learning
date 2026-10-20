"""app/reverse_pick.py — 逆向"每天一题"确定性选题器（升级 B 的核心）

职责（纯代码，零模型）：
    pick_daily()   —— 给定今天日期 + 两张表数据，算出该做哪个站 + 命中的规则
    record_block() —— 把处理过的一题追加进 已做.xlsx 台账（带 Excel 锁检测）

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

import os
import re
import threading
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

# 写台账串行化：勾选/回填可能并发触发，两个线程同时 load→append→save 会互相覆盖丢行。
_DONE_WRITE_LOCK = threading.Lock()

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


def parse_pick_title(title: str | None) -> dict | None:
    """从「今日一题」标题里解析出站名/难度/算法/网址。

    标题格式（agent.py 里拼的）：
        今日一题·图虫网｜简单1｜RSA加盐（密码）｜https://tuchong.com/community
    从右往左拆三刀，站名里就算有「｜」也不会把网址切错。
    不是今日一题、或格式不完整 → 返回 None（调用方按“不记账”处理，别抛错）。
    """
    s = (title or "").strip()
    prefix = "今日一题·"
    if not s.startswith(prefix):
        return None
    try:
        rest, url = s.rsplit("｜", 1)
        rest, algo = rest.rsplit("｜", 1)
        name_part, diff = rest.rsplit("｜", 1)
    except ValueError:
        return None
    name = name_part[len(prefix):].strip()
    url = url.strip()
    if not name or not url.lower().startswith(("http://", "https://")):
        return None
    return {"name": name, "diff": diff.strip(), "algo": algo.strip(), "url": url}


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
              rotation_n: int = 3, extra_done_urls: set[str] | None = None) -> dict:
    """确定性选题。输入两张表已加载的数据 + 日期，输出 {picked, hit_rules, reason}。

    extra_done_urls：历史计划里已勾选的「今日一题」网址（norm_url 规范化后的集合）。
    选题器原先只认 已做.xlsx，勾了计划但没写进台账的题会被反复安排；这里并入排除集，
    即使 Excel 被占用、台账没写成功，也不会再推同一题。
    picked=None 时 reason 说明为什么（一般是待做表刷空了）。
    """
    hit: list[str] = []
    xlsx_done = {norm_url(e["url"]) for e in done}
    hist_done = set(extra_done_urls or ())

    # 1. 候选 = 待做 − 已开坑 − 已做（xlsx）− 历史已勾（计划文件）
    avail: list[dict] = []
    n_local = n_done = n_hist = 0
    for r in catalog:
        if r["local_path"]:
            n_local += 1
            continue
        key = norm_url(r["url"])
        if key in xlsx_done:
            n_done += 1
            continue
        if key in hist_done:
            n_hist += 1
            continue
        avail.append(r)
    hist_note = f"、历史已勾 {n_hist}" if n_hist else ""
    hit.append(
        f"待做 {len(catalog)} 条 → 排除已开坑 {n_local}、已做 {n_done}{hist_note} → 候选 {len(avail)}"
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
               rotation_n: int = 3, extra_done_urls: set[str] | None = None) -> dict:
    """从真实两张表选今天的题；extra_done_urls 来自历史计划勾选（见 pick_from）。"""
    return pick_from(
        load_catalog(catalog_path), load_done(done_path), today,
        rotation_n, extra_done_urls=extra_done_urls,
    )


class DoneLocked(Exception):
    """已做.xlsx 正被 Excel 打开——同目录有 ~$ 锁文件，写它会被覆盖或报 PermissionError。"""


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


def _check_done_lock(done_path: Path) -> None:
    """Excel 打开时会留一个 ~$ 锁文件；此时写它会被覆盖或报 PermissionError。"""
    lock = done_path.parent / f"~${done_path.name}"
    if lock.exists():
        raise DoneLocked(f"{done_path.name} 正被 Excel 打开，请先关闭再写（检测到锁文件 {lock.name}）")


def _save_done_workbook(wb, done_path: Path) -> None:
    """台账原子落盘：写同目录临时文件 → os.replace。写一半被 kill 也不会毁原表。"""
    tmp = done_path.with_name(f"{done_path.stem}.tmp{done_path.suffix}")
    try:
        wb.save(tmp)
    except Exception:
        tmp.unlink(missing_ok=True)  # 自己刚建的临时文件，失败就清掉
        raise
    os.replace(tmp, done_path)


def record_done(done_path: Path, catalog_path: Path | None = None, *,
                url: str, name: str = "", diff: str = "", algo: str = "") -> str:
    """把一道已完成的「今日一题」追加进 已做.xlsx，返回 "written" / "exists"。

    - 按规范化网址去重：同一站做过多次也只记一行。
    - 能查到题库就用题库补齐名称/难度/算法（标题里的算法会被截断成 `…`）。
    - 备注追加【选题】标记，供将来的家族轮换统计认行。
    - 写前查 ~$ 锁；Excel 开着抛 DoneLocked，由调用方转成页面提示。
    """
    import openpyxl

    done_path = Path(done_path)
    if not (url or "").strip():
        raise ValueError("url 不能为空")
    if not done_path.exists():
        raise FileNotFoundError(f"已做台账不存在：{done_path}")

    _check_done_lock(done_path)
    with _DONE_WRITE_LOCK:
        _check_done_lock(done_path)  # 等锁期间 Excel 可能刚被打开
        existing = {norm_url(e["url"]) for e in load_done(done_path)}
        if norm_url(url) in existing:
            return "exists"

        if catalog_path is not None:
            try:
                site = find_catalog_site(Path(catalog_path), url)
            except Exception:
                site = None  # 题库读不了不该阻断记账，下面用标题里解析出的值兜底
            if site:
                name = site["name"] or name
                diff = site["diff"] or diff
                algo = site["algo"] or algo

        note = f"{algo}【选题】".strip() if algo else "【选题】"
        wb = openpyxl.load_workbook(done_path)
        try:
            wb.active.append([url, name, diff, note, "完成", None, None])
            _save_done_workbook(wb, done_path)
        finally:
            wb.close()
    return "written"


def record_block(done_path: Path, *, url: str, name: str,
                 difficulty: str = "", algo: str = "") -> None:
    """往 已做.xlsx 追加一条【屏蔽】行，让该站从此不进每日一题候选（候选=待做−已做）。

    非破坏：绝不删只读题库的行，只在台账记一笔「屏蔽」。备注用【屏蔽】而非【选题】，
    所以它不会污染回填计数。写前照例查 ~$ 锁文件，Excel 开着就抛 DoneLocked。
    """
    import openpyxl

    done_path = Path(done_path)
    _check_done_lock(done_path)
    with _DONE_WRITE_LOCK:
        _check_done_lock(done_path)
        wb = openpyxl.load_workbook(done_path)
        try:
            ws = wb.active
            note = f"{algo}【屏蔽】".strip() if algo else "【屏蔽】"
            ws.append([url, name, difficulty, note, "未做·站点屏蔽", "", ""])
            _save_done_workbook(wb, done_path)
        finally:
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
