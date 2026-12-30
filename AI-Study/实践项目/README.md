# 实践项目总览

每个一级子目录是一个**可独立运行**的项目：带编号、README、依赖清单与配置模板。

| 编号 | 项目 | 一句话说明 | 技术栈 | 状态 |
|---|---|---|---|---|
| `01-自愈爬虫` | [单站点采集规则自愈运维工具](./01-自愈爬虫/README.md) | 绑定 SPA JSON 接口，日常 0 Token 确定性采集；字段漂移/接口改版/新增动态加密参数时唤醒 LangGraph 状态机诊断（含 XHR 抓包嗅探与降级保活），人工审批后回写 `config/selectors.json` | Python 3.12 · OpenAI SDK · LangGraph · Pydantic v2 · httpx · Playwright | 规格（PRD/TDD）已定稿，代码按 M1→M4 迁移中 |
| `02-逆向RAG助手` | [逆向教学对话 Agent（面向零基础小白）](./02-逆向RAG助手/README.md) | 多轮对话教学：教小白理解「网页数据从哪来、怎么合法采集、反爬为何存在」，教学课程库用混合检索 | Python 3.12 · OpenAI SDK · LangGraph · Pydantic v2 · Embedding · BM25 · FastAPI SSE | 规划中（目录名沿用历史路径） |
| `03-每日学习规划agent` | [每日学习规划系统](./03-每日学习规划agent/README.md) | 把学习路线 md 交给大模型，按周预算/方向配额/任务时长排出「主线优先 + 带复习」的每日计划，勾完自动回写路线 | FastAPI · SQLite · 原生 HTML/JS · OpenAI 兼容多模型 | 可用 |

## 目录

```text
实践项目/
├── README.md                    # 本文件：项目总览
├── 01-自愈爬虫/
│   ├── README.md
│   ├── requirements.txt
│   ├── .env.example             # 01 的环境变量模板
│   ├── docs/                    # 需求文档（PRD）、技术设计文档（TDD）、定位重构与改造复盘
│   ├── app/
│   │   ├── agent.py             # LangGraph 状态机 + 双模型兜底
│   │   ├── extract.py           # [M1 待建] JSON 字段路径解析与统一判空
│   │   ├── runner.py            # CLI 确定性采集 + AI 自愈审批闭环入口
│   │   ├── trace.py             # 按 request_id 隔离的 JSONL 审计日志
│   │   └── tools/scraper.py     # 抓取/反爬诊断/字段试跑工具 + 页面缓存（[M4 待建] sniff_api_requests）
│   └── config/selectors.json    # 可热更新的单站点采集规则
├── 02-逆向RAG助手/
│   └── README.md                # 定位与里程碑（代码尚未开始）
└── 03-每日学习规划agent/
    ├── README.md
    ├── requirements.txt
    ├── run.py                   # 启动入口
    ├── config.py                # 模型预设、路径等配置常量
    ├── app/                     # 后端 + 静态前端
    ├── tests/                   # pytest 用例
    ├── roadmaps/                # 学习路线 md 放这里（仅占位说明入库）
    ├── 需求文档.md / 开发文档.md
    ├── profile.example.md       # 个人画像模板
    └── .env.example             # 03 的环境变量模板
```

## 新增项目约定

> 本节是「新增项目约定」的**唯一出处**，其他文档只链接到这里。

- 新项目按编号顺序放入：`04-xxx/`、`05-xxx/`……
- 每个项目目录**自包含**（README、依赖、配置模板、测试），目录名用 `NN-项目名`。
- 项目专属的忽略规则（个人数据、数据库等）写在该项目自己的 `.gitignore`，根 `.gitignore` 只放全仓通用规则。
- 不提交任何真实密钥、个人数据或运行产物；新增环境变量同步补充 `*.example` 模板。
- 新增或重命名后，请同步更新本 README 与仓库根目录 `README.md` 的项目总览。
