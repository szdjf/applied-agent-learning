"""FastAPI 接口层：页面托管 + 业务 API。

分层纪律：接口层只做参数校验和调用，业务规则（md 解析、提示词、回写算法）
都在服务层（mdio.py / agent.py / jobs.py）。业务路由在开发第 3~5 步逐步挂上。
"""

import hashlib
import hmac
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import date as date_cls
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import config
import httpx
from app import agent, bg_jobs, jobs, mdio, reverse_pick
from app.database import SessionLocal, get_db, init_db
from app.models import ChatMessage, ChatSession, DocMeta, LLMUsage, Note, Setting
from app.schemas import (
    ActionRunIn,
    ActionView,
    BgJobStatus,
    ChatActionsOut,
    ChatIn,
    ChatLogOut,
    ChatMessageOut,
    ChatOut,
    ChatSessionIn,
    ChatSessionListOut,
    ChatSessionOut,
    ChatSessionsDeleteIn,
    ChatSessionsDeleteOut,
    DirectionIn,
    DocDetailOut,
    DocListOut,
    DocSummary,
    GenerateIn,
    JobCreatedOut,
    JobStatus,
    LLMActiveIn,
    LLMIn,
    LLMModelsOut,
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
    PlanStepView,
    PlanTaskView,
    QuotaOut,
    SettingIn,
    SettingsOut,
    StepsJobOut,
    StepsJobsRunningOut,
    TaskIn,
    ToggleIn,
    ToggleResult,
    UsageDayOut,
    UsageOut,
    UsageSceneOut,
    WritebackView,
)
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from sqlalchemy import func
from sqlalchemy.orm import Session

RE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """启动时建目录 + 建表（幂等）。"""
    config.PLANS_DIR.mkdir(parents=True, exist_ok=True)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    init_db()
    agent.set_usage_sink(_record_usage)  # 接上 token 记账旁路（写 llm_usage 表）
    _prune_usage()
    yield
    agent.set_usage_sink(None)


def _prune_usage() -> None:
    """清掉超期的 token 明细（config.USAGE_KEEP_DAYS 天前的），启动时顺手做一次。

    每次调用都记一行，不清的话表会一直涨；用量页只看趋势，留一个月足够。
    清不掉的（表都还没建）就当没事发生——不因为清理失败而挡启动。
    """
    try:
        cutoff = (date_cls.today() - timedelta(days=config.USAGE_KEEP_DAYS)).isoformat()
        db = SessionLocal()
        try:
            db.query(LLMUsage).filter(LLMUsage.day < cutoff).delete()
            db.commit()
        finally:
            db.close()
    except Exception:  # noqa: BLE001 —— 清理是可选维护，不该影响启动
        pass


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

    为什么显式带 Cache-Control: no-cache：只发 ETag/Last-Modified 时，
    Chrome 会按"启发式新鲜度"（约 (now - Last-Modified) 的 10%）直接用本地缓存、
    根本不回源问——改完页面刷新半天不生效、误判成"代码没生效"就是这么来的
    （style.css 有 ?v= 兜底，HTML 没有版本号，只能靠这个头）。
    no-cache 不是不缓存，是"每次必须回源校验"，配合 ETag 命中就是 304，几乎零成本。
    """
    path = config.STATIC_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"页面文件不存在：{filename}")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    """今日计划页。"""
    return _page("plan.html")


@app.get("/materials", include_in_schema=False)
def materials() -> FileResponse:
    """学习素材页。"""
    return _page("materials.html")


@app.get("/usage", include_in_schema=False)
def usage_page() -> FileResponse:
    """Token 用量页：今天烧了多少、余额还能用多少。"""
    return _page("usage.html")


@app.get("/providers", include_in_schema=False)
def providers_page() -> FileResponse:
    """模型配置页：各服务商的接口地址 / 模型名 / Key，以及"当前用哪家"的切换。"""
    return _page("providers.html")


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
        all_directions=config.ALL_DIRECTIONS,
        default_direction=config.DEFAULT_DIRECTION,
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
        all_directions=config.ALL_DIRECTIONS,
        default_direction=config.DEFAULT_DIRECTION,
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

    # 计划行里的 [方向] 只是生成时的快照，这里顺手把历史计划一并回填，
    # 免得素材页改了方向、计划里还显示旧标签（实测被当成"改了没用"）。
    changed = mdio.retag_plan_directions(filename, direction)
    message = f"已把 {changed} 条计划里的方向标签同步改成「{direction}」" if changed else None
    return OkOut(message=message)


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
    （.env 里的 *_API_KEY），这样"只配 .env 也能用"的老用法不变。
    本地部署（local）不校验真 Key，但 OpenAI 兼容协议要 Authorization 头非空——没 Key
    时在这儿统一塞一个占位 "ollama"，省得调用/测试/切换/额度各处各写一遍。
    """
    preset = config.LLM_PRESETS[provider]
    saved = (_llm_store(db).get("providers") or {}).get(provider) or {}
    key = str(saved.get("api_key") or config.env_api_key(provider)).strip()
    if provider == "local" and not key:
        key = "ollama"
    return {
        "base_url": str(saved.get("base_url") or preset["base_url"]).strip(),
        "model": str(saved.get("model") or preset["model"]).strip(),
        "api_key": key,
    }


def _llm_config(db: Session) -> agent.LLMConfig:
    """组装成 agent 要的那套调用配置（三步管线、对话都从这儿取）。

    本地 Key 占位已在 _llm_fields 里统一处理好，这里直接取用。
    """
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
        active=active,
        active_label=config.LLM_PRESETS[active]["label"],
        providers=providers,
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
    """保存某一家的设置。

    activate=True（默认）= 保存并**立即启用**，就是老"换模型"这个动作；
    activate=False = 只存这一家填了的字段，不动"当前用哪家"（配置页【保存】走这条，
                     允许先把 Key/地址填好、稍后再点【设为当前】）。
    api_key 留空 = 不改动已保存的 Key。
    """
    provider = (payload.provider or "").strip()
    if provider not in config.LLM_PRESETS:
        raise HTTPException(status_code=400, detail=f"未知的模型供应商：{provider}")

    store = _llm_store(db)
    if payload.activate:
        llm = _check_llm(payload, db)  # 校验全过了才动 store：任何一步 raise，改动都只在内存
        saved = store.setdefault("providers", {}).setdefault(provider, {})
        saved["base_url"] = llm.base_url
        saved["model"] = llm.model
        if (payload.api_key or "").strip():
            saved["api_key"] = payload.api_key.strip()
        store["active"] = provider
    else:
        # 宽松保存：只覆盖"这次真填了"的字段，留空的不去动已存值；不做完整性校验
        saved = store.setdefault("providers", {}).setdefault(provider, {})
        base_url = (payload.base_url or "").strip()
        if base_url:
            if not base_url.startswith(("http://", "https://")):
                raise HTTPException(status_code=400, detail="接口地址要以 http:// 或 https:// 开头")
            saved["base_url"] = base_url.rstrip("/")
        if (payload.model or "").strip():
            saved["model"] = payload.model.strip()
        if (payload.api_key or "").strip():
            saved["api_key"] = payload.api_key.strip()
    _save_llm_store(db, store)
    return _llm_out(db)


@app.put("/api/llm/active", response_model=LLMOut, tags=["模型"])
def set_active_llm(payload: LLMActiveIn, db: Session = Depends(get_db)) -> LLMOut:
    """只切换"当前用哪家"，不改任何地址 / 模型名 / Key。

    切换前用 _check_llm 把这家当前生效的配置（页面存的 + 出厂预设 + 环境变量 Key 兜底）
    真走一遍校验：凑不齐可用配置（比如方舟还没填模型名、某家还没 Key）就拒绝切换，
    免得把系统一键切到一个跑不通的家、然后满页面报错。
    """
    provider = (payload.provider or "").strip()
    if provider not in config.LLM_PRESETS:
        raise HTTPException(status_code=400, detail=f"未知的模型供应商：{provider}")
    _check_llm(LLMIn(provider=provider), db)  # 用纯 provider 触发对"已保存/预设值"的校验

    store = _llm_store(db)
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
        with agent.scene("测试"):  # 点【测试】也会烧 token，账上要能区分出来
            reply = agent.call_llm(
                [{"role": "user", "content": "只回复两个字：akamai可用"}], json_mode=False, llm=llm
            )
    except agent.AgentError as e:
        # 502：错在对面（地址不通 / Key 不对 / 模型名不存在），不在我们的代码
        raise HTTPException(status_code=502, detail=str(e))
    return LLMTestOut(reply=reply.strip()[:40])


@app.get("/api/llm/models", response_model=LLMModelsOut, tags=["模型"])
def list_llm_models(provider: str, db: Session = Depends(get_db)) -> LLMModelsOut:
    """列当前这家服务商的可用模型，供对话栏的模型下拉。

    故意写成同步 def（agent.list_models 是同步 httpx，写成 async 会卡住事件循环）。
    """
    provider = (provider or "").strip()
    if provider not in config.LLM_PRESETS:
        raise HTTPException(status_code=400, detail=f"未知的模型供应商：{provider}")

    llm = agent.LLMConfig(**_llm_fields(db, provider))
    try:
        models = agent.list_models(llm)
    except agent.AgentError as e:
        # 502：错在对面（地址不通 / Key 不对），不在我们的代码
        raise HTTPException(status_code=502, detail=str(e))
    return LLMModelsOut(provider=provider, current=llm.model, models=models)


# ================================================================ 额度查询（需求 F48）


def _num(v) -> float | None:
    """余额字段转 float（接口给数字或带逗号的字符串都收，转不动回 None）。"""
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _quota_json(r: httpx.Response) -> dict:
    """把余额接口的响应体解析成 dict；不是 JSON 就当"被踢回登录页"处理。"""
    try:
        data = r.json()
    except ValueError:
        raise ValueError("余额接口返回的不是 JSON（多半是 Key 无效，被踢回了登录页）") from None
    if not isinstance(data, dict):
        raise ValueError("余额接口返回格式不认识（接口可能改版了）")
    return data


# ---- 火山方舟免费额度（OpenAPI + AK/SK 签名）--------------------------
# 为什么非要 AK/SK：2026-10 实测方舟 API Key 调管控面接口一律 400 InvalidAuthorization，
# 聊天接口响应头也不含额度字段。签名算法照官方 volc-openapi-demos/signature/python 移植。
_ARK_CT = "application/json; charset=UTF-8"


def _ark_headers(query: dict, body: bytes) -> dict:
    """构造方舟 OpenAPI 需要的四个签名头（HMAC-SHA256，Service=ark / Region=cn-beijing）。

    签的对象是 `POST /?Action=..&Version=..` + JSON 原始字节；content-type / host /
    x-content-sha256 / x-date 都进签名——发送时少一个或改一个，对面就 401。
    """
    x_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    short = x_date[:8]
    payload = hashlib.sha256(body).hexdigest()
    canon_headers = (
        f"content-type:{_ARK_CT}\n"
        f"host:{config.ARK_OPENAPI_HOST}\n"
        f"x-content-sha256:{payload}\n"
        f"x-date:{x_date}\n"
    )
    signed = "content-type;host;x-content-sha256;x-date"
    canon_query = "&".join(f"{k}={quote(str(query[k]), safe='-_.~')}" for k in sorted(query))
    canon = "\n".join(["POST", "/", canon_query, canon_headers, signed, payload])
    scope = f"{short}/{config.ARK_OPENAPI_REGION}/{config.ARK_OPENAPI_SERVICE}/request"
    to_sign = "\n".join(
        ["HMAC-SHA256", x_date, scope, hashlib.sha256(canon.encode()).hexdigest()]
    )
    # 签名密钥链固定四层：SK → date → region → service → "request"（火山引擎签名文档定死）
    key = config.VOLC_SECRET_KEY.encode()
    for part in (short, config.ARK_OPENAPI_REGION, config.ARK_OPENAPI_SERVICE, "request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        "Content-Type": _ARK_CT,
        "X-Date": x_date,
        "X-Content-Sha256": payload,
        "Authorization": (
            f"HMAC-SHA256 Credential={config.VOLC_ACCESS_KEY}/{scope}, "
            f"SignedHeaders={signed}, Signature={sig}"
        ),
    }


def _ark_post(action: str, body: dict) -> dict:
    """调一次方舟 OpenAPI，返回 Result。对端报错翻成 ValueError（展示件，别抛 500）。"""
    if not (config.VOLC_ACCESS_KEY and config.VOLC_SECRET_KEY):
        raise ValueError(
            "查方舟免费额度要火山引擎密钥：在 .env 里填 VOLC_ACCESS_KEY / VOLC_SECRET_KEY"
            "（方舟 API Key 查不了额度；调模型仍用它，互不影响）"
        )
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    url = f"https://{config.ARK_OPENAPI_HOST}/?Action={action}&Version=2024-01-01"
    r = httpx.post(
        url, content=raw, headers=_ark_headers({"Action": action, "Version": "2024-01-01"}, raw),
        timeout=config.QUOTA_TIMEOUT_S,
    )
    try:
        data = r.json()
    except ValueError:
        raise ValueError("方舟额度接口返回的不是 JSON（AK/SK 不对？或被踢回登录页）") from None
    if not isinstance(data, dict):
        raise ValueError("方舟额度接口返回格式不认识（接口可能改版了）")
    err = (data.get("ResponseMetadata") or {}).get("Error")
    if err:
        raise ValueError(f"方舟额度接口报错：{err.get('Code')}（{err.get('Message')}）")
    if r.status_code != 200:
        raise ValueError(f"方舟额度接口返回 HTTP {r.status_code}")
    return data.get("Result") or {}


def _ark_free_quota(model: str) -> dict:
    """查方舟某个模型的**免费推理额度**（安心体验 / 免费资源包），单位 token。

    两个实测出来的坑：① 控制台 Model ID 带日期后缀（deepseek-v4-1-flash-260910），
    这接口只认基础模型名（deepseek-v4-1-flash），带后缀直接 404 ResourceNotFound；
    ② 免费额度的真源是 FreeResourcePackItems 里 Type=FreeInference 那条
    （实测 InitialInferenceFreeUsage 多数模型为 null）。拿不到就如实报错，不猜数字。
    """
    base = re.sub(r"-\d{6}$", "", model or "")
    names = [n for n in dict.fromkeys([base, model]) if n]  # 去重保序：正常只请求一次
    item, last = None, None
    for name in names:
        try:
            result = _ark_post(
                "GetModelActivation", {"FoundationModelName": name, "WithFreeUsage": True}
            )
        except ValueError as e:
            if "ResourceNotFound" not in str(e):
                raise
            last = e  # 这个名字不认就换下一个，都不认才报错
            continue
        item = (result or {}).get("Item")
        if item:
            break
    if not item:
        raise last or ValueError(f"方舟查不到模型 {model} 的开通详情")

    packs = [p for p in (item.get("FreeResourcePackItems") or []) if p.get("Type") == "FreeInference"]
    if packs:
        total = sum(int(p.get("Total") or 0) for p in packs)
        consumed = sum(int(p.get("Consumed") or 0) for p in packs)
        sync = str(packs[0].get("SyncTime") or "")
    else:  # 兜底：个别模型把额度放在 InitialInferenceFreeUsage
        free = item.get("InitialInferenceFreeUsage") or {}
        total = int(free.get("Total") or 0)
        consumed = int(free.get("Consumed") or 0)
        sync = ""
    if total <= 0 and consumed <= 0:
        raise ValueError(f"方舟的 {model} 没有免费推理额度（这模型不送，只能按量付费）")

    note = f"方舟免费推理额度：已用 {consumed:,} / 共 {total:,} tokens"
    if sync:
        note += f"（同步 {sync[5:16].replace('T', ' ')}）"
    if consumed >= total:
        note += "，额度已用尽"
    return {
        "tokens_left": max(total - consumed, 0),  # 超支按 0 显示，超了多少上面那行写着
        "free_total": total,
        "free_used": consumed,
        "note": note,
        "is_available": consumed < total,
    }


def _quota_custom(base_url: str, key: str, model: str = "") -> dict:
    """自定义（中转站）没有统一的余额标准，试 OpenAI 风格的 /dashboard/billing/*；都不通就说不支持。

    火山方舟是特例：钱包余额确实查不了（API Key 不认），但**免费推理额度**有正路，
    所以先按方舟分走，别白试下面那两个 billing 接口。
    """
    if "volces.com" in (base_url or ""):
        return _ark_free_quota(model)
    headers = {"Authorization": f"Bearer {key}"}
    for path, field, note in (
        (
            "/dashboard/billing/subscription",
            "hard_limit_usd",
            "中转站口径：OpenAI 风格的总额度（美元），仅供参考",
        ),
        (
            "/dashboard/billing/credit_grants",
            "total_available",
            "中转站口径：剩余额度（美元），仅供参考",
        ),
    ):
        try:
            r = httpx.get(
                base_url.rstrip("/") + path, headers=headers, timeout=config.QUOTA_TIMEOUT_S
            )
            if r.status_code != 200:
                continue
            data = _quota_json(r)
        except (httpx.HTTPError, ValueError):
            continue  # 这条路不通就换下一条，最后统一说不支持
        amount = _num(data.get(field))
        if amount is not None:
            return {"amount": amount, "currency": "USD", "note": note}
    raise ValueError(
        "这家中转站没提供余额查询接口（/dashboard/billing/* 都不通）——去它的控制台看额度吧"
    )


def _quota_note(e: Exception) -> str:
    """把查询失败翻成人话（额度是展示件，报错文案要能直接指导下一步）。"""
    if isinstance(e, httpx.TimeoutException):
        return f"查余额超时（{config.QUOTA_TIMEOUT_S} 秒没响应）——稍后点【刷新】再试"
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        hint = "Key 可能无效，点【模型】检查一下" if code in (401, 403) else "稍后再试"
        return f"余额接口返回 HTTP {code}（{hint}）"
    if isinstance(e, httpx.HTTPError):
        return f"连不上余额接口：{e.__class__.__name__}（网络问题？）"
    if isinstance(e, ValueError):
        return str(e)
    return f"查询失败：{e.__class__.__name__}"


def _quota_bailian(_base_url: str, _key: str, _model: str = "") -> dict:
    """阿里云百炼：OpenAI 兼容端点没有对外开放的余额/额度查询接口。

    如实抛错（best-effort 展示件会翻成人话），绝不编一个数字出来。
    """
    raise ValueError("百炼暂未对外开放余额查询接口——免费额度与账单请到百炼控制台查看")


def _quota_sensenova(_base_url: str, _key: str, _model: str = "") -> dict:
    """商汤 SenseNova：实测（2026-10）/v1/usage /balance /credit /quota 及 console /api/* 全 404，
    chat/completions 的 200 响应头里也没有任何 rate-limit / 剩余积分字段。

    它的"5 小时滚动窗口 + 双积分池（各 60,000/5h、600,000/周）"机制真实存在，但只在登录后的
    控制台里看得到，没有对 API Key 开放的查询接口。best-effort 展示件：如实抛错，绝不猜数字。
    """
    raise ValueError(
        "商汤 SenseNova 未开放余额/积分查询接口——Token Plan 的剩余积分与 5 小时窗口"
        "刷新进度请到 platform.sensenova.cn 控制台查看"
    )


def _quota_local(_base_url: str, _key: str, _model: str = "") -> dict:
    """本地部署：跑在自己机器上，没有"平台额度"这个概念。"""
    raise ValueError("本地部署不消耗平台额度，用的是你自己机器的算力（无需查余额）")


# 按供应商分派到各自的查询函数（键必须覆盖 config.LLM_PRESETS 的每一家，漏一家切过去就报错）
_QUOTA_FETCH = {
    "bailian": _quota_bailian,
    "ark": _quota_custom,  # 它内部按 base_url 含 volces.com 走方舟免费额度
    "sensenova": _quota_sensenova,
    "local": _quota_local,
    "custom": _quota_custom,
}


@app.get("/api/llm/quota", response_model=QuotaOut, tags=["模型"])
def get_llm_quota(db: Session = Depends(get_db)) -> QuotaOut:
    """当前启用模型的账户余额（顶栏额度胶囊用，需求 F48）。

    best-effort：查不到一律 200 + ok=false + note 写中文原因，绝不 500——额度只是
    个展示件，对面接口挂了不该拖垮页面。故意写成同步 def（httpx 同步直连，理由同
    test_llm）；Key 只发给对面，不回传前端。
    """
    provider = _llm_active(db)
    fields = _llm_fields(db, provider)
    base = dict(
        provider=provider,
        label=config.LLM_PRESETS[provider]["label"],
        model=fields["model"],
        checked_at=datetime.now().isoformat(timespec="seconds"),
    )
    if not fields["api_key"]:
        return QuotaOut(ok=False, note="还没配 API Key——点右边【模型】填一个", **base)
    if not fields["base_url"]:
        return QuotaOut(ok=False, note="这家还没填接口地址——点【模型】补上", **base)
    try:
        info = _QUOTA_FETCH[provider](fields["base_url"], fields["api_key"], fields["model"])
    except Exception as e:  # noqa: BLE001 —— best-effort 展示件，任何失败都翻成 note
        return QuotaOut(ok=False, note=_quota_note(e), **base)
    amount = info.get("amount")
    # 方舟免费额度直接报 token 数（真源），原样返回；折算只对"余额是钱"的那几家做
    direct = info.pop("tokens_left", None)
    info.pop("free_total", None)  # 明细已经写进 note 了，schema 没这两个字段
    info.pop("free_used", None)
    pin, pout = config.token_price(fields["model"])
    if direct is not None:
        tokens_left, price_note = int(direct), None  # 接口给的真值，不是估算——别标"按单价折算"
        low = tokens_left <= config.QUOTA_LOW_TOKENS
    elif amount is not None:
        # 顶栏胶囊要直接显示"还剩多少 token"，所以服务端顺手折算好（前端不做业务计算）
        tokens_left = config.tokens_affordable(float(amount), fields["model"])
        price_note = (
            f"按单价估算：输入 {pin} / 输出 {pout} 元每百万 token（各家会调价，"
            f"配置在 config.TOKEN_PRICE_PER_MTOK）"
        )
        low = amount < config.QUOTA_LOW_AMOUNT
    else:
        tokens_left, price_note, low = None, None, False
    return QuotaOut(
        ok=True,
        low=low,
        tokens_left=tokens_left,
        price_note=price_note,
        **{**base, **info},
    )


# ================================================================ Token 用量与折算


def _record_usage(info: dict) -> None:
    """token 记账钩子：把 agent 交来的一次调用写进 llm_usage 表。

    自己开 session（agent 那边是后台 job 线程，不能借用请求的 session），
    **任何失败都吞掉**——这是旁路，模型都调完了，写库失败不该让用户看到报错。
    """
    try:
        db = SessionLocal()
        try:
            db.add(
                LLMUsage(
                    day=str(info.get("day") or date_cls.today().isoformat()),
                    scene=str(info.get("scene") or "其他")[:20],
                    provider=_provider_of_model(str(info.get("model") or "")),
                    model=str(info.get("model") or "")[:80],
                    prompt_tokens=int(info.get("prompt_tokens") or 0),
                    completion_tokens=int(info.get("completion_tokens") or 0),
                    total_tokens=int(info.get("total_tokens") or 0),
                    cost=float(info.get("cost") or 0.0),
                )
            )
            db.commit()
        finally:
            db.close()
    except Exception:  # noqa: BLE001 —— 旁路，绝不外泄
        pass


def _provider_of_model(model: str) -> str:
    """从模型名反推是哪一家（记账时顺带标上，用量页按家分组时用）。

    认不出来就返回空串——不要瞎猜成"glm"，中转站的模型名五花八门，猜错比不猜更糟。
    """
    for key, preset in config.LLM_PRESETS.items():
        if key != "custom" and preset.get("model") and preset["model"].lower() in model.lower():
            return key
    return ""


def _usage_sum(rows: list, scene: str) -> UsageSceneOut:
    """把若干行 llm_usage 汇总成一条（by 场景的分组、by 天的分组、逐条明细共用它）。

    calls 用"行数"而不是累加某一列——表里没有 calls 列，每行就是一次调用。
    """
    return UsageSceneOut(
        scene=scene,
        calls=len(rows),
        prompt_tokens=sum(int(r.prompt_tokens or 0) for r in rows),
        completion_tokens=sum(int(r.completion_tokens or 0) for r in rows),
        total_tokens=sum(int(r.total_tokens or 0) for r in rows),
        cost=round(sum(float(r.cost or 0) for r in rows), 4),
    )


@app.get("/api/llm/usage", response_model=UsageOut, tags=["模型"])
def get_llm_usage(
    days_back: int = 14, db: Session = Depends(get_db)
) -> UsageOut:
    """token 用量：今天烧了多少 + 最近几天趋势 + 余额还能买多少 token。

    days_back 是往前看几天（含今天），默认 14，上限 90——防止有人传个 9999
    把整张表拉出来。余额那部分是 best-effort（同 /api/llm/quota 的口径，查不到就
    quota_ok=false，如实说查不到，不猜数字）。
    """
    days_back = max(1, min(int(days_back or 14), 90))
    today = date_cls.today().isoformat()
    since = (date_cls.today() - timedelta(days=days_back - 1)).isoformat()

    rows = (
        db.query(LLMUsage)
        .filter(LLMUsage.day >= since)
        .order_by(LLMUsage.created_at.desc(), LLMUsage.id.desc())
        .all()
    )

    # 今天：分组给"场景细分"，不分组给总量
    today_rows = [r for r in rows if r.day == today]
    scenes: list[UsageSceneOut] = []
    for name in sorted({r.scene for r in today_rows}):
        scenes.append(_usage_sum([r for r in today_rows if r.scene == name], name))
    today_total = _usage_sum(today_rows, "今日合计") if today_rows else None

    # 趋势：按天分组（rows 已按时间倒序，这里再正序输出，图表从左往右画）
    days: list[UsageDayOut] = []
    for name in sorted({r.day for r in rows}):
        s = _usage_sum([r for r in rows if r.day == name], name)
        days.append(UsageDayOut(day=name, calls=s.calls, total_tokens=s.total_tokens, cost=s.cost))

    # 最近的调用：每行一次（不合并），用量页"明细"表按时间倒序显示
    recent = [_usage_sum([r], r.scene) for r in rows[:50]]

    # 余额折算：只查一次，且只在需要时查（前端只要余额不要趋势时也能复用）
    provider = _llm_active(db)
    fields = _llm_fields(db, provider)
    base = {"model": fields["model"], "label": config.LLM_PRESETS[provider]["label"]}
    token_left: int | None = None
    amount: float | None = None
    currency: str | None = None
    quota_ok = False
    quota_note: str | None = None
    quota_low = False
    if fields["api_key"] and fields["base_url"]:
        try:
            info = _QUOTA_FETCH[provider](fields["base_url"], fields["api_key"], fields["model"])
            quota_ok = True
            amount = info.get("amount")
            currency = info.get("currency") or "CNY"
            direct = info.get("tokens_left")  # 方舟免费额度：接口直接给 token 数，别再折算
            if direct is not None:
                token_left = int(direct)
                quota_low = token_left <= config.QUOTA_LOW_TOKENS
                quota_note = info.get("note")
            elif amount is not None:
                # currency 可能是美元，美元单价表没有 → 只在人民币（或没币种）时折算
                token_left = config.tokens_affordable(
                    float(amount), fields["model"] if currency == "CNY" else ""
                )
                quota_low = amount < config.QUOTA_LOW_AMOUNT
                if token_left is None:
                    quota_note = f"{fields['model']} 是免费档，token 不限量"
        except Exception as e:  # noqa: BLE001 —— best-effort 展示件
            quota_note = _quota_note(e)
    else:
        quota_note = "还没配 API Key / 接口地址——点【模型】填一下"

    return UsageOut(
        today=today_total,
        today_tokens=today_total.total_tokens if today_total else 0,
        days=days,
        scenes=scenes,
        recent=recent,
        days_back=days_back,
        token_left=token_left,
        amount=amount,
        currency=currency,
        quota_ok=quota_ok,
        quota_note=quota_note,
        low=quota_low,
        **base,
    )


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
        steps=[PlanStepView(text=s.text, checked=s.checked) for s in task.steps],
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

    # 分钟数直接复用分组函数 group_of()，别再自己按方向判一遍——
    # 两套口径必然对不上：原来 side 只认 config.SIDE_DIRECTIONS，「未分类」两边都不算，
    # 页面上 5 条挂在"后路"、分钟数却是 0，主线占比还虚高成 100%。
    m_main = minutes_of(lambda t: mdio.group_of(t.direction, t.task_type) == "main")
    m_side = minutes_of(lambda t: mdio.group_of(t.direction, t.task_type) == "side")
    m_review = minutes_of(lambda t: mdio.group_of(t.direction, t.task_type) == "review")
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


@app.get("/api/bg-jobs/{job_id}", response_model=BgJobStatus, tags=["每日计划"])
def get_bg_job(job_id: str) -> BgJobStatus:
    """轮询聊天 / 拆解的后台任务：running / done / error（app/bg_jobs 注册表）。"""
    job = bg_jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return BgJobStatus(
        job_id=job.id,
        status=job.status,
        message=job.message,
        result=job.result,
        error=job.error,
    )


@app.get("/api/plans/{date}/generate/running", response_model=JobCreatedOut, tags=["每日计划"])
def get_generate_running(date: str) -> JobCreatedOut:
    """这一天是否有计划生成在跑。页面切走又切回来时靠它续上轮询。"""
    _check_day(date)
    job_id = jobs.find_running_job_id(date)
    if job_id is None:
        raise HTTPException(status_code=404, detail="这一天没有正在生成的任务")
    return JobCreatedOut(job_id=job_id)


@app.get(
    "/api/plans/{date}/steps-jobs/running",
    response_model=StepsJobsRunningOut,
    tags=["每日计划"],
)
def list_steps_running(date: str) -> StepsJobsRunningOut:
    """这一天还有哪些任务正在拆解（刷新后恢复"解析中"的转圈）。"""
    _check_day(date)
    out: list[StepsJobOut] = []
    for job in bg_jobs.running_of("breakdown"):
        d, _, line = job.key.partition(":")
        if d == date and line.isdigit():
            out.append(StepsJobOut(job_id=job.id, line=int(line)))
    return StepsJobsRunningOut(jobs=out)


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


@app.post("/api/plans/{date}/tasks/{line}/steps", response_model=JobCreatedOut, tags=["每日计划"])
def breakdown_task(date: str, line: int, db: Session = Depends(get_db)) -> JobCreatedOut:
    """把一条任务拆成几条能直接动手的小步骤：起后台 job，立即返回 job_id。

    拆解要等模型十几秒，同步长请求会被导航掐断（和 post_chat 同一个理由）；
    现在服务端线程里跑完再写计划文件，页面切走/刷新后靠 job 查询续上。
    步骤存在任务行下面（`  - 文字`），下次打开页面直接读出来，不用重复调模型；
    【重新拆解】就是再调一次、整段替换。步骤只是"怎么做"的提示，不是任务：
    不计时长、不参与回写、不进统计。
    失败时：400 历史日期只读 / 409 行号对不上；模型失败进 job.error，不再 502。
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

    # 模型配置、文档上下文、profile 都在请求线程里读好带进后台（线程不借请求 session）
    llm = _llm_config(db)
    doc_ctx = mdio.doc_context(task.src, plan_dir)
    profile = mdio.read_profile()
    title, direction, minutes = task.title, task.direction, task.minutes

    def _work() -> dict:
        steps = agent.breakdown_task(title, direction, minutes, doc_ctx, llm, profile)
        mdio.set_plan_steps(date, line, steps)
        wdb = SessionLocal()
        try:
            return {"plan": _plan_detail(date, wdb).model_dump()}
        finally:
            wdb.close()

    job_id = bg_jobs.start(
        "breakdown", f"{date}:{line}", _work, message="正在拆解这条任务…"
    )
    return JobCreatedOut(job_id=job_id)


def _record_reverse_done(title: str) -> str:
    """勾选「今日一题」后写 已做.xlsx，返回给页面看的提示。

    记账失败绝不抛：勾选主流程不能被 Excel 占用/权限问题打断。
    最坏情况是这次没进台账；用户关掉 Excel 后取消再勾一次即可补记（record_done 幂等）。
    """
    info = reverse_pick.parse_pick_title(title)
    if info is None:
        return "已完成，但题目标题解析失败，未写入 已做.xlsx"
    try:
        status = reverse_pick.record_done(
            config.REVERSE_DONE_PATH,
            config.REVERSE_CATALOG_PATH,
            url=info["url"],
            name=info["name"],
            diff=info["diff"],
            algo=info["algo"],
        )
    except reverse_pick.DoneLocked as e:
        return f"已勾选，但未写入 已做.xlsx：{e}"
    except Exception:
        log.exception("写入 已做.xlsx 失败：%s", info["url"])
        return "已勾选，但写入 已做.xlsx 失败，详见服务日志"
    if status == "exists":
        return f"已做.xlsx 里已有「{info['name']}」，未重复写入"
    return f"已记入 已做.xlsx：{info['name']}"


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
        # 任务↔步骤双向同步：勾/取消整条任务时，把它名下的步骤一并勾满/清空
        if task.steps:
            mdio.set_all_steps_checked(date, line, task.checked)
            task = next(
                (t for t in mdio.parse_plan(mdio.read_plan(date) or "") if t.line == line),
                task,
            )

    writebacks: list[WritebackView] = []
    if payload.writeback:
        if task.checked and task.src:
            wb = mdio.writeback(plan_dir, task.src, task.title)
            writebacks.append(_wb_view(wb))
        elif not task.checked and current.wb:
            # 取消勾选：只有这一行带 wb 标记（说明规划文档的完成态是程序盖的）才撤销回写。
            # 任务名当 hint 一起传：规划文档行号漂移时靠名字找回那一行（同上面的 writeback）
            writebacks.append(
                _wb_view(mdio.revert_writeback(plan_dir, current.wb, current.title))
            )

    if writebacks:
        # 回写 / 撤销都可能改了这一行（追加或去掉 <!-- wb=... -->），重新读一次拿最新状态
        task = next(
            (t for t in mdio.parse_plan(mdio.read_plan(date) or "") if t.line == line), task
        )

    # 「今日一题」没有 src，不写学习路线；完成记录走 已做.xlsx 台账。
    # 记账失败只提示，不影响勾选本身。
    notices: list[str] = []
    if agent.is_reverse_pick(task.title):
        if task.checked and payload.checked:
            notices.append(_record_reverse_done(task.title))
        elif not task.checked and current.checked:
            notices.append("已做.xlsx 是追加式台账，取消勾选不会删除完成记录")

    return ToggleResult(
        task=_view(task),
        writebacks=writebacks,
        plan=_plan_detail(date, db),
        notices=notices,
    )


@app.patch(
    "/api/plans/{date}/tasks/{line}/steps/{index}",
    response_model=ToggleResult,
    tags=["每日计划"],
)
def toggle_step(
    date: str, line: int, index: int, db: Session = Depends(get_db)
) -> ToggleResult:
    """勾选 / 取消勾选一条任务的第 index 个小步骤（0-based，按文件里的先后顺序）。

    步骤↔任务双向同步（v4.27 起：勾满步骤 = 直接勾父任务，一并自动回写）：
      · 步骤全勾完而任务没勾 → 自动勾上父任务 + 自动回写学习路线（和点父框完全一致，
        不再依赖一个一闪而过、容易漏点的【回写路线】确认按钮）；
      · 有步骤没勾完而任务勾了、且这条任务没被程序回写过（无 wb 标记）→ 自动取消任务；
        若任务带 wb（已写进规划文档），就不反勾、也不撤销回写，避免误伤真源进度。
    失败时：400 未来日期不能勾 / 409 行号或下标对不上。
    """
    _check_day(date)
    if date > date_cls.today().isoformat():
        raise HTTPException(status_code=400, detail="未来日期不能勾选")

    try:
        task = mdio.toggle_plan_step(date, line, index)
    except mdio.PlanIOError as e:
        raise HTTPException(status_code=409, detail=str(e))

    auto_checked = False
    auto_unchecked = False
    if task.steps:
        all_done = all(s.checked for s in task.steps)
        if all_done and not task.checked:
            task = mdio.toggle_plan_task(date, line)  # 勾上父任务
            auto_checked = True
        elif not all_done and task.checked and not task.wb:
            task = mdio.toggle_plan_task(date, line)  # 取消父任务（无回写、无撤销）
            auto_unchecked = True

    # 勾满步骤带动父任务完成 → 与"直接点父框"同一条路：自动回写学习路线。
    writebacks: list[WritebackView] = []
    if auto_checked and task.checked and task.src:
        plan_dir = _plan_dir(db)
        writebacks.append(_wb_view(mdio.writeback(plan_dir, task.src, task.title)))
        # 回写会给这一行追加 wb 标记，重读一次拿最新状态回给前端
        task = next(
            (t for t in mdio.parse_plan(mdio.read_plan(date) or "") if t.line == line), task
        )

    # 步骤全勾带动的「今日一题」父任务同样要记账；取消则只提示台账保留。
    notices: list[str] = []
    if agent.is_reverse_pick(task.title):
        if auto_checked:
            notices.append(_record_reverse_done(task.title))
        elif auto_unchecked:
            notices.append("已做.xlsx 是追加式台账，取消勾选不会删除完成记录")

    return ToggleResult(
        task=_view(task),
        writebacks=writebacks,
        plan=_plan_detail(date, db),
        auto_checked=auto_checked,
        suggest_writeback=False,  # 回写已自动完成，不再需要前端确认按钮
        notices=notices,
    )


# ---------------------------------------------------------------- Agent 动作执行


def _action_view(a: dict, ok: bool | None = None, error: str | None = None, detail: str | None = None) -> ActionView:
    """把 agent.parse_actions 出来的动作转成给页面的视图。"""
    return ActionView(
        type=a["type"],
        params=a.get("params") or {},
        label=a["label"],
        danger=bool(a["danger"]),
        ok=ok,
        error=error,
        detail=detail,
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
    detail: str | None = None  # 某些动作（reverse.swap）把执行结果文本带回去，供回灌/展示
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
        elif kind == "reverse.block":
            site = reverse_pick.find_catalog_site(config.REVERSE_CATALOG_PATH, p["name"])
            if site is None:
                raise HTTPException(
                    status_code=409,
                    detail=f"待做题库里没找到「{p['name']}」这个站（可能已被删，或名字/网址对不上）",
                )
            try:
                reverse_pick.record_block(
                    config.REVERSE_DONE_PATH,
                    url=site["url"],
                    name=site["name"],
                    difficulty=site["diff"],
                    algo=site["algo"],
                )
            except reverse_pick.DoneLocked as e:
                raise HTTPException(status_code=409, detail=str(e))
        elif kind == "reverse.swap":
            detail = _swap_reverse_pick(p["name"], today)
        elif kind == "plan.regenerate":
            # 重排的唯一起点是前端 generate(true)：它带 session_id 起异步 job、
            # 让后端读取本次会话的调整要求，并自带轮询刷新。后端这里只回执"已受理"，
            # 既不与确认卡片路径两处起 job，又让全自动下模型不会收到"不支持"的失败观测。
            detail = "重排已受理，正在按本次讨论的调整重新生成今日计划"
        else:
            raise HTTPException(status_code=400, detail=f"不支持的操作：{kind}")
    except HTTPException as e:
        return _action_view(a, ok=False, error=str(e.detail))
    except (ValidationError, mdio.PlanIOError) as e:
        return _action_view(a, ok=False, error=str(e))
    return _action_view(a, ok=True, detail=detail)


def _swap_reverse_pick(name: str, today: str) -> str:
    """reverse.swap 的落地：屏蔽该站 + 把今天计划里的旧「每日一题」换成下一道。返回中文结果。

    全程只在用户点确认后由 _run_action 调用（swap 是 danger 动作）。只动已做台账（记【屏蔽】）
    和今日计划文件，**绝不删只读题库**；题库刷空时如实回"没有可换的新题"，绝不硬造一条。
    """
    site = reverse_pick.find_catalog_site(config.REVERSE_CATALOG_PATH, name)
    if site is None:
        raise HTTPException(
            status_code=409,
            detail=f"待做题库里没找到「{name}」这个站（可能已被删，或名字/网址对不上）",
        )
    try:
        reverse_pick.record_block(
            config.REVERSE_DONE_PATH,
            url=site["url"],
            name=site["name"],
            difficulty=site["diff"],
            algo=site["algo"],
        )
    except reverse_pick.DoneLocked as e:
        raise HTTPException(status_code=409, detail=str(e))

    # 今天还没计划文件：屏蔽（台账）照做，但没有可"就地换"的目标——如实说明，下次生成会自动排入新题
    if mdio.read_plan(today) is None:
        return (
            f"已屏蔽「{site['name']}」，但今天还没有计划文件，没法就地换题"
            "（下次生成计划时会自动排入新的每日一题）"
        )

    # 移除今天计划里旧的「每日一题」合成任务：行号降序删，避免删一行后行号漂移误删
    picks = [
        t for t in mdio.parse_plan(mdio.read_plan(today) or "")
        if agent.REVERSE_PICK_MARK in t.title
    ]
    removed = 0
    for t in sorted(picks, key=lambda x: x.line, reverse=True):
        try:
            mdio.delete_plan_task(today, t.line)
            removed += 1
        except mdio.PlanIOError as e:
            raise HTTPException(status_code=409, detail=str(e))

    # 台账已含新屏蔽 → pick_daily 重算时会把它排除，取下一道
    new_task = agent.reverse_pick_task(today)
    if new_task is None:
        return (
            f"已屏蔽「{site['name']}」并移除旧每日一题（{removed} 条），但题库里没有可换的新题了——"
            "请往 待做网站.xlsx 补新站"
        )
    try:
        mdio.append_plan_task(today, new_task)
    except mdio.PlanIOError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return (
        f"已屏蔽「{site['name']}」，把今日一题换成「{new_task.title}」"
        f"（{new_task.minutes} 分钟）"
    )


def _run_agent_loop(
    messages: list[dict], llm: agent.LLMConfig, db: Session, full_auto: bool = False
) -> tuple[list[ActionView], list[ActionView], str, str]:
    """对话的多步 agent loop：模型提议动作→执行→把真实结果回灌→模型接着决定下一步。

    护栏（代码层闸门，不指望模型自觉）：
      · 分级自主——full_auto=False（弱模型）时危险动作不执行、收进 pending 停下等用户确认；
        full_auto=True（强模型，判据见 config.agent_full_auto）时危险动作也直接执行、不出 pending。
      · 迭代/成本上限——最多 max_steps 轮；跨轮累计处理动作数封顶 AGENT_MAX_TOOLCALLS。
      · 只读边界——写操作仍全走 _run_action→既有路由函数，继承它们的全部校验。
    纯问答（模型没提动作）一轮即止，不多烧 token。

    返回 (已执行动作, 待确认动作, 最终 reply, 最终 request)。模型报错（AgentError）直接上抛给调用方。
    """
    max_steps = config.AGENT_MAX_STEPS_FULL if full_auto else config.AGENT_MAX_STEPS
    done_all: list[ActionView] = []
    pending_all: list[ActionView] = []
    reply = ""
    request = ""
    handled = 0  # 跨轮累计处理的动作数（含待确认）
    work = list(messages)  # 独立副本，别改动调用方传进来的
    for _step in range(max_steps):
        reply, request, actions = agent.chat_reply(work, llm)
        budget = max(config.AGENT_MAX_TOOLCALLS - handled, 0)

        if full_auto:
            # 强模型：危险动作也直接执行（仍受 budget 成本阀约束），不产生 pending
            executed = [_run_action(a, db) for a in actions[:budget]]
            pending_views: list[ActionView] = []
        else:
            safe = [a for a in actions if not a["danger"]][:budget]
            danger = [a for a in actions if a["danger"]]
            executed = [_run_action(a, db) for a in safe]
            pending_views = [_action_view(a) for a in danger]

        done_all.extend(executed)
        pending_all.extend(pending_views)
        handled += len(executed) + len(pending_views)

        # 把真实执行结果回灌给模型（ReAct 的 Observation），供它下一轮判断
        obs = agent.build_observation(
            [e.model_dump() for e in executed],
            [pv.model_dump() for pv in pending_views],
        )
        work = work + [
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "reply": reply,
                        "actions": [
                            {"type": a["type"], "params": a["params"]} for a in actions
                        ],
                    },
                    ensure_ascii=False,
                ),
            },
            {"role": "user", "content": f"{config.AGENT_OBS_HEADER}\n{obs}"},
        ]

        if full_auto:
            if not actions:       # 这轮没提任何动作 = 模型给的是最终答复
                break
        else:
            if danger:            # 撞到要确认的动作 → 停下等用户点确认，不自动往下
                break
            if not safe:          # 本轮没有可执行的安全动作 = 最终答复
                break
    return done_all, pending_all, reply, request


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


def _session_running(session_id: int) -> bool:
    """后台是不是正在给这条会话写回复（在跑的不让删，免得线程写进孤儿行）。"""
    key = f"session:{session_id}"
    return bool(
        bg_jobs.find_running("chat", key) or bg_jobs.find_running("chat_actions", key)
    )


def _session_view(
    sess: ChatSession, message_count: int = 0, running: bool = False
) -> ChatSessionOut:
    """ChatSession → 页面用的视图对象。计数和运行态由调用方批量算好再传。"""
    return ChatSessionOut(
        id=sess.id,
        title=sess.title,
        day=sess.day,
        updated_at=sess.updated_at,
        message_count=message_count,
        running=running,
    )


def _session_views(db: Session, rows: list[ChatSession]) -> list[ChatSessionOut]:
    """批量补上消息数和运行态，避免每条会话各查一次（列表最多几十条）。"""
    ids = [s.id for s in rows]
    if not ids:
        return []
    counts = dict(
        db.query(ChatMessage.session_id, func.count(ChatMessage.id))
        .filter(ChatMessage.session_id.in_(ids))
        .group_by(ChatMessage.session_id)
        .all()
    )
    return [
        _session_view(s, counts.get(s.id, 0), _session_running(s.id))
        for s in rows
    ]


def _forget_session_jobs(session_id: int) -> None:
    """会话删除后清掉内存里的历史 job（防 SQLite 复用 id 时翻出旧结果）。"""
    key = f"session:{session_id}"
    bg_jobs.forget("chat", key)
    bg_jobs.forget("chat_actions", key)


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


def _chat_messages(db: Session, session_id: int, question: str, today: str) -> list[dict]:
    """拼本轮对话的 messages：素材（文档按问题挑）+ 今日计划 + 历史 + 本轮问题。

    post_chat 与 run_chat_actions 的收尾轮共用同一套拼装，保证上下文口径一致。
    **必须在把本轮新消息落库之前调用**——history 取的是"到此为止"的旧对话，新问题
    由 build_chat_prompt 单独追加，不会重复计入历史。
    """
    plan_dir = _plan_dir(db)
    note_rows = db.query(Note).order_by(Note.created_at.desc(), Note.id.desc()).all()
    # 带上编号：模型要能说"改第 3 条想法"，就必须看得到编号
    mat = agent.collect_materials(
        plan_dir, [n.content for n in note_rows], [n.id for n in note_rows], target_day=today
    )
    # 对话场景：文档按问题挑（点到方向/文件名才给全文，否则只给进度摘要）
    mat.docs, mat.docs_note = agent.build_chat_docs(question, plan_dir, _directions_map(db, plan_dir))
    mat.extra_request = agent.merge_requirements(_session_requests(db, session_id))
    # 文档被筛小后重算历史预算——不然全量文档会把"最近 7 天计划"挤成空
    agent.trim_history(mat)
    history = [{"role": m.role, "content": m.content} for m in _chat_log(db, session_id)]
    return agent.build_chat_prompt(mat, mdio.read_plan(today) or "", history, question)


# ---------------------------------------------------------------- 会话管理


@app.get("/api/chat/sessions", response_model=ChatSessionListOut, tags=["对话协商"])
def list_chat_sessions(db: Session = Depends(get_db)) -> ChatSessionListOut:
    """全部会话，最近聊过的排最前。会话是全局一份，跟当前在看哪一天无关。"""
    rows = (
        db.query(ChatSession)
        .order_by(ChatSession.updated_at.desc(), ChatSession.id.desc())
        .all()
    )
    return ChatSessionListOut(sessions=_session_views(db, rows))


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


@app.post(
    "/api/chat/sessions/batch-delete",
    response_model=ChatSessionsDeleteOut,
    tags=["对话协商"],
)
def batch_delete_chat_sessions(
    payload: ChatSessionsDeleteIn, db: Session = Depends(get_db)
) -> ChatSessionsDeleteOut:
    """批量删除会话和它们的消息。

    正在回复的会话跳过（返回 skipped_running），否则后台线程会在删完后
    继续往 chat_messages 里写，留下没有会话归属的孤儿消息。
    重复 id 先去重；不存在的 id 当作已删，不报错——多标签页同时操作时更稳。
    """
    ids = list(dict.fromkeys(payload.ids))
    rows = db.query(ChatSession).filter(ChatSession.id.in_(ids)).all()
    deletable = [s for s in rows if not _session_running(s.id)]
    skipped = len(rows) - len(deletable)
    if deletable:
        deleted_ids = [s.id for s in deletable]
        db.query(ChatMessage).filter(
            ChatMessage.session_id.in_(deleted_ids)
        ).delete(synchronize_session=False)
        db.query(ChatSession).filter(ChatSession.id.in_(deleted_ids)).delete(
            synchronize_session=False
        )
        db.commit()
        for session_id in deleted_ids:
            _forget_session_jobs(session_id)
    return ChatSessionsDeleteOut(deleted=len(deletable), skipped_running=skipped)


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
    """删除会话，连同它的全部消息。硬删，不可恢复（前端会先问一句）。

    正在回复的会话不许删：后台线程跑完还会写消息，删了只会留下孤儿行。
    """
    sess = _load_session(db, session_id)
    if _session_running(session_id):
        raise HTTPException(status_code=409, detail="这条会话正在回复，等它跑完再删")
    db.query(ChatMessage).filter(ChatMessage.session_id == session_id).delete()
    db.delete(sess)
    db.commit()
    _forget_session_jobs(session_id)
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


@app.get("/api/chat/sessions/{session_id}/job", response_model=BgJobStatus, tags=["对话协商"])
def get_chat_job(session_id: int, db: Session = Depends(get_db)) -> BgJobStatus:
    """这条会话当前 / 最近一次后台回复的状态——页面刷新后靠它续上。

    优先返回在跑的；没有在跑的、但最近一条已完成且没被消费过，也返回它
    （取走即标记已消费，避免每次刷新都重放一遍动作卡片）。
    """
    _load_session(db, session_id)
    key = f"session:{session_id}"
    job = bg_jobs.find_running("chat", key) or bg_jobs.find_running("chat_actions", key)
    if job is None:
        cands = [
            j
            for j in (bg_jobs.latest("chat", key), bg_jobs.latest("chat_actions", key))
            if j is not None and not j.consumed
        ]
        job = max(cands, key=lambda j: j.created_at) if cands else None
    if job is None:
        raise HTTPException(status_code=404, detail="这条会话没有进行中的回复")
    if job.status != "running":
        bg_jobs.consume(job.id)
    return BgJobStatus(
        job_id=job.id,
        status=job.status,
        message=job.message,
        result=job.result,
        error=job.error,
    )


@app.post("/api/chat/sessions/{session_id}", response_model=JobCreatedOut, tags=["对话协商"])
def post_chat(session_id: int, payload: ChatIn, db: Session = Depends(get_db)) -> JobCreatedOut:
    """问一句：先落库用户消息，再起后台 job 跑 agent loop，立即返回 job_id。

    为什么后台化：等模型要十几秒，以前是同步长请求——用户一导航整页重载，
    fetch 被浏览器掐掉，回复就"看不见"了。现在任务在服务端线程里跑完并落库，
    页面切走 / 刷新后靠 GET /api/bg-jobs/{id} 或会话 job 查询续上。
    同会话已有在跑的 job → 直接回旧 id（幂等，不重复烧 token）。

    上下文固定取**今天**：会话与日期解耦后，模型看的计划、动作改的计划都是
    今天那份（历史日期只读，前端把输入框锁着）。
    """
    sess = _load_session(db, session_id)
    question = (payload.question or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="问题不能为空")

    today = date_cls.today().isoformat()
    # 上下文拼装必须在落库本轮问题之前——history 取"到此为止"的旧对话，新问题单独追加
    messages = _chat_messages(db, session_id, question, today)

    # 先落用户那句，再调模型——万一模型超时，问题也不会丢
    db.add(ChatMessage(session_id=session_id, day=today, role="user", content=question))
    # 第一句顺带把标题定下来；用户手动改过的名字不动
    if sess.title == config.CHAT_DEFAULT_TITLE:
        sess.title = config.chat_title(question)
    sess.updated_at = datetime.now()
    db.commit()

    # 分级自主：当前启用的是强模型（判据见 config.agent_full_auto）→ 危险动作也直接执行、免确认
    full_auto = config.agent_full_auto(_llm_active(db))
    if full_auto:
        messages[0]["content"] += "\n\n" + config.AGENT_AUTONOMY_NOTE
    # 模型配置在请求线程里读好再带进后台：线程不借请求 session（jobs.py 同款纪律）
    llm = _llm_config(db)

    def _work() -> dict:
        wdb = SessionLocal()
        try:
            done, pending, reply, request = _run_agent_loop(messages, llm, wdb, full_auto)
            wdb.add(
                ChatMessage(
                    session_id=session_id, day=today, role="assistant",
                    content=reply, request=request or None,
                )
            )
            _trim_chat(wdb, session_id)
            wdb.commit()
            rows = _chat_log(wdb, session_id)
            return ChatOut(
                reply=reply,
                request=request,
                messages=[_chat_view(m) for m in rows],
                actions=done,
                pending=pending,
            ).model_dump()
        finally:
            wdb.close()

    job_id = bg_jobs.start("chat", f"session:{session_id}", _work, message="正在思考回复…")
    return JobCreatedOut(job_id=job_id)


@app.post(
    "/api/chat/sessions/{session_id}/actions", response_model=JobCreatedOut, tags=["对话协商"]
)
def run_chat_actions(
    session_id: int, payload: ActionRunIn, db: Session = Depends(get_db)
) -> JobCreatedOut:
    """执行用户点确认的危险动作，并让模型再跑一轮收尾（swap 的新题名靠这一步说清）。

    和 post_chat 同理走后台 job：收尾轮也要等模型十几秒，同步请求会被导航掐断。
    kind 用 chat_actions（和"正在回答"的 chat job 分开，避免去重时把确认执行吞掉）。
    前端回传的 params 不可信，照 parse_actions 再过滤一遍白名单和参数类型；
    动作本身不落库——效果（notes 表 / plans md / 已做台账 / doc_meta）才是真源。
    """
    _load_session(db, session_id)  # 会话被删了就别再动手，直接 404
    today = date_cls.today().isoformat()
    actions = agent.parse_actions({"actions": [a.model_dump() for a in payload.actions]})
    llm = _llm_config(db)

    def _work() -> dict:
        wdb = SessionLocal()
        try:
            executed = [_run_action(a, wdb) for a in actions]  # 用户确认过的危险动作，现在执行

            # 执行完不是终点：回灌真实结果，让模型再跑一轮收尾
            obs = agent.build_observation([e.model_dump() for e in executed], [])
            resume_question = (
                f"{config.AGENT_OBS_HEADER}\n{obs}\n\n"
                "（上面这些是用户刚点确认、系统已执行的动作。请据此给用户一句收尾，直接说结果——"
                "尤其 reverse.swap 要把换上的新每日一题报名字；已完成的动作不要重复执行。"
                "若确实还需要做别的、且需要用户确认的动作再提，否则 actions 给 []。）"
            )
            done2: list[ActionView] = []
            pending2: list[ActionView] = []
            reply = ""
            request = ""
            try:
                messages = _chat_messages(wdb, session_id, resume_question, today)
                done2, pending2, reply, request = _run_agent_loop(messages, llm, wdb)
            except agent.AgentError:
                # 收尾轮模型挂了：不动已执行动作的副作用，只是没有收尾人话——如实退化
                pass

            if reply:
                wdb.add(
                    ChatMessage(
                        session_id=session_id, day=today, role="assistant",
                        content=reply, request=request or None,
                    )
                )
                _trim_chat(wdb, session_id)
                wdb.commit()

            return ChatActionsOut(
                actions=executed + done2, reply=reply, request=request, pending=pending2
            ).model_dump()
        finally:
            wdb.close()

    job_id = bg_jobs.start(
        "chat_actions", f"session:{session_id}", _work, message="正在执行确认的动作…"
    )
    return JobCreatedOut(job_id=job_id)