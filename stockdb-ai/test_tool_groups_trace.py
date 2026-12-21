"""test_tool_groups_trace — 0.9.3 工具分组（Gateway）+ Trace ID 单测。

覆盖：tools/list 按 group 过滤（全量向后兼容）、工具均带 group 元数据、
tools/call 响应与日志携带 trace_id、日检记录自动 trace_id。
"""
import json
import sys
import unittest
from datetime import datetime
from unittest import mock

from interfaces.mcp import stockdb_mcp_server as server


def _dispatch(method, params=None, group=None):
    return server.dispatch({"jsonrpc": "2.0", "id": 1, "method": method,
                            "params": params or {}}, group=group)


class ToolGroupTest(unittest.TestCase):
    def test_all_tools_have_group(self):
        """全部已注册工具均带 group 元数据且组名合法（数量随环境：无 pybao 时 SDK
        工具不注册——降级行为，组检查只针对已注册工具）。"""
        for t in server.TOOLS:
            g = t.get("group")
            self.assertIn(g, server.TOOL_GROUPS, t["name"])
        self.assertGreaterEqual(len(server.TOOLS), 12)

    def test_list_all_backward_compatible(self):
        """不传 group → 全量（向后兼容）。"""
        res = _dispatch("tools/list")
        self.assertEqual(len(res["result"]["tools"]), len(server.TOOLS))

    def test_list_filtered_by_group(self):
        """group=market_data → 仅行情组；组内工具 group 一致（SDK 工具注册与否
        不影响过滤语义）。"""
        res = _dispatch("tools/list", group="market_data")
        tools = res["result"]["tools"]
        self.assertGreater(len(tools), 0)
        for t in tools:
            self.assertEqual(t["group"], "market_data")
        names = {t["name"] for t in tools}
        self.assertIn("get_kline", names)   # 现有工具必在行情组
        self.assertIn("get_trading_days", names)
        self.assertNotIn("get_data_status", names)  # 系统组不在行情组
        if "get_bars" in {t["name"] for t in server.TOOLS}:  # SDK 注册时（有 pybao）
            self.assertIn("get_bars", names)

    def test_list_unknown_group_empty(self):
        res = _dispatch("tools/list", group="no_such_group")
        self.assertEqual(res["result"]["tools"], [])

    def test_sdk_group_mapping_complete(self):
        """41 个 SDK 工具全部有分组映射（sdk_bridge.SDK_TOOL_GROUPS）。"""
        import sdk_bridge
        for name in sdk_bridge.KNOWN_SDK_TOOL_NAMES:
            self.assertIn(name, sdk_bridge.SDK_TOOL_GROUPS, name)


class TraceIdTest(unittest.TestCase):
    def test_tool_call_response_has_trace_id(self):
        """tools/call 成功响应携带 trace_id（JSON-RPC result 顶层附加键，信封不变）。"""
        ok_result = {"content": [{"type": "text", "text": json.dumps({
            "source": "http", "source_contract_version": "stock-list-v1", "known_at": None,
            "is_partial": False, "truncated": False, "total": 2, "errors": [],
            "known_limitations": [], "data": [1, 2]})}], "isError": False}
        with mock.patch.object(server, "_call_tool", return_value=ok_result):
            res = _dispatch("tools/call", {"name": "get_stock_list", "arguments": {}})
        result = res["result"]
        self.assertIn("trace_id", result)
        self.assertEqual(len(result["trace_id"]), 12)
        # 信封 8 键恒在（对外契约未被破坏）
        payload = json.loads(result["content"][0]["text"])
        for key in ("source", "source_contract_version", "known_at", "is_partial",
                    "truncated", "total", "errors", "known_limitations"):
            self.assertIn(key, payload)

    def test_error_response_has_trace_id(self):
        """工具错误响应同样携带 trace_id（可按键查日检诊断）。"""
        with mock.patch.object(server, "_call_tool",
                               return_value=server._error_result("boom",
                                                                 server.ERROR_INTERNAL_ERROR)):
            res = _dispatch("tools/call", {"name": "get_stock_list", "arguments": {}})
        self.assertIn("trace_id", res["result"])
        self.assertEqual(len(res["result"]["trace_id"]), 12)

    def test_tool_call_log_has_trace_id(self):
        """_log_tool_call 日志行携带 trace_id。

        断言不假设「write 最后一次调用 = 完整 JSON 行」：mock 生效窗口内
        warnings/GC 等噪声可能分片写 stderr（CI Python 3.14 实证致 json.loads
        收到空串），故聚合全部 write 输出后按行提取 JSON 事件行。
        """
        import warnings as _warnings
        trace_id = "abc123def456"
        with mock.patch("sys.stderr") as stderr, _warnings.catch_warnings():
            _warnings.simplefilter("ignore")
            server._log_tool_call("get_stock_list", {"ok": True}, 5, trace_id=trace_id)
        blob = "".join(c.args[0] for c in stderr.write.call_args_list
                       if c.args and isinstance(c.args[0], str))
        lines = [json.loads(ln) for ln in blob.splitlines() if ln.strip().startswith("{")]
        self.assertTrue(lines, "stderr 输出中未找到 JSON 事件行")
        self.assertEqual(lines[-1]["trace_id"], trace_id)

    def test_records_append_auto_trace_id(self):
        """日检记录自动附加 trace_id。"""
        import tempfile
        from pathlib import Path
        import config
        from storage import records
        tmp = tempfile.mkdtemp(prefix="test_trace_")
        with (mock.patch.object(config, "DATA_DIR", Path(tmp)),
              mock.patch.object(records, "datetime") as clock):
            clock.now.return_value = datetime(2026, 8, 16)
            records.append({"date": "20260816", "task": "close", "ok": True})
            recs = records.recent(1)
        self.assertEqual(len(recs), 1)
        self.assertEqual(len(recs[0]["trace_id"]), 12)


class EngineBaseUrlTest(unittest.TestCase):
    """0.10.30：MCP 取址与 config 同源（内嵌 webui 时引擎=127.0.0.1）。

    回归 2026-09-07~10 fnOS 故障：`_base_url()` 此前无条件回落 DEFAULT_HOST
    （100.66.1.5 = NAS Tailscale），容器未注入 STOCKDB_HOST 时 MCP 全链路
    （get_kline/get_stock_list + 打板采集/仓库沉淀快照）打到隧道地址，隧道一断
    即 `<urlopen error timed out>`；同容器的 app.py 探针走 config 却正常。
    """

    def test_embedded_uses_config(self):
        """内嵌模式（config 可导入）→ 取址即 config.STOCKDB_HOST/PORT。"""
        import config
        with mock.patch.object(config, "STOCKDB_HOST", "127.0.0.1"), \
             mock.patch.object(config, "STOCKDB_PORT", 7899):
            self.assertEqual(server._base_url(), "http://127.0.0.1:7899")

    def test_embedded_never_defaults_to_tailscale(self):
        """内嵌模式默认不得落在 DEFAULT_HOST（Tailscale 隧道地址）。"""
        import config
        with mock.patch.object(config, "STOCKDB_HOST", "127.0.0.1"), \
             mock.patch.object(config, "STOCKDB_PORT", 7899):
            self.assertNotIn(server.DEFAULT_HOST, server._base_url())

    def test_standalone_falls_back_to_default(self):
        """config 不可导入（独立运行）→ 回退 DEFAULT_HOST/PORT，行为不变。"""
        with mock.patch.dict(sys.modules, {"config": None}):
            self.assertEqual(
                server._base_url(),
                f"http://{server.DEFAULT_HOST}:{server.DEFAULT_PORT}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
