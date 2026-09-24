"""ORM 模型：只有 3 张表，都只存索引和元数据。

notes     —— 我的想法（随手记的，存数据库）
settings  —— 键值配置（目前只有 plan_dir）
doc_meta  —— 规划文档的手动方向标签
"""

from datetime import datetime

from app.database import Base
from sqlalchemy import Column, DateTime, Integer, String, Text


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