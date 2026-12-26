# 具备反爬诊断与规则自愈能力的智能采集 Agent

> Self-Healing Scraper & Anti-Bot Diagnosis Agent  
> 核心技术栈：`Python 3.12` · `OpenAI SDK (GLM-4-Flash + 强模型兜底)` · `LangGraph` · `Pydantic v2` · `FastAPI + SSE` · `httpx` · `Playwright`

---

## 一、项目解决什么问题？

传统爬虫的痛点在于 **网站改版即挂、遇到风控盲目重试**；纯 AI 浏览器的痛点在于 **Token 成本高、速度慢、不可控**。

本项目采用 **「确定性脚本（99% 日常，0 Token）+ AI 自愈决策层（故障时唤醒）」** 混合架构：
1. **平时**：直接读取 `selectors.json` 跑毫秒级 `httpx + BeautifulSoup` 确定性爬虫，**0 Token 消耗**；
2. **异常时**：自动唤醒 LangGraph 状态机 Agent，先区分 **「反爬拦截（403/盾/验证码）」** 还是 **「网页改版 / JS 动态渲染」**；
3. **改版自愈**：自动在本地缓存 HTML 上试跑验证新 CSS 选择器，经人工审批 Diff 后自动备份旧版（`.bak`）并回写 `selectors.json`，随后恢复 0 Token 抓取。

---

## 二、系统整体架构图

```mermaid
flowchart TD
    subgraph API["服务入口层 (w5_agent_service/server.py)"]
        U["HTTP / Swagger / 前端客户端"] --> HEALTH["GET /health"]
        U --> SYNC["POST /api/scrape (def 线程池)"]
        U --> SSE["POST /api/scrape/stream (SSE 闭包生成器)"]
        U --> TRACE["GET /api/traces/{request_id}"]
    end

    subgraph GRAPH["状态机编排层 (w4_smart_scraper/w4_01_agent.py)"]
        START((START)) --> LLM["llm_node<br/>GLM-4-Flash + 强模型兜底<br/>Pydantic 出口验货"]
        LLM -- "tool_calls" --> TOOL["tool_node"]
        LLM -- "格式打回重修" --> LLM
        LLM -- "report 验货通过 / max_steps" --> END((END))
        TOOL -- "normal" --> LLM
        TOOL -- "blocked=true" --> HUMAN["human_captcha_node<br/>interrupt() 存档暂停<br/>Command(resume) 原地复活"]
        HUMAN --> LLM
    end

    subgraph TOOLS["工具执行层 (w4_smart_scraper/scraper_tools.py)"]
        T1["fetch_http<br/>轻量快抓 + JS空壳探针"]
        T2["render_browser<br/>Playwright 无头渲染"]
        T3["detect_antibot<br/>响应头/源码风控诊断"]
        T4["test_selectors<br/>批量沙箱试跑器"]
        CACHE[("PAGE_CACHE<br/>上限 50 页 / 单页 2MB")]
    end

    SYNC --> START
    SSE --> START
    SSE --> LOG[("logs/{request_id}.jsonl")]
    TRACE --> LOG
    TOOL --> T1 & T2 & T3 & T4
    T1 & T2 & T3 & T4 --> CACHE
```

---

## 三、目录结构与文件分工

```text
agent-projects/   （节选：01-自愈爬虫/）
├── .env                                # 密钥配置（已加入 .gitignore，不入库）
├── README.md                           # 本项目说明与架构文档
├── w1_01_protocol.py                   # 演进史：原生四角色消息协议与 tool_call_id
├── w1_02_pydantic_tool.py              # 演进史：Pydantic 生成 Schema 与参数校验
├── w1_03_react_agent.py                # 演进史：无框架手搓 ReAct 双层循环与 PAGE_CACHE
├── w2_01_structured_agent.py           # 演进史：@field_validator SSRF 锁 + 出口 JSON 验货
├── w2_02_resilient_agent.py            # 演进史：指数退避重试 + 主备模型兜底
├── w2_03_traced_agent.py               # 演进史：JSONL 单步追踪与 Token 滚雪球观测
├── w3_01_langgraph_agent.py            # 演进史：LangGraph StateGraph 重构
├── w3_02_hitl_agent.py                 # 演进史：MemorySaver + interrupt() 人工断点复活
├── w4_smart_scraper/                   # 核心包：爬虫工具与自愈状态机
│   ├── scraper_tools.py                # 4 把专业工具 + TOOL_REGISTRY + 防 OOM 缓存
│   ├── w4_01_agent.py                  # LangGraph 编排 + ScrapeDiagnosisReport 通用报告
│   ├── selectors.json                  # 可热更新的站点提取规则配置
│   └── w4_02_self_healing_runner.py    # 确定性爬虫 + 故障自愈审批闭环入口
└── w5_agent_service/                   # 服务包：对外 HTTP 微服务
    ├── server.py                       # FastAPI 同步 / SSE 流式 / 追踪回放接口
    └── logs/                           # 按 request_id 隔离的 JSONL 执行日志
```

---

## 四、核心工程设计决策（Why & Trade-off）

| 设计点 | 为什么这么做 | 不这么做会出什么问题 |
|---|---|---|
| **句柄传递 `PAGE_CACHE`** | 完整 HTML 留本地，只传 `page_id` + 预览 | 每轮重发整页 HTML，`prompt_tokens` 滚雪球撑爆上下文 |
| **缓存上限（50 页 / 2MB）** | 淘汰最老页面 + 超大响应体截断 | 长期运行服务或遇到陷阱大页面导致 OOM 宕机 |
| **双层容错（退避 + 升级）** | 429/超时退避重试；JSON 先清洗围栏再打回；连续失败切强模型 | 限流即崩，或小模型一个小格式瑕疵就白烧贵模型 |
| **吞异常 + `max_steps`** | 工具内吞异常让模型自纠，外层步数强制熔断 | 只吞不限会无限死循环烧光钱；不吞则偶发超时直接崩 |
| **入口/出口代码硬锁** | `@field_validator` 拦内网 SSRF + `ScrapeDiagnosisReport` 验货 | 提示词软约束可被绕过；下游程序拿散文无法解析 |
| **LangGraph + Checkpointer** | `tool_node` 遇 403 条件分叉进 `interrupt()`，凭 `thread_id` 复活 | 普通 `for` 循环难以跨请求/跨重启冻结现场等待人工 |
| **FastAPI 路由用普通 `def`** | 同步阻塞调用交由线程池并发执行 | 写在 `async def` 里会卡死单线程事件循环，连 `/health` 都超时 |
| **SSE 流内 `try/except`** | 流开始后 200 头已发出，出错时 `yield` `event: error` | 中途 `raise HTTPException(500)` 无法改状态码，连接粗暴断开 |

---

## 五、快速运行指南

```powershell
# 1. 启动 Agent HTTP 微服务
uvicorn server:api --app-dir 01-自愈爬虫/w5_agent_service --reload --port 8000

# 2. 浏览器打开交互文档调试
# http://127.0.0.1:8000/docs

# 3. 命令行测试 SSE 流式推送（加 -N 关闭缓冲，逐条实时看节点推进）
curl.exe -N -X POST http://127.0.0.1:8000/api/scrape/stream `
  -H "Content-Type: application/json" `
  -d '{"url": "https://quotes.toscrape.com/js/"}'

# 4. 运行自愈爬虫闭环 Demo
python 01-自愈爬虫/w4_smart_scraper/w4_02_self_healing_runner.py
```
