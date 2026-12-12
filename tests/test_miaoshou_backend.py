# -*- coding: utf-8 -*-
"""Contract tests for the Miaoshou (CatPaw CLI) native backend."""
from __future__ import annotations

import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime" / "guanjia"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

from butler_lib import (  # noqa: E402
    accounts,
    backends,
    catalog,
    db,
    miaoshou_account,
    miaoshou_login,
    miaoshou_session,
    runs_store,
)


class _MockServerStub:
    """In-process HTTP + SSE stub simulating catpaw-cli.exe server routes."""

    def __init__(self, *, scenario: str = "completed") -> None:
        self.scenario = scenario
        self.requests: list[tuple[str, str, dict | None]] = []
        self._stop_event = threading.Event()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                return

            def _send_json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.endswith("/directories"):
                    parent.requests.append(("GET", self.path, None))
                    self._send_json(200, {
                        "primaryDirectory": parent.cwd,
                        "currentDirectory": parent.cwd,
                        "additionalDirectories": [],
                    })
                    return
                if self.path.endswith("/events"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()

                    def emit(obj: dict) -> None:
                        self.wfile.write(("data: " + json.dumps(obj) + "\n\n").encode("utf-8"))
                        self.wfile.flush()

                    emit({"type": "ready", "conversationId": parent.conv_id})
                    if not parent.started_event.wait(timeout=3.0):
                        return
                    emit({"type": "agent_start", "conversationId": parent.conv_id, "model": 27})
                    if parent.scenario == "cancel":
                        emit({"type": "model_chunk", "conversationId": parent.conv_id,
                              "messageId": "m1", "content": "partial"})
                        parent._stop_event.wait(timeout=3.0)
                        emit({"type": "agent_stopped", "conversationId": parent.conv_id})
                        emit({"type": "agent_end", "conversationId": parent.conv_id, "reason": "stopped"})
                    elif parent.scenario == "interrupt":
                        emit({"type": "interaction_interrupt", "conversationId": parent.conv_id,
                              "reason": "confirmation_required",
                              "pendingConfirmTools": [{"toolName": "bash"}]})
                    elif parent.scenario == "rate_limit":
                        emit({"type": "agent_error", "conversationId": parent.conv_id,
                              "code": "2004020002", "error": "rate limit exceeded (429)"})
                    elif parent.scenario == "free_text_error":
                        emit({"type": "agent_error", "conversationId": parent.conv_id,
                              "message": "429 quota token invalid"})
                    else:
                        emit({"type": "model_chunk", "conversationId": parent.conv_id,
                              "messageId": "m1", "content": "thinking step"})
                        emit({"type": "tool_execution_start", "conversationId": parent.conv_id, "toolName": "read_file"})
                        emit({"type": "model_end", "conversationId": parent.conv_id,
                              "message": {"messageId": "m2", "content": [{"type": "text", "text": "pong"}]},
                              "contextInfo": {"totalUsageTokens": 42,
                                              "usage": {"promptTokens": 30, "completionTokens": 12}}})
                        emit({"type": "agent_end", "conversationId": parent.conv_id, "reason": "completed"})
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                parent.requests.append(("POST", self.path, body))
                if self.path == "/api" and body.get("method") == "agent.getAvailableModels":
                    self._send_json(200, {"jsonrpc": "2.0", "id": body.get("id"), "result": [
                        {"id": 1, "modelType": 0, "modelTypeName": "auto", "supportAgent": True},
                        {"id": 2, "modelType": 27, "modelTypeName": "claude-sonnet-4.6", "supportAgent": True},
                    ]})
                    return
                if self.path == "/v2/conversation":
                    parent.conv_id = body["conversationId"]
                    parent.cwd = body["directory"]
                    self._send_json(200, {"conversationId": parent.conv_id})
                    return
                if self.path.endswith("/start"):
                    parent.started_event.set()
                    self._send_json(200, {"ok": True})
                    return
                if self.path.endswith("/stop"):
                    parent._stop_event.set()
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"error": "not found"})

            def do_DELETE(self):
                parent.requests.append(("DELETE", self.path, None))
                self._send_json(200, {"ok": True})

        self.cwd = ""
        self.conv_id = ""
        self.started_event = threading.Event()
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        threading.Thread(target=lambda: self._httpd.serve_forever(poll_interval=0.02), daemon=True).start()

    def close(self) -> None:
        self._stop_event.set()
        self.started_event.set()
        self._httpd.shutdown()
        self._httpd.server_close()


class MiaoshouBackendContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.data, self.runs, self.cwd = base / "data", base / "runs", base / "proj"
        self.data.mkdir()
        self.runs.mkdir()
        self.cwd.mkdir()
        self._saved = {k: os.environ.get(k) for k in ("GUANJIA_DATA_DIR", "GUANJIA_RUNS_ROOT")}
        os.environ["GUANJIA_DATA_DIR"] = str(self.data)
        os.environ["GUANJIA_RUNS_ROOT"] = str(self.runs)
        self.addCleanup(self._restore_env)

        self.ref = "a" * 32
        self.profile = self.data / "native-accounts" / "miaoshou" / self.ref
        self.profile.mkdir(parents=True)
        self.token = "tok_test_miaoshou_123"
        (self.profile / "auth.json").write_text(
            json.dumps({"auth": {"accessToken": self.token}, "account": {"uid": "1001", "userName": "tester"}}),
            encoding="utf-8",
        )
        self.entry = {
            "account": "acc1",
            "nativeProfile": self.ref,
            "uid": "1001",
            "identityDigest": miaoshou_login.identity_digest("1001"),
        }

    def _restore_env(self) -> None:
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_registry_and_login_confirm(self) -> None:
        adapter = backends.get_backend("miaoshou")
        self.assertFalse(adapter.reply_only)
        self.assertTrue(adapter.native_accounts_only)
        self.assertIn("auth.json", backends.credential_filenames())
        confirmed = adapter.browser_login.confirm(self.profile, "")
        self.assertEqual(confirmed["uid"], "1001")
        self.assertEqual(confirmed["identityName"], "tester")
        self.assertEqual(confirmed["identityDigest"], miaoshou_login.identity_digest("1001"))

    def test_catalog_and_quota_envelopes(self) -> None:
        with mock.patch("butler_lib.miaoshou_account.build_opener") as opener:
            unauth = mock.MagicMock()
            unauth.__enter__.return_value.read.return_value = json.dumps({
                "status": 401, "data": {"code": 30002, "message": "auth failed"}
            }).encode("utf-8")
            opener.return_value.open.return_value = unauth
            miaoshou_account._catalog_cache.clear()
            models, diags = miaoshou_account.model_catalog(self.entry)
            self.assertEqual(models, [])
            self.assertEqual(diags[0]["reason"], "authentication")

        with mock.patch("butler_lib.miaoshou_account.build_opener") as opener:
            models_resp = mock.MagicMock()
            models_resp.__enter__.return_value.read.return_value = json.dumps({
                "status": 200,
                "data": [{"id": 2, "modelType": 27, "modelTypeName": "claude-sonnet-4.6",
                          "supportAgent": True, "supportImage": True, "supportThinking": True}],
            }).encode("utf-8")
            meta_resp = mock.MagicMock()
            meta_resp.__enter__.return_value.read.return_value = json.dumps({
                "code": 0,
                "data": [{"modelTypeName": "claude-sonnet-4.6",
                          "extendedInfo": {"shortName": "Claude Sonnet 4.6", "rateMultiplier": "1.5"}}],
            }).encode("utf-8")
            opener.return_value.open.side_effect = [models_resp, meta_resp]
            miaoshou_account._catalog_cache.clear()
            discovery = miaoshou_account.discover_models_for_pool([self.entry])
            self.assertEqual(discovery.unknown_accounts, 0)
            self.assertEqual(discovery.rows[0]["id"], "claude-sonnet-4.6")
            self.assertEqual(discovery.rows[0]["offers"][0]["creditMultiplier"], 1.5)
            self.assertEqual(discovery.rows[0]["offers"][0]["modelType"], 27)

        with mock.patch("butler_lib.miaoshou_account.build_opener") as opener:
            models_resp = mock.MagicMock()
            models_resp.__enter__.return_value.read.return_value = json.dumps({
                "status": 200,
                "data": [{"id": 2, "modelType": 27, "modelTypeName": "claude-sonnet-4.6",
                          "supportAgent": True, "supportImage": False, "supportThinking": True}],
            }).encode("utf-8")
            opener.return_value.open.side_effect = [models_resp, OSError("meta timeout")]
            miaoshou_account._catalog_cache.clear()
            models, diags = miaoshou_account.model_catalog(self.entry)
            self.assertEqual(len(models), 1)
            self.assertEqual(models[0]["id"], "claude-sonnet-4.6")
            self.assertEqual(len(diags), 1)
            self.assertEqual(diags[0]["stage"], "/api/agent/maas/model-types")
            self.assertEqual(diags[0]["reason"], "OSError")

            opener.return_value.open.side_effect = [models_resp, OSError("meta timeout")]
            miaoshou_account._catalog_cache.clear()
            discovery = miaoshou_account.discover_models_for_pool([self.entry])
            self.assertEqual(discovery.unknown_accounts, 0)
            self.assertEqual(len(discovery.rows), 1)
            self.assertEqual(discovery.diagnostics[0]["stage"], "/api/agent/maas/model-types")

        with mock.patch("butler_lib.miaoshou_account.gateway_get", return_value={
            "code": 0, "data": {"availableCredits": "123.45", "userPlan": {"planName": "Pro", "expireTime": 2000}}
        }):
            quota = miaoshou_account.quota(self.entry)
            self.assertEqual(quota["status"], "observed")
            self.assertEqual(quota["remainingCredits"], 123.45)
            self.assertEqual(quota["plan"], "Pro")

    def test_empty_cli_models_uses_model_types_and_clears_stale_no_accounts(self) -> None:
        empty_snap = catalog.snapshot("miaoshou", refresh=True)
        self.assertTrue(empty_snap["noAccounts"])

        accounts.save_account("miaoshou", [], "acc1", self.entry, add=True)

        with mock.patch("butler_lib.miaoshou_account.build_opener") as opener:
            empty_cli = mock.MagicMock()
            empty_cli.__enter__.return_value.read.return_value = json.dumps({
                "unifyCode": 0, "code": 0, "msg": "成功", "data": [], "success": True
            }).encode("utf-8")
            model_types = mock.MagicMock()
            model_types.__enter__.return_value.read.return_value = json.dumps({
                "code": 0,
                "data": [
                    {
                        "modelTypeName": "glm-5.4",
                        "description": "GLM-5.4",
                        "supportImage": True,
                        "modelTypeId": 10002620,
                        "extendedInfo": {"shortName": "GLM", "rateMultiplier": "0.59"},
                        "parameterDefinitions": [{"id": "effort", "type": "ENUM"}],
                    },
                    {
                        "modelTypeName": "minimax-m3.1-flash",
                        "description": "MiniMax-M3.1-Flash",
                        "supportImage": False,
                        "modelTypeId": 10002518,
                        "extendedInfo": {"shortName": "MiniMax", "rateMultiplier": "0.05"},
                        "parameterDefinitions": [{"id": "effort", "type": "ENUM"}],
                    },
                    {
                        "modelTypeName": "auto",
                        "description": "Auto",
                        "supportImage": False,
                        "modelTypeId": 0,
                        "extendedInfo": {"isAuto": "true"},
                    },
                ],
            }).encode("utf-8")
            opener.return_value.open.side_effect = [empty_cli, model_types]
            miaoshou_account._catalog_cache.clear()
            snap = catalog.snapshot("miaoshou", refresh=True)
            self.assertIsNone(snap.get("refreshFailed"))
            self.assertFalse(snap.get("noAccounts", False))
            self.assertEqual(snap["modelCompatibility"], "catalog_verified")
            by_id = {row["id"]: row for row in snap["models"]}
            self.assertEqual(set(by_id), {"glm-5.4", "minimax-m3.1-flash", "auto"})
            self.assertEqual(by_id["glm-5.4"]["name"], "GLM-5.4")
            self.assertEqual(by_id["glm-5.4"]["offers"][0]["modelType"], 10002620)
            self.assertTrue(by_id["glm-5.4"]["offers"][0]["supportThinking"])
            self.assertEqual(by_id["minimax-m3.1-flash"]["offers"][0]["modelType"], 10002518)
            self.assertEqual(by_id["minimax-m3.1-flash"]["offers"][0]["creditMultiplier"], 0.05)

        # JSON-wrapped 401/1003010001 fails fast with authentication and clears stale noAccounts.
        with mock.patch("butler_lib.miaoshou_account.build_opener") as opener:
            unauth_json = mock.MagicMock()
            unauth_json.__enter__.return_value.read.return_value = json.dumps({
                "unifyCode": 1003010001, "code": 401, "msg": "passport auth failed", "data": None
            }).encode("utf-8")
            opener.return_value.open.return_value = unauth_json
            miaoshou_account._catalog_cache.clear()
            with mock.patch.object(catalog, "_cache_read", return_value={"backend": "miaoshou", "models": [], "noAccounts": True}):
                failed_snap = catalog.snapshot("miaoshou", refresh=True)
            self.assertTrue(failed_snap["refreshFailed"])
            self.assertFalse(failed_snap.get("noAccounts", False))
            self.assertEqual(failed_snap["modelCompatibility"], "degraded")
            self.assertEqual(failed_snap["diagnostics"][0]["reason"], "authentication")

    def _run_with_stub(self, scenario: str, profile_overrides: dict | None = None, *, cancel: bool = False) -> tuple[dict, _MockServerStub]:
        stub = _MockServerStub(scenario=scenario)
        self.addCleanup(stub.close)
        run_id = "w-butler-" + uuid.uuid4().hex
        run_dir = self.runs / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        with db.transaction() as conn:
            runs_store.insert_run(conn, self.runs, {
                "runId": run_id,
                "requestId": "req-" + run_id,
                "round": 1,
                "cwd": str(self.cwd),
                "backend": "miaoshou",
                "goal": "test",
            })

        captured_env: dict[str, str] = {}

        class _FakeProc:
            def __init__(self, *args, **kwargs):
                if len(args) >= 3 and isinstance(args[2], dict):
                    captured_env.update(args[2])
                self.proc = mock.MagicMock()
                self.proc.returncode = 0
                self.proc.poll.return_value = None
                self._port = stub.port

            def wait_port(self, *_args, **_kwargs):
                return stub.port

            def request_json(self, method: str, path: str, body: dict | None = None, *, timeout: float = 10.0) -> dict:
                import urllib.request
                data = None if body is None else json.dumps(body).encode("utf-8")
                headers = {"Content-Type": "application/json"} if data is not None else {}
                req = urllib.request.Request(f"http://127.0.0.1:{stub.port}{path}", data=data, method=method, headers=headers)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw.strip() else {}

            def stderr_preview(self) -> str:
                return ""

            def log_event(self, _payload: dict) -> None:
                pass

            def close(self, *, graceful: bool) -> str | None:
                return None

        prof = {
            "account": "acc1",
            "accountEntry": self.entry,
            "model": "claude-sonnet-4.6",
            "access": "full",
            "effort": "product_default",
            **(profile_overrides or {}),
        }
        with mock.patch("butler_lib.miaoshou_session._CatpawServerProcess", _FakeProc):
            if cancel:
                def _trigger_stop():
                    stub.started_event.wait(timeout=3.0)
                    with db.transaction() as conn:
                        runs_store.request_cancel(conn, run_id)
                threading.Thread(target=_trigger_stop, daemon=True).start()
            receipt = miaoshou_session.run("catpaw-cli.exe", "say pong", self.cwd, run_dir, prof, 10)
        return receipt, stub, captured_env

    def test_turn_lifecycle_cancel_and_resume_guard(self) -> None:
        receipt, stub, env = self._run_with_stub("completed")
        self.assertTrue(receipt["accepted"])
        self.assertEqual(receipt["dispatchState"], "completed")
        self.assertEqual(receipt["reply"], "pong")
        self.assertEqual(receipt["usage"], {"input_tokens": 30, "output_tokens": 12, "total_tokens": 42})
        self.assertTrue(receipt["projectVerified"])
        self.assertEqual(receipt["facts"]["config"]["status"], "match")
        catpaw_cfg = json.loads(env["CATPAW_CONFIG_CONTENT"])
        self.assertEqual(catpaw_cfg["source"], "CatX")
        self.assertEqual(catpaw_cfg["mode"], "CATX_APP")
        start_req = next(body for method, path, body in stub.requests if path.endswith("/start"))
        self.assertEqual(start_req["config"]["model"], 27)
        self.assertEqual(start_req["config"]["mode"], "CATX_APP")
        self.assertEqual(start_req["permissionMode"], "unsafeBypassPermissions")

        cancelled, _, _ = self._run_with_stub("cancel", cancel=True)
        self.assertFalse(cancelled["accepted"])
        self.assertEqual(cancelled["dispatchState"], "cancelled")
        self.assertEqual(cancelled["error_code"], "E_CANCELLED")
        self.assertTrue(cancelled["cancelForwarded"])

        interrupted, _, _ = self._run_with_stub("interrupt", {"access": "accept-edits"})
        self.assertEqual(interrupted["error_code"], "E_PERMISSION_REQUIRED")
        self.assertIn("bash", interrupted["error"])

        limited, _, _ = self._run_with_stub("rate_limit")
        self.assertEqual(limited["error_code"], "E_RATE_LIMITED")
        self.assertEqual(limited["dispatchState"], "not_sent")

        free_text_err, _, _ = self._run_with_stub("free_text_error")
        self.assertEqual(free_text_err["error_code"], "E_MIAOSHOU_AGENT_ERROR")
        self.assertNotIn(free_text_err["error_code"], ("E_RATE_LIMITED", "E_QUOTA_EXHAUSTED", "E_ACCOUNT_AUTH_REQUIRED"))
        self.assertEqual(free_text_err["dispatchState"], "not_sent")
        self.assertIs(free_text_err["requestAccepted"], False)
        self.assertEqual(free_text_err["facts"]["execution"]["status"], "not_sent")

        bad_resume = miaoshou_session.run(
            "catpaw-cli.exe", "next", self.cwd, self.runs / ("w-butler-" + "2" * 32),
            {"account": "acc1", "accountEntry": self.entry, "model": "auto", "access": "full",
             "managedSession": True, "nativeSessionId": "conv-1", "managedCredentialFingerprint": "wrong"},
            5,
        )
        self.assertEqual(bad_resume["error_code"], "E_MANAGED_ACCOUNT_CHANGED")
        self.assertEqual(bad_resume["dispatchState"], "not_sent")


if __name__ == "__main__":
    unittest.main()
