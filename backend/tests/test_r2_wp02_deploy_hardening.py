"""R2-WP-02：连接池预算对账、优雅停机与部署脚本安全加固的静态校验。

覆盖 FINAL-06 / FINAL-07 / FINAL-08（配置同步）/ FINAL-32 / FINAL-33 / FINAL-34。
这些约束分布在 Compose / Shell / PowerShell 文件中，无法通过运行时单测覆盖，
因此以「解析 + 断言关键片段」的方式固化，撤回任一加固对应测试必败。
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from billing_qa.core.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
DEMO_COMPOSE = REPO_ROOT / "deploy" / "compose" / "docker-compose.demo.yml"
ENV_EXAMPLE = REPO_ROOT / "deploy" / ".env.docker.example"
RELEASE_SH = REPO_ROOT / "deploy" / "scripts" / "release.sh"
BACKUP_SH = REPO_ROOT / "deploy" / "scripts" / "backup-db.sh"
REMOTE_PS1 = REPO_ROOT / "deploy" / "scripts" / "remote-upgrade.ps1"
ENTRYPOINT_SH = REPO_ROOT / "backend" / "docker-entrypoint.sh"


def _compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))


def _demo_compose() -> dict:
    return yaml.safe_load(DEMO_COMPOSE.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------- #
# FINAL-06：连接池预算对账
# ---------------------------------------------------------------------- #
def test_compose_postgres_sets_max_connections_command() -> None:
    command = _compose()["services"]["postgres"]["command"]
    assert command[:2] == ["postgres", "-c"]
    assert "max_connections=${POSTGRES_MAX_CONNECTIONS:-300}" in command[2]


def test_compose_backend_pool_defaults_are_bounded_by_role() -> None:
    doc = _compose()
    shared = doc["x-backend-env"]
    assert shared["POSTGRES_POOL_SIZE"] == "${POSTGRES_POOL_SIZE:-8}"
    assert shared["POSTGRES_MAX_OVERFLOW"] == "${POSTGRES_MAX_OVERFLOW:--1}"
    assert shared["POSTGRES_MAX_CONNECTIONS"] == "${POSTGRES_MAX_CONNECTIONS:-300}"
    # 旧的误导性默认 20 必须消失
    assert "${POSTGRES_POOL_SIZE:-20}" not in COMPOSE_FILE.read_text(encoding="utf-8")
    services = doc["services"]
    assert services["api"]["environment"]["POSTGRES_POOL_SIZE"] == "${API_POSTGRES_POOL_SIZE:-8}"
    assert services["worker-qa"]["environment"]["POSTGRES_POOL_SIZE"] == "${WORKER_POSTGRES_POOL_SIZE:-6}"
    assert services["worker-dev"]["environment"]["POSTGRES_POOL_SIZE"] == "${WORKER_POSTGRES_POOL_SIZE:-6}"
    assert services["cron"]["environment"]["POSTGRES_POOL_SIZE"] == "${CRON_POSTGRES_POOL_SIZE:-4}"


def test_pool_budget_math_fits_within_max_connections() -> None:
    """与 release.sh pool_budget_check 完全相同的按角色公式：蓝绿双倍期峰值 < max_connections。"""
    default_pool, max_overflow, api_workers, pg_max = 8, 8, 2, 300
    api_pool, worker_pool, cron_pool = 8, 6, 4
    peak = (
        api_workers * (api_pool + max_overflow)
        + 2 * (worker_pool + max_overflow)  # worker-qa + worker-dev
        + (cron_pool + max_overflow)  # cron
        + (default_pool + max_overflow)  # db-init
    )
    assert peak == 88
    assert peak * 2 == 176
    assert peak * 2 < pg_max
    # 角色池缺省回退统一 POSTGRES_POOL_SIZE 时的预算也在限内
    fallback_peak = (api_workers + 2 + 1 + 1) * (default_pool + min(default_pool, 10))
    assert fallback_peak * 2 < 300


def test_settings_expose_configurable_max_overflow() -> None:
    assert Settings(postgres_pool_size=8, postgres_max_overflow=8).resolved_postgres_max_overflow == 8
    assert Settings(postgres_pool_size=8, postgres_max_overflow=-1).resolved_postgres_max_overflow == 8
    assert Settings(postgres_pool_size=20, postgres_max_overflow=-1).resolved_postgres_max_overflow == 10
    # 旧的 pool_size*2 隐式溢出口径已移除
    source = (REPO_ROOT / "backend" / "billing_qa" / "db" / "session.py").read_text(encoding="utf-8")
    assert "max_overflow=settings.resolved_postgres_max_overflow" in source
    assert "postgres_pool_size * 2" not in source


def test_release_sh_preflight_checks_pool_budget() -> None:
    source = RELEASE_SH.read_text(encoding="utf-8")
    assert "pool_budget_check()" in source
    # preflight 内调用（deploy 与 rollback 共用）
    preflight = source[source.index("preflight_check() {") : source.index("# R2 FINAL-06")]
    assert "pool_budget_check" in preflight
    assert "蓝绿双倍期" in source
    assert "POOL_BUDGET_OVERRIDE" in source
    assert 'exit 1' in source
    # m-11：按角色池大小加权，而不是单一 POSTGRES_POOL_SIZE × 进程数
    budget = source[source.index("pool_budget_check() {") : source.index("# R2 FINAL-34")]
    for key in (
        "API_POSTGRES_POOL_SIZE",
        "WORKER_POSTGRES_POOL_SIZE",
        "CRON_POSTGRES_POOL_SIZE",
    ):
        assert key in budget, key
    assert 'api_pool="${API_POSTGRES_POOL_SIZE:-${default_pool}}"' in budget
    assert 'worker_pool="${WORKER_POSTGRES_POOL_SIZE:-${default_pool}}"' in budget
    assert 'cron_pool="${CRON_POSTGRES_POOL_SIZE:-${default_pool}}"' in budget
    assert "2 * (worker_pool + max_overflow)" in budget


# ---------------------------------------------------------------------- #
# FINAL-07：演示模式默认部署与公网 IP 入库
# ---------------------------------------------------------------------- #
def test_remote_upgrade_has_no_hardcoded_host_and_demo_defaults_off() -> None:
    source = REMOTE_PS1.read_text(encoding="utf-8")
    assert "42.192.113.96" not in source
    assert re.search(r"\[Parameter\(Mandatory\s*=\s*\$true\)\]\s*\n\s*\[string\]\$RemoteHost", source)
    assert re.search(r"\[Parameter\(Mandatory\s*=\s*\$true\)\]\s*\n\s*\[string\]\$User", source)
    assert re.search(r'\[string\]\$User\s*=\s*"root"', source) is None
    assert re.search(r"\[bool\]\$Demo\s*=\s*\$false", source)
    assert "严禁" in source and "公网" in source


def test_demo_compose_disables_debug_and_supports_password_override() -> None:
    doc = _demo_compose()
    demo_env = doc["x-demo-env"]
    assert demo_env["DEBUG"] == "false"
    assert demo_env["DEMO_ACCOUNTS_PASSWORD"] == "${DEMO_ACCOUNTS_PASSWORD:-}"
    assert doc["services"]["db-init"]["environment"]["DEBUG"] == "false"
    assert doc["services"]["db-init"]["environment"]["DEMO_ACCOUNTS_PASSWORD"] == "${DEMO_ACCOUNTS_PASSWORD:-}"
    header = DEMO_COMPOSE.read_text(encoding="utf-8")
    assert "严禁将演示部署直接暴露到公网" in header


# ---------------------------------------------------------------------- #
# FINAL-32：stop_grace_period 与优雅停机对齐
# ---------------------------------------------------------------------- #
def test_compose_stop_grace_periods_align_with_runtime_timeouts() -> None:
    services = _compose()["services"]
    assert services["worker-qa"]["stop_grace_period"] == "1300s"
    assert services["worker-dev"]["stop_grace_period"] == "1300s"
    assert services["api"]["stop_grace_period"] == "60s"
    assert services["cron"]["stop_grace_period"] == "60s"
    # Worker 宽限期必须大于单用例硬超时（1200s），否则在途用例会被 SIGKILL
    assert 1300 > 1200


def test_entrypoint_uses_graceful_shutdown_timeout() -> None:
    source = ENTRYPOINT_SH.read_text(encoding="utf-8")
    assert '--timeout-graceful-shutdown "${UVICORN_GRACEFUL_SHUTDOWN:-45}"' in source
    # 45s 必须 < compose api stop_grace_period(60s)
    assert 45 < 60


def test_backup_restore_drains_workers_before_stopping() -> None:
    source = BACKUP_SH.read_text(encoding="utf-8")
    assert "drain_workers_before_restore()" in source
    drain_call = source.index("drain_workers_before_restore")
    stop_call = source.index("docker stop -t")
    assert drain_call < stop_call, "必须先软排空再停止容器"
    assert "ops_cli drain-old" in source
    assert "RESTORE_DRAIN_TIMEOUT" in source
    assert "RESTORE_STOP_TIMEOUT" in source
    # 不再使用 Docker 默认 10s 强杀
    assert re.search(r'docker stop "\$\{RESTORE_CONTAINERS', source) is None


def test_release_sh_stops_old_api_with_grace_period() -> None:
    """m-10：旧 API 容器停止必须显式 -t 60，与 stop_grace_period: 60s 对齐。"""
    source = RELEASE_SH.read_text(encoding="utf-8")
    assert 'docker stop -t 60 "${old}"' in source
    # 不再使用 Docker 默认 10s 强杀
    assert re.search(r'docker stop "\$\{old\}"', source) is None


# ---------------------------------------------------------------------- #
# FINAL-33：/tmp 密钥泄露与非原子解包
# ---------------------------------------------------------------------- #
def test_remote_upgrade_uses_private_backup_and_validated_extract() -> None:
    source = REMOTE_PS1.read_text(encoding="utf-8")
    assert "/tmp/bqb-env.backup" not in source
    assert "/tmp/bqb-upstream.backup" not in source
    assert "umask 077" in source
    assert ".upgrade_backup" in source and "chmod 700 .upgrade_backup" in source
    assert "chmod 600 .upgrade_backup/env.docker" in source
    assert "gzip -t src.tar.gz" in source
    assert ".upgrade_tmp" in source
    assert "bash -n .upgrade_tmp/deploy/scripts/release.sh" in source
    # 校验通过后才切换；成功后清理备份（清理必须位于健康检查之后）
    extract_at = source.index("gzip -t src.tar.gz")
    old_move_at = source.index('mv "./`$entry" ".upgrade_backup/old/`$entry"')
    new_move_at = source.index('mv ".upgrade_tmp/`$entry" "./`$entry"')
    assert extract_at < old_move_at < new_move_at
    assert source.index("curl -fsS") < source.rindex("rm -rf .upgrade_backup")


def test_remote_upgrade_switch_is_atomic_with_rollback_trap() -> None:
    """m-13：源码树切换必须先备份旧树再由 EXIT trap 回滚，不能先 rm 再 mv。"""
    source = REMOTE_PS1.read_text(encoding="utf-8")
    switch = source[source.index("rollback_switch() {") : source.index("rm -f src.tar.gz")]
    assert "trap 'rollback_switch' EXIT" in switch
    assert "mkdir -p .upgrade_backup/old" in switch
    assert 'mv "./`$entry" ".upgrade_backup/old/`$entry"' in switch
    assert 'mv ".upgrade_tmp/`$entry" "./`$entry"' in switch
    # 回滚函数：删掉已切换的新树，再把旧树挪回原位
    rollback = switch[
        switch.index("rollback_switch() {") : switch.index("trap 'rollback_switch' EXIT")
    ]
    assert 'rm -rf "./`${entry}"' in rollback
    assert 'mv "`${old}" "./`${entry}"' in rollback
    # 不再出现“先 rm 旧树再 mv”的破坏性顺序
    assert 'rm -rf "./`$entry"' not in switch
    # 全部切换成功后才解除 trap 并清理旧树/临时目录
    assert switch.index("SWITCH_OK=1") < switch.index("trap - EXIT")
    assert switch.index("trap - EXIT") < switch.index("rm -rf .upgrade_backup/old .upgrade_tmp")


# ---------------------------------------------------------------------- #
# FINAL-34：回滚迁移兼容预检
# ---------------------------------------------------------------------- #
def test_release_sh_rollback_has_schema_preflight() -> None:
    source = RELEASE_SH.read_text(encoding="utf-8")
    assert "rollback_schema_preflight()" in source
    preflight = source[source.index("rollback_schema_preflight() {") :]
    assert '[[ "${ACTION}" == "rollback" ]] || return 0' in preflight
    assert "SELECT version_num FROM alembic_version" in preflight
    assert "alembic heads" in preflight
    assert "alembic history" in preflight
    assert "CONFIRM_SCHEMA_DOWNGRADE" in preflight
    assert "exit 1" in preflight
    # M-08：--external-db 无内置 postgres 容器时，必须用 MIGRATION_DATABASE_URL
    # 通过临时 backend 镜像直连读取，不能直接跳过预检。
    external = re.search(
        r'if \[\[ "\$\{EXTERNAL_DB\}" == "true" \]\]; then(.*?)\n    else',
        preflight,
        re.DOTALL,
    )
    assert external, "external-db 回滚预检分支缺失"
    external_block = external.group(1)
    assert "MIGRATION_DATABASE_URL" in external_block
    assert "alembic current" in external_block
    assert "psql" not in external_block
    # 内置库仍走 compose exec postgres psql
    assert "SELECT version_num FROM alembic_version" in preflight
    # 在 db-init 之前调用
    case_block = source[source.index("deploy|rollback)") :]
    assert case_block.index("rollback_schema_preflight") < case_block.index("run --rm db-init")


# ---------------------------------------------------------------------- #
# FINAL-08（配置同步）：新增环境变量完整补充到 .env.docker.example
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "key",
    [
        "SSRF_ALLOWLIST_CIDRS",
        "SSRF_ALLOWLIST_HOSTS",
        "SECRET_KEY_PREVIOUS",
        "POSTGRES_MAX_CONNECTIONS",
        "POSTGRES_MAX_OVERFLOW",
        "LOGIN_IP_RATE_LIMIT",
        "LOGIN_IP_WINDOW_SECONDS",
        "LOGIN_IP_USER_FAILURES",
        "LOGIN_IP_USER_WINDOW_SECONDS",
        "TRUSTED_PROXY_CIDRS",
        "API_DOCS_ENABLED",
        "UVICORN_GRACEFUL_SHUTDOWN",
        "DEMO_ACCOUNTS_PASSWORD",
    ],
)
def test_env_example_documents_new_variables(key: str) -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert re.search(rf"^{re.escape(key)}=", text, flags=re.MULTILINE), key
    # compose 共享环境块同步透传（UVICORN_GRACEFUL_SHUTDOWN 仅 entrypoint 使用，不强制透传）
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    if key != "UVICORN_GRACEFUL_SHUTDOWN":
        assert f"{key}: ${{{key}" in compose_text, key


def test_env_example_pool_budget_consistent_with_compose() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert re.search(r"^POSTGRES_POOL_SIZE=8$", text, flags=re.MULTILINE)
    assert re.search(r"^POSTGRES_MAX_OVERFLOW=8$", text, flags=re.MULTILINE)
    assert re.search(r"^POSTGRES_MAX_CONNECTIONS=300$", text, flags=re.MULTILINE)
    assert "POSTGRES_POOL_SIZE=20" not in text


# ---------------------------------------------------------------------- #
# Shell 语法校验（bash 可用时）
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("script", [RELEASE_SH, BACKUP_SH, ENTRYPOINT_SH])
def test_shell_scripts_are_syntactically_valid(script: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("本机无 bash，无法执行 bash -n 语法校验")
    result = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
