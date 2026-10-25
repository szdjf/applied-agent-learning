"""md 解析与回写 —— 本项目最核心的一个文件。

职责：规划文档解析、每日计划文件读写、勾选、回写定位。
明确不做：不调大模型、不碰数据库。

格式约定：
  规划文档行：`- [ ] W1D1 · 配置外置（90min）——说明文字`
  每日计划行：`- [ ] [爬虫] 配置外置 (90min) <!-- src=爬虫学习路线.md:75 -->`
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import config

# ---------------------------------------------------------------- 正则常量

RE_CHECKBOX = re.compile(r"^(?P<indent>\s*)- \[(?P<mark>[ xX])\] (?P<body>.*)$")
RE_REPEAT = re.compile(r"（(?P<n>\d+)min\s*×\s*(?P<k>\d+)\s*次）")  # （75min × 2 次）
RE_MINUTES = re.compile(r"（(?P<n>\d+)min）")
RE_SRC = re.compile(r"<!--\s*src=(?P<file>[^:>]+):(?P<line>\d+)\s*-->")
RE_WB = re.compile(r"<!--\s*wb=(?P<file>[^:>]+):(?P<line>\d+)\s*-->")
RE_PLAN_TASK = re.compile(
    r"^\s*- \[(?P<mark>[ xX])\] \[(?P<dir>[^\]]+)\] (?P<title>.*?) \((?P<min>\d+)min\)"
)
# 拆解步骤行：`  - 文字`，或者带勾选框的 `  - [ ] 文字` / `  - [x] 文字`。缩进 2 格起。
# 勾选框是可选的：模型生成的步骤不带，手写的往往带——两种都得认，
# 之前写死"后面不能紧跟 `[`"，结果手写的 `  - [x] 安装 loguru` 变成了隐形行。
# 不怕把任务行误认成步骤：任务行是 `[方向] 标题 (Nmin)` 结构，解析时先用
# RE_PLAN_TASK 抢判一遍（见 parse_plan / set_plan_steps / toggle_plan_step）。
RE_PLAN_STEP = re.compile(r"^\s{2,}- (?:\[(?P<mark>[ xX])\]\s*)?(?P<text>.+?)\s*$")
RE_PLAN_HOURS = re.compile(r"^- 可用时长：\s*(?P<h>[\d.]+)")
RE_PLAN_TIME = re.compile(r"^- 生成时间：\s*(?P<t>.+?)\s*$")
RE_DATE_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 尾注分隔符：`——` 之后是解释性文字，不算任务名的一部分
_SPLIT_NOTE = re.compile(r"[—]{2,}|[—]")


class PlanIOError(Exception):
    """每日计划文件读写失败（行号对不上、当天文件不存在等）。

    main.py 捕获它转成 409 / 400，把中文原因直接给页面。
    """


# ---------------------------------------------------------------- 数据结构


@dataclass
class DocTask:
    """规划文档里解析出的一条 checkbox 任务。"""

    file: str
    line: int  # 1-based 行号
    raw: str  # 原始整行文本（不含换行符）
    indent: int  # 前导空格数
    checked: bool
    text: str  # 去掉 `- [ ]`、剥掉时长标注和尾注后的正文
    minutes: int | None  # None = 非可执行任务（参考项）
    repeat: int  # （75min × 2 次）里的 K；普通任务为 1

    @property
    def executable(self) -> bool:
        """带时长标注的才是"可执行任务"，会排进每日计划。"""
        return self.minutes is not None

    @property
    def src(self) -> str:
        """`文件名:行号`，写进每日计划的 src 注释里。"""
        return f"{self.file}:{self.line}"


@dataclass
class PlanStep:
    """一条任务的拆解步骤（"这条大任务具体怎么做"的一小步）。

    勾选状态就存在计划 md 里（`  - [x] 文字`）——既然存了状态，就得让人改：
    页面上点一下翻转，只动计划文件，不碰规划文档。
    """

    text: str
    checked: bool = False


@dataclass
class PlanTask:
    """每日计划里的一条任务。"""

    line: int  # 该任务在 plans 文件里的行号（1-based），兼作 task_id
    checked: bool
    direction: str
    title: str
    minutes: int
    task_type: str = "新学"  # 新学 / 复习 / 交叉
    reason: str | None = None  # 下一行 `>` 引用内容
    src: str | None = None  # 文件名:行号；手动任务为 None
    wb: str | None = None  # 回写标记 文件名:行号
    # 拆解步骤：模型生成（点任务标题）或你自己手写，写在任务行下面。
    # 带勾选态、可以勾，但**不是任务**——没有 src、不计时长、不参与回写、不进统计。
    steps: list[PlanStep] = field(default_factory=list)


@dataclass
class WritebackResult:
    """回写结果，直接给页面显示原因用。"""

    src: str
    status: str  # ok / reverted / pending / insufficient / failed
    file: str | None = None
    line: int | None = None
    reason: str | None = None
    remaining: int | None = None


@dataclass
class PlanMeta:
    """每日计划文件头部信息。"""

    available_hours: float | None = None
    generated_at: str | None = None


# ---------------------------------------------------------------- 内部小工具


def _clean_text(body: str) -> str:
    """从 checkbox 正文里剥掉时长标注和破折号尾注，取出任务名。"""
    body = RE_REPEAT.sub("", body)
    body = RE_MINUTES.sub("", body)
    head = _SPLIT_NOTE.split(body, maxsplit=1)[0]
    return head.strip(" \t·-—:：")


def _parse_minutes(body: str) -> tuple[int | None, int]:
    """解析时长标注，返回 (每次分钟数, K 次)。

    先试 `（75min × 2 次）`，不中再试 `（90min）`——顺序反了会把 K 次任务
    误解析成 75min / K=1。
    """
    m = RE_REPEAT.search(body)
    if m:
        return int(m.group("n")), int(m.group("k"))
    m = RE_MINUTES.search(body)
    if m:
        return int(m.group("n")), 1
    return None, 1


def parse_src(src: str | None) -> tuple[str, int] | None:
    """把 `文件名:行号` 拆成 (文件名, 行号)；格式不对返回 None。"""
    if not src or ":" not in src:
        return None
    filename, _, line_str = src.rpartition(":")
    if not filename or not line_str.strip().isdigit():
        return None
    return filename.strip(), int(line_str)


def plan_path(day: str) -> Path:
    """每日计划文件路径：plans/{date}.md。"""
    return config.PLANS_DIR / f"{day}.md"


def group_of(direction: str, task_type: str) -> str:
    """任务属于页面哪一组：main / side / review。

    分组看 task_type 优先（复习单独成组），否则看 direction。
    未分类的方向归到 side，避免任务在页面上消失。
    """
    if task_type == "复习":
        return "review"
    if direction in config.MAIN_DIRECTIONS:
        return "main"
    return "side"


def guess_direction(filename: str) -> str:
    """按文件名关键词推断方向；都匹配不上返回"未分类"。"""
    for direction, keywords in config.DIRECTION_KEYWORDS:
        if any(k in filename for k in keywords):
            return direction
    return config.DEFAULT_DIRECTION


def scan_docs(plan_dir: Path) -> list[Path]:
    """扫描目录下所有 .md 规划文档（按文件名排序）。不存在的目录返回空列表。"""
    if not plan_dir or not plan_dir.exists():
        return []
    return sorted(p for p in plan_dir.glob("*.md") if p.is_file())


# ---------------------------------------------------------------- 规划文档解析


def parse_doc(path: Path) -> list[DocTask]:
    """解析一份规划文档，返回全部 checkbox 任务（含参考项，用 executable 区分）。

    输入：md 文件路径。
    输出：DocTask 列表（按行号升序）。
    失败时：文件不存在 → 抛 FileNotFoundError；编码/权限问题 → 抛 OSError。
    """
    text = path.read_text(encoding="utf-8")
    tasks: list[DocTask] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        m = RE_CHECKBOX.match(line)
        if not m:
            continue
        body = m.group("body")
        minutes, repeat = _parse_minutes(body)
        indent = len(m.group("indent"))
        tasks.append(
            DocTask(
                file=path.name,
                line=idx,
                raw=line,
                indent=indent,
                checked=m.group("mark").lower() == "x",
                text=_clean_text(body),
                minutes=minutes,
                repeat=repeat,
            )
        )
    return tasks


def doc_progress(tasks: list[DocTask]) -> tuple[int, int]:
    """返回 (已完成数, 可执行任务总数)。

    只数带时长标注的——参考项（能力清单 / 验收标准）不进分母，否则进度永远难看。
    """
    todo = [t for t in tasks if t.executable]
    return sum(1 for t in todo if t.checked), len(todo)


def _section_of(path: Path, line: int) -> str:
    """往上找离某一行最近的标题（`#` / `##` / `###`），给摘要用。找不到返回空串。"""
    text = path.read_text(encoding="utf-8").splitlines()
    for i in range(min(line, len(text)) - 1, -1, -1):
        s = text[i].strip()
        if s.startswith("#"):
            return s.lstrip("#").strip()
    return ""


def doc_digest(plan_dir: Path, directions: dict[str, str] | None = None) -> str:
    """把每份规划文档压成一行摘要：方向、完成度、当前章节、下一条未完成任务。

    对话场景用它替代全文——问题没点到任何方向/文件名时只送这个，
    不把几万字文档全塞进提示词（详见 agent.build_chat_docs）。
    """
    directions = directions or {}
    lines: list[str] = []
    for path in scan_docs(plan_dir):
        tasks = parse_doc(path)
        done, total = doc_progress(tasks)
        direction = directions.get(path.name) or guess_direction(path.name)
        pending = [t for t in tasks if t.executable and not t.checked]
        if pending:
            section = _section_of(path, pending[0].line)
            where = f"当前章节「{section}」，" if section else ""
            nxt = f"{where}下一条未完成：{pending[0].text}（{pending[0].minutes}min）"
        else:
            nxt = "已无未完成任务"
        lines.append(f"- {path.name}（方向：{direction}）：完成 {done}/{total}；{nxt}")
    return "\n".join(lines) or "（规划文档目录为空）"


def _similar(a: str, b: str) -> bool:
    """宽松比较两个任务名是否指同一条（模型可能略微改写标题）。"""
    x = _clean_text(a).replace(" ", "")
    y = _clean_text(b).replace(" ", "")
    if not x or not y:
        return False
    return x == y or x in y or y in x


def resolve_doc_ref(
    plan_dir: Path, src: str, hint: str | None = None
) -> tuple[DocTask | None, str | None]:
    """把 `文件名:行号` 定位成真实的 DocTask。

    输入：规划文档目录、src 字符串、hint（计划里的任务标题，用于校验和补偿搜索）。
    输出：(DocTask, None) 或 (None, 失败原因)。
    定位顺序（需求 6.1）：
      1. 按行号取，hint 非空时校验这一行是否还是原来那条
      2. 校验不过 → 全文按 hint 搜索：命中 1 处用，多处/未命中则放弃
    """
    parsed = parse_src(src)
    if not parsed:
        return None, "来源格式不对"
    filename, line_no = parsed

    path = plan_dir / filename
    if not path.exists():
        return None, f"文件不存在：{filename}"

    tasks = parse_doc(path)
    by_line = {t.line: t for t in tasks}
    target = by_line.get(line_no)

    if target is not None and (hint is None or _similar(target.text, hint)):
        return target, None

    if hint is None:
        return None, f"第 {line_no} 行不是可执行任务条目"

    # 行号错位 → 按任务名全文搜索补偿
    matched = [t for t in tasks if _similar(t.text, hint)]
    if len(matched) == 1:
        return matched[0], None
    if len(matched) > 1:
        return None, "匹配到多行，请手动处理"
    return None, "这条任务在文件里已不存在"


# ---------------------------------------------------------------- 每日计划：读


def read_plan(day: str) -> str | None:
    """读 plans/{date}.md 原文；文件不存在返回 None。"""
    path = plan_path(day)
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8")


def parse_plan_meta(text: str) -> PlanMeta:
    """从计划文件头部解析「可用时长 / 生成时间」。"""
    meta = PlanMeta()
    for line in text.splitlines()[:10]:
        m = RE_PLAN_HOURS.match(line)
        if m:
            meta.available_hours = float(m.group("h"))
            continue
        m = RE_PLAN_TIME.match(line)
        if m:
            meta.generated_at = m.group("t")
    return meta


def doc_context(src: str | None, plan_dir: Path, span: int = 5) -> str:
    """取某条任务在规划文档里的上下文（那一行 + 前后各 span 行），给模型拆解用。

    输入：`文件名:行号`（任务 src）、规划文档目录。
    输出：拼好的文本，**带行号**（模型看行号更不容易跑偏）；取不到就回空串。
    只是给提示词当参考，取不到不算错——手动加的任务本来就没有 src。
    """
    parsed = parse_src(src)
    if not parsed:
        return ""
    filename, line = parsed
    try:
        lines = (plan_dir / filename).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    if line < 1 or line > len(lines):
        return ""
    lo = max(1, line - span)
    hi = min(len(lines), line + span)
    return "\n".join(f"{i}: {lines[i - 1]}" for i in range(lo, hi + 1))


def parse_plan(text: str) -> list[PlanTask]:
    """解析每日计划文本，返回任务列表（行号升序）。

    不合规的行直接跳过，不报错——你手动编辑过格式我也不能崩。
    续行：任务行下面连续的 `>` 引用（取第一条当 reason）和 `  - ` 步骤行。
    """
    lines = text.splitlines()
    tasks: list[PlanTask] = []
    for idx, line in enumerate(lines):
        m = RE_PLAN_TASK.match(line)
        if not m:
            continue
        reason = None
        steps: list[PlanStep] = []
        for follow in lines[idx + 1 :]:
            stripped = follow.strip()
            if stripped.startswith(">"):
                if reason is None:
                    reason = stripped.lstrip(">").strip()
                continue
            # 下一行又是任务行 → 当前任务的续行区间到头了。
            # RE_PLAN_STEP 放宽后连 `  - [x] 文字` 都认，而任务行也长这样开头，
            # 必须先用 RE_PLAN_TASK 抢判一次，别把下一条任务当成步骤吞掉。
            if RE_PLAN_TASK.match(follow):
                break
            step_m = RE_PLAN_STEP.match(follow)
            if step_m:
                steps.append(
                    PlanStep(
                        text=step_m.group("text").strip(),
                        checked=(step_m.group("mark") or "").lower() == "x",
                    )
                )
                continue
            # 空行跳过（续行之间允许空行），遇到别的正文就停
            if stripped:
                break
        src_m = RE_SRC.search(line)
        wb_m = RE_WB.search(line)
        tasks.append(
            PlanTask(
                line=idx + 1,
                checked=m.group("mark").lower() == "x",
                direction=m.group("dir").strip(),
                title=m.group("title").strip(),
                minutes=int(m.group("min")),
                task_type=_guess_task_type(line, reason),
                reason=reason,
                src=f"{src_m.group('file').strip()}:{src_m.group('line')}" if src_m else None,
                wb=f"{wb_m.group('file').strip()}:{wb_m.group('line')}" if wb_m else None,
                steps=steps,
            )
        )
    return tasks


def _guess_task_type(raw_line: str, reason: str | None) -> str:
    """从行内容推断任务类型。

    推荐写法是标题里带「复习：」，历史计划里也这样；找不到就当新学。
    复习任务固定 15-20min，可作为兜底判据。
    """
    if "复习" in raw_line or (reason and reason.startswith("复习")):
        return "复习"
    return "新学"


def list_plan_dates() -> list[str]:
    """列出 plans/ 下所有日期（倒序）。只认 YYYY-MM-DD.md，忽略其他文件。"""
    if not config.PLANS_DIR.exists():
        return []
    dates = [p.stem for p in config.PLANS_DIR.glob("*.md") if RE_DATE_NAME.match(p.stem)]
    return sorted(dates, reverse=True)


def read_profile() -> str:
    """读 profile.md 全文；不存在返回空串并打印警告。"""
    if not config.PROFILE_FILE.exists():
        print("[警告] 未找到 profile.md，提示词的【全局设置】段将为空，规划质量会下降")
        return ""
    return config.PROFILE_FILE.read_text(encoding="utf-8")


def find_plan_task(day: str, title: str) -> PlanTask | None:
    """按任务标题在某天的计划里找一条任务。

    输入：日期、任务标题（模型给的，可能和文件里略有出入，用 _similar 宽松匹配）。
    输出：唯一命中就返回它；找不到或命中多条返回 None（由调用方给中文提示）。
    """
    matched = [t for t in parse_plan(read_plan(day) or "") if _similar(t.title, title)]
    return matched[0] if len(matched) == 1 else None


def has_plan_task(day: str, title: str) -> bool:
    """某天的计划里是否已经有一条标题相同的任务。

    与 find_plan_task 的区别：那个要求"唯一命中"，出现重复同名任务时返回 None；
    判重不能这么写——**正是已经重复的时候才更要拦住**，所以这里是"命中任意一条即为真"。
    """
    return any(_similar(t.title, title) for t in parse_plan(read_plan(day) or ""))


# ---------------------------------------------------------------- 每日计划：写


def _atomic_write(path: Path, text: str) -> None:
    """原子写入：先写 .tmp 再 replace，避免半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def render_task_line(task: PlanTask) -> str:
    """把一条任务渲染成 md 行（生成和手动添加共用，保证格式唯一）。"""
    mark = "x" if task.checked else " "
    line = f"- [{mark}] [{task.direction}] {task.title} ({task.minutes}min)"
    if task.src:
        line += f" <!-- src={task.src} -->"
    if task.wb:
        line += f" <!-- wb={task.wb} -->"
    return line


def render_plan(day: str, hours: float, tasks: list[PlanTask]) -> str:
    """把任务列表渲染成完整计划文本。

    输入：日期、可用小时数、任务列表（已排好序）。
    输出：md 文本。空分组不输出小节标题。
    """
    out = [
        f"# {day} 学习计划",
        "",
        f"- 可用时长：{hours:.1f} 小时",
        f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
    ]
    for key, name in (("main", "主线"), ("side", "后路"), ("review", "复习")):
        group = [t for t in tasks if group_of(t.direction, t.task_type) == key]
        if not group:
            continue
        out += [f"## {name}", ""]
        for t in group:
            out.append(render_task_line(t))
            if t.reason:
                out.append(f"  > {t.reason}")
            for step in t.steps:
                out.append(f"  - [{'x' if step.checked else ' '}] {step.text}")
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"


def set_plan_steps(day: str, line: int, steps: list[str]) -> None:
    """把某条任务的拆解步骤写进计划文件（已有的先删掉，整体替换）。

    输入：日期、任务行号（1-based）、步骤文字列表（空列表 = 清掉步骤）。
    参数校验都在 `main.py` 的路由里做过了，这里只管写。
    失败时：行号对不上 / 该行不是任务行 → PlanIOError（页面提示刷新）。
    """
    lines = _read_plan_lines(day)
    if line < 1 or line > len(lines) or not RE_PLAN_TASK.match(lines[line - 1]):
        raise PlanIOError("文件已被修改，请刷新页面")

    # 找这条任务的续行区间：紧随其后的 `>` 理由行和步骤行（0-based 下标从 line 开始）
    start, end = line, line
    while end < len(lines) and (
        lines[end].strip().startswith(">") or RE_PLAN_STEP.match(lines[end])
    ):
        end += 1

    # 旧步骤里已经勾掉的，文字一样的就在新步骤上保住这个勾：重新拆解往往只是改措辞，
    # 不该把你辛苦勾掉的进度清零。对不上的当新步骤。
    done: set[str] = set()
    for line_text in lines[start:end]:
        sm = RE_PLAN_STEP.match(line_text)
        if sm and (sm.group("mark") or "").lower() == "x":
            done.add(sm.group("text").strip())

    # 父任务已经勾了 → 新拆出来的步骤默认也算完成，和“勾大任务会勾满小步骤”保持一致。
    # 父任务没勾 → 新步骤从 [ ] 开始，只保留文字相同的旧勾选。
    parent_checked = (RE_PLAN_TASK.match(lines[line - 1]).group("mark") or "").lower() == "x"

    # 保留理由行（非步骤的续行），步骤整段换成新的
    keep = [line_text for line_text in lines[start:end] if not RE_PLAN_STEP.match(line_text)]
    new = [f"  - [{'x' if (parent_checked or s in done) else ' '}] {s}" for s in steps]
    lines[start:end] = keep + new
    _atomic_write(plan_path(day), "\n".join(lines) + "\n")


def write_plan(day: str, text: str) -> None:
    """原子写入 plans/{date}.md（已存在则覆盖，对应 F15）。"""
    _atomic_write(plan_path(day), text)


def _read_plan_lines(day: str) -> list[str]:
    """读计划文件的行列表；文件不存在抛 PlanIOError。"""
    text = read_plan(day)
    if text is None:
        raise PlanIOError(f"当天还没有计划文件：plans/{day}.md")
    return text.splitlines()


def toggle_plan_task(day: str, line: int) -> PlanTask:
    """翻转某行的勾选态，写回文件，返回改后的任务。

    输入：日期、1-based 行号。
    失败时：行号越界 / 该行不是任务行 → PlanIOError（页面提示刷新）。
    """
    lines = _read_plan_lines(day)
    if line < 1 or line > len(lines):
        raise PlanIOError("文件已被修改，请刷新页面")
    raw = lines[line - 1]
    m = RE_PLAN_TASK.match(raw)
    if not m:
        raise PlanIOError("这一行已经不是任务了，请刷新页面")
    mark = " " if m.group("mark").lower() == "x" else "x"
    # 只替换方括号里那一个字符，缩进和后面的 src / wb 注释原样保留
    lines[line - 1] = raw[: m.start("mark")] + mark + raw[m.end("mark") :]
    _atomic_write(plan_path(day), "\n".join(lines) + "\n")

    for task in parse_plan("\n".join(lines)):
        if task.line == line:
            return task
    raise PlanIOError("这一行已经不是任务了，请刷新页面")


def toggle_plan_step(day: str, line: int, index: int) -> PlanTask:
    """翻转某条任务第 index 个步骤的勾选态（0-based），写回文件。

    输入：日期、任务行号（1-based）、步骤下标（按文件里出现的先后顺序，0-based）。
    输出：改后的 PlanTask（页面拿新的 steps 刷新）。
    失败时：行号/下标对不上 → PlanIOError（页面提示刷新）。
    只动计划文件，不碰规划文档——步骤不是任务，没有 src、不计时长、不进统计。
    """
    lines = _read_plan_lines(day)
    if line < 1 or line > len(lines) or not RE_PLAN_TASK.match(lines[line - 1]):
        raise PlanIOError("文件已被修改，请刷新页面")

    # 按文件顺序收齐这条任务名下的步骤行下标（理由行 `>` 跳过，不占下标）
    idxs: list[int] = []
    end = line
    while end < len(lines) and (
        lines[end].strip().startswith(">") or RE_PLAN_STEP.match(lines[end])
    ):
        if RE_PLAN_STEP.match(lines[end]):
            idxs.append(end)
        end += 1

    if index < 0 or index >= len(idxs):
        raise PlanIOError("这一步已经不在文件里了，请刷新页面")

    i = idxs[index]
    sm = RE_PLAN_STEP.match(lines[i])
    mark = " " if (sm.group("mark") or "").lower() == "x" else "x"
    if sm.group("mark") is None:
        # 老格式 `  - 文字`（没有方括号）→ 在正文前补一个勾选框上去
        pos = sm.start("text")
        lines[i] = f"{lines[i][:pos]}[{mark}] {lines[i][pos:]}"
    else:
        # 只替换方括号里那一个字符，缩进和正文原样保留
        lines[i] = lines[i][: sm.start("mark")] + mark + lines[i][ sm.end("mark") :]
    _atomic_write(plan_path(day), "\n".join(lines) + "\n")

    for task in parse_plan("\n".join(lines)):
        if task.line == line:
            return task
    raise PlanIOError("这一行已经不是任务了，请刷新页面")


def set_all_steps_checked(day: str, line: int, checked: bool) -> None:
    """把某条任务名下的所有小步骤勾选态统一设为 checked（一次写盘）。

    用途：任务↔步骤双向同步——勾/取消整条任务时，把它名下的步骤一并勾满/清空。
    只动计划文件，不碰规划文档（步骤不是任务）。行号对不上或该行不是任务 → PlanIOError。
    """
    lines = _read_plan_lines(day)
    if line < 1 or line > len(lines) or not RE_PLAN_TASK.match(lines[line - 1]):
        raise PlanIOError("文件已被修改，请刷新页面")

    mark = "x" if checked else " "
    end = line
    changed = False
    while end < len(lines) and (
        lines[end].strip().startswith(">") or RE_PLAN_STEP.match(lines[end])
    ):
        sm = RE_PLAN_STEP.match(lines[end])
        if sm:
            cur_checked = (sm.group("mark") or "").lower() == "x"
            if cur_checked != checked:
                if sm.group("mark") is None:
                    # 老格式 `  - 文字`（没有方括号）→ 正文前补一个勾选框
                    pos = sm.start("text")
                    lines[end] = f"{lines[end][:pos]}[{mark}] {lines[end][pos:]}"
                else:
                    # 只替换方括号里那一个字符，缩进和正文原样保留
                    lines[end] = (
                        lines[end][: sm.start("mark")] + mark + lines[end][sm.end("mark") :]
                    )
                changed = True
        end += 1

    if changed:
        _atomic_write(plan_path(day), "\n".join(lines) + "\n")


def retag_plan_directions(filename: str, new_dir: str) -> int:
    """把计划里所有 `src` 指向 filename 的任务行，方向标签改成 new_dir。

    输入：规划文档文件名（如 `数据开发学习路线.md`）、新方向。
    输出：改了几行（0 = 没有任何计划引用它）。
    只在素材页改了方向标签后调用。

    为什么需要它：计划行里的 `[方向]` 是**生成那一刻的快照**，不是活引用。
    素材页改了方向、计划里却还显示旧标签，会让人以为改了没用（实测踩过）。
    这里把历史计划一并回填，让两边对上。
    勾选态、时长、src/wb 注释一律原样保留，只换方括号里那几个字。
    """
    changed = 0
    for day in list_plan_dates():
        lines = _read_plan_lines(day)
        touched = False
        for i, line in enumerate(lines):
            m = RE_PLAN_TASK.match(line)
            if not m or m.group("dir") == new_dir:
                continue
            src_m = RE_SRC.search(line)
            if not src_m or src_m.group("file") != filename:
                continue
            lines[i] = line[: m.start("dir")] + new_dir + line[m.end("dir") :]
            touched = True
            changed += 1
        if touched:
            _atomic_write(plan_path(day), "\n".join(lines) + "\n")
    return changed


def delete_plan_task(day: str, line: int) -> None:
    """删除该任务行 + 紧随其后的理由行（`>` 引用）和拆解步骤行（`  - `）。"""
    lines = _read_plan_lines(day)
    if line < 1 or line > len(lines) or not RE_PLAN_TASK.match(lines[line - 1]):
        raise PlanIOError("文件已被修改，请刷新页面")

    end = line  # 要删掉的行号区间 [line, end]；end 是最后一个续行的下一个（与上面 set_plan_steps 同口径）
    while end < len(lines) and (
        lines[end].strip().startswith(">") or RE_PLAN_STEP.match(lines[end])
    ):
        end += 1
    del lines[line - 1 : end]
    _atomic_write(plan_path(day), "\n".join(lines) + "\n")


def append_plan_task(day: str, task: PlanTask) -> PlanTask:
    """把一条任务插进正确分组，返回带真实行号的任务。

    分组顺序：主线 → 后路 → 复习。目标分组不存在就在文件末尾新建。
    失败时：当天还没有计划文件 → PlanIOError。
    """
    lines = _read_plan_lines(day)
    key = group_of(task.direction, task.task_type)
    name = {"main": "主线", "side": "后路", "review": "复习"}[key]

    header_idx = None
    for i, line in enumerate(lines):
        if line.strip() in (f"## {name}", f"## {name} "):
            header_idx = i
            break

    task_block = [render_task_line(task)]
    if task.reason:
        task_block.append(f"  > {task.reason}")

    if header_idx is None:
        # 没有这个分组 → 在文件末尾新建（补一个空行分隔）
        if lines and lines[-1].strip():
            lines.append("")
        lines += [f"## {name}", ""] + task_block
    else:
        # 分组内最后一个任务行的下一位（跳过理由行）
        end = header_idx + 1
        for i in range(header_idx + 1, len(lines)):
            if lines[i].startswith("## "):
                break
            end = i + 1
        while end > header_idx + 1 and not lines[end - 1].strip():
            end -= 1  # 回退掉分组末尾的空行，插在最后一条任务后面
        lines[end:end] = task_block

    _atomic_write(plan_path(day), "\n".join(lines) + "\n")

    # 重新解析拿到真实行号
    for t in parse_plan("\n".join(lines)):
        if t.title == task.title and t.direction == task.direction:
            return t
    raise PlanIOError("任务写入失败，请刷新页面重试")


# ---------------------------------------------------------------- 回写


@dataclass
class _Ref:
    """某条计划任务对同一个 src 的一次引用。"""

    day: str
    line: int
    checked: bool
    wb: str | None = None


def _collect_refs(src: str) -> list[_Ref]:
    """扫描 plans/ 下全部文件，收集所有引用该 src 的任务行。

    只看**今天及以前**的计划：未来的计划代表"打算做"，不代表"已完成"。
    若把它也算进来，未来计划里那行永远没勾选，回写就会被永久卡在 pending。
    这个排除是按日期动态生效的——今天生成的"明天计划"，到了明天自然进入判定范围。
    """
    cutoff = date.today().isoformat()
    refs: list[_Ref] = []
    for day in list_plan_dates():
        if day > cutoff:
            continue
        text = read_plan(day) or ""
        for t in parse_plan(text):
            if t.src == src:
                refs.append(_Ref(day=day, line=t.line, checked=t.checked, wb=t.wb))
    return refs


def _annotate_wb(refs: list[_Ref], src: str) -> None:
    """给引用该 src 的 plan 行末尾追加 `<!-- wb=src -->`（已有则不重复写）。"""
    by_day: dict[str, list[_Ref]] = {}
    for ref in refs:
        by_day.setdefault(ref.day, []).append(ref)

    for day, day_refs in by_day.items():
        lines = _read_plan_lines(day)
        changed = False
        for ref in day_refs:
            if ref.wb == src:
                continue
            idx = ref.line - 1
            if idx < 0 or idx >= len(lines) or not RE_PLAN_TASK.match(lines[idx]):
                continue
            lines[idx] = f"{lines[idx]} <!-- wb={src} -->"
            changed = True
        if changed:
            _atomic_write(plan_path(day), "\n".join(lines) + "\n")


def writeback(
    plan_dir: Path, src: str, hint: str | None = None, dry_run: bool = False
) -> WritebackResult:
    """执行回写判定与写入（需求 6.2）。

    输入：规划文档目录、src（文件名:行号）、hint（计划里的任务标题，定位用）、
          dry_run（只判定不落盘，页面展示状态时用）。
    输出：WritebackResult，status ∈ ok / pending / insufficient / failed。
    失败时：不抛异常——定位不到就返回 failed + reason，宁可不动也不改错。
    """
    # 0. 来源文件和格式先看一眼：文件都没了就别谈次数了，直接给明确原因
    parsed = parse_src(src)
    if not parsed:
        return WritebackResult(src=src, status="failed", reason="来源格式不对")
    if not (plan_dir / parsed[0]).exists():
        return WritebackResult(src=src, status="failed", reason=f"文件不存在：{parsed[0]}")

    # 1. 从 src 指向的原文解析 K 次（拿不到就按 K=1 处理，后面定位会给出原因）
    # **这里必须和下面第 5 步一样带上 hint**：不带的话，src 行号一漂移就会读错 K——
    # 漂到另一条任务上，会把人家的 repeat 当成自己的（偏大 → 回写永久 pending；
    # 偏小 → 没做够次数就提前回写）；漂到说明段上则静默退化成 K=1。
    doc_task, _ = resolve_doc_ref(plan_dir, src, hint)
    k = doc_task.repeat if doc_task else 1

    # 2. 收集所有引用同一个 src 的当日任务行
    refs = _collect_refs(src)
    if len(refs) < k:
        return WritebackResult(
            src=src,
            status="insufficient",
            remaining=k - len(refs),
            reason=f"还差 {k - len(refs)} 次未排",
        )

    # 3/4. 勾够 K 次才回写（不看那些没勾的引用行）。
    # 原来写的是 any(未勾) → pending，但同一条 src 可能被排进不同天的计划
    # （今天做一次、明天又排一次），后来那张计划没勾就会把回写永久卡住。
    # 改成"已勾数 ≥ K"：既不放松"要做够 K 次"的要求，也不会被多排的那天拖死。
    if len([r for r in refs if r.checked]) < k:
        return WritebackResult(src=src, status="pending")

    # 5. 全部满足 → 定位并改写规划文档
    target, reason = resolve_doc_ref(plan_dir, src, hint)
    if target is None:
        return WritebackResult(src=src, status="failed", reason=reason)

    if dry_run:  # 只看状态，不落盘（页面展示用）
        return WritebackResult(src=src, status="ok", file=target.file, line=target.line)

    if target.checked:
        # 幂等：已经是 - [x] 就不再写文件。这时也**不留 wb 标记**——
        # 分不清这个勾是程序早先盖的还是你自己在编辑器里勾的，
        # 留了标记，将来取消勾选就会把你自己勾的进度误伤掉（见 revert_writeback）。
        return WritebackResult(
            src=src,
            status="ok",
            file=target.file,
            line=target.line,
            reason="规划文档该行本来就是完成状态，未改动",
        )

    _check_doc_line(plan_dir / target.file, target.line)
    _annotate_wb(refs, src)  # wb 标记 = "这个勾是程序盖的章"，撤销时靠它判断

    return WritebackResult(
        src=src, status="ok", file=target.file, line=target.line, reason=None
    )


def _remove_wb(src: str) -> None:
    """把所有引用该 src 的 plan 行末尾的 `<!-- wb=... -->` 标记去掉（_annotate_wb 的逆操作）。"""
    by_day: dict[str, list[_Ref]] = {}
    for ref in _collect_refs(src):
        if ref.wb:
            by_day.setdefault(ref.day, []).append(ref)

    for day, day_refs in by_day.items():
        lines = _read_plan_lines(day)
        changed = False
        for ref in day_refs:
            idx = ref.line - 1
            if idx < 0 or idx >= len(lines):
                continue
            lines[idx] = RE_WB.sub("", lines[idx]).rstrip()
            changed = True
        if changed:
            _atomic_write(plan_path(day), "\n".join(lines) + "\n")


def revert_writeback(
    plan_dir: Path, src: str, hint: str | None = None
) -> WritebackResult:
    """撤销回写：取消勾选时把规划文档里被程序盖的 `- [x]` 改回 `- [ ]`。

    输入：规划文档目录、src（文件名:行号，取自 plan 行的 wb 标记）、
          hint（计划里的任务标题——和 writeback 一样，行号漂移时靠名字找回那一行）。
    输出：WritebackResult，status ∈ reverted / failed。
    判定依据：plan 行末尾的 `<!-- wb=... -->`。有它才说明这个完成态是程序写的，
    才敢撤回；没有就不动，免得抹掉你自己在编辑器里勾的进度。
    """
    if not parse_src(src):
        return WritebackResult(src=src, status="failed", reason="来源格式不对")

    target, reason = resolve_doc_ref(plan_dir, src, hint)
    if target is None:
        return WritebackResult(src=src, status="failed", reason=reason)

    try:
        if target.checked:
            _uncheck_doc_line(plan_dir / target.file, target.line)
    except PlanIOError as e:
        return WritebackResult(src=src, status="failed", reason=str(e))

    _remove_wb(src)
    return WritebackResult(src=src, status="reverted", file=target.file, line=target.line)


def _check_doc_line(path: Path, line: int) -> None:
    """把规划文档第 line 行从 `- [ ]` 改成 `- [x]`（保留缩进和内容）。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    if line < 1 or line > len(lines):
        raise PlanIOError("目标行号已越界，请刷新页面")
    raw = lines[line - 1]
    m = RE_CHECKBOX.match(raw)
    if not m:
        raise PlanIOError("目标行已不是任务条目，请刷新页面")
    lines[line - 1] = f"{m.group('indent')}- [x] {m.group('body')}"
    _atomic_write(path, "\n".join(lines) + "\n")


def _uncheck_doc_line(path: Path, line: int) -> None:
    """把规划文档第 line 行从 `- [x]` 改回 `- [ ]`（保留缩进和内容）。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    if line < 1 or line > len(lines):
        raise PlanIOError("目标行号已越界，请刷新页面")
    raw = lines[line - 1]
    m = RE_CHECKBOX.match(raw)
    if not m:
        raise PlanIOError("目标行已不是任务条目，请刷新页面")
    lines[line - 1] = f"{m.group('indent')}- [ ] {m.group('body')}"
    _atomic_write(path, "\n".join(lines) + "\n")


# ---------------------------------------------------------------- 自测入口

if __name__ == "__main__":
    print("=" * 70)
    print("mdio 自测：解析规划文档")
    print("=" * 70)

    for path in scan_docs(config.DEFAULT_PLAN_DIR):
        tasks = parse_doc(path)
        done, total = doc_progress(tasks)
        print(f"\n[{path.name}] 进度 {done}/{total}，checkbox 共 {len(tasks)} 条")
        for t in tasks:
            flag = "x" if t.checked else " "
            mins = f"{t.minutes}min" + (f" × {t.repeat}次" if t.repeat > 1 else "")
            if not t.executable:
                mins = "参考项"
            print(f"  L{t.line:>3} [{flag}] {mins:<14} {t.text[:44]}")

    print("\n" + "=" * 70)
    print("mdio 自测：解析已有每日计划")
    print("=" * 70)

    dates = list_plan_dates()
    if not dates:
        print("plans/ 下还没有任何计划文件（正常，还没生成过）")
    for day in dates:
        text = read_plan(day) or ""
        meta = parse_plan_meta(text)
        tasks = parse_plan(text)
        print(f"\n[{day}] 可用 {meta.available_hours}h，生成于 {meta.generated_at}，{len(tasks)} 条")
        for t in tasks:
            flag = "x" if t.checked else " "
            print(
                f"  L{t.line:>3} [{flag}] [{t.direction}] {t.title} "
                f"({t.minutes}min/type={t.task_type}) src={t.src} wb={t.wb}"
            )