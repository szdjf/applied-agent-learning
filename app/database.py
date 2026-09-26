"""数据库连接：engine / SessionLocal / Base。

SQLite + SQLAlchemy。表只存索引和元数据，正文一律在 md 文件里。
"""

from datetime import datetime

import config
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

# 确保 data/ 存在，否则 SQLite 连不上
config.DATA_DIR.mkdir(parents=True, exist_ok=True)

# check_same_thread=False：FastAPI 的请求可能跑在不同线程里
engine = create_engine(
    f"sqlite:///{config.DB_FILE}",
    connect_args={"check_same_thread": False},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


def get_db():
    """FastAPI 依赖：每个请求拿一个 session，用完自动关。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """建表（幂等，已存在就跳过）+ 一次性的老库迁移。启动时调一次即可。"""
    from app import models  # noqa: F401  导入是为了让模型注册到 Base

    Base.metadata.create_all(engine)
    _migrate_chat_sessions()


def _migrate_chat_sessions() -> None:
    """把"按天存"的老对话升级成"按会话存"。

    为什么必须手写：create_all 只建**不存在的表**，不会给已存在的表加列，
    所以老库里的 chat_messages 永远不会有 session_id。这里用 PRAGMA 看一眼，
    缺了就 ALTER TABLE 补上。

    补完列以后，把还没归属会话的老消息**按天各归成一条会话**（正好对应升级前
    "一天一条线程"的语义），标题取那天第一条提问的前几个字。

    幂等：第二次启动已经没有 session_id 为 NULL 的消息，整个函数什么也不做。
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")  # 与 SQLAlchemy 存 DateTime 的格式一致
    with engine.begin() as conn:
        cols = [row[1] for row in conn.exec_driver_sql("PRAGMA table_info(chat_messages)")]
        if "session_id" not in cols:
            conn.exec_driver_sql("ALTER TABLE chat_messages ADD COLUMN session_id INTEGER")

        days = conn.exec_driver_sql(
            "SELECT DISTINCT day FROM chat_messages WHERE session_id IS NULL ORDER BY day"
        ).fetchall()
        for (day,) in days:
            first = conn.exec_driver_sql(
                "SELECT content FROM chat_messages WHERE day = ? AND role = 'user' "
                "ORDER BY id LIMIT 1",
                (day,),
            ).fetchone()
            cursor = conn.exec_driver_sql(
                "INSERT INTO chat_sessions (title, day, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (config.chat_title(first[0] if first else ""), day, now, now),
            )
            conn.exec_driver_sql(
                "UPDATE chat_messages SET session_id = ? WHERE day = ? AND session_id IS NULL",
                (cursor.lastrowid, day),
            )