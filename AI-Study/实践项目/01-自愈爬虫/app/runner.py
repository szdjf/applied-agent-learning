import json
import shutil
import uuid
from pathlib import Path
import httpx
from bs4 import BeautifulSoup
from langgraph.types import Command

# runner 复用 agent.py 的状态机定义与报告模型
from app.agent import AgentState, ScrapeDiagnosisReport, build_graph
# 按 request_id 隔离的执行日志（自愈过程可审计回放）
from app.trace import RequestTraceWriter

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "selectors.json"


def run_deterministic_scraper(cfg: dict) -> tuple[bool, dict]:
    """【0 Token 确定性爬虫】平时 99% 的时间只跑这个函数，完全不调大模型。"""
    resp = httpx.get(cfg["url"], timeout=10, follow_redirects=True)
    if resp.status_code != 200:
        return False, {"_error": f"HTTP {resp.status_code}"}

    soup = BeautifulSoup(resp.text, "lxml")
    data: dict[str, list[str]] = {}
    empty_fields: list[str] = []

    for field, css in cfg["selectors"].items():
        items = [el.get_text(strip=True) for el in soup.select(css)[:3] if el.get_text(strip=True)]
        data[field] = items
        if not items:
            empty_fields.append(field)

    return (len(empty_fields) == 0), {"empty_fields": empty_fields, "data": data}


def heal_selectors_with_agent(cfg: dict, broken_fields: list[str]) -> ScrapeDiagnosisReport | None:
    """【AI 自愈层】只有在确定性爬虫抓空时才被唤醒！"""
    app = build_graph()
    schema_str = json.dumps(ScrapeDiagnosisReport.model_json_schema(), ensure_ascii=False)
    state: AgentState = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是爬虫自愈专家。旧选择器已失效，请抓网页并用 test_selectors 验证出可用的新选择器。\n"
                    "未遇 403/429 时严禁调 detect_antibot；只要 test_selectors 返回 all_passed=true，立刻停止调工具输出纯 JSON：\n"
                    f"{schema_str}"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"目标网址：{cfg['url']}。\n"
                    f"旧规则：{json.dumps(cfg['selectors'], ensure_ascii=False)}。\n"
                    f"其中这些字段抓空了：{broken_fields}。请修复出全部可用的 working_selectors 并返回报告。"
                ),
            },
        ],
        "step": 0, "max_steps": 8, "format_fail_count": 0, "use_strong_model": False, "report": None,
    }
    # 每次自愈用独立 request_id：日志按它隔离，MemorySaver 按 thread 存档
    request_id = f"self-heal-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": request_id}}
    trace = RequestTraceWriter(request_id)
    trace.write("request_start", url=cfg["url"], broken_fields=broken_fields)

    result = app.invoke(state, config=config)
    while "__interrupt__" in result:
        info = result["__interrupt__"][0].value
        trace.write("human_interrupt", reason=info["reason"])
        ans = input(f"\n⏸️ {info['reason']} | {info['prompt']}\n你的指令 > ").strip()
        trace.write("human_resume", answer=ans)
        result = app.invoke(Command(resume=ans), config=config)

    report = result.get("report")
    trace.log_report(report)
    return report


if __name__ == "__main__":
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

    print("====== 第 1 步：运行 0 Token 确定性爬虫 ======")
    ok, res = run_deterministic_scraper(cfg)
    if ok:
        print("✅ 确定性爬虫直接成功（消耗 0 Token）：", json.dumps(res["data"], ensure_ascii=False))
        raise SystemExit(0)

    print(f"⚠️ 站点疑似改版！失效字段：{res.get('empty_fields')} -> 自动唤醒 AI 自愈 Agent 查原因！")
    report = heal_selectors_with_agent(cfg, res.get("empty_fields", []))

    if not report or report.blocked:
        print("🛑 自愈失败：诊断为反爬拦截或修复失败，拒绝修改 selectors.json！")
        print("   结论：", getattr(report, "antibot_diagnosis", "未知"))
        print("   👉 请联系人工处理（反爬通常需人工过盾或更换采集策略）。")
        raise SystemExit(1)

    # 自愈成功：用自然语言亮出 AI 的诊断结论与修复方案
    print("\n====== 第 2 步：AI 自愈报告 ======")
    print("🔍 诊断结论：", report.antibot_diagnosis)
    print("📝 摘要：", report.summary)
    print("🔧 新选择器：", json.dumps(report.working_selectors, ensure_ascii=False))

    print("\n====== 第 3 步：人工审批新旧规则 Diff ======")
    print("旧规则：", cfg["selectors"])
    print("新规则：", report.working_selectors)
    approve = input("是否同意备份旧配置并覆写 selectors.json？(y/n) > ").strip().lower()

    if approve == "y":
        shutil.copy(CONFIG_PATH, CONFIG_PATH.with_suffix(".json.bak"))  # 先留后悔药备份！
        cfg["selectors"] = report.working_selectors
        cfg["fetch_strategy"] = report.fetch_strategy
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        print("✅ 已更新 selectors.json（旧版已备份至 selectors.json.bak）！\n")

        print("====== 第 3 步：重跑 0 Token 确定性爬虫验收 ======")
        ok2, res2 = run_deterministic_scraper(cfg)
        print("验收结果：", "✅ 满血恢复（0 Token）！" if ok2 else "❌ 仍失败", json.dumps(res2["data"], ensure_ascii=False, indent=2))