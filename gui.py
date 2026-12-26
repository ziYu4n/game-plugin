#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用本地网页窗口做界面，避开 macOS 上 Tk 文字/列表空白的问题。"""

import atexit
import json
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mirror_keeper as mk
from recording import Recorder
from storage import atomic_write_json

ROOT = os.path.dirname(os.path.abspath(__file__))
PID_FILE = os.path.join(ROOT, "logs", "gui.pid")
URL_FILE = os.path.join(ROOT, "logs", "gui.url")
UI_FILE = os.path.join(ROOT, "ui", "index.html")
APPWIN_SRC = os.path.join(ROOT, "scripts", "appwin.swift")
APPWIN_BIN = os.path.join(ROOT, "scripts", "appwin")
OVERLAY_SRC = os.path.join(ROOT, "scripts", "overlay.swift")
OVERLAY_BIN = os.path.join(ROOT, "scripts", "overlay")
OVERLAY_CTRL = os.path.join(ROOT, "data", "overlay.lock")
WATCH_SRC = os.path.join(ROOT, "scripts", "clickwatch.swift")
WATCH_BIN = os.path.join(ROOT, "scripts", "clickwatch")
WATCH_CTRL = os.path.join(ROOT, "data", "clickwatch.lock")
QUEUE_FILE = os.path.join(ROOT, "data", "queue.json")
SCHEDULE_FILE = os.path.join(ROOT, "data", "schedule.json")
INPUT_FILE = os.path.join(ROOT, "data", "input-preference.json")
RESULT_FILE = os.path.join(ROOT, "data", "last-run.json")
REPEAT_MOYU_ID = "yanyun_moyu"
REPEAT_MOYU_SECONDS = 30 * 60

STATE_TEXT = {
    "idle": "未开始",
    "running": "运行中",
    "paused": "已暂停",
    "stop": "正在停止",
}
MAX_REQUEST_BYTES = 1024 * 1024


class App:
    def __init__(self):
        self.lock = threading.Lock()
        self.start_lock = threading.Lock()
        self.repeat_lock = threading.Lock()
        self.queue_items = []
        self.logs = []
        self.log_version = 0
        self.last_result = ""
        self.last_phase = ""
        self.finished_at = 0
        self.problem = None
        self.started_at = 0.0
        self.job_type = ""
        self.run_front = False
        self.prefer_front = False
        try:
            with open(INPUT_FILE, encoding="utf-8") as f:
                self.prefer_front = json.load(f).get("allow_foreground") is True
        except (OSError, ValueError, AttributeError):
            pass
        self.worker = None
        self.overlay_proc = None
        self.overlay_locked = False
        self.watch_proc = None
        self.appwin_proc = None
        self.last_calibrate = None
        self._restarting = False
        self.recording = False
        self.recording_count = 0
        self.recording_name = ""
        self.calib_target = ""  # 手校当前选中 key
        self.calib_retap = True  # 校准后是否自动复点（白名单内）
        self._calib_busy_until = 0.0  # 防抖：避免 HID 复点再打到遮罩连环触发
        self.api_base = ""
        self.repeat_moyu_enabled = False
        self.repeat_moyu_next_at = 0.0
        self.repeat_moyu_running = False
        self.repeat_thread = None
        mk.log_hook = self.enqueue_log
        self.load_queue()
        self.load_repeat_schedule()

    def load_last_result(self):
        """仅恢复上次的显示信息，不据此推断手机当前所处的页面。"""
        try:
            with open(RESULT_FILE, encoding="utf-8") as handle:
                saved = json.load(handle)
            if not isinstance(saved, dict) or not all(
                    isinstance(saved.get(key), str) for key in ("last_result", "phase", "job_type")):
                return
            stamp = int(saved["finished_at"])
            if not 0 < stamp <= time.time():
                return
            problem = saved.get("problem")
            if problem is not None and (not isinstance(problem, dict) or not all(
                    isinstance(problem.get(key), str) for key in ("title", "hint", "phase", "action"))):
                return
            self.finished_at = stamp
            self.last_result = saved["last_result"]
            self.last_phase = saved["phase"]
            self.job_type = saved["job_type"]
            self.problem = problem
            when = time.strftime("%m-%d %H:%M:%S", time.localtime(stamp))
            self.enqueue_log("[上次] %s %s" % (when, self.last_result))
        except (OSError, KeyError, TypeError, ValueError, OverflowError):
            pass

    def save_last_result(self):
        self.finished_at = int(time.time())
        self.last_phase = mk.app_phase
        try:
            atomic_write_json(RESULT_FILE, {
                "finished_at": self.finished_at, "phase": self.last_phase,
                "last_result": self.last_result, "job_type": self.job_type, "problem": self.problem,
            })
        except OSError:
            self.enqueue_log("本轮结果未能保存，下一轮仍按原计划运行。")

    def set_input_preference(self, enabled):
        with self.start_lock:
            if self.ui_state() != "idle" or self.recording:
                return False, "请在本轮结束后更改操作方式"
            try:
                atomic_write_json(INPUT_FILE, {"allow_foreground": enabled is True})
            except OSError:
                return False, "保存操作方式失败，请重试"
            self.prefer_front = enabled is True
            return True, ""

    def load_repeat_schedule(self):
        if not os.path.isfile(SCHEDULE_FILE):
            return
        try:
            with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return
        if not isinstance(data, dict) or not data.get("moyu_enabled"):
            return
        self.repeat_moyu_enabled = True
        try:
            saved_next = float(data.get("moyu_next_at") or 0)
        except (TypeError, ValueError):
            saved_next = 0
        # App 重开后，过期任务尽快补跑；未来时间继续沿用。
        self.repeat_moyu_next_at = max(time.time() + 2.0, saved_next)

    def save_repeat_schedule(self):
        with self.repeat_lock:
            data = {
                "moyu_enabled": bool(self.repeat_moyu_enabled),
                "moyu_next_at": float(self.repeat_moyu_next_at or 0),
                "interval_seconds": REPEAT_MOYU_SECONDS,
            }
        try:
            atomic_write_json(SCHEDULE_FILE, data)
        except Exception as e:
            self.enqueue_log("保存觉障林定时设置失败：%s" % e)

    def repeat_snapshot(self):
        with self.repeat_lock:
            return {
                "enabled": bool(self.repeat_moyu_enabled),
                "running": bool(self.repeat_moyu_running),
                "next_at": float(self.repeat_moyu_next_at or 0),
                "interval_seconds": REPEAT_MOYU_SECONDS,
            }

    def set_repeat_moyu(self, enabled):
        enabled = bool(enabled)
        with self.repeat_lock:
            self.repeat_moyu_enabled = enabled
            self.repeat_moyu_next_at = time.time() + 1.0 if enabled else 0.0
        self.save_repeat_schedule()
        if enabled:
            self.enqueue_log("[定时] 已开启：立即运行一次觉障林，之后每 30 分钟运行")
        else:
            self.enqueue_log("[定时] 已关闭：不再启动下一轮觉障林")
        return True, ""

    def start_repeat_scheduler(self):
        if self.repeat_thread and self.repeat_thread.is_alive():
            return
        self.repeat_thread = threading.Thread(target=self._repeat_loop, daemon=True)
        self.repeat_thread.start()

    def _repeat_loop(self):
        while True:
            with self.repeat_lock:
                enabled = self.repeat_moyu_enabled
                next_at = self.repeat_moyu_next_at
                running = self.repeat_moyu_running
            if enabled and not running and next_at and time.time() >= next_at:
                if self.ui_state() == "idle" and not self.recording:
                    ok, err = self.start_repeat_moyu()
                    if not ok:
                        self.enqueue_log("[定时] 觉障林启动失败：%s" % (err or "未知"))
                        with self.repeat_lock:
                            if self.repeat_moyu_enabled:
                                # 未授权时沿用正常调度间隔，避免每 30 秒重复报错。
                                delay = REPEAT_MOYU_SECONDS if mk.screen_tcc_denied() or not mk.can_post_input() else 30.0
                                self.repeat_moyu_next_at = time.time() + delay
                        self.save_repeat_schedule()
            time.sleep(1.0)

    def start_repeat_moyu(self):
        cfg = self.make_queue_item(REPEAT_MOYU_ID)
        if not cfg:
            return False, "找不到觉障林脚本"
        with self.repeat_lock:
            if not self.repeat_moyu_enabled or self.repeat_moyu_running:
                return False, "定时任务未开启或已经在运行"
            self.repeat_moyu_running = True
            self.repeat_moyu_next_at = 0.0
        self.save_repeat_schedule()
        ok, err = self._launch_jobs(
            [dict(cfg)],
            {"kill_mirror": False, "watch_lost": False, "reconnect": False,
             "foreground_clicks": self.prefer_front, "scheduled": True},
            repeat_moyu=True,
            title="定时觉障林",
        )
        if not ok:
            with self.repeat_lock:
                self.repeat_moyu_running = False
            self.save_repeat_schedule()
        return ok, err

    def save_queue(self):
        os.makedirs(os.path.dirname(QUEUE_FILE), exist_ok=True)
        with self.lock:
            ids = [item.get("id") for item in self.queue_items if item.get("id")]
        try:
            atomic_write_json(QUEUE_FILE, {"ids": ids})
        except Exception as e:
            self.enqueue_log("保存执行列表失败：%s" % e)

    def load_queue(self):
        if not os.path.isfile(QUEUE_FILE):
            return
        try:
            with open(QUEUE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return
        ids = data.get("ids") if isinstance(data, dict) else data
        if not isinstance(ids, list):
            return
        items = []
        for sid in ids:
            cfg = self.find_script(sid)
            if not cfg:
                continue
            item = dict(cfg)
            for g in mk.list_groups():
                if g.get("id") == item.get("group"):
                    item["name"] = "%s · %s" % (g.get("name"), item.get("name") or item.get("id"))
                    break
            items.append(item)
        self.queue_items = items

    def make_queue_item(self, sid):
        cfg = self.find_script(sid)
        if not cfg:
            return None
        item = dict(cfg)
        for g in mk.list_groups():
            if g.get("id") == item.get("group"):
                item["name"] = "%s · %s" % (g.get("name"), item.get("name") or item.get("id"))
                break
        return item

    def enqueue_log(self, line):
        with self.lock:
            self.logs.append(line)
            self.log_version += 1
            if len(self.logs) > 300:
                self.logs = self.logs[-300:]

    def ui_state(self):
        if self.worker and self.worker.is_alive():
            if mk.run_mode == "paused":
                return "paused"
            if mk.run_mode == "stop":
                return "stop"
            return "running"
        return "idle"

    def scripts(self):
        return mk.list_groups()

    def find_script(self, sid):
        for cfg in mk.list_configs():
            if cfg.get("id") == sid:
                return cfg
        return None

    def snapshot(self):
        with self.lock:
            queue_items = [
                {"id": item.get("id"), "name": item.get("name") or item.get("id")}
                for item in self.queue_items
            ]
            logs = list(self.logs)
            version = self.log_version
        errors = mk.load_errors().get("items") or []
        return {
            "state": self.ui_state(),
            "error_count": len(errors),
            "groups": self.scripts(),
            "queue": queue_items,
            "logs": logs,
            "log_version": version,
            "last_result": self.last_result,
            "account": mk.current_account or "",
            "account_ts": int(os.path.getmtime(mk.ACCOUNT_IMG)) if os.path.isfile(mk.ACCOUNT_IMG) else 0,
            "shot_ts": int(os.path.getmtime(mk.LAST_SHOT)) if os.path.isfile(mk.LAST_SHOT) else 0,
            "shot_w": (mk._last_metrics.shot_w if mk._last_metrics else None),
            "shot_h": (mk._last_metrics.shot_h if mk._last_metrics else None),
            "shot_px": (mk._last_click or {}).get("shot_px") if isinstance(mk._last_click, dict) else None,
            "shot_py": (mk._last_click or {}).get("shot_py") if isinstance(mk._last_click, dict) else None,
            "shot_fx": (mk._last_click or {}).get("fx") if isinstance(mk._last_click, dict) else None,
            "shot_fy": (mk._last_click or {}).get("fy") if isinstance(mk._last_click, dict) else None,
            "shot_run": getattr(mk, "_shot_run", "") or "",
            "shot_last": getattr(mk, "_last_saved_shot", None),
            "shot_thumbs": mk.list_shot_thumbs(16),
            "overlay_locked": self.overlay_locked,
            "last_calibrate": self.last_calibrate,
            "recording": self.recording,
            "recording_count": self.recording_count,
            "recording_name": self.recording_name,
            "phase": getattr(mk, "app_phase", "") or "",
            "perm_hint": getattr(mk, "_perm_hint", "") or "",
            "calib_target": self.calib_target or "",
            "calib_retap": bool(self.calib_retap),
            "moyu_points": mk.moyu_points_summary(),
            "repeat_moyu": self.repeat_snapshot(),
        }

    def write_overlay_ctrl(self, locked):
        os.makedirs(os.path.dirname(OVERLAY_CTRL), exist_ok=True)
        with open(OVERLAY_CTRL, "w") as f:
            f.write("1" if locked else "0")

    def write_watch_ctrl(self, on):
        os.makedirs(os.path.dirname(WATCH_CTRL), exist_ok=True)
        with open(WATCH_CTRL, "w") as f:
            f.write("1" if on else "0")

    def ensure_overlay(self):
        if self.overlay_proc and self.overlay_proc.poll() is None:
            return True
        if not ensure_overlay_bin():
            self.enqueue_log("[校准] 遮罩工具编译失败")
            return False
        if not self.api_base:
            return False
        callback = self.api_base.rstrip("/") + "/api/calibrate/click"
        try:
            self.overlay_proc = subprocess.Popen(
                [OVERLAY_BIN, OVERLAY_CTRL, callback],
                cwd=ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as e:
            self.enqueue_log("[校准] 启动遮罩失败：%s" % e)
            return False

    def ensure_clickwatch(self):
        def record(start, outer, stamp, end):
            item, err = mk.append_hand_click(cg=start, outer=outer, pressed_at=stamp, end=end)
            if item:
                self.recording_count = item["i"]
                self.enqueue_log("第 %s 步 · %s · 间隔 %.2f 秒" % (
                    item["i"], "滑动" if end else "点击", item["wait"]))
            else:
                self.enqueue_log(err)

        pid = mk.get_mirror_pid()
        if not pid or not mk.has_window():
            return False
        try:
            self.watch_proc = Recorder(pid, record, lambda err: self.enqueue_log("录入中断 " + err))
            return True
        except (OSError, AttributeError) as exc:
            self.enqueue_log("无法录入 %s" % exc)
            return False

    def stop_clickwatch(self):
        if self.watch_proc:
            self.watch_proc.close()
            self.watch_proc = None

    def dashboard(self):
        with self.lock:
            logs = self.logs[-45:]
        entries = []
        for cfg in mk.list_configs():
            if mk.recording_folder(cfg.get("id")):
                entries.append({"id": cfg["id"], "name": cfg.get("name"), "desc": cfg.get("description")})
        if os.path.isdir(mk.RECORD_DIR):
            for rid in os.listdir(mk.RECORD_DIR):
                folder = mk.recording_folder(rid)
                if folder and os.path.isfile(os.path.join(folder, "draft.json")):
                    draft = mk.load_config_file(os.path.join(folder, "draft.json"))
                    if draft:
                        entries.append({"id": rid, "name": draft.get("name"), "draft": True, "desc": "待保存"})
        return {"state": self.ui_state(), "phase": self.last_phase or mk.app_phase, "last_result": self.last_result,
                "finished_at": self.finished_at,
                "problem": self.problem, "prefer_front": self.prefer_front,
                "job_type": self.job_type, "run_front": self.run_front,
                "elapsed": round(time.monotonic() - self.started_at, 1) if self.started_at else 0,
                "recording": self.recording, "count": self.recording_count, "logs": logs,
                "entries": sorted(entries, key=lambda e: e["id"], reverse=True),
                "repeat": self.repeat_snapshot(), "hotkeys": mk.hotkeys_running()}

    def set_overlay_locked(self, locked):
        if self.recording and locked:
            return False, "录制中请不要开遮罩，直接点镜像窗口"
        self.overlay_locked = bool(locked)
        self.write_overlay_ctrl(self.overlay_locked)
        if self.overlay_locked:
            if not self.ensure_overlay():
                return False, "遮罩启动失败，请确认已打开 iPhone 镜像"
            self.enqueue_log("[校准] 已锁定：白半透明遮罩盖在镜像窗口上，点一下就会记坐标")
        else:
            self.enqueue_log("[校准] 已解锁：遮罩已隐藏")
        return True, ""

    def record_calibrate(self, data):
        if self.recording:
            return False, "请先完成录入"
        # HID 复点若打在遮罩上会连环触发；先防抖
        now = time.time()
        if now < float(getattr(self, "_calib_busy_until", 0) or 0):
            return True, ""
        cg = None
        if data.get("cg_x") is not None and data.get("cg_y") is not None:
            try:
                cg = (float(data.get("cg_x")), float(data.get("cg_y")))
            except Exception:
                cg = None
        outer = data.get("outer")
        if not isinstance(outer, dict) and data.get("outer_x") is not None:
            try:
                outer = {
                    "x": float(data.get("outer_x")),
                    "y": float(data.get("outer_y")),
                    "w": float(data.get("outer_w") or data.get("w") or 0),
                    "h": float(data.get("outer_h") or data.get("h") or 0),
                }
            except Exception:
                outer = None
        # 手校禁止再截图：screencapture 会弹「屏幕录制」。有 CG 用窗口几何即可。
        m = mk.current_metrics()
        if not m:
            m = mk.refresh_metrics()
        fx = fy = None
        if data.get("fx") is not None and data.get("fy") is not None:
            try:
                fx = float(data.get("fx"))
                fy = float(data.get("fy"))
            except Exception:
                fx = fy = None
        spx = spy = None
        if cg and m:
            fx, fy = mk.coordlib.screen_to_outer(cg[0], cg[1], m)
            try:
                spx, spy = mk.coordlib.screen_to_shot(cg[0], cg[1], m)
            except Exception:
                spx = spy = None
        elif cg:
            info = mk.window_info()
            if not info:
                return False, "找不到镜像窗口"
            ox, oy, ow, oh = info["outer"]
            if ow <= 0 or oh <= 0:
                return False, "窗口尺寸无效"
            fx = (cg[0] - ox) / float(ow)
            fy = (cg[1] - oy) / float(oh)
            if not isinstance(outer, dict):
                outer = {"x": ox, "y": oy, "w": ow, "h": oh}
        elif fx is not None and fy is not None and m:
            cg = mk.coordlib.outer_to_screen(fx, fy, m)
            try:
                spx, spy = mk.coordlib.screen_to_shot(cg[0], cg[1], m)
            except Exception:
                spx = spy = None
        elif fx is None or fy is None:
            return False, "坐标无效（需要 cg 或 fx/fy）"
        else:
            info = mk.window_info()
            if cg is None and info:
                ox, oy, ow, oh = info["outer"]
                cg = (ox + ow * fx, oy + oh * fy)
        screen_click = cg
        self.last_calibrate = {
            "fx": round(fx, 4),
            "fy": round(fy, 4),
            "space": "outer",
            "cg_x": round(screen_click[0], 1) if screen_click else None,
            "cg_y": round(screen_click[1], 1) if screen_click else None,
            "shot_px": round(spx, 1) if spx is not None else None,
            "shot_py": round(spy, 1) if spy is not None else None,
            "w": (outer or {}).get("w") if isinstance(outer, dict) else data.get("w"),
            "h": (outer or {}).get("h") if isinstance(outer, dict) else data.get("h"),
            "outer": outer or (m.outer.as_dict() if m else None),
            "cg_click": [round(screen_click[0], 1), round(screen_click[1], 1)] if screen_click else None,
        }
        line = "[校准] outer=%.4f,%.4f" % (fx, fy)
        if screen_click:
            line += " screen=%.1f,%.1f" % (screen_click[0], screen_click[1])
        if spx is not None:
            line += " shot=%.0f,%.0f" % (spx, spy)
        self.enqueue_log(line)
        mk.log("INFO", line.replace("[校准] ", "校准 "))
        # 刷么鱼：选了校准目标则写入手校点位，并 HID 复点一次
        target = (self.calib_target or "").strip()
        if target:
            # 立刻占用防抖窗口，挡住后续连环回调
            self._calib_busy_until = time.time() + 1.8
            try:
                outer_dict = None
                if isinstance(outer, dict):
                    outer_dict = outer
                elif m and getattr(m, "outer", None):
                    outer_dict = m.outer.as_dict()
                mk.save_moyu_point(target, fx, fy, cg=cg, outer=outer_dict)
                label = mk.moyu_point_label(target)
                self.enqueue_log("[手校] 已保存「%s」点位 %.4f, %.4f（含锚点）" % (label, fx, fy))
            except Exception as e:
                self.enqueue_log("[手校] 保存失败：%s" % e)
                return True, ""

            do_retap = bool(self.calib_retap) and (target in mk.CALIB_RETAP_SAFE)
            if bool(self.calib_retap) and target not in mk.CALIB_RETAP_SAFE:
                self.enqueue_log("[手校] 「%s」不在复点白名单，只存坐标不复点（防误触）" % label)
                self.write_overlay_ctrl(False)
                self.overlay_locked = False
                return True, ""
            if not do_retap:
                self.write_overlay_ctrl(False)
                self.overlay_locked = False
                self.enqueue_log("[手校] 已保存并解锁（未勾选校准后复点）")
                return True, ""

            def _one_retap():
                # 必须先藏遮罩，否则 HID 再打到遮罩 → 连环复点、鼠标像被锁
                self.write_overlay_ctrl(False)
                self.overlay_locked = False
                time.sleep(0.18)
                try:
                    resolved = mk.resolve_moyu_tap(target)
                    if resolved:
                        fx2, fy2, step_hit = resolved
                        mk.tap_point(fx2, fy2, step=step_hit, source="calibrate")
                    else:
                        mk.tap_point(fx, fy, cg=cg, source="calibrate")
                finally:
                    try:
                        mk.restore_mouse()
                    except Exception:
                        pass
                    self.enqueue_log("[手校] 已复点 1 次并解锁；换目标后再点「锁定游戏」")

            threading.Thread(target=_one_retap, daemon=True).start()
            return True, ""
        # 未选手校目标
        self.enqueue_log("[手校] 请先在列表选中一行再点")
        return True, ""

    def start_recording(self):
        with self.start_lock:
            return self._start_recording()

    def _start_recording(self):
        if self.ui_state() != "idle":
            return False, "正在运行，不能录制"
        if self.recording:
            return False, "已经在录制"
        rec, err = mk.start_hand_recording()
        if not rec:
            return False, err or "无法开始录制"
        # 关掉遮罩，改用无遮罩点击监听
        self.write_overlay_ctrl(False)
        self.overlay_locked = False
        self.recording = True
        self.recording_count = 0
        self.recording_name = rec.get("name") or ""
        if not self.ensure_clickwatch():
            mk.cancel_hand_recording()
            self.recording = False
            self.write_watch_ctrl(False)
            return False, "请先打开并连接 iPhone 镜像，再开始录入"
        self.enqueue_log("—— 开始手点录制：%s ——" % self.recording_name)
        self.enqueue_log("[录制] 无遮罩：直接点 iPhone 镜像窗口，页面会正常变化，每点一步自动记坐标，不截图")
        self.enqueue_log("只记录镜像内可见区域的点击和直线滑动")
        return True, ""

    def stop_recording(self):
        with self.start_lock:
            return self._stop_recording()

    def _stop_recording(self):
        if not self.recording:
            return False, "当前没有在录制", None
        self.stop_clickwatch()
        draft, err = mk.finish_hand_recording()
        self.recording = False
        self.recording_count = 0
        self.recording_name = ""
        if not draft:
            return False, err or "结束录制失败", None
        n = int(draft.get("steps") or 0)
        self.enqueue_log("已录入 %s 步，可以调整顺序和间隔" % n)
        return True, "", mk.recording_detail(draft["id"])

    def save_recording(self, data):
        if self.recording or self.ui_state() != "idle":
            return False, "请先结束当前任务", None
        result, err = mk.save_hand_recording(data.get("id"), name=data.get("name"),
                                             actions=data.get("actions"), speed=data.get("speed", 1))
        if not result:
            return False, err or "保存失败", None
        cfg = result["cfg"]
        self.enqueue_log("已保存 " + cfg["name"])
        return True, "", {"id": cfg["id"], "group": cfg["group"], "path": result["rel"]}

    def import_recording(self, data):
        with self.start_lock:
            if self.recording or self.ui_state() != "idle":
                return None, "请先结束当前任务"
            try:
                steps = mk.normalize_actions(data.get("actions"))
                speed = float(data.get("speed", 1))
                if not 0.5 <= speed <= 3:
                    raise ValueError("倍速无效")
            except (KeyError, ValueError, TypeError, OverflowError) as exc:
                return None, "录入文件格式有误 %s" % exc
            rec, err = mk.start_hand_recording(str(data.get("name") or "导入的操作")[:60])
            if not rec:
                return None, err
            rec["steps"] = steps
            rec["speed"] = speed
            draft, err = mk.finish_hand_recording()
            if not draft:
                return None, err
            return mk.recording_detail(draft["id"]), ""

    def discard_recording(self, data):
        rid = (data or {}).get("id") or ""
        ok, err = mk.discard_hand_recording(rid)
        if ok:
            self.enqueue_log("[录制] 已丢弃未保存的录制：%s" % rid)
        return ok, err or ""

    def cancel_recording(self):
        with self.start_lock:
            return self._cancel_recording()

    def _cancel_recording(self):
        if not self.recording:
            return False, "当前没有在录制"
        self.stop_clickwatch()
        mk.cancel_hand_recording()
        self.recording = False
        self.recording_count = 0
        self.recording_name = ""
        self.enqueue_log("[录制] 已取消")
        return True, ""

    def schedule_self_restart(self, rebuild=False):
        """页面点「重启界面」：默认只拉起新 gui。
        rebuild=True 会删掉并重编工具 → 新 CDHash → 系统再弹屏幕录制/辅助功能，日常禁止。
        """
        if self._restarting:
            return False, "已经在重启"
        if self.ui_state() != "idle":
            try:
                self.stop()
            except Exception:
                pass
        if self.recording:
            try:
                self.cancel_recording()
            except Exception:
                pass
        self._restarting = True
        if rebuild:
            self.enqueue_log("[重启] 将重编工具（会换 CDHash，可能再弹权限）后重启…")
        else:
            self.enqueue_log("[重启] 仅重启界面（不重编工具）…")

        def _go():
            time.sleep(0.35)
            try:
                stop_overlay()
            except Exception:
                pass
            try:
                mk.stop_f12_guardian()
            except Exception:
                pass
            try:
                mk.restore_mouse()
            except Exception:
                pass
            try:
                mk.stop_dotmark()
            except Exception:
                pass
            if rebuild:
                try:
                    force_rebuild_tools()
                except Exception as e:
                    try:
                        self.enqueue_log("[重启] 编译异常：%s（仍继续重启）" % e)
                    except Exception:
                        pass
            try:
                clear_pid()
            except Exception:
                pass
            log_path = os.path.join(ROOT, "logs", "gui-launch.log")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            try:
                logf = open(log_path, "a")
                logf.write("\n%s self-restart rebuild=%s\n" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"), rebuild,
                ))
                logf.flush()
            except Exception:
                logf = subprocess.DEVNULL
            try:
                subprocess.Popen(
                    [sys.executable, os.path.join(ROOT, "gui.py")],
                    cwd=ROOT,
                    stdout=logf,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except Exception as e:
                try:
                    self.enqueue_log("[重启] 拉起新进程失败：%s" % e)
                except Exception:
                    pass
                self._restarting = False
                return
            try:
                if self.appwin_proc and self.appwin_proc.poll() is None:
                    self.appwin_proc.terminate()
            except Exception:
                pass
            try:
                subprocess.call(
                    ["killall", "appwin"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass
            time.sleep(0.2)
            os._exit(0)

        threading.Thread(target=_go, daemon=True).start()
        return True, ""

    def add_queue(self, sid):
        if self.ui_state() != "idle":
            return False, "正在运行"
        item = self.make_queue_item(sid)
        if not item:
            return False, "找不到脚本"
        with self.lock:
            self.queue_items.append(item)
        self.save_queue()
        self.enqueue_log("已加入队列：%s" % (item.get("name") or item.get("id")))
        return True, ""

    def remove_queue(self, index):
        if self.ui_state() != "idle":
            return False, "正在运行"
        with self.lock:
            if index < 0 or index >= len(self.queue_items):
                return False, "没有这项"
            item = self.queue_items.pop(index)
        self.save_queue()
        self.enqueue_log("已取消：%s" % (item.get("name") or item.get("id")))
        return True, ""

    def move_queue(self, index, direction):
        if self.ui_state() != "idle":
            return False, "正在运行"
        with self.lock:
            dest = index + int(direction)
            if index < 0 or index >= len(self.queue_items):
                return False, "没有这项"
            if dest < 0 or dest >= len(self.queue_items):
                return False, "到头了"
            self.queue_items[index], self.queue_items[dest] = self.queue_items[dest], self.queue_items[index]
        self.save_queue()
        return True, ""

    def clear_queue(self):
        if self.ui_state() != "idle":
            return False, "正在运行"
        with self.lock:
            self.queue_items = []
        self.save_queue()
        self.enqueue_log("已清空执行列表")
        return True, ""

    def start(self, options, script_id=None):
        if script_id is not None:
            job = self.make_queue_item(script_id)
            if not job:
                return False, "找不到该脚本，请刷新列表"
            return self._launch_jobs([job], options, title="单次运行")
        with self.lock:
            if not self.queue_items:
                return False, "请先从左侧加入脚本"
            jobs = []
            for item in self.queue_items:
                # 开始前按 id 重新读配置，避免内存里旧步骤（如强制校验）卡住
                fresh = self.make_queue_item(item.get("id")) if item.get("id") else None
                jobs.append(dict(fresh or item))
            self.queue_items = [dict(j) for j in jobs]
        return self._launch_jobs(jobs, options, repeat_moyu=False, title="队列")

    def _launch_jobs(self, jobs, options, repeat_moyu=False, title="队列"):
        with self.start_lock:
            if self.ui_state() != "idle":
                return False, "正在运行"
            if self.recording:
                return False, "请先结束或取消录制"
            if not jobs:
                return False, "没有可运行的脚本"
            if not mk.can_post_input():
                return self.start_problem("input", "需要辅助功能权限", "请在系统设置的「隐私与安全性 → 辅助功能」中允许当前启动程序。")
            if mk.requires_capture(jobs, options) and not mk.ensure_screen_capture_access():
                return self.start_problem("capture", "暂时无法读取镜像", mk.screen_access_failure_hint())
            options = dict(options)
            options["foreground_clicks"] = self.prefer_front or options.get("foreground_clicks") is True
            self.started_at = time.monotonic()
            self.job_type = "replay" if all(mk.is_coordinate_replay(job) for job in jobs) else "yanyun"
            self.run_front = options.get("foreground_clicks") is True
            self.problem = None
            self.last_result = ""
            self.finished_at = 0
            self.last_phase = ""
            mk.app_phase = "idle"
            mk.run_mode = "running"
            self.worker = threading.Thread(
                target=self.run_keeper,
                args=(jobs, options, repeat_moyu),
                daemon=True,
            )
            names = " → ".join(item.get("name") or item.get("id") for item in jobs)
            self.enqueue_log("—— 开始%s：%s ——" % (title, names))
            # 纯手点回放：不要锁遮罩（遮罩会挡视线，也容易误以为没点上）
            self.set_overlay_locked(False)
            if all(mk.is_coordinate_replay(job) for job in jobs):
                self.enqueue_log("[回放] 从当前页面回放，请确保镜像停在录制起点")
            self.worker.start()
            return True, ""

    def start_problem(self, code, title, hint):
        self.problem = dict(code=code, title=title, hint=hint, action="permissions", phase="checking_mirror")
        self.last_result = title
        self.started_at = 0
        self.job_type = ""
        mk.app_phase = "idle"
        self.save_last_result()
        return False, hint

    def run_keeper(self, jobs, options, repeat_moyu=False):
        started = time.monotonic()
        ok = False
        try:
            ok = mk.run_queue(jobs, options)
        except Exception as e:
            mk.log("ERROR", "任务异常退出: %s" % e)
        finally:
            status = "已停止" if mk.should_stop() else ("已完成" if ok else "未完成")
            if not ok and not mk.should_stop():
                self.problem = mk.run_problem or dict(code="failed", title="本轮未完成",
                    hint="请确认 iPhone 镜像已连接并显示起始画面，再试一次。", action="retry", phase=mk.app_phase)
                suffix = {"path_returned": "，已回桌面", "path_unconfirmed": "，未确认回桌面"}.get(mk.app_phase, "")
                status = self.problem["title"] + suffix
            elif ok and all(mk.is_coordinate_replay(job) for job in jobs):
                status = "已发送回放指令"
            elif ok and self.job_type == "yanyun":
                status = "已确认匹配，已关闭燕云后台" if mk.app_phase == "game_closed" else "已确认匹配并回桌面"
            self.started_at = 0.0
            self.last_result = "%s · %.1f 秒" % (status, time.monotonic() - started)
            self.enqueue_log("本轮" + self.last_result)
            self.save_last_result()
            mk.run_mode = "idle"
            if repeat_moyu:
                with self.repeat_lock:
                    self.repeat_moyu_running = False
                    if self.repeat_moyu_enabled:
                        self.repeat_moyu_next_at = time.time() + REPEAT_MOYU_SECONDS
                        next_at = self.repeat_moyu_next_at
                    else:
                        self.repeat_moyu_next_at = 0.0
                        next_at = 0.0
                self.save_repeat_schedule()
                if next_at:
                    self.enqueue_log("[定时] 本轮结束，下次觉障林：%s" % time.strftime(
                        "%H:%M:%S", time.localtime(next_at),
                    ))

    def pause(self):
        if not (self.worker and self.worker.is_alive()):
            return False, "没有在跑"
        if mk.run_mode == "paused":
            mk.run_mode = "running"
            mk.log("INFO", "继续任务")
        else:
            mk.run_mode = "paused"
            mk.log("INFO", "已暂停")
        return True, ""

    def stop(self):
        if not (self.worker and self.worker.is_alive()):
            return False, "没有在跑"
        mk.emergency_stop("界面终止")
        return True, ""


APP = App()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _json(self, code, data):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _html(self):
        with open(UI_FILE, "rb") as f:
            raw = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            raise ValueError("请求长度无效")
        if length < 0 or length > MAX_REQUEST_BYTES:
            raise ValueError("请求内容过大")
        if length <= 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("JSON 格式无效")
        if not isinstance(data, dict):
            raise ValueError("请求内容必须是 JSON 对象")
        return data

    def do_GET(self):
        path = (self.path or "/").split("?")[0]
        if path in ("/", "/index.html"):
            self._html()
            return
        if path == "/api/dashboard":
            self._json(200, APP.dashboard())
            return
        if path == "/api/state":
            self._json(200, APP.snapshot())
            return
        if path == "/api/account.png":
            if not os.path.isfile(mk.ACCOUNT_IMG):
                self._json(404, {"ok": False, "error": "no account"})
                return
            with open(mk.ACCOUNT_IMG, "rb") as f:
                raw = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return
        if path == "/api/shot.png":
            if not os.path.isfile(mk.LAST_SHOT):
                self._json(404, {"ok": False, "error": "no shot"})
                return
            with open(mk.LAST_SHOT, "rb") as f:
                raw = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return
        if path == "/api/shot/file":
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            run_id = (qs.get("run") or [""])[0]
            name = (qs.get("name") or [""])[0]
            fpath = mk.resolve_shot_file(run_id, name)
            if not fpath:
                self._json(404, {"ok": False, "error": "no shot file"})
                return
            with open(fpath, "rb") as f:
                raw = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        # 仅接受本地界面或本机工具的请求，外部网页不能触发任务或申请权限。
        origin = self.headers.get("Origin")
        port = self.server.server_port
        hosts = ("127.0.0.1:%s" % port, "localhost:%s" % port)
        if self.headers.get("Host") not in hosts or (origin and origin not in ("http://" + host for host in hosts)):
            self._json(403, {"ok": False, "error": "请从本机脚本页面操作"})
            return
        try:
            data = self._body()
        except ValueError as e:
            self._json(400, {"ok": False, "error": str(e)})
            return
        path = (self.path or "/").split("?")[0]
        ok, err = False, "未知接口"
        if path == "/api/queue/add":
            ok, err = APP.add_queue(data.get("id"))
        elif path == "/api/queue/remove":
            try:
                index = int(data.get("index", -1))
            except (TypeError, ValueError):
                index = -1
            ok, err = APP.remove_queue(index)
        elif path == "/api/queue/move":
            try:
                index = int(data.get("index", -1))
                direction = int(data.get("dir", 0))
            except (TypeError, ValueError):
                index, direction = -1, 0
            ok, err = APP.move_queue(index, direction)
        elif path == "/api/queue/clear":
            ok, err = APP.clear_queue()
        elif path == "/api/start":
            options = {
                # 勾选=每轮强制重启镜像；登录脚本也可在配置中强制要求。
                "foreground_clicks": data.get("foreground_clicks") is True,
                "kill_mirror": "always" if data.get("kill_mirror", False) else False,
                "watch_lost": bool(data.get("watch_lost", False)),
                "reconnect": bool(data.get("reconnect", False)),
            }
            ok, err = APP.start(options, script_id=data.get("script_id"))
        elif path == "/api/pause":
            ok, err = APP.pause()
        elif path == "/api/stop":
            ok, err = APP.stop()
        elif path == "/api/repeat/moyu":
            ok, err = APP.set_repeat_moyu(bool((data or {}).get("enabled")))
        elif path == "/api/input/preference":
            ok, err = APP.set_input_preference(data.get("foreground_clicks") is True)
        elif path == "/api/clear-errors":
            mk.clear_errors()
            ok, err = True, ""
        elif path == "/api/overlay/lock":
            ok, err = APP.set_overlay_locked(True)
        elif path == "/api/overlay/unlock":
            ok, err = APP.set_overlay_locked(False)
        elif path == "/api/calib/target":
            key = ((data or {}).get("key") or "").strip()
            keys = {p["key"] for p in mk.moyu_points_summary()}
            if key and key not in keys:
                ok, err = False, "未知校准目标，请先在列表里添加"
            else:
                APP.calib_target = key
                if key:
                    APP.enqueue_log("[手校] 目标设为「%s」→ 点「锁定游戏」→ 在镜像上点该按钮" % mk.moyu_point_label(key))
                else:
                    APP.enqueue_log("[手校] 已清空目标")
                ok, err = True, ""
        elif path == "/api/calib/retap":
            APP.calib_retap = bool((data or {}).get("enabled", True))
            APP.enqueue_log("[手校] 校准后复点：" + ("开（仅白名单）" if APP.calib_retap else "关"))
            ok, err = True, ""
        elif path == "/api/calib/add":
            item, err = mk.add_moyu_point((data or {}).get("label"))
            if item:
                APP.calib_target = item["key"]
                APP.enqueue_log("[手校] 已新增「%s」，选中后锁定再点即可校准" % item.get("label"))
                self._json(200, {"ok": True, "item": item, "moyu_points": mk.moyu_points_summary()})
                return
            ok, err = False, err or "新增失败"
        elif path == "/api/calib/rename":
            ok, err = mk.rename_moyu_point((data or {}).get("key"), (data or {}).get("label"))
            if ok:
                self._json(200, {"ok": True, "moyu_points": mk.moyu_points_summary()})
                return
        elif path == "/api/calib/delete":
            key = ((data or {}).get("key") or "").strip()
            ok, err = mk.delete_moyu_point(key)
            if ok:
                if APP.calib_target == key:
                    APP.calib_target = ""
                self._json(200, {"ok": True, "moyu_points": mk.moyu_points_summary()})
                return
        elif path == "/api/calib/clear":
            ok, err = mk.clear_moyu_point_coords((data or {}).get("key"))
            if ok:
                self._json(200, {"ok": True, "moyu_points": mk.moyu_points_summary()})
                return
        elif path == "/api/calib/move":
            ok, err = mk.move_moyu_point((data or {}).get("key"), (data or {}).get("dir", 0))
            if ok:
                self._json(200, {"ok": True, "moyu_points": mk.moyu_points_summary()})
                return
        elif path == "/api/calibrate/click":
            ok, err = APP.record_calibrate(data)
        elif path == "/api/record/get":
            detail = mk.recording_detail(data.get("id"))
            self._json(200 if detail else 404, {"ok": bool(detail), "record": detail,
                                               "error": "" if detail else "未找到录入"})
            return
        elif path == "/api/record/import":
            detail, err = APP.import_recording(data)
            self._json(200 if detail else 400, {"ok": bool(detail), "record": detail, "error": err})
            return
        elif path == "/api/record/start":
            ok, err = APP.start_recording()
        elif path == "/api/record/stop":
            ok, err, pending = APP.stop_recording()
            if ok:
                self._json(200, {
                    "ok": True,
                    "recording": APP.recording,
                    "recording_count": APP.recording_count,
                    "pending_save": pending,
                })
            else:
                self._json(400, {"ok": False, "error": err})
            return
        elif path == "/api/record/save":
            ok, err, extra = APP.save_recording(data)
            if ok:
                self._json(200, {"ok": True, "saved": extra})
            else:
                self._json(400, {"ok": False, "error": err})
            return
        elif path == "/api/record/discard":
            ok, err = APP.discard_recording(data)
            if ok:
                self._json(200, {"ok": True})
            else:
                self._json(400, {"ok": False, "error": err})
            return
        elif path == "/api/script/delete":
            sid = data.get("id")
            if not mk.recording_folder(sid) or APP.ui_state() != "idle" or APP.recording:
                self._json(400, {"ok": False, "error": "仅能在空闲时删除自定义录入"})
                return
            ok, err = mk.delete_script(sid)
            if ok:
                APP.enqueue_log("[脚本] 已删除手点脚本：%s" % ((data or {}).get("id") or ""))
                # 若队列里有同名项一并去掉
                try:
                    with APP.lock:
                        APP.queue_items = [
                            q for q in APP.queue_items
                            if (q.get("id") != (data or {}).get("id"))
                        ]
                except Exception:
                    pass
                self._json(200, {"ok": True})
            else:
                self._json(400, {"ok": False, "error": err or "删除失败"})
            return
        elif path == "/api/script/get":
            detail, err = mk.get_script_detail((data or {}).get("id"))
            if detail:
                self._json(200, {
                    "ok": True,
                    "script": detail,
                    "step_types": mk.STEP_TYPE_CATALOG,
                    "moyu_points": mk.moyu_points_summary(),
                    "groups": [{"id": g["id"], "name": g["name"]} for g in mk.list_groups()],
                })
            else:
                self._json(400, {"ok": False, "error": err or "找不到脚本"})
            return
        elif path == "/api/script/create":
            detail, err = mk.create_script(
                (data or {}).get("name"),
                group=(data or {}).get("group") or "yanyun",
                use_common=bool((data or {}).get("use_common", False)),
            )
            if detail:
                APP.enqueue_log("[脚本] 已新建：%s" % detail.get("name"))
                self._json(200, {"ok": True, "script": detail})
            else:
                self._json(400, {"ok": False, "error": err or "新建失败"})
            return
        elif path == "/api/group/create":
            item, err = mk.create_group((data or {}).get("name"))
            if item:
                APP.enqueue_log("[分组] 已新建：%s" % item.get("name"))
                self._json(200, {"ok": True, "group": item, "groups": mk.list_groups()})
            else:
                self._json(400, {"ok": False, "error": err or "新建失败"})
            return
        elif path == "/api/group/rename":
            ok, err = mk.rename_group((data or {}).get("id"), (data or {}).get("name"))
            if ok:
                self._json(200, {"ok": True, "groups": mk.list_groups()})
            else:
                self._json(400, {"ok": False, "error": err or "重命名失败"})
            return
        elif path == "/api/group/delete":
            ok, err = mk.delete_group((data or {}).get("id"))
            if ok:
                APP.enqueue_log("[分组] 已删除：%s" % ((data or {}).get("id") or ""))
                self._json(200, {"ok": True, "groups": mk.list_groups()})
            else:
                self._json(400, {"ok": False, "error": err or "删除失败"})
            return
        elif path == "/api/script/meta":
            ok, err = mk.update_script_meta((data or {}).get("id"), data or {})
            if ok:
                detail, _ = mk.get_script_detail((data or {}).get("id"))
                self._json(200, {"ok": True, "script": detail})
            else:
                self._json(400, {"ok": False, "error": err or "保存失败"})
            return
        elif path == "/api/script/step/add":
            ok, err, extra = mk.add_script_step(
                (data or {}).get("id"),
                step=(data or {}).get("step"),
                kind=(data or {}).get("type") or (data or {}).get("kind"),
            )
            if ok:
                self._json(200, {"ok": True, **(extra or {})})
            else:
                self._json(400, {"ok": False, "error": err or "新增失败"})
            return
        elif path == "/api/script/step/update":
            ok, err, extra = mk.update_script_step(
                (data or {}).get("id"),
                (data or {}).get("index"),
                (data or {}).get("step"),
            )
            if ok:
                self._json(200, {"ok": True, **(extra or {})})
            else:
                self._json(400, {"ok": False, "error": err or "更新失败"})
            return
        elif path == "/api/script/step/delete":
            ok, err, extra = mk.delete_script_step(
                (data or {}).get("id"), (data or {}).get("index"),
            )
            if ok:
                self._json(200, {"ok": True, **(extra or {})})
            else:
                self._json(400, {"ok": False, "error": err or "删除失败"})
            return
        elif path == "/api/script/step/move":
            ok, err, extra = mk.move_script_step(
                (data or {}).get("id"),
                (data or {}).get("index"),
                (data or {}).get("dir", 0),
            )
            if ok:
                self._json(200, {"ok": True, **(extra or {})})
            else:
                self._json(400, {"ok": False, "error": err or "移动失败"})
            return
        elif path == "/api/record/cancel":
            ok, err = APP.cancel_recording()
        elif path == "/api/perm-check":
            authorized = mk.ensure_screen_capture_access(
                request=(data or {}).get("request") is True
            )
            self._json(200, {
                "ok": True,
                "perm": {
                    "authorized": bool(authorized),
                    "hint": (
                        "屏幕录制权限正常，可以开始任务"
                        if authorized else
                        mk.screen_access_failure_hint()
                    ),
                },
            })
            return
        elif path == "/api/self-restart":
            # 默认绝不重编：删 bin 重编会换 CDHash，屏幕录制/辅助功能再弹窗
            rebuild = bool((data or {}).get("rebuild", False))
            ok, err = APP.schedule_self_restart(rebuild=rebuild)
            if ok:
                self._json(200, {
                    "ok": True,
                    "msg": "正在重编并重启…" if rebuild else "正在重启界面…",
                })
            else:
                self._json(400, {"ok": False, "error": err or "重启失败"})
            return
        if ok:
            self._json(200, {
                "ok": True,
                "calibrate": APP.last_calibrate,
                "recording": APP.recording,
                "recording_count": APP.recording_count,
            })
        else:
            self._json(400, {"ok": False, "error": err})


def pick_port():
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # 维护重启可复用当前网页的地址，其他启动继续分配空闲端口。
    try:
        requested = int(os.getenv("GAME_PLUGIN_PORT", "0"))
        sock.bind(("127.0.0.1", requested if 1024 <= requested <= 65535 else 0))
    except (OSError, ValueError):
        sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def ensure_appwin():
    if os.path.isfile(APPWIN_BIN) and os.path.getmtime(APPWIN_BIN) >= os.path.getmtime(APPWIN_SRC):
        return True
    code = subprocess.call(["swiftc", "-O", "-o", APPWIN_BIN, APPWIN_SRC], cwd=ROOT)
    return code == 0 and os.path.isfile(APPWIN_BIN)


def ensure_overlay_bin():
    if os.path.isfile(OVERLAY_BIN) and os.path.getmtime(OVERLAY_BIN) >= os.path.getmtime(OVERLAY_SRC):
        return True
    code = subprocess.call(["swiftc", "-O", "-o", OVERLAY_BIN, OVERLAY_SRC, "-framework", "Cocoa"], cwd=ROOT)
    return code == 0 and os.path.isfile(OVERLAY_BIN)


def ensure_clickwatch_bin():
    if os.path.isfile(WATCH_BIN) and os.path.getmtime(WATCH_BIN) >= os.path.getmtime(WATCH_SRC):
        return True
    code = subprocess.call(["swiftc", "-O", "-o", WATCH_BIN, WATCH_SRC, "-framework", "Cocoa"], cwd=ROOT)
    return code == 0 and os.path.isfile(WATCH_BIN)


def _remove_bin(path):
    try:
        if os.path.isfile(path):
            os.remove(path)
    except Exception:
        pass


def force_rebuild_tools():
    """删掉旧二进制再按源码重编。会换 CDHash，系统常再弹屏幕录制/辅助功能——仅源码改了才该用。"""
    APP.enqueue_log("[重启] 开始重编工具（会换身份，可能再弹权限）…")
    # gui 侧
    _remove_bin(OVERLAY_BIN)
    _remove_bin(WATCH_BIN)
    _remove_bin(APPWIN_BIN)
    ok_overlay = ensure_overlay_bin()
    ok_watch = ensure_clickwatch_bin()
    ok_appwin = ensure_appwin()
    # mirror_keeper 侧：删 bin 后 ensure 会触发 compile_tool
    for bin_path in (
        mk.CLICK_BIN, mk.HOTKEY_BIN, mk.WININFO_BIN, mk.OCR_BIN, mk.DOTMARK_BIN,
    ):
        _remove_bin(bin_path)
    ok_click = mk.ensure_click_bin()
    ok_hotkey = mk.ensure_hotkey_bin()
    ok_win = mk.ensure_wininfo_bin()
    ok_ocr = mk.ensure_ocr_bin()
    ok_dot = mk.ensure_dotmark_bin()
    parts = [
        ("overlay", ok_overlay), ("clickwatch", ok_watch), ("appwin", ok_appwin),
        ("click", ok_click), ("hotkey", ok_hotkey), ("wininfo", ok_win),
        ("ocr", ok_ocr), ("dotmark", ok_dot),
    ]
    bad = [n for n, ok in parts if not ok]
    if bad:
        APP.enqueue_log("[重启] 编译失败：" + "、".join(bad))
    else:
        APP.enqueue_log("[重启] 工具已全部重编")
    return not bad


def stop_overlay():
    APP.write_overlay_ctrl(False)
    proc = APP.overlay_proc
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    APP.overlay_proc = None
    APP.overlay_locked = False
    if APP.recording:
        APP.stop_recording()
    else:
        APP.stop_clickwatch()


def run_gui():
    port = pick_port()
    url = "http://127.0.0.1:%s/" % port
    APP.api_base = "http://127.0.0.1:%s" % port
    APP.write_overlay_ctrl(False)
    APP.write_watch_ctrl(False)
    APP.load_last_result()
    APP.start_repeat_scheduler()
    atexit.register(stop_overlay)
    atexit.register(mk.stop_f12_guardian)
    atexit.register(mk.restore_mouse)
    atexit.register(mk.stop_dotmark)

    def f12_start_from_idle():
        # 只有用户主动保存了置前偏好，快捷键才可以切换窗口。
        if APP.ui_state() != "idle":
            return
        ok, err = APP.start({
            "foreground_clicks": APP.prefer_front,
            "kill_mirror": False,
            "watch_lost": False,
            "reconnect": False,
        }, script_id=REPEAT_MOYU_ID)
        if not ok:
            mk.log("WARN", "F12 开始失败：%s" % (err or "未知"))

    mk.start_f12_guardian(start_cb=f12_start_from_idle)
    mk.run_mode = "idle"
    APP.enqueue_log("就绪 · 录入和回放不截屏。觉障林只在运行时识别镜像画面。")
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    os.makedirs(os.path.dirname(URL_FILE), exist_ok=True)
    with open(URL_FILE, "w", encoding="utf-8") as f:
        f.write(url + "\n")
    print("GUI_URL=%s" % url, flush=True)
    print("界面地址：%s" % url, flush=True)
    print("提示：随时按 F12 可紧急终止并恢复鼠标", flush=True)
    if "--serve" in sys.argv:
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        httpd.shutdown()
        return
    if "--browser" in sys.argv:
        webbrowser.open(url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        httpd.shutdown()
        return
    opened = False
    if ensure_appwin():
        try:
            APP.appwin_proc = subprocess.Popen([APPWIN_BIN, url])
            opened = True
            APP.appwin_proc.wait()
        except Exception as e:
            print("打开窗口失败：%s" % e, flush=True)
    if not opened:
        webbrowser.open(url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    httpd.shutdown()


def write_pid():
    os.makedirs(os.path.dirname(PID_FILE), exist_ok=True)
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))


def clear_pid():
    try:
        if os.path.isfile(PID_FILE):
            with open(PID_FILE) as f:
                if f.read().strip() == str(os.getpid()):
                    os.remove(PID_FILE)
    except Exception:
        pass
    try:
        if os.path.isfile(URL_FILE):
            os.remove(URL_FILE)
    except Exception:
        pass


if __name__ == "__main__":
    write_pid()
    atexit.register(clear_pid)
    run_gui()

