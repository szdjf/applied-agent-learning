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

# Key 的来路有两条：① .env 里的环境变量（os.getenv）；② 页面右上角【模型】里填，存本地
# data/study.db（该目录已被 .gitignore 排除）。无论哪条，都不许把 Key 字面量写进 .py 文件。
GLM_API_KEY = (os.getenv("GLM_API_KEY") or "").strip()  # 空 → 启动时警告
DEEPSEEK_API_KEY = (os.getenv("DEEPSEEK_API_KEY") or "").strip()

# 内置模型预设（页面右上角【模型】按钮里能选这三家）。
# 三家都走 OpenAI 兼容协议（POST {base_url}/chat/completions），所以"换模型"换的就是
# 三样东西：接口地址、模型名、Key。这里只是**出厂默认值**，页面上保存过的会盖掉它。
#   env_key —— 页面上没填过 Key 时去哪个环境变量里找（保住"只配 .env 也能用"的老用法；
#              中转站不给环境变量，一律页面上填）。
LLM_PRESETS = {
    "glm": {
        "label": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        # 用 -flash 后缀这个免费档，别写 "glm-4"（那是收费的，免费账号会直接 429 余额不足）。
        # 一个后缀之差就是"能跑"和"要充值"的区别，实测过的坑，写在这儿免得再踩。
        "model": "glm-4-flash",
        "env_key": "GLM_API_KEY",
    },
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",  # 即 DeepSeek-V4.1-Flash
        "env_key": "DEEPSEEK_API_KEY",
    },
    "custom": {
        "label": "自定义（中转站）",
        "base_url": "",
        "model": "",
        "env_key": "",
    },
}
DEFAULT_LLM_PROVIDER = "glm"  # 一次都没配过时，用哪一家


def env_api_key(provider: str) -> str:
    """某个供应商在环境变量里的 Key（页面上没填过时的回退）。

    输入：供应商代号（LLM_PRESETS 的键）。
    输出：Key 字符串；该供应商不读环境变量、或没设过 → 空串。
    """
    name = LLM_PRESETS.get(provider, {}).get("env_key") or ""
    return (os.getenv(name) or "").strip() if name else ""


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
REVIEW_GAP_DAYS = 3  # 距上次完成隔了几天才算"该复习"（需求 7.4 第 9 条）
FILL_GAP_MINUTES = 15  # 剩余额度超过这个数就继续补任务（需求 7.4 第 12 条）
MAX_BREAKDOWN_STEPS = 5  # 一条任务最多拆几步（点标题展开的那种小步骤）
MAX_STEP_CHARS = 40  # 单条拆解步骤的字数上限，超了截断加省略号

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
MAX_FUTURE_DAYS = 7  # 最多允许提前几天生成计划（今天是 0，即最远能排到 今天+7 天）
LLM_TIMEOUT = 60  # 单步大模型超时（秒）
LLM_RETRY = 1  # JSON 解析失败重试次数
JOB_KEEP_SECONDS = 3600  # 内存 job 保留时长，超时清理


# ---------------------------------------------------------------- 对话协商

CHAT_HISTORY_TURNS = 8  # 回传给模型的历史对话轮数
CHAT_REQUESTS_LIMIT = 5  # 重排时最多采纳最近几条调整要求
MAX_EXTRA_REQUEST_CHARS = 800  # 附加要求截断长度（太长会把硬约束淹掉）
CHAT_MESSAGE_KEEP = 200  # 单个会话的消息条数上限，超出裁掉最旧的
CHAT_TITLE_CHARS = 20  # 会话标题取首句的前几个字
CHAT_DEFAULT_TITLE = "新对话"  # 还没说过话时的占位标题


def chat_title(text: str) -> str:
    """把一句提问压成会话标题：换行/多空格合成单空格，再截断。

    输入：用户的第一句提问（或老库迁移时取到的首条 user 消息）。
    输出：标题字符串；取不到内容时给占位标题。
    """
    one_line = " ".join((text or "").split())
    return one_line[:CHAT_TITLE_CHARS] or CHAT_DEFAULT_TITLE


# ---------------------------------------------------------------- 数据库

DB_KEY_PLAN_DIR = "plan_dir"  # 规划文档目录
DB_KEY_LLM = "llm_config"  # 换模型按钮存的那段 JSON（选中的家 + 各家地址/模型名/Key）