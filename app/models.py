"""ORM 模型：只有 5 张表，都只存索引和元数据。

notes         —— 我的想法（随手记的，存数据库）
settings      —— 键值配置（目前只有 plan_dir）
doc_meta      —— 规划文档的手动方向标签
chat_sessions —— 和 Agent 的对话「会话」（一条会话 = 一个话题）
chat_messages —— 会话里的消息
"""

from datetime import datetime

from app.database import Base
from sqlalchemy import Column, DateTime, Float, Integer, String, Text


class Note(Base):
    """我的想法：一段自由文本。"""

    __tablename__ = "notes"

    id = Column(Integer, primary_key=True)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now)  # 本机时间，列表按它倒序


class Setting(Base):
    """键值配置表。value 一律存字符串，读取时再转换。"""

    __tablename__ = "settings"

    key = Column(String, primary_key=True)
    value = Column(String)


class DocMeta(Base):
    """规划文档的手动方向标签。

    file_path 只存**文件名**（不含目录），目录存在 settings.plan_dir 里。
    方向标签优先取本表；没有记录时才由文件名推断。
    """

    __tablename__ = "doc_meta"

    file_path = Column(String, primary_key=True)
    direction = Column(String)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class ChatSession(Base):
    """一条对话会话 = 一个话题。

    会话属于哪一天由 day 记着（YYYY-MM-DD），但那只是**创建当天的标签**，
    不是筛选条件：会话列表是全局的一份，跟当前在看哪一天无关。
    这样"昨天的讨论被当成今天的上下文"就不会再发生——上下文范围是
    一条会话，由用户自己选，切到哪条就是哪条。

    title 默认「新对话」，用户发出第一句后用那句的前若干字自动补上，
    也可以手动重命名（见 config.CHAT_TITLE_CHARS）。
    """

    __tablename__ = "chat_sessions"

    id = Column(Integer, primary_key=True)
    title = Column(String(60), nullable=False, default="新对话")
    day = Column(String(10), index=True, nullable=False)  # 创建当天 YYYY-MM-DD
    created_at = Column(DateTime, default=datetime.now)
    # updated_at 用来把最近聊过的会话排到列表最前；发消息时显式顶一下
    updated_at = Column(DateTime, default=datetime.now)


class ChatMessage(Base):
    """会话里的一条消息。

    role 取 "user" / "assistant"。
    request 是本轮结论里那句"调整要求"——只有 assistant 行可能有。
    单独存一列是为了重排时直接 filter 取用，不用回头解析对话正文。
    day 是**消息落库当天的日期**（会话可以跨天接着聊）。
    """

    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, index=True, nullable=True)  # 所属会话
    day = Column(String(10), index=True, nullable=False)  # YYYY-MM-DD
    role = Column(String(10), nullable=False)  # user / assistant
    content = Column(Text, nullable=False)  # 给用户看的正文
    request = Column(Text, nullable=True)  # 本轮的调整要求，可为空
    created_at = Column(DateTime, default=datetime.now)


class LLMUsage(Base):
    """一次大模型调用的 token 用量（需求 F49：顶栏"今日消耗"的真源）。

    为什么自己记：平台只报"还剩多少钱"和总额账，既不给"今天用了多少 token"，
    也不给"还能用多少 token"。usage 是每次 chat/completions 响应里带的 usage 块
    （OpenAI 兼容协议都有），这是唯一能拿到**本次消耗**的地方。

    day 单独存一列（而不是从 created_at 反推）：跨零点调用时 created_at 落在第二天，
    但"这次调用是为哪天的计划干的"要看发起时的那天——口径不同统计就会错。
    统计一律按 day 走，created_at 只用来排明细。
    """

    __tablename__ = "llm_usage"

    id = Column(Integer, primary_key=True)
    day = Column(String(10), index=True, nullable=False)  # YYYY-MM-DD
    provider = Column(String(20), nullable=False, default="")  # bailian / ark / sensenova / local / custom，认不出留空
    model = Column(String(80), nullable=False)
    scene = Column(String(20), nullable=False, default="其他")  # 生成计划 / 对话 / 拆解 / 测试
    prompt_tokens = Column(Integer, default=0)
    completion_tokens = Column(Integer, default=0)
    total_tokens = Column(Integer, default=0)
    cost = Column(Float, default=0.0)  # 按 config.token_price 折算的元数（估算）
    created_at = Column(DateTime, default=datetime.now)
