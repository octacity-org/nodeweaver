"""Tests for the CBM command-line client, with a fake executable (CBM is not installed in CI)."""

import sys
import textwrap
from pathlib import Path

import pytest

from nodeweaver.backends import cbm_client
from nodeweaver.backends.cbm_client import ENV_VAR, CbmClient, CbmError, find_executable

# The fake reads and writes bytes and decodes them as UTF-8 itself, so the
# tests check that the client really sends and reads UTF-8 (the default text
# encoding on Windows is not UTF-8).
ECHO_SCRIPT = """
    import json, os, sys
    args = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    cache_dir = os.environ.get("CBM_CACHE_DIR")
    result = {
        "argv": sys.argv[1:],
        "args": args,
        "cache_dir": cache_dir,
        "cache_dir_exists": cache_dir is not None and os.path.isdir(cache_dir),
    }
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
"""


def make_fake(tmp_path: Path, body: str) -> list[str]:
    """Write a fake CBM script and return the command that runs it."""
    script = tmp_path / "fake_cbm.py"
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return [sys.executable, str(script)]


def version_script(output: str) -> str:
    return f"print({output!r})"


# --- run_tool ------------------------------------------------------------------


def test_run_tool_sends_args_on_stdin_and_parses_stdout(tmp_path):
    with CbmClient(make_fake(tmp_path, ECHO_SCRIPT)) as cbm:
        result = cbm.run_tool("search_graph", {"name_pattern": "main", "limit": 5})
        assert result == {
            "argv": ["cli", "search_graph"],
            "args": {"name_pattern": "main", "limit": 5},
            "cache_dir": cbm.cache_dir,
            "cache_dir_exists": True,
        }


def test_run_tool_without_args_sends_empty_object(tmp_path):
    with CbmClient(make_fake(tmp_path, ECHO_SCRIPT)) as cbm:
        assert cbm.run_tool("list_projects")["args"] == {}


def test_run_tool_round_trips_utf8(tmp_path):
    args = {"query": "ğüşİçö → 日本"}
    with CbmClient(make_fake(tmp_path, ECHO_SCRIPT)) as cbm:
        assert cbm.run_tool("search_code", args)["args"] == args


def test_non_zero_exit_raises_with_exit_code_and_stderr(tmp_path):
    fake = make_fake(
        tmp_path,
        """
        import sys
        sys.stderr.write("first line\\nproject not found\\n")
        sys.exit(3)
        """,
    )
    with CbmClient(fake) as cbm, pytest.raises(CbmError) as excinfo:
        cbm.run_tool("search_graph", {})
    message = str(excinfo.value)
    assert "exited with code 3" in message
    assert "project not found" in message


def test_only_the_end_of_stderr_is_kept(tmp_path):
    fake = make_fake(
        tmp_path,
        """
        import sys
        sys.stderr.write("x" * 10000 + "END")
        sys.exit(1)
        """,
    )
    with CbmClient(fake) as cbm, pytest.raises(CbmError) as excinfo:
        cbm.run_tool("search_graph")
    message = str(excinfo.value)
    assert message.endswith("END")
    assert len(message) < 10000


def test_invalid_json_raises(tmp_path):
    with CbmClient(make_fake(tmp_path, "print('not json')")) as cbm:
        with pytest.raises(CbmError, match="not valid JSON"):
            cbm.run_tool("search_graph")


def test_timeout_raises(tmp_path):
    fake = make_fake(tmp_path, "import time; time.sleep(30)")
    with CbmClient(fake, timeout=0.5) as cbm, pytest.raises(CbmError, match="timed out"):
        cbm.run_tool("index_repository")


def test_missing_executable_raises(tmp_path):
    with CbmClient([str(tmp_path / "missing")]) as cbm:
        with pytest.raises(CbmError, match="not found"):
            cbm.run_tool("search_graph")


# --- version -------------------------------------------------------------------


@pytest.mark.parametrize("version", ["2.0.1", "2.0.9", "2.0.10"])
def test_supported_version(tmp_path, version):
    fake = make_fake(tmp_path, version_script(f"codebase-memory-mcp {version}"))
    with CbmClient(fake) as cbm:
        assert cbm.version() == version


def test_version_is_called_with_version_flag(tmp_path):
    fake = make_fake(
        tmp_path,
        """
        import sys
        assert sys.argv[1:] == ["--version"], sys.argv
        print("codebase-memory-mcp 2.0.1")
        """,
    )
    with CbmClient(fake) as cbm:
        assert cbm.version() == "2.0.1"


@pytest.mark.parametrize("version", ["2.0.0", "2.1.0", "1.9.9", "3.0.0"])
def test_unsupported_version_raises(tmp_path, version):
    fake = make_fake(tmp_path, version_script(f"codebase-memory-mcp {version}"))
    with CbmClient(fake) as cbm, pytest.raises(CbmError) as excinfo:
        cbm.version()
    message = str(excinfo.value)
    assert version in message
    assert ">=2.0.1,<2.1" in message


def test_unparsable_version_raises(tmp_path):
    fake = make_fake(tmp_path, version_script("something else 1.2"))
    with CbmClient(fake) as cbm, pytest.raises(CbmError, match="unexpected output"):
        cbm.version()


# --- temporary index directory -------------------------------------------------


def test_close_removes_cache_dir(tmp_path):
    cbm = CbmClient(make_fake(tmp_path, ECHO_SCRIPT))
    cache_dir = Path(cbm.cache_dir)
    assert cache_dir.is_dir()
    cbm.close()
    assert not cache_dir.exists()


def test_context_manager_removes_cache_dir(tmp_path):
    with CbmClient(make_fake(tmp_path, ECHO_SCRIPT)) as cbm:
        cache_dir = Path(cbm.cache_dir)
        assert cache_dir.is_dir()
    assert not cache_dir.exists()


def test_each_client_has_its_own_cache_dir(tmp_path):
    fake = make_fake(tmp_path, ECHO_SCRIPT)
    with CbmClient(fake) as first, CbmClient(fake) as second:
        assert first.cache_dir != second.cache_dir


# --- find_executable -----------------------------------------------------------


def test_env_var_takes_precedence_over_path(tmp_path, monkeypatch):
    binary = tmp_path / "cbm-bin"
    binary.write_text("", encoding="utf-8")
    monkeypatch.setenv(ENV_VAR, str(binary))
    monkeypatch.setattr(cbm_client.shutil, "which", lambda name: "/elsewhere/codebase-memory-mcp")
    assert find_executable() == str(binary)


def test_env_var_pointing_to_missing_file_raises(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "missing"))
    monkeypatch.setattr(cbm_client.shutil, "which", lambda name: "/elsewhere/codebase-memory-mcp")
    with pytest.raises(CbmError, match=ENV_VAR):
        find_executable()


def test_falls_back_to_path(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.setattr(
        cbm_client.shutil,
        "which",
        lambda name: f"/usr/local/bin/{name}" if name == "codebase-memory-mcp" else None,
    )
    assert find_executable() == "/usr/local/bin/codebase-memory-mcp"


def test_empty_env_var_falls_back_to_path(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "")
    monkeypatch.setattr(cbm_client.shutil, "which", lambda name: "/usr/local/bin/cbm")
    assert find_executable() == "/usr/local/bin/cbm"


def test_not_found_anywhere_raises(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.setattr(cbm_client.shutil, "which", lambda name: None)
    with pytest.raises(CbmError, match="not found"):
        find_executable()


def test_client_without_command_uses_find_executable(tmp_path, monkeypatch):
    binary = tmp_path / "cbm-bin"
    binary.write_text("", encoding="utf-8")
    monkeypatch.setenv(ENV_VAR, str(binary))
    with CbmClient() as cbm:
        assert cbm.command == [str(binary)]


def test_client_without_command_and_no_executable_raises(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.setattr(cbm_client.shutil, "which", lambda name: None)
    with pytest.raises(CbmError):
        CbmClient()
