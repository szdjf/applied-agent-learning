"""W5 Agent HTTP 服务：直接复用 W4 LangGraph 状态机，提供同步接口 + SSE 流式进度接口。"""

import json
import sys
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from datetime import datetime

import time
LOG_DIR = Path(__file__).parent / "logs"

# 把同级的 w4_smart_scraper 加入导包路径，直接复用你写好的状态机与工具箱！
W4_DIR = Path(__file__).resolve().parents[1] / "w4_smart_scraper"
sys.path.insert(0, str(W4_DIR))

from w4_01_agent import AgentState, ScrapeDiagnosisReport, build_graph  # noqa: E402

api = FastAPI(title="自愈爬虫与反爬诊断 Agent 服务", version="1.0.0")
agent_graph = build_graph()  # 服务启动时编译一次状态图，所有请求复用

class RequestTraceWriter:
    def __init__(self, request_id: str):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.request_id = request_id
        self.path = LOG_DIR / f"{request_id}.jsonl"

    def write(self, event: str, **fields) -> None:
        record = {
            "ts": datetime.now().isoformat(timespec="milliseconds"),
            "request_id": self.request_id,
            "event": event,
            **fields,
        }
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


# ================= 请求与响应 Pydantic 契约 =================
class ScrapeRequest(BaseModel):
    url: str = Field(..., description="目标网页 URL，如 https://quotes.toscrape.com/js/")
    goal: str = Field(
        default="总结页面核心内容，并提取关键结构化信息与对应 CSS 选择器。",
        description="本次采集目标描述",
    )
    max_steps: int = Field(default=8, ge=1, le=15, description="最大推理步数（1~15）")

    @field_validator("url")
    @classmethod
    def check_safe_url(cls, v: str) -> str:
        # 回扣 W2：安全硬边界同样焊死在 HTTP 入口！
        if not v.startswith(("http://", "https://")):
            raise ValueError("URL 必须以 http:// 或 https:// 开头")
        if "127.0.0.1" in v or "localhost" in v:
            raise ValueError("安全拦截：禁止访问内网地址")
        return v


class ScrapeResponse(BaseModel):
    request_id: str
    status: str  # "completed" | "interrupted"
    report: ScrapeDiagnosisReport | None = None
    interrupt_info: dict | None = None


def _make_initial_state(req: ScrapeRequest) -> AgentState:
    schema_str = json.dumps(ScrapeDiagnosisReport.model_json_schema(), ensure_ascii=False)
    return {
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是专业采集与反爬诊断 Agent。\n"
                    "1. 优先调 fetch_http 试探；若 visible_text_len 极小或提空，再换 render_browser。\n"
                    "2. 未遇 403/429 时禁止调用 detect_antibot（antibot_diagnosis 填 '无明显反爬'）。\n"
                    "3. 只要 test_selectors 返回 all_passed=true，立刻停止调工具，只输出符合以下 Schema 的纯 JSON：\n"
                    f"{schema_str}"
                ),
            },
            {"role": "user", "content": f"抓取 {req.url} ，任务：{req.goal}"},
        ],
        "step": 0,
        "max_steps": req.max_steps,
        "format_fail_count": 0,
        "use_strong_model": False,
        "report": None,
    }


# ================= 接口 1：健康检查 =================
@api.get("/health")
def health():
    return {"status": "ok", "service": "self-healing-scraper-agent"}


# ================= 接口 2：同步采集接口（必须用普通 def，防阻塞事件循环！） =================
@api.post("/api/scrape", response_model=ScrapeResponse)
def scrape_sync(req: ScrapeRequest):
    request_id = f"req_{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": request_id}}
    try:
        result = agent_graph.invoke(_make_initial_state(req), config=config)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Agent 执行失败：{e}")

    if "__interrupt__" in result:
        return ScrapeResponse(
            request_id=request_id,
            status="interrupted",
            interrupt_info=result["__interrupt__"][0].value,
        )
    return ScrapeResponse(request_id=request_id, status="completed", report=result.get("report"))


# ================= 接口 3：SSE 流式推送接口（每跑完 1 个 LangGraph 节点立刻推送！） =================
@api.post("/api/scrape/stream")
def scrape_stream(req: ScrapeRequest):
    request_id = f"req_{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": request_id}}

    def event_generator():
        trace = RequestTraceWriter(request_id)
        trace.write("request_start", url=req.url, goal=req.goal)
        t_node = time.perf_counter()

        try:
            for chunk in agent_graph.stream(_make_initial_state(req), config=config, stream_mode="updates"):
                node_ms = round((time.perf_counter() - t_node) * 1000, 2)
                for node_name, patch in chunk.items():
                    step_val = patch.get("step") if isinstance(patch, dict) else None
                    trace.write("node_done", node=node_name, latency_ms=node_ms, step=step_val)

                    payload = {"request_id": request_id, "node": node_name, "latency_ms": node_ms}
                    if isinstance(patch, dict) and patch.get("report"):
                        payload["report"] = patch["report"].model_dump()
                    elif step_val:
                        payload["step"] = step_val
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                t_node = time.perf_counter()  # 每跑完 1 个节点重置秒表起点！

            trace.write("request_done")
            yield f"data: {json.dumps({'request_id': request_id, 'event': 'done'}, ensure_ascii=False)}\n\n"
        except Exception as e:
            trace.write("error")
            yield f"data: {json.dumps({'request_id': request_id, 'event': 'error', 'detail': str(e)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@api.get("/api/traces/{request_id}")
def get_trace(request_id: str):
    # 安全防线：只允许字母数字下划线，彻底挡住 "../../.env" 路径穿越攻击！
    if not request_id.replace("_", "").isalnum():
        raise HTTPException(status_code=400, detail="非法的 request_id")

    trace_file = LOG_DIR / f"{request_id}.jsonl"
    if not trace_file.exists():
        raise HTTPException(status_code=404, detail=f"未找到日志：{request_id}")

    events = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    return {"request_id": request_id, "event_count": len(events), "events": events}