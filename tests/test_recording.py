import contextlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import mirror_keeper as mk
import recording

original_capture = mk.capture_window


class RecordingTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for key, value in {
            "DATA_DIR": str(root), "LOG_DIR": str(root / "logs"),
            "CONFIG_DIR": str(root / "configs"), "RECORD_DIR": str(root / "records"),
            "_active_recording": None, "log_hook": None, "run_mode": "running",
        }.items():
            stack.enter_context(patch.object(mk, key, value))
        self.log = stack.enter_context(patch.object(mk, "log"))
        self.capture = stack.enter_context(patch.object(mk, "capture_window", side_effect=AssertionError))
        self.outer = dict(x=100, y=50, w=800, h=400)

    def test_capture_free_record_edit_save_and_reload(self):
        rec, _ = mk.start_hand_recording("跑图")
        first, _ = mk.append_hand_click(cg=(300, 250), outer=self.outer, pressed_at=8)
        second, _ = mk.append_hand_click(cg=(500, 150), outer=self.outer, pressed_at=8.21, end=(700, 250))
        self.assertEqual((first["fx"], first["fy"], first["wait"]), (0.25, 0.5, 0.3))
        self.assertEqual((second["end_fx"], second["end_fy"], second["wait"]), (0.75, 0.5, 0.21))
        draft, _ = mk.finish_hand_recording()
        self.assertEqual(mk.recording_detail(draft["id"])["actions"], [first, second])
        second["wait"] = 1.25
        result, err = mk.save_hand_recording(rec["id"], name="测试", actions=[second, first], speed=2)
        self.assertFalse(err)
        doc = mk.recording_detail(rec["id"])
        self.assertEqual(doc["name"], "测试")
        self.assertEqual(doc["speed"], 2)
        self.assertEqual(doc["actions"][0]["type"], "swipe")
        self.assertEqual(doc["actions"][0]["i"], 1)
        self.assertTrue(mk.is_coordinate_replay(result["cfg"]))
        self.assertFalse(mk.discard_hand_recording(rec["id"])[0])
        self.capture.assert_not_called()

    def test_observer_rejects_hidden_and_outside_actions(self):
        pointer = Mock()
        pointer.button.side_effect = [False, True, False, True, False, True, False]
        pointer.position.side_effect = [(12, 12), (12, 12), (300, 200), (350, 200), (400, 200), (420, 250)]
        pointer.mirror_at.side_effect = [None, self.outer, None, self.outer, self.outer]
        stop = Mock()
        stop.wait.side_effect = [False] * 6 + [True]
        action = Mock()
        recording.observe(pointer, 123, stop, action)
        action.assert_called_once()
        self.assertEqual(action.call_args.args[0], (400, 200))
        self.assertEqual(action.call_args.args[3], (420, 250))

    def test_bad_coordinates_or_delays_cannot_be_saved(self):
        for bad in ({"fx": 1.5}, {"fy": float("nan")}, {"wait": -1}, {"wait": float("inf")}, {"type": "anything"}):
            with self.assertRaises(ValueError):
                mk.normalize_actions([{"fx": .5, "fy": .5, **bad}])
        for rid in ("../not-a-recording", "", "rec_../example", "yanyun_moyu"):
            self.assertIsNone(mk.recording_folder(rid))

    def test_replay_speed_and_current_geometry(self):
        info = {"outer": (100, 50, 800, 400), "content": (100, 78, 800, 372)}
        step = {"speed": 2, "actions": [
            {"type": "tap_point", "fx": .25, "fy": .5, "wait": 1.2},
            {"type": "swipe", "fx": .25, "fy": .5, "end_fx": .75, "end_fy": .25, "wait": 2},
        ]}
        with patch.object(mk, "window_info", return_value=info), patch.object(mk, "sleep_wait", return_value=True) as wait, \
                patch.object(mk, "silent_click_screen", return_value=True) as tap, \
                patch.object(mk, "silent_drag", return_value=True) as drag:
            self.assertTrue(mk.replay_recording(step))
            self.assertEqual(wait.call_args_list[0].args, (.6,))
            self.assertLessEqual(wait.call_args_list[1].args[0], 1)
            self.assertEqual(tap.call_args.args, (300, 250))
            drag.assert_called_once_with(300, 250, 700, 150)
        self.capture.assert_not_called()

    def test_no_hid_or_focus_even_when_legacy_step_forces_it(self):
        with patch.object(mk, "ensure_click_bin", return_value=True), patch.object(mk, "get_mirror_pid", return_value=77), \
                patch.object(mk, "window_info", return_value={"window_id": 42}), \
                patch("mirror_input.window_gesture", return_value=True) as gesture, \
                patch.object(mk, "run_cmd", return_value=(0,"","")) as run:
            self.assertTrue(mk.silent_click_screen(121, 78, force_hid=True))
            self.assertTrue(mk.game_click_screen(120, 76))
            self.assertTrue(mk.raw_click_screen(122, 77))
            self.assertTrue(mk.send_hotkey("cmd-1", focus=True))
            self.assertTrue(mk.send_text("测试", focus=True))
            self.assertFalse(mk.silent_swipe_scroll(120, 75, 1))
            self.assertEqual(run.call_count, 2)
            self.assertEqual(gesture.call_count, 3)
            for call in gesture.call_args_list:
                self.assertEqual(call.args[0], 77)
                self.assertEqual(call.args[1]["window_id"], 42)
                self.assertTrue(call.kwargs["background"])
            for call in run.call_args_list:
                self.assertEqual(call.args[0][0], mk.CLICK_BIN)
                self.assertIn("77", call.args[0])
                self.assertNotIn("hid", " ".join(call.args[0]))

    def test_foreground_choice_lasts_one_run_even_on_error(self):
        with patch.object(mk, "_run_queue", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                mk.run_queue([], {"foreground_clicks": True})
        self.assertFalse(mk.foreground_clicks.get())

    def test_scheduled_success_does_not_archive_repeated_frames(self):
        directory = Path(mk.DATA_DIR) / "shots"
        def run(*args):
            self.assertTrue(mk._scheduled_run.get())
            mk.start_shot_run()
            for name in ("moyu_state_home", "moyu_state_matching", "at_home"):
                self.assertEqual(mk.save_shot(name), "")
            self.assertFalse(directory.exists())
            return True
        with patch.object(mk, "_run_queue", side_effect=run), patch.object(mk, "SHOT_DIR", str(directory)), \
                patch.object(mk, "_shot_run", ""), patch.object(mk, "_shot_seq", 0), \
                patch.object(mk, "_last_saved_shot", None):
            self.assertTrue(mk.run_queue([], {"scheduled": True}))
        self.assertFalse(mk._scheduled_run.get())
        self.capture.assert_not_called()

    def test_window_guard_does_not_reactivate_a_window_after_user_switches(self):
        info = {"outer": (0, 0, 457, 1005), "window_id": 33}
        token = mk.foreground_clicks.set(True)
        self.addCleanup(mk.foreground_clicks.reset, token)
        with patch.object(mk, "get_mirror_pid", return_value=71), \
                patch.object(mk, "_active_pid", side_effect=[83, 71, 71]), \
                patch.object(mk, "_prepare_directed_input") as activate, \
                patch.object(mk, "window_info", side_effect=[dict(info, window_id=44), info]), \
                patch("mirror_input.window_gesture", return_value=True) as emit:
            self.assertFalse(mk.silent_drag(205, 500, 205, 100, expected_window=info))
            self.assertFalse(mk.silent_drag(205, 500, 205, 100, expected_window=info))
            emit.assert_not_called()
            self.assertTrue(mk.silent_drag(205, 500, 205, 100, expected_window=info))
            emit.assert_called_once()
            activate.assert_not_called()

    def test_idle_sensor_failure_does_not_authorize_focus_or_raise(self):
        with patch.object(mk, "input_idle_seconds", side_effect=[None, None]), \
                patch.object(mk.time, "sleep"), patch.object(mk.time, "time", side_effect=[0, .1, 3]):
            self.assertFalse(mk.wait_for_user_idle(min_idle=.8, timeout=2.))

    def test_enlarge_uses_only_directed_shortcut_and_never_resets(self):
        with patch.object(mk, "window_info", side_effect=[{"outer": (0, 0, 880, 440)}, {"outer": (0, 0, 975, 487)}]), \
                patch.object(mk, "send_hotkey", return_value=True) as hotkey, patch.object(mk, "sleep_wait", return_value=True):
            self.assertTrue(mk.ensure_mirror_large())
            hotkey.assert_called_once_with("cmd-+")

    def test_denied_screen_access_never_asks_automatically(self):
        with patch.object(mk, "screen_capture_authorized", return_value=False) as preflight, \
                patch.object(mk, "note_capture_fail"), patch.object(mk, "screen_tcc_denied", return_value=False):
            self.assertFalse(mk.ensure_screen_capture_access())
            preflight.assert_called_once_with(request=False)
        with patch.object(mk, "capture_denied", return_value=True), patch.object(mk, "run_cmd") as run:
            self.assertFalse(original_capture(force=True))
            run.assert_not_called()
