"""Do not use a real phone or a live input device during tests."""
import contextlib
import unittest
from unittest import mock

import mirror_keeper as mk


class CloseGameTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(mk, "ALLOW_SCREEN_CAPTURE", True))
        self.calls = {}
        for name, value in {
            "should_stop": False, "capture_denied": False, "screen_tcc_denied": False,
            "window_info": {"outer": (0,0,975,487), "window_id": 33},
            "send_hotkey": True, "sleep_wait": True, "go_home": True, "log": None,
            "set_phase": None, "silent_drag": True, "_prepare_directed_input": True,
            "phone_screen_kind": "app", "_read_switcher": ("unknown", 0),
        }.items():
            self.calls[name] = stack.enter_context(mock.patch.object(mk, name, return_value=value))
        stack.enter_context(mock.patch.object(mk, "point_in_window", side_effect=lambda x,y:(x,y)))

    def set_orientation(self, angle):
        size = (975, 487) if angle else (457, 1005)
        self.calls["window_info"].return_value = {"outer": (100, 55, *size), "window_id": 33}

    def test_requires_two_consistent_cards_and_reopens_switcher_to_check(self):
        for angle in (0,-90,90):
            with self.subTest(angle=angle):
                for c in self.calls.values():
                    c.reset_mock()
                self.set_orientation(angle)
                self.calls["_read_switcher"].side_effect = [("yanyun", angle)]*2 + [("different_card",angle)]*2
                self.assertTrue(mk.kill_game_background())
                self.calls["silent_drag"].assert_called_once()
                x,y,u,v = self.calls["silent_drag"].call_args.args
                self.assertTrue((angle==0 and x==u and y>v) or
                                (angle==-90 and x>u and y==v) or
                                (angle==90 and x<u and y==v))
                self.assertEqual(self.calls["send_hotkey"].call_args_list, [mock.call("cmd-2")]*2)

    def test_no_misdirected_swipes(self):
        for states in ([("unknown",0)] * 2, [("different_card",0)],
                       [("yanyun",-90),("other_position",-90)], [("yanyun",-90),("yanyun",0)]):
            self.calls["_read_switcher"].side_effect=states
            self.assertFalse(mk.kill_game_background())
            self.calls["silent_drag"].assert_not_called()

    def test_ignored_switcher_shortcut_retries_only_from_home_and_slides_once(self):
        self.calls["phone_screen_kind"].side_effect = ["rotating", "home"]
        self.calls["_read_switcher"].side_effect = (
            [("unknown", 0)] * 2 + [("yanyun", -90)] * 2 + [("different_card", -90)] * 2)
        self.assertTrue(mk.kill_game_background())
        self.assertEqual(self.calls["send_hotkey"].call_args_list, [mock.call("cmd-2")] * 3)
        self.calls["silent_drag"].assert_called_once()

    def test_retry_does_not_repeat_when_shortcut_still_ignored(self):
        self.calls["phone_screen_kind"].return_value = "home"
        self.calls["_read_switcher"].return_value = ("unknown", 0)
        self.assertFalse(mk.kill_game_background())
        self.assertEqual(self.calls["send_hotkey"].call_count, 2)
        self.calls["silent_drag"].assert_not_called()

    def test_delayed_switcher_needs_no_second_shortcut(self):
        self.calls["_read_switcher"].side_effect = (
            [("unknown", 0)] + [("yanyun", -90)] * 2 + [("different_card", -90)] * 2)
        self.assertTrue(mk.kill_game_background())
        self.assertEqual(self.calls["send_hotkey"].call_count, 2)
        self.calls["silent_drag"].assert_called_once()

    def test_never_reports_a_shifted_card_as_closed(self):
        self.set_orientation(0)
        self.calls["phone_screen_kind"].return_value = "home"
        self.calls["_read_switcher"].side_effect=[("yanyun",0)]*2 + [("other_position",0)]
        self.assertFalse(mk.kill_game_background())
        self.calls["silent_drag"].assert_called_once()
        self.calls["send_hotkey"].assert_called_once_with("cmd-2")

    def test_transition_cannot_select_next_app(self):
        self.set_orientation(0)
        self.calls["_read_switcher"].side_effect=[("yanyun",0)]*2 + [("unknown",0)]
        self.assertFalse(mk.kill_game_background())
        self.calls["silent_drag"].assert_called_once()

    def test_rotating_or_replaced_window_cannot_receive_a_stale_swipe(self):
        for changed in ({"outer": (0, 0, 457, 1005), "window_id": 33},
                        {"outer": (0, 0, 975, 487), "window_id": 51}):
            with self.subTest(changed=changed):
                self.calls["window_info"].side_effect = [
                    {"outer": (0, 0, 975, 487), "window_id": 33}, changed]
                self.calls["_read_switcher"].side_effect = [("yanyun", -90)] * 2
                self.assertFalse(mk.kill_game_background())
                self.calls["silent_drag"].assert_not_called()

    def test_looks_closed_until_switcher_is_reopened(self):
        self.calls["_read_switcher"].side_effect = [
            ("yanyun", -90), ("yanyun", -90), ("different_card", -90), ("yanyun", 0)]
        self.assertFalse(mk.kill_game_background())
        self.calls["silent_drag"].assert_called_once()
        self.assertEqual(self.calls["send_hotkey"].call_count, 2)

    def test_rotation_may_finish_between_swipe_and_verification(self):
        self.calls["_read_switcher"].side_effect = [
            ("yanyun", 90), ("yanyun", 90), ("different_card", 0), ("different_card", 0)]
        self.assertTrue(mk.kill_game_background())
        self.calls["silent_drag"].assert_called_once()

    def test_window_orientation_inconsistent_with_card_skips_input(self):
        self.set_orientation(0)
        self.calls["_read_switcher"].side_effect = [("yanyun", 90)] * 2
        self.assertFalse(mk.kill_game_background())
        self.calls["silent_drag"].assert_not_called()

    def test_capture_blocked_means_no_input(self):
        self.calls["capture_denied"].return_value=True
        self.assertFalse(mk.kill_game_background())
        for name in ("silent_drag","go_home","send_hotkey","_prepare_directed_input"):
            self.calls[name].assert_not_called()


class HomeShortcutTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for fn in ("should_stop", "capture_denied", "screen_tcc_denied"):
            stack.enter_context(mock.patch.object(mk, fn, return_value=False))
        for fn in ("sleep_wait", "log", "set_phase", "save_shot"):
            stack.enter_context(mock.patch.object(mk, fn, return_value=True))
        self.hotkey = stack.enter_context(mock.patch.object(mk, "send_hotkey", return_value=True))
        self.frame = stack.enter_context(mock.patch.object(mk, "phone_screen_kind"))

    def test_home_transition_waits_for_window_to_finish_rotating(self):
        self.frame.side_effect = ["app", "home"]
        self.assertTrue(mk.go_home({"attempts": 1}))
        self.hotkey.assert_called_once_with("cmd-1")

    def test_square_window_is_never_an_actionable_desktop(self):
        self.frame.side_effect = ["rotating", "rotating", "home"]
        self.assertTrue(mk.go_home({"attempts": 1}))
        self.assertEqual(self.frame.call_count, 3)
        self.hotkey.assert_called_once_with("cmd-1")

    def test_stuck_rotation_has_a_limit(self):
        self.frame.return_value = "rotating"
        self.assertFalse(mk.go_home({"attempts": 1}))
        self.assertEqual(self.frame.call_count, 5)
        self.hotkey.assert_called_once_with("cmd-1")

    def test_spotlight_requires_an_extra_home_only_if_visible(self):
        self.frame.side_effect = ["unknown", "search", "home"]
        self.assertTrue(mk.go_home({"attempts": 1}))
        self.assertEqual(self.hotkey.call_args_list, [mock.call("cmd-1")] * 2)

    def test_unrecognized_frame_never_authorizes_extra_input(self):
        self.frame.return_value = "unknown"
        self.assertFalse(mk.go_home({"attempts": 1}))
        self.hotkey.assert_called_once_with("cmd-1")


class DialogLabelTests(unittest.TestCase):
    def test_only_exact_prompt_and_separate_button_are_allowed(self):
        from PIL import Image
        frame=Image.new("L",(1950,974),50)
        def box(text,x,y):
            return {"text":text,"x":x,"y":y,"w":.1,"h":.06}
        for label,button,ok in (("账号已在线，是否继续登录？","确认",True),
                                 ("账号已在线，是否继续登录？","取消",False),
                                 ("是否继续登录？","确认",False),
                                 ("账号已在线，是否继续登录？其他","确认",False),
                                 ("是否购买？","确认",False)):
            with self.subTest(label=label,button=button), mock.patch.object(
                    mk,"_read_region",return_value=[box(label,.1,.22),box(button,.2,.79)]):
                point=mk._online_confirm_point(frame)
                self.assertEqual(bool(point),ok)
