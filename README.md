# 应用agent学习

个人「AI Agent 应用开发」学习仓库：**学什么、学到哪、做了什么**都在这里，代码与学习记录同源。

- 学习工作区：[`AI-Study/`](./AI-Study/)（`状态数据/` 为 JSON 真相源，`每日记录/`、`错题本/`、`总结/` 为 Markdown 人读记录）
- 教学/任务规范：[`ai-learning-mentor` SKILL](./AI-Study/.agents/skills/ai-learning-mentor/SKILL.md)（onboard / plan / today / grade / close-day / review / status / reset）
- 实践项目：[`AI-Study/实践项目/`](./AI-Study/实践项目/README.md)（每个一级子目录是一个可独立运行的项目）

---

## 一、目录结构

```text
应用agent学习/
├── README.md                     # 本文件：仓库门面与导航
├── .gitignore                    # 全仓通用忽略规则（项目专属规则在各项目目录内）
└── AI-Study/                     # 学习工作区
    ├── AGENTS.md                 # 工作区规则（先读 skill，JSON 只经 data_store.py 写）
    ├── USER.md                   # 学习者档案：目标、基础、时间、教学偏好
    ├── roadmap-changelog.md      # 学习路线变更日志（改了什么、为什么）
    ├── .agents/skills/ai-learning-mentor/SKILL.md   # AI 学习导师 skill（唯一一份）
    ├── Dashboard/                # 看板服务（data_store.py：状态数据原子写入 + 校验）
    ├── 每日记录/                 # YYYY-MM-DD.md：当日教学、练习与掌握度
    ├── 总结/                     # 阶段/周复盘、复习手册、周期归档
    ├── 错题本/                   # 按知识主题归档的错题与复习状态
    ├── 资料库/                   # 来源索引（公开资料 / 本地资料）
    ├── 状态数据/                 # system-state / roadmap / dashboard-data（JSON 真相源）
    ├── 实践项目/                 # 01 / 02 / 03 三个项目，见下
    └── OthersProject/            # 第三方开源仓库的本地参考副本（已 .gitignore，不入库）
```

---

## 二、实践项目

| 编号 | 项目 | 一句话说明 |
|---|---|---|
| `01-自愈爬虫` | [单站点采集规则自愈运维工具](./AI-Study/实践项目/01-自愈爬虫/README.md) | 日常 0 Token 确定性采集；改版/被反爬时唤醒 LangGraph 状态机诊断，人工审批后回写采集规则（规格已定稿，代码迁移中） |
| `02-逆向RAG助手` | [逆向教学对话 Agent（面向零基础小白）](./AI-Study/实践项目/02-逆向RAG助手/README.md) | 多轮对话教学「网页数据从哪来、怎么合法采集、反爬为何存在」（规划中） |
| `03-每日学习规划agent` | [每日学习规划系统](./AI-Study/实践项目/03-每日学习规划agent/README.md) | 把学习路线 md 交给大模型，排出「主线优先 + 带复习」的每日计划，勾完自动回写路线 |

项目详情、技术栈、目录结构与「新增项目约定」见 [`AI-Study/实践项目/README.md`](./AI-Study/实践项目/README.md)。

---

## 三、环境与运行

- 运行环境基线：Python 3.12 · Windows PowerShell。
- 每个项目在自己目录内独立维护 `requirements.txt` 与 `.env.example`，不共享全局配置；安装、配置、启动步骤以各项目 README 为准。
- `.env`、个人学习路线 md、`profile.md`、`plans/`、`data/`、数据库、日志等个人数据均已被 `.gitignore` 排除，按各项目 README 自行准备。
