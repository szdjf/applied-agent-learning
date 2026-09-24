"""全局配置。

所有可调参数集中在这里，业务代码里不允许出现散落的魔法数字。
API Key 一律从环境变量读（os.getenv），绝不写进 .py 文件。
"""

import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

# ---------------------------------------------------------------- 基础路径

BASE_DIR = Path(__file__).parent

# 读 .env；文件不存在也不报错，只是 Key 为空（启动时 run.py 会给警告）
load_dotenv(BASE_DIR / ".env")


# ---------------------------------------------------------------- 大模型

GLM_API_KEY = (os.getenv("GLM_API_KEY") or "").strip()  # 空 → 启动时警告
ZHIPU_BASE_URL = os.getenv("ZHIPU_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
GLM_MODEL = os.getenv("GLM_MODEL", "glm-4-flash")  # 换模型只改这里，架构不动


# ---------------------------------------------------------------- 路径

PROFILE_FILE = BASE_DIR / "profile.md"  # Agent 全局设置（提示词第 1 段）
PLANS_DIR = BASE_DIR / "plans"  # 每日计划 md 文件
DATA_DIR = BASE_DIR / "data"  # SQLite 存放目录
DB_FILE = DATA_DIR / "study.db"
DEFAULT_PLAN_DIR = BASE_DIR / "学习路线和规划文件"  # 规划文档默认目录
STATIC_DIR = BASE_DIR / "app" / "static"  # 页面文件
ENV_FILE = BASE_DIR / ".env"


# ---------------------------------------------------------------- 默认可用时长（需求 F16）

DEFAULT_HOURS_WEEKDAY = 2.0  # 周一 ~ 周五
DEFAULT_HOURS_WEEKEND = 4.0  # 周六、周日


def suggest_hours(d: date | None = None) -> float:
    """按星期几返回建议可用时长：周一~周五 2h，周六日 4h。

    输入：日期（默认今天）。
    输出：小时数（float）。
    失败时：不会失败——日期取不到就用今天。
    """
    d = d or date.today()
    return DEFAULT_HOURS_WEEKEND if d.weekday() >= 5 else DEFAULT_HOURS_WEEKDAY


# ---------------------------------------------------------------- 规划规则

MAIN_DIRECTIONS = ["爬虫", "逆向"]  # 主线方向（可扩展）
SIDE_DIRECTIONS = ["网安渗透", "AI Agent"]  # 后路方向
ALL_DIRECTIONS = MAIN_DIRECTIONS + SIDE_DIRECTIONS

MAIN_RATIO_MIN = 0.50  # 主线时长占比下限（需求 7.4 第 1 条）
MAX_TASKS_PER_DAY = 6  # 单日任务条数上限
MAX_TASK_MINUTES = 120  # 单条任务时长上限
REVIEW_MINUTES = (15, 20)  # 复习任务时长区间
FILL_GAP_MINUTES = 15  # 剩余额度超过这个数就继续补任务（需求 7.4 第 12 条）

# 仅用于提示词文案；代码不做周配额校验（见 ENABLE_WEEKLY_QUOTA_CHECK）
WEEKLY_QUOTA = {
    "爬虫": 360,
    "逆向": 300,
    "AI Agent": 150,
    "网安渗透": 150,
    "复习": 120,
}
# 第一版关闭：周配额只靠提示词引导，代码只硬校验「单日主线 ≥50%」
ENABLE_WEEKLY_QUOTA_CHECK = False

# 方向标签由文件名推断时用的关键词（doc_meta 里没记录时才用）
DIRECTION_KEYWORDS = [
    ("爬虫", ("爬虫",)),
    ("逆向", ("逆向",)),
    ("网安渗透", ("网安", "渗透")),
    ("AI Agent", ("AI_Agent", "AI Agent", "Agent")),
]
DEFAULT_DIRECTION = "未分类"


# ---------------------------------------------------------------- 性能与可靠性

MAX_INPUT_CHARS = 30000  # 素材截断阈值（需求 F17）
KEEP_RECENT_NOTES = 30  # 截断时保留的想法条数
HISTORY_DAYS = 7  # 送进提示词的历史计划天数
LLM_TIMEOUT = 60  # 单步大模型超时（秒）
LLM_RETRY = 1  # JSON 解析失败重试次数
JOB_KEEP_SECONDS = 3600  # 内存 job 保留时长，超时清理


# ---------------------------------------------------------------- 数据库

DB_KEY_PLAN_DIR = "plan_dir"  # settings 表里目前唯一的键