"""数据库连接：engine / SessionLocal / Base。

SQLite + SQLAlchemy。表只存索引和元数据，正文一律在 md 文件里。
"""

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
    """建表（幂等，已存在就跳过）。启动时调一次即可。"""
    from app import models  # noqa: F401  导入是为了让模型注册到 Base

    Base.metadata.create_all(engine)