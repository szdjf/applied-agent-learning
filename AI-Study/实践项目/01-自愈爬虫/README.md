# 01 · 具备反爬诊断与规则自愈能力的智能采集 Agent

> Self-Healing Scraper & Anti-Bot Diagnosis Agent  
> 核心技术栈：`Python 3.12` · `OpenAI SDK (GLM-4-Flash + 强模型兜底)` · `LangGraph` · `Pydantic v2` · `FastAPI + SSE` · `httpx` · `Playwright`

---

## 一、项目结构

```text
01-自愈爬虫/
├── app/
│   ├── __init__.py
│   ├── agent.py              # LangGraph 状态机、双模型退避兜底、通用 ScrapeDiagnosisReport
│   ├── server.py             # FastAPI 微服务（同步 / SSE 流式 / request_id 追踪回放）
│   ├── runner.py             # 0 Token 确定性爬虫 + 异常唤醒 AI 自愈审批入口
│   └── tools/
│       ├── __init__.py
│       └── scraper.py        # 4 把专业工具 + TOOL_REGISTRY + 防 OOM 页面缓存
├── config/
│   └── selectors.json        # 可热更新的站点 CSS 选择器规则
├── logs/                     # 按 request_id 隔离的 JSONL 执行日志（不入库）
├── .env.example              # 环境变量模板
├── requirements.txt          # 项目依赖清单
└── README.md                 # 本说明文档
```

> 本地运行时优先读取本目录 `.env`，不存在时自动回退读取上一级目录（`实践项目/`）的 `.env`。

---

## 二、快速运行

```powershell
# 进入项目目录（确保以标准 Python 包路径导入 app.*）
cd AI-Study/实践项目/01-自愈爬虫

# 1. 安装依赖（首次使用需安装 Chromium）
pip install -r requirements.txt
playwright install chromium

# 2. 启动 FastAPI Agent 微服务
uvicorn app.server:api --reload --port 8000
# 浏览器访问交互文档：http://127.0.0.1:8000/docs

# 3. 命令行测试 SSE 流式推送（-N 关闭缓冲实时看每个节点推进）
curl.exe -N -X POST http://127.0.0.1:8000/api/scrape/stream `
  -H "Content-Type: application/json" `
  -d '{"url": "https://quotes.toscrape.com/js/"}'

# 4. 运行「0 Token 确定性爬虫 + 自愈审批」闭环 Demo
python -m app.runner
```

---

## 三、核心架构（确定性爬虫 + AI 自愈混合层）

```mermaid
flowchart TD
    A["0 Token 确定性爬虫<br/>读 config/selectors.json"] --> B{"字段全非空?"}
    B -- "是（99% 日常）" --> C["直接入库（0 Token）"]
    B -- "否（抓空/改版）" --> D["唤醒 app/agent.py LangGraph 状态机"]
    D --> E{"blocked=true?"}
    E -- "是（403/反爬）" --> F["human_captcha_node<br/>interrupt() 人工介入 / 不改配置"]
    E -- "否（网页改版）" --> G["test_selectors 试跑验证<br/>人工审批 Diff -> 备份 .bak -> 回写 config/selectors.json"]
```
