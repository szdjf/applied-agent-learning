# 应用agent学习

个人「AI Agent 应用开发」学习仓库：**学什么、学到哪、做了什么**都在这里，代码与学习记录同源。

- 学习数据真相源：`AI-Study/`（`状态数据/` 为 JSON，`每日记录/`、`错题本/`、`总结/` 为 Markdown）
- 教学/任务规范：[`SKILL.md`](./SKILL.md)（`ai-learning-mentor`：onboard / plan / today / grade / close-day / review / status / reset）
- 实践项目：[`AI-Study/实践项目/`](./AI-Study/实践项目/README.md)（每个一级子目录是一个可独立运行的项目）

---

## 一、目录结构

```text
应用agent学习/
├── README.md                     # 本文件：仓库总览
├── SKILL.md                      # AI 学习导师核心教学流程（skill 定义）
├── .gitignore                    # 统一屏蔽 .env / 个人数据 / 数据库 / 日志 / 缓存
└── AI-Study/                     # 学习工作区
    ├── AGENTS.md                 # 工作区规则（先读 skill，JSON 只经 data_store.py 写）
    ├── USER.md                   # 学习者档案：目标、基础、时间、教学偏好
    ├── roadmap-changelog.md      # 学习路线变更日志（改了什么、为什么）
    ├── .agents/skills/ai-learning-mentor/SKILL.md   # 工作区内的 skill 副本
    ├── .workbuddy/memory/        # 长期约定与每日工作日志
    ├── Dashboard/服务/data_store.py                 # 状态数据读写（原子写入 + 校验）
    ├── 每日记录/                 # YYYY-MM-DD.md：当日教学、练习与掌握度
    ├── 总结/                     # 阶段/周复盘、复习手册、周期归档
    ├── 错题本/                   # 按知识主题归档的错题与复习状态
    ├── 资料库/                   # 来源索引（公开资料 / 本地资料）
    ├── 状态数据/                 # system-state / roadmap / dashboard-data（JSON 真相源）
    └── 实践项目/
        ├── README.md             # 项目总览
        ├── 01-自愈爬虫/          # 具备反爬诊断与规则自愈能力的智能采集 Agent
        ├── 02-逆向RAG助手/       # 逆向 RAG 助手（规划中）
        └── 03-每日学习规划agent/ # 每日学习规划系统
```

---

## 二、实践项目

| 编号 | 项目 | 一句话说明 | 技术栈 |
|---|---|---|---|
| `01-自愈爬虫` | [具备反爬诊断与规则自愈能力的智能采集 Agent](./AI-Study/实践项目/01-自愈爬虫/README.md) | 0 Token 确定性爬虫日常抓取；抓空/改版/被拦时唤醒 LangGraph 状态机诊断，人工审批后自动改写 `config/selectors.json` 恢复 | Python 3.12 · OpenAI SDK · LangGraph · Pydantic v2 · FastAPI + SSE · httpx · Playwright |
| `02-逆向RAG助手` | [逆向 RAG 助手（规划中）](./AI-Study/实践项目/02-逆向RAG助手/README.md) | 逆向工程知识库 RAG 问答助手，尚未开始 | — |
| `03-每日学习规划agent` | [每日学习规划系统](./AI-Study/实践项目/03-每日学习规划agent/README.md) | 把学习路线 md 交给大模型，按周预算/方向配额/任务时长排出「主线优先 + 带复习」的每日计划，勾完自动回写路线 | FastAPI · SQLite · 原生 HTML/JS · OpenAI 兼容多模型 |

---

## 三、快速开始

> 通用约定：`.env`、个人学习路线 md、`profile.md`、`plans/`、`data/`、数据库、日志等个人数据都已被 `.gitignore` 排除，按各项目 README 自行准备。

### 01-自愈爬虫

```powershell
cd AI-Study/实践项目/01-自愈爬虫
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
cd AI-Study/实践项目/03-每日学习规划agent
pip install -r requirements.txt
Copy-Item .env.example .env             # 填模型 Key，也可启动后在 /providers 页面填
Copy-Item profile.example.md profile.md # 改成自己的画像与周配额
python run.py                           # http://127.0.0.1:8000
```

各项目详细用法、架构与设计取舍见项目自己的 `README.md` 与文档。

---

## 四、新增项目约定

- 新项目按编号顺序放入 `AI-Study/实践项目/`：`04-xxx/`、`05-xxx/`……
- 每个项目目录**自包含**（README、依赖、配置模板、测试），目录名用 `NN-项目名`。
- 不提交任何真实密钥、个人数据或运行产物；新增环境变量同步补充 `*.example` 模板。
