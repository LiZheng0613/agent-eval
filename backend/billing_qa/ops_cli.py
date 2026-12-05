"""运维 CLI：供零停机发布脚本在 API 容器内调用。

用法：

    python -m billing_qa.ops_cli list
    python -m billing_qa.ops_cli drain-old --keep-version v1.3.0
    python -m billing_qa.ops_cli drain --worker-id worker-qa-1

只操作 Redis Worker 注册表（写 DRAINING），不直接触碰在途用例。
"""

from __future__ import annotations

import argparse
import asyncio

from billing_qa.core.config import settings
from billing_qa.core.control_store import control_store


def _worker_id_matches(worker_id: str, wanted: str) -> bool:
    """基础名/实例前缀匹配（ARCH-005 Fix-2）。

    Worker 实例 ID 形如 ``bqb-worker-qa-1#a1b2c3``；运维传入基础名
    ``bqb-worker-qa-1`` 或完整实例 ID 都应命中，支持同基础名多实例排空。
    """
    return worker_id == wanted or worker_id.startswith(f"{wanted}#")


async def _run(args: argparse.Namespace) -> int:
    await control_store.connect()
    try:
        if args.command == "list":
            for worker in await control_store.list_workers():
                print(
                    "\t".join(
                        [
                            str(worker.get("worker_id") or ""),
                            str(worker.get("status") or ""),
                            str(worker.get("stage") or ""),
                            str(worker.get("version") or ""),
                            str(worker.get("in_flight") or 0),
                        ]
                    )
                )
            return 0
        if args.command == "drain":
            drained_one = False
            for worker in await control_store.list_workers():
                worker_id = str(worker.get("worker_id") or "")
                if not worker_id or not _worker_id_matches(worker_id, args.worker_id):
                    continue
                await control_store.set_worker_status(
                    worker_id, "DRAINING", settings.worker_heartbeat_ttl_seconds
                )
                print(f"draining {worker_id}")
                drained_one = True
            if not drained_one:
                print(f"no online worker matches {args.worker_id}")
            return 0
        drained: list[str] = []
        keep_ids = {
            str(item).strip()
            for item in (getattr(args, "keep_worker_id", None) or [])
            if str(item).strip()
        }
        for worker in await control_store.list_workers():
            worker_id = str(worker.get("worker_id") or "")
            if not worker_id:
                continue
            if keep_ids:
                if any(_worker_id_matches(worker_id, keep) for keep in keep_ids):
                    continue
            elif str(worker.get("version") or "") == args.keep_version:
                continue
            if str(worker.get("status") or "").upper() == "DRAINING":
                continue
            await control_store.set_worker_status(
                worker_id, "DRAINING", settings.worker_heartbeat_ttl_seconds
            )
            drained.append(worker_id)
            print(f"draining {worker_id}")
        print(f"drained={len(drained)}")
        return 0
    finally:
        await control_store.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="billing-qa 运维 CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="列出在线 Worker")
    drain = sub.add_parser("drain", help="排空指定 Worker")
    drain.add_argument("--worker-id", required=True)
    drain_old = sub.add_parser("drain-old", help="排空旧版或非保留列表的 Worker")
    drain_old.add_argument("--keep-version", required=True)
    drain_old.add_argument(
        "--keep-worker-id",
        action="append",
        default=[],
        help="保留不排空的 Worker ID（可多次传入，支持同 TAG 重发软排空）",
    )
    args = parser.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
