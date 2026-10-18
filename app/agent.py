"""Agent 智能规划：提示词拼接、三步管线、调大模型、JSON 解析、硬校验闸门。

明确不做：不直接碰数据库（想法、方向标签、用哪家模型，都由 main.py 查好后传进来）。

墙外只暴露三个入口：
  collect_materials()  —— 把 profile / 规划文档 / 想法 / 历史计划拼成素材
  generate_plan()      —— 跑三步管线 + 硬校验，返回最终任务列表
  call_llm()           —— 裸调用大模型（也方便单独调试）
"""

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import config
import httpx
from app import mdio
from app import reverse_pick

# ---------------------------------------------------------------- token 记账旁路

# 记账是**旁路**：agent 不碰数据库（分层纪律），所以这里只留一个钩子，由 main.py 在
# 启动时注册一个写库函数。钩子没注册 / 抛异常都只吞掉——模型都调完了，记账失败
# 绝不能把已经成功的功能搞挂。
_USAGE_SINK: Callable[[dict], None] | None = None

# 当前这次调用算"什么场景"。用 contextvar 而不是参数，是因为 scene 要一路穿过
# call_llm_json → 三步管线 → 拆解/对话，中途不想给每个函数签名加一个参数；
# contextvar 在各自线程里独立，后台 job 线程也照样能拿到自己那份（generate_plan
# 内部自己 with scene("生成") 就行）。
_SCENE: ContextVar[str] = ContextVar("llm_scene", default="其他")


def set_usage_sink(fn: Callable[[dict], None] | None) -> None:
    """注册 token 记账函数（main.py 启动时调一次；传 None 取消）。"""
    global _USAGE_SINK
    _USAGE_SINK = fn


@contextmanager
def scene(name: str) -> Iterator[None]:
    """把后续的模型调用标记成某个场景（生成 / 对话 / 拆解 / 测试）。

    用法：`with agent.scene("对话"): reply = agent.chat_reply(...)`。
    只是给账本打个标签，不影响任何行为；退出时恢复上一层。
    """
    token = _SCENE.set(name)
    try:
        yield
    finally:
        _SCENE.reset(token)


def _emit_usage(resp: dict, llm: "LLMConfig", json_mode: bool) -> None:
    """把响应里的 usage 交给记账钩子。任何异常吞掉（旁路不许影响主流程）。"""
    sink = _USAGE_SINK
    if sink is None:
        return
    try:
        usage = resp.get("usage") or {}
        if not isinstance(usage, dict) or not usage:
            return  # 对面没回 usage（老接口/中转站常见）→ 不记，绝不瞎估
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or (prompt + completion))
        pin, pout = config.token_price(llm.model)
        cost = (prompt * pin + completion * pout) / 1_000_000
        sink(
            {
                "day": date.today().isoformat(),
                "scene": _SCENE.get(),
                "model": llm.model,
                "json_mode": json_mode,
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": total,
                "cost": round(cost, 6),
            }
        )
    except Exception:  # noqa: BLE001 —— 旁路，任何失败都不能外泄
        pass

# ---------------------------------------------------------------- 异常


class AgentError(Exception):
    """大模型调用 / JSON 解析失败。main.py 捕获后把中文原因给页面。"""


# ---------------------------------------------------------------- 数据结构


@dataclass
class Materials:
    """送进提示词的素材（全部是纯文本）。"""

    profile: str = ""
    docs: str = ""
    docs_note: str = ""  # 这次送的是"全文"还是"摘要"的说明，只对话场景填
    notes: str = ""
    history: str = ""
    truncated: bool = False  # 是否因超限截断过
    warnings: list[str] = field(default_factory=list)
    extra_request: str = ""  # 今日附加要求（来自对话协商），空 = 没有
    target_day: str = ""  # 本次排的日期（YYYY-MM-DD）；空则按今天算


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


@dataclass(frozen=True)
class LLMConfig:
    """一次模型调用要用的三样东西：接口地址 + 模型名 + Key。

    三家（GLM / DeepSeek / 中转站）都走 OpenAI 兼容协议，所以凑齐这三样就能换模型，
    调用代码一行不用动。frozen：配置要跟着请求穿到后台线程里，冻住就不会被半路改掉。
    api_key 不参与 repr —— 免得它被打印进报错日志。
    """

    base_url: str
    model: str
    api_key: str = field(repr=False)


def default_llm() -> LLMConfig:
    """没显式指定模型时用哪个：config 里的 GLM 预设（也就是改动前的老行为）。

    只给裸调模型（call_llm）和自测用；正式链路一律由 main.py 从数据库取配置传进来。
    """
    preset = config.LLM_PRESETS[config.DEFAULT_LLM_PROVIDER]
    return LLMConfig(
        base_url=preset["base_url"],
        model=preset["model"],
        api_key=config.env_api_key(config.DEFAULT_LLM_PROVIDER),
    )


@dataclass
class PlanResult:
    """generate_plan 的产物。"""

    tasks: list[mdio.PlanTask] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    truncated: bool = False
    degraded: bool = False  # 第 1 步失败、退了级


# ---------------------------------------------------------------- 素材收集


def _compress_doc(text: str) -> str:
    """把一份路线文档压成"骨架"：只留标题行、checkbox 任务行、引言(>)行。

    为什么能这么砍：模型排任务时只会从 `- [ ]（Nmin）` 这类行里挑（见 FORMAT_RULES），
    纯散文段落/说明表格对它挑任务没用。砍掉能省一大截 token，且腾出的预算能让
    "最近 7 天历史"重新塞进提示词（治"长期记忆白给"）。
    安全边界：这只压"喂给模型看的那份副本"；回写打勾、校验找行号都读磁盘真实文件，
    不受这里影响（模型给的行号本来也不可信，validate 按任务名回捞真行号）。
    """
    kept: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if (
            s.startswith("#")          # 标题：保留阶段结构（### C1 · 工程化基座）
            or s.startswith("- [")     # checkbox 任务行：模型要挑的就是它
            or s.startswith(">")       # 引言：定位/周投入/教学模式摘要等
        ):
            kept.append(line)
    return "\n".join(kept)


def collect_materials(
    plan_dir: Path,
    note_texts: list[str],
    note_ids: list[int] | None = None,
    target_day: str = "",
) -> Materials:
    """收集提示词素材。

    输入：规划文档目录、想法列表（新的在前）、想法编号（可选，与 note_texts 一一对应）、
         目标日期（要排哪一天，空则按今天算）。
    输出：Materials。
    超 MAX_INPUT_CHARS 时按优先级截断：先裁历史计划 → 想法只留最近 30 条；
    **规划文档永不截断**（进度信息不能丢）。
    note_ids 只有对话场景才传：模型要能说"改第 3 条想法"，就必须看到编号。
    target_day 决定"回顾哪几天"——只看目标日期**之前**的，不含当天、更不含之后。
    """
    mat = Materials()
    mat.target_day = target_day or date.today().isoformat()

    if not config.PROFILE_FILE.exists():
        mat.warnings.append("未找到 profile.md，规划质量会下降（请从 profile.example.md 复制一份）")
    mat.profile = mdio.read_profile()

    def _doc_body(p: Path) -> str:
        raw_text = p.read_text(encoding="utf-8")
        return _compress_doc(raw_text) if config.COMPRESS_DOCS_FOR_PROMPT else raw_text

    mat.docs = "\n\n".join(
        f"### 文件：{p.name}\n\n{_doc_body(p)}"
        for p in mdio.scan_docs(plan_dir)
    )

    notes = note_texts[: config.KEEP_RECENT_NOTES]
    if len(note_texts) > len(notes):
        mat.truncated = True
    if note_ids is None:
        mat.notes = "\n".join(f"- {t}" for t in notes) or "（还没有想法）"
    else:
        # 对话场景：带上编号，模型才指代得了"第 3 条想法"
        mat.notes = (
            "\n".join(f"- [id={i}] {t}" for i, t in zip(note_ids, notes)) or "（还没有想法）"
        )

    # 历史计划：只取目标日期及以前的（不含之后），按日期倒序，超限从最旧的一天开始丢。
    # 用 <= 而不是 <：目标日期就是今天时，取值和改动前完全一致（原来的 list_plan_dates()[:7]）；
    # 绝不能取"之后"的——那是自己排给自己的未来，当历史喂给模型纯属噪声。
    trim_history(mat)
    if mat.truncated:
        mat.warnings.append("素材过多，已截断历史计划")
    return mat


def _strip_synthetic_picks(text: str) -> str:
    """把历史计划里"今日一题"合成任务及其"选题依据"理由行剔掉，别喂给模型。

    不滤的话：昨天那条合成选题进了【历史计划】，模型今天会照猫画虎"自己编一条今日一题"
    ——它没有合法 src，validate 一律拒（"这条任务在文件里已不存在"），白白刷警告。
    合成选题由代码在 validate 之后注入，本就不该走模型的选任务那条路。
    """
    keep = [
        ln for ln in text.splitlines()
        if REVERSE_PICK_MARK not in ln and REVERSE_PICK_REASON_MARK not in ln
    ]
    return "\n".join(keep)


def trim_history(mat: Materials) -> None:
    """按当前的 mat.docs 裁"最近 N 天计划"：超 MAX_INPUT_CHARS 就从最旧的一天开始丢。

    为什么单独拎出来：以前这段是写在 collect_materials 里的，用的是全量文档长度——
    6 份文档 3.2 万字符已经超过 MAX_INPUT_CHARS(3 万)，导致**历史计划天天被裁成空**，
    模型的长期记忆等于白给。对话场景把文档换成摘要后（见 build_chat_docs），
    预算空出来一大截，得按新的文档长度重算一次，历史才留得住。
    """
    days = [d for d in mdio.list_plan_dates() if d <= mat.target_day][: config.HISTORY_DAYS]
    histories = [_strip_synthetic_picks(mdio.read_plan(d) or "") for d in days]
    while histories and _total_len(mat, histories) > config.MAX_INPUT_CHARS:
        histories.pop()  # 丢掉最旧的一天
        mat.truncated = True
    mat.history = "\n\n".join(histories) or "（还没有历史计划）"


def build_chat_docs(
    question: str, plan_dir: Path, directions: dict[str, str] | None = None
) -> tuple[str, str]:
    """对话场景按问题挑文档：点到的给全文，没点到的只给一行摘要。

    输入：本轮问题、规划文档目录、文件名 → 方向 映射（没有就按文件名猜）。
    输出：(要送进提示词的文档正文, 一句话说明这次给了全文还是摘要)。

    为什么挑而不是全量送：素材全量送时每问一句要发 4 万字符（6 份文档 3.2 万 +
    全局设置 0.6 万），聊 3 句就顶一次完整生成。而提问的指向性很强——
    "为什么没排逆向"里带方向词、"爬虫学习路线里那条"里带文件名，点到谁给谁就够；
    都没点到才退回各文档的进度摘要（配合【今天的计划】+ 硬约束，够回答"占比"类问题）。
    """
    directions = directions or {}
    guessed = mdio.guess_direction(question)
    picked = []
    for path in mdio.scan_docs(plan_dir):
        direction = directions.get(path.name) or mdio.guess_direction(path.name)
        # 命中两条路：问题里的方向词对上这份文档的方向，或者问题里直接提了文件名
        if (guessed != config.DEFAULT_DIRECTION and direction == guessed) or path.stem in question:
            picked.append(path)

    if not picked:
        return mdio.doc_digest(plan_dir, directions), "（问题点到了：无。以下是各文档的进度摘要，不是全文）"

    body = "\n\n".join(
        f"### 文件：{p.name}\n\n{p.read_text(encoding='utf-8')}" for p in picked
    )
    return body, f"（问题点到了：{'、'.join(p.name for p in picked)}。以下只送这几份的全文）"


def _total_len(mat: Materials, histories: list[str]) -> int:
    """估算拼进提示词的字符总量。"""
    return (
        len(mat.profile)
        + len(mat.docs)
        + len(mat.notes)
        + len(mat.extra_request)
        + sum(len(h) for h in histories)
    )


# ---------------------------------------------------------------- 调大模型


def _llm_payload(model: str, messages: list[dict], json_mode: bool, base_url: str = "") -> dict:
    """组装 chat/completions 请求体（单独成函数，__main__ 里直接测）。

    v1.20：思考型模型（deepseek-v4 系）的思考与正文共享 max_tokens，
    4095 全被思考吃掉 → content 为空 → JSON 解析必败（实测 reasoning_tokens=4095）。
    命中 config.LLM_THINKING_OFF 的模型带 thinking=disabled；
    命中 config.LLM_MAX_TOKENS_BY_MODEL 的把预算提到 8192 兜底。

    v1.24：百炼(DashScope)的 Qwen3 系是混合思考模型，长 prompt 下光思考就几十秒 →
    生成第 2 步超时。它认的是 enable_thinking:false（不是方舟那套 thinking 字段），
    实测同一条 prompt 21.4s→2.1s。故对命中 LLM_HOST_THINKING_OFF 主机的请求下发该字段。
    """
    payload: dict = {
        "model": model,
        "messages": messages,
        "temperature": 0.3,  # 规划类任务要稳定，不要发散
        "max_tokens": config.LLM_MAX_TOKENS,  # 显式给足输出上限，否则长回答会被 GLM 默认值腰斩
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if any(s in model for s in config.LLM_THINKING_OFF):
        payload["thinking"] = {"type": "disabled"}
    if base_url and any(h in base_url for h in config.LLM_HOST_THINKING_OFF):
        payload["enable_thinking"] = False  # DashScope 专有：关 Qwen3 思考，实测快 10 倍
    if base_url and any(h in base_url for h in config.LLM_HOST_THINKING_OBJECT_OFF):
        payload["thinking"] = {"type": "disabled"}  # 商汤全系关思考（生成要快而稳，实测开思考会超时）
    if any(s in model for s in config.LLM_MODELS_FIXED_TEMP):
        # 仅 kimi-k3 这类只接受 temperature=1 的模型锁 1；glm-5.2 等保持默认 0.3。
        # 发 0.3 给 kimi-k3 会 HTTP 400 "field Temperature invalid, only 1 is allowed"（实测）。
        payload["temperature"] = 1.0
    for key, cap in config.LLM_MAX_TOKENS_BY_MODEL.items():
        if key in model:
            payload["max_tokens"] = cap
            break
    return payload


def call_llm(messages: list[dict], json_mode: bool = True, llm: LLMConfig | None = None) -> str:
    """调用大模型（OpenAI 兼容协议），返回正文文本。

    输入：messages、是否强制 JSON、用哪套模型配置（空则用 config 里的 GLM 预设）。
    输出：模型返回的字符串。
    失败时：统一抛 AgentError（超时 / HTTP 错误 / 未配 Key）。
    """
    llm = llm or default_llm()
    if not llm.api_key:
        raise AgentError(
            f"未配置「{llm.model}」的 API Key：请点页面右上角【模型】填一下，"
            "或在 .env 里配置对应的环境变量（如 SENSENOVA_API_KEY）"
        )

    payload = _llm_payload(llm.model, messages, json_mode, llm.base_url)

    try:
        resp = httpx.post(
            # 中转站给的地址常带结尾斜杠，这里统一去掉，免得拼出 //chat/completions
            f"{llm.base_url.rstrip('/')}/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {llm.api_key}"},
            timeout=config.LLM_TIMEOUT,
        )
        resp.raise_for_status()
    except httpx.TimeoutException:
        raise AgentError("大模型调用失败：超时，请重试")
    except httpx.HTTPStatusError as e:
        raise AgentError(f"大模型返回错误：HTTP {e.response.status_code} {e.response.text[:200]}")
    except httpx.HTTPError as e:
        raise AgentError(f"大模型调用失败：{e}")

    data = resp.json()
    _emit_usage(data, llm, json_mode)  # 旁路记账：对面回 usage 才记，记不上不影响正文
    return data["choices"][0]["message"]["content"]


def list_models(llm: LLMConfig) -> list[str]:
    """问服务商有哪些可用模型（OpenAI 兼容的 GET {base_url}/models）。

    输入：一套模型配置（地址 + Key）。
    输出：模型 id 列表；带 status 字段的（火山方舟有）顺手剔掉已下线的。
    失败时：统一抛 AgentError。
    """
    if not llm.api_key:
        raise AgentError("未配置 API Key：请点页面右上角【模型】填一下")

    try:
        resp = httpx.get(
            f"{llm.base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {llm.api_key}"},
            timeout=config.LLM_TIMEOUT,
        )
        resp.raise_for_status()
    except httpx.TimeoutException:
        raise AgentError("拉取模型列表失败：超时")
    except httpx.HTTPStatusError as e:
        raise AgentError(f"拉取模型列表失败：HTTP {e.response.status_code} {e.response.text[:200]}")
    except httpx.HTTPError as e:
        raise AgentError(f"拉取模型列表失败：{e}")

    models: list[str] = []
    for item in resp.json().get("data") or []:
        if not isinstance(item, dict):
            continue
        mid = item.get("id")
        # 火山方舟会给 status（Shutdown / Retiring 表示快下线了），别的家没这个字段
        if not mid or item.get("status") in ("Shutdown", "Retiring"):
            continue
        models.append(str(mid))
    return models


RE_JSON_FENCE = re.compile(r"```(?:json)?", re.IGNORECASE)


def _slice_braces(text: str) -> str:
    """取第一个 `{` 到最后一个 `}` 之间的内容。

    模型常把 JSON 包在 ```json 围栏里、前后再接一句话（"好的，我来回答：…以上。"），
    这时直接 json.loads 会失败——按花括号切一刀就能救回来。
    """
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if 0 <= start < end else ""


def _loads_json_obj(text: str) -> dict | None:
    """尽力把模型输出落成 dict，要求顶层是对象；都失败返回 None。

    先剥围栏试一次，不行再按花括号切一刀试——实测 glm-4-flash 这两种脏输出都出现过，
    解析不出来就会把整段 JSON 当回复显示给用户，所以这里必须兜住。
    """
    text = (text or "").strip()
    for candidate in (RE_JSON_FENCE.sub("", text).strip(), _slice_braces(text)):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return None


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


def call_llm_json(messages: list[dict], llm: LLMConfig) -> dict:
    """要求模型返回 JSON；解析失败自动重试 LLM_RETRY 次，仍失败抛 AgentError。"""
    last = ""
    for _ in range(config.LLM_RETRY + 1):
        last = call_llm(messages, json_mode=True, llm=llm)
        data = parse_json_reply(last)
        if data is not None:
            return data
    raise AgentError(f"大模型返回的不是合法 JSON：{last[:200] or '（模型回了空内容）'}")


# ---------------------------------------------------------------- 提示词

# 需求 7.4 的 11 条硬约束，逐条列进提示词。
# 清单类文字（方向、周配额）从 config 拼——理由同下面的 DIRECTION_HINT：
# 方向与配额只在 config.py 维护一份，改了配置提示词跟着变，不会两处漂掉。
_MAIN_PHRASE = "+".join(config.MAIN_DIRECTIONS)  # 爬虫+逆向
_QUOTA_LINE = "、".join(f"{k} {v / 60:g}h" for k, v in config.WEEKLY_QUOTA.items())
_QUOTA_TOTAL_H = sum(config.WEEKLY_QUOTA.values()) / 60

HARD_CONSTRAINTS = f"""1. 主线每天必须出现，且主线（{_MAIN_PHRASE}）时长 ≥ 总时长的 50%
2. 主线优先排，后路填充剩余时间
3. 按周配额分配时间：{_QUOTA_LINE}（合计 {_QUOTA_TOTAL_H:g}h/周）。当天时长不足时按比例压缩，但主线占比不得低于 50%；时间多出来优先给主线
4. 主线内部：爬虫是主干，逆向是纵深——爬虫遇到 JS 加密/风控就往逆向钻，钻完回来继续爬
5. 主线按文档行号顺序连续推进——从最靠前的未完成任务往后顺延，接着最近在做/没做完的继续，绝不跳过更靠前的未完成项去排更靠后的（收尾/验收类任务必须等前置都完成才排），不要每天换新主题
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
- **主线必须按文档行号顺序顺延**：每个方向从"最靠前的未完成项"开始往后挑，**绝不跳过更靠前的未完成任务去挑更靠后的**（尤其不要越过中间任务直接排"里程碑/验收"这类收尾项——收尾项必须等它前面的任务都完成了才轮到）。例：W1D1、W1D2 已完成，就排 W1D3，不能直接排 W2D2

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

# 进度快照的分节：清单来自 config.ALL_DIRECTIONS（主线在前），说明来自 config.DIRECTION_NOTES。
# 第一个方向（主线之首）给详细模板，其余方向写「同上」（config 里有注就带上注）。
_STEP1_SECTIONS = "\n".join(
    f"【{d}】"
    + (
        "现在在第几阶段/哪一条（给出 文件名:行号）；最近在做什么；下一步该做什么（给出 文件名:行号）"
        if i == 0
        else (f"同上（{config.DIRECTION_NOTES[d]}）" if d in config.DIRECTION_NOTES else "同上")
    )
    for i, d in enumerate(config.ALL_DIRECTIONS)
)

STEP1_TASK = f"""请输出一份「进度快照」，纯文本（不要 JSON），按下面结构写，尽量简短：

{_STEP1_SECTIONS}
【最近 7 天没做完的】列出标题 + 出处，标注哪些该顺延
【该复习的】从最近 7 天已完成任务里挑 1~2 项隔了几天没碰的（标题 + 一句话理由）"""

# 后路方向拼成「网安渗透、AI Agent、数据开发（主线下游，优先）」——短注在 config 里维护
_SIDE_PHRASE = "、".join(
    f"{d}（{config.SIDE_DIRECTION_NOTES[d]}）" if d in config.SIDE_DIRECTION_NOTES else d
    for d in config.SIDE_DIRECTIONS
)

STEP2_SYSTEM = (
    f"你是学习调度员，负责给一个主线是{'+'.join(config.MAIN_DIRECTIONS)}、后路是{_SIDE_PHRASE}的学习者排今天的学习任务。"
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
9. 有没有【今日附加要求】？有的话，在不违反上面硬约束的前提下，是否已经尽量满足它？

只输出修正后的 JSON（结构同前，不要解释）。"""

# 对话协商产出的"今日附加要求"，拼进第 2、3 步提示词
REQ_HEADER = "【今日附加要求】（用户在对话中确认的临时调整，在不违反下面硬约束的前提下优先满足）"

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
    # 附加要求紧挨"今日可用时长"往上放：parts 拼在 task 之后，搁最尾会被当背景忽略，
    # 放这儿第 2 步挑任务、第 3 步复核时都能看见
    if mat.extra_request and step in (2, 3):
        parts.append(f"{REQ_HEADER}\n{mat.extra_request}")
    if step in (2, 3):
        # 日期锚点：提示词里十几处写着"今天"，这条声明统一改口，避免为改文案动到已调优的措辞
        parts.append(
            f"【本次排的日期】\n{mat.target_day}"
            f"（正在为这一天排计划；下面出现的「今日」「今天」「当天」都指 {mat.target_day}）"
        )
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


def analyze_progress(mat: Materials, hours: float, llm: LLMConfig) -> str:
    """第 1 步：进度分析。失败由调用方退级处理（记 degraded）。"""
    out = call_llm(build_prompt(1, mat, hours), json_mode=False, llm=llm).strip()
    if not out:
        # v1.20：空正文不再静默通过——思考型模型被截断时会回空，快照空了第 2 步只能瞎排
        raise AgentError("模型返回了空内容（没吐出进度分析正文）")
    return out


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


def select_tasks(
    mat: Materials, hours: float, snapshot: str, llm: LLMConfig
) -> tuple[list[Candidate], list[str]]:
    """第 2 步：任务选择。失败重试一次后仍失败 → 抛 AgentError。"""
    data = call_llm_json(build_prompt(2, mat, hours, snapshot=snapshot), llm)
    warned = data.get("_warnings") or []
    return _to_candidates(data), list(warned)


def self_check(
    mat: Materials, hours: float, snapshot: str, candidates: list[Candidate], llm: LLMConfig
) -> list[Candidate]:
    """第 3 步：可行性自检。失败则直接用第 2 步结果（不阻断）。"""
    payload = json.dumps(
        {"tasks": [c.__dict__ for c in candidates]}, ensure_ascii=False, indent=1
    )
    data = call_llm_json(
        build_prompt(3, mat, hours, snapshot=snapshot, candidates=payload), llm
    )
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

        # 2. 解析 src 指向的真实条目（带上任务名当 hint：行号手滑时还能按名字找回来，见需求 6.1）
        doc_task, reason = mdio.resolve_doc_ref(plan_dir, t.src, t.title)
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

    # 第 9 条：防遗忘复习。模型十次有八次想不起来，所以代码兜底（见 _fill_review）。
    # **必须排在补量之前**：_fill_budget 会把额度吃到精确满，复习就再也挤不进来了——
    # 实测就是这么丢掉复习的（4 条主线正好 240 分钟，一条复习都没有）。
    candidates = _fill_review(candidates, budget, warnings)

    # 治跳步：先顺延（把越级挑的换回最靠前的未完成项），再补量——顺序不能反，
    # 否则顺延掉越级任务后没东西补，会欠时长（实测 120/180）。
    candidates = _enforce_order(candidates, main_pool or [], warnings)

    # 第 12 条：排不满时长就从主线池继续补（放在最后，把剩下的额度用满；补的全是主线，占比只会升）
    candidates = _fill_budget(candidates, budget, main_pool or [], warnings)

    return _sort_candidates(candidates), warnings


def _enforce_order(
    candidates: list[Candidate], main_pool: list[Candidate], warnings: list[str]
) -> list[Candidate]:
    """代码级强制主线按文档行号顺延（治"跳步"，呼应"代码决定不赌模型"）。

    只动主线新学任务，不碰复习/后路。对每个主线方向：模型挑了 K 条，
    就应是该方向"最靠前的 K 个未完成项"；若它跳过了更靠前的，就顺延回最靠前的 K 个。
    main_pool 是"未完成且有(Nmin)的主线任务"，天然按文档顺序，取其前 K 个即正确答案。
    """
    if not config.ENFORCE_TASK_ORDER:
        return candidates

    # 每个方向的未完成主线，按真实行号升序
    pool_by_dir: dict[str, list[Candidate]] = {}
    for p in main_pool:
        pool_by_dir.setdefault(p.direction, []).append(p)
    for lst in pool_by_dir.values():
        lst.sort(key=lambda p: p.doc_line or 0)

    result = list(candidates)
    for direction in config.MAIN_DIRECTIONS:
        picked = [
            c for c in result
            if c.direction == direction and c.task_type != "复习"
        ]
        undone = pool_by_dir.get(direction, [])
        if not picked or not undone:
            continue
        should = undone[: len(picked)]  # 该方向本该挑的最靠前的 K 个
        if {c.doc_line for c in picked} == {s.doc_line for s in should}:
            continue  # 已经是顺序正确的，不动
        skipped = [c.title for c in picked if c.doc_line not in {s.doc_line for s in should}]
        promoted = [s.title for s in should if s.doc_line not in {c.doc_line for c in picked}]
        warnings.append(
            f"顺序修正[{direction}]：检测到跳过更靠前的未完成任务，"
            f"已顺延为「{'、'.join(promoted)}」（把「{'、'.join(skipped)}」往后挪）"
        )
        result = [c for c in result if c not in picked] + list(should)
    return result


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
            f"超出可用时长（{budget} 分钟），已裁剪："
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
            else f"只排了 {used0} 分钟（可用 {budget} 分钟），已从主线文档补入："
        )
        warnings.append(head + "、".join(c.title for c in added))
    return out


def _fill_review(
    candidates: list[Candidate], budget: int, warnings: list[str]
) -> list[Candidate]:
    """第 9 条兜底：模型没排复习时，代码自己补一条。

    为什么必须代码兜底：复习是小模型最容易漏的一条硬约束，而它恰恰是"这份计划有没有在
    思考"的分水岭——一堆新学任务堆在一起，跟按文档顺序抄没区别。
    只在模型一条复习都没排时补（它排了就不抢）；补的是最近几天做完、已经隔了
    REVIEW_GAP_DAYS 天没碰的任务，时长取 REVIEW_MINUTES 下限。
    """
    if any(c.task_type == "复习" for c in candidates):
        return candidates
    if len(candidates) >= config.MAX_TASKS_PER_DAY:
        return candidates

    picked = _pick_review()
    used = sum(c.minutes for c in candidates)
    if picked is None or used + picked.minutes > budget:
        return candidates

    # 护栏：加进来会动占比，加完仍须满足第 1 条。
    # 注意占比是**按方向**算的（见 _apply_rebalance），所以复习条自己的分钟也要计入——
    # 复习「爬虫」的任务本身就是主线内容，不该被当成"非主线"。
    main_min = sum(c.minutes for c in candidates if c.direction in config.MAIN_DIRECTIONS)
    if picked.direction in config.MAIN_DIRECTIONS:
        main_min += picked.minutes
    if main_min < (used + picked.minutes) * config.MAIN_RATIO_MIN:
        return candidates

    warnings.append(f"模型没排复习，已补入「{picked.title}」（{picked.minutes} 分钟）")
    return candidates + [picked]


def _pick_review() -> Candidate | None:
    """从最近做完的任务里挑一条最该复习的。

    输出：Candidate（`src=None`、`task_type="复习"`，走复习豁免，不参与回写）；没合适的返回 None。
    只看今天及以前的计划（未来的代表"打算做"，不算数）。
    排序：主线优先（爬虫/逆向是主干），同一条线上挑**最久没碰**的。
    """
    today = date.today()
    last_done: dict[str, tuple[str, str]] = {}  # 标题 -> (最近完成日, 方向)
    for day in (d for d in mdio.list_plan_dates() if d <= today.isoformat()):
        for t in mdio.parse_plan(mdio.read_plan(day) or ""):
            # 日期是倒序的，第一条即最近一次完成；复习任务本身不再套娃
            if t.checked and t.title not in last_done and not t.title.startswith("复习"):
                last_done[t.title] = (day, t.direction)

    forgotten = [
        (title, day, direction)
        for title, (day, direction) in last_done.items()
        if (today - date.fromisoformat(day)).days >= config.REVIEW_GAP_DAYS
    ]
    if not forgotten:
        return None

    forgotten.sort(key=lambda x: (x[2] not in config.MAIN_DIRECTIONS, x[1]))
    title, day, direction = forgotten[0]
    gap = (today - date.fromisoformat(day)).days
    return Candidate(
        title=f"复习：{title}",
        direction=direction,
        minutes=config.REVIEW_MINUTES[0],
        task_type="复习",
        reason=f"{gap} 天没碰了，挑一条防遗忘",
    )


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
        # src 行号改用 validate 按任务名找回的真行号（doc_line）——模型给的行号是猜的
        #（提示词里的文档不带行号），实测会猜到空行上（v4.20：猜 :36、真身 :76）
        if c.doc_line:
            parsed = mdio.parse_src(c.src)
            if parsed:
                c.src = f"{parsed[0]}:{c.doc_line}"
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


def _day_from_str(s: str) -> date:
    """把 YYYY-MM-DD 安全解析成 date；空/格式错都回退到今天。"""
    try:
        return date.fromisoformat(s) if s else date.today()
    except ValueError:
        return date.today()


# 合成"今日一题"任务的固定前缀：dedup / 历史过滤 / 落盘判定都靠这两个标记认出它，
# 集中在这儿免得字符串散在多处漂移（改一个忘了改另一个就出隐蔽 bug）。
REVERSE_PICK_MARK = "今日一题"
REVERSE_PICK_REASON_MARK = "选题依据"


def _reverse_pick_candidate(target_day: str) -> Candidate | None:
    """升级 B：算出目标日的"今日一题"，包成一条 src=None 的合成候选。

    src=None 是刻意的：这条不是路线文档里的某个里程碑，而是每天重复的练手题，
    勾它不该回写去把路线里那一行永久划掉。完成与否由 已做.xlsx 台账单独记。
    取不到候选（题库刷空）返回 None，由调用方给中文警告。
    """
    res = reverse_pick.pick_daily(
        _day_from_str(target_day), config.REVERSE_CATALOG_PATH, config.REVERSE_DONE_PATH
    )
    p = res["picked"]
    if not p:
        return None
    day = _day_from_str(target_day)
    # 预留时长按难度档走：工作日恒 easy、周末恒 hard（target_band 已把难度绑死星期）
    pick_min = (
        config.REVERSE_PICK_MINUTES_HARD
        if reverse_pick.target_band(day) == "hard"
        else config.REVERSE_PICK_MINUTES_EASY
    )
    algo = p["algo"]
    algo_short = (algo[:20] + "…") if len(algo) > 20 else algo
    title = f"{REVERSE_PICK_MARK}·{p['name']}｜{p['diff']}｜{algo_short}｜{p['url']}"
    reason = f"{REVERSE_PICK_REASON_MARK}：" + "；".join(res["hit_rules"])
    return Candidate(
        title=title,
        direction="逆向",
        minutes=pick_min,
        task_type="新学",
        reason=reason,
        src=None,
        doc_line=0,
    )


def reverse_pick_task(target_day: str) -> mdio.PlanTask | None:
    """给对话的 reverse.swap 用：算出目标日的新「今日一题」，包成一条待插入的 PlanTask。

    复用 _reverse_pick_candidate（与一键生成同一套标题/时长/理由/mark 口径，绝不分叉），
    只是把 Candidate 落成能直接写进今日计划的 PlanTask。拿不到候选（题库刷空）返回 None。
    只构造对象、不碰文件——写盘（删旧插新）在 main 里做。
    """
    c = _reverse_pick_candidate(target_day)
    if c is None:
        return None
    return mdio.PlanTask(
        line=0,
        checked=False,
        direction=c.direction,
        title=c.title,
        minutes=c.minutes,
        task_type=c.task_type,
        reason=c.reason,
        src=None,
    )


def _plan_hours_after_reserve(available_hours: float, pick: "Candidate | None") -> float:
    """预留自动"今日一题"的分钟数后，剩下给 validate 排其它任务的额度（小时）。

    这是"2h 只排出 15min 选题"那个 bug 的修复点：选题的预算必须**先扣出来**，
    _fill_budget 才不会贪心把整个额度塞满（比如一条 120min 大任务），否则之后注入 15min
    选题会把那条大任务挤出预算、又不回填，最后整天只剩选题。pick 为 None 时原样返回。
    纯计算，好单测。
    """
    if pick is None:
        return available_hours
    return max(available_hours - pick.minutes / 60.0, 0.0)


def generate_plan(
    plan_dir: Path,
    mat: Materials,
    available_hours: float,
    directions: dict[str, str],
    llm: LLMConfig,
    on_step: Callable[[int, str], None] | None = None,
) -> PlanResult:
    """总入口：三步管线 + 代码闸门 + K 次拆分。

    输入：规划文档目录、素材、今日可用时长、文件名→方向 的映射、用哪套模型、on_step（进度回调）。
    输出：PlanResult（任务列表 + 警告 + 截断/降级标记）。
    失败时：抛 AgentError（大模型不可用 / JSON 不合规），由 job 置 error。
    """
    with scene("生成"):  # 给账本打标签：这三次调用都算"一键生成"
        return _generate_plan_body(plan_dir, mat, available_hours, directions, llm, on_step)


def _generate_plan_body(
    plan_dir: Path,
    mat: Materials,
    available_hours: float,
    directions: dict[str, str],
    llm: LLMConfig,
    on_step: Callable[[int, str], None] | None = None,
) -> PlanResult:
    """generate_plan 的真身（原样搬过来）。scene 包装拆到外层，这里逻辑不动。"""
    result = PlanResult(truncated=mat.truncated, warnings=list(mat.warnings))
    notify = on_step or (lambda _step, _msg: None)

    # 第 1 步：进度分析。失败不阻断——用原始文档 + 计划直接进第 2 步
    notify(1, "正在分析进度…")
    snapshot = ""
    try:
        snapshot = analyze_progress(mat, available_hours, llm)
    except AgentError as e:
        result.degraded = True
        result.warnings.append(f"进度分析失败，已降级为直接排任务：{e}")

    # 第 2 步：任务选择（失败重试一次，仍失败抛错）
    notify(2, "正在挑选任务…")
    raw, extra = select_tasks(mat, available_hours, snapshot, llm)
    result.warnings.extend(extra)

    # 第 3 步：可行性自检（失败或返回空就用第 2 步结果，但必须让你看见）
    notify(3, "正在做可行性自检…")
    try:
        checked = self_check(mat, available_hours, snapshot, raw, llm)
    except AgentError as e:
        result.warnings.append(f"可行性自检失败，直接采用候选结果：{e}")
    else:
        if checked:
            raw = checked
        else:
            result.warnings.append("可行性自检没有返回有效任务，已直接采用候选结果")

    # 第 4 步：代码闸门（永不失败）
    pool = collect_main_pool(plan_dir, directions)

    # 先算好自动"今日一题"（确定性、不依赖模型），把它的分钟数从额度里预留出来，再让 validate
    # 用剩余额度挑塞得下的任务——否则 _fill_budget 贪心塞满整额度，注入选题时会把大任务挤掉又不回填。
    pick: Candidate | None = None
    if config.AUTO_PICK_REVERSE and any(v == "逆向" for v in directions.values()):
        pick = _reverse_pick_candidate(mat.target_day)
    plan_hours = _plan_hours_after_reserve(available_hours, pick)

    accepted, warnings = validate(plan_dir, raw, plan_hours, directions, pool)
    result.warnings.extend(warnings)

    if not accepted:
        # 走到这里说明主线池也没得补了（_fill_budget 会先兜底），所以基本只剩"文档里真没有"
        if raw:
            result.warnings.append("模型给的任务一条都没通过校验（原因见上）")
        result.warnings.append("文档里没有可排的任务，请给规划文档里的任务补上（Nmin）时长标注")

    # 升级 B：逆向"每天一题"自动选题——兜底 + 预算预留。
    #   兜底：当天已排进别的逆向任务就不再补选题（别一天两条逆向抢预算）。
    #   预算预留：选题的分钟数在 validate 之前就用 _plan_hours_after_reserve 从额度里扣掉了，
    #             所以 _fill_budget 只会用"剩余额度"排其它任务；这里再把选题插到队首即可，
    #             不会再出现"塞满 120min 大任务 → 注入选题把它挤掉 → 整天只剩选题"那个 bug。
    #   注：合成任务 src=None 过不了 validate 那道"没有来源就拒"的闸,只能从这儿旁路进去。
    reverse_injected = False

    def _is_pick_placeholder(c):
        # 路线/模型生成的"挑一题"占位：它只是"今天做道逆向题"的意思，
        # 具体做哪道由真·逆向里程碑或下面的自动选题承担，占位本身不该出现在最终计划里。
        return c.direction == "逆向" and "挑" in c.title and "题" in c.title

    # 无条件剔除"挑一题"占位：不管今天有没有真逆向任务，这条含糊占位都不该留下
    accepted = [c for c in accepted if not _is_pick_placeholder(c)]

    # 剔除后若已无其它逆向任务，才注入前面算好的选题（预算已预留，不会再挤掉大任务）
    has_real_reverse = any(c.direction == "逆向" for c in accepted)
    want_pick = (
        config.AUTO_PICK_REVERSE
        and any(v == "逆向" for v in directions.values())
        and not has_real_reverse
    )
    if want_pick and pick:
        accepted.insert(0, pick)
        reverse_injected = True
    elif want_pick:  # 想要选题，但题库没给出来（都刷过了 / 表空）
        result.warnings.append(
            "逆向自动选题：待做表没有可推的题（可能都刷过了），请往 待做网站.xlsx 补新站"
        )

    result.tasks = build_plan_tasks(accepted, available_hours)

    # 兜底注入后极端情况下仍可能被裁（比如当天预算本来就 < pick_min）——留一条明确说明。
    if reverse_injected and not any(REVERSE_PICK_MARK in t.title for t in result.tasks):
        _band = reverse_pick.target_band(_day_from_str(mat.target_day))
        _pick_min = (
            config.REVERSE_PICK_MINUTES_HARD if _band == "hard"
            else config.REVERSE_PICK_MINUTES_EASY
        )
        result.warnings.append(
            f"今日一题未能排入：当天预算放不下这条 {_pick_min}min 的{'难档' if _band=='hard' else '简单档'}选题"
        )
    return result


# ---------------------------------------------------------------- 对话协商


# 方向清单注入提示词——避免提示词里的方向枚举和 config 里的代码各写一份
DIRECTION_HINT = "、".join(config.ALL_DIRECTIONS + [config.DEFAULT_DIRECTION])

CHAT_SYSTEM = f"""你是这位学习者的助手。你能看到他的全局设置、规划文档与进度（**可能是全文、也可能是摘要，材料里会标明**）、今天的计划、最近 7 天的记录、他的想法（带编号）和你们的历史对话。

【你能做的事】
1. 回答问题：编程概念、报错排查思路、学习方法、工具用法，以及"为什么今天这么排"
2. 操作这个系统——只有下面这些，别的功能你没有入口：
   - 今天的计划：加一条任务 / 删一条任务 / 勾选或取消勾选
   - 我的想法：新增 / 修改 / 删除（用编号指代）
   - 设置：改规划文档目录
   - 规划文档：改某份文档的方向标签（只能改标签，碰不到正文）
   操作用 actions 字段写清楚，由系统执行。

【你的边界】——超出了就直说，不要编
- 不能联网、查不了最新资料，你的知识可能过时
- 不能看图（你收到的只有文字）
- 不能运行代码、不能替他执行命令、不能碰这台电脑上的其他文件
- 不能改规划文档的正文，也不能凭空造出文档里没有的任务
- **规划文档不一定给全**：材料里【我的规划文档与进度】后面会写明这次是"全文"还是"摘要"。**只给了摘要时，不要对没看到的具体任务名、行号下结论**——需要细节就直说"把 XX 那份文档的全文发我"，下一轮就会带上
- 超长成品（整份报告、整套代码）不适合在这里产出

【规矩】
1. 不确定就说不确定，不知道就说"这个我帮不上"，然后讲清楚你能帮到哪一步。宁可说边界，也不要编接口、路径、任务名、行号。
2. 跟这个系统无关的普通问题（比如"解释一下 GIL"）就正常回答，不要硬扯到学习计划上。
3. 只有确实要调整计划时才填 request；纯提问留空。
4. reply 里只描述"要做什么"，不要写"已经做好了"——执行结果由界面显示给用户。
5. 动作参数必须来自材料：note 的 id 只能取【我的想法】里显示的编号；plan 动作的 title 必须是【今天的计划】里真实存在的标题；方向只能填 {DIRECTION_HINT}。对不上就别写动作，在 reply 里说明。
6. **要 plan.add 之前先扫一遍【今天的计划】**：已经有一条同样标题（哪怕字面略有出入）的任务，就**不要重复加**——要么告诉他"已经有了"，要么用 plan.toggle 去处理那一条。
7. **只有他明确让你动手时才写动作**。他只是在提问、要资料、问"最新版本"——actions 必须给空数组 []，不要顺手往计划里加任务、不要主动替他记笔记。
8. **这是连续对话，不是每次从零开始**。【历史对话】里你们已经聊过的要接着用；尤其如果你上一轮话说了一半（比如"以下是……："这种没讲完的），这一轮就接着把它说完，别重新开始、别重复自我介绍、别把已经答过的又答一遍。
9. **这是多步接力，不是一锤定音**。需要确认的危险动作（删除/屏蔽/换题/重排）你提出来等用户点确认；安全的动作系统会当场执行、并把**真实执行结果**回灌给你，你据此决定下一步、或直接收尾给一句人话。已经执行成功的动作**不要再重复提同样的动作**；一轮里能确定的事就一次做完。"""

CHAT_TASK = f"""请回答他的问题，然后输出 JSON（不要多余文字）：

{{"reply": "给用户看的回答/解释，用他能听懂的话，别端着",
 "request": "一句话祈使句的调整要求，比如'今天把逆向换成爬虫的 W1D3，并且不排复习'；不需要调整就填空字符串",
 "actions": [{{"type": "动作名", "params": {{}}}}]}}

【写 reply 之前先过这四条，违反了整条回复就不合格】
1. 他问的如果涉及"最新版本 / 现在怎么样 / 上网查一下 / 实时信息"——第一句就说"这个我查不了最新资料，知识可能过时"，然后说你还能帮什么。**绝对不要给出具体版本号、日期、价格这类你会编的数字**。
2. 你写的动作如果属于删除类（plan.delete / note.delete / setting.plan_dir / reverse.block / reverse.swap）——reply 要说"我准备……，你确认一下就执行"，**不要写"已经删了/改好了/换好了"**。系统会先让他点确认。
3. 拿不准、或者超出你的能力——直接说"这个我帮不上"并说清边界，**不要硬编一个像模像样的答案**。
4. 他只是在问问题、要信息，**没说要改任何东西**——actions 必须是 `[]`。顺手往计划里加一条"去看某文档"这种动作，属于自作主张，不合格。

可用动作（type 只能用这几个；不需要操作时 actions 给空数组 []）：
- plan.add         params: {{"direction": "爬虫", "title": "任务名", "minutes": 45, "task_type": "新学", "reason": "为什么排它"}}   ← 加之前先看【今天的计划】，已有同名任务就别加
- plan.delete      params: {{"title": "今天的计划里那条任务的标题"}}
- plan.toggle      params: {{"title": "任务标题", "checked": true}}
- note.add         params: {{"content": "想法内容"}}
- note.update      params: {{"id": 3, "content": "改后的内容"}}
- note.delete      params: {{"id": 3}}
- setting.plan_dir params: {{"path": "D:\\\\学习路线"}}
- doc.direction    params: {{"file": "爬虫学习路线.md", "direction": "爬虫"}}
- reverse.block    params: {{"name": "站点名或网址"}}   ← 用户说某个「逆向每日一题」的站没了/不想再被选到时用；它只往已做台账记一笔屏蔽，绝不删只读题库
- reverse.swap     params: {{"name": "站点名或网址"}}   ← 用户说某个「每日一题」的站**做过了 / 没了、要换一个**时用：它屏蔽该站 + 把今天计划里的旧每日一题换成题库重算出的下一道，并把新题回给你；比只 block 更贴近"换一个"
- plan.regenerate  params: {{}}   ← 用户要"重新安排 / 重排 / 重新生成今天的计划"时用；点了确认会带上本次会话的调整要求重排（系统弹确认，别自己用 add/delete 拼）

填动作的注意事项：
- direction 只能填：{DIRECTION_HINT}
- 任务只能来自规划文档里已有的条目，不要自己编任务名
- 对不上就别写这条动作，在 reply 里说清楚为什么
- 用户说某个「逆向每日一题」的站没了/不想再被选到 → 用 reverse.block（name 填站名），**不要**去 plan.delete 一条今天计划里根本没有的任务
- 用户说某个「每日一题」的站**做过了 / 要换一个** → 用 reverse.swap（name 填站名），它一步完成"屏蔽 + 换成下一道"；**不要**拆成 block 再去 plan.add 造一条每日一题（每日一题是代码选题，不由你编）
- 用户说"重新安排 / 重新生成 / 重排今天的计划" → 用 plan.regenerate 动作（系统会弹确认，点了就带这次讨论的调整要求重排），并把调整意图写进 request；**绝不要**用 plan.add / plan.delete 去手动拼、也不要为此删任务
- reply 里**不要**出现 JSON、不要出现字段名，就是正常说话
- request 要具体到"排什么/不排什么/时长怎么调"，否则重排时没法执行
- request 如果要求违背硬约束（比如主线占比低于 50%），你要在 reply 里说明这一点，别硬写"""


def build_chat_prompt(
    mat: Materials,
    plan_text: str,
    history: list[dict],
    question: str,
) -> list[dict]:
    """拼对话提示词。

    输入：素材（见下）、今日计划原文、历史对话（旧→新，[{role, content}]）、本轮问题。
    输出：OpenAI 兼容的 messages。

    两个省 token 的设计：
    ① 文档按问题挑（见 build_chat_docs）：mat.docs 可能只是摘要，mat.docs_note 说明是哪种。
    ② **稳定内容排前面、易变的排后面**：system 里的顺序固定成
       「硬约束 → 全局设置 → 规划文档 → 想法 → 今天的计划 → 最近 7 天 → 附加要求」，
       这样服务商的前缀缓存能命中前面这一大块（硬约束和全局设置、文档天天不变）。
       以前把【硬约束】排在倒数第二，它会因为前面几张"天天变"的牌失效——白放着不缓存。
    """
    parts = [
        f"【硬约束】\n{HARD_CONSTRAINTS}",
        f"【全局设置】（优先级最高，与其他素材冲突时以它为准）\n{mat.profile or '（未提供）'}",
        f"【我的规划文档与进度】{mat.docs_note}\n{mat.docs or '（规划文档目录为空，请先设置目录）'}",
        f"【我的想法】\n{mat.notes}",
        f"【今天的计划】\n{plan_text or '（今天还没有计划，他可能在问"要不要生成"或"该怎么排"）'}",
        f"【最近 7 天计划】\n{mat.history}",
    ]
    if mat.extra_request:
        parts.append(f"{REQ_HEADER}\n{mat.extra_request}")

    # 材料并进 system 当"背景"，不再塞在最后那条 user 里——否则几万字规划文档会把
    # 本轮那句问题冲淡，模型每轮都像面对新材料、重新组织回答，对话就"没记忆"了。
    # 让 history 紧邻本轮问题，才是自然的多轮对话流：system(角色+材料) → 历史 → 本轮问题。
    messages = [
        {
            "role": "system",
            "content": CHAT_SYSTEM
            + "\n\n---\n\n【他的材料（背景，按需查阅，不必每句都回应）】\n"
            + SEP.join(parts),
        }
    ]

    # 历史对话按原样回放，只取最近若干轮，避免越聊越长
    for msg in history[-config.CHAT_HISTORY_TURNS * 2 :]:
        role = "assistant" if msg.get("role") == "assistant" else "user"
        messages.append({"role": role, "content": str(msg.get("content") or "")})

    messages.append(
        {"role": "user", "content": CHAT_TASK + f"\n\n【他的问题】\n{question}"}
    )
    return messages


# 模型偶尔会换字段名，能认的都认一下
REQ_KEYS = ("request", "requirement", "adjust", "adjustment", "advice")


def chat_reply(messages: list[dict], llm: LLMConfig) -> tuple[str, str, list[dict]]:
    """调模型生成对话回复，返回 (reply, request, actions)。

    输入：build_chat_prompt 拼好的 messages、用哪套模型配置。
    输出：(给用户看的解释, 本轮的调整要求, 本轮的待执行动作)，后两者可能为空。
    失败时：JSON 走不通就退成纯文本回复，request 留空、不带动作——**不抛错**，
    对话窗口不能因为模型不听话就崩掉。
    """
    with scene("对话"):
        return _chat_reply_body(messages, llm)


def _chat_reply_body(messages: list[dict], llm: LLMConfig) -> tuple[str, str, list[dict]]:
    """chat_reply 的真身（原样搬过来）。scene 包装拆到外层，这里逻辑不动。"""
    text = ""
    data: dict | None = None
    try:
        data = call_llm_json(messages, llm)
    except AgentError:
        # JSON 模式彻底不听话（实测会偶发）→ 退成纯文本再问一次。
        # 它多半照样回一坨 JSON，所以这里也要试着解析：解析不出来才真当纯文本用，
        # 否则用户会在聊天框里看到满屏花括号。
        text = call_llm(messages, json_mode=False, llm=llm).strip()
        data = parse_json_reply(text)

    if data is None:
        return text, "", []

    reply = str(data.get("reply") or data.get("answer") or "").strip()
    request = ""
    for key in REQ_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            request = value.strip()
            break

    actions = parse_actions(data)

    # 模型把整个 JSON 塞进 reply 了（不罕见）→ 退成纯文本再问一句。
    # 同样试着解析，别把新的那坨 JSON 又原样甩给用户。
    if not reply:
        text = call_llm(messages, json_mode=False, llm=llm).strip()
        again = parse_json_reply(text)
        if again is not None:
            return str(again.get("reply") or "").strip() or text, request, actions
        return text, request, actions
    return reply, request, actions


def merge_requirements(requests: list[str]) -> str:
    """把多轮对话的调整要求合成一段文字，喂给生成管线。

    输入：调整要求列表（新的在前，来自数据库倒序查询）。
    输出：`- 要求1\\n- 要求2` 形式的文本，超 MAX_EXTRA_REQUEST_CHARS 时从最旧的开始丢。
    去重按原样比——同一条要求说两遍没意义。
    """
    seen: set[str] = set()
    kept: list[str] = []
    for text in requests:
        text = (text or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        kept.append(text)  # 新的在前

    # 从最旧的开始丢，保证最新的要求一定留得下
    while kept and len("\n".join(f"- {t}" for t in kept)) > config.MAX_EXTRA_REQUEST_CHARS:
        kept.pop()

    return "\n".join(f"- {t}" for t in reversed(kept))  # 输出按时间正序，读着顺


# ---------------------------------------------------------------- 任务拆解

BREAKDOWN_SYSTEM = """你是这位学习者的实操教练。他会给你一条今天要做完的学习任务，
你把它拆成 3~5 条**能直接动手**的小步骤。

要求：
1. 只讲"怎么动手"：先做什么、用什么工具或命令、做到什么程度算完成
2. 别复述任务名，别写"认真学习 XX"「查阅资料」这类空话
3. 不要发明新的学习主题——只拆解这一条任务本身
4. 步骤之间要有先后顺序；拿不准的地方写成"先确认…"
5. 每条 8~40 个字，写成一句完整的话，不要换行
6. **他已经掌握的东西不要再拆成步骤**：能力画像里写明的技能（语言、框架、
   工程能力等）当作"已经会了"，直接从"他还没做过的事"起手，别排"装环境""学语法"这类
7. 只输出 JSON：{"steps": ["第一步", "第二步", "第三步"]}
"""

# 模型很爱自作主张加"1. "「- 」这种前缀，写进 md 会变成 `- 1. xxx`，很难看。
# `[-*•·]` 后面要求真有空格，否则 `-m 参数`「*args 的用法」这类正文会被误伤。
RE_STEP_PREFIX = re.compile(
    r"^\s*(?:[-*•·]\s+|\(?\d+\s*[.、)]\s*|[①-⑩]\s*|[一二三四五六七八九十]+\s*[、.]\s*)"
)
RE_BLANK = re.compile(r"\s+")


def _clean_steps(raw: object) -> list[str]:
    """清洗模型给的步骤列表：去序号/项目符号、压空白、去重、限长限量。

    不是列表 / 元素不是字符串的一律丢掉——模型偶尔会塞个 dict 进来。
    全是纯逻辑，不依赖网络，`__main__` 里直接测。
    """
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        text = RE_BLANK.sub(" ", RE_STEP_PREFIX.sub("", item)).strip()
        if not text or text in out:
            continue
        if len(text) > config.MAX_STEP_CHARS:
            text = text[: config.MAX_STEP_CHARS] + "…"
        out.append(text)
        if len(out) >= config.MAX_BREAKDOWN_STEPS:
            break
    return out


def breakdown_task(
    title: str,
    direction: str,
    minutes: int,
    context: str,
    llm: LLMConfig,
    profile: str = "",
) -> list[str]:
    """把一条任务拆成几条能直接动手的小步骤。

    输入：任务标题、方向、计划时长、它在规划文档里的上下文（取不到给空串）、
          模型配置、学习者的能力画像（profile.md 全文，取不到给空串）。
    输出：3~5 条步骤文字（已清洗）。
    失败时：抛 AgentError——模型交不出可用步骤就明说，别写一堆空话糊在页面上。

    为什么带能力画像：不带的话模型不知道他"已经会什么"，会拆出「装 Python 环境」
    「复习变量作用域」这类他早就滚瓜烂熟的步骤，等于浪费一次模型调用。
    """
    with scene("拆解"):
        return _breakdown_task_body(title, direction, minutes, context, llm, profile)


def _breakdown_task_body(
    title: str,
    direction: str,
    minutes: int,
    context: str,
    llm: LLMConfig,
    profile: str = "",
) -> list[str]:
    """breakdown_task 的真身（原样搬过来）。scene 包装拆到外层，这里逻辑不动。"""
    lines = [f"任务：{title}", f"方向：{direction}", f"计划时长：{minutes} 分钟"]
    if profile:
        lines.append(f"【这位学习者的能力画像】（写明的技能都算已掌握，别再拆成步骤）：\n{profile}")
    if context:
        lines.append(f"它在规划文档里的原文（带行号，供你判断上下文，别复述）：\n{context}")
    messages = [
        {"role": "system", "content": BREAKDOWN_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]
    data = call_llm_json(messages, llm)
    steps = _clean_steps(data.get("steps"))
    if not steps:
        raise AgentError("模型没给出可用的拆解步骤，换一次或换个模型再试试")
    return steps


# ---------------------------------------------------------------- Agent 动作

# 动作白名单：模型只能提这些，白名单外的整条丢掉。
# danger=True 的（删除类 / 影响面大的）不当场执行，先回给前端等用户点确认——
# 这是代码层闸门，不指望模型自觉。
ACTION_TYPES = (
    "plan.add",
    "plan.delete",
    "plan.toggle",
    "note.add",
    "note.update",
    "note.delete",
    "setting.plan_dir",
    "doc.direction",
    "reverse.block",
    "reverse.swap",
    "plan.regenerate",
)
DANGER_TYPES = ("plan.delete", "note.delete", "setting.plan_dir", "reverse.block", "reverse.swap", "plan.regenerate")

# 每个动作的必填参数和类型；str 的会 strip，strip 完是空的算不合规
ACTION_NEEDS: dict[str, dict[str, type]] = {
    "plan.add": {"title": str, "minutes": int},
    "plan.delete": {"title": str},
    "plan.toggle": {"title": str, "checked": bool},
    "note.add": {"content": str},
    "note.update": {"id": int, "content": str},
    "note.delete": {"id": int},
    "setting.plan_dir": {"path": str},
    "doc.direction": {"file": str, "direction": str},
    "reverse.block": {"name": str},
    "reverse.swap": {"name": str},
    "plan.regenerate": {},
}

# 非必填、原样带下去的字段（越界的值由下游路由兜底）
ACTION_OPTIONAL = ("direction", "task_type", "reason")


def action_label(kind: str, params: dict) -> str:
    """动作的中文说明，给界面显示。

    由代码生成、不让模型写——否则它可能写出"已帮你删好了"这种与实际不符的话。
    参数缺失时退成动作名，不抛错。
    """
    try:
        if kind == "plan.add":
            return f"把任务「{params['title']}」加进今天的计划（{params['minutes']}min）"
        if kind == "plan.delete":
            return f"删掉今天的任务「{params['title']}」"
        if kind == "plan.toggle":
            return f"{'勾选' if params['checked'] else '取消勾选'}任务「{params['title']}」"
        if kind == "note.add":
            return f"记一条想法：{params['content'][:30]}"
        if kind == "note.update":
            return f"改写想法 #{params['id']}"
        if kind == "note.delete":
            return f"删掉想法 #{params['id']}"
        if kind == "setting.plan_dir":
            return f"把规划文档目录改成 {params['path']}"
        if kind == "doc.direction":
            return f"把「{params['file']}」的方向标签改成 {params['direction']}"
        if kind == "reverse.block":
            return f"把「{params['name']}」标记为屏蔽，以后每日一题不再选它（只往已做台账记一笔，不动题库）"
        if kind == "reverse.swap":
            return f"把「{params['name']}」屏蔽，并在今日计划里就地换成下一道每日一题（只动已做台账和今日计划，不删只读题库）"
        if kind == "plan.regenerate":
            return "重新生成今天的计划（带上这次讨论的调整要求）"
    except KeyError:
        pass
    return kind


def parse_actions(data: dict) -> list[dict]:
    """从模型返回的 JSON 里取出动作，按白名单和参数类型过滤。

    输入：call_llm_json 解析出的整个 dict。
    输出：[{"type", "params", "label", "danger"}]，不合规的整条丢掉。
    失败时：**不抛错**——模型乱写动作只是"这条不做"，不能让对话崩掉。
    """
    raw = data.get("actions")
    if not isinstance(raw, list):
        return []

    out: list[dict] = []
    for item in raw[:10]:  # 一轮最多认 10 条，防止模型刷屏
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind not in ACTION_TYPES:
            continue
        params_in = item.get("params")
        if not isinstance(params_in, dict):
            continue

        params: dict = {}
        bad = False
        for name, want in ACTION_NEEDS[kind].items():
            value = params_in.get(name)
            # 模型偶尔把数字写成字符串，能救就救回来
            if want is int and isinstance(value, str) and value.strip().lstrip("-").isdigit():
                value = int(value)
            if want is bool and isinstance(value, str):
                value = value.strip().lower() in ("true", "yes", "1")
            # 注意 isinstance(True, int) 为真，所以 bool 必须单独认
            if not isinstance(value, want):
                bad = True
                break
            if want is str:
                value = value.strip()
                if not value:
                    bad = True
                    break
            params[name] = value
        if bad:
            continue

        for name in ACTION_OPTIONAL:
            extra = params_in.get(name)
            if isinstance(extra, str) and extra.strip():
                params.setdefault(name, extra.strip())

        out.append(
            {
                "type": kind,
                "params": params,
                "label": action_label(kind, params),
                "danger": kind in DANGER_TYPES,
            }
        )
    return out


def build_observation(done: list[dict], pending: list[dict]) -> str:
    """把本轮动作的执行结果拼成回灌给模型的观测文本（纯字符串，不碰网络/库）。

    输入：done（已执行的动作视图 dict，含 label/ok/error/detail）、
         pending（待用户确认的危险动作视图 dict，含 label）。
    输出：多行文本；超 config.AGENT_OBS_MAX_CHARS 截断加省略号。

    为什么单独成函数：循环的"观测回灌"是这个 agent 的心脏，逻辑必须能脱离网络单测——
    喂固定的 done/pending，断言输出里出现"已执行 / 执行失败+原因 / 待用户确认 / detail"。
    """
    lines: list[str] = []
    for d in done:
        label = str(d.get("label") or d.get("type") or "动作")
        if d.get("ok"):
            detail = str(d.get("detail") or "").strip()
            lines.append(f"- 已执行：{label}" + (f" → {detail}" if detail else ""))
        else:
            lines.append(f"- 执行失败：{label} → {d.get('error') or '未知原因'}")
    for p in pending:
        label = str(p.get("label") or p.get("type") or "动作")
        lines.append(f"- 待用户确认（你还没执行）：{label}")

    if not lines:
        text = "（本轮系统没有执行任何动作，也没有待确认动作。如果你只是在回答，就把话说完整；若确实还要动手，请提出下一步动作。）"
    else:
        text = "\n".join(lines)

    if len(text) > config.AGENT_OBS_MAX_CHARS:
        text = text[: config.AGENT_OBS_MAX_CHARS] + "…"
    return text


if __name__ == "__main__":
    # 跑法：python -m app.agent
    # 只测不依赖大模型的部分（拼装逻辑 + 提示词），不用 API Key

    # merge_requirements：去重、保最新、按时间正序输出
    req = merge_requirements(["要求B", "要求A", "要求B", "  ", ""])
    assert req == "- 要求A\n- 要求B", req
    print("[ok] merge_requirements 去重 + 正序")

    # 超长时从最旧的开始丢
    long_req = merge_requirements(["新" * 500, "旧" * 500])
    assert "新" in long_req and "旧" not in long_req, long_req
    print("[ok] merge_requirements 截断保最新")

    # 空输入不炸
    assert merge_requirements([]) == ""
    print("[ok] merge_requirements 空输入")

    # 附加要求要真的进提示词，且第 1 步不该有（进度分析不需要）
    mat = Materials(profile="p", docs="d", notes="n", history="h", extra_request="今天只排爬虫")
    for step in (2, 3):
        content = build_prompt(step, mat, 2.0, snapshot="s")[1]["content"]
        assert REQ_HEADER in content and "今天只排爬虫" in content, f"第 {step} 步缺附加要求"
    print("[ok] build_prompt 第 2、3 步带附加要求")

    empty = Materials(profile="p", docs="d", notes="n", history="h")
    for step in (2, 3):
        content = build_prompt(step, empty, 2.0, snapshot="s")[1]["content"]
        assert REQ_HEADER not in content, f"第 {step} 步没要求却出现了附加要求标题"
    print("[ok] 没有附加要求时不出现该段")

    # 对话提示词：素材 + 今日计划 + 历史 + 问题都要在
    msgs = build_chat_prompt(
        mat,
        "# 今日计划\n- [ ] 一条任务",
        [{"role": "user", "content": "上一轮问题"}, {"role": "assistant", "content": "上一轮回答"}],
        "为什么没排逆向？",
    )
    assert msgs[0]["role"] == "system" and msgs[0]["content"].startswith(CHAT_SYSTEM)
    # 材料（今日计划 / 硬约束 / 附加要求）现在进 system 当背景，不再挤在最后那条 user 里
    sys_body = msgs[0]["content"]
    for expect in ("一条任务", HARD_CONSTRAINTS[:20], "今天只排爬虫"):
        assert expect in sys_body, f"system 背景材料缺：{expect}"
    # 历史对话紧跟 system，本轮问题单独成最后一条 user
    assert msgs[1]["content"] == "上一轮问题" and msgs[2]["content"] == "上一轮回答"
    body = msgs[-1]["content"]
    assert "为什么没排逆向？" in body and CHAT_TASK[:20] in body, body
    assert "一条任务" not in body, "材料不该再塞进最后那条 user（否则又会冲淡本轮问题）"
    print("[ok] build_chat_prompt 拼装完整")

    # chat_reply 不依赖网络——这里只验证它认字段别名
    assert REQ_KEYS[0] == "request"
    print("[ok] 字段别名兜底就绪")

    # parse_actions：白名单外的丢掉、缺参数丢掉、数字字符串能认、危险标记正确
    acts = parse_actions(
        {
            "actions": [
                {"type": "note.add", "params": {"content": "记一条"}},
                {"type": "hack.nuke", "params": {}},
                {"type": "note.update", "params": {"id": "3", "content": "改后的内容"}},
                {"type": "note.delete", "params": {}},  # 缺 id → 丢
                {"type": "note.add", "params": {"content": "   "}},  # 空白 → 丢
                {"type": "plan.delete", "params": {"title": "X"}},
                {"type": "plan.toggle", "params": {"title": "X", "checked": "true"}},
                "不是字典",
            ]
        }
    )
    assert [a["type"] for a in acts] == [
        "note.add",
        "note.update",
        "plan.delete",
        "plan.toggle",
    ], acts
    assert acts[1]["params"]["id"] == 3
    assert acts[3]["params"]["checked"] is True
    assert [a["danger"] for a in acts] == [False, False, True, False]
    assert acts[0]["label"].startswith("记一条想法"), acts[0]
    print("[ok] parse_actions 白名单 + 类型转换 + 危险标记")

    # actions 不是列表 / 整个字段缺失，都要安全退成空
    assert parse_actions({}) == [] and parse_actions({"actions": "乱写"}) == []
    print("[ok] parse_actions 异常输入安全退空")

    # reverse.swap：进白名单、name 参数生效、标记危险
    swap = parse_actions({"actions": [{"type": "reverse.swap", "params": {"name": " 拍拍贷 "}}]})
    assert len(swap) == 1 and swap[0]["type"] == "reverse.swap", swap
    assert swap[0]["params"]["name"] == "拍拍贷", swap  # str 参数 strip
    assert swap[0]["danger"] is True, swap  # 删旧每日一题+写台账 → 危险，需确认
    assert parse_actions({"actions": [{"type": "reverse.swap", "params": {}}]}) == []  # 缺 name 丢
    print("[ok] parse_actions reverse.swap 白名单 + strip + 危险标记")

    # build_observation：成功带 detail、失败带原因、待确认单独成行、空输入给提示
    done = [
        {"type": "note.add", "label": "记一条想法：xx", "ok": True},
        {"type": "reverse.swap", "label": "把「拍拍贷」屏蔽…", "ok": True,
         "detail": "已屏蔽「拍拍贷」，把今日一题换成「今日一题·某站｜中等｜滑块｜http://x」（15 分钟）"},
        {"type": "plan.delete", "label": "删掉任务「不存在」", "ok": False, "error": "今天的计划里没有这条"},
    ]
    pend = [{"type": "plan.delete", "label": "删掉任务「Y」"}]
    obs = build_observation(done, pend)
    assert "已执行：记一条想法：xx" in obs, obs
    assert "今日一题换成「今日一题·某站" in obs, obs  # detail 原文回灌
    assert "执行失败：删掉任务「不存在」 → 今天的计划里没有这条" in obs, obs
    assert "待用户确认（你还没执行）：删掉任务「Y」" in obs, obs
    assert "本轮系统没有执行任何动作" in build_observation([], [])  # 空输入提示
    assert len(build_observation([{"label": "长" * 2000, "ok": True}], [])) <= config.AGENT_OBS_MAX_CHARS + 1
    print("[ok] build_observation 成功/失败/待确认/detail/截断")

    # 脏 JSON 兜底：围栏 + 前后加话也要能解析出来。
    # 解析不出来会被当成纯文本回复，用户就在聊天框里看到一整段 JSON——实测发生过。
    dirty = '好的，我来回答：\n```json\n{"reply": "查不了", "actions": []}\n```\n以上。'
    assert parse_json_reply(dirty) == {"reply": "查不了", "actions": []}, parse_json_reply(dirty)
    assert parse_json_reply('```json\n{"reply": "x"}\n```')["reply"] == "x"
    assert parse_json_reply("这不是 JSON") is None
    print("[ok] parse_json_reply 脏输出兜底")

    # _llm_payload：思考型模型关思考 + 提预算；glm 一个字节都不多带（v1.20）
    p = _llm_payload("deepseek-v4-1-flash-260910", [{"role": "user", "content": "x"}], True)
    assert p["thinking"] == {"type": "disabled"} and p["max_tokens"] == 8192, p
    assert p["response_format"] == {"type": "json_object"}, p
    p = _llm_payload("deepseek-flash", [{"role": "user", "content": "x"}], True)
    assert p["thinking"] == {"type": "disabled"} and p["max_tokens"] == 8192, p
    p = _llm_payload("glm-4-flash", [{"role": "user", "content": "x"}], False)
    assert "thinking" not in p and "response_format" not in p, p
    assert p["max_tokens"] == config.LLM_MAX_TOKENS, p
    # v1.24：百炼 Qwen3 关思考（enable_thinking:false + 预算 8192），非百炼主机不带该字段
    p = _llm_payload("qwen3.8-27b", [{"role": "user", "content": "x"}], True,
                     "https://dashscope.aliyuncs.com/compatible-mode/v1")
    assert p.get("enable_thinking") is False and p["max_tokens"] == 8192, p
    p = _llm_payload("glm-4-flash", [{"role": "user", "content": "x"}], True,
                     "https://open.bigmodel.cn/api/paas/v4")
    assert "enable_thinking" not in p, p
    # v1.25：商汤 kimi-k3 → temperature 强制 1、预算 8192、关思考；别家仍是 0.3
    p = _llm_payload("kimi-k3", [{"role": "user", "content": "x"}], True, "https://token.sensenova.cn/v1")
    assert p["temperature"] == 1.0 and p["max_tokens"] == 8192, p
    assert p["thinking"] == {"type": "disabled"}, p
    # v1.26 修正：温度锁只给 kimi-k3；glm-5.2 走商汤仍关思考(主机规则)但温度回到 0.3、预算 8192
    p = _llm_payload("glm-5.2", [{"role": "user", "content": "x"}], True, "https://token.sensenova.cn/v1")
    assert p["thinking"] == {"type": "disabled"} and p["temperature"] == 0.3 and p["max_tokens"] == 8192, p
    p = _llm_payload("glm-5.2", [{"role": "user", "content": "x"}], True, "https://open.bigmodel.cn/api/paas/v4")
    assert "thinking" not in p, p
    p = _llm_payload("glm-4-flash", [{"role": "user", "content": "x"}], True,
                     "https://open.bigmodel.cn/api/paas/v4")
    assert p["temperature"] == 0.3, p
    print("[ok] _llm_payload 思考型模型关思考/提预算，glm 不受影响；百炼 Qwen3 关思考；商汤 temperature=1")

    # build_plan_tasks：落盘 src 用 validate 找回的真行号 doc_line，不是模型猜的（v4.20）
    c = Candidate(
        title="W1D2 · 日志与异常分类", direction="爬虫", minutes=60, task_type="新学",
        reason=None, src="爬虫学习路线.md:36", repeat=1,
    )
    c.doc_line = 76
    pt = build_plan_tasks([c], 2.0)[0]
    assert pt.src == "爬虫学习路线.md:76", pt.src
    c2 = Candidate(
        title="复习：x", direction="逆向", minutes=15, task_type="复习",
        reason=None, src=None, repeat=1,
    )
    assert build_plan_tasks([c2], 2.0)[0].src is None, "复习任务 src 应保持 null"
    print("[ok] build_plan_tasks src 用找回的真行号，复习 null 不受影响")

    # 排程 bug 修复：预留今日一题额度（"2h 只排出 15min 选题"）
    pk = Candidate(title="今日一题·x", direction="逆向", minutes=15, src=None)
    assert abs(_plan_hours_after_reserve(2.0, pk) - (2.0 - 15 / 60)) < 1e-9, _plan_hours_after_reserve(2.0, pk)
    assert _plan_hours_after_reserve(2.0, None) == 2.0
    print("[ok] _plan_hours_after_reserve 预留选题分钟 / 无选题原样")

    # 修复后：2h + 池里 120/90min 大任务 + 15min 选题 → 选题 + 塞得下的任务，不该只剩选题
    pool_bug = [
        Candidate(title="W120", direction="爬虫", minutes=120, src="a.md:1"),
        Candidate(title="W90", direction="爬虫", minutes=90, src="a.md:2"),
    ]
    reserved = int(round(_plan_hours_after_reserve(2.0, pk) * 60))       # 105
    filled = _fill_budget([], reserved, pool_bug, [])                    # 只塞得下 W90
    fixed_tasks = build_plan_tasks([pk] + filled, 2.0)
    fixed_min = sum(t.minutes for t in fixed_tasks)
    assert any(REVERSE_PICK_MARK in t.title for t in fixed_tasks), fixed_tasks
    assert fixed_min >= 90, f"修复后应排出选题+大任务，实际 {[(t.title, t.minutes) for t in fixed_tasks]}"
    # 反向对照：不预留（旧逻辑）→ _fill_budget 塞满 120 大任务 → 注入选题把它挤掉 → 只剩选题
    old_filled = _fill_budget([], 120, pool_bug, [])                     # 塞进 W120
    old_tasks = build_plan_tasks([pk] + old_filled, 2.0)
    assert sum(t.minutes for t in old_tasks) == 15, "旧逻辑应只剩 15min 选题（证明这测试确实抓到了 bug）"
    print("[ok] 排程 bug 修复：2h 排出 %dmin（选题+塞得下的任务），旧逻辑只剩 15min" % fixed_min)

    # 想法带编号：对话场景模型要能看到 id
    mat_ids = collect_materials(config.DEFAULT_PLAN_DIR, ["第一条", "第二条"], [7, 9])
    assert "[id=7] 第一条" in mat_ids.notes and "[id=9] 第二条" in mat_ids.notes, mat_ids.notes
    assert "[id=" not in collect_materials(config.DEFAULT_PLAN_DIR, ["第一条"]).notes
    print("[ok] collect_materials 可选带编号")

    # CHAT_SYSTEM 里必须出现边界声明的关键词（防止以后改文案把边界删了）
    for kw in ("不能联网", "不能看图", "不能运行代码"):
        assert kw in CHAT_SYSTEM, kw
    for kw in ("plan.add", "note.delete", "doc.direction", "setting.plan_dir"):
        assert kw in CHAT_TASK, kw
    print("[ok] CHAT_SYSTEM 边界声明 + CHAT_TASK 动作清单在位")

    # 拆解步骤清洗：去序号/项目符号、压空白、去重、限长限量、垃圾输入安全退空
    assert _clean_steps(["1. 打开 devtools", "- 抓一个包", "• 对比两次请求"]) == [
        "打开 devtools",
        "抓一个包",
        "对比两次请求",
    ], _clean_steps(["1. 打开 devtools", "- 抓一个包", "• 对比两次请求"])
    assert _clean_steps(["① 先备份", "二、再改代码"]) == ["先备份", "再改代码"]
    assert _clean_steps(["同一条", "同一条", "   "]) == ["同一条"]
    assert _clean_steps(["多\n行  也   压成一行"]) == ["多 行 也 压成一行"]
    assert len(_clean_steps([f"步骤{i}" for i in range(20)])) == config.MAX_BREAKDOWN_STEPS
    long_step = _clean_steps(["长" * 100])[0]
    assert len(long_step) == config.MAX_STEP_CHARS + 1 and long_step.endswith("…"), long_step
    assert _clean_steps("不是列表") == [] and _clean_steps([{"a": 1}, None, 3]) == []
    assert _clean_steps(None) == []
    print("[ok] _clean_steps 去序号 + 去重 + 限长限量 + 垃圾输入退空")

    print("\n全部通过")