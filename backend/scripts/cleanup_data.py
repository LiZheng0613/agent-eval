"""手动执行数据清理（调用链瘦身 / 执行记录删除 / 历史任务删除）。

用法（在 backend 目录下）：

    python scripts/cleanup_data.py --preview
    python scripts/cleanup_data.py --dry-run
    python scripts/cleanup_data.py --category trace
    python scripts/cleanup_data.py --category execution --category task

默认读取 ``TRACE_RETENTION_DAYS`` / ``EXECUTION_RETENTION_DAYS`` /
``TASK_RETENTION_DAYS``；``--dry-run`` 只统计不写库。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from billing_qa.core.logging import setup_logging  # noqa: E402
from billing_qa.db.session import dispose_engine  # noqa: E402
from billing_qa.services.maintenance.cleanup import CleanupService  # noqa: E402


async def _main() -> int:
    parser = argparse.ArgumentParser(description="数据清理：调用链 / 执行记录 / 历史任务")
    parser.add_argument("--preview", action="store_true", help="只输出待清理数量")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=None,
        help="执行清理流程但不写库；不传时使用 CLEANUP_DRY_RUN",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="强制执行真实清理，覆盖 CLEANUP_DRY_RUN=true",
    )
    parser.add_argument(
        "--category",
        action="append",
        choices=["trace", "execution", "task"],
        help="只处理指定类别，可重复",
    )
    parser.add_argument("--operator", default="cli", help="操作人，写入 maintenance_run")
    args = parser.parse_args()

    setup_logging()
    service = CleanupService()
    if args.preview:
        print(json.dumps((await service.preview()).to_dict(), ensure_ascii=False, default=str))
    else:
        dry_run = False if args.execute else (True if args.dry_run else None)
        result = await service.run(
            dry_run=dry_run,
            categories=args.category,
            operator=args.operator,
            trigger="CLI",
        )
        print(json.dumps(result.to_dict(), ensure_ascii=False, default=str))
    await dispose_engine()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
