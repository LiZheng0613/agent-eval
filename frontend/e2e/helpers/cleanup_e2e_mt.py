"""Cleanup helper for Stage-3 multi-tenant Playwright E2E temporary data.

Deletes only rows created by the E2E suite (prefix ``e2e_mt_`` / ``e2e-mt-``)
inside the configured local PostgreSQL database. Never touches demo data.

Usage (invoked from frontend/e2e/helpers/multitenant.ts):
    backend/.venv/Scripts/python.exe cleanup_e2e_mt.py --run-id <id>
    backend/.venv/Scripts/python.exe cleanup_e2e_mt.py --all
    backend/.venv/Scripts/python.exe cleanup_e2e_mt.py --check
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
os.chdir(BACKEND_DIR)

from sqlalchemy import text  # noqa: E402

from agent_eval.core.config import settings  # noqa: E402
from agent_eval.db.session import open_bypass_session  # noqa: E402


def _q(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


async def _collect_scope(db, run_id: str | None) -> dict[str, list[int]]:
    if run_id:
        user_like = f"e2e_mt_{run_id}_%"
        domain_code_like = f"e2e-mt-{run_id}-%"
        domain_name_like = f"e2e_mt_{run_id}_%"
        project_code_like = f"e2e-mt-{run_id}-%"
        project_name_like = f"e2e_mt_{run_id}_%"
        domain_conds = f"(code LIKE {_q(domain_code_like)} OR name LIKE {_q(domain_name_like)} OR description LIKE {_q(domain_name_like)})"
        project_conds = f"(code LIKE {_q(project_code_like)} OR name LIKE {_q(project_name_like)} OR description LIKE {_q(project_name_like)})"
    else:
        user_like = "e2e_mt_%"
        domain_conds = "(code LIKE 'e2e-mt-%' OR name LIKE 'e2e_mt_%' OR description LIKE 'e2e_mt_%')"
        project_conds = "(code LIKE 'e2e-mt-%' OR name LIKE 'e2e_mt_%' OR description LIKE 'e2e_mt_%')"

    user_ids = [
        int(x)
        for x in (
            await db.execute(
                text(f"SELECT id FROM sys_user WHERE username_lower LIKE {_q(user_like)}")
            )
        )
        .scalars()
        .all()
    ]
    domain_ids = [
        int(x)
        for x in (await db.execute(text(f"SELECT id FROM agent_domain WHERE {domain_conds}"))).scalars().all()
    ]
    user_names = [
        str(x)
        for x in (
            await db.execute(
                text(f"SELECT username FROM sys_user WHERE username_lower LIKE {_q(user_like)}")
            )
        )
        .scalars()
        .all()
    ]
    project_ids = [
        int(x)
        for x in (await db.execute(text(f"SELECT id FROM project WHERE {project_conds}"))).scalars().all()
    ]
    if domain_ids:
        dfs = ",".join(str(x) for x in domain_ids)
        extra = (
            await db.execute(text(f"SELECT id FROM project WHERE domain_id IN ({dfs})"))
        ).scalars().all()
        project_ids = sorted(set(project_ids) | {int(x) for x in extra})
    return {
        "users": user_ids,
        "usernames": user_names,
        "domains": domain_ids,
        "projects": project_ids,
    }


def _ints(ids: list[int]) -> str:
    return ",".join(str(int(x)) for x in ids)


async def _cleanup(run_id: str | None) -> dict[str, object]:
    deleted: dict[str, int] = {}
    async with open_bypass_session() as db:
        scope = await _collect_scope(db, run_id)
        users, usernames, domains, projects = (
            scope["users"],
            scope.get("usernames", []),
            scope["domains"],
            scope["projects"],
        )
        if not (users or domains or projects):
            # Even without temp users/domains/projects, named temp tokens/channels/invites
            # created by a platform account must still be removed.
            prefix_like = f"e2e_mt_{run_id}_%" if run_id else "e2e_mt_%"
            for table, column in (
                ("sys_api_token", "name"),
                ("notification_channel", "name"),
                ("project_invite", "label"),
                ("environment", "name"),
            ):
                result = await db.execute(
                    text(f"DELETE FROM {table} WHERE {column} LIKE {_q(prefix_like)}")
                )
                if result.rowcount:
                    deleted[table] = deleted.get(table, 0) + int(result.rowcount)
            await db.commit()
            return {"run_id": run_id, "scope": scope, "deleted": deleted}

        # Remove trace files for temporary projects safely before DB rows.
        trace_root = Path(settings.trace_storage_dir).expanduser().resolve()
        for pid in projects:
            target = trace_root / f"p_{pid}"
            if target.exists() and target.is_dir():
                shutil.rmtree(target, ignore_errors=True)

        conditions: list[tuple[str, str]] = []
        if projects:
            p = _ints(projects)
            for col in ("project_id", "target_project_id", "source_project_id"):
                conditions.append((col, f"{col} IN ({p})"))
        if domains:
            d = _ints(domains)
            for col in ("domain_id", "target_domain_id", "source_domain_id"):
                conditions.append((col, f"{col} IN ({d})"))
        if users:
            u = _ints(users)
            for col in (
                "user_id",
                "created_by",
                "updated_by",
                "actor_id",
                "actor_user_id",
                "owner_user_id",
                "requested_by_id",
                "reviewer_id",
                "marked_by",
            ):
                conditions.append((col, f"{col} IN ({u})"))

        # Explicit child -> parent order. For each table we apply every condition
        # whose column actually exists in that table.
        order = [
            "turn_trace",
            "judge_result",
            "fact_result",
            "gold_query",
            "execution_record",
            "case_retry_request",
            "case_execution_stat",
            "case_triage_event",
            "case_triage",
            "case_candidate",
            "test_case_revision",
            "test_case",
            "case_field_definition",
            "case_saved_view",
            "case_view_default",
            "batch_task",
            "environment_variable",
            "environment",
            "notification_delivery",
            "notification_event",
            "notification_subscription",
            "notification_channel",
            "notification_preference",
            "approval_request",
            "project_invite",
            "project_member",
            "domain_member",
            "sys_api_token",
            "sys_audit_log",
            "maintenance_run",
            "model_config",
            "capability",
            "data_source",
            "caliber",
            "telemetry_provider",
            "grader_eval",
            "prompt_template_version",
            "prompt_template",
            "project",
            "agent_domain",
            "sys_user_role",
            "sys_user",
            "sys_role_permission",
            "sys_role",
        ]

        # Notification delivery/event linkage via event subquery / template ids.
        temp_events = []
        if projects or domains or users:
            ev_clauses = []
            if projects:
                ev_clauses.append(f"project_id IN ({_ints(projects)})")
            if domains:
                ev_clauses.append(f"domain_id IN ({_ints(domains)})")
            if users:
                u = _ints(users)
                ev_clauses.extend([f"actor_user_id IN ({u})", f"owner_user_id IN ({u})"])
            ev_ids = (
                await db.execute(
                    text("SELECT id FROM notification_event WHERE " + " OR ".join(ev_clauses))
                )
            ).scalars().all()
            temp_events = [int(x) for x in ev_ids]
        if temp_events:
            await db.execute(
                text(f"DELETE FROM notification_delivery WHERE event_id IN ({_ints(temp_events)})")
            )

        temp_templates: list[int] = []
        if projects or domains or users:
            tt_clauses = []
            if projects:
                tt_clauses.append(f"project_id IN ({_ints(projects)})")
            if domains:
                tt_clauses.append(f"domain_id IN ({_ints(domains)})")
            if usernames:
                un = ",".join(_q(x) for x in usernames)
                tt_clauses.append(f"created_by IN ({un})")
            temp_templates = [
                int(x)
                for x in (
                    await db.execute(
                        text("SELECT id FROM prompt_template WHERE " + " OR ".join(tt_clauses))
                    )
                )
                .scalars()
                .all()
            ]
        if temp_templates:
            await db.execute(
                text(
                    f"DELETE FROM prompt_template_version WHERE template_id IN ({_ints(temp_templates)})"
                )
            )

        user_column_names = {
            "user_id",
            "created_by",
            "updated_by",
            "actor_id",
            "actor_user_id",
            "owner_user_id",
            "requested_by_id",
            "reviewer_id",
            "marked_by",
        }
        prefix_like = f"e2e_mt_{run_id}_%" if run_id else "e2e_mt_%"
        for table in order:
            cols_info = (
                await db.execute(
                    text(
                        "SELECT column_name, data_type FROM information_schema.columns "
                        "WHERE table_schema='public' AND table_name=:t"
                    ),
                    {"t": table},
                )
            ).all()
            cols = {str(r[0]): str(r[1]) for r in cols_info}
            if not cols:
                continue
            where: list[str] = []
            for key, clause in conditions:
                base_col = key[1:] if key.startswith("_") else key
                if base_col not in cols:
                    continue
                dtype = cols[base_col]
                numeric = dtype in ("integer", "bigint", "smallint")
                if base_col in user_column_names and not numeric:
                    if not usernames:
                        continue
                    un = ",".join(_q(x) for x in usernames)
                    where.append(f"{base_col} IN ({un})")
                elif numeric:
                    where.append(clause)
                else:
                    continue
            if table == "prompt_template_version" and temp_templates:
                where.append(f"template_id IN ({_ints(temp_templates)})")
            if table == "notification_delivery" and temp_events:
                where.append(f"event_id IN ({_ints(temp_events)})")
            if table == "project" and projects:
                where.append(f"id IN ({_ints(projects)})")
            if table == "project" and domains:
                where.append(f"domain_id IN ({_ints(domains)})")
            if table == "agent_domain" and domains:
                where.append(f"id IN ({_ints(domains)})")
            if table == "sys_user" and users:
                where.append(f"id IN ({_ints(users)})")
            if table == "sys_api_token":
                where.append(f"name LIKE {_q(prefix_like)}")
            if table == "notification_channel":
                where.append(f"name LIKE {_q(prefix_like)}")
            if table == "project_invite":
                where.append(f"label LIKE {_q(prefix_like)}")
            if table == "prompt_template":
                where.append(f"code LIKE {_q('E2E_MT_%')} AND name LIKE {_q(prefix_like)}")
            if table == "environment":
                where.append(f"name LIKE {_q(prefix_like)}")
            if table == "sys_role":
                where.append(f"code LIKE {_q('E2E_MT_%')}")
            if table == "sys_role_permission":
                where.append("role_id IN (SELECT id FROM sys_role WHERE code LIKE 'E2E_MT_%')")
            if not where:
                continue
            sql = f"DELETE FROM {table} WHERE " + " OR ".join(f"({w})" for w in where)
            result = await db.execute(text(sql))
            count = result.rowcount or 0
            if count:
                deleted[table] = deleted.get(table, 0) + int(count)
        await db.commit()
    return {"run_id": run_id, "scope": scope, "deleted": deleted}


async def _check() -> dict[str, object]:
    async with open_bypass_session() as db:
        counts: dict[str, int] = {}
        for name, sql in {
            "sys_user": "SELECT count(*) FROM sys_user WHERE username_lower LIKE 'e2e_mt_%'",
            "agent_domain": "SELECT count(*) FROM agent_domain WHERE code LIKE 'e2e-mt-%' OR name LIKE 'e2e_mt_%' OR description LIKE 'e2e_mt_%'",
            "project": "SELECT count(*) FROM project WHERE code LIKE 'e2e-mt-%' OR name LIKE 'e2e_mt_%' OR description LIKE 'e2e_mt_%'",
            "project_invite": "SELECT count(*) FROM project_invite WHERE label LIKE 'e2e_mt_%'",
            "sys_api_token": "SELECT count(*) FROM sys_api_token WHERE name LIKE 'e2e_mt_%'",
            "prompt_template": "SELECT count(*) FROM prompt_template WHERE code LIKE 'E2E_MT_%' OR name LIKE 'e2e_mt_%'",
            "environment": "SELECT count(*) FROM environment WHERE code LIKE 'E2E-MT-%' OR code LIKE 'E2E_MT_%' OR name LIKE 'e2e_mt_%'",
            "test_case": "SELECT count(*) FROM test_case WHERE code LIKE 'E2E-MT-%' OR code LIKE 'E2E_MT_%' OR name LIKE 'e2e_mt_%'",
            "batch_task": "SELECT count(*) FROM batch_task WHERE name LIKE 'e2e_mt_%'",
            "notification_channel": "SELECT count(*) FROM notification_channel WHERE name LIKE 'e2e_mt_%'",
            "approval_request": "SELECT count(*) FROM approval_request WHERE title LIKE '%e2e_mt_%' OR requested_by_name LIKE 'e2e_mt_%'",
        }.items():
            counts[name] = int((await db.execute(text(sql))).scalar_one())
        return counts


async def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        result = await _check()
        print(json.dumps(result, ensure_ascii=False))
        return 0 if not any(result.values()) else 2
    result = await _cleanup(None if args.all else args.run_id)
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
