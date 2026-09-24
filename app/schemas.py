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
    is_today: bool  # 由后端判定，前端不要自己算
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


class JobCreatedOut(BaseModel):
    job_id: str


class JobStatus(BaseModel):
    status: str  # running / done / error
    step: int | None = None
    total_steps: int | None = None
    message: str | None = None
    result: dict | None = None