"""Startup regression tests with temporary configuration and a fake web process."""
import sys
from pathlib import Path
from subprocess import Popen as original_popen
from unittest.mock import Mock

from scripts import bootstrap


def test_bootstrap_port_precedence(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap, "ROOT", tmp_path)
    monkeypatch.setattr(bootstrap, "ensure_runtime", lambda: Path(sys.executable))
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    process = Mock()
    process.wait.return_value = 0
    popen = Mock(return_value=process)

    def launch(command, *args, **kwargs):
        if "-c" in command:
            return original_popen(command, *args, **kwargs)
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(bootstrap.subprocess, "Popen", launch)

    (tmp_path / ".env").write_text("PORT=8123\n", encoding="utf-8")
    assert bootstrap.main(["--no-open"]) == 0
    assert popen.call_args.args[0][-2:] == ["--port", "8123"]
    monkeypatch.setenv("PORT", "8124")
    assert bootstrap.main(["--no-open"]) == 0
    assert popen.call_args.args[0][-2:] == ["--port", "8124"]
    assert bootstrap.main(["--no-open", "--port", "8125"]) == 0
    assert popen.call_args.args[0][-2:] == ["--port", "8125"]
