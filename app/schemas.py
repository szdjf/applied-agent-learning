"""Pydantic 请求 / 响应模型。

只做数据形状定义和基础校验，不写业务逻辑。
"""

from datetime import datetime

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- 我的想法


class NoteIn(BaseModel):
    content: str


class NoteOut(BaseModel):
    id: int
    content: str
    created_at: datetime


# ---------------------------------------------------------------- 设置


class SettingIn(BaseModel):
    plan_dir: str


class SettingsOut(BaseModel):
    plan_dir: str
    plan_dir_exists: bool
    suggested_hours: float


# ---------------------------------------------------------------- 模型配置


class LLMProviderOut(BaseModel):
    """一家模型供应商的当前设置。

    api_key **一律不回传**，只回 has_key —— 页面据此决定 Key 输入框的占位文案。
    """

    provider: str  # 代号：glm / deepseek / custom
    label: str  # 中文名，给页面上的切换按钮用
    base_url: str
    model: str
    has_key: bool


class LLMOut(BaseModel):
    active: str  # 当前启用的代号
    active_label: str
    providers: list[LLMProviderOut]


class LLMIn(BaseModel):
    """保存 / 测试模型设置。

    api_key 留空 = 不改动已保存的 Key（因为页面上拿不到 Key，不能要求每次重填）。
    """

    provider: str
    base_url: str = ""
    model: str = ""
    api_key: str = ""


class LLMTestOut(BaseModel):
    ok: bool = True
    reply: str = ""  # 模型原话，截断后的，给用户看一眼证明真通了


# ---------------------------------------------------------------- 规划文档


class DocSummary(BaseModel):
    file: str
    direction: str
    direction_locked: bool  # True = 方向来自 doc_meta（手动指定过）
    done: int
    total: int
    is_main: bool


class DocListOut(BaseModel):
    plan_dir: str
    truncated: bool = False  # 预留给超限截断提示
    docs: list[DocSummary]
    message: str | None = None


class DocDetailOut(BaseModel):
    file: str
    direction: str
    direction_locked: bool
    raw_text: str
    task_count: int
    done_count: int


class DirectionIn(BaseModel):
    direction: str


class OkOut(BaseModel):
    ok: bool = True


# ---------------------------------------------------------------- 每日计划


class PlanTaskView(BaseModel):
    line: int  # 1-based 行号，兼作 task_id
    checked: bool
    direction: str
    title: str
    minutes: int
    task_type: str
    reason: str | None = None
    src: str | None = None
    wb: str | None = None
    # 拆解出来的小步骤（点任务标题时由模型生成，存在计划文件里）。
    # 只是"怎么做"的提示，不是任务：不计时长、不参与回写、不进统计。
    steps: list[str] = []


class WritebackView(BaseModel):
    src: str
    status: str  # ok / reverted / pending / insufficient / failed
    file: str | None = None
    line: int | None = None
    reason: str | None = None
    remaining: int | None = None


class PlanGroups(BaseModel):
    main: list[PlanTaskView]
    side: list[PlanTaskView]
    review: list[PlanTaskView]


class PlanStats(BaseModel):
    total: int
    done: int
    minutes_main: int
    minutes_side: int
    minutes_review: int
    main_ratio: float


class PlanDetail(BaseModel):
    date: str
    date_state: str  # past / today / future，由后端判定，前端不要自己算
    can_generate: bool  # 能否生成：今天起 MAX_FUTURE_DAYS 天内
    exists: bool
    available_hours: float | None = None
    generated_at: str | None = None
    groups: PlanGroups
    stats: PlanStats
    writebacks: list[WritebackView] = []


class PlanDatesOut(BaseModel):
    dates: list[str]


class TaskIn(BaseModel):
    """手动添加的任务（孤儿任务：无 src、不参与回写）。"""

    direction: str
    title: str
    minutes: int = Field(gt=0, le=1440)
    task_type: str = "新学"
    reason: str | None = None


class ToggleIn(BaseModel):
    checked: bool


class ToggleResult(BaseModel):
    task: PlanTaskView
    writebacks: list[WritebackView] = []
    plan: PlanDetail


# ---------------------------------------------------------------- 异步生成


class GenerateIn(BaseModel):
    available_hours: float = Field(gt=0, le=24)
    # True = 按对话讨论结论重排（把当前会话的调整要求带进生成管线）
    use_chat: bool = False
    # use_chat=True 时必填：用哪条会话的结论（"当前会话"由前端指明）
    session_id: int | None = None


class JobCreatedOut(BaseModel):
    job_id: str


class JobStatus(BaseModel):
    status: str  # running / done / error
    step: int | None = None
    total_steps: int | None = None
    message: str | None = None
    result: dict | None = None


# ---------------------------------------------------------------- 对话协商


class ChatSessionOut(BaseModel):
    """一条会话（对话列表里的一项）。"""

    id: int
    title: str
    day: str  # 创建当天的日期，只作标签
    updated_at: datetime


class ChatSessionListOut(BaseModel):
    sessions: list[ChatSessionOut]


class ChatSessionIn(BaseModel):
    title: str


class ChatMessageOut(BaseModel):
    id: int
    role: str  # user / assistant
    content: str
    request: str | None = None  # 本轮的调整要求（重排时会用到）
    created_at: datetime


class ChatLogOut(BaseModel):
    session_id: int
    title: str
    messages: list[ChatMessageOut]
    has_request: bool  # 有没有可用的调整要求（前端据此决定重排按钮能不能点）


class ChatIn(BaseModel):
    question: str = Field(min_length=1)


class ActionView(BaseModel):
    """一条 Agent 动作（已执行的、待确认的都用它）。"""

    type: str
    params: dict = {}  # 原始参数：待确认的动作要原样回传给后端执行
    label: str  # 中文说明，由代码生成，不由模型给
    danger: bool = False
    ok: bool | None = None  # None = 还没执行（等用户确认）
    error: str | None = None


class ActionRunItem(BaseModel):
    """用户点确认后回传的一条动作。"""

    type: str
    params: dict = {}


class ActionRunIn(BaseModel):
    actions: list[ActionRunItem] = []


class ChatActionsOut(BaseModel):
    actions: list[ActionView] = []


class ChatOut(BaseModel):
    reply: str  # 模型给的解释
    request: str  # 本轮的调整要求，可能为空串
    messages: list[ChatMessageOut]
    actions: list[ActionView] = []  # 本轮已执行（含失败）的动作
    pending: list[ActionView] = []  # 危险动作，等用户点确认