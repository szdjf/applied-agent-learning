"""app/agent.py 生产逻辑的自测（不依赖大模型，只测拼装/校验/解析）。

跑法二选一：
    python -m tests.test_agent      # 直接跑，看一串 [ok]
    pytest tests/test_agent.py      # 或走 pytest
从 agent.py 里搬出来，是为了让生产模块只留生产代码（当学习素材时更好读）。
"""

import config
from app.agent import (
    CHAT_SYSTEM,
    CHAT_TASK,
    HARD_CONSTRAINTS,
    REVERSE_PICK_MARK,
    REQ_HEADER,
    REQ_KEYS,
    Candidate,
    Materials,
    _clean_steps,
    _fill_budget,
    _fill_fragments_with_side,
    _llm_payload,
    _plan_hours_after_reserve,
    build_chat_prompt,
    build_observation,
    build_plan_tasks,
    build_prompt,
    collect_materials,
    merge_requirements,
    parse_actions,
    parse_json_reply,
)


def test_selftests():
    # merge_requirements：去重、保最新、按时间正序输出
    req = merge_requirements(["要求B", "要求A", "要求B", "  ", ""])
    assert req == "- 要求A\n- 要求B", req
    print("[ok] merge_requirements 去重 + 正序")

    # 超长时从最旧的开始丢
    long_req = merge_requirements(["新" * 500, "旧" * 500])
    assert "新" in long_req and "旧" not in long_req, long_req
    print("[ok] merge_requirements 截断保最新")

    # 空输入不炸
    assert merge_requirements([]) == ""
    print("[ok] merge_requirements 空输入")

    # 附加要求要真的进提示词，且第 1 步不该有（进度分析不需要）
    mat = Materials(profile="p", docs="d", notes="n", history="h", extra_request="今天只排爬虫")
    for step in (2, 3):
        content = build_prompt(step, mat, 2.0, snapshot="s")[1]["content"]
        assert REQ_HEADER in content and "今天只排爬虫" in content, f"第 {step} 步缺附加要求"
    print("[ok] build_prompt 第 2、3 步带附加要求")

    empty = Materials(profile="p", docs="d", notes="n", history="h")
    for step in (2, 3):
        content = build_prompt(step, empty, 2.0, snapshot="s")[1]["content"]
        assert REQ_HEADER not in content, f"第 {step} 步没要求却出现了附加要求标题"
    print("[ok] 没有附加要求时不出现该段")

    # 对话提示词：素材 + 今日计划 + 历史 + 问题都要在
    msgs = build_chat_prompt(
        mat,
        "# 今日计划\n- [ ] 一条任务",
        [{"role": "user", "content": "上一轮问题"}, {"role": "assistant", "content": "上一轮回答"}],
        "为什么没排逆向？",
    )
    assert msgs[0]["role"] == "system" and msgs[0]["content"].startswith(CHAT_SYSTEM)
    # 材料（今日计划 / 硬约束 / 附加要求）现在进 system 当背景，不再挤在最后那条 user 里
    sys_body = msgs[0]["content"]
    for expect in ("一条任务", HARD_CONSTRAINTS[:20], "今天只排爬虫"):
        assert expect in sys_body, f"system 背景材料缺：{expect}"
    # 历史对话紧跟 system，本轮问题单独成最后一条 user
    assert msgs[1]["content"] == "上一轮问题" and msgs[2]["content"] == "上一轮回答"
    body = msgs[-1]["content"]
    assert "为什么没排逆向？" in body and CHAT_TASK[:20] in body, body
    assert "一条任务" not in body, "材料不该再塞进最后那条 user（否则又会冲淡本轮问题）"
    print("[ok] build_chat_prompt 拼装完整")

    # chat_reply 不依赖网络——这里只验证它认字段别名
    assert REQ_KEYS[0] == "request"
    print("[ok] 字段别名兜底就绪")

    # parse_actions：白名单外的丢掉、缺参数丢掉、数字字符串能认、危险标记正确
    acts = parse_actions(
        {
            "actions": [
                {"type": "note.add", "params": {"content": "记一条"}},
                {"type": "hack.nuke", "params": {}},
                {"type": "note.update", "params": {"id": "3", "content": "改后的内容"}},
                {"type": "note.delete", "params": {}},  # 缺 id → 丢
                {"type": "note.add", "params": {"content": "   "}},  # 空白 → 丢
                {"type": "plan.delete", "params": {"title": "X"}},
                {"type": "plan.toggle", "params": {"title": "X", "checked": "true"}},
                "不是字典",
            ]
        }
    )
    assert [a["type"] for a in acts] == [
        "note.add",
        "note.update",
        "plan.delete",
        "plan.toggle",
    ], acts
    assert acts[1]["params"]["id"] == 3
    assert acts[3]["params"]["checked"] is True
    assert [a["danger"] for a in acts] == [False, False, True, False]
    assert acts[0]["label"].startswith("记一条想法"), acts[0]
    print("[ok] parse_actions 白名单 + 类型转换 + 危险标记")

    # actions 不是列表 / 整个字段缺失，都要安全退成空
    assert parse_actions({}) == [] and parse_actions({"actions": "乱写"}) == []
    print("[ok] parse_actions 异常输入安全退空")

    # reverse.swap：进白名单、name 参数生效、标记危险
    swap = parse_actions({"actions": [{"type": "reverse.swap", "params": {"name": " 拍拍贷 "}}]})
    assert len(swap) == 1 and swap[0]["type"] == "reverse.swap", swap
    assert swap[0]["params"]["name"] == "拍拍贷", swap  # str 参数 strip
    assert swap[0]["danger"] is True, swap  # 删旧每日一题+写台账 → 危险，需确认
    assert parse_actions({"actions": [{"type": "reverse.swap", "params": {}}]}) == []  # 缺 name 丢
    print("[ok] parse_actions reverse.swap 白名单 + strip + 危险标记")

    # build_observation：成功带 detail、失败带原因、待确认单独成行、空输入给提示
    done = [
        {"type": "note.add", "label": "记一条想法：xx", "ok": True},
        {"type": "reverse.swap", "label": "把「拍拍贷」屏蔽…", "ok": True,
         "detail": "已屏蔽「拍拍贷」，把今日一题换成「今日一题·某站｜中等｜滑块｜http://x」（15 分钟）"},
        {"type": "plan.delete", "label": "删掉任务「不存在」", "ok": False, "error": "今天的计划里没有这条"},
    ]
    pend = [{"type": "plan.delete", "label": "删掉任务「Y」"}]
    obs = build_observation(done, pend)
    assert "已执行：记一条想法：xx" in obs, obs
    assert "今日一题换成「今日一题·某站" in obs, obs  # detail 原文回灌
    assert "执行失败：删掉任务「不存在」 → 今天的计划里没有这条" in obs, obs
    assert "待用户确认（你还没执行）：删掉任务「Y」" in obs, obs
    assert "本轮系统没有执行任何动作" in build_observation([], [])  # 空输入提示
    assert len(build_observation([{"label": "长" * 2000, "ok": True}], [])) <= config.AGENT_OBS_MAX_CHARS + 1
    print("[ok] build_observation 成功/失败/待确认/detail/截断")

    # 脏 JSON 兜底：围栏 + 前后加话也要能解析出来。
    # 解析不出来会被当成纯文本回复，用户就在聊天框里看到一整段 JSON——实测发生过。
    dirty = '好的，我来回答：\n```json\n{"reply": "查不了", "actions": []}\n```\n以上。'
    assert parse_json_reply(dirty) == {"reply": "查不了", "actions": []}, parse_json_reply(dirty)
    assert parse_json_reply('```json\n{"reply": "x"}\n```')["reply"] == "x"
    assert parse_json_reply("这不是 JSON") is None
    print("[ok] parse_json_reply 脏输出兜底")

    # _llm_payload：思考型模型关思考 + 提预算；未知模型一个字节都不多带
    p = _llm_payload("deepseek-v4-1-flash-260910", [{"role": "user", "content": "x"}], True)
    assert p["thinking"] == {"type": "disabled"} and p["max_tokens"] == 8192, p
    assert p["response_format"] == {"type": "json_object"}, p
    p = _llm_payload("deepseek-flash", [{"role": "user", "content": "x"}], True)
    assert p["thinking"] == {"type": "disabled"} and p["max_tokens"] == 8192, p
    p = _llm_payload("unknown-model", [{"role": "user", "content": "x"}], False)
    assert "thinking" not in p and "response_format" not in p, p
    assert p["max_tokens"] == config.LLM_MAX_TOKENS, p
    # v1.24：百炼 Qwen3 关思考（enable_thinking:false + 预算 8192），非百炼主机不带该字段
    p = _llm_payload("qwen3.8-27b", [{"role": "user", "content": "x"}], True,
                     "https://dashscope.aliyuncs.com/compatible-mode/v1")
    assert p.get("enable_thinking") is False and p["max_tokens"] == 8192, p
    p = _llm_payload("unknown-model", [{"role": "user", "content": "x"}], True,
                     "https://open.bigmodel.cn/api/paas/v4")
    assert "enable_thinking" not in p, p
    # v1.25：商汤 kimi-k3 → temperature 强制 1、预算 8192、关思考；别家仍是 0.3
    p = _llm_payload("kimi-k3", [{"role": "user", "content": "x"}], True, "https://token.sensenova.cn/v1")
    assert p["temperature"] == 1.0 and p["max_tokens"] == 8192, p
    assert p["thinking"] == {"type": "disabled"}, p
    # v1.26 修正：温度锁只给 kimi-k3；glm-5.2 走商汤仍关思考(主机规则)但温度回到 0.3、预算 8192
    p = _llm_payload("glm-5.2", [{"role": "user", "content": "x"}], True, "https://token.sensenova.cn/v1")
    assert p["thinking"] == {"type": "disabled"} and p["temperature"] == 0.3 and p["max_tokens"] == 8192, p
    p = _llm_payload("glm-5.2", [{"role": "user", "content": "x"}], True, "https://open.bigmodel.cn/api/paas/v4")
    assert "thinking" not in p, p
    p = _llm_payload("unknown-model", [{"role": "user", "content": "x"}], True,
                     "https://open.bigmodel.cn/api/paas/v4")
    assert p["temperature"] == 0.3, p
    print("[ok] _llm_payload 思考型模型关思考/提预算；百炼 Qwen3 关思考；商汤 kimi-k3 temperature=1")

    # build_plan_tasks：落盘 src 用 validate 找回的真行号 doc_line，不是模型猜的（v4.20）
    c = Candidate(
        title="W1D2 · 日志与异常分类", direction="爬虫", minutes=60, task_type="新学",
        reason=None, src="爬虫学习路线.md:36", repeat=1,
    )
    c.doc_line = 76
    pt = build_plan_tasks([c], 2.0)[0]
    assert pt.src == "爬虫学习路线.md:76", pt.src
    c2 = Candidate(
        title="复习：x", direction="逆向", minutes=15, task_type="复习",
        reason=None, src=None, repeat=1,
    )
    assert build_plan_tasks([c2], 2.0)[0].src is None, "复习任务 src 应保持 null"
    print("[ok] build_plan_tasks src 用找回的真行号，复习 null 不受影响")

    # 排程 bug 修复：预留今日一题额度（"2h 只排出 15min 选题"）
    pk = Candidate(title="今日一题·x", direction="逆向", minutes=15, src=None)
    assert abs(_plan_hours_after_reserve(2.0, pk) - (2.0 - 15 / 60)) < 1e-9, _plan_hours_after_reserve(2.0, pk)
    assert _plan_hours_after_reserve(2.0, None) == 2.0
    print("[ok] _plan_hours_after_reserve 预留选题分钟 / 无选题原样")

    # 修复后：2h + 池里 120/90min 大任务 + 15min 选题 → 选题 + 塞得下的任务，不该只剩选题
    pool_bug = [
        Candidate(title="W120", direction="爬虫", minutes=120, src="a.md:1"),
        Candidate(title="W90", direction="爬虫", minutes=90, src="a.md:2"),
    ]
    reserved = int(round(_plan_hours_after_reserve(2.0, pk) * 60))       # 105
    filled = _fill_budget([], reserved, pool_bug, [])                    # 只塞得下 W90
    fixed_tasks = build_plan_tasks([pk] + filled, 2.0)
    fixed_min = sum(t.minutes for t in fixed_tasks)
    assert any(REVERSE_PICK_MARK in t.title for t in fixed_tasks), fixed_tasks
    assert fixed_min >= 90, f"修复后应排出选题+大任务，实际 {[(t.title, t.minutes) for t in fixed_tasks]}"
    # 反向对照：不预留（旧逻辑）→ _fill_budget 塞满 120 大任务 → 注入选题把它挤掉 → 只剩选题
    old_filled = _fill_budget([], 120, pool_bug, [])                     # 塞进 W120
    old_tasks = build_plan_tasks([pk] + old_filled, 2.0)
    assert sum(t.minutes for t in old_tasks) == 15, "旧逻辑应只剩 15min 选题（证明这测试确实抓到了 bug）"
    print("[ok] 排程 bug 修复：2h 排出 %dmin（选题+塞得下的任务），旧逻辑只剩 15min" % fixed_min)

    # 想法带编号：对话场景模型要能看到 id
    mat_ids = collect_materials(config.DEFAULT_PLAN_DIR, ["第一条", "第二条"], [7, 9])
    assert "[id=7] 第一条" in mat_ids.notes and "[id=9] 第二条" in mat_ids.notes, mat_ids.notes
    assert "[id=" not in collect_materials(config.DEFAULT_PLAN_DIR, ["第一条"]).notes
    print("[ok] collect_materials 可选带编号")

    # CHAT_SYSTEM 里必须出现边界声明的关键词（防止以后改文案把边界删了）
    for kw in ("不能联网", "不能看图", "不能运行代码"):
        assert kw in CHAT_SYSTEM, kw
    for kw in ("plan.add", "note.delete", "doc.direction", "setting.plan_dir"):
        assert kw in CHAT_TASK, kw
    print("[ok] CHAT_SYSTEM 边界声明 + CHAT_TASK 动作清单在位")

    # 拆解步骤清洗：去序号/项目符号、压空白、去重、限长限量、垃圾输入安全退空
    assert _clean_steps(["1. 打开 devtools", "- 抓一个包", "• 对比两次请求"]) == [
        "打开 devtools",
        "抓一个包",
        "对比两次请求",
    ], _clean_steps(["1. 打开 devtools", "- 抓一个包", "• 对比两次请求"])
    assert _clean_steps(["① 先备份", "二、再改代码"]) == ["先备份", "再改代码"]
    assert _clean_steps(["同一条", "同一条", "   "]) == ["同一条"]
    assert _clean_steps(["多\n行  也   压成一行"]) == ["多 行 也 压成一行"]
    assert len(_clean_steps([f"步骤{i}" for i in range(20)])) == config.MAX_BREAKDOWN_STEPS
    long_step = _clean_steps(["长" * 100])[0]
    assert len(long_step) == config.MAX_STEP_CHARS + 1 and long_step.endswith("…"), long_step
    assert _clean_steps("不是列表") == [] and _clean_steps([{"a": 1}, None, 3]) == []
    assert _clean_steps(None) == []
    print("[ok] _clean_steps 去序号 + 去重 + 限长限量 + 垃圾输入退空")

    # 碎片时间用后路填充：主线达标后零头拿 AI Agent 补；且守主线占比 ≥ MAIN_RATIO_MIN
    cand = [Candidate(title="爬虫", direction="爬虫", minutes=100, src="a.md:1")]
    sidep = [
        Candidate(title="Agent", direction="AI Agent", minutes=20, src="b.md:1"),
        Candidate(title="数开", direction="数据开发", minutes=30, src="c.md:1"),
    ]
    w = []
    filled = _fill_fragments_with_side(cand, 120, sidep, w)
    assert sum(c.minutes for c in filled) == 120, filled  # 100 主线 + 20 Agent 填满
    assert any(c.direction == "AI Agent" for c in filled), filled
    assert w and "碎片时间填充[AI Agent]" in w[0], w
    # 守占比：主线只 50，塞 60 后路会把主线占比拉到 50/110<50% → 拒绝
    cand2 = [Candidate(title="逆向", direction="逆向", minutes=50, src="a.md:2")]
    sidep2 = [Candidate(title="Agent", direction="AI Agent", minutes=60, src="b.md:2")]
    w2 = []
    filled2 = _fill_fragments_with_side(cand2, 120, sidep2, w2)
    assert len(filled2) == 1 and not w2, filled2
    print("[ok] _fill_fragments_with_side 碎片填后路 + 守主线占比")

    print("\n全部通过")


if __name__ == "__main__":
    test_selftests()
