"""FastAPI 接口层：页面托管 + 业务 API。

分层纪律：接口层只做参数校验和调用，业务规则（md 解析、提示词、回写算法）
都在服务层（mdio.py / agent.py / jobs.py）。业务路由在开发第 3~5 步逐步挂上。
"""

import json
import re
from contextlib import asynccontextmanager
from datetime import date as date_cls
from datetime import datetime, timedelta
from pathlib import Path

import config
from app import agent, jobs, mdio
from app.database import SessionLocal, get_db, init_db
from app.models import ChatMessage, ChatSession, DocMeta, Note, Setting
from app.schemas import (
    ActionRunIn,
    ActionView,
    ChatActionsOut,
    ChatIn,
    ChatLogOut,
    ChatMessageOut,
    ChatOut,
    ChatSessionIn,
    ChatSessionListOut,
    ChatSessionOut,
    DirectionIn,
    DocDetailOut,
    DocListOut,
    DocSummary,
    GenerateIn,
    JobCreatedOut,
    JobStatus,
    LLMIn,
    LLMOut,
    LLMProviderOut,
    LLMTestOut,
    NoteIn,
    NoteOut,
    OkOut,
    PlanDatesOut,
    PlanDetail,
    PlanGroups,
    PlanStats,
    PlanTaskView,
    SettingIn,
    SettingsOut,
    TaskIn,
    ToggleIn,
    ToggleResult,
    WritebackView,
)
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from sqlalchemy.orm import Session

RE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """启动时建目录 + 建表（幂等）。"""
    config.PLANS_DIR.mkdir(parents=True, exist_ok=True)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    init_db()
    yield


app = FastAPI(
    title="每日学习规划系统",
    description="本地运行的学习调度员：主线优先、连续推进、顺手复习",
    version="1.0.0",
    lifespan=lifespan,
)

# 静态资源（api.js 等）；页面本身按路由单独返回
config.STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")


def _page(filename: str) -> FileResponse:
    """返回静态页面。

    输入：页面文件名（如 plan.html）。
    输出：FileResponse。
    失败时：文件不存在 → 404 + 中文提示（而不是 500）。
    """
    path = config.STATIC_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"页面文件不存在：{filename}")
    return FileResponse(path)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    """今日计划页。"""
    return _page("plan.html")


@app.get("/materials", include_in_schema=False)
def materials() -> FileResponse:
    """学习素材页。"""
    return _page("materials.html")


# ================================================================ 服务层小工具


def _plan_dir(db: Session) -> Path:
    """当前生效的规划文档目录：settings 里存过就用它，否则用默认目录。"""
    row = db.get(Setting, config.DB_KEY_PLAN_DIR)
    value = (row.value or "").strip() if row else ""
    return Path(value) if value else config.DEFAULT_PLAN_DIR


def _safe_doc_path(plan_dir: Path, filename: str) -> Path:
    """把文件名拼成安全路径：只允许该目录下的单层 .md 文件，挡住路径穿越。"""
    if filename != Path(filename).name or filename.startswith("."):
        raise HTTPException(status_code=400, detail="文件名不合法")
    path = plan_dir / filename
    if path.suffix.lower() != ".md" or not path.exists():
        raise HTTPException(status_code=404, detail=f"规划文档不存在：{filename}")
    return path


def _direction_of(db: Session, filename: str) -> tuple[str, bool]:
    """方向标签：优先 doc_meta（手动指定过），否则按文件名推断。

    返回 (方向, 是否手动锁定)。
    """
    meta = db.get(DocMeta, filename)
    if meta and (meta.direction or "").strip():
        return meta.direction.strip(), True
    return mdio.guess_direction(filename), False


# ================================================================ 我的想法（notes）


@app.get("/api/notes", tags=["我的想法"])
def list_notes(db: Session = Depends(get_db)) -> dict:
    """笔记列表，按创建时间倒序。"""
    rows = db.query(Note).order_by(Note.created_at.desc(), Note.id.desc()).all()
    items = [NoteOut(id=r.id, content=r.content, created_at=r.created_at) for r in rows]
    return {"items": items}


@app.post("/api/notes", response_model=NoteOut, tags=["我的想法"])
def create_note(payload: NoteIn, db: Session = Depends(get_db)) -> Note:
    """新增笔记；内容去空白后为空 → 400。"""
    content = payload.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="笔记内容不能为空")
    note = Note(content=content)
    db.add(note)
    db.commit()
    db.refresh(note)
    return note


@app.put("/api/notes/{note_id}", response_model=NoteOut, tags=["我的想法"])
def update_note(note_id: int, payload: NoteIn, db: Session = Depends(get_db)) -> Note:
    """编辑笔记；不存在 → 404。"""
    note = db.get(Note, note_id)
    if note is None:
        raise HTTPException(status_code=404, detail="笔记不存在")
    content = payload.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="笔记内容不能为空")
    note.content = content
    db.commit()
    db.refresh(note)
    return note


@app.delete("/api/notes/{note_id}", response_model=OkOut, tags=["我的想法"])
def delete_note(note_id: int, db: Session = Depends(get_db)) -> OkOut:
    """删除笔记；不存在 → 404。"""
    note = db.get(Note, note_id)
    if note is None:
        raise HTTPException(status_code=404, detail="笔记不存在")
    db.delete(note)
    db.commit()
    return OkOut()


# ================================================================ 设置与规划文档


@app.get("/api/settings", response_model=SettingsOut, tags=["设置"])
def get_settings(db: Session = Depends(get_db)) -> SettingsOut:
    """设置 + 今日建议可用时长（首页预填用，按星期几算，不入库）。"""
    plan_dir = _plan_dir(db)
    return SettingsOut(
        plan_dir=str(plan_dir),
        plan_dir_exists=plan_dir.exists(),
        suggested_hours=config.suggest_hours(),
    )


@app.put("/api/settings", response_model=SettingsOut, tags=["设置"])
def update_settings(payload: SettingIn, db: Session = Depends(get_db)) -> SettingsOut:
    """只改规划文档目录；目录不存在 → 400 并说明。"""
    value = (payload.plan_dir or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail="目录路径不能为空")
    if not Path(value).is_dir():
        raise HTTPException(status_code=400, detail=f"目录不存在：{value}")

    row = db.get(Setting, config.DB_KEY_PLAN_DIR)
    if row is None:
        db.add(Setting(key=config.DB_KEY_PLAN_DIR, value=value))
    else:
        row.value = value
    db.commit()

    return SettingsOut(
        plan_dir=value,
        plan_dir_exists=True,
        suggested_hours=config.suggest_hours(),
    )


@app.get("/api/docs", response_model=DocListOut, tags=["规划文档"])
def list_docs(db: Session = Depends(get_db)) -> DocListOut:
    """扫描规划文档目录（每次调用都重新解析，不做缓存，对应 F9）。"""
    plan_dir = _plan_dir(db)
    docs: list[DocSummary] = []
    for path in mdio.scan_docs(plan_dir):
        done, total = mdio.doc_progress(mdio.parse_doc(path))
        direction, locked = _direction_of(db, path.name)
        docs.append(
            DocSummary(
                file=path.name,
                direction=direction,
                direction_locked=locked,
                done=done,
                total=total,
                is_main=direction in config.MAIN_DIRECTIONS,
            )
        )

    message = None
    if not plan_dir.exists():
        message = f"目录不存在：{plan_dir}"
    elif not docs:
        message = "请把你的路线 md 放进该目录"
    return DocListOut(plan_dir=str(plan_dir), docs=docs, message=message)


@app.get("/api/docs/{filename}", response_model=DocDetailOut, tags=["规划文档"])
def get_doc(filename: str, db: Session = Depends(get_db)) -> DocDetailOut:
    """查看规划文档全文（只读，勾选请在你的编辑器里做）。"""
    plan_dir = _plan_dir(db)
    path = _safe_doc_path(plan_dir, filename)
    tasks = mdio.parse_doc(path)
    done, total = mdio.doc_progress(tasks)
    direction, locked = _direction_of(db, filename)
    return DocDetailOut(
        file=filename,
        direction=direction,
        direction_locked=locked,
        raw_text=path.read_text(encoding="utf-8"),
        task_count=total,
        done_count=done,
    )


@app.put("/api/docs/{filename}/direction", response_model=OkOut, tags=["规划文档"])
def set_doc_direction(
    filename: str, payload: DirectionIn, db: Session = Depends(get_db)
) -> OkOut:
    """手动指定方向标签（写 doc_meta）。"""
    plan_dir = _plan_dir(db)
    _safe_doc_path(plan_dir, filename)

    direction = (payload.direction or "").strip()
    if not direction:
        raise HTTPException(status_code=400, detail="方向不能为空")

    meta = db.get(DocMeta, filename)
    if meta is None:
        db.add(DocMeta(file_path=filename, direction=direction))
    else:
        meta.direction = direction
    db.commit()
    return OkOut()


# ================================================================ 模型配置


def _llm_store(db: Session) -> dict:
    """读 settings 里的模型配置（一段 JSON）。没配过 / 内容坏了 → 空 dict。"""
    row = db.get(Setting, config.DB_KEY_LLM)
    if not (row and row.value):
        return {}
    try:
        data = json.loads(row.value)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _save_llm_store(db: Session, store: dict) -> None:
    """把模型配置整段写回 settings（覆盖式，不做增量）。"""
    value = json.dumps(store, ensure_ascii=False)
    row = db.get(Setting, config.DB_KEY_LLM)
    if row is None:
        db.add(Setting(key=config.DB_KEY_LLM, value=value))
    else:
        row.value = value
    db.commit()


def _llm_active(db: Session) -> str:
    """当前启用的是哪一家。配置里没写 / 写了个不认识的名字 → 退回预设的默认家。"""
    active = str(_llm_store(db).get("active") or "").strip()
    return active if active in config.LLM_PRESETS else config.DEFAULT_LLM_PROVIDER


def _llm_fields(db: Session, provider: str) -> dict:
    """某一家当前生效的 地址 / 模型名 / Key。

    取值顺序：页面上存过的 → 出厂预设。Key 多一层：页面没存过就去环境变量里找
    （.env 里的 GLM_API_KEY / DEEPSEEK_API_KEY），这样"只配 .env 也能用"的老用法不变。
    """
    preset = config.LLM_PRESETS[provider]
    saved = (_llm_store(db).get("providers") or {}).get(provider) or {}
    return {
        "base_url": str(saved.get("base_url") or preset["base_url"]).strip(),
        "model": str(saved.get("model") or preset["model"]).strip(),
        "api_key": str(saved.get("api_key") or config.env_api_key(provider)).strip(),
    }


def _llm_config(db: Session) -> agent.LLMConfig:
    """组装成 agent 要的那套调用配置（三步管线、对话都从这儿取）。"""
    return agent.LLMConfig(**_llm_fields(db, _llm_active(db)))


def _llm_out(db: Session) -> LLMOut:
    """接口响应：每家一份设置，**不含 Key**。"""
    active = _llm_active(db)
    providers = []
    for key, preset in config.LLM_PRESETS.items():
        fields = _llm_fields(db, key)
        providers.append(
            LLMProviderOut(
                provider=key,
                label=preset["label"],
                base_url=fields["base_url"],
                model=fields["model"],
                has_key=bool(fields["api_key"]),
            )
        )
    return LLMOut(
        active=active, active_label=config.LLM_PRESETS[active]["label"], providers=providers
    )


def _check_llm(payload: LLMIn, db: Session) -> agent.LLMConfig:
    """把页面传来的设置校验成一套可用配置（保存和测试共用）。"""
    provider = (payload.provider or "").strip()
    if provider not in config.LLM_PRESETS:
        raise HTTPException(status_code=400, detail=f"未知的模型供应商：{provider}")

    saved = _llm_fields(db, provider)
    llm = agent.LLMConfig(
        # 页面值优先，留空了才用已保存/预设的；结尾斜杠统一去掉，免得拼出 //chat/completions
        base_url=(payload.base_url or saved["base_url"]).strip().rstrip("/"),
        model=(payload.model or saved["model"]).strip(),
        api_key=(payload.api_key or "").strip() or saved["api_key"],
    )
    if not llm.base_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="接口地址要以 http:// 或 https:// 开头")
    if not llm.model:
        raise HTTPException(status_code=400, detail="模型名不能为空")
    if not llm.api_key:
        raise HTTPException(
            status_code=400, detail=f"请填「{config.LLM_PRESETS[provider]['label']}」的 API Key"
        )
    return llm


@app.get("/api/llm", response_model=LLMOut, tags=["模型"])
def get_llm(db: Session = Depends(get_db)) -> LLMOut:
    """当前用的哪家 + 每家的设置。Key 只回"有没有"，不回内容。"""
    return _llm_out(db)


@app.put("/api/llm", response_model=LLMOut, tags=["模型"])
def save_llm(payload: LLMIn, db: Session = Depends(get_db)) -> LLMOut:
    """保存某一家的设置，并**立即启用它**——这就是"换模型"这个动作。

    api_key 留空 = 不改动已保存的 Key。
    """
    llm = _check_llm(payload, db)

    provider = (payload.provider or "").strip()
    store = _llm_store(db)
    # 校验全过了才动 store：上面任何一步 raise，这里的改动都还只活在内存里，没落库
    saved = store.setdefault("providers", {}).setdefault(provider, {})
    saved["base_url"] = llm.base_url
    saved["model"] = llm.model
    if (payload.api_key or "").strip():
        saved["api_key"] = payload.api_key.strip()
    store["active"] = provider
    _save_llm_store(db, store)
    return _llm_out(db)


@app.post("/api/llm/test", response_model=LLMTestOut, tags=["模型"])
def test_llm(payload: LLMIn, db: Session = Depends(get_db)) -> LLMTestOut:
    """拿页面上的值真发一次请求，确认地址 / 模型名 / Key 这三样能不能通。

    故意写成同步 def（agent.call_llm 是同步 httpx，写成 async 会卡住事件循环）。
    """
    llm = _check_llm(payload, db)
    try:
        reply = agent.call_llm(
            [{"role": "user", "content": "只回复两个字：可用"}], json_mode=False, llm=llm
        )
    except agent.AgentError as e:
        # 502：错在对面（地址不通 / Key 不对 / 模型名不存在），不在我们的代码
        raise HTTPException(status_code=502, detail=str(e))
    return LLMTestOut(reply=reply.strip()[:40])


# ================================================================ 每日计划


def _check_day(day: str) -> str:
    """校验日期是真实的 YYYY-MM-DD，不合格 → 400。"""
    if not RE_DATE.match(day):
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    try:
        date_cls.fromisoformat(day)
    except ValueError:
        raise HTTPException(status_code=400, detail="这个日期不存在")
    return day


def _directions_map(db: Session, plan_dir: Path) -> dict[str, str]:
    """文件名 → 方向 的映射（doc_meta 优先，否则按文件名推断）。"""
    return {p.name: _direction_of(db, p.name)[0] for p in mdio.scan_docs(plan_dir)}


def _view(task: mdio.PlanTask) -> PlanTaskView:
    """PlanTask → 页面用的视图对象。"""
    return PlanTaskView(
        line=task.line,
        checked=task.checked,
        direction=task.direction,
        title=task.title,
        minutes=task.minutes,
        task_type=task.task_type,
        reason=task.reason,
        src=task.src,
        wb=task.wb,
        steps=task.steps,
    )


def _wb_view(result: mdio.WritebackResult) -> WritebackView:
    """WritebackResult → 页面用的视图对象。"""
    return WritebackView(
        src=result.src,
        status=result.status,
        file=result.file,
        line=result.line,
        reason=result.reason,
        remaining=result.remaining,
    )


def _writebacks(tasks: list[mdio.PlanTask], plan_dir: Path, dry_run: bool) -> list[WritebackView]:
    """对计划里出现过的每个 src 判断回写状态（同一个 src 只判一次）。"""
    seen: set[str] = set()
    out: list[WritebackView] = []
    for t in tasks:
        if not t.src or t.src in seen:
            continue
        seen.add(t.src)
        out.append(_wb_view(mdio.writeback(plan_dir, t.src, t.title, dry_run=dry_run)))
    return out


def _plan_detail(day: str, db: Session) -> PlanDetail:
    """组装 /api/plans/{date} 的响应。

    统计口径：分钟数只看 direction（复习另算），分组看 task_type（复习单独成组）。
    """
    text = mdio.read_plan(day)
    tasks = mdio.parse_plan(text) if text else []
    meta = mdio.parse_plan_meta(text) if text else mdio.PlanMeta()

    groups: dict[str, list[PlanTaskView]] = {"main": [], "side": [], "review": []}
    for t in tasks:
        groups[mdio.group_of(t.direction, t.task_type)].append(_view(t))

    def minutes_of(pred) -> int:
        return sum(t.minutes for t in tasks if pred(t))

    m_main = minutes_of(lambda t: t.direction in config.MAIN_DIRECTIONS and t.task_type != "复习")
    m_side = minutes_of(lambda t: t.direction in config.SIDE_DIRECTIONS and t.task_type != "复习")
    m_review = minutes_of(lambda t: t.task_type == "复习")
    total_min = m_main + m_side + m_review

    today = date_cls.today()
    target = date_cls.fromisoformat(day)
    # 三态：过去只读、今天正常、未来可提前规划（但有天数上限）
    state = "today" if target == today else ("future" if target > today else "past")
    can_generate = today <= target <= today + timedelta(days=config.MAX_FUTURE_DAYS)

    return PlanDetail(
        date=day,
        date_state=state,
        can_generate=can_generate,
        exists=text is not None,
        available_hours=meta.available_hours,
        generated_at=meta.generated_at,
        groups=PlanGroups(**groups),
        stats=PlanStats(
            total=len(tasks),
            done=sum(1 for t in tasks if t.checked),
            minutes_main=m_main,
            minutes_side=m_side,
            minutes_review=m_review,
            main_ratio=round(m_main / total_min, 2) if total_min else 0.0,
        ),
        writebacks=_writebacks(tasks, _plan_dir(db), dry_run=True),
    )


def _make_finalize(day: str):
    """给 jobs 用的收尾函数：落盘 + 组装 PlanDetail（后台线程里自己开 session）。"""

    def finalize(result: agent.PlanResult, hours: float) -> dict:
        if result.tasks:
            mdio.write_plan(day, mdio.render_plan(day, hours, result.tasks))
        elif mdio.read_plan(day) is None:
            mdio.write_plan(day, mdio.render_plan(day, hours, []))
        else:
            result.warnings.append("本次没有可排的任务，已保留原有计划文件不动")
        db = SessionLocal()
        try:
            return _plan_detail(day, db).model_dump()
        finally:
            db.close()

    return finalize


def _session_requests(db: Session, session_id: int) -> list[str]:
    """取一条会话里的调整要求（新的在前），供重排使用。"""
    rows = (
        db.query(ChatMessage.request)
        .filter(ChatMessage.session_id == session_id, ChatMessage.request.isnot(None))
        .order_by(ChatMessage.id.desc())
        .limit(config.CHAT_REQUESTS_LIMIT)
        .all()
    )
    return [r.request for r in rows]


@app.get("/api/plans", response_model=PlanDatesOut, tags=["每日计划"])
def list_plans() -> PlanDatesOut:
    """已有计划的日期列表（倒序），用于首页日期导航。"""
    return PlanDatesOut(dates=mdio.list_plan_dates())


@app.get("/api/plans/{date}", response_model=PlanDetail, tags=["每日计划"])
def get_plan(date: str, db: Session = Depends(get_db)) -> PlanDetail:
    """某一天的计划详情；文件不存在时 exists=false，不报错。"""
    return _plan_detail(_check_day(date), db)


@app.post("/api/plans/{date}/generate", response_model=JobCreatedOut, tags=["每日计划"])
def generate_plan(date: str, payload: GenerateIn, db: Session = Depends(get_db)) -> JobCreatedOut:
    """一键生成今日计划（异步）：立即返回 job_id，用 /api/jobs/{id} 轮询进度。

    payload.use_chat=True 时走「按讨论结果重排」：把**指定会话**里的调整要求
    作为【今日附加要求】带进三步管线。校验闸门（validate）照旧，所以对话
    不可能让计划跑偏。
    """
    _check_day(date)
    if payload.use_chat and date != date_cls.today().isoformat():
        raise HTTPException(status_code=400, detail="只能按讨论结果重排今天的计划")
    # 日期区间：过去不能补生成（历史只读），未来只能提前 MAX_FUTURE_DAYS 天。
    # 放在 use_chat 校验之后，是为了让"重排"的报错文案优先命中。
    today = date_cls.today()
    target = date_cls.fromisoformat(date)
    if not (today <= target <= today + timedelta(days=config.MAX_FUTURE_DAYS)):
        raise HTTPException(
            status_code=400,
            detail=f"只能给今天起 {config.MAX_FUTURE_DAYS} 天内的日期生成计划",
        )
    if jobs.is_running(date):
        raise HTTPException(status_code=409, detail="正在生成中，请稍候")

    plan_dir = _plan_dir(db)
    directions = _directions_map(db, plan_dir)
    note_texts = [
        n.content
        for n in db.query(Note).order_by(Note.created_at.desc(), Note.id.desc()).all()
    ]
    mat = agent.collect_materials(plan_dir, note_texts, target_day=date)

    if payload.use_chat:
        if payload.session_id is None:
            raise HTTPException(status_code=400, detail="请指定用哪条会话的结论重排")
        requests = _session_requests(db, payload.session_id)
        if not requests:
            raise HTTPException(status_code=400, detail="这条会话还没有可用的讨论结论，先聊清楚")
        mat.extra_request = agent.merge_requirements(requests)

    job_id = jobs.start_job(
        date,
        payload.available_hours,
        plan_dir,
        mat,
        directions,
        _llm_config(db),
        _make_finalize(date),
    )
    return JobCreatedOut(job_id=job_id)


@app.get("/api/jobs/{job_id}", response_model=JobStatus, tags=["每日计划"])
def get_job_status(job_id: str) -> JobStatus:
    """轮询生成进度：running / done / error。"""
    job = jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期（超过 1 小时）")
    return JobStatus(
        status=job.status,
        step=job.step,
        total_steps=job.total_steps,
        message=job.message,
        result=job.result,
    )


@app.post("/api/plans/{date}/tasks", response_model=PlanDetail, tags=["每日计划"])
def add_task(date: str, payload: TaskIn, db: Session = Depends(get_db)) -> PlanDetail:
    """手动补充一条任务（孤儿任务：无 src、不参与回写、重新生成会被覆盖）。

    同名任务会被拒（409）——这条校验对 Agent 的 plan.add 动作同样生效。
    """
    _check_day(date)
    title = (payload.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="任务名不能为空")
    # 判重（宽松匹配）：重复任务在计划里没有第二种解释，重复次数该用「（60min × 2 次）」表达。
    # 放在这个路由里，Agent 的 plan.add 动作和页面上的【手动添加】都会被拦住。
    if mdio.has_plan_task(date, title):
        raise HTTPException(status_code=409, detail=f"计划里已经有「{title}」这条任务了")

    task = mdio.PlanTask(
        line=0,
        checked=False,
        direction=(payload.direction or "未分类").strip(),
        title=title,
        minutes=payload.minutes,
        task_type=payload.task_type or "新学",
        reason=(payload.reason or "").strip() or None,
    )
    try:
        mdio.append_plan_task(date, task)
    except mdio.PlanIOError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return _plan_detail(date, db)


@app.delete("/api/plans/{date}/tasks/{line}", response_model=PlanDetail, tags=["每日计划"])
def delete_task(date: str, line: int, db: Session = Depends(get_db)) -> PlanDetail:
    """删除一条任务（连同它的理由行）。"""
    _check_day(date)
    try:
        mdio.delete_plan_task(date, line)
    except mdio.PlanIOError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return _plan_detail(date, db)


@app.post("/api/plans/{date}/tasks/{line}/steps", response_model=PlanDetail, tags=["每日计划"])
def breakdown_task(date: str, line: int, db: Session = Depends(get_db)) -> PlanDetail:
    """把一条任务拆成几条能直接动手的小步骤，写进计划文件。

    步骤存在任务行下面（`  - 文字`），下次打开页面直接读出来，不用重复调模型；
    【重新拆解】就是再调一次、整段替换。步骤只是"怎么做"的提示，不是任务：
    不计时长、不参与回写、不进统计。
    失败时：400 历史日期只读 / 409 行号对不上 / 502 模型不给可用步骤。
    """
    _check_day(date)
    # 拆解要往计划文件里写字，属于"改这份计划"——和生成、勾选一样，历史日期只读
    if date < date_cls.today().isoformat():
        raise HTTPException(status_code=400, detail="历史日期只读，不能加拆解步骤")

    plan_dir = _plan_dir(db)
    task = next(
        (t for t in mdio.parse_plan(mdio.read_plan(date) or "") if t.line == line), None
    )
    if task is None:
        raise HTTPException(status_code=409, detail="文件已被修改，请刷新页面")

    try:
        steps = agent.breakdown_task(
            task.title,
            task.direction,
            task.minutes,
            mdio.doc_context(task.src, plan_dir),
            _llm_config(db),
        )
    except agent.AgentError as e:
        # 502：错在对端（模型交不出可用步骤 / 网络不通），不在我们的代码
        raise HTTPException(status_code=502, detail=str(e))

    try:
        mdio.set_plan_steps(date, line, steps)
    except mdio.PlanIOError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return _plan_detail(date, db)


@app.patch("/api/plans/{date}/tasks/{line}", response_model=ToggleResult, tags=["每日计划"])
def toggle_task(
    date: str, line: int, payload: ToggleIn, db: Session = Depends(get_db)
) -> ToggleResult:
    """勾选 / 取消勾选一条任务；勾完若满足条件就自动回写规划文档。"""
    _check_day(date)
    # 未来的计划代表"打算做"，勾上就等于宣称已完成，还会触发回写——拦住
    if date > date_cls.today().isoformat():
        raise HTTPException(
            status_code=400, detail="未来日期不能勾选（勾选代表已完成，并会触发回写）"
        )
    plan_dir = _plan_dir(db)

    current = next(
        (t for t in mdio.parse_plan(mdio.read_plan(date) or "") if t.line == line), None
    )
    if current is None:
        raise HTTPException(status_code=409, detail="文件已被修改，请刷新页面")

    task = current
    if current.checked != payload.checked:
        try:
            task = mdio.toggle_plan_task(date, line)
        except mdio.PlanIOError as e:
            raise HTTPException(status_code=409, detail=str(e))

    writebacks: list[WritebackView] = []
    if task.checked and task.src:
        wb = mdio.writeback(plan_dir, task.src, task.title)
        writebacks.append(_wb_view(wb))
    elif not task.checked and current.wb:
        # 取消勾选：只有这一行带 wb 标记（说明规划文档的完成态是程序盖的）才撤销回写
        writebacks.append(_wb_view(mdio.revert_writeback(plan_dir, current.wb)))

    if writebacks:
        # 回写 / 撤销都可能改了这一行（追加或去掉 <!-- wb=... -->），重新读一次拿最新状态
        task = next(
            (t for t in mdio.parse_plan(mdio.read_plan(date) or "") if t.line == line), task
        )

    return ToggleResult(task=_view(task), writebacks=writebacks, plan=_plan_detail(date, db))


# ---------------------------------------------------------------- Agent 动作执行


def _action_view(a: dict, ok: bool | None = None, error: str | None = None) -> ActionView:
    """把 agent.parse_actions 出来的动作转成给页面的视图。"""
    return ActionView(
        type=a["type"],
        params=a.get("params") or {},
        label=a["label"],
        danger=bool(a["danger"]),
        ok=ok,
        error=error,
    )


def _run_action(a: dict, db: Session) -> ActionView:
    """执行一条 Agent 动作，返回带结果的动作视图。

    输入：agent.parse_actions 过滤过的动作、数据库会话。
    输出：ActionView（ok=True / ok=False + error）。
    失败时：**捕获成这一条动作的失败，绝不往上抛**——一条动作出错不该让整轮对话
            变成报错页面（用户那句提问已经落库了，却看不到回复）。

    作用目标固定是**今天**：会话已经和日期解耦，模型看到的计划、动作改的计划
    都是今天那份（历史日期只读是既有约定，需求 F21）。

    做法：直接调用已有的那几个路由函数。它们就是普通 Python 函数，
    参数校验、回写逻辑、报错文案全部与原接口逐字一致，不重复实现。
    """
    kind = a["type"]
    p = a["params"]
    today = date_cls.today().isoformat()
    try:
        if kind.startswith("plan.") and jobs.is_running(today):
            # 计划类动作是写 plans md 的，跟生成撞上会互相踩
            raise HTTPException(status_code=409, detail="正在生成计划，等它跑完再改")

        if kind == "plan.add":
            add_task(
                today,
                TaskIn(
                    direction=p.get("direction") or config.DEFAULT_DIRECTION,
                    title=p["title"],
                    minutes=p["minutes"],
                    task_type=p.get("task_type") or "新学",
                    reason=p.get("reason"),
                ),
                db,
            )
        elif kind == "plan.delete":
            task = mdio.find_plan_task(today, p["title"])
            if task is None:
                raise HTTPException(
                    status_code=409, detail=f"今天的计划里没有「{p['title']}」这条任务"
                )
            delete_task(today, task.line, db)
        elif kind == "plan.toggle":
            task = mdio.find_plan_task(today, p["title"])
            if task is None:
                raise HTTPException(
                    status_code=409, detail=f"今天的计划里没有「{p['title']}」这条任务"
                )
            toggle_task(today, task.line, ToggleIn(checked=p["checked"]), db)
        elif kind == "note.add":
            create_note(NoteIn(content=p["content"]), db)
        elif kind == "note.update":
            update_note(p["id"], NoteIn(content=p["content"]), db)
        elif kind == "note.delete":
            delete_note(p["id"], db)
        elif kind == "setting.plan_dir":
            update_settings(SettingIn(plan_dir=p["path"]), db)
        elif kind == "doc.direction":
            if p["direction"] not in config.ALL_DIRECTIONS + [config.DEFAULT_DIRECTION]:
                raise HTTPException(
                    status_code=400,
                    detail=f"方向标签只能是：{'、'.join(config.ALL_DIRECTIONS)}",
                )
            set_doc_direction(p["file"], DirectionIn(direction=p["direction"]), db)
        else:
            raise HTTPException(status_code=400, detail=f"不支持的操作：{kind}")
    except HTTPException as e:
        return _action_view(a, ok=False, error=str(e.detail))
    except (ValidationError, mdio.PlanIOError) as e:
        return _action_view(a, ok=False, error=str(e))
    return _action_view(a, ok=True)


def _split_actions(actions: list[dict], db: Session) -> tuple[list[ActionView], list[ActionView]]:
    """安全动作立即执行；危险动作不执行，留作待确认。"""
    done: list[ActionView] = []
    pending: list[ActionView] = []
    for a in actions:
        if a["danger"]:
            pending.append(_action_view(a))
        else:
            done.append(_run_action(a, db))
    return done, pending


# ---------------------------------------------------------------- 对话协商


def _chat_view(msg: ChatMessage) -> ChatMessageOut:
    """ChatMessage → 页面用的视图对象。"""
    return ChatMessageOut(
        id=msg.id,
        role=msg.role,
        content=msg.content,
        request=msg.request,
        created_at=msg.created_at,
    )


def _session_view(sess: ChatSession) -> ChatSessionOut:
    """ChatSession → 页面用的视图对象。"""
    return ChatSessionOut(
        id=sess.id,
        title=sess.title,
        day=sess.day,
        updated_at=sess.updated_at,
    )


def _load_session(db: Session, session_id: int) -> ChatSession:
    """按 id 取会话；不存在（比如在另一个标签页里被删了）→ 404。"""
    sess = db.get(ChatSession, session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail="会话不存在，可能已被删除")
    return sess


def _chat_log(db: Session, session_id: int) -> list[ChatMessage]:
    """一条会话的消息，按时间正序（旧 → 新，页面直接铺开）。"""
    return (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.id.asc())
        .all()
    )


def _trim_chat(db: Session, session_id: int) -> None:
    """单条会话消息超过上限就裁掉最旧的，防止表无限长。"""
    rows = _chat_log(db, session_id)
    for msg in rows[: max(0, len(rows) - config.CHAT_MESSAGE_KEEP)]:
        db.delete(msg)


# ---------------------------------------------------------------- 会话管理


@app.get("/api/chat/sessions", response_model=ChatSessionListOut, tags=["对话协商"])
def list_chat_sessions(db: Session = Depends(get_db)) -> ChatSessionListOut:
    """全部会话，最近聊过的排最前。会话是全局一份，跟当前在看哪一天无关。"""
    rows = (
        db.query(ChatSession)
        .order_by(ChatSession.updated_at.desc(), ChatSession.id.desc())
        .all()
    )
    return ChatSessionListOut(sessions=[_session_view(s) for s in rows])


@app.post("/api/chat/sessions", response_model=ChatSessionOut, tags=["对话协商"])
def create_chat_session(db: Session = Depends(get_db)) -> ChatSessionOut:
    """新开一条会话。标题先占位，用户说出第一句后自动补上。"""
    sess = ChatSession(
        title=config.CHAT_DEFAULT_TITLE, day=date_cls.today().isoformat()
    )
    db.add(sess)
    db.commit()
    db.refresh(sess)
    return _session_view(sess)


@app.patch("/api/chat/sessions/{session_id}", response_model=OkOut, tags=["对话协商"])
def rename_chat_session(
    session_id: int, payload: ChatSessionIn, db: Session = Depends(get_db)
) -> OkOut:
    """重命名会话；标题去空白后为空 → 400。"""
    sess = _load_session(db, session_id)
    title = (payload.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="标题不能为空")
    sess.title = title
    db.commit()
    return OkOut()


@app.delete("/api/chat/sessions/{session_id}", response_model=OkOut, tags=["对话协商"])
def delete_chat_session(session_id: int, db: Session = Depends(get_db)) -> OkOut:
    """删除会话，连同它的全部消息。硬删，不可恢复（前端会先问一句）。"""
    sess = _load_session(db, session_id)
    db.query(ChatMessage).filter(ChatMessage.session_id == session_id).delete()
    db.delete(sess)
    db.commit()
    return OkOut()


@app.get("/api/chat/sessions/{session_id}", response_model=ChatLogOut, tags=["对话协商"])
def get_chat(session_id: int, db: Session = Depends(get_db)) -> ChatLogOut:
    """一条会话的全部消息；顺便告诉前端有没有可用的调整要求。"""
    sess = _load_session(db, session_id)
    rows = _chat_log(db, session_id)
    return ChatLogOut(
        session_id=sess.id,
        title=sess.title,
        messages=[_chat_view(m) for m in rows],
        has_request=any(m.request for m in rows),
    )


@app.post("/api/chat/sessions/{session_id}", response_model=ChatOut, tags=["对话协商"])
def post_chat(session_id: int, payload: ChatIn, db: Session = Depends(get_db)) -> ChatOut:
    """问一句，拿到解释 + 一句可选的调整要求 + 它替你做的动作。

    这里**故意写成同步 def**：agent.call_llm 用的是同步 httpx，写成 async def
    会把事件循环卡住（连 /api/jobs 轮询和静态文件一起卡）。普通 def 由 FastAPI
    丢进线程池，天然安全。

    上下文固定取**今天**：会话与日期解耦后，模型看的计划、动作改的计划都是
    今天那份（历史日期只读，前端把输入框锁着）。
    """
    sess = _load_session(db, session_id)
    question = (payload.question or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="问题不能为空")

    today = date_cls.today().isoformat()
    plan_dir = _plan_dir(db)
    note_rows = db.query(Note).order_by(Note.created_at.desc(), Note.id.desc()).all()
    # 带上编号：模型要能说"改第 3 条想法"，就必须看得到编号
    mat = agent.collect_materials(
        plan_dir, [n.content for n in note_rows], [n.id for n in note_rows], target_day=today
    )
    mat.extra_request = agent.merge_requirements(_session_requests(db, session_id))

    history = [{"role": m.role, "content": m.content} for m in _chat_log(db, session_id)]
    messages = agent.build_chat_prompt(
        mat, mdio.read_plan(today) or "", history, question
    )

    # 先落用户那句，再调模型——万一模型超时，问题也不会丢
    db.add(ChatMessage(session_id=session_id, day=today, role="user", content=question))
    # 第一句顺带把标题定下来；用户手动改过的名字不动
    if sess.title == config.CHAT_DEFAULT_TITLE:
        sess.title = config.chat_title(question)
    sess.updated_at = datetime.now()
    db.commit()

    try:
        reply, request, actions = agent.chat_reply(messages, _llm_config(db))
    except agent.AgentError as e:
        raise HTTPException(status_code=502, detail=str(e))

    # 安全动作当场执行；危险动作只回给前端，等用户点确认
    done, pending = _split_actions(actions, db)

    db.add(
        ChatMessage(
            session_id=session_id, day=today, role="assistant", content=reply, request=request or None
        )
    )
    _trim_chat(db, session_id)
    db.commit()

    rows = _chat_log(db, session_id)
    return ChatOut(
        reply=reply,
        request=request,
        messages=[_chat_view(m) for m in rows],
        actions=done,
        pending=pending,
    )


@app.post(
    "/api/chat/sessions/{session_id}/actions", response_model=ChatActionsOut, tags=["对话协商"]
)
def run_chat_actions(
    session_id: int, payload: ActionRunIn, db: Session = Depends(get_db)
) -> ChatActionsOut:
    """执行用户在对话里点过确认的动作（只有危险动作会走这里）。

    前端回传的 params 不可信，所以照 parse_actions 再过滤一遍白名单和参数类型；
    动作本身不落库——效果（notes 表 / plans md / doc_meta）才是真源。
    """
    _load_session(db, session_id)  # 会话被删了就别再动手，直接 404
    actions = agent.parse_actions({"actions": [a.model_dump() for a in payload.actions]})
    return ChatActionsOut(actions=[_run_action(a, db) for a in actions])