"""Device-free regression coverage for resuming the Yanyun state machine."""

import contextlib
import unittest
from unittest import mock

import mirror_keeper as mk


def words(*texts):
    return [
        {"text": text, "x": 0.42, "y": 0.66, "w": 0.16, "h": 0.04}
        for text in texts
    ]


class YanyunRecognitionTests(unittest.TestCase):
    def setUp(self):
        self.orientation = mock.patch.object(mk, "is_landscape", return_value=False)
        self.orientation.start()
        self.addCleanup(self.orientation.stop)

    def test_recognizes_mirror_and_phone_entry_states(self):
        cases = (
            ("connecting", words("正在连接 iPhone")),
            ("connection_failed", words("连接失败，请重试")),
            ("lock", words("解锁 iPhone 以继续")),
            ("search", words("搜索", "取消", "Siri建议")),
            ("wrong_app", words("微信", "聊天")),
            ("splash", words("ID:0422791884", "仗剑长啸万里同行")),
            ("start_game", words("开始游戏")),
        )
        for expected, items in cases:
            with self.subTest(state=expected):
                self.assertEqual(mk.moyu_progress(items), expected)

    def test_online_confirmation_overrides_underlying_menu_and_matching(self):
        for background in ("同游", "觉障林", "开始匹配", "退出匹配"):
            with self.subTest(background=background):
                self.assertEqual(
                    mk.moyu_progress(words(background, "账号已在线，是否继续登录？")),
                    "online_confirm",
                )

    def test_announcement_overrides_underlying_menu_and_matching(self):
        for background in ("同游", "止戈", "开始匹配", "正在匹配"):
            with self.subTest(background=background):
                self.assertEqual(
                    mk.moyu_progress(words(background, "2.8.5版本更新公告")),
                    "announcement",
                )

    def test_split_continue_button_is_recognized_and_tapped_from_its_box(self):
        items = [
            {"text": "继续", "x": 0.42, "y": 0.66, "w": 0.08, "h": 0.04},
            {"text": "游戏", "x": 0.51, "y": 0.66, "w": 0.08, "h": 0.04},
        ]
        self.assertEqual(mk.moyu_progress(items), "continue_game")
        with mock.patch.object(mk, "log"), \
             mock.patch.object(mk, "in_window_safe", return_value=True), \
             mock.patch.object(mk, "find_continue_icon", return_value=None) as icon:
            fx, fy, source = mk.find_continue_target(items)
        self.assertAlmostEqual(fx, 0.505)
        self.assertAlmostEqual(fy, 0.68)
        self.assertEqual(source, "ocr")
        icon.assert_not_called()

    def test_backwards_observations_are_invalid(self):
        for before, after in (
            ("juezhanglin", "hud"), ("match_ready", "home"),
            ("hud", "announcement"), ("matching", "online_confirm"),
        ):
            with self.subTest(before=before, after=after):
                self.assertEqual(mk.moyu_transition_status(before, after), "invalid")
        self.assertEqual(mk.moyu_transition_status("hud", "unknown"), "pending")
        self.assertEqual(mk.moyu_transition_status("hud", "hud"), "same")
        self.assertEqual(mk.moyu_transition_status("hud", "tongyou"), "forward")

    def test_low_signal_text_does_not_guess_home_lock_or_connection_failure(self):
        for items in ([], words("设置"), words("输入密码"), words("重试"), words("前往", "目标")):
            with self.subTest(items=items):
                self.assertEqual(mk.moyu_progress(items), "unknown")


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        self.now += 0.01
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += max(0.01, seconds)

    def sleep_wait(self, seconds):
        self.sleep(seconds)
        return True


class YanyunFlowResumeTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.clock = FakeClock()
        self.stack.enter_context(mock.patch.object(mk, "time", self.clock))
        self.stack.enter_context(mock.patch.object(mk, "app_phase", "idle"))
        self.calls = {}
        returns = {
            "log": None, "save_shot": None, "set_phase": None,
            "record_error": None, "ensure_mirror_ready": True,
            "vision_ready": True, "ensure_mirror_large": True, "wait_mirror_ready": True, "unlock_if_needed": True,
            "wait_if_paused": True, "should_stop": False,
            "screen_tcc_denied": False, "capture_denied": False,
            "has_window": True, "capture_window": True, "ocr_roi_items": [],
            "is_landscape": False, "is_portrait_window": True,
            "point_in_window": (300, 400), "resolve_moyu_tap": None,
            "back_button_pos": (0.9, 0.1), "find_continue_target": (0.5, 0.7, "ocr"),
            "ocr_hit_to_outer": (0.5, 0.7), "continue_fallback_point": (0.5, 0.7),
            "silent_click_screen": True, "game_click_screen": True,
            "tap_text": True,
            "open_search": True, "type_search_and_open": True,
            "_wake_moyu_screen": True, "go_home": True,
            "try_unlock": True, "restart_mirror": True,
            "open_mirror": True, "kill_game_background": True,
            "read_account": True, "username_near": (None, None),
            "send_hotkey": True, "send_text": True, "set_current_account": None,
            "find_back_button": None, "tap_point": True,
        }
        for name, result in returns.items():
            self.calls[name] = self.stack.enter_context(
                mock.patch.object(mk, name, return_value=result)
            )
        self.stack.enter_context(
            mock.patch.object(mk, "sleep_wait", side_effect=self.clock.sleep_wait)
        )
        self.stack.enter_context(mock.patch.object(mk, "ALLOW_SCREEN_CAPTURE", True))
        self.stack.enter_context(mock.patch.object(
            mk, "_yanyun_frame_target", side_effect=lambda state, *_: (state, None),
        ))

    def run_flow(self, states, **options):
        frames = iter(states)
        last = [states[-1]]
        samples = {
            "connecting": words("正在连接 iPhone"),
            "connection_failed": words("连接失败，请重试"),
            "lock": words("解锁 iPhone 以继续"),
            "home": words("天气", "日历"),
            "search": words("搜索", "取消", "Siri建议"),
            "wrong_app": words("微信", "聊天"),
            "launching": words("正在加载"),
            "splash": words("光敏性癫痫"),
            "start_game": words("开始游戏"),
            "announcement": words("2.8.5版本更新公告"),
            "continue_game": words("继续游戏"),
            "online_confirm": words("账号已在线，是否继续登录？"),
            "enter_game": words("进入江湖"),
            "hud": words("位移", "轻击"),
            "tongyou": words("同游"),
            "zhige": words("止戈"),
            "juezhanglin": words("觉障林"),
            "match_ready": words("开始匹配"),
            "matching": words("退出匹配"),
            "unknown": [],
        }

        def read_frame(*args, **kwargs):
            last[0] = next(frames, last[0])
            self.clock.sleep(0.1)
            return samples[last[0]]

        with mock.patch.object(mk, "ocr_items", side_effect=read_frame) as reader:
            self.reader = reader
            return mk.run_moyu_flow({
                "timeout": 20, "interval": 0.2,
                "stage_confirmations": 2, "matching_confirmations": 2,
                "transition_timeout": 3, **options,
            })

    def assert_no_phone_actions(self):
        for name in (
            "silent_click_screen", "game_click_screen", "tap_text",
            "open_search", "type_search_and_open", "_wake_moyu_screen", "go_home",
            "try_unlock", "restart_mirror", "kill_game_background",
            "send_hotkey", "send_text", "tap_point",
        ):
            with self.subTest(action=name):
                self.calls[name].assert_not_called()

    def test_playing_goal_finishes_from_each_confirmed_in_game_page(self):
        for state in ("hud", "tongyou", "zhige", "juezhanglin", "match_ready", "matching"):
            with self.subTest(state=state):
                for call in self.calls.values():
                    call.reset_mock()
                self.assertTrue(self.run_flow([state, state], goal="playing"))
                self.assert_no_phone_actions()
                self.calls["ensure_mirror_ready"].assert_called_once_with(wait_connected=False)

    def test_playing_goal_requires_confirmation_before_finishing(self):
        self.assertTrue(self.run_flow(["hud", "unknown", "hud", "hud"], goal="playing"))
        self.assert_no_phone_actions()

    def test_default_goal_returns_home_only_after_matching_is_confirmed(self):
        self.assertTrue(self.run_flow(["matching", "unknown", "matching", "matching"]))
        self.calls["kill_game_background"].assert_not_called()
        self.calls["go_home"].assert_called_once()
        self.calls["tap_text"].assert_not_called()
        self.calls["game_click_screen"].assert_not_called()

        self.assertEqual(self.calls["capture_window"].call_args_list, [mock.call(force=True)] * 4)
        self.assertEqual(self.reader.call_args_list, [mock.call(accurate=False, recapture=False)] * 4)

    def test_failed_home_confirmation_does_not_report_success(self):
        self.calls["go_home"].return_value = False
        self.assertFalse(self.run_flow(["matching"], matching_confirmations=3))
        self.assertEqual(self.reader.call_count, 3)
        self.calls["go_home"].assert_called_once()
        self.calls["kill_game_background"].assert_not_called()

    def test_configured_cleanup_only_runs_after_consecutive_matching_frames(self):
        self.assertTrue(self.run_flow(
            ["matching", "unknown", "matching", "matching"], close_after_match=True))
        self.assertEqual(self.reader.call_count, 4)
        self.calls["kill_game_background"].assert_called_once()
        self.calls["go_home"].assert_not_called()
        self.calls["silent_click_screen"].assert_not_called()
        self.calls["set_phase"].assert_called_with("game_closed")

    def test_unconfirmed_cleanup_does_not_start_another_match(self):
        self.calls["kill_game_background"].return_value = False
        self.assertFalse(self.run_flow(["matching"], close_after_match=True))
        self.calls["kill_game_background"].assert_called_once()
        self.calls["silent_click_screen"].assert_not_called()
        self.assertEqual(mk.run_problem["action"], "check")
        self.assertEqual(mk.run_problem["code"], "close")

    def test_capture_failure_cannot_confirm_from_a_cached_frame(self):
        self.calls["capture_window"].side_effect = [True, False]
        self.assertFalse(self.run_flow(["matching"]))
        self.assertEqual(self.reader.call_count, 1)
        self.assert_no_phone_actions()

    def test_landscape_template_sequence_uses_each_confirmed_action_once(self):
        self.calls["is_landscape"].return_value = True
        pages = [
            ("announcement", (0.94, 0.1)), ("continue_game", (0.78, 0.5)),
            ("hud", (0.9, 0.1)), ("tongyou", (0.85, 0.65)), ("zhige", (0.5, 0.8)),
            ("juezhanglin", (0.25, 0.5)), ("match_ready", (0.85, 0.9)),
            ("matching", (0.85, 0.9)),
        ]
        frames = [page for page in pages for _ in range(2)]
        with mock.patch.object(mk, "_yanyun_frame_target", side_effect=frames):
            self.assertTrue(self.run_flow(["unknown"]))
        self.assertEqual(self.calls["capture_window"].call_count, len(frames))
        tags = [c.kwargs["tag"] for c in self.calls["silent_click_screen"].call_args_list]
        self.assertEqual(tags, [
            "(close announcement)", "(continue game)", "(char menu)", "(tongyou)",
            "(zhige)", "(juezhanglin)", "(start_match)",
        ])
        self.calls["go_home"].assert_called_once()
        self.calls["kill_game_background"].assert_not_called()
        self.calls["_wake_moyu_screen"].assert_not_called()

    def test_loading_id_and_moving_button_do_not_count_as_ready_frames(self):
        frames = [
            ("hud", None), ("hud", None), ("hud", (.48, .08)), ("hud", (.86, .09)),
            ("hud", (.868, .091)), ("wrong_app", None), ("wrong_app", None),
        ]
        clicked_at = []
        def mark(*args, **kwargs):
            clicked_at.append(self.reader.call_count)
            return True
        self.calls["silent_click_screen"].side_effect = mark
        with mock.patch.object(mk, "_yanyun_frame_target", side_effect=frames):
            self.assertFalse(self.run_flow(["unknown"]))
        self.assertEqual(clicked_at, [5])
        self.calls["go_home"].assert_called_once()

    def test_identical_target_during_rotation_still_needs_two_stable_frames(self):
        self.calls["is_landscape"].side_effect = [False, True, True]
        with mock.patch.object(mk, "_yanyun_frame_target", return_value=("hud", (.83, .09))):
            self.assertTrue(self.run_flow(["unknown"], goal="playing"))
        self.assertEqual(self.reader.call_count, 3)
        self.assert_no_phone_actions()

    def test_announcement_needs_a_visible_back_button(self):
        self.calls["is_landscape"].return_value = True
        with mock.patch.object(mk, "_yanyun_frame_target", side_effect=lambda state, *_: (state, None)):
            self.assertFalse(self.run_flow(["announcement"] * 2 + ["hud"] * 2, goal="playing"))
        self.calls["silent_click_screen"].assert_not_called()
        self.calls["go_home"].assert_called_once()

    def test_unknown_landscape_returns_without_blind_taps(self):
        self.calls["is_landscape"].return_value = True
        with mock.patch.object(mk, "_yanyun_frame_target", return_value=("unknown", None)):
            self.assertFalse(self.run_flow(["unknown"], max_wakes=1))
        self.calls["_wake_moyu_screen"].assert_not_called()
        self.calls["go_home"].assert_called_once()
        self.calls["restart_mirror"].assert_not_called()

    def test_no_wake_on_transient_landscape_or_with_zero_budget(self):
        self.calls["is_landscape"].return_value = True
        with mock.patch.object(mk, "_yanyun_frame_target", side_effect=lambda state, *_: (state, None)):
            self.assertTrue(self.run_flow(["unknown", "hud", "hud"], goal="playing"))
        self.assert_no_phone_actions()

    def test_stopping_during_last_match_check_cancels_home(self):
        self.calls["is_landscape"].return_value = True
        def stop_on_second_frame(*args):
            if self.reader.call_count == 2:
                self.calls["should_stop"].return_value = True
            return "matching", (0.85, 0.9)
        with mock.patch.object(mk, "_yanyun_frame_target", side_effect=stop_on_second_frame):
            self.assertFalse(self.run_flow(["matching"]))
        self.assert_no_phone_actions()

    def test_unexpected_page_returns_instead_of_clicking_another_menu(self):
        self.assertFalse(self.run_flow([
            "match_ready", "match_ready", "home", "home", "matching", "matching",
        ]))
        self.calls["silent_click_screen"].assert_called_once()
        self.assertEqual(self.calls["silent_click_screen"].call_args.kwargs["tag"], "(start_match)")
        self.calls["game_click_screen"].assert_not_called()
        self.calls["kill_game_background"].assert_not_called()
        self.calls["go_home"].assert_called_once()

    def test_stale_home_phase_does_not_override_current_game_page(self):
        with mock.patch.object(mk, "app_phase", "home"):
            self.assertTrue(self.run_flow(["hud", "hud"], goal="playing"))
        self.assert_no_phone_actions()

    def test_in_progress_connection_can_reach_game_without_initial_unlock(self):
        for state in ("connecting", "launching"):
            with self.subTest(state=state):
                for call in self.calls.values():
                    call.reset_mock()
                self.assertTrue(self.run_flow([state, state, "hud", "hud"], goal="playing"))
                self.calls["wait_mirror_ready"].assert_not_called()
                self.calls["unlock_if_needed"].assert_not_called()
                self.assert_no_phone_actions()

    def test_correct_path_requires_each_menu_and_matching_confirmation(self):
        pages = ["tongyou", "zhige", "juezhanglin", "match_ready", "matching"]
        self.assertTrue(self.run_flow([page for page in pages for _ in range(2)]))
        self.assertEqual([c.kwargs["tag"] for c in self.calls["silent_click_screen"].call_args_list],
                         ["(tongyou)", "(zhige)", "(juezhanglin)", "(start_match)"])
        self.calls["go_home"].assert_called_once()

    def test_wrong_next_menu_stops_without_a_second_click(self):
        self.assertFalse(self.run_flow(["tongyou"] * 2 + ["match_ready"] * 2))
        self.calls["silent_click_screen"].assert_called_once()
        self.calls["go_home"].assert_called_once_with({"attempts": 1})
        self.calls["restart_mirror"].assert_not_called()

    def test_each_known_entry_page_executes_its_own_next_action(self):
        cases = (
            ("home", "open_search"), ("search", "send_hotkey"),
            ("splash", "_wake_moyu_screen"),
            ("continue_game", "silent_click_screen"),
            ("enter_game", "silent_click_screen"), ("start_game", "silent_click_screen"),
        )
        for state, action in cases:
            with self.subTest(state=state):
                for call in self.calls.values():
                    call.reset_mock()
                self.assertTrue(self.run_flow([state, state, "hud", "hud"], goal="playing"))
                self.calls[action].assert_called_once()
                self.calls["kill_game_background"].assert_not_called()
                if state != "home":
                    self.calls["open_search"].assert_not_called()

    def test_connection_failure_and_lock_stop_without_touching_phone(self):
        for page in ("lock", "connection_failed"):
            self.assertFalse(self.run_flow([page, page]))
            self.assert_no_phone_actions()

    def test_home_only_opens_search_and_never_types_into_another_app(self):
        self.assertFalse(self.run_flow(["home", "home", "wrong_app", "wrong_app"]))
        self.calls["open_search"].assert_called_once()
        self.calls["send_text"].assert_not_called()
        self.calls["send_hotkey"].assert_not_called()
        self.calls["go_home"].assert_called_once()

    def test_cold_start_retries_zoom_once_on_a_recognised_page_then_rechecks(self):
        self.calls["ensure_mirror_large"].side_effect = [False, True]
        self.assertTrue(self.run_flow(["home"] * 4 + ["hud"] * 2, goal="playing"))
        self.assertEqual(self.reader.call_count, 6)
        self.assertEqual(self.calls["ensure_mirror_large"].call_count, 2)
        self.calls["open_search"].assert_called_once()
        self.calls["send_text"].assert_not_called()

    def test_controls_without_role_menu_return_without_waiting_for_full_load_timer(self):
        frames = [("continue_game", (.75, .53))] * 2 + [("missing_menu", None)] * 3
        with mock.patch.object(mk, "_yanyun_frame_target", side_effect=frames):
            self.assertFalse(self.run_flow(["unknown"], launch_wait=45, close_after_match=True))
        self.assertEqual(mk.run_problem["code"], "missing_menu")
        self.assertEqual(mk.run_problem["action"], "check")
        self.assertLess(self.clock.now, 1005)
        self.calls["silent_click_screen"].assert_called_once()
        self.calls["kill_game_background"].assert_not_called()
        self.calls["go_home"].assert_called_once_with({"attempts": 1})

    def test_brief_controls_before_role_menu_do_not_interrupt_loading(self):
        frames = ([("missing_menu", None)] * 2 + [("hud", (.84, .10))] * 2
                  + [("tongyou", (.8, .7))] * 2 + [("wrong_app", None)] * 2)
        with mock.patch.object(mk, "_yanyun_frame_target", side_effect=frames):
            self.assertFalse(self.run_flow(["unknown"], close_after_match=True))
        self.assertEqual([c.kwargs["tag"] for c in self.calls["silent_click_screen"].call_args_list],
                         ["(char menu)", "(tongyou)"])
        self.assertEqual(mk.run_problem["code"], "wrong_app")

    def test_search_result_must_be_confirmed_before_return(self):
        with mock.patch.object(mk, "_yanyun_frame_target", side_effect=[
            ("home", None), ("home", None), ("search", None), ("search", None),
            ("search_result", (.17, .20)), ("unknown", None),
            ("search_result", (.17, .20)), ("search_result", (.17, .20)),
            ("hud", (.89, .1)), ("hud", (.89, .1)),
        ]):
            self.assertTrue(self.run_flow(["unknown"], goal="playing"))
        self.calls["send_text"].assert_called_once_with("燕云十六声")
        self.assertEqual(self.calls["send_hotkey"].call_args_list, [
            mock.call("cmd-a", focus=True), mock.call("return", focus=True)])
        self.calls["silent_click_screen"].assert_not_called()

    def test_empty_search_never_presses_return_and_explains_failure(self):
        self.assertFalse(self.run_flow(["search"]))
        self.calls["send_text"].assert_called_once()
        self.calls["send_hotkey"].assert_called_once_with("cmd-a", focus=True)
        self.calls["silent_click_screen"].assert_not_called()
        self.assertEqual(mk.run_problem["action"], "focus")
        self.assertEqual(mk.run_problem["code"], "search_input")
        self.assertLess(self.clock.now, 1010)

    def test_ignored_input_can_use_only_the_recognised_suggestion_once(self):
        with mock.patch.object(mk, "_yanyun_frame_target", return_value=("search", (.39, .2))):
            self.assertFalse(self.run_flow(["unknown"]))
        self.calls["send_hotkey"].assert_called_once_with("cmd-a", focus=True)
        self.calls["silent_click_screen"].assert_called_once()
        self.calls["go_home"].assert_called_once()

    def test_unknown_confirmation_must_never_be_accepted(self):
        for event in ("confirmation", "online_confirm"):
            with self.subTest(event=event), mock.patch.object(
                mk, "_yanyun_frame_target", return_value=(event, None)):
                self.assertFalse(self.run_flow(["unknown"]))
                self.assertEqual(mk.run_problem["code"], "confirmation")
                self.calls["silent_click_screen"].assert_not_called()
                self.calls["send_hotkey"].assert_not_called()
                self.calls["send_text"].assert_not_called()

    def test_exact_login_needs_both_approval_and_a_verified_button(self):
        for enabled, point in ((False, (.82, .69)), (True, None)):
            with self.subTest(enabled=enabled), mock.patch.object(
                    mk, "_yanyun_frame_target", return_value=("online_confirm", point)):
                self.assertFalse(self.run_flow(["unknown"], confirm_online_login=enabled))
                self.calls["silent_click_screen"].assert_not_called()
                self.assertEqual(mk.run_problem["code"], "confirmation")

    def test_authorized_login_confirmed_once_even_if_dialog_persists(self):
        dialog = ("online_confirm", (.82, .69))
        with mock.patch.object(mk, "_yanyun_frame_target", side_effect=[
            dialog, ("unknown", None), dialog, dialog, dialog, dialog, ("hud", None), ("hud", None)
        ]):
            self.assertTrue(self.run_flow(["unknown"], goal="playing", confirm_online_login=True))
        self.calls["silent_click_screen"].assert_called_once()
        self.assertEqual(self.calls["silent_click_screen"].call_args.kwargs["tag"], "(确认继续登录)")
        self.calls["kill_game_background"].assert_not_called()

    def test_stuck_authorized_login_stops_without_clicking_again(self):
        with mock.patch.object(mk, "_yanyun_frame_target", return_value=("online_confirm", (.82, .69))):
            self.assertFalse(self.run_flow(["unknown"], confirm_online_login=True))
        self.calls["silent_click_screen"].assert_called_once()
        self.assertEqual(mk.run_problem["code"], "login_pending")
        self.calls["go_home"].assert_called_once()

    def test_old_match_wait_cannot_force_a_swipe_on_timeout(self):
        with mock.patch.object(mk, "ocr_items", return_value=words("匹配", "排队")):
            self.assertFalse(mk.wait_match_and_kill({"timeout": 1, "interval": .1}))
        self.calls["kill_game_background"].assert_not_called()

    def test_wrong_app_returns_once_and_stops(self):
        self.assertFalse(self.run_flow(["wrong_app", "wrong_app", "hud", "hud"]))
        self.calls["go_home"].assert_called_once_with({"attempts": 1})
        self.calls["restart_mirror"].assert_not_called()

    def test_blank_transient_after_click_waits_for_recognizable_page(self):
        self.assertTrue(self.run_flow([
            "continue_game", "continue_game", "unknown", "unknown", "hud", "hud",
        ], goal="playing"))
        self.calls["silent_click_screen"].assert_called_once()
        self.calls["go_home"].assert_not_called()
        self.calls["restart_mirror"].assert_not_called()
        self.calls["_wake_moyu_screen"].assert_not_called()

    def test_unknown_page_stops_when_recovery_budget_is_zero(self):
        self.assertFalse(self.run_flow(["unknown"]))
        self.calls["go_home"].assert_called_once()
        self.calls["silent_click_screen"].assert_not_called()

    def test_wrong_app_recovery_is_bounded(self):
        self.assertFalse(self.run_flow(["wrong_app"], max_recoveries=1))
        self.calls["go_home"].assert_called_once()
        self.calls["restart_mirror"].assert_not_called()
        self.calls["kill_game_background"].assert_not_called()

    def test_unchanged_button_does_not_repeat_without_limit(self):
        self.assertFalse(self.run_flow(["match_ready"]))
        self.calls["silent_click_screen"].assert_called_once()
        self.calls["kill_game_background"].assert_not_called()
        self.calls["go_home"].assert_called_once()

    def test_capture_permission_loss_stops_before_any_recovery_action(self):
        self.calls["capture_denied"].return_value = True
        self.assertFalse(self.run_flow(["wrong_app"]))
        self.assert_no_phone_actions()

    def test_stop_request_does_not_finish_or_click_even_on_matching_page(self):
        self.calls["should_stop"].return_value = True
        self.assertFalse(self.run_flow(["matching", "matching"]))
        self.assert_no_phone_actions()


class YanyunTaskEntryTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.calls = {}
        returns = {
            "log": None, "log_window_geom": None, "record_error": None,
            "start_run_session": None, "remove_pid": None,
            "ensure_screen_capture_access": True, "should_stop": False,
            "restart_mirror": True, "prepare_task_home": True,
            "open_game_once": True, "run_steps": True, "watch_loop": None,
        }
        for name, result in returns.items():
            self.calls[name] = self.stack.enter_context(
                mock.patch.object(mk, name, return_value=result)
            )
        self.stack.enter_context(mock.patch.object(mk, "current_account", ""))

    @staticmethod
    def config(resume=True):
        return {
            "id": "yanyun_resume_test", "name": "Resume regression",
            "resume_from_current": resume, "restart_mirror_before_run": True,
            "use_common": True, "search": "燕云十六声",
            "steps": [{"type": "moyu_flow", "goal": "playing"}],
        }

    def test_task_resume_preserves_current_page_and_runs_flow_directly(self):
        config = self.config()
        self.assertTrue(mk.run_task(config, manage_session=False))
        self.calls["prepare_task_home"].assert_not_called()
        self.calls["restart_mirror"].assert_not_called()
        self.calls["open_game_once"].assert_not_called()
        self.calls["run_steps"].assert_called_once_with(config["steps"], config)

    def test_queue_resume_does_not_force_restart_or_home_preparation(self):
        config = self.config()
        self.assertTrue(mk.run_queue([config]))
        self.calls["prepare_task_home"].assert_not_called()
        self.calls["restart_mirror"].assert_not_called()
        self.calls["open_game_once"].assert_not_called()
        self.calls["run_steps"].assert_called_once()

    def test_explicit_restart_option_is_respected_for_task_resume(self):
        self.assertTrue(mk.run_task(self.config(), {"kill_mirror": "always"}, manage_session=False))
        self.calls["restart_mirror"].assert_called_once()
        self.calls["prepare_task_home"].assert_not_called()

    def test_explicit_restart_option_is_respected_for_queue_resume(self):
        self.assertTrue(mk.run_queue([self.config()], {"kill_mirror": "always"}))
        self.calls["restart_mirror"].assert_called_once()
        self.calls["prepare_task_home"].assert_not_called()

    def test_non_resume_task_keeps_home_preparation(self):
        self.assertTrue(mk.run_task(self.config(resume=False), manage_session=False))
        self.calls["restart_mirror"].assert_called_once()
        self.calls["prepare_task_home"].assert_called_once()
        self.calls["open_game_once"].assert_called_once()

    def test_replay_skips_capture_preflight_and_home(self):
        cfg = {"use_common": False, "steps": [{"type": "replay_recording", "verify": False}]}
        self.assertTrue(mk.run_queue([cfg]))
        for key in ("ensure_screen_capture_access", "prepare_task_home", "restart_mirror"):
            self.calls[key].assert_not_called()
        self.calls["run_steps"].assert_called_once()

    def test_cli_permission_failure_has_no_phone_side_effects(self):
        self.calls["ensure_screen_capture_access"].return_value = False
        self.assertFalse(mk.run_task(self.config(), {"kill_mirror": "always"}))
        self.calls["start_run_session"].assert_not_called()
        self.calls["restart_mirror"].assert_not_called()
        self.calls["run_steps"].assert_not_called()

    def test_queue_permission_failure_has_no_phone_side_effects(self):
        self.calls["ensure_screen_capture_access"].return_value = False
        self.assertFalse(mk.run_queue([self.config()], {"kill_mirror": "always"}))
        self.calls["restart_mirror"].assert_not_called()
        self.calls["prepare_task_home"].assert_not_called()
        self.calls["run_steps"].assert_not_called()
        self.calls["start_run_session"].assert_not_called()


if __name__ == "__main__":
    unittest.main()
