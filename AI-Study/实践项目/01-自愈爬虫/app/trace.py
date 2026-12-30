"""按 request_id 隔离的 JSONL 执行日志（CLI 运维工具与审计回放共用）。

亮点保留：
  - 每次自愈请求一个独立 request_id，日志按它隔离成单个 JSONL 文件；
  - request_done 时写入 report 摘要（blocked / antibot_diagnosis /
    working_selectors / summary），便于审计“到底完成成什么样”。
"""
import json
from datetime import datetime
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parents[1] / "logs"


class RequestTraceWriter:
    def __init__(self, request_id: str):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.request_id = request_id
        self.path = LOG_DIR / f"{request_id}.jsonl"

    def write(self, event: str, **fields) -> None:
        record = {
            "ts": datetime.now().isoformat(timespec="milliseconds"),
            "request_id": self.request_id,
            "event": event,
            **fields,
        }
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def log_report(self, report) -> None:
        """把报告摘要写入日志：让审计能看清‘最终完成成什么样’。"""
        if report is None:
            self.write("request_done", report=None)
            return
        self.write(
            "request_done",
            report={
                "blocked": report.blocked,
                "fetch_strategy": report.fetch_strategy,
                "antibot_diagnosis": report.antibot_diagnosis,
                "working_selectors": report.working_selectors,
                "summary": report.summary,
                "extracted_data": report.extracted_data,
            },
        )
