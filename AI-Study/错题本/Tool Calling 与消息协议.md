# 错题本：Tool Calling 与消息协议

> 按知识主题归档；同一错误复现时追加次数与证据；已掌握标 `mastered` 不删除。

---

## 错题 1：JSON Schema 可选参数误放入 `required` 且类型/键名不规范
- **关联任务**：`t1-1`
- **题目**：给 `fetch_url` 增加一个可选的整数参数 `timeout`（默认 10 秒），在 `parameters` 里怎么写 `properties` 和 `required`？
- **用户答案**：`{"url":{...}, "time_out": {"type": "数字类型"}}, "require":["url", "time_out"]`
- **错误类型**：概念混淆 + 粗心
- **正确理解**：
  1. 可选参数**不能**放进 `required`，`required` 里只留 `["url"]`；
  2. JSON Schema 整数类型标准写法是 `"integer"`（不能写中文）；
  3. 键名是 `"required"`（带 `d`）。
- **导师解释**：放进 `required` 会强迫模型每次必传；实际工程里用 Pydantic `BaseModel` + `model_json_schema()` 自动生成可彻底根治手写拼错。
- **复现次数**：1
- **首次日期**：2026-12-03
- **最近复习日期**：2026-12-04
- **掌握状态**：`mastered`（在 `w1_02` 和 `w1_03` 中已通过 Pydantic 熟练实践）

---

## 错题 2：多轮 Tool Calling 漏追加 `assistant` 消息且 `role` 误写为复数 `"tools"`
- **关联任务**：`t1-1`
- **题目**：在 `w1_01_protocol.py` 中测试错误 `tool_call_id` 触发协议校验报错。
- **用户答案**：未将第一轮 `assistant_msg.model_dump(exclude_none=True)` 追加进 `messages`，且将工具返回消息写成了 `{"role": "tools", ...}`。
- **错误类型**：流程遗漏 + 粗心
- **正确理解**：必须严格保持 `user → assistant(tool_calls) → tool(tool_call_id)` 的成对顺序，且角色名固定为单数 `"tool"`。
- **导师解释**：历史里如果没有 `assistant(tool_calls)`，服务端根本不会校验后面的 `tool_call_id`；`t1-3` 手搓 `while` 循环时这是必须写死在循环体里的第一步。
- **复现次数**：2
- **复现证据（2026-12-16 复习，间隔 9 天）**：问"漏了 assistant 消息官方接口会怎样"，答"忘了"。
- **首次日期**：2026-12-03
- **最近复习日期**：2026-12-18
- **掌握状态**：`mastered`（2026-12-18 在 LangGraph Reducer 题目中独立推导出漏 `operator.add` 覆盖 `assistant` 会导致协议链断裂）

---

## 错题 3：并行调用 N 个工具时，误以为工具结果会合并成 1 条 `tool` 消息
- **关联任务**：`t1-3`（W1 验收）
- **题目**：Step 2 模型一次发出了 4 个 `tool_calls`，执行完后 `messages` 增加了几条消息？
- **用户答案**：认为 `assistant` 算 1 条（正确），但 4 次工具调用的结果会"合成 1 条"放进 `messages`。
- **错误类型**：概念混淆（消息粒度 `1 对 N` 关系）
- **正确理解**：`assistant` 确实只加 **1 条**（内含长度为 4 的 `tool_calls` 列表），但 `for tc in msg.tool_calls:` 循环内执行了 4 次 `messages.append({"role": "tool", "tool_call_id": tc.id, ...})`，因此会追加 **4 条独立的 `tool` 消息**（共 `+5` 条，一对多 `1:N` 关系）。
- **导师解释**：每条 `role: "tool"` 消息只有一个 `tool_call_id` 字符串字段，无法把 4 个不同 ID 的回执塞进同一条消息里。
- **复现次数**：1
- **首次日期**：2026-12-06
- **最近复习日期**：2026-12-06
- **掌握状态**：`reviewing`


---

## 错题 4：把 `tools` 参数当成了 `messages` 里的一条消息
- **关联任务**：`t1-1` / `t1-3`（2026-12-16 复习发现）
- **题目**：模型在同一轮调了 3 个工具，`messages` 会增加几条？
- **用户答案**：5 条——"三个工具全给模型是一条，模型返回调用是一条，三个工具结果是三条"。
- **错误类型**：概念混淆
- **正确理解**：`tools`（工具说明书）是 `create()` 的**独立参数**，和 `messages` 平级，从来不进 `messages` 列表。所以增加的是 1 条 `assistant` + 3 条 `tool` = **4 条**。
- **导师解释**：`create(model=..., messages=..., tools=...)` 三个参数是并列的，每次请求都把 `tools` 单独带上。
- **进步记录**：原错题 3（把多个工具结果合并成 1 条）这次答对了，3 条独立 tool 消息已掌握。
- **复现次数**：1
- **首次日期**：2026-12-16
- **最近复习日期**：2026-12-16
- **掌握状态**：`reviewing`
