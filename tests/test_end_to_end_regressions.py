# -*- coding: utf-8 -*-
"""轻量结果投影与面板复用契约。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(_REPO_ROOT / "runtime" / "guanjia"), str(_REPO_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

os.environ.pop("GUANJIA_RUNTIME_ROOT", None)

from runtime.mcp import mcp_server  # noqa: E402


class ResultAndPanelContractTests(unittest.TestCase):
    def test_failed_slim_result_keeps_status(self):
        from runtime.mcp import mcp_tools_query
        slim = mcp_tools_query._slim_result({"status": "failed", "headline": "执行失败"})
        self.assertEqual(slim, {"status": "failed", "error": "执行失败"})

    def test_slim_result_preserves_children_summary_when_present(self):
        from runtime.mcp import mcp_tools_query
        children = {"total": 2, "completed": 2, "childrenIncomplete": False}
        slim = mcp_tools_query._slim_result({
            "status": "ok", "reply": "done", "artifacts": [],
            "summary": {"accepted": True}, "childrenSummary": children,
        })
        self.assertEqual(slim.get("childrenSummary"), children)

    def test_slim_result_preserves_delivery_uncertain_and_reply_file(self):
        from runtime.mcp import mcp_tools_query
        with mock.patch.dict(os.environ, {"GUANJIA_REPLY_PREVIEW_CHARS": "200"}):
            slim = mcp_tools_query._slim_result({
                "status": "ok",
                "reply": "a" * 300,
                "replyFile": "C:/tmp/reply-full.txt",
                "artifacts": [],
                "summary": {"accepted": True},
                "deliveryUncertain": True,
                "headline": "疑似配额假完成",
                "warnings": ["quota prompt detected"],
            })
        self.assertTrue(slim["deliveryUncertain"])
        self.assertEqual(slim["headline"], "疑似配额假完成")
        self.assertEqual(slim["warnings"], ["quota prompt detected"])
        self.assertTrue(slim["replyTruncated"])
        self.assertEqual(slim["replyFile"], "C:/tmp/reply-full.txt")

    def test_panel_failover_takes_over_when_reused_proxy_present(self):
        from butler_lib import picker_http
        proxy = picker_http._ReusedPicker("http://127.0.0.1:18765/")
        with mock.patch.object(mcp_server._context, "local_picker", proxy), \
                mock.patch.object(mcp_server, "_last_panel_check_at", 0.0), \
                mock.patch.object(mcp_server, "_start_fixed_panel",
                                  return_value="http://127.0.0.1:18765/") as start_mock:
            mcp_server._ensure_fixed_panel()
        self.assertEqual(start_mock.call_count, 1)

    def test_embedded_picker_reuses_same_process_panel_key(self):
        from runtime.mcp import mcp_tools_account

        class _Panel:
            key = "panel-key-1"
            url = "http://127.0.0.1:18765/"

        with mock.patch.object(mcp_server._context, "local_picker", _Panel()), \
                mock.patch.object(mcp_tools_account, "_picker_state", lambda backend=None: {}), \
                mock.patch.object(mcp_tools_account.LocalPicker, "attach_or_create",
                                  side_effect=AssertionError("同进程面板存在时不应重新探测端口")):
            out = mcp_tools_account._tool_picker(mcp_server._context, {"ownerSessionId": "another-session"})
        self.assertEqual(out["panelUrl"], "http://127.0.0.1:18765/")
        self.assertEqual(out["panelKey"], "panel-key-1")


if __name__ == "__main__":
    unittest.main()
