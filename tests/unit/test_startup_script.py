"""Tests for the production container entrypoint (`docker/start.sh`).

These assert against the real script on disk, so drift between the script and
the documented startup contract fails the suite instead of passing against a
stale copy embedded in the test.
"""

import os
import subprocess
from pathlib import Path

import pytest

START_SCRIPT = Path(__file__).resolve().parents[2] / "docker" / "start.sh"


@pytest.fixture(scope="module")
def content() -> str:
    return START_SCRIPT.read_text(encoding="utf-8")


def _extract_rotate_log(content: str) -> str:
    """Return the `rotate_log() { ... }` block from the script text.

    The block runs from the function header to the closing brace in column 0.
    """
    lines = content.split("\n")
    start = next(i for i, line in enumerate(lines) if line.startswith("rotate_log() {"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start : end + 1])


def _run_rotate_log(
    content: str, workdir: Path, target: Path, max_bytes: int | str
) -> subprocess.CompletedProcess:
    """Run the real rotate_log() under `set -e` in a stub script.

    `workdir` must be writable (the stub script is written there); `target`
    is the log file passed to rotate_log and may live in a read-only dir.
    """
    script = workdir / "rotate_stub.sh"
    script.write_text(
        "\n".join(
            [
                "#!/bin/bash",
                "set -e",
                'log() { echo "[stub] $1"; }',
                "",
                _extract_rotate_log(content),
                "",
                f"LOG_ROTATE_MAX_BYTES={max_bytes}",
                'rotate_log "$1"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(script), str(target)],
        capture_output=True,
        text=True,
        timeout=30,
    )


class TestStartupScript:
    def test_script_exists_and_is_executable(self):
        assert START_SCRIPT.is_file(), f"{START_SCRIPT} is missing"
        assert START_SCRIPT.stat().st_mode & 0o111, "start.sh must be executable"

    def test_structure(self, content):
        assert content.startswith("#!/bin/bash")
        assert "set -e" in content
        assert "cleanup()" in content
        assert "trap cleanup SIGTERM SIGINT" in content
        assert "Starting WhatsApp Bridge" in content
        assert "Starting FastAPI application" in content
        assert "Waiting for services to fully initialize" in content
        assert "Initiating auto-reconnection" in content

    def test_schema_is_applied_by_alembic_only(self, content):
        assert "alembic upgrade head" in content
        assert "create_all" not in content

    def test_startup_sequence_order(self, content):
        lines = content.split("\n")
        bridge_start_idx = api_start_idx = restore_all_idx = None

        for i, line in enumerate(lines):
            if "Starting WhatsApp Bridge" in line:
                bridge_start_idx = i
            elif "Starting FastAPI application" in line:
                api_start_idx = i
            elif "Initiating auto-reconnection" in line:
                restore_all_idx = i

        assert bridge_start_idx is not None
        assert api_start_idx is not None
        assert restore_all_idx is not None
        assert bridge_start_idx < api_start_idx < restore_all_idx

    def test_migrations_run_before_services_start(self, content):
        assert content.index("alembic upgrade head") < content.index("node bridge.js")

    def test_initialization_delay(self, content):
        assert "sleep 5" in content
        assert "Waiting for services to fully initialize" in content

    def test_health_checks(self, content):
        assert "curl -sf http://localhost:3000/health" in content
        assert "curl -sf http://localhost:${PORT:-9876}/health" in content
        assert "for i in {1..30}" in content

    def test_error_handling(self, content):
        assert "exit 1" in content
        assert "2>/dev/null || true" in content
        assert "cleanup()" in content

    def test_environment_variables(self, content):
        assert "${DEBUG}" in content
        assert "${PORT:-9876}" in content
        assert "export PYTHONPATH=/app:$PYTHONPATH" in content

    def test_session_path_is_configurable_and_defaults_to_volume(self, content):
        assert (
            'export WHATSAPP_SESSION_PATH="${WHATSAPP_SESSION_PATH:-/app/whatsapp_sessions}"'
            in content
        )
        assert 'mkdir -p "${WHATSAPP_SESSION_PATH}"' in content
        assert "mkdir -p /app/logs" in content

    def test_restore_is_triggered_by_supervisor_not_bridge_startup(self, content):
        assert 'export RESTORE_ON_START="${RESTORE_ON_START:-0}"' in content
        assert "curl -X POST http://localhost:3000/restore-all" in content

    def test_process_monitoring(self, content):
        assert 'kill -0 "$BRIDGE_PID"' in content
        assert 'kill -0 "$API_PID"' in content
        assert "while true; do" in content
        assert "sleep 30" in content

    def test_restart_logic(self, content):
        assert "WhatsApp Bridge died, restarting" in content
        assert "FastAPI died, restarting" in content
        assert "BRIDGE_PID=$!" in content
        assert "API_PID=$!" in content

    def test_bridge_logs_tee_keeps_node_pid(self, content):
        """Process substitution keeps $! as node — unlike `node | tee`."""
        assert "tee -a /app/logs/bridge.log" in content
        assert "node bridge.js > >(tee -a /app/logs/bridge.log) 2>&1 &" in content
        assert "node bridge.js > /app/logs/bridge.log 2>&1 &" not in content
        assert "node bridge.js 2>&1 | tee" not in content

    def test_logging(self, content):
        assert "log() {" in content
        assert 'echo "[$(date' in content

        for message in (
            "Checking database connection",
            "Running database migrations",
            "Starting WhatsApp Bridge",
            "Starting FastAPI application",
            "All services are running",
            "Initiating auto-reconnection",
        ):
            assert message in content, f"Log message '{message}' not found"

    def test_signal_handling(self, content):
        assert "trap cleanup SIGTERM SIGINT" in content
        assert 'kill -TERM "$BRIDGE_PID"' in content
        assert 'kill -TERM "$API_PID"' in content

    def test_debug_mode_handling(self, content):
        assert 'if [ "${DEBUG}" = "true" ]; then' in content
        assert "--reload" in content
        assert "python debug_imports.py" in content

    def test_port_handling(self, content):
        assert "http://localhost:${PORT:-9876}/health" in content
        assert "--port ${PORT:-9876}" in content

    def test_restore_all_runs_after_api_is_ready(self, content):
        lines = content.split("\n")
        api_ready_idx = restore_all_idx = None

        for i, line in enumerate(lines):
            if "FastAPI is ready!" in line:
                api_ready_idx = i
            elif "curl -X POST http://localhost:3000/restore-all" in line:
                restore_all_idx = i

        assert api_ready_idx is not None
        assert restore_all_idx is not None
        assert api_ready_idx < restore_all_idx


class TestRotateLogHelper:
    """Content assertions for the copy-truncate rotation in start.sh."""

    def test_rotate_log_helper_is_defined(self, content):
        assert "rotate_log() {" in content

    def test_rotation_is_copy_truncate_not_rename(self, content):
        # Writers hold an open fd on the log, so it must be copied then
        # truncated in place — renaming would orphan the writer's fd.
        func = _extract_rotate_log(content)
        assert 'cp "$file" "$file.1"' in func
        assert ': > "$file"' in func
        assert "mv " not in func

    def test_threshold_is_env_overridable(self, content):
        func = _extract_rotate_log(content)
        assert '"${LOG_ROTATE_MAX_BYTES:-20971520}"' in func

    def test_size_check_is_portable_wc(self, content):
        func = _extract_rotate_log(content)
        assert "wc -c <" in func
        assert "stat -c" not in func
        assert "stat -f" not in func

    def test_fallible_commands_are_guarded_against_set_e(self, content):
        func = _extract_rotate_log(content)
        assert 'if ! size=$(wc -c < "$file" 2>/dev/null)' in func
        assert 'if ! cp "$file" "$file.1"' in func
        assert 'if ! : > "$file"' in func
        assert '[ "$((size))" -gt "$max_bytes" ] 2>/dev/null || return 0' in func

    def test_called_for_both_log_files(self, content):
        # Once before the services start, once inside the supervisor loop.
        assert content.count("rotate_log /app/logs/api.log") == 2
        assert content.count("rotate_log /app/logs/bridge.log") == 2

    def test_called_before_services_start(self, content):
        mkdir_idx = content.index("mkdir -p /app/logs")
        bridge_start_idx = content.index("node bridge.js")
        for call in ("rotate_log /app/logs/api.log", "rotate_log /app/logs/bridge.log"):
            assert mkdir_idx < content.index(call) < bridge_start_idx

    def test_called_inside_supervisor_loop(self, content):
        loop_start = content.index("while true; do")
        loop_end = content.index("sleep 30", loop_start)
        loop_body = content[loop_start:loop_end]
        assert "rotate_log /app/logs/api.log" in loop_body
        assert "rotate_log /app/logs/bridge.log" in loop_body


class TestRotateLogBehaviour:
    """Run the extracted rotate_log() under `set -e` with bash."""

    def test_file_above_threshold_is_rotated(self, content, tmp_path):
        target = tmp_path / "api.log"
        payload = "x" * 4096
        target.write_text(payload, encoding="utf-8")

        result = _run_rotate_log(content, tmp_path, target, max_bytes=1024)

        assert result.returncode == 0, result.stderr
        assert (tmp_path / "api.log.1").read_text(encoding="utf-8") == payload
        assert target.read_text(encoding="utf-8") == ""

    def test_file_below_threshold_is_untouched(self, content, tmp_path):
        target = tmp_path / "api.log"
        target.write_text("small", encoding="utf-8")

        result = _run_rotate_log(content, tmp_path, target, max_bytes=1024)

        assert result.returncode == 0, result.stderr
        assert target.read_text(encoding="utf-8") == "small"
        assert not (tmp_path / "api.log.1").exists()

    def test_previous_generation_is_overwritten(self, content, tmp_path):
        target = tmp_path / "bridge.log"
        payload = "y" * 4096
        target.write_text(payload, encoding="utf-8")
        (tmp_path / "bridge.log.1").write_text("ancient", encoding="utf-8")

        result = _run_rotate_log(content, tmp_path, target, max_bytes=1024)

        assert result.returncode == 0, result.stderr
        assert (tmp_path / "bridge.log.1").read_text(encoding="utf-8") == payload
        generations = [p.name for p in tmp_path.glob("bridge.log.*")]
        assert generations == ["bridge.log.1"]

    def test_non_numeric_max_bytes_warns_and_skips(self, content, tmp_path):
        # A typo like "20MB" must not silently disable rotation: the helper
        # warns through log(), leaves the file alone, and still exits 0 so
        # the supervisor loop survives under `set -e`.
        target = tmp_path / "api.log"
        payload = "x" * 4096
        target.write_text(payload, encoding="utf-8")

        result = _run_rotate_log(content, tmp_path, target, max_bytes="not-a-number")

        assert result.returncode == 0, result.stderr
        assert "LOG_ROTATE_MAX_BYTES" in result.stdout
        assert "not-a-number" in result.stdout
        assert target.read_text(encoding="utf-8") == payload
        assert not (tmp_path / "api.log.1").exists()

    def test_failed_rotation_does_not_abort(self, content, tmp_path):
        # An unwritable directory makes the copy fail; with `set -e` the
        # script must still exit 0 so the supervisor loop would continue.
        logdir = tmp_path / "logs"
        logdir.mkdir()
        target = logdir / "api.log"
        payload = "z" * 4096
        target.write_text(payload, encoding="utf-8")
        os.chmod(logdir, 0o555)
        try:
            result = _run_rotate_log(content, tmp_path, target, max_bytes=1024)
        finally:
            os.chmod(logdir, 0o755)

        assert result.returncode == 0, result.stderr
        assert target.read_text(encoding="utf-8") == payload
        assert not (logdir / "api.log.1").exists()
