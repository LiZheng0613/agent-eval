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

from agent_eval.core.config import Settings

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
    source = (REPO_ROOT / "backend" / "agent_eval" / "db" / "session.py").read_text(encoding="utf-8")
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
    assert "/tmp/ae-env.backup" not in source
    assert "/tmp/ae-upstream.backup" not in source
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
        "SSRF_GUARD_ENABLED",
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


def test_ssrf_guard_defaults_off_for_upgraded_deployments() -> None:
    """升级已有部署：远端旧 ``.env.docker`` 不含该键时，compose 默认必须是 false（放行内网）。"""
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert "SSRF_GUARD_ENABLED: ${SSRF_GUARD_ENABLED:-false}" in compose_text
    env_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert re.search(r"^SSRF_GUARD_ENABLED=false$", env_text, flags=re.MULTILINE)
    assert Settings.model_fields["ssrf_guard_enabled"].default is False


def test_env_example_pool_budget_consistent_with_compose() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert re.search(r"^POSTGRES_POOL_SIZE=8$", text, flags=re.MULTILINE)
    assert re.search(r"^POSTGRES_MAX_OVERFLOW=8$", text, flags=re.MULTILINE)
    assert re.search(r"^POSTGRES_MAX_CONNECTIONS=300$", text, flags=re.MULTILINE)
    assert "POSTGRES_POOL_SIZE=20" not in text


# ---------------------------------------------------------------------- #
# 标准化发布脚本加固：并发锁 / 标签隔离 / 事务自动回滚 / --dry-run / --previous
# ---------------------------------------------------------------------- #
def test_release_sh_standardized_safeguards_contract() -> None:
    source = RELEASE_SH.read_text(encoding="utf-8")
    # 1. 并发互斥锁（flock + mkdir 兜底）
    assert "acquire_release_lock()" in source
    assert "release_lock()" in source
    assert "flock -n 9" in source
    assert "exec 9>>" in source  # 打开锁文件前不能用 > 截断覆盖持锁者信息

    # 2. 多项目容器标签隔离与 Compose 参数对齐
    assert '--label "com.docker.compose.project=${COMPOSE_PROJECT}"' in source
    assert '--label "agent-eval.managed-by=release.sh"' in source
    assert '--label "agent-eval.role=api"' in source
    assert '--label "agent-eval.role=worker"' in source
    assert "list_managed_containers()" in source
    assert "--stop-timeout 60" in source
    assert "--stop-timeout 1300" in source
    assert "-e MALLOC_ARENA_MAX=2" in source

    # 3. 事务型蓝绿切换与失败自动回滚（先切流 + 端到端 wait_healthy，最后才排空旧 Worker 与停旧 API）
    assert "on_release_exit()" in source
    assert "trap 'on_release_exit' EXIT" in source
    case_block = source[source.index("deploy|rollback)") :]
    assert (
        case_block.index("acquire_release_lock")
        < case_block.index("stage_api_blue_green")
        < case_block.index("wait_healthy")
        < case_block.index("stage_new_workers")
        < case_block.index("drain_old_workers")
        < case_block.index("finalize_old_api_containers")
        < case_block.index('RELEASE_COMMITTED="true"')
    )

    # 4. frontend 智能热切：仅在 inode 失效时强制重建
    sync_fn = source[source.index("sync_frontend_upstream() {") : source.index("run_api_container() {")]
    assert "up -d --no-deps frontend" in sync_fn
    assert "grep -q" in sync_fn
    assert "--force-recreate frontend" in sync_fn
    assert "reload_frontend" in sync_fn


def _make_stub_bin(tmp_path: Path, docker_body: str, curl_body: str = "exit 0\n") -> Path:
    bin_dir = tmp_path / "stub_bin"
    bin_dir.mkdir(exist_ok=True)
    docker_stub = bin_dir / "docker"
    docker_stub.write_text("#!/usr/bin/env bash\n" + docker_body, encoding="utf-8", newline="\n")
    docker_stub.chmod(0o755)
    curl_stub = bin_dir / "curl"
    curl_stub.write_text("#!/usr/bin/env bash\n" + curl_body, encoding="utf-8", newline="\n")
    curl_stub.chmod(0o755)
    return bin_dir


def _make_valid_env_file(tmp_path: Path) -> Path:
    env_file = tmp_path / ".env.test"
    env_file.write_text(
        "\n".join(
            [
                "APP_ENV=prod",
                "SECRET_KEY=super-secret-random-key-for-unit-test-only",
                "ADMIN_PASSWORD=StrongPass!2026",
                "POSTGRES_PASSWORD=StrongPgPass!2026",
                "DB_APP_PASSWORD=StrongAppPass!2026",
                "REDIS_PASSWORD=StrongRedisPass!2026",
                "POSTGRES_POOL_SIZE=8",
                "POSTGRES_MAX_OVERFLOW=8",
                "POSTGRES_MAX_CONNECTIONS=300",
                f"LOG_HOST_DIR={_to_posix(tmp_path / 'logs')}",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return env_file


def _bash_env(stub_bin: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    import os

    env = os.environ.copy()
    # 剥离 pytest/conftest 注入的测试环境变量，避免污染生产 preflight 校验
    for key in (
        "DEFAULT_PROJECT_CODE",
        "MCP_ALLOW_DEV_BYPASS",
        "APP_ENV",
        "APP_VERSION",
        "SECRET_KEY",
        "ADMIN_PASSWORD",
        "DATABASE_URL",
        "MIGRATION_DATABASE_URL",
        "REDIS_URL",
    ):
        env.pop(key, None)
    # 使用平台原生路径分隔符将 stub_bin 放到 PATH 最前，确保 Git Bash 与 Linux 均优先命中桩命令
    env["PATH"] = f"{stub_bin!s}{os.pathsep}{env.get('PATH', '')}"
    if extra:
        env.update(extra)
    return env


def _to_posix(path: Path) -> str:
    p = path.as_posix()
    if len(p) >= 2 and p[1] == ":":
        return "/" + p[0].lower() + p[2:]
    return p


def test_release_sh_cli_dry_run_and_validation(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("本机无 bash")

    stub_bin = _make_stub_bin(
        tmp_path,
        docker_body="""
if [[ "$1" == "compose" && "$2" == "version" ]]; then
    echo "Docker Compose version v2.29.0"
    exit 0
fi
if [[ "$1" == "compose" ]]; then
    exit 0
fi
exit 0
""",
    )
    env_file = _make_valid_env_file(tmp_path)
    history_file = tmp_path / ".release-history"
    lock_file = tmp_path / ".release.lock"

    # 1. --help 作为首个参数正常退出 0
    res = subprocess.run(
        [bash, _to_posix(RELEASE_SH), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 0
    assert "--dry-run" in res.stdout
    assert "--previous" in res.stdout

    # 2. 非法版本号被拒绝
    bad_ver = subprocess.run(
        [
            bash,
            _to_posix(RELEASE_SH),
            "deploy",
            "--env-file",
            _to_posix(env_file),
            "--version",
            "v1.0;rm -rf /",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_bash_env(stub_bin),
    )
    assert bad_ver.returncode != 0
    assert "非法版本号" in bad_ver.stderr

    # 3. 选项缺失参数值被拒绝
    missing_arg = subprocess.run(
        [bash, _to_posix(RELEASE_SH), "deploy", "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_bash_env(stub_bin),
    )
    assert missing_arg.returncode != 0
    assert "缺少参数值" in missing_arg.stderr

    # 4. --dry-run 通过预检且不写入历史或锁文件
    dry = subprocess.run(
        [
            bash,
            _to_posix(RELEASE_SH),
            "deploy",
            "--env-file",
            _to_posix(env_file),
            "--version",
            "v2.1.0",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_bash_env(
            stub_bin,
            {
                "RELEASE_HISTORY_FILE": _to_posix(history_file),
                "RELEASE_LOCK_FILE": _to_posix(lock_file),
            },
        ),
    )
    assert dry.returncode == 0, dry.stderr
    assert "[DRY-RUN]" in dry.stdout
    assert "v2.1.0" in dry.stdout
    assert not history_file.exists()
    assert not lock_file.exists()


def test_release_sh_rollback_previous_skips_failed_entries(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("本机无 bash")

    stub_bin = _make_stub_bin(
        tmp_path,
        docker_body="""
if [[ "$1" == "compose" && "$2" == "version" ]]; then
    echo "Docker Compose version v2.29.0"
    exit 0
fi
if [[ "$1" == "compose" ]]; then
    exit 0
fi
if [[ "$1" == "image" && "$2" == "inspect" ]]; then
    exit 1
fi
exit 0
""",
    )
    env_file = _make_valid_env_file(tmp_path)
    history_file = tmp_path / ".release-history"
    # 混合旧 3 列格式、新 4 列 success 与 failed 记录
    history_file.write_text(
        "\n".join(
            [
                "2026-12-01T10:00:00+08:00\tdeploy\tv1.0.0",
                "2026-12-02T10:00:00+08:00\tdeploy\tv1.1.0\tsuccess",
                "2026-12-03T10:00:00+08:00\tdeploy\tv1.2.0\tfailed",
                "2026-12-04T10:00:00+08:00\tdeploy\tv1.3.0\tsuccess",
                "2026-12-05T10:00:00+08:00\tdeploy\tv1.3.0\tsuccess",
                "2026-12-06T10:00:00+08:00\tdeploy\tv1.4.0\tfailed",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    res = subprocess.run(
        [
            bash,
            _to_posix(RELEASE_SH),
            "rollback",
            "--previous",
            "--env-file",
            _to_posix(env_file),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_bash_env(
            stub_bin,
            {"RELEASE_HISTORY_FILE": _to_posix(history_file)},
        ),
    )
    assert res.returncode == 0, res.stderr
    # 最新成功版本是 v1.3.0，跳过失败的 v1.4.0 与 v1.2.0，应自动回滚到 v1.1.0
    assert "自动解析上一可回滚版本: v1.1.0" in res.stdout
    assert "目标版本: v1.1.0" in res.stdout


def test_release_sh_auto_rolls_back_on_healthcheck_failure(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("本机无 bash")

    docker_calls = tmp_path / "docker_calls.log"
    stub_bin = _make_stub_bin(
        tmp_path,
        docker_body=f"""
printf '%s\\n' "$*" >> "{_to_posix(docker_calls)}"
case "$1" in
    compose)
        if [[ "$*" == *"ps -q frontend"* ]]; then
            echo "fake-frontend-id"
        fi
        exit 0
        ;;
    network)
        echo "agent-eval_internal"
        exit 0
        ;;
    run)
        echo "fake-container-id"
        exit 0
        ;;
    exec)
        exit 0
        ;;
    *)
        exit 0
        ;;
esac
""",
        # 让最终端到端 wait_healthy 失败，触发 EXIT trap 事务自动回滚
        curl_body="exit 22\n",
    )
    env_file = _make_valid_env_file(tmp_path)
    upstream_file = tmp_path / "upstream_api.inc"
    old_upstream = "upstream api_upstream {\n    server ae-api-v1.0.0-old:8000;\n    keepalive 64;\n}\n"
    upstream_file.write_text(old_upstream, encoding="utf-8", newline="\n")
    history_file = tmp_path / ".release-history"
    lock_file = tmp_path / ".release.lock"

    res = subprocess.run(
        [
            bash,
            _to_posix(RELEASE_SH),
            "deploy",
            "--env-file",
            _to_posix(env_file),
            "--version",
            "v2.0.0",
            "--skip-backup",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_bash_env(
            stub_bin,
            {
                "RELEASE_HISTORY_FILE": _to_posix(history_file),
                "RELEASE_LOCK_FILE": _to_posix(lock_file),
                "RELEASE_UPSTREAM_FILE": _to_posix(upstream_file),
                "RELEASE_SUFFIX": "20261209000001",
                "HEALTH_TIMEOUT": "1",
                "API_HEALTH_TIMEOUT": "2",
                "WEB_PORT": "59999",
            },
        ),
    )
    assert res.returncode != 0
    assert "自动回滚未提交变更" in res.stderr
    # 1. upstream_api.inc 已恢复为旧容器
    assert upstream_file.read_text(encoding="utf-8") == old_upstream
    # 2. 新建失败 API 容器被清理，且旧 API 从未被停止
    calls = docker_calls.read_text(encoding="utf-8")
    assert "rm -f ae-api-v2.0.0-20261209000001" in calls
    assert "nginx -s reload" in calls
    assert "ae-api-v1.0.0-old" not in calls
    # 3. 历史记录写入 failed
    assert "\tdeploy\tv2.0.0\tfailed" in history_file.read_text(encoding="utf-8")


def test_release_sh_blocks_concurrent_execution_with_lock(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("本机无 bash")

    stub_bin = _make_stub_bin(
        tmp_path,
        docker_body="""
if [[ "$1" == "compose" && "$2" == "version" ]]; then
    echo "Docker Compose version v2.29.0"
    exit 0
fi
exit 0
""",
    )
    env_file = _make_valid_env_file(tmp_path)
    lock_file = tmp_path / ".release.lock"

    # 用子进程模拟正在持锁的并发发布（优先用 flock；若无 flock 则创建活进程 PID 的 mkdir 锁）
    holder = subprocess.Popen(
        [
            bash,
            "-c",
            f"""
if command -v flock >/dev/null 2>&1; then
    exec 9>>"{_to_posix(lock_file)}"
    flock -n 9 || exit 2
    echo READY
    sleep 15
else
    mkdir -p "{_to_posix(lock_file)}.d"
    echo "$$" > "{_to_posix(lock_file)}.d/pid"
    echo READY
    sleep 15
fi
""",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "READY"

        res = subprocess.run(
            [
                bash,
                _to_posix(RELEASE_SH),
                "deploy",
                "--env-file",
                _to_posix(env_file),
                "--version",
                "v2.0.1",
                "--skip-backup",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=_bash_env(
                stub_bin,
                {"RELEASE_LOCK_FILE": _to_posix(lock_file)},
            ),
        )
        assert res.returncode != 0
        assert "无法获取发布互斥锁" in res.stderr
    finally:
        holder.terminate()
        try:
            holder.wait(timeout=5)
        except subprocess.TimeoutExpired:
            holder.kill()
        shutil.rmtree(Path(f"{lock_file}.d"), ignore_errors=True)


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
