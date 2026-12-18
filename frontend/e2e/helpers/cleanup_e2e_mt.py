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
import re
import shutil
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
os.chdir(BACKEND_DIR)

from sqlalchemy import bindparam, text  # noqa: E402

from agent_eval.core.config import settings  # noqa: E402
from agent_eval.db.session import open_bypass_session  # noqa: E402

_RUN_ID_RE = re.compile(r"^[a-z0-9]{1,32}$")


def _validate_run_id(run_id: str | None) -> str | None:
    if run_id is None:
        return None
    cleaned = run_id.strip().lower()
    if not _RUN_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid --run-id {run_id!r}; expected ^[a-z0-9]{{1,32}}$")
    return cleaned


def _like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def _build_in_clause(
    column: str,
    values: list[Any],
    param_name: str,
    params: dict[str, Any],
    expanding: list[str],
) -> str:
    params[param_name] = list(values)
    expanding.append(param_name)
    return f"{column} IN :{param_name}"


async def _exec(db, sql: str, params: dict[str, Any] | None = None, expanding: list[str] | None = None):
    stmt = text(sql)
    for name in expanding or ():
        stmt = stmt.bindparams(bindparam(name, expanding=True))
    return await db.execute(stmt, params or {})


async def _collect_scope(db, run_id: str | None) -> dict[str, list[Any]]:
    user_like = _like_prefix(f"e2e_mt_{run_id}_" if run_id else "e2e_mt_")
    code_like = _like_prefix(f"e2e-mt-{run_id}-" if run_id else "e2e-mt-")
    name_like = user_like

    user_ids = [
        int(x)
        for x in (
            await _exec(
                db,
                "SELECT id FROM sys_user WHERE username_lower LIKE :u ESCAPE '\\'",
                {"u": user_like},
            )
        )
        .scalars()
        .all()
    ]
    user_names = [
        str(x)
        for x in (
            await _exec(
                db,
                "SELECT username FROM sys_user WHERE username_lower LIKE :u ESCAPE '\\'",
                {"u": user_like},
            )
        )
        .scalars()
        .all()
    ]
    domain_ids = [
        int(x)
        for x in (
            await _exec(
                db,
                "SELECT id FROM agent_domain "
                "WHERE code LIKE :c ESCAPE '\\' "
                "OR name LIKE :n ESCAPE '\\' "
                "OR description LIKE :n ESCAPE '\\'",
                {"c": code_like, "n": name_like},
            )
        )
        .scalars()
        .all()
    ]
    project_ids = [
        int(x)
        for x in (
            await _exec(
                db,
                "SELECT id FROM project "
                "WHERE code LIKE :c ESCAPE '\\' "
                "OR name LIKE :n ESCAPE '\\' "
                "OR description LIKE :n ESCAPE '\\'",
                {"c": code_like, "n": name_like},
            )
        )
        .scalars()
        .all()
    ]
    if domain_ids:
        extra = (
            await _exec(
                db,
                "SELECT id FROM project WHERE domain_id IN :dids",
                {"dids": domain_ids},
                ["dids"],
            )
        ).scalars().all()
        project_ids = sorted(set(project_ids) | {int(x) for x in extra})
    return {
        "users": user_ids,
        "usernames": user_names,
        "domains": domain_ids,
        "projects": project_ids,
    }


async def _cleanup(run_id: str | None) -> dict[str, object]:
    run_id = _validate_run_id(run_id)
    deleted: dict[str, int] = {}
    prefix_like = _like_prefix(f"e2e_mt_{run_id}_" if run_id else "e2e_mt_")
    upper_role_like = _like_prefix(
        f"E2E_MT_{run_id.upper()}_" if run_id else "E2E_MT_"
    )
    upper_prompt_like = upper_role_like

    async with open_bypass_session() as db:
        scope = await _collect_scope(db, run_id)
        users: list[int] = scope["users"]
        usernames: list[str] = scope["usernames"]
        domains: list[int] = scope["domains"]
        projects: list[int] = scope["projects"]

        if not (users or domains or projects):
            # Even without temp users/domains/projects, named temp entities created by
            # a platform account must still be removed cleanly.
            for table, sql, params in (
                (
                    "sys_api_token",
                    "DELETE FROM sys_api_token WHERE name LIKE :p ESCAPE '\\'",
                    {"p": prefix_like},
                ),
                (
                    "notification_channel",
                    "DELETE FROM notification_channel WHERE name LIKE :p ESCAPE '\\'",
                    {"p": prefix_like},
                ),
                (
                    "project_invite",
                    "DELETE FROM project_invite WHERE label LIKE :p ESCAPE '\\'",
                    {"p": prefix_like},
                ),
                (
                    "environment",
                    "DELETE FROM environment WHERE name LIKE :p ESCAPE '\\'",
                    {"p": prefix_like},
                ),
                (
                    "prompt_template_version",
                    "DELETE FROM prompt_template_version WHERE template_id IN ("
                    "SELECT id FROM prompt_template WHERE code LIKE :c ESCAPE '\\' AND name LIKE :p ESCAPE '\\'"
                    ")",
                    {"c": upper_prompt_like, "p": prefix_like},
                ),
                (
                    "prompt_template",
                    "DELETE FROM prompt_template WHERE code LIKE :c ESCAPE '\\' AND name LIKE :p ESCAPE '\\'",
                    {"c": upper_prompt_like, "p": prefix_like},
                ),
                (
                    "approval_request",
                    "DELETE FROM approval_request WHERE title LIKE :t ESCAPE '\\' OR requested_by_name LIKE :p ESCAPE '\\'",
                    {"t": f"%{prefix_like}", "p": prefix_like},
                ),
                (
                    "sys_role_permission",
                    "DELETE FROM sys_role_permission WHERE role_id IN ("
                    "SELECT id FROM sys_role WHERE code LIKE :r ESCAPE '\\'"
                    ")",
                    {"r": upper_role_like},
                ),
                (
                    "sys_role",
                    "DELETE FROM sys_role WHERE code LIKE :r ESCAPE '\\'",
                    {"r": upper_role_like},
                ),
            ):
                result = await _exec(db, sql, params)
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

        # Ownership-only user columns (never include mutation/review columns such as
        # updated_by / reviewer_id / marked_by so seeded rows touched by temp users
        # can never be deleted).
        ownership_user_cols = (
            "user_id",
            "created_by",
            "actor_id",
            "actor_user_id",
            "owner_user_id",
            "requested_by_id",
        )
        project_cols = ("project_id", "target_project_id", "source_project_id")
        domain_cols = ("domain_id", "target_domain_id", "source_domain_id")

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

        # Pre-collect linked notification events and prompt templates.
        temp_events: list[int] = []
        ev_clauses: list[str] = []
        ev_params: dict[str, Any] = {}
        ev_expanding: list[str] = []
        if projects:
            ev_clauses.append(_build_in_clause("project_id", projects, "ev_pids", ev_params, ev_expanding))
        if domains:
            ev_clauses.append(_build_in_clause("domain_id", domains, "ev_dids", ev_params, ev_expanding))
        if users:
            ev_clauses.append(_build_in_clause("actor_user_id", users, "ev_auids", ev_params, ev_expanding))
            ev_clauses.append(_build_in_clause("owner_user_id", users, "ev_ouids", ev_params, ev_expanding))
        if ev_clauses:
            ev_ids = (
                await _exec(
                    db,
                    "SELECT id FROM notification_event WHERE " + " OR ".join(ev_clauses),
                    ev_params,
                    ev_expanding,
                )
            ).scalars().all()
            temp_events = [int(x) for x in ev_ids]
        if temp_events:
            await _exec(
                db,
                "DELETE FROM notification_delivery WHERE event_id IN :eids",
                {"eids": temp_events},
                ["eids"],
            )

        temp_templates: list[int] = []
        tt_clauses: list[str] = []
        tt_params: dict[str, Any] = {}
        tt_expanding: list[str] = []
        if projects:
            tt_clauses.append(_build_in_clause("project_id", projects, "tt_pids", tt_params, tt_expanding))
        if domains:
            tt_clauses.append(_build_in_clause("domain_id", domains, "tt_dids", tt_params, tt_expanding))
        if usernames:
            tt_clauses.append(_build_in_clause("created_by", usernames, "tt_unames", tt_params, tt_expanding))
        if tt_clauses:
            temp_templates = [
                int(x)
                for x in (
                    await _exec(
                        db,
                        "SELECT id FROM prompt_template WHERE " + " OR ".join(tt_clauses),
                        tt_params,
                        tt_expanding,
                    )
                )
                .scalars()
                .all()
            ]
        if temp_templates:
            await _exec(
                db,
                "DELETE FROM prompt_template_version WHERE template_id IN :tids",
                {"tids": temp_templates},
                ["tids"],
            )

        for table in order:
            cols_info = (
                await _exec(
                    db,
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name=:t",
                    {"t": table},
                )
            ).all()
            cols = {str(r[0]): str(r[1]) for r in cols_info}
            if not cols:
                continue

            where: list[str] = []
            params: dict[str, Any] = {}
            expanding: list[str] = []

            if projects:
                for col in project_cols:
                    if col in cols and cols[col] in ("integer", "bigint", "smallint"):
                        where.append(_build_in_clause(col, projects, f"p_{col}", params, expanding))
            if domains:
                for col in domain_cols:
                    if col in cols and cols[col] in ("integer", "bigint", "smallint"):
                        where.append(_build_in_clause(col, domains, f"d_{col}", params, expanding))
            if users or usernames:
                for col in ownership_user_cols:
                    if col not in cols:
                        continue
                    dtype = cols[col]
                    if dtype in ("integer", "bigint", "smallint"):
                        if users:
                            where.append(_build_in_clause(col, users, f"u_{col}", params, expanding))
                    elif usernames:
                        where.append(_build_in_clause(col, usernames, f"un_{col}", params, expanding))

            if table == "prompt_template_version" and temp_templates:
                where.append(_build_in_clause("template_id", temp_templates, "ptv_tids", params, expanding))
            if table == "notification_delivery" and temp_events:
                where.append(_build_in_clause("event_id", temp_events, "nd_eids", params, expanding))
            if table == "project" and projects:
                where.append(_build_in_clause("id", projects, "proj_ids", params, expanding))
            if table == "agent_domain" and domains:
                where.append(_build_in_clause("id", domains, "dom_ids", params, expanding))
            if table == "sys_user" and users:
                where.append(_build_in_clause("id", users, "usr_ids", params, expanding))
            if table == "sys_api_token":
                params["tok_p"] = prefix_like
                where.append("name LIKE :tok_p ESCAPE '\\'")
            if table == "notification_channel":
                params["ch_p"] = prefix_like
                where.append("name LIKE :ch_p ESCAPE '\\'")
            if table == "project_invite":
                params["inv_p"] = prefix_like
                where.append("label LIKE :inv_p ESCAPE '\\'")
            if table == "prompt_template":
                params["pt_c"] = upper_prompt_like
                params["pt_p"] = prefix_like
                where.append("code LIKE :pt_c ESCAPE '\\' AND name LIKE :pt_p ESCAPE '\\'")
            if table == "environment":
                params["env_p"] = prefix_like
                where.append("name LIKE :env_p ESCAPE '\\'")
            if table == "sys_role":
                params["role_c"] = upper_role_like
                where.append("code LIKE :role_c ESCAPE '\\'")
            if table == "sys_role_permission":
                params["rp_c"] = upper_role_like
                where.append("role_id IN (SELECT id FROM sys_role WHERE code LIKE :rp_c ESCAPE '\\')")

            if not where:
                continue
            sql = f"DELETE FROM {table} WHERE " + " OR ".join(f"({w})" for w in where)
            result = await _exec(db, sql, params, expanding)
            count = result.rowcount or 0
            if count:
                deleted[table] = deleted.get(table, 0) + int(count)
        await db.commit()
    return {"run_id": run_id, "scope": scope, "deleted": deleted}


async def _check() -> dict[str, int]:
    async with open_bypass_session() as db:
        counts: dict[str, int] = {}
        queries = {
            "sys_user": "SELECT count(*) FROM sys_user WHERE username_lower LIKE 'e2e\\_mt\\_%' ESCAPE '\\'",
            "sys_role": "SELECT count(*) FROM sys_role WHERE code LIKE 'E2E\\_MT\\_%' ESCAPE '\\'",
            "agent_domain": (
                "SELECT count(*) FROM agent_domain "
                "WHERE code LIKE 'e2e-mt-%' ESCAPE '\\' "
                "OR name LIKE 'e2e\\_mt\\_%' ESCAPE '\\' "
                "OR description LIKE 'e2e\\_mt\\_%' ESCAPE '\\'"
            ),
            "project": (
                "SELECT count(*) FROM project "
                "WHERE code LIKE 'e2e-mt-%' ESCAPE '\\' "
                "OR name LIKE 'e2e\\_mt\\_%' ESCAPE '\\' "
                "OR description LIKE 'e2e\\_mt\\_%' ESCAPE '\\'"
            ),
            "project_invite": "SELECT count(*) FROM project_invite WHERE label LIKE 'e2e\\_mt\\_%' ESCAPE '\\'",
            "sys_api_token": "SELECT count(*) FROM sys_api_token WHERE name LIKE 'e2e\\_mt\\_%' ESCAPE '\\'",
            "prompt_template": (
                "SELECT count(*) FROM prompt_template "
                "WHERE code LIKE 'E2E\\_MT\\_%' ESCAPE '\\' OR name LIKE 'e2e\\_mt\\_%' ESCAPE '\\'"
            ),
            "environment": (
                "SELECT count(*) FROM environment "
                "WHERE code LIKE 'E2E-MT-%' ESCAPE '\\' "
                "OR code LIKE 'E2E\\_MT\\_%' ESCAPE '\\' "
                "OR name LIKE 'e2e\\_mt\\_%' ESCAPE '\\'"
            ),
            "test_case": (
                "SELECT count(*) FROM test_case "
                "WHERE code LIKE 'E2E-MT-%' ESCAPE '\\' "
                "OR code LIKE 'E2E\\_MT\\_%' ESCAPE '\\' "
                "OR name LIKE 'e2e\\_mt\\_%' ESCAPE '\\'"
            ),
            "batch_task": "SELECT count(*) FROM batch_task WHERE name LIKE 'e2e\\_mt\\_%' ESCAPE '\\'",
            "notification_channel": "SELECT count(*) FROM notification_channel WHERE name LIKE 'e2e\\_mt\\_%' ESCAPE '\\'",
            "approval_request": (
                "SELECT count(*) FROM approval_request "
                "WHERE title LIKE '%e2e\\_mt\\_%' ESCAPE '\\' "
                "OR requested_by_name LIKE 'e2e\\_mt\\_%' ESCAPE '\\'"
            ),
        }
        for name, sql in queries.items():
            counts[name] = int((await db.execute(text(sql))).scalar_one())
        return counts


async def _main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--run-id", default=None)
    group.add_argument("--all", action="store_true")
    group.add_argument("--check", action="store_true")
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
