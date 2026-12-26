# AI-Study Workspace Rules

本工作区遵循 [ai-learning-mentor](.agents/skills/ai-learning-mentor/SKILL.md) 教学与任务管理规范：

1. 每次进入学习会话，先激活并遵循 `ai-learning-mentor` skill，通过 `python Dashboard/服务/data_store.py` 读取和更新 `状态数据/` 下的 JSON 文件。
2. 禁止手动直接修改 `状态数据/*.json`（所有写入必须经由 `Dashboard/服务/data_store.py` 进行结构校验与原子写入）。
3. 状态机流转：`not_onboarded -> planning -> ready -> in_session -> awaiting_exercise -> grading -> day_closed`（及 `paused / cycle_completed`）。
4. 每次正式会话结束前，确保完成校验：`system-state.json` 与 `roadmap.json` 一致、`每日记录/` 已落盘、`错题本/` 已按主题归档、`dashboard-data.json` 已刷新。
