import json
import os
import tempfile
import unittest
from unittest import mock

import gui


class RepeatScheduleTests(unittest.TestCase):
    def test_manual_match_does_not_reset_the_existing_timer(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.multiple(
            gui, SCHEDULE_FILE=os.path.join(folder, "schedule.json"),
            QUEUE_FILE=os.path.join(folder, "queue.json"), INPUT_FILE=os.path.join(folder, "input.json"),
            RESULT_FILE=os.path.join(folder, "last.json")
        ), mock.patch.object(gui.mk, "log_hook"), mock.patch.object(gui.mk, "app_phase", "game_closed"), \
                mock.patch.object(gui.mk, "run_mode", "running"), mock.patch.object(
                    gui.mk, "run_queue", return_value=True):
            app = gui.App()
            app.job_type = "yanyun"
            app.set_repeat_moyu(True)
            before = app.repeat_snapshot()
            with open(gui.SCHEDULE_FILE, "rb") as handle:
                saved = handle.read()
            app.run_keeper([{"id": gui.REPEAT_MOYU_ID}], {}, repeat_moyu=False)
            self.assertIn("已关闭燕云后台", app.last_result)
            self.assertEqual(app.repeat_snapshot(), before)
            with open(gui.SCHEDULE_FILE, "rb") as handle:
                self.assertEqual(handle.read(), saved)

    def test_only_terminal_summary_is_restored_after_a_local_restart(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.multiple(
            gui, SCHEDULE_FILE=os.path.join(folder, "schedule.json"),
            QUEUE_FILE=os.path.join(folder, "queue.json"), INPUT_FILE=os.path.join(folder, "input.json"),
            RESULT_FILE=os.path.join(folder, "result.json")
        ), mock.patch.object(gui.mk, "log_hook"), mock.patch.object(gui.mk, "app_phase", "game_closed"):
            app = gui.App()
            app.last_result = "已确认匹配，已关闭燕云后台 · 75.7 秒"
            app.job_type = "yanyun"
            app.enqueue_log("原始记录中的角色编号")
            app.save_last_result()
            with open(gui.RESULT_FILE, encoding="utf-8") as handle:
                self.assertNotIn("角色编号", handle.read())
            gui.mk.app_phase = "idle"
            restored = gui.App()
            restored.load_last_result()
            dash = restored.dashboard()
            self.assertEqual(dash["state"], "idle")
            self.assertEqual(dash["phase"], "game_closed")
            self.assertEqual(gui.mk.app_phase, "idle")
            self.assertEqual(dash["last_result"], app.last_result)
            self.assertEqual(dash["finished_at"], app.finished_at)
            self.assertFalse(dash["repeat"]["enabled"])
            self.assertFalse(dash["prefer_front"])
            self.assertIsNone(restored.worker)
            with open(gui.RESULT_FILE, "w", encoding="utf-8") as handle:
                handle.write("broken")
            clean = gui.App()
            clean.load_last_result()
            self.assertEqual(clean.last_result, "")

    def test_remembering_foreground_mode_does_not_reschedule(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.multiple(
            gui, SCHEDULE_FILE=os.path.join(folder, "schedule.json"),
            QUEUE_FILE=os.path.join(folder, "queue.json"),
            INPUT_FILE=os.path.join(folder, "input.json")
        ), mock.patch.object(gui.mk, "log_hook"), mock.patch.object(gui.time, "time", return_value=100.):
            app = gui.App()
            self.assertFalse(app.prefer_front)
            app.set_repeat_moyu(True)
            scheduled = app.repeat_snapshot()
            self.assertEqual(app.set_input_preference(True), (True, ""))
            self.assertEqual(scheduled, app.repeat_snapshot())
            restored = gui.App()
            self.assertTrue(restored.prefer_front)
            with mock.patch.object(restored, "_launch_jobs", return_value=(True, "")) as launch:
                self.assertTrue(restored.start_repeat_moyu()[0])
                self.assertTrue(launch.call_args.args[1]["foreground_clicks"])
                self.assertTrue(launch.call_args.args[1]["scheduled"])
            restored.recording = True
            self.assertFalse(restored.set_input_preference(False)[0])
            self.assertTrue(gui.App().prefer_front)
            restored.recording = False
            self.assertTrue(restored.set_input_preference(False)[0])
            self.assertFalse(gui.App().prefer_front)

    def test_repeat_schedule_persists_and_restores(self):
        with tempfile.TemporaryDirectory() as folder:
            schedule = os.path.join(folder, "schedule.json")
            queue = os.path.join(folder, "queue.json")
            with mock.patch.object(gui, "SCHEDULE_FILE", schedule), mock.patch.object(
                gui, "QUEUE_FILE", queue
            ):
                app = gui.App()
                ok, error = app.set_repeat_moyu(True)

                self.assertTrue(ok)
                self.assertEqual(error, "")
                self.assertTrue(app.repeat_snapshot()["enabled"])
                self.assertEqual(
                    app.repeat_snapshot()["interval_seconds"], 30 * 60
                )
                with open(schedule, "r", encoding="utf-8") as handle:
                    saved = json.load(handle)
                self.assertTrue(saved["moyu_enabled"])

                restored = gui.App()
                self.assertTrue(restored.repeat_snapshot()["enabled"])
                self.assertGreater(restored.repeat_snapshot()["next_at"], 0)

                restored.set_repeat_moyu(False)
                self.assertFalse(restored.repeat_snapshot()["enabled"])
                self.assertEqual(restored.repeat_snapshot()["next_at"], 0)

    def test_launcher_starts_python_without_terminal(self):
        path = os.path.join(gui.ROOT, "scripts", "launcher.swift")
        with open(path, "r", encoding="utf-8") as handle:
            source = handle.read()

        self.assertIn("后台启动 python（不打开终端）", source)
        self.assertIn("FileHandle.nullDevice", source)
        self.assertNotIn("task.arguments = [startCommand]", source)

    def test_web_launcher_reuses_one_server_and_opens_browser(self):
        path = os.path.join(gui.ROOT, "start.command")
        with open(path, "r", encoding="utf-8") as handle:
            source = handle.read()

        self.assertIn('"$ROOT/gui.py" --serve', source)
        self.assertIn("logs/gui.url", source)
        self.assertIn("open_existing", source)
        self.assertIn('ps -p "$pid" -o command=', source)
        self.assertNotIn("launchctl submit", source)
        self.assertIn("start_new_session=True", source)
        self.assertIn("stdin=subprocess.DEVNULL", source)
        self.assertNotIn("nohup ", source)
        self.assertIn('/usr/bin/open "$url"', source)


if __name__ == "__main__":
    unittest.main()
