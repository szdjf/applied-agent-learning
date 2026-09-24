"""FastAPI 接口层：页面托管 + 业务 API。

分层纪律：接口层只做参数校验和调用，业务规则（md 解析、提示词、回写算法）
都在服务层（mdio.py / agent.py / jobs.py）。业务路由在开发第 3~5 步逐步挂上。
"""

import re
from contextlib import asynccontextmanager
from datetime import date as date_cls
from pathlib import Path

import config
from app import agent, jobs, mdio
from app.database import SessionLocal, get_db, init_db
from app.models import DocMeta, Note, Setting
from app.schemas import (
    DirectionIn,
    DocDetailOut,
    DocListOut,
    DocSummary,
    GenerateIn,
    JobCreatedOut,
    JobStatus,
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


# ================================================================ 每日计划


def _check_day(day: str) -> str:
    """校验日期格式（YYYY-MM-DD），不合格 → 400。"""
    if not RE_DATE.match(day):
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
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

    return PlanDetail(
        date=day,
        is_today=day == date_cls.today().isoformat(),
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
    """一键生成今日计划（异步）：立即返回 job_id，用 /api/jobs/{id} 轮询进度。"""
    _check_day(date)
    if jobs.is_running(date):
        raise HTTPException(status_code=409, detail="正在生成中，请稍候")

    plan_dir = _plan_dir(db)
    directions = _directions_map(db, plan_dir)
    note_texts = [
        n.content
        for n in db.query(Note).order_by(Note.created_at.desc(), Note.id.desc()).all()
    ]
    mat = agent.collect_materials(plan_dir, note_texts)
    job_id = jobs.start_job(
        date, payload.available_hours, plan_dir, mat, directions, _make_finalize(date)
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
    """手动补充一条任务（孤儿任务：无 src、不参与回写、重新生成会被覆盖）。"""
    _check_day(date)
    title = (payload.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="任务名不能为空")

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


@app.patch("/api/plans/{date}/tasks/{line}", response_model=ToggleResult, tags=["每日计划"])
def toggle_task(
    date: str, line: int, payload: ToggleIn, db: Session = Depends(get_db)
) -> ToggleResult:
    """勾选 / 取消勾选一条任务；勾完若满足条件就自动回写规划文档。"""
    _check_day(date)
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