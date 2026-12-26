# W3 · LangGraph 状态机、条件分叉与人工断点实战笔记

> 同步镜像自本地 Obsidian 库：`Agent开发/02-W3-LangGraph状态机与分叉断点实战.md`
> 对应实战代码：`实践项目/w3_01_langgraph_agent.py`（已完成） / `w3_02_hitl_agent.py`（下次实操）

核心要点速览：
1. **底层引擎 25 行伪代码**：节点彼此不直接调用，引擎循环执行 `patch = node_fn(state)` → 按 `Reducer`（如 `operator.add`）合并更新 `state` → 保存 `checkpoint` → 查固定边 / 调条件边交警函数路由下一站。
2. **开闭原则加分叉**：`llm_node` 与 `tool_node` 一行不改；通过 `add_node("human_captcha_node", ...)` + 将 `tool_node` 出口由 `add_edge` 改为 `add_conditional_edges("tool_node", route_after_tool, ...)` 实现反爬拦截分流。
3. **Human-in-the-Loop 三件套**：
   - `compile(checkpointer=MemorySaver())`（存现场，缺它必报错）；
   - 节点内 `decision = interrupt({...})`（原地冻结暂停；注意 `interrupt` 之前不放副作用代码）；
   - 外层带同一 `config = {"configurable": {"thread_id": "..."}}` 调用 `app.invoke(Command(resume=user_input), config=config)` 原地复活。
