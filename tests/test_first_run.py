# -*- coding: utf-8 -*-
"""Explicit first-run onboarding and startup isolation tests."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from butler_lib import first_run, local_import
from runtime.mcp import mcp_server

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "bin" / "launch_mcp.py"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    data = tmp_path / "data"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("GUANJIA_DATA_DIR", str(data))
    monkeypatch.setenv("GUANJIA_RUNS_ROOT", str(data / "runs"))
    monkeypatch.setenv("GUANJIA_RUNTIME_ROOT", "")
    monkeypatch.setenv("GUANJIA_VERSION", "test")
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "app-data"))
    return data, home


def _load_launcher():
    spec = importlib.util.spec_from_file_location("guanjia_launch_mcp", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_run_groups_executors_and_redacts_accounts(monkeypatch, tmp_path):
    registry = {
        "codex": SimpleNamespace(display_name="Codex", reply_only=False),
        "qoder": SimpleNamespace(display_name="Qoder", reply_only=False),
        "workbuddy": SimpleNamespace(display_name="WorkBuddy", reply_only=False),
        "deepseek_web": SimpleNamespace(display_name="DeepSeek 网页", reply_only=True),
    }
    statuses = {
        "codex": {
            "installed": True,
            "defaultModel": "model-1",
            "accounts": [{"account": "a1", "identityName": "用户一", "available": True,
                          "token": "secret-token", "nickname": "must-not-leak"}],
        },
        "qoder": {"installed": True, "defaultModel": None, "accounts": []},
        "workbuddy": {"installed": False, "defaultModel": None, "accounts": []},
        "deepseek_web": {"installed": False, "defaultModel": None, "accounts": []},
    }
    readiness = {
        "codex": {"state": "ready", "reason": "可直接派工"},
        "qoder": {"state": "blocked", "reason": "尚未配置账号", "userAction": "请登录"},
        "workbuddy": {"state": "blocked", "reason": "未检测到客户端", "userAction": "请安装"},
        "deepseek_web": {"state": "blocked", "reason": "调试浏览器未启动",
                         "userAction": "请启动浏览器", "command": "chrome --remote-debugging-port=9333"},
    }
    summary = {"imported": ["codex"], "alreadyConnected": [], "notFound": ["qoder"],
               "errors": [], "results": [], "updated": []}
    monkeypatch.setattr(first_run.backends, "REGISTRY", registry)
    monkeypatch.setattr(first_run.setup_probe, "run", lambda **kwargs: {})
    monkeypatch.setattr(first_run.local_import, "import_all", mock.Mock(return_value=summary))
    monkeypatch.setattr(first_run.dispatch_queue, "snapshot", lambda: {"rows": []})
    monkeypatch.setattr(first_run.session_access, "denial", lambda name: None)
    monkeypatch.setattr(first_run.executor_policy, "read", lambda name: {})
    monkeypatch.setattr(first_run.catalog, "dispatch_models",
                        lambda name, policy, *, cache_only: ("model-1", "model-2", "model-3", "model-4"))
    monkeypatch.setattr(first_run.readiness, "backend_status",
                        lambda name, *, queue_snapshot: statuses[name])
    monkeypatch.setattr(first_run.readiness, "backend_readiness",
                        lambda name, status, *, session_denial: readiness[name])

    result = first_run.run(home_dir=tmp_path)

    assert result["readyToDispatch"] == [{
        "backend": "codex",
        "displayName": "Codex",
        "replyOnly": False,
        "accounts": [{"account": "a1", "identityName": "用户一", "available": True}],
        "defaultModel": "model-1",
        "modelsTop": ["model-1", "model-2", "model-3"],
        "reason": "可直接派工",
    }]
    assert [row["backend"] for row in result["needsSetup"]["notInstalled"]] == ["workbuddy"]
    assert [row["backend"] for row in result["needsSetup"]["needsAuth"]] == ["qoder"]
    assert result["needsSetup"]["webNeedsBrowser"][0]["command"] == "chrome --remote-debugging-port=9333"
    assert result["advancedAndPanel"]["panelUrl"] == "http://127.0.0.1:18765/"
    assert result["advancedAndPanel"]["panelTool"] == "guanjia_panel"
    assert result["advancedAndPanel"]["panelCommand"] == "guanjia-panel"
    assert result["importSummary"] == summary
    assert result["dataDir"] == str((tmp_path / "data").resolve())
    assert "secret-token" not in json.dumps(result, ensure_ascii=False)
    assert "must-not-leak" not in json.dumps(result, ensure_ascii=False)


def _stub_ready_cli(monkeypatch, tmp_path):
    summary = {"imported": ["codex"], "alreadyConnected": [], "notFound": [],
               "errors": [], "results": [], "updated": ["codex"]}
    monkeypatch.setattr(first_run.backends, "REGISTRY", {
        "codex": SimpleNamespace(display_name="Codex", reply_only=False),
    })
    monkeypatch.setattr(first_run.setup_probe, "run", lambda **kwargs: {})
    monkeypatch.setattr(first_run.local_import, "import_all", mock.Mock(return_value=summary))
    monkeypatch.setattr(first_run.dispatch_queue, "snapshot", lambda: {"rows": []})
    monkeypatch.setattr(first_run.session_access, "denial", lambda name: None)
    monkeypatch.setattr(first_run.executor_policy, "read", lambda name: {})
    monkeypatch.setattr(first_run.readiness, "backend_status", lambda name, *, queue_snapshot: {
        "installed": True,
        "defaultModel": None,
        "accounts": [{"account": "a1", "identityName": "用户一", "available": True}],
    })
    monkeypatch.setattr(first_run.readiness, "backend_readiness", lambda name, status, *, session_denial: {
        "state": "ready", "reason": "已安装，可直接派工", "userAction": None,
    })
    return summary


def test_ready_cli_probes_empty_cache_and_reports_live_models(monkeypatch, tmp_path):
    summary = _stub_ready_cli(monkeypatch, tmp_path)
    dispatch_models = mock.Mock(side_effect=[(), ("live-model-a", "live-model-b")])
    snapshot = mock.Mock(return_value={"models": [{"id": "live-model-a"}]})
    monkeypatch.setattr(first_run.catalog, "dispatch_models", dispatch_models)
    monkeypatch.setattr(first_run.catalog, "snapshot", snapshot)

    result = first_run.run(home_dir=tmp_path)

    snapshot.assert_called_once_with("codex", refresh=True)
    assert dispatch_models.call_args_list == [
        mock.call("codex", {}, cache_only=True),
        mock.call("codex", {}, cache_only=True),
    ]
    assert result["readyToDispatch"] == [{
        "backend": "codex",
        "displayName": "Codex",
        "replyOnly": False,
        "accounts": [{"account": "a1", "identityName": "用户一", "available": True}],
        "defaultModel": "live-model-a",
        "modelsTop": ["live-model-a", "live-model-b"],
        "reason": "已安装，可直接派工",
    }]
    assert result["needsSetup"]["needsAuth"] == []
    assert result["importSummary"] == summary


@pytest.mark.parametrize("probe_error", [None, RuntimeError("network down")])
def test_ready_cli_without_models_requires_setup(monkeypatch, tmp_path, probe_error):
    _stub_ready_cli(monkeypatch, tmp_path)
    dispatch_models = mock.Mock(return_value=())
    snapshot = mock.Mock(return_value={"models": []})
    if probe_error is not None:
        snapshot.side_effect = probe_error
    monkeypatch.setattr(first_run.catalog, "dispatch_models", dispatch_models)
    monkeypatch.setattr(first_run.catalog, "snapshot", snapshot)

    result = first_run.run(home_dir=tmp_path)

    assert result["readyToDispatch"] == []
    assert len(result["needsSetup"]["needsAuth"]) == 1
    item = result["needsSetup"]["needsAuth"][0]
    assert item["backend"] == "codex"
    expected = "RuntimeError: network down" if probe_error else "模型目录为空"
    assert item["reason"] == f"账号已导入但未探测到可用模型：{expected}"
    assert "刷新模型列表/重新登录该账号" in item["userAction"]
    snapshot.assert_called_once_with("codex", refresh=True)
    assert dispatch_models.call_count == (1 if probe_error else 2)


def test_ready_web_executor_uses_fixed_model_without_probe(monkeypatch, tmp_path):
    monkeypatch.setattr(first_run.backends, "REGISTRY", {
        "deepseek_web": SimpleNamespace(display_name="DeepSeek 网页", reply_only=True),
    })
    monkeypatch.setattr(first_run.setup_probe, "run", lambda **kwargs: {})
    monkeypatch.setattr(first_run.local_import, "import_all", mock.Mock(return_value={}))
    monkeypatch.setattr(first_run.dispatch_queue, "snapshot", lambda: {"rows": []})
    monkeypatch.setattr(first_run.session_access, "denial", lambda name: None)
    monkeypatch.setattr(first_run.executor_policy, "read", lambda name: {})
    monkeypatch.setattr(first_run.readiness, "backend_status", lambda name, *, queue_snapshot: {
        "installed": True, "defaultModel": None, "accounts": [],
    })
    monkeypatch.setattr(first_run.readiness, "backend_readiness", lambda name, status, *, session_denial: {
        "state": "ready", "reason": "真实派工已验证收发", "userAction": None,
    })
    monkeypatch.setattr(first_run.catalog, "dispatch_models",
                        lambda name, policy, *, cache_only: ("fixed-web-model",))
    snapshot = mock.Mock(side_effect=AssertionError("web model must not probe the CLI catalog"))
    monkeypatch.setattr(first_run.catalog, "snapshot", snapshot)

    result = first_run.run(home_dir=tmp_path)

    assert result["readyToDispatch"][0]["defaultModel"] == "fixed-web-model"
    assert result["readyToDispatch"][0]["modelsTop"] == ["fixed-web-model"]
    snapshot.assert_not_called()


def test_first_run_entrypoint_prints_utf8_json(monkeypatch):
    output = io.BytesIO()
    stream = io.TextIOWrapper(output, encoding="utf-8")
    monkeypatch.setattr(mcp_server.sys, "stdout", stream)
    monkeypatch.setattr(first_run, "run", lambda: {"message": "就绪"})

    assert mcp_server.first_run_main() == 0
    stream.flush()
    assert json.loads(output.getvalue().decode("utf-8")) == {"message": "就绪"}


def test_launcher_first_run_subprocess_returns_utf8_json(isolated_home):
    data, _ = isolated_home
    env = os.environ.copy()
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(LAUNCHER), "--first-run"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    payload = json.loads(proc.stdout.decode("utf-8"))
    assert set(payload) == {"readyToDispatch", "needsSetup", "advancedAndPanel", "importSummary", "dataDir"}
    assert set(payload["needsSetup"]) == {"notInstalled", "needsAuth", "webNeedsBrowser"}
    assert {"imported", "alreadyConnected", "notFound", "errors", "results"} <= set(payload["importSummary"])
    assert Path(payload["dataDir"]) == data.resolve()


def test_probe_and_mcp_main_never_run_first_run(monkeypatch):
    launcher = _load_launcher()
    forbidden_run = mock.Mock(side_effect=AssertionError("first_run.run must stay explicit"))
    forbidden_import = mock.Mock(side_effect=AssertionError("local_import.import_all must stay explicit"))
    monkeypatch.setattr(first_run, "run", forbidden_run)
    monkeypatch.setattr(local_import, "import_all", forbidden_import)
    monkeypatch.setattr(mcp_server.setup_probe, "run", lambda **kwargs: {})

    assert launcher.main(["--probe"]) == 0

    stdin = mock.Mock()
    stdout = mock.Mock()
    stderr = mock.Mock()
    monkeypatch.setattr(mcp_server.sys, "stdin", stdin)
    monkeypatch.setattr(mcp_server.sys, "stdout", stdout)
    monkeypatch.setattr(mcp_server.sys, "stderr", stderr)
    monkeypatch.setattr(mcp_server, "serve", lambda *args: 0)
    monkeypatch.setattr(mcp_server, "Thread", mock.Mock())

    assert mcp_server.main(start_panel=False) == 0
    forbidden_run.assert_not_called()
    forbidden_import.assert_not_called()
    stdin.reconfigure.assert_called_once_with(encoding="utf-8")
