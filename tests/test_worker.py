"""ArgoWorker 的环境装配契约。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import argo_cli
from argo_cli import build_env, sanitize_no_proxy
from worker import ArgoWorker


def _worker(**kwargs) -> ArgoWorker:
    base = {
        "python_path": "python",
        "argo_dir": r"C:\argo-root",
        "argo_env_file": r"C:\argo-root\env",
        "temp_image_root": r"C:\argo-temp",
    }
    base.update(kwargs)
    return ArgoWorker(**base)


def test_build_env_drops_safepath_and_prepends_module_roots(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    monkeypatch.setenv("PYTHONPATH", r"C:\host-site-packages")

    env = _worker(temp_image_root=str(tmp_path))._build_env()

    assert "PYTHONSAFEPATH" not in env
    roots = env["PYTHONPATH"].split(os.pathsep)
    assert roots[0] == str(Path(r"C:\argo-root") / "scripts")
    assert roots[1] == r"C:\argo-root"
    assert r"C:\host-site-packages" in roots


def test_build_env_without_existing_pythonpath(monkeypatch, tmp_path):
    monkeypatch.delenv("PYTHONPATH", raising=False)

    env = _worker(temp_image_root=str(tmp_path))._build_env()

    assert env["PYTHONPATH"] == os.pathsep.join(
        [str(Path(r"C:\argo-root") / "scripts"), r"C:\argo-root"]
    )
    assert env["ARGO_IMAGE_LOCAL_ROOTS"] == str(tmp_path)
    assert env["ARGO_ENV_FILE"] == r"C:\argo-root\env"


def test_sanitize_no_proxy_drops_ipv6_loopback():
    assert sanitize_no_proxy("127.0.0.1,localhost,[::1]") == "127.0.0.1,localhost"
    assert sanitize_no_proxy("[::1]") == ""
    assert sanitize_no_proxy("") == ""


def test_workers_and_cli_share_isolated_engine_specs(tmp_path, monkeypatch):
    monkeypatch.setenv("ARGO_USER_ENGINES_DIR", "global")
    cli = build_env()
    worker = _worker(temp_image_root=tmp_path)._build_env()
    folder = Path(cli["ARGO_USER_ENGINES_DIR"])
    assert worker["ARGO_USER_ENGINES_DIR"] == str(folder)
    assert cli["ARGO_NO_DAEMON"] == worker["ARGO_NO_DAEMON"] == "1"
    assert os.environ["ARGO_USER_ENGINES_DIR"] == "global"
    assert {p.stem for p in folder.glob("*.yaml") if p.read_text().strip() == "enabled: false"} == {
        "twitter",
        "twitter_cli",
        "x_nitter",
        "fxtwitter",
    }


def test_incomplete_overrides_prevent_launch(monkeypatch, tmp_path):
    monkeypatch.setattr(argo_cli, "_OVERRIDE_DIR", tmp_path)
    with pytest.raises(OSError, match="引擎禁用声明"):
        build_env()
    for name in ("twitter", "twitter_cli", "x_nitter", "fxtwitter"):
        (tmp_path / f"{name}.yaml").write_text("enabled: true")
    with pytest.raises(OSError, match="引擎禁用声明"):
        build_env()


@pytest.mark.parametrize("exc", [asyncio.TimeoutError(), BrokenPipeError(), EOFError()])
def test_worker_does_not_replay_grok_on_disconnect_or_timeout(exc):
    worker = _worker()
    worker._ensure_proc_locked = AsyncMock()
    worker._kill_proc_locked = AsyncMock()
    worker._send_and_recv_locked = AsyncMock(side_effect=exc)
    result = asyncio.run(worker.call_tool("argo_search", {"engine": "grok_x"}, timeout=70))
    assert result["error"]
    worker._send_and_recv_locked.assert_awaited_once()
    worker._kill_proc_locked.assert_awaited_once()


def test_worker_can_retry_other_engines_on_disconnect():
    worker = _worker()
    worker._ensure_proc_locked = AsyncMock()
    worker._kill_proc_locked = AsyncMock()
    worker._send_and_recv_locked = AsyncMock(side_effect=[EOFError(), {"error": "second"}])
    assert asyncio.run(worker.call_tool("argo_search", {"engine": "github"})) == {"error": "second"}
    assert worker._send_and_recv_locked.await_count == 2
