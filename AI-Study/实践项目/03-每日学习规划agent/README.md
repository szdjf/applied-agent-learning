# 每日学习规划系统

一个**本地运行**的学习调度 Web 网站：把你自己的学习路线 md 丢给它，它调用大模型（商汤 SenseNova / 阿里云百炼 / 火山方舟 等 OpenAI 兼容端点）帮你排出**主线优先、连续推进、带复习**的每日计划。

不是"记事本 + 规划器"，而是**学习调度员**——盯着你别跑偏、逼着主线连续推进、顺手帮你复习。

---

## 它解决什么问题

同时在学多个方向时，最常见的三种崩法：

1. **主线被稀释**——几个方向混在一起，主线推进速度被拖慢
2. **东一榔头西一棒槌**——今天学 A、明天学 B，主线完全不连续
3. **学了就忘**——某个方向连着学几天，回头再看前面已经忘了

根因往往不是不努力，而是：**几份路线各自按"每天 1-2 小时"写，加起来远超你实际能投入的时间。**

本系统的解法是把时间切成三层：

| 层 | 内容 |
|----|------|
| L1 总预算 | 你每周实际能投多少小时 |
| L2 方向配额 | 每个方向分到多少（写在 `profile.md`） |
| L3 任务时长 | 规划文档里每条任务标好分钟数 |

排计划时**先按配额切时间，再在配额内挑任务**，而不是挑到塞满为止。

---

## 核心特点

- **文件即真源**——规划文档和每日计划都是 md 文件，数据库只存索引。永远不会出现"网页和文件不一致"，因为压根没有第二份数据。你在编辑器里改完，刷新网页就能看到。
- **强制接地，不编内容**——每条任务必须带上 `src`（从哪份文档哪一行拆出来的），程序会校验真实性。模型编造的学习主题从结构上进不来。
- **只有带时长标注的任务才排**——`（90min）` 才进计划；能力清单、验收标准这类 `- [ ]` 是参考项，不会被误排成今日任务。
- **自动回写**——某条大任务拆出的当日任务全做完，程序自动把规划文档里那行改成 `- [x]`，并在页面显示"已回写：xxx.md 第 N 行"。
- **不靠模型自觉**——两层固定锚点（`profile.md` + 进度快照）、三步管线、代码硬校验闸门：接地、防跳步、防编造，换强模型弱模型都稳。
- **模型随便换**——右上角【模型】按钮里选商汤 SenseNova / 阿里云百炼 / 火山方舟 / 自定义中转站，填地址 + 模型名 + Key 就行，还带【测试连接】验通。

---

## 快速上手（5 步）

> 环境要求：Python 3.12（3.10+ 应可）

**1. 克隆并进入目录**

```bash
git clone https://github.com/szdjf/applied-agent-learning.git
cd applied-agent-learning/AI-Study/实践项目/03-每日学习规划agent
```

**2. 建虚拟环境并装依赖**

```bash
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
```

**3. 填两个本地配置（都从模板复制）**

```powershell
Copy-Item .env.example .env                     # 填你自己的 API Key
Copy-Item profile.example.md profile.md         # 改成你自己的画像与周配额
```

- `SENSENOVA_API_KEY` 去 https://platform.sensenova.cn/ 申请（商汤日日新，公测免费）；用百炼填 `BAILIAN_API_KEY`、用方舟填 `ARK_API_KEY`
- 也可以完全不碰 `.env`：启动后点页面右上角【模型】按钮，选好供应商、填 Key，点【保存并启用】即可
- `profile.md` 是**给 Agent 看的全局设置**，每次生成计划时放在提示词最前面、优先级最高。重点改这三块：**学习者画像**、**方向定义与优先级**、**每周时间配额**

**4. 把你的学习路线 md 放进 `roadmaps/`**

格式要求见该目录下的 `_说明.txt`，一句话版：

```markdown
- [x] 已完成的任务
- [ ] 异步并发改写（90min）—— 带时长标注的才会被排进当日计划
- [ ] 某周小专题（75min × 2 次）—— 要分 2 次做完的周级任务
```

**5. 启动**

```bash
python run.py
```

浏览器打开 http://127.0.0.1:8000

---

## 使用流程

```
① 学习素材页 ──→ 设置「规划文档目录」指向 roadmaps/，点【重新扫描】
                 （顺手可以写几条「我的想法」，Agent 排计划时会参考）
       ↓
② 今日计划页 ──→ 填今天可用几小时，点【生成今日计划】
                 Agent 读：你的 profile + 规划文档进度 + 想法 + 最近 7 天计划
       ↓
③ 生成 plans/YYYY-MM-DD.md ──→ 网页上打勾，或用你自己的编辑器改
       ↓
④ 大任务全做完 ──→ 程序自动回写规划文档里那行，页面显示"已回写：xxx.md 第 N 行"
       ↓
⑤ 次日 ──→ 重新生成，Agent 接着最新进度继续推进
```

---

## 目录结构

```
03-每日学习规划agent/
├── README.md            # 本文件
├── 需求文档.md           # 完整需求规格（想改功能先看这个）
├── 开发文档.md           # 实现细节、函数职责与版本变更（写代码时的直接依据）
├── profile.md           # Agent 全局设置【个人数据，不进仓库】
├── profile.example.md   # 上面那份的脱敏模板【进仓库】
├── .env                 # API Key【个人数据，不进仓库】
├── .env.example         # 环境变量模板【进仓库】
├── config.py            # 配置：模型预设、路径默认值（Key 从环境变量或页面读）
├── requirements.txt
├── run.py               # 启动入口
├── app/
│   ├── main.py          # FastAPI 接口（页面 + API）
│   ├── database.py      # 数据库连接
│   ├── models.py        # ORM：notes / settings / doc_meta / chat_sessions / chat_messages / llm_usage
│   ├── schemas.py       # 请求响应格式
│   ├── agent.py         # 提示词拼接 + 调大模型 + JSON 解析
│   ├── jobs.py          # 后台生成任务
│   ├── bg_jobs.py       # 通用后台任务注册表（聊天 / 动作 / 拆解）
│   ├── reverse_pick.py  # 逆向「每日一题」确定性选题器
│   ├── backfill_reverse_done.py  # 一次性维护脚本：补写历史「已做」台账
│   ├── mdio.py          # md 解析、每日计划读写、回写定位
│   └── static/
│       ├── plan.html        # 今日计划页（含右侧 Agent 讨论抽屉）
│       ├── materials.html   # 学习素材页
│       ├── providers.html   # 模型配置页
│       ├── usage.html       # Token 用量页
│       ├── style.css        # 全站唯一样式源（改样式要 bump ?v=）
│       ├── api.js           # 公共前端小工具（fetch / esc / 日期）
│       └── bg/              # 各页背景图
├── tests/               # pytest 用例
├── roadmaps/    # ← 把你的路线 md 放这里
│   └── _说明.txt          # 目录说明与格式要求
├── plans/               # 每日计划 md（程序生成）【不进仓库】
└── data/study.db        # SQLite【不进仓库】
```

---

## 技术栈

| 层 | 选型 |
|----|------|
| 后端 | Python + FastAPI + Uvicorn |
| 数据库 | SQLite + SQLAlchemy ORM（只存索引和元数据） |
| 前端 | 静态 HTML + Bootstrap 5（CDN）+ 原生 JS fetch |
| Agent | 商汤 SenseNova（`kimi-k3` / `glm-5.2`，公测免费）/ 阿里云百炼 / 火山方舟 / 任意 OpenAI 兼容中转站 |

想换模型：点页面右上角【模型】按钮，选供应商、填 Base URL + 模型名 + API Key，点【保存并启用】即可，架构一行不用动。

> 商汤 SenseNova：`model=auto` 会 404，**必须填具体模型 id**（`kimi-k3` / `glm-5.2` / `sensenova-6.8-flash-lite`…）；其中 `kimi-k3` 只接受 `temperature=1`（本项目已按模型名处理，别家仍用 0.3）。

---

## 在 monorepo 中改这个项目

本项目现在是 [`applied-agent-learning`](https://github.com/szdjf/applied-agent-learning) 仓库下的一个子目录（`AI-Study/实践项目/03-每日学习规划agent/`），不再是独立仓库。

- **仓库是"程序"，不是"数据"**：你的 `profile.md`、路线 md、每日计划、Key、数据库都由本目录的 `.gitignore` 排除，不会进仓库
- **提交前先看 `git status`**：确认没把 `plans/`、`data/`、`.env`、`profile.md`、路线 md 带进去
- **提示词与校验逻辑是核心资产**：改动前先读 `开发文档.md` 对应章节，并跑 `pytest`
- **报 bug / 提需求**：到 monorepo 仓库提 issue，注明项目编号 `03`，附复现步骤 + 期望行为 + 实际行为

详细协作约定、什么进/不进仓库、以后想开源的前置条件，见 `需求文档.md` 第 12 节（其中涉及「独立仓库」的表述以本节为准）。

---

## 功能边界（第一版不做）

- 不做用户注册 / 登录——单机运行，一个人一份数据
- 不做网页上勾选规划文档——规划文档在网页上只读，勾选在你自己的编辑器里做
- 不做间隔重复（艾宾浩斯）重型复习系统——先用提示词做轻量复习
- 不做手机 App、不联网部署