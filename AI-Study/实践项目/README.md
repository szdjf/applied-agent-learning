# 实践项目总览

每个一级子目录是一个**可独立运行**的项目：带编号、README、依赖清单与配置模板。

| 编号 | 项目 | 一句话说明 | 技术栈 |
|---|---|---|---|
| `01-自愈爬虫` | [具备反爬诊断与规则自愈能力的智能采集 Agent](./01-自愈爬虫/README.md) | 0 Token 确定性爬虫日常抓取；抓空/改版/被拦时唤醒 LangGraph 状态机诊断，人工审批后自动改写 `config/selectors.json` 恢复 | Python 3.12 · OpenAI SDK · LangGraph · Pydantic v2 · FastAPI + SSE · httpx · Playwright |
| `02-逆向RAG助手` | [逆向 RAG 助手（规划中）](./02-逆向RAG助手/README.md) | 逆向工程知识库 RAG 问答助手，尚未开始 | — |
| `03-每日学习规划agent` | [每日学习规划系统](./03-每日学习规划agent/README.md) | 把学习路线 md 交给大模型，按周预算/方向配额/任务时长排出「主线优先 + 带复习」的每日计划，勾完自动回写路线 | FastAPI · SQLite · 原生 HTML/JS · OpenAI 兼容多模型 |

## 目录

```text
实践项目/
├── README.md                    # 本文件：项目总览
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

## 新增项目约定

- 新项目按编号顺序放入：`04-xxx/`、`05-xxx/`……
- 每个项目目录**自包含**（README、依赖、配置模板、测试），目录名用 `NN-项目名`。
- 不提交任何真实密钥、个人数据或运行产物；新增环境变量同步补充 `*.example` 模板。
- 新增或重命名后，请同步更新本 README 与仓库根目录 `README.md` 的项目总览。
