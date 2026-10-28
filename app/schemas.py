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
    # 方向清单（主线在前、后路在后）——两张页面的下拉只认这里，config.py 是唯一权威
    all_directions: list[str]
    default_direction: str  # 「未分类」这类兜底标签，拼在清单最后


# ---------------------------------------------------------------- 模型配置


class LLMProviderOut(BaseModel):
    """一家模型供应商的当前设置。

    api_key **一律不回传**，只回 has_key —— 页面据此决定 Key 输入框的占位文案。
    """

    provider: str  # 代号：bailian / ark / sensenova / local / custom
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
    activate：
      True（默认）= 保存这一家并**立刻设为当前**（老的"保存并启用"行为，保持兼容）；
      False = 只把填了的字段存起来，不动"当前用的是哪家"——配置页的【保存】走这条。
    """

    provider: str
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    activate: bool = True


class LLMActiveIn(BaseModel):
    """配置页【设为当前】：只切换启用哪一家，不改任何地址 / 模型名 / Key。"""

    provider: str


class LLMTestOut(BaseModel):
    ok: bool = True
    reply: str = ""  # 模型原话，截断后的，给用户看一眼证明真通了


class LLMModelsOut(BaseModel):
    """对话栏模型下拉的候选列表。

    直接问服务商 GET {base_url}/models 拿到的 id（已剔掉明确下线的），
    current 是当前正在用的那个（即使它不在列表里，前端也要把它选中）。
    """

    provider: str
    current: str = ""
    models: list[str] = []


class QuotaOut(BaseModel):
    """当前模型账户的额度（顶栏额度胶囊的数据源，需求 F48）。

    best-effort：查不到就 ok=False + note 写清楚为什么——额度只是个展示件，
    对面接口挂了不该让整个请求失败，所以这个接口永远 200。Key 永不回传。
    """

    ok: bool  # 是否真的拿到了数字
    provider: str  # 供应商代号（bailian / ark / sensenova / local / custom）
    label: str  # 中文名，页面直接显示
    model: str  # 当前模型名
    checked_at: str  # 查询时刻（服务器本地时间，前端原样展示）
    amount: float | None = None  # 总可用余额（单位见 currency）
    currency: str | None = None  # CNY / USD
    is_available: bool | None = None  # 平台自己判的"还够不够用"（DeepSeek 有）
    low: bool = False  # 低于 config.QUOTA_LOW_AMOUNT——服务端算好，前端只管变色
    note: str | None = None  # 人话说明：失败原因 / 口径差异 / 免费档提示
    # ---- token 口径（余额是钱，"还剩多少 token"按单价折算，属估算）----
    tokens_left: int | None = None  # 余额还能买多少 token；None = 免费档不限量
    price_note: str | None = None  # 折算用的单价口径（页面上标"估算"，别让人当真


# ---------------------------------------------------------------- Token 用量


class UsageSceneOut(BaseModel):
    """按场景分组的一行（用量页里"生成 / 对话 / 拆解 各烧了多少"）。"""

    scene: str
    calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost: float


class UsageDayOut(BaseModel):
    """某一天的用量汇总。用量页的柱状图按这个数组画。"""

    day: str
    calls: int
    total_tokens: int
    cost: float


class UsageOut(BaseModel):
    """/api/llm/usage 的响应：今日消耗 + 最近 N 天趋势 + 场景分组 + 余额折算的 token。

    today 为空字典时说明一条用量都没记到（对面不回 usage 字段，或还没调过模型）——
    前端要显示"暂无记录"而不是 0，0 和"没数据"是两回事。
    """

    today: UsageSceneOut | None = None  # 今天合计（没有记录则 None）
    today_tokens: int = 0  # 今天总共多少 token（没记录也是 0，配合上一条区分"零消耗"）
    days: list[UsageDayOut] = []  # 最近 N 天（升序，给图表用）
    scenes: list[UsageSceneOut] = []  # 今天按场景分组
    recent: list[UsageSceneOut] = []  # 最近的调用（每行一次调用，未分组）
    days_back: int = 14  # days 覆盖的天数
    token_left: int | None = None  # 余额折算的可用 token；None = 免费档/查不到
    amount: float | None = None  # 余额（同一币种，单位元）；方舟免费额度这类没有"金额"概念 → None
    currency: str | None = None
    quota_ok: bool = False  # 余额本身查到了没有（false 时 token_left 无意义）
    quota_note: str | None = None
    low: bool = False  # token/余额偏低——服务端按 config.QUOTA_LOW_* 算好，前端只管变色
    model: str = ""
    label: str = ""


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
    message: str | None = None  # 可选的补充说明（如"已同步更新 5 条计划"）


# ---------------------------------------------------------------- 每日计划


class PlanStepView(BaseModel):
    """一条拆解小步骤：文字 + 勾选态。"""

    text: str
    checked: bool = False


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
    # 拆解出来的小步骤（点任务标题时由模型生成、或你自己手写，存在计划文件里）。
    # 可以勾，但**不是任务**：没有 src、不计时长、不参与回写、不进统计。
    steps: list[PlanStepView] = []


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
    # 是否触发回写学习路线.md。默认 True（手动勾/取消任务即回写，旧行为不变）；
    # 步骤联动自动勾父任务时传 False：只更新勾选与进度，回写交给用户显式确认。
    writeback: bool = True


class ToggleResult(BaseModel):
    task: PlanTaskView
    writebacks: list[WritebackView] = []
    plan: PlanDetail
    # 本次是否因"步骤全勾完"而自动把父任务勾上了（v4.27 起：勾满步骤会连回写一起做）。
    auto_checked: bool = False
    # 历史遗留字段：v4.16~v4.26 靠它让前端弹【回写路线】确认按钮。v4.27 起勾满步骤已自动回写，
    # 本字段恒为 False，仅为兼容旧前端缓存保留，别再依赖它。
    suggest_writeback: bool = False
    # 勾选「今日一题」时的记账结果（写成功/台账已有/Excel 占用/取消勾选保留台账）。
    notices: list[str] = []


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


class BgJobStatus(BaseModel):
    """聊天 / 拆解后台任务的状态（app/bg_jobs 注册表）。"""

    job_id: str
    status: str  # running / done / error
    message: str = ""
    result: dict | None = None
    error: str | None = None


class StepsJobOut(BaseModel):
    """某条任务正在跑的拆解 job（刷新后恢复"解析中"用）。"""

    job_id: str
    line: int


class StepsJobsRunningOut(BaseModel):
    jobs: list[StepsJobOut]


# ---------------------------------------------------------------- 对话协商


class ChatSessionOut(BaseModel):
    """一条会话（对话列表里的一项）。"""

    id: int
    title: str
    day: str  # 创建当天的日期，只作标签
    updated_at: datetime
    message_count: int = 0  # 这条会话里已有多少条消息
    running: bool = False  # 后台是否正在为它生成回复（在跑的不允许删）


class ChatSessionListOut(BaseModel):
    sessions: list[ChatSessionOut]


class ChatSessionIn(BaseModel):
    title: str


class ChatSessionsDeleteIn(BaseModel):
    """批量删除会话。ids 至少一条，重复 id 由后端去重。"""

    ids: list[int] = Field(min_length=1)


class ChatSessionsDeleteOut(BaseModel):
    deleted: int
    skipped_running: int = 0  # 正在回复、被保护未删的会话数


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
    detail: str | None = None  # 执行后的补充结果（如 swap 换题后的新每日一题标题），回灌+展示用


class ActionRunItem(BaseModel):
    """用户点确认后回传的一条动作。"""

    type: str
    params: dict = {}


class ActionRunIn(BaseModel):
    actions: list[ActionRunItem] = []


class ChatActionsOut(BaseModel):
    actions: list[ActionView] = []
    # 确认后模型再跑一轮收尾带回的结果（向后兼容，都有默认值）：
    reply: str = ""  # 收尾人话（如 swap 后"已经帮你换成 XX"）
    request: str = ""  # 收尾轮若还带调整要求
    pending: list[ActionView] = []  # 收尾轮里模型新提议的、仍需确认的动作


class ChatOut(BaseModel):
    reply: str  # 模型给的解释
    request: str  # 本轮的调整要求，可能为空串
    messages: list[ChatMessageOut]
    actions: list[ActionView] = []  # 本轮已执行（含失败）的动作
    pending: list[ActionView] = []  # 危险动作，等用户点确认