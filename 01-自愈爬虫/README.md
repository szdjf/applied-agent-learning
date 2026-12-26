# 01 · 具备反爬诊断与规则自愈能力的智能采集 Agent

> Self-Healing Scraper & Anti-Bot Diagnosis Agent（第一周期结业作品 · 15/15 ✅）  
> 核心技术栈：`Python 3.12` · `OpenAI SDK (GLM-4-Flash + 强模型兜底)` · `LangGraph` · `Pydantic v2` · `FastAPI + SSE` · `httpx` · `Playwright`

---

## 一、目录结构

```text
01-自愈爬虫/
├── README.md                           # 本项目说明与架构文档
├── w4_smart_scraper/                   # 核心包：爬虫工具与自愈状态机
│   ├── scraper_tools.py                # 4 把专业工具 + TOOL_REGISTRY + 防 OOM 缓存
│   ├── w4_01_agent.py                  # LangGraph 编排 + ScrapeDiagnosisReport 通用报告
│   ├── selectors.json                  # 可热更新的站点提取规则配置
│   └── w4_02_self_healing_runner.py    # 确定性爬虫 + 故障自愈审批闭环入口
└── w5_agent_service/                   # 服务包：对外 HTTP 微服务
    ├── server.py                       # FastAPI 同步 / SSE 流式 / 追踪回放接口
    └── logs/                           # 按 request_id 隔离的 JSONL 执行日志
```

> 环境变量放在仓库根目录 `.env`（由根目录 `.env.example` 复制，已加入 `.gitignore`，不入库）。

---

## 二、快速运行命令

```powershell
# 1. 启动 Agent HTTP 微服务
uvicorn server:api --app-dir 01-自愈爬虫/w5_agent_service --reload --port 8000

# 2. 浏览器打开交互文档调试
# http://127.0.0.1:8000/docs

# 3. 命令行测试 SSE 流式推送
curl.exe -N -X POST http://127.0.0.1:8000/api/scrape/stream `
  -H "Content-Type: application/json" `
  -d '{"url": "https://quotes.toscrape.com/js/"}'

# 4. 运行自愈爬虫闭环 Demo
python 01-自愈爬虫/w4_smart_scraper/w4_02_self_healing_runner.py
```

---

## 三、核心架构（确定性爬虫 + AI 自愈混合层）

```mermaid
flowchart TD
    A["0 Token 确定性爬虫<br/>读 selectors.json"] --> B{"字段全非空?"}
    B -- "是（99% 日常）" --> C["直接入库（0 Token）"]
    B -- "否（抓空/改版）" --> D["唤醒 w4_01 LangGraph 状态机"]
    D --> E{"blocked=true?"}
    E -- "是（403/反爬）" --> F["human_captcha_node<br/>interrupt() 人工介入 / 不改配置"]
    E -- "否（网页改版）" --> G["test_selectors 试跑验证<br/>人工审批 Diff -> 备份 .bak -> 回写 selectors.json"]
```
