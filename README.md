# agent-projects

Agent 实践项目合集：每个一级目录是一个**可独立运行**的项目，带编号、README、依赖清单与配置模板。

| 编号 | 项目 | 一句话说明 | 技术栈 |
|---|---|---|---|
| `01-自愈爬虫` | [具备反爬诊断与规则自愈能力的智能采集 Agent](./01-自愈爬虫/README.md) | 0 Token 确定性爬虫日常抓取；抓空/改版/被拦时唤醒 LangGraph 状态机诊断，人工审批后自动改写 `config/selectors.json` 恢复 | Python 3.12 · OpenAI SDK · LangGraph · Pydantic v2 · FastAPI + SSE · httpx · Playwright |
| `02-逆向RAG助手` | [逆向 RAG 助手（规划中）](./02-逆向RAG助手/README.md) | 逆向工程知识库 RAG 问答助手，尚未开始 | — |
| `03-每日学习规划agent` | [每日学习规划系统](./03-每日学习规划agent/README.md) | 把学习路线 md 交给大模型，按周预算/方向配额/任务时长排出「主线优先 + 带复习」的每日计划，勾完自动回写路线 | FastAPI · SQLite · 原生 HTML/JS · OpenAI 兼容多模型 |

## 目录结构

```text
agent-projects/
├── README.md                    # 本文件：项目总览
├── .gitignore                   # 统一屏蔽 .env / 个人数据 / 数据库 / 日志 / 缓存
├── 01-自愈爬虫/
│   ├── README.md
│   ├── requirements.txt
│   ├── .env.example             # 01 的环境变量模板
│   ├── app/
│   │   ├── agent.py             # LangGraph 状态机 + 双模型兜底
│   │   ├── server.py            # FastAPI 微服务（同步 / SSE / 追踪回放）
│   │   ├── runner.py            # 确定性爬虫 + 自愈审批闭环入口
│   │   └── tools/scraper.py     # 4 把爬虫工具 + 页面缓存
│   └── config/selectors.json    # 可热更新的站点选择器规则
├── 02-逆向RAG助手/
│   └── README.md                # 占位，待补充
└── 03-每日学习规划agent/
    ├── README.md
    ├── requirements.txt
    ├── run.py                   # 启动入口
    ├── app/                     # 后端 + 静态前端
    ├── tests/                   # pytest 用例
    ├── roadmaps/                # 学习路线 md 放这里（仅占位说明入库）
    ├── 需求文档.md / 开发文档.md
    └── .env.example             # 03 的环境变量模板
```

## 快速开始

> 通用约定：`.env`、个人学习路线、画像、数据库、日志等个人数据都已被 `.gitignore` 排除，需要按各项目 README 自行准备。

### 01-自愈爬虫

```powershell
cd 01-自愈爬虫
pip install -r requirements.txt
playwright install chromium

# 准备环境变量（复制模板后填入 GLM_API_KEY 等）
Copy-Item .env.example .env

# 启动 HTTP 服务（Swagger: http://127.0.0.1:8000/docs）
uvicorn app.server:api --reload --port 8000

# 或直接跑「0 Token 确定性爬虫 + 自愈审批」闭环 Demo
python -m app.runner
```

### 03-每日学习规划agent

```powershell
cd 03-每日学习规划agent
pip install -r requirements.txt
Copy-Item .env.example .env             # 填模型 Key，也可启动后在 /providers 页面填
Copy-Item profile.example.md profile.md # 改成自己的画像与周配额
python run.py                           # http://127.0.0.1:8000
```

详细用法、架构与设计取舍见各项目自己的 `README.md` 与文档。

## 新增项目约定

- 新项目按编号顺序放入：`04-xxx/`、`05-xxx/`……
- 每个项目目录**自包含**（README、依赖、配置模板、测试），目录名用 `NN-项目名`。
- 不提交任何真实密钥、个人数据或运行产物；新增环境变量同步补充 `*.example` 模板。
