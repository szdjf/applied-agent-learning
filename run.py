"""启动入口：建目录 → 启动自检 → 起 uvicorn。

业务逻辑不写在这里。
"""

import sys
from pathlib import Path

# 保证 `python run.py` 时能 import 到同目录的 config 和 app 包
BASE_DIR = Path(__file__).parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config  # noqa: E402
import uvicorn  # noqa: E402

HOST = "127.0.0.1"
PORT = 8000


def _effective_plan_dir() -> Path:
    """取当前生效的规划文档目录：数据库里存过就用它，否则用默认目录。

    输入：无。输出：Path。
    失败时：数据库读不出来就退回 config.DEFAULT_PLAN_DIR。
    """
    try:
        from app.database import SessionLocal, init_db
        from app.models import Setting

        init_db()
        db = SessionLocal()
        try:
            row = db.get(Setting, config.DB_KEY_PLAN_DIR)
            value = (row.value or "").strip() if row else ""
        finally:
            db.close()
        return Path(value) if value else config.DEFAULT_PLAN_DIR
    except Exception:
        return config.DEFAULT_PLAN_DIR


def self_check() -> list[str]:
    """启动自检：缺什么就返回一条中文警告，不阻断启动。

    输入：无。输出：警告文案列表（空列表 = 一切正常）。
    """
    warnings: list[str] = []

    # 1. .env / API Key（没配也能跑，模型配置页 /providers 里随时能补）
    if not config.ENV_FILE.exists():
        warnings.append(
            "未找到 .env —— 可复制 .env.example 为 .env 填 Key，"
            "或启动后在模型配置页 /providers 里填"
        )
    elif not any(config.env_api_key(p) for p in config.LLM_PRESETS):
        warnings.append(
            "环境变量里没有任何模型的 API Key —— 若也没在 /providers 配置页里填过，生成计划会调用大模型失败"
        )

    # 2. profile.md
    if not config.PROFILE_FILE.exists():
        warnings.append(
            "未找到 profile.md —— 请从 profile.example.md 复制一份并改成自己的设置（规划质量会下降）"
        )

    # 3. 规划文档目录
    plan_dir = _effective_plan_dir()
    if not plan_dir.exists():
        warnings.append(f"规划文档目录不存在：{plan_dir} —— 请到「学习素材」页设置正确的目录")
    elif not list(plan_dir.glob("*.md")):
        warnings.append(f"规划文档目录里没有 .md 文件：{plan_dir} —— 请把你的路线 md 放进去")

    return warnings


def main() -> None:
    """建目录 → 自检 → 起服务。"""
    config.PLANS_DIR.mkdir(parents=True, exist_ok=True)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)

    warnings = self_check()
    if warnings:
        print("\n" + "=" * 64)
        print("[启动自检] 发现以下问题（不阻断启动，但相关功能会失效）：")
        for w in warnings:
            print(f"  - {w}")
        print("=" * 64)

    print(f"\n每日学习规划系统  ->  http://{HOST}:{PORT}")
    print(f"接口文档 /docs    ->  http://{HOST}:{PORT}/docs\n")

    uvicorn.run("app.main:app", host=HOST, port=PORT)


if __name__ == "__main__":
    main()