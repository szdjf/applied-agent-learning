# 01 · 单站点采集规则自愈运维工具

> **定位：绑定一个网站，站点一改版/被反爬就自动触发诊断与规则修复，能修则自动回写，不能修则转人工。**
>
> **专一采集目标**：`https://spa1.scrape.center`（Scrape Center 电影列表，数据在 JSON 接口 `/api/movie/`）。
>
> 服务对象：**采集规则维护者 / 爬虫运维开发者**（命令行运维工具，非终端用户产品）。
>
> 技术栈：`Python 3.12` · `LangGraph` · `OpenAI SDK (GLM-4-Flash + DeepSeek 兜底)` · `Pydantic v2` · `httpx` · `Playwright`
>
> 🚧 **当前状态**：规格（[PRD](./docs/需求文档.md) / [TDD](./docs/技术设计文档.md) v1.1）已定稿；代码正按 M1→M4 迁移，**目前可运行的代码仍是旧版「HTML + CSS 选择器」基线**（`quotes.toscrape.com`），本文中标注 `[M1 待建]` / `[M4 待建]` 的为目标形态。迁移完成后摘除本提示与标注。
>
> 📚 文档导航：需求与验收见 [`docs/需求文档.md`](./docs/需求文档.md)，模块契约与里程碑见 [`docs/技术设计文档.md`](./docs/技术设计文档.md)，定位重构的来龙去脉见 [`docs/定位重构与改造复盘.md`](./docs/定位重构与改造复盘.md)。

---

## 一、专一采集目标（本工具只服务这一个网站）

| 项 | 值 |
|----|----|
| 站点 | `https://spa1.scrape.center` |
| 数据源 | **JSON 接口** `GET /api/movie/`（SPA，数据不在 HTML，在接口里） |
| 返回形态 | `{"count":100,"results":[{"id":1,"name":"霸王别姬","score":9.5,...}]}` |
| 关键字段 | `count` / `results[].name` / `results[].score`（含 `id/alias/cover/categories/published_at/minute/regions`） |

> 为什么选它：① 纯电影数据；② **0 Token 确定性爬虫可直接抓接口**（无需 JS 渲染）；③ 反爬/改版场景清晰，正好交给 Agent 自愈。

---

## 二、能力边界（只做这些，不做别的）

| 维度 | 边界 |
|------|------|
| **作用范围** | **单个网站**：`spa1.scrape.center`，由 `config/selectors.json` 决定 |
| **触发条件** | 网站**改版 / 被反爬**（确定性爬虫按旧规则抓空 / 字段失效 / 接口 403·500） |
| **做什么** | 抓接口 → 调工具**查原因**（反爬 or 改版）→ 能修则**自动修复** → 不能修则 `interrupt()` **转人工** |
| **输出** | 修复方案（新接口/字段路径/UA）+ 诊断结论 + 中文摘要 + 结构化电影数据 |
| **不做什么** | ❌ 不存业务数据（交给下游） ❌ 不做前端 ❌ 不做通用对话 ❌ 不承诺任意任务 |

**一句话边界**：它解决“**站点改版/反爬导致采集规则失效，如何自动诊断并修复**”这一件事。验收标准 G1~G6 见 [`docs/需求文档.md`](./docs/需求文档.md)。

---

## 三、项目结构

```text
01-自愈爬虫/
├── app/
│   ├── agent.py              # LangGraph 状态机：llm_node → tool_node → human_captcha_node
│   │                         #   双模型退避兜底、Pydantic 出口验货、interrupt 人工接管
│   ├── extract.py            # [M1 待建] JSON 字段路径解析（点号分段 + * 数组展开）与统一判空
│   ├── runner.py             # 【主线】CLI 运维闭环：确定性采集 → 触发自愈 → 审批回写 → 验收
│   ├── trace.py              # 按 request_id 隔离的 JSONL 执行日志（自愈过程可审计回放）
│   └── tools/
│       └── scraper.py        # 工具集：fetch_http / render_browser / detect_antibot / test_selectors
│                             #   + [M4 待建] sniff_api_requests（Playwright 自动抓包嗅探 XHR/JSON 接口）
├── config/
│   └── selectors.json        # 【单站点规则】API 模式配置（被自愈 Agent 修复回写）
├── docs/
│   ├── 需求文档.md            # PRD（v1.1 已定稿：M1~M3 基础闭环 + M4 嗅探与加密改版降级保活）
│   ├── 技术设计文档.md        # TDD（v1.1 已定稿：模块契约与 M1→M4 实施里程碑）
│   └── 定位重构与改造复盘.md  # 为什么砍掉 server.py、为什么收敛成单站点运维工具
├── logs/                     # 每次自愈一个 request_id.jsonl（过程审计）
├── .env / .env.example       # 密钥：GLM 主力 + DeepSeek 兜底
├── requirements.txt
└── README.md
```

---

## 四、核心：四步自愈闭环（含 API 接口采集）

```mermaid
flowchart TD
    A["① 0 Token 确定性采集<br/>GET /api/movie/ → JSON → 按字段路径校验"] --> B{"字段全非空?"}
    B -- "是（日常）" --> C["✅ 直接成功（0 Token）"]
    B -- "否（改版/被反爬/字段缺失）" --> D["② 唤醒 AI 自愈 Agent 查原因"]
    D --> E{"blocked=true?"}
    E -- "否（接口改版/字段漂移）" --> F["③ 试新字段路径/接口<br/>test_selectors 验证 → 自动修复方案"]
    F --> G["④ 人工审批 Diff<br/>备份 .bak → 回写 selectors.json → 重跑验收"]
    E -- "是（403/500/反爬）" --> H["interrupt() 冻结 → 联系人工处理<br/>拒绝改配置"]
```

**为什么省 Token**：日常 99% 请求走第 ① 步（零 Token）；只有改版/被拦才唤醒 LLM（第 ② 步之后）。

---

## 五、`config/selectors.json` 配置说明（API 模式）

```json
{
  "url": "https://spa1.scrape.center",
  "source": "api",
  "api_path": "/api/movie/",
  "fetch_strategy": "http",
  "fields": {
    "count": "count",
    "name": "results.*.name",
    "score": "results.*.score"
  }
}
```

| 字段 | 含义 |
|------|------|
| `source` | `"api"`：数据源是 JSON 接口（区别于抓 HTML+CSS） |
| `api_path` | 接口路径，确定性爬虫请求 `url + api_path` |
| `fetch_strategy` | `"http"`（默认 `httpx` 毫秒级直连）/ `"playwright"`（浏览器渲染兜底）/ `"playwright_sniff"`（M4：接口新增动态加密参数时自动降级浏览器嗅探保活）/ `"blocked"`（被反爬拦截，转人工） |
| `fields` | 字段路径（点号路径，`*` 表示数组遍历），任一为空即判定“改版/失效” |

> 自愈 Agent 修复时回写 `fields`（换字段路径）或 `api_path`（换接口）/ `fetch_strategy`（换抓取方式）。

---

## 六、快速运行

```powershell
cd AI-Study/实践项目/01-自愈爬虫
pip install -r requirements.txt
playwright install chromium

# 运行「确定性采集 + AI 自愈 + 人工审批」闭环
python -m app.runner
```

---

## 七、技术亮点（写简历可放心用）

1. **LangGraph 状态机 + `interrupt()` 人工接管（Human-in-the-loop）**
   反爬拦截时冻结图 → 外层 `while "__interrupt__" in result` 取信息 → `Command(resume=)` 恢复，实现“机器自愈 + 人工兜底”双保险。

2. **0 Token 确定性爬虫 + AI 自愈混合架构**
   日常零 Token 直取 JSON 接口，仅抓空/被拦才唤醒 LLM，成本与延迟双优化。

3. **双模型降级容错**
   主力 GLM-4-Flash 3 次指数退避重试，超时/5xx 自动切 DeepSeek；连续 2 次出口验货失败自动升级强模型。

4. **Pydantic 结构化输出强制校验 + 自愈重试**
   `ScrapeDiagnosisReport.model_validate_json` 验货，失败塞回修正消息重试，保证下游契约合法。

5. **安全与健壮性加固**
   SSRF 拦截内网地址、页面缓存上限 50 页 / 单页 2MB 防 OOM、工具安检门兜住一切异常。

6. **按 request_id 隔离的 JSONL 执行日志**
   每次自愈一个独立 `request_id`，`request_done` 写入报告摘要，可审计“到底完成成什么样”。

7. **[M4 拓展] SPA 接口自动抓包嗅探 + 动态加密参数降级保活（`spa1 → spa2`）**
   旧接口 404 或上线前端 JS 动态签名（`?token=...` 裸连 401）时，`sniff_api_requests` 自动监听 XHR/Fetch 截获真实 JSON，区分「纯路径改版」与「新增动态签名」，自动降级 `playwright_sniff` 保活采集并输出逆向跟进提示。

---

## 八、完整数据流与模块契约

一次真实自愈的逐步数据流（函数调用、interrupt 冻结/恢复、审批回写）见 [`docs/技术设计文档.md`](./docs/技术设计文档.md) §3~§4，本文不再重复，避免与代码重构后漂移。

---

## 九、日志审计

- 每次自愈一个独立 `request_id`（`logs/self-heal-<hex>.jsonl`）
- 事件：`request_start` → `human_interrupt` / `human_resume`（若人工接管）→ `request_done`（含报告摘要）
- 用途：审计“这次自愈到底完成了什么 / 为什么失败”
