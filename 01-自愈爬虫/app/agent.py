import json
import operator
import os
from pathlib import Path
import time
from typing import Annotated, TypedDict

from dotenv import load_dotenv
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI
from pydantic import BaseModel, Field, ValidationError

# ★ 一行导入你刚亲手写好的 4 把专业爬虫工具！
from app.tools.scraper import build_openai_tools, run_tool_safely

# 自动向上找上一级 实践项目/.env，不用复制两份密钥
PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")
load_dotenv(PROJECT_ROOT.parent / ".env")  # 回退读取共享 实践项目/.env

primary_client = OpenAI(api_key=os.getenv("GLM_API_KEY"), base_url=os.getenv("GLM_BASE_URL"))
PRIMARY_MODEL = os.getenv("GLM_MODEL", "glm-4-flash")
fallback_client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"), base_url=os.getenv("OPENAI_BASE_URL"))
FALLBACK_MODEL = os.getenv("OPENAI_MODEL", "deepseek-chat")


def call_llm_resilient(messages: list[dict], tools: list[dict], force_fallback: bool = False):
    if force_fallback:
        return fallback_client.chat.completions.create(
            model=FALLBACK_MODEL, messages=messages, tools=tools, temperature=0.1
        )
    for attempt in range(3):
        try:
            return primary_client.chat.completions.create(
                model=PRIMARY_MODEL, messages=messages, tools=tools, temperature=0.1
            )
        except (APITimeoutError, APIConnectionError, APIStatusError) as e:
            code = getattr(e, "status_code", None)
            if (isinstance(e, (APITimeoutError, APIConnectionError)) or code in (429, 500, 502, 503, 504)) and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            return fallback_client.chat.completions.create(
                model=FALLBACK_MODEL, messages=messages, tools=tools, temperature=0.1
            )


def clean_json_text(raw: str) -> str:
    text = raw.strip()
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if 0 <= start < end else text


# ================= 出口诊断与自愈报告图纸 =================
class QuoteItem(BaseModel):
    text: str = Field(..., description="名言原文")
    author: str = Field(..., description="作者姓名")


class ScrapeDiagnosisReport(BaseModel):
    url: str = Field(..., description="目标网址")
    fetch_strategy: str = Field(..., description="最终生效的抓取方式：'http'、'playwright' 或 'blocked'")
    blocked: bool = Field(..., description="是否遭遇反爬拦截")
    antibot_diagnosis: str = Field(default="无明显反爬", description="反爬诊断结论")
    working_selectors: dict[str, str] = Field(default_factory=dict, description="验证通过的 CSS 选择器字典")
    summary: str = Field(..., description="用简洁中文直接回答用户的采集目标（给人看）")       # ★ 新增：人话总结！
    extracted_data: dict = Field(default_factory=dict, description="提取出的结构化数据字典（给程序用）")  # ★ 替代写死的 top_quotes！

# ================= LangGraph 状态机（完全复用 W3 骨架！） =================
class AgentState(TypedDict):
    messages: Annotated[list[dict], operator.add]
    step: int
    max_steps: int
    format_fail_count: int
    use_strong_model: bool
    report: ScrapeDiagnosisReport | None


def llm_node(state: AgentState) -> dict:
    step = state["step"] + 1
    print(f"\n--- [Node: llm_node | Step {step}/{state['max_steps']}] ---")
    resp = call_llm_resilient(state["messages"], build_openai_tools(), force_fallback=state["use_strong_model"])
    msg = resp.choices[0].message
    assistant_dict = msg.model_dump(exclude_none=True)

    if msg.tool_calls:
        return {"messages": [assistant_dict], "step": step}

    try:
        report = ScrapeDiagnosisReport.model_validate_json(clean_json_text(msg.content or ""))
        print("  [出口验货通过] 拿到 ScrapeDiagnosisReport！")
        return {"messages": [assistant_dict], "step": step, "report": report}
    except ValidationError as e:
        fails = state["format_fail_count"] + 1
        print(f"  [出口打回 #{fails}] {e.errors()[0]['msg']}")
        fix_msg = {"role": "user", "content": f"JSON 校验失败：{e}。请只输出符合 Schema 的纯 JSON！"}
        return {"messages": [assistant_dict, fix_msg], "step": step, "format_fail_count": fails, "use_strong_model": fails >= 2}


def tool_node(state: AgentState) -> dict:
    print(f"--- [Node: tool_node | Step {state['step']}] ---")
    tool_msgs: list[dict] = []
    for tc in state["messages"][-1].get("tool_calls", []):
        fn_name, fn_args = tc["function"]["name"], tc["function"]["arguments"]
        print(f"  -> 调用工具：{fn_name}({fn_args})")
        t0 = time.perf_counter()
        result = run_tool_safely(fn_name, fn_args)
        ms = round((time.perf_counter() - t0) * 1000, 2)
        print(f"  <- 返回（{ms}ms）：{result[:160]}")
        tool_msgs.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
    return {"messages": tool_msgs}


def human_captcha_node(state: AgentState) -> dict:
    decision = interrupt({"reason": "遭遇反爬拦截", "prompt": "请输入人工指令（如 'abort' 直接汇报拦截）："})
    return {"messages": [{"role": "user", "content": f"【人工接管指令】{decision}"}]}


def route_after_llm(state: AgentState) -> str:
    if state["report"] is not None or state["step"] >= state["max_steps"]:
        return "end"
    return "tools" if state["messages"][-1].get("tool_calls") else "retry_llm"


def route_after_tool(state: AgentState) -> str:
    return "human" if '"blocked": true' in state["messages"][-1].get("content", "").lower() else "llm"


def build_graph():
    workflow = StateGraph(AgentState)
    workflow.add_node("llm_node", llm_node)
    workflow.add_node("tool_node", tool_node)
    workflow.add_node("human_captcha_node", human_captcha_node)

    workflow.add_edge(START, "llm_node")
    workflow.add_edge("human_captcha_node", "llm_node")
    workflow.add_conditional_edges("tool_node", route_after_tool, {"human": "human_captcha_node", "llm": "llm_node"})
    workflow.add_conditional_edges("llm_node", route_after_llm, {"tools": "tool_node", "retry_llm": "llm_node", "end": END})
    return workflow.compile(checkpointer=MemorySaver())


if __name__ == "__main__":
    app = build_graph()
    schema_str = json.dumps(ScrapeDiagnosisReport.model_json_schema(), ensure_ascii=False)

    # ★ 实战靶场：纯 JS 动态渲染版名言站！看看 Agent 能不能先 HTTP 试探 -> 发现空壳 -> 自主切换 Playwright 渲染！
    target_url = "https://quotes.toscrape.com/js/"
    initial_state: AgentState = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是专业采集与反爬诊断 Agent。标准工作流：\n"
                    "1. 优先调 fetch_http 试探；若发现 visible_text_len 极小（JS 动态渲染页）或选择器提空，再改调 render_browser。\n"
                    "2. 若遭遇 403/429，调 detect_antibot 诊断，未遇到禁止调用，antibot_diagnosis直接填‘无明显反爬’。\n"
                    "3. 拿到页面后，必须调用 test_selectors 验证 title/quote/author 选择器全部命中，再输出最终纯 JSON：\n"
                    f"{schema_str}"
                ),
            },
            {"role": "user", "content": f"抓取 {target_url} ，提取页面标题、前 3 条名言及作者，并给出验证通过的 CSS 选择器。"},
        ],
        "step": 0,
        "max_steps": 10,
        "format_fail_count": 0,
        "use_strong_model": False,
        "report": None,
    }

    config = {"configurable": {"thread_id": "w4-js-test-001"}}
    result = app.invoke(initial_state, config=config)
    while "__interrupt__" in result:
        info = result["__interrupt__"][0].value
        user_decision = input(f"\n⏸️ {info['reason']} | {info['prompt']}\n你的指令 > ").strip()
        result = app.invoke(Command(resume=user_decision), config=config)

    print("\n================ 最终采集与诊断报告 ================")
    if result.get("report"):
        print(result["report"].model_dump_json(indent=2))