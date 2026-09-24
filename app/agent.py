"""Agent 智能规划：提示词拼接、三步管线、调 GLM、JSON 解析、硬校验闸门。

明确不做：不直接碰数据库（想法、方向标签由 main.py 查好后传进来）。

墙外只暴露三个入口：
  collect_materials()  —— 把 profile / 规划文档 / 想法 / 历史计划拼成素材
  generate_plan()      —— 跑三步管线 + 硬校验，返回最终任务列表
  call_llm()           —— 裸调用大模型（也方便单独调试）
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import config
import httpx
from app import mdio

# ---------------------------------------------------------------- 异常


class AgentError(Exception):
    """大模型调用 / JSON 解析失败。main.py 捕获后把中文原因给页面。"""


# ---------------------------------------------------------------- 数据结构


@dataclass
class Materials:
    """送进提示词的素材（全部是纯文本）。"""

    profile: str = ""
    docs: str = ""
    notes: str = ""
    history: str = ""
    truncated: bool = False  # 是否因超限截断过
    warnings: list[str] = field(default_factory=list)


@dataclass
class Candidate:
    """一条候选任务（模型给的，或从文档池里挖的）。"""

    title: str
    direction: str
    minutes: int
    task_type: str = "新学"  # 新学 / 复习 / 交叉
    reason: str | None = None
    src: str | None = None  # 文件名:行号
    repeat: int = 1  # （Nmin × K 次）里的 K
    doc_line: int = 0  # 同方向排序用（来自规划文档的行号）


@dataclass
class PlanResult:
    """generate_plan 的产物。"""

    tasks: list[mdio.PlanTask] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    truncated: bool = False
    degraded: bool = False  # 第 1 步失败、退了级


# ---------------------------------------------------------------- 素材收集


def collect_materials(plan_dir: Path, note_texts: list[str]) -> Materials:
    """收集提示词素材。

    输入：规划文档目录、想法列表（新的在前）。
    输出：Materials。
    超 MAX_INPUT_CHARS 时按优先级截断：先裁历史计划 → 想法只留最近 30 条；
    **规划文档永不截断**（进度信息不能丢）。
    """
    mat = Materials()

    if not config.PROFILE_FILE.exists():
        mat.warnings.append("未找到 profile.md，规划质量会下降（请从 profile.example.md 复制一份）")
    mat.profile = mdio.read_profile()

    mat.docs = "\n\n".join(
        f"### 文件：{p.name}\n\n{p.read_text(encoding='utf-8')}"
        for p in mdio.scan_docs(plan_dir)
    )

    notes = note_texts[: config.KEEP_RECENT_NOTES]
    if len(note_texts) > len(notes):
        mat.truncated = True
    mat.notes = "\n".join(f"- {t}" for t in notes) or "（还没有想法）"

    # 历史计划：按日期倒序，超限就从最旧的一天开始丢
    days = mdio.list_plan_dates()[: config.HISTORY_DAYS]
    histories = [mdio.read_plan(d) or "" for d in days]
    while histories and _total_len(mat, histories) > config.MAX_INPUT_CHARS:
        histories.pop()  # 丢掉最旧的一天
        mat.truncated = True
    mat.history = "\n\n".join(histories) or "（还没有历史计划）"

    if _total_len(mat, histories) > config.MAX_INPUT_CHARS:
        mat.truncated = True
        mat.warnings.append("素材过多，已截断历史计划；规划文档仍为全量")
    return mat


def _total_len(mat: Materials, histories: list[str]) -> int:
    """估算拼进提示词的字符总量。"""
    return (
        len(mat.profile)
        + len(mat.docs)
        + len(mat.notes)
        + sum(len(h) for h in histories)
    )


# ---------------------------------------------------------------- 调大模型


def call_llm(messages: list[dict], json_mode: bool = True) -> str:
    """调用智谱 GLM（OpenAI 兼容格式），返回正文文本。

    输入：messages、是否强制 JSON。
    输出：模型返回的字符串。
    失败时：统一抛 AgentError（超时 / HTTP 错误 / 未配置 Key）。
    """
    if not config.GLM_API_KEY:
        raise AgentError("未配置 GLM_API_KEY：请复制 .env.example 为 .env 并填入你的 Key")

    payload: dict = {
        "model": config.GLM_MODEL,
        "messages": messages,
        "temperature": 0.3,  # 规划类任务要稳定，不要发散
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    try:
        resp = httpx.post(
            f"{config.ZHIPU_BASE_URL}/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {config.GLM_API_KEY}"},
            timeout=config.LLM_TIMEOUT,
        )
        resp.raise_for_status()
    except httpx.TimeoutException:
        raise AgentError("大模型调用失败：超时，请重试")
    except httpx.HTTPStatusError as e:
        raise AgentError(f"大模型返回错误：HTTP {e.response.status_code} {e.response.text[:200]}")
    except httpx.HTTPError as e:
        raise AgentError(f"大模型调用失败：{e}")

    return resp.json()["choices"][0]["message"]["content"]


RE_JSON_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$")


def _loads_json_obj(text: str) -> dict | None:
    """剥掉可能的 ```json 围栏后 json.loads，要求顶层是对象；否则 None。"""
    try:
        data = json.loads(RE_JSON_FENCE.sub("", text.strip()))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def parse_json_reply(text: str) -> dict | None:
    """把模型回复解析成 dict。失败返回 None（由调用方决定重试）。

    实测 glm-4-flash 会把 JSON 塞进 {"answer": ...} 里，而且值有两种形状：
    被转义的字符串，或者已经解析好的对象。两种都要拆。
    只拆一层，再深说明模型已经跑偏了，拆下去也没意义。
    """
    data = _loads_json_obj(text)
    if data is not None:
        for key in ("answer", "content", "result"):
            inner = data.get(key)
            # 实测两种形状都出现过：值是字符串，也可能是已经解析好的对象
            if isinstance(inner, dict):
                return inner
            if isinstance(inner, str):
                inner_data = _loads_json_obj(inner)
                if inner_data is not None:
                    return inner_data
    return data


def call_llm_json(messages: list[dict]) -> dict:
    """要求模型返回 JSON；解析失败自动重试 LLM_RETRY 次，仍失败抛 AgentError。"""
    last = ""
    for _ in range(config.LLM_RETRY + 1):
        last = call_llm(messages, json_mode=True)
        data = parse_json_reply(last)
        if data is not None:
            return data
    raise AgentError(f"大模型返回的不是合法 JSON：{last[:200]}")


# ---------------------------------------------------------------- 提示词

# 需求 7.4 的 11 条硬约束，逐条列进提示词
HARD_CONSTRAINTS = """1. 主线每天必须出现，且主线（爬虫+逆向）时长 ≥ 总时长的 50%
2. 主线优先排，后路填充剩余时间
3. 按周配额分配时间：爬虫 6h、逆向 5h、AI Agent 2.5h、网安渗透 2.5h、复习 2h（合计 18h/周）。当天时长不足时按比例压缩，但主线占比不得低于 50%；时间多出来优先给主线
4. 主线内部：爬虫是主干，逆向是纵深——爬虫遇到 JS 加密/风控就往逆向钻，钻完回来继续爬
5. 主线按知识点连续推进——接着最近 7 天在做/没做完的继续，不要每天换新主题
6. 已完成的任务不要重复安排（文档里 - [x] 的跳过）
7. 后路按产出物推进（做出能拿得出手的东西），不是"看完一章"
8. AI Agent 前期是独立开发任务（调通 API / function calling / 记忆 / 工作流），不要强行和逆向绑定
9. 防遗忘复习：从最近 7 天已完成任务里挑 1~2 项隔了几天没碰的，安排 15~20 分钟
10. 交叉训练：每隔几天安排一条"后路服务主线"的任务（AI Agent 前期除外）
11. 不许发明：任务只能从我的规划文档已有的任务项中挑选和排序，不得编造文档里不存在的主题；每条任务必须给出 src（文件名:行号）。例外：复习任务从最近 7 天历史里挑，src 可为 null，但必须在 reason 里说明
12. 时长要用满——当天任务总时长应尽量接近今日可用时长（但不超出）。排完还有 ≥15 分钟剩余、且文档里仍有未完成任务时，必须继续补（优先补主线），不要只排一两条就交差"""

FORMAT_RULES = """- 只挑文档里**带（Nmin）标注**且**未完成**（`- [ ]`）的条目；不带时长标注的是参考项（能力清单/验收标准/自缚规则），**不要排**
- 时长一律取文档标注值，不要自己编
- 带 `（Nmin × K 次）` 的任务请**按一次 Nmin 报价，不要自己复制成多条**（由程序决定当天排几次）
- 单条任务不超过 120 分钟；一天总数不超过 6 条；总时长不得超过今日可用时长
- **要把可用时长用满**：排完后若剩余额度 ≥ 15 分钟，就继续从文档里挑未完成任务补上（优先主线），直到用满 6 条上限、或文档里确实没有可排的条目为止。只排一两条就走人是不合格的
- 复习类任务：`task_type` 填"复习"，`title` 以"复习："开头，时长 15~20 分钟，`src` 可为 null
- 同一天主线要连续推进，不要跳着排

输出 JSON（不要多余文字）：
{"tasks": [{"title": "任务名", "direction": "爬虫", "minutes": 40,
            "task_type": "新学", "reason": "为什么排它（一句话）",
            "src": "爬虫学习路线.md:75"}]}

示例（一天 3 小时、主线 2 条 + 后路 1 条 + 复习 1 条）：
{"tasks": [
 {"title": "W1D2 · 日志与异常分类", "direction": "爬虫", "minutes": 120,
  "task_type": "新学", "reason": "接着 W1D1 的配置外置往下推", "src": "爬虫学习路线.md:76"},
 {"title": "逆向第7题 · 补环境前的预判", "direction": "逆向", "minutes": 60,
  "task_type": "新学", "reason": "主线纵深，爬虫工程化之外的固定投入", "src": "逆向进阶路线.md:41"},
 {"title": "W1D1 · 环境与第一个 LLM 调用", "direction": "AI Agent", "minutes": 60,
  "task_type": "新学", "reason": "后路按产出物推进，先跑通第一次调用", "src": "AI_Agent应用开发学习路线.md:57"},
 {"title": "复习：字符串表还原", "direction": "逆向", "minutes": 15,
  "task_type": "复习", "reason": "8 天没碰了，挑一道旧题的思路复述", "src": null}]}"""

STEP1_SYSTEM = "你是学习进度分析员。只依据给定材料分析，不编造文档里没有的任务。"

STEP1_TASK = """请输出一份「进度快照」，纯文本（不要 JSON），按下面结构写，尽量简短：

【爬虫】现在在第几阶段/哪一条（给出 文件名:行号）；最近在做什么；下一步该做什么（给出 文件名:行号）
【逆向】同上
【AI Agent】同上（若文档里还没有进度就写"未开始"）
【网安渗透】同上
【最近 7 天没做完的】列出标题 + 出处，标注哪些该顺延
【该复习的】从最近 7 天已完成任务里挑 1~2 项隔了几天没碰的（标题 + 一句话理由）"""

STEP2_SYSTEM = (
    "你是学习调度员，负责给一个主线是爬虫+逆向、后路是网安渗透和 AI Agent 的学习者排今天的学习任务。"
    "你必须严格遵守规则，只能从给定文档里已有且未完成的条目中挑选。"
)

STEP3_SYSTEM = "你是学习计划的复核员，负责检查计划是否可行、约束是否满足，并输出修正后的最终版本。"

STEP3_TASK = """请复核上面的候选任务，逐条检查并修正：
1. 总时长是否超过今天的可用时长？超了就砍掉最不重要的
2. 主线时长是否 ≥ 50%？不够就把后路换成主线里未完成的任务
3. 条数是否超过 6 条？单条是否超过 120 分钟？
4. 有没有排进不带时长标注的参考项（能力清单/验收标准/自缚规则）？有就去掉
5. 有没有重复安排文档里 - [x] 已完成的任务？有就去掉
6. 有没有从最近 7 天里挑 1~2 项久未碰的复习（15~20 分钟）？没有就补上
7. 每条任务的 src 是否真实存在且有（Nmin）标注？
8. 总时长是不是明显少于今日可用时长？如果还剩 ≥15 分钟、且文档里还有未完成任务，补上（优先主线）

只输出修正后的 JSON（结构同前，不要解释）。"""

SEP = "\n\n---\n\n"


def build_prompt(
    step: int,
    mat: Materials,
    hours: float,
    snapshot: str = "",
    candidates: str = "",
) -> list[dict]:
    """按固定顺序拼 7 段提示词（需求 7.3），第 1 段必须是 profile.md。

    输入：步骤号(1/2/3)、素材、今日可用时长、上一步产物。
    输出：OpenAI 兼容格式的 messages。
    """
    parts = [f"【全局设置】（优先级最高，与其他素材冲突时以它为准）\n{mat.profile or '（未提供）'}"]
    if step in (2, 3):
        parts.append(f"【当前进度】\n{snapshot or '（未提供）'}")
    parts.append(f"【我的规划文档与进度】\n{mat.docs or '（规划文档目录为空，请先设置目录）'}")
    if step == 2:
        parts.append(f"【我的想法】\n{mat.notes}")
        parts.append(f"【今日可用时长】\n{_hours_text(hours)}")
    if step == 3:
        parts.append(f"【今日可用时长】\n{_hours_text(hours)}")
    parts.append(f"【最近 7 天计划】\n{mat.history}")

    if step == 1:
        system, task = STEP1_SYSTEM, STEP1_TASK
    elif step == 2:
        system, task = STEP2_SYSTEM, f"{FORMAT_RULES}\n\n【硬约束】\n{HARD_CONSTRAINTS}\n\n请输出今天的任务 JSON。"
    else:
        system, task = STEP3_SYSTEM, f"{STEP3_TASK}\n\n【硬约束】\n{HARD_CONSTRAINTS}\n\n【候选任务】\n{candidates}"

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": task + SEP + SEP.join(parts)},
    ]


def _hours_text(hours: float) -> str:
    """3.0 → '3.0 小时（180 分钟）'。"""
    return f"{hours:.1f} 小时（{int(round(hours * 60))} 分钟）"


# ---------------------------------------------------------------- 三步管线


def analyze_progress(mat: Materials, hours: float) -> str:
    """第 1 步：进度分析。失败由调用方退级处理（记 degraded）。"""
    return call_llm(build_prompt(1, mat, hours), json_mode=False).strip()


def _to_candidates(data: dict) -> list[Candidate]:
    """把模型返回的 JSON 转成 Candidate 列表（脏数据就地过滤）。"""
    out: list[Candidate] = []
    for item in data.get("tasks") or []:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        try:
            minutes = int(item.get("minutes") or 0)
        except (TypeError, ValueError):
            minutes = 0
        src = (item.get("src") or "").strip() or None
        out.append(
            Candidate(
                title=str(item["title"]).strip(),
                direction=str(item.get("direction") or "未分类").strip(),
                minutes=minutes,
                task_type=str(item.get("task_type") or "新学").strip(),
                reason=(str(item["reason"]).strip() if item.get("reason") else None),
                src=src,
                repeat=1,
            )
        )
    return out


def select_tasks(mat: Materials, hours: float, snapshot: str) -> tuple[list[Candidate], list[str]]:
    """第 2 步：任务选择。失败重试一次后仍失败 → 抛 AgentError。"""
    data = call_llm_json(build_prompt(2, mat, hours, snapshot=snapshot))
    warned = data.get("_warnings") or []
    return _to_candidates(data), list(warned)


def self_check(
    mat: Materials, hours: float, snapshot: str, candidates: list[Candidate]
) -> list[Candidate]:
    """第 3 步：可行性自检。失败则直接用第 2 步结果（不阻断）。"""
    payload = json.dumps(
        {"tasks": [c.__dict__ for c in candidates]}, ensure_ascii=False, indent=1
    )
    data = call_llm_json(build_prompt(3, mat, hours, snapshot=snapshot, candidates=payload))
    checked = _to_candidates(data)
    return checked or candidates


# ---------------------------------------------------------------- 素材池


def collect_main_pool(plan_dir: Path, directions: dict[str, str]) -> list[Candidate]:
    """把主线文档里"未完成且有（Nmin）标注"的条目全挖出来，作为重排时的备胎池。

    这是「强制接地」的另一半：主线不够 50% 时，代码从这里取真实任务补位，
    而不是让模型现编。
    """
    pool: list[Candidate] = []
    for path in mdio.scan_docs(plan_dir):
        direction = directions.get(path.name) or mdio.guess_direction(path.name)
        if direction not in config.MAIN_DIRECTIONS:
            continue
        for t in mdio.parse_doc(path):
            if not t.executable or t.checked:
                continue
            pool.append(
                Candidate(
                    title=t.text,
                    direction=direction,
                    minutes=t.minutes or 0,
                    src=t.src,
                    repeat=t.repeat,
                    doc_line=t.line,
                )
            )
    return pool


# ---------------------------------------------------------------- 硬校验闸门


def validate(
    plan_dir: Path,
    raw: list[Candidate],
    available_hours: float,
    directions: dict[str, str],
    main_pool: list[Candidate] | None = None,
) -> tuple[list[Candidate], list[str]]:
    """代码硬校验闸门（需求 7.5 / 开发文档 6.4）。永不失败，只拒绝/裁剪并记原因。

    输入：规划文档目录、模型给的任务、可用时长、方向映射、主线备胎池。
    输出：(通过校验的任务, 警告列表)。
    """
    warnings: list[str] = []
    accepted: list[Candidate] = []
    budget = int(round(available_hours * 60))

    for t in raw:
        # 1. src 为空：复习任务豁免（但时长必须在 15~20 分钟内），其余一律拒绝
        if not t.src:
            if t.task_type == "复习":
                lo, hi = config.REVIEW_MINUTES
                if not (lo <= t.minutes <= hi):
                    warnings.append(f"拒绝「{t.title}」：复习任务时长必须在 {lo}~{hi} 分钟内")
                    continue
                if not t.title.startswith("复习"):
                    t.title = f"复习：{t.title}"
                accepted.append(t)
            else:
                warnings.append(f"拒绝「{t.title}」：来源不存在（没有 src）")
            continue

        # 2. 解析 src 指向的真实条目
        doc_task, reason = mdio.resolve_doc_ref(plan_dir, t.src)
        if doc_task is None:
            warnings.append(f"拒绝「{t.title}」：{reason}")
            continue

        # 3. 必须是 checkbox 任务；4. 必须是未完成的
        if not doc_task.executable:
            warnings.append(f"拒绝「{t.title}」：该条目不是可执行任务（没有时长标注）")
            continue
        if doc_task.checked:
            warnings.append(f"拒绝「{t.title}」：该任务已完成")
            continue

        # 5. 时长以文档为准（不许模型自己编）；6. 单条超 120 分钟说明文档拆得不够细
        t.minutes = doc_task.minutes or t.minutes
        if t.minutes > config.MAX_TASK_MINUTES:
            warnings.append(f"拒绝「{t.title}」：文档该条 {t.minutes}min 过长，请先拆分")
            continue

        # 方向以文档/文件名推断为准（模型可能填错），重复次数也取自文档
        t.direction = directions.get(doc_task.file) or mdio.guess_direction(doc_task.file)
        t.repeat = doc_task.repeat
        t.doc_line = doc_task.line
        accepted.append(t)

    candidates = _dedupe(accepted, warnings)
    candidates, dropped = _trim_by_count(candidates, warnings)
    candidates, dropped2 = _trim_by_budget(candidates, budget, warnings)
    dropped += dropped2

    candidates, rebalance_warnings = _apply_rebalance(
        candidates, dropped, available_hours, main_pool or []
    )
    warnings.extend(rebalance_warnings)

    # 第 12 条：排不满时长就从主线池继续补（放在回退重排之后，先保证比例再补量）
    candidates = _fill_budget(candidates, budget, main_pool or [], warnings)

    return _sort_candidates(candidates), warnings


def _dedupe(candidates: list[Candidate], warnings: list[str]) -> list[Candidate]:
    """同一个 src 只留一条（模型经常把同一个任务重复输出）。"""
    seen: set[str] = set()
    out: list[Candidate] = []
    for t in candidates:
        if t.src:
            if t.src in seen:
                warnings.append(f"去掉重复任务「{t.title}」（同一个来源已排过）")
                continue
            seen.add(t.src)
        out.append(t)
    return out


def _trim_by_count(
    candidates: list[Candidate], warnings: list[str]
) -> tuple[list[Candidate], list[Candidate]]:
    """条数超限 → 按主线优先裁剪（保留主线，丢后路/复习）。"""
    limit = config.MAX_TASKS_PER_DAY
    if len(candidates) <= limit:
        return candidates, []

    rank = {"main": 0, "review": 1, "side": 2}
    order = sorted(
        range(len(candidates)),
        key=lambda i: (
            rank[mdio.group_of(candidates[i].direction, candidates[i].task_type)],
            i,
        ),
    )
    keep_idx = set(order[:limit])
    kept = [c for i, c in enumerate(candidates) if i in keep_idx]
    dropped = [c for i, c in enumerate(candidates) if i not in keep_idx]
    if dropped:
        warnings.append(f"任务超过 {limit} 条，已裁剪：" + "、".join(c.title for c in dropped))
    return kept, dropped


def _trim_by_budget(
    candidates: list[Candidate], budget: int, warnings: list[str]
) -> tuple[list[Candidate], list[Candidate]]:
    """总时长超出可用时长 → 从末尾裁剪（末尾 = 后路/复习，主线优先保住）。"""
    kept: list[Candidate] = []
    dropped: list[Candidate] = []
    used = 0
    for c in candidates:
        if used + c.minutes <= budget:
            kept.append(c)
            used += c.minutes
        else:
            dropped.append(c)
    if dropped:
        warnings.append(
            f"超出今日可用时长（{budget} 分钟），已裁剪："
            + "、".join(c.title for c in dropped)
        )
    return kept, dropped


def _apply_rebalance(
    candidates: list[Candidate],
    dropped: list[Candidate],
    available_hours: float,
    main_pool: list[Candidate],
) -> tuple[list[Candidate], list[str]]:
    """第 9 条：主线占比 < 50% → 用备胎池里的主线任务换掉后路任务。"""
    main = [c for c in candidates if c.direction in config.MAIN_DIRECTIONS]
    others = [c for c in candidates if c.direction not in config.MAIN_DIRECTIONS]
    main, others, warnings = rebalance_main(
        main, others, main_pool, int(round(available_hours * 60))
    )
    return main + others, warnings


def _fill_budget(
    candidates: list[Candidate],
    budget: int,
    main_pool: list[Candidate],
    warnings: list[str],
) -> list[Candidate]:
    """第 12 条：时长没排满 → 从主线备胎池补任务，直到用满或池子空。

    模型经常只排一两条就走人（实测提示词里写"要用满"不管用），所以走和 rebalance_main
    同一套办法：只拿文档里真实存在的未完成任务补位，绝不编造。
    模型给的一条都没通过校验（candidates 为空）时也照样补——文档里有活就得排出来，
    否则"文件即真源"就白设计了。补进来的全是主线，占比自然满足。
    """
    used = sum(c.minutes for c in candidates)
    if used >= budget - config.FILL_GAP_MINUTES:
        return candidates

    used0 = used
    used_src = {c.src for c in candidates if c.src}
    out = list(candidates)
    added: list[Candidate] = []
    for c in main_pool:
        if not c.src or c.src in used_src:
            continue
        if len(out) >= config.MAX_TASKS_PER_DAY:
            break
        if used + c.minutes > budget:
            continue
        out.append(c)
        used_src.add(c.src)
        added.append(c)
        used += c.minutes
    if added:
        head = (
            f"模型没给出可用任务，已按文档顺序补入 {len(added)} 条主线任务："
            if used0 == 0
            else f"今日只排了 {used0} 分钟（可用 {budget} 分钟），已从主线文档补入："
        )
        warnings.append(head + "、".join(c.title for c in added))
    return out


def rebalance_main(
    main_tasks: list[Candidate],
    side_tasks: list[Candidate],
    main_pool: list[Candidate],
    budget: int,
) -> tuple[list[Candidate], list[Candidate], list[str]]:
    """主线占比不足时，丢弃后路任务、补进未排的主线任务。

    纯函数（不碰文件、不调模型），方便单测。
    输入：已排主线、已排后路（含复习）、主线备胎池（文档里未完成的主线任务）、可用分钟。
    输出：(主线列表, 后路列表, 警告)。
    规则：主线已无待办 → 不再补位，直接丢后路并提示"请先补规划文档"，绝不编造主线任务。
    """
    warnings: list[str] = []
    main_tasks = list(main_tasks)
    side_tasks = list(side_tasks)
    used_src = {t.src for t in main_tasks}
    pool = [c for c in main_pool if c.src and c.src not in used_src]

    def main_minutes() -> int:
        return sum(t.minutes for t in main_tasks)

    def total_minutes() -> int:
        return main_minutes() + sum(t.minutes for t in side_tasks)

    def ratio_ok() -> bool:
        total = total_minutes()
        return total == 0 or main_minutes() / total >= config.MAIN_RATIO_MIN

    while side_tasks and not ratio_ok():
        if not pool:
            warnings.append(
                "主线已无待办，请先补规划文档（为保证主线优先，已丢弃后路任务）"
            )
            side_tasks = []
            break

        drop = side_tasks.pop()  # 从末尾丢后路，腾出时长
        if len(main_tasks) + len(side_tasks) >= config.MAX_TASKS_PER_DAY:
            continue
        add = pool.pop(0)  # 文档靠前的主线任务优先补
        if main_minutes() + add.minutes + sum(t.minutes for t in side_tasks) > budget:
            continue  # 塞不下就只丢不加，靠"丢后路"把比例提上来
        main_tasks.append(add)
        warnings.append(f"主线占比不足，已补入主线任务「{add.title}」并调整后路")

    return main_tasks, side_tasks, warnings


def _sort_candidates(candidates: list[Candidate]) -> list[Candidate]:
    """第 10 条：同方向按规划文档行号升序（保证"接着上一行推进"）。"""

    def key(c: Candidate):
        group = {"main": 0, "side": 1, "review": 2}[
            mdio.group_of(c.direction, c.task_type)
        ]
        parsed = mdio.parse_src(c.src)
        return (group, parsed[0] if parsed else "\uffff", parsed[1] if parsed else 0)

    return sorted(candidates, key=key)


# ---------------------------------------------------------------- 组装与总入口


def build_plan_tasks(
    candidates: list[Candidate], available_hours: float
) -> list[mdio.PlanTask]:
    """把候选任务变成可落盘的 PlanTask 列表。

    这里做 `（Nmin × K 次）` 的拆分（开发文档 6.5）：**代码决定当天排几次**，
    不让小模型自己决定。
      可排次数 = min(K, 剩余时长 // N, 剩余条数上限)
    """
    budget = int(round(available_hours * 60))
    used = 0
    tasks: list[mdio.PlanTask] = []

    # 分配顺序：先主线、再复习、最后后路——条数不够时优先保住复习，砍后路
    # （渲染成文件时仍按 主线/后路/复习 分组，见 mdio.render_plan）
    rank = {"main": 0, "review": 1, "side": 2}
    order = sorted(
        candidates,
        key=lambda c: rank[mdio.group_of(c.direction, c.task_type)],
    )

    for c in order:
        slots = config.MAX_TASKS_PER_DAY - len(tasks)
        if slots <= 0:
            break
        if c.repeat > 1:
            # 同一条任务可能排多次，src 相同——回写要数够 K 次才放行
            times = min(c.repeat, (budget - used) // c.minutes if c.minutes else 0, slots)
            times = max(times, 0)
        else:
            times = 1 if used + c.minutes <= budget else 0
        for _ in range(times):
            tasks.append(
                mdio.PlanTask(
                    line=0,
                    checked=False,
                    direction=c.direction,
                    title=c.title,
                    minutes=c.minutes,
                    task_type=c.task_type,
                    reason=c.reason,
                    src=c.src,
                )
            )
            used += c.minutes

    return tasks


def generate_plan(
    plan_dir: Path,
    mat: Materials,
    available_hours: float,
    directions: dict[str, str],
    on_step: Callable[[int, str], None] | None = None,
) -> PlanResult:
    """总入口：三步管线 + 代码闸门 + K 次拆分。

    输入：规划文档目录、素材、今日可用时长、文件名→方向 的映射、on_step（进度回调）。
    输出：PlanResult（任务列表 + 警告 + 截断/降级标记）。
    失败时：抛 AgentError（大模型不可用 / JSON 不合规），由 job 置 error。
    """
    result = PlanResult(truncated=mat.truncated, warnings=list(mat.warnings))
    notify = on_step or (lambda _step, _msg: None)

    # 第 1 步：进度分析。失败不阻断——用原始文档 + 计划直接进第 2 步
    notify(1, "正在分析进度…")
    snapshot = ""
    try:
        snapshot = analyze_progress(mat, available_hours)
    except AgentError as e:
        result.degraded = True
        result.warnings.append(f"进度分析失败，已降级为直接排任务：{e}")

    # 第 2 步：任务选择（失败重试一次，仍失败抛错）
    notify(2, "正在挑选任务…")
    raw, extra = select_tasks(mat, available_hours, snapshot)
    result.warnings.extend(extra)

    # 第 3 步：可行性自检（失败或返回空就用第 2 步结果，但必须让你看见）
    notify(3, "正在做可行性自检…")
    try:
        checked = self_check(mat, available_hours, snapshot, raw)
    except AgentError as e:
        result.warnings.append(f"可行性自检失败，直接采用候选结果：{e}")
    else:
        if checked:
            raw = checked
        else:
            result.warnings.append("可行性自检没有返回有效任务，已直接采用候选结果")

    # 第 4 步：代码闸门（永不失败）
    pool = collect_main_pool(plan_dir, directions)
    accepted, warnings = validate(plan_dir, raw, available_hours, directions, pool)
    result.warnings.extend(warnings)

    if not accepted:
        # 走到这里说明主线池也没得补了（_fill_budget 会先兜底），所以基本只剩"文档里真没有"
        if raw:
            result.warnings.append("模型给的任务一条都没通过校验（原因见上）")
        result.warnings.append("文档里没有可排的任务，请给规划文档里的任务补上（Nmin）时长标注")

    result.tasks = build_plan_tasks(accepted, available_hours)
    return result