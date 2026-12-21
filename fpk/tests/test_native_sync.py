"""Offline tests for the fnOS StockDB service. No engine, filesystem data or updater needed."""
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch, Mock
import importlib.util

spec = importlib.util.spec_from_file_location("native_candidate", Path(__file__).resolve().parents[1] / "free-stockdb/app/bin/ui_server.py")
ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui)
SUCCESS = "Success: 同步已 100% 完成"


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 21, 15, 50, tzinfo=tz)


class NativeSync(TestCase):
    def setUp(self):
        self.enterContext(patch.object(ui, "datetime", Clock))
        self.enterContext(patch.object(ui, "_sync_state", {}))
        self.enterContext(patch.object(ui, "_catalog_cache", {"at": 1, "val": "old"}))
        self.enterContext(patch.object(ui, "CURRENT_FILE", Mock(**{"exists.return_value": False})))
        self.enterContext(patch.object(ui, "UPDATER_BIN", Mock(**{"exists.return_value": True})))
        self.copy = self.enterContext(patch.object(ui.shutil, "copy2"))
        self.log = self.enterContext(patch.object(ui, "_append_sync_log"))
        self.engine = self.enterContext(patch.object(ui, "_engine_get", return_value=b'{"ok":true,"remote":1}'))
        self.rows = [{"code": "000001", "date": 20261221}, {"code": "000001", "date": 20261218}]
        self.json = self.enterContext(patch.object(ui, "_engine_json",
            side_effect=lambda cmd, key, timeout: {"0": ["000001"]} if cmd == "get" else self.rows))
        self.proc = self.enterContext(patch.object(ui.subprocess, "Popen")).return_value
        self.proc.wait.return_value = 0

    def run_case(self, expected, output=SUCCESS):
        self.proc.stdout = BytesIO(output.encode("utf-8"))
        result = ui.run_sync()
        self.assertIs(result["ok"], expected)
        self.assertIs(ui._sync_state["last_ok"], expected)
        self.assertFalse(ui._sync_state["running"])
        self.assertEqual(sum(SUCCESS in c.args[0] for c in self.log.call_args_list), int(expected))
        self.copy.assert_not_called()
        return result["note"]

    def test_schedule_runs_once_across_polling_and_restart(self):
        # Run the real sync function inline with the same fake updater and engine.
        with TemporaryDirectory() as tmp:
            stamp = Path(tmp) / "last_auto_sync.txt"
            self.enterContext(patch.object(ui, "LAST_AUTO_FILE", stamp))
            self.enterContext(patch.object(ui, "SCHEDULE_FILE", Path(tmp) / "schedule.txt"))
            stop = self.enterContext(patch.object(ui, "_stop_event"))
            threads = self.enterContext(patch.object(ui.threading, "Thread"))
            threads.return_value.start.side_effect = lambda: threads.call_args.kwargs["target"](
                *threads.call_args.kwargs["args"])
            ui._sync_state["running"] = False
            self.proc.stdout = BytesIO(SUCCESS.encode("utf-8"))
            # Three ticks at 15:50, then a restart during the same minute.
            for _ in range(2):
                stop.wait.side_effect = [False, False, False, True]
                ui._scheduler_loop()
            self.assertEqual(stamp.read_text(encoding="utf-8").strip(), "2026-12-21")
            threads.return_value.start.assert_called_once_with()
            self.assertEqual(ui._sync_state["last_trigger"], "scheduled")
            self.assertIs(ui._sync_state["last_ok"], True)
            self.engine.assert_called_once_with("?cmd=reload&t=1", timeout=10.0)
            self.assertEqual(sum(SUCCESS in c.args[0] for c in self.log.call_args_list), 1)

    def test_schedule_skips_disabled_weekend_other_time_and_busy(self):
        stop = self.enterContext(patch.object(ui, "_stop_event"))
        threads = self.enterContext(patch.object(ui.threading, "Thread"))
        stamp = self.enterContext(patch.object(ui, "LAST_AUTO_FILE"))
        stamp.exists.return_value = False
        schedule = self.enterContext(patch.object(ui, "_read_schedule"))
        clock = self.enterContext(patch.object(ui, "datetime"))
        for setting, day, busy in (("disabled", 21, False), ("15:50", 20, False),
                                   ("15:51", 21, False), ("15:50", 21, True)):
            with self.subTest(setting=setting, day=day, busy=busy):
                schedule.return_value = setting
                clock.now.return_value = datetime(2026, 12, day, 15, 50)
                ui._sync_state["running"] = busy
                stop.wait.side_effect = [False, True]
                ui._scheduler_loop()
                threads.assert_not_called()
                stamp.write_text.assert_not_called()

    def test_success_only_after_confirmation(self):
        self.assertIn("20261221", self.run_case(True, "25/25\r[log] " + SUCCESS + "！\n"))
        self.engine.assert_called_once_with("?cmd=reload&t=1", timeout=10.0)
        self.assertIsNone(ui._catalog_cache["val"])

    def test_reload_rejects_nested_wrong_or_missing_ack(self):
        for body in (None, b'err', b'{"ok":true}', b'{"ok":false,"details":{"ok":true}}', b'{"ok":true,"remote":0}'):
            with self.subTest(body=body):
                self.engine.return_value = body
                self.assertIn("重载成功确认", self.run_case(False))
        self.json.assert_not_called()

    def test_codes_alive_but_all_four_months_empty(self):
        self.rows = []
        self.assertIn("四个月", self.run_case(False))
        self.assertEqual([c.args[1] for c in self.json.call_args_list[1:]],
                         [f"日k:000001:2026{m:02}*" for m in (12, 11, 10, 9)])

    def test_stale_row_future_and_noise_never_prove_freshness(self):
        self.rows = [{"code": "000001", "date": 20261218}, {"code": "000001", "date": 20261222},
                     {"code": "000001", "other": 20261221}, {"code": "000001", "date": 20261200},
                     {"code": "600000", "date": 20261221}]
        self.assertIn("20261218", self.run_case(False))

    def test_code_list_unavailable(self):
        self.json.side_effect = None
        self.json.return_value = None
        self.assertIn("未响应", self.run_case(False))

    def test_partial_marker_and_exit_error(self):
        self.run_case(False, "Success: 同步已 30% 完成")
        self.run_case(False, "error after " + SUCCESS)
        self.proc.wait.return_value = 1
        self.run_case(False, SUCCESS)
        self.engine.assert_not_called()

    def test_error_after_download_even_without_final_newline(self):
        self.run_case(False, SUCCESS + "\nauth failed")
        self.engine.assert_not_called()


if __name__ == "__main__":
    main()
