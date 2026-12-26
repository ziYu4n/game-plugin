#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在截图里找返回图标。支持多模板、横竖屏 ROI。

输出: fx fy score scale template
fx/fy 相对**截图像素归一化**（screencapture -o 去阴影后）。
调用方必须经 coords.shot_norm_to_screen → screen_to_outer 再点。
ROI 仍按截图比例，与 outer 对齐时即 outer ROI。
"""

import math
import os
import sys

# 加速库只装在项目目录即可。直接运行 match.py 和网页后台共用同一套匹配逻辑。
_vision = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "build", "vision")
if os.path.isdir(_vision) and _vision not in sys.path:
    sys.path.append(_vision)
from PIL import Image

try:
    import cv2
    import numpy as np
except (ImportError, OSError):
    cv2 = None


def prepare(im, thr=75):
    w, h = im.size
    px = im.load()
    idxs = []
    vals = []
    for y in range(h):
        for x in range(w):
            v = px[x, y]
            if v >= thr:
                idxs.append((x, y))
                vals.append(float(v))
    # 黑底浅色图标：亮点太少时降低阈值再试
    if len(idxs) < 14 and thr > 35:
        return prepare(im, thr=35)
    if len(idxs) < 10:
        return None
    n = float(len(vals))
    mean = sum(vals) / n
    std = math.sqrt(max(1e-2, sum((v - mean) ** 2 for v in vals) / n))
    return idxs, vals, mean, std, w, h


def ncc_at(hay_px, prep, ox, oy):
    idxs, vals, tmean, tstd, _, _ = prep
    n = float(len(idxs))
    samples = [float(hay_px[ox + x, oy + y]) for x, y in idxs]
    pmean = sum(samples) / n
    pvar = sum((v - pmean) ** 2 for v in samples) / n
    cov = sum((samples[i] - pmean) * (vals[i] - tmean) for i in range(len(vals))) / n
    return max(-1.0, min(1.0, cov / (math.sqrt(max(1e-2, pvar)) * tstd)))


def popup_close(frame):
    """右上角四瓣 X。只找关闭标志，不点领取、购买或“不再提醒”。"""
    if cv2 is None:
        return None
    y, x = np.abs(np.indices((25, 25)) - 12)
    petals = (abs(x - y) <= 1) & (x + y >= 8) & (x + y <= 21)
    cross = (np.minimum(x, y) == 0) & (np.maximum(x, y) >= 2) & (np.maximum(x, y) <= 4)
    shape = np.where(petals, 220, np.where(cross, 168, 0)).astype(np.uint8)
    size = max(12, round(frame.width * 25 / 966))
    left = int(frame.width * 0.70)
    region = np.asarray(frame.crop((left, 0, frame.width, int(frame.height * 0.32))))
    if min(region.shape) < size:
        return None
    scores = cv2.matchTemplate(region, cv2.resize(shape, (size, size)), cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(scores)
    if score >= 0.74:
        return (left + x + size / 2) / frame.width, (y + size / 2) / frame.height
    return None


def confirmation_dialog(frame):
    """横向深色对话框，两端各一枚亮按钮。只用于阻止操作，绝不返回点击坐标。"""
    if cv2 is None or frame.width < 1.6 * frame.height:
        return False
    image = np.asarray(frame.convert("L").resize((600, 300), Image.BILINEAR))
    middle = image[120:184, 44:556]
    if np.mean(middle < 82) < .91 or np.mean(middle > 135) < .002:
        return False
    _, _, boxes, _ = cv2.connectedComponentsWithStats((image[180:238] > 110).astype(np.uint8))
    buttons = [(x + w / 2, y + h / 2, h) for x, y, w, h, area in boxes[1:]
               if 40 < w < 142 and 11 <= h <= 28 and area > .64 * w * h]
    return any(x < 150 and u > 445 and abs(y - v) < 4 and abs(h - k) < 4
               for x, y, h in buttons for u, v, k in buttons)


def phone_entry(frame, app_icon, siri=False, clock=False):
    """识别桌面搜索按钮、Spotlight 建议和已输入的首项结果。只读本帧。"""
    if cv2 is None or frame.height < 1.55 * frame.width:
        return None, None
    # 统一尺寸后，小窗口、Retina 和放大的镜像可以共用一套形状。
    width = 440
    height = round(width * frame.height / frame.width)
    image = np.asarray(frame.convert("L").resize((width, height), Image.BILINEAR))

    def locate(shape, roi, sizes):
        x0, y0, x1, y1 = roi
        x, y = round(x0 * width), round(y0 * height)
        region = image[y:round(y1 * height), x:round(x1 * width)]
        best = (-1, 0, 0)
        for size in sizes:
            if min(region.shape) < size:
                continue
            needle = cv2.resize(shape, (size, size), interpolation=cv2.INTER_AREA)
            scores = cv2.matchTemplate(region, needle, cv2.TM_CCOEFF_NORMED)
            _, score, _, (dx, dy) = cv2.minMaxLoc(scores)
            if score > best[0]:
                best = score, (x + dx + size / 2) / width, (y + dy + size / 2) / height
        return best

    lens = np.zeros((80, 80), np.uint8)
    cv2.circle(lens, (30, 30), 22, 255, 8)
    cv2.line(lens, (46, 46), (70, 70), 255, 8)
    if clock and locate(lens, (.39, .77, .51, .855), range(9, 15))[0] >= .76:
        return "home", None
    score, _, bar_y = locate(lens, (.04, .86, .23, .97), range(15, 25))
    if score < .74:
        return None, None

    # Siri 建议的第一格也可能恰好是游戏。必须另有同一行的清除按钮，
    # 才能把它当成有内容的搜索结果并允许回车。
    clear = np.zeros((80, 80), np.uint8)
    cv2.circle(clear, (40, 40), 34, 255, -1)
    cv2.line(clear, (30, 30), (50, 50), 0, 6)
    cv2.line(clear, (30, 50), (50, 30), 0, 6)
    score, _, clear_y = locate(clear, (.73, bar_y - .03, .96, bar_y + .03), range(15, 25))
    filled = score >= .80 and abs(clear_y - bar_y) < .012
    if not (siri or filled):
        return None, None
    try:
        with Image.open(app_icon) as icon:
            # 排除旧版图标下方的应用名与壁纸，只比较图案。
            needle = np.asarray(icon.convert("L").crop((9, 3, 103, 97)))
    except OSError:
        return ("search", None) if siri else (None, None)
    score, fx, fy = locate(needle, (.04, .115, .96 if siri else .32, .32), range(52, 75, 2))
    if score >= .755:
        if filled and not siri and fx < .25:
            return "search_result", (fx, fy)
        if siri and not filled:
            return "search", (fx, fy)
    return ("search", None) if siri and not filled else (None, None)


def _fast_search(hay, needle, box, floor, full_template=False):
    """原分辨率逐像素搜索，暗字按钮必须保留文字本身。"""
    region = np.asarray(hay.crop(box))
    template = np.asarray(needle)
    if full_template:
        # 金底/白底黑字的按钮只看亮点会匹配到任意相似底色。
        if template.max() == template.min():
            return None
        scores = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        if score < floor or not math.isfinite(score):
            return None
        return score, x + box[0], y + box[1]
    mask = template >= 75
    if np.count_nonzero(mask) < 14:
        mask = template >= 35
    if np.count_nonzero(mask) < 10:
        return None
    weights = template[mask].astype(np.float64)
    weights -= weights.mean()
    norm = np.linalg.norm(weights)
    if not norm:
        return None
    scores = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED, mask=mask.astype(np.uint8))
    # 近乎纯色的区域可能产生 NaN、无穷或异常高分，不能拿来点按钮。
    scores[~np.isfinite(scores)] = -1
    w, h = needle.size
    for _ in range(8):
        _, peak, _, (x, y) = cv2.minMaxLoc(scores)
        if peak < floor - 0.005:
            break
        pixels = region[y:y+h, x:x+w][mask].astype(np.float64)
        pixels -= pixels.mean()
        denom = norm * np.linalg.norm(pixels)
        if denom:
            score = float(np.dot(weights, pixels) / denom)
            if score >= floor:
                return min(1.0, score), x + box[0], y + box[1]
        scores[y, x] = -1
    return None


def search(hay, prep, roi, step=2, floor=0.55, cancelled=None):
    hw, hh = hay.size
    hay_px = hay.load()
    _, _, _, _, nw, nh = prep
    x0 = int(hw * roi[0])
    y0 = int(hh * roi[1])
    x1 = min(hw - nw, int(hw * (roi[0] + roi[2])) - nw)
    y1 = min(hh - nh, int(hh * (roi[1] + roi[3])) - nh)
    if x0 > x1 or y0 > y1:
        return None
    cands = []
    y = y0
    while y <= y1:
        if cancelled and cancelled():
            return None
        x = x0
        while x <= x1:
            s = ncc_at(hay_px, prep, x, y)
            if s >= floor:
                cands.append((s, x, y))
            x += step
        y += step
    if not cands:
        return None
    cands.sort(reverse=True)
    best = None
    for s0, bx, by in cands[:8]:
        local = (s0, bx, by)
        for yy in range(max(y0, by - step), min(y1, by + step) + 1):
            for xx in range(max(x0, bx - step), min(x1, bx + step) + 1):
                s = ncc_at(hay_px, prep, xx, yy)
                if s > local[0]:
                    local = (s, xx, yy)
        if best is None or local[0] > best[0]:
            best = local
            if best[0] >= 0.97:
                return best
    return best


def land_rois():
    # 横屏：公告关闭多在右上；偶发左上/右下（镜像旋转）
    return [
        (0.82, 0.00, 0.18, 0.22),
        (0.72, 0.00, 0.28, 0.30),
        (0.00, 0.00, 0.22, 0.22),
        (0.78, 0.70, 0.22, 0.30),
    ]


def port_rois():
    # 竖屏窗：游戏横屏时关闭键常落在底右/底左；竖屏公告则在顶右
    return [
        (0.55, 0.70, 0.42, 0.28),
        (0.40, 0.72, 0.55, 0.26),
        (0.72, 0.00, 0.28, 0.22),
        (0.00, 0.70, 0.35, 0.28),
        (0.00, 0.00, 0.28, 0.22),
    ]


def announce_rois(portrait):
    # 少 ROI、先扫常见角，加快速度（避免点完又卡好几秒）
    if portrait:
        return [
            (0.70, 0.00, 0.28, 0.22),
            (0.55, 0.72, 0.42, 0.26),
            (0.00, 0.72, 0.35, 0.26),
            (0.00, 0.00, 0.28, 0.22),
        ]
    return [
        (0.78, 0.00, 0.22, 0.22),
        (0.00, 0.00, 0.22, 0.22),
        (0.78, 0.75, 0.22, 0.25),
        (0.00, 0.75, 0.22, 0.25),
    ]


def continue_rois(portrait):
    # 「继续游戏」：竖屏偏中下；横屏/竖排字偏右侧
    if portrait:
        return [
            (0.20, 0.55, 0.60, 0.40),
            (0.55, 0.35, 0.40, 0.50),
            (0.10, 0.40, 0.40, 0.50),
        ]
    return [
        (0.55, 0.20, 0.42, 0.60),
        (0.20, 0.55, 0.60, 0.40),
        (0.05, 0.20, 0.40, 0.60),
    ]


# 模板原拍时的整窗像素宽度。镜像缩放时只缩放模板，保留截图中的细字。
REFERENCE_WIDTH = {
    "back_chevron_land.png": 2072, "continue_label_land.png": 2034,
    "hud_menu_land.png": 1394, "splash_slogan_land.png": 1394,
    "jz_id_land.png": 2072, "jz_char_menu.png": 2072, "jz_tongyou.png": 2072,
    "jz_zhige.png": 2072, "jz_juezhanglin.png": 2034,
    "jz_start_match.png": 2034, "jz_exit_match.png": 2034,
}


def _jz_card(base):
    """细字卡片即使在慢速后端也保留原分辨率。"""
    name = os.path.basename(base).lower()
    return any(k in name for k in (
        "jz_zhige", "jz_juezhanglin", "jz_start_match", "jz_exit_match",
    ))


def _scaled_jobs(im, path, rois, scales, tag=""):
    out = []
    for sc in scales:
        tw = max(8, int(im.size[0] * sc))
        th = max(8, int(im.size[1] * sc))
        name = path if not tag else (path + tag)
        out.append((im.resize((tw, th), Image.BILINEAR), sc, rois, name))
    return out


def collect_templates(paths, portrait, frame_width=None, rotated=False):
    """按方向选模板；公告关闭会四向旋转。"""
    jobs = []
    seen = set()
    for path in paths:
        if not path or not os.path.isfile(path):
            continue
        key = os.path.abspath(path)
        if key in seen:
            continue
        seen.add(key)
        base = os.path.basename(path).lower()
        try:
            im = Image.open(path).convert("L")
        except Exception:
            continue

        if base == "back_chevron_land.png":
            # 避开模板里的镜像窗圆角，目标是左侧双箭头本身。
            im = im.crop((0, 20, 68, 93))
        if base == "jz_tongyou.png":
            # 周边活动角标会变，只比较两个字。
            im = im.crop((80, 42, 162, 94))
        if base == "jz_juezhanglin.png":
            # 右半边是卡片的深色边缘，只保留左边三个字以免匹配到任意白色条带。
            im = im.crop((0, 0, round(im.width * 0.55), im.height))
        if cv2 is not None and frame_width and base in REFERENCE_WIDTH:
            rois = {
                "back_chevron_land.png": [(0.82, 0.0, 0.18, 0.24)],
                "continue_label_land.png": [(0.70, 0.40, 0.26, 0.30)],
                "hud_menu_land.png": [(0.02, 0.76, 0.18, 0.20)],
                "splash_slogan_land.png": [(0.30, 0.78, 0.45, 0.18)],
            }.get(base, [(0.0, 0.0, 1.0, 1.0)])
            # 实拍 2x 的边框左右各 16px，上方含标题栏 76px，下方 16px。
            ratio = (frame_width - (92 if rotated else 32)) / (REFERENCE_WIDTH[base] - 32)
            size = (round(im.width * ratio), round(im.height * ratio))
            if size != im.size and min(size) >= 8:
                jobs.append((im.resize(size, Image.BILINEAR), ratio, rois, path))
            jobs.append((im, 1.0, rois, path))
            continue

        # 右上角返回标：只扫这一角，不旋转
        if "back_chevron" in base:
            rois = [(0.84, 0.02, 0.16, 0.18)]
            scales = (1.0,)
            jobs.extend(_scaled_jobs(im, path, rois, scales))
            continue

        # 「继续游戏」四个字：横屏在右侧中部，不旋转
        if "continue_label" in base:
            rois = [(0.70, 0.42, 0.26, 0.24)]
            scales = (1.0,)
            jobs.extend(_scaled_jobs(im, path, rois, scales))
            continue

        # 左下角四格菜单：游戏主界面，不旋转
        if "hud_menu" in base:
            rois = [(0.02, 0.76, 0.18, 0.20)]
            scales = (1.0,)
            jobs.extend(_scaled_jobs(im, path, rois, scales))
            continue

        # 「仗剑长啸」开屏标语：底部居中，不旋转
        if "splash_slogan" in base:
            rois = [(0.30, 0.78, 0.45, 0.18)]
            scales = (1.0,)
            jobs.extend(_scaled_jobs(im, path, rois, scales))
            continue

        if base.startswith("jz_"):
            rois = [(0.0, 0.0, 1.0, 1.0)]
            scales = (1.0,) if _jz_card(base) else (0.75, 1.0, 1.25)
            jobs.extend(_scaled_jobs(im, path, rois, scales))
            continue

        # 公告关闭（黑底浅色）：优先用二值模板；尺度/旋转收紧，避免卡顿
        if "announce_close" in base:
            rois = announce_rois(portrait)
            scales = (0.75, 1.0, 1.35, 1.8)
            # 已是旋转文件则不再现场旋转；原图才补四向
            if any(x in base for x in ("_90", "_180", "_270")):
                jobs.extend(_scaled_jobs(im, path, rois, scales))
            else:
                for vim, tag in (
                    (im, ""),
                    (im.transpose(Image.ROTATE_90), "#r90"),
                    (im.transpose(Image.ROTATE_180), "#r180"),
                    (im.transpose(Image.ROTATE_270), "#r270"),
                ):
                    jobs.extend(_scaled_jobs(vim, path, rois, scales, tag))
            continue

        # 刷么鱼菜单/玩法图标：多尺度 + 四向（竖屏窗）
        if base.startswith("moyu_"):
            if "menu" in base:
                rois = announce_rois(portrait)
            else:
                rois = continue_rois(portrait) if not portrait else [
                    (0.05, 0.15, 0.55, 0.70),
                    (0.35, 0.20, 0.55, 0.65),
                    (0.10, 0.50, 0.70, 0.45),
                ]
            scales = (0.55, 0.75, 1.0, 1.3, 1.7)
            jobs.extend(_scaled_jobs(im, path, rois, scales))
            if portrait or "menu" in base:
                for vim, tag in (
                    (im.transpose(Image.ROTATE_90), "#r90"),
                    (im.transpose(Image.ROTATE_270), "#r270"),
                ):
                    jobs.extend(_scaled_jobs(vim, path, rois, scales, tag))
            continue

        # 「继续游戏」按钮/竖排字模板
        if "continue_game" in base:
            if portrait and "land" in base and "port" not in base:
                continue
            if (not portrait) and "port" in base:
                continue
            rois = continue_rois(portrait)
            scales = (0.45, 0.6, 0.8, 1.0, 1.2)
            jobs.extend(_scaled_jobs(im, path, rois, scales))
            if portrait and "port" in base:
                jobs.extend(_scaled_jobs(
                    im.transpose(Image.ROTATE_90), path, rois, scales, "#r90"))
                jobs.extend(_scaled_jobs(
                    im.transpose(Image.ROTATE_270), path, rois, scales, "#r270"))
            continue

        if portrait:
            if "land" in base and "port" not in base:
                continue
            rois = port_rois()
            if "port" in base or "alt" in base or base in ("back.png", "back_user.png", "back_live.png"):
                jobs.append((im, 1.0, rois, path))
            elif "popup_close" in base or base.startswith("back_popup"):
                jobs.extend(_scaled_jobs(im, path, rois, (0.7, 0.85, 1.0, 1.2, 1.5, 2.0)))
                jobs.extend(_scaled_jobs(
                    im.transpose(Image.ROTATE_90), path, rois, (0.85, 1.0, 1.3), "#r90"))
                jobs.extend(_scaled_jobs(
                    im.transpose(Image.ROTATE_270), path, rois, (0.85, 1.0, 1.3), "#r270"))
        else:
            if "port" in base:
                continue
            rois = land_rois()
            if "popup_close" in base or base.startswith("back_popup"):
                jobs.extend(_scaled_jobs(im, path, rois, (0.7, 0.85, 1.0, 1.2, 1.5, 2.0)))
            else:
                jobs.append((im, 1.0, rois, path))
    if jobs:
        return jobs
    # 兜底：只有一张图时，竖屏才旋转一次
    for path in paths:
        if not path or not os.path.isfile(path):
            continue
        try:
            im = Image.open(path).convert("L")
        except Exception:
            continue
        if portrait:
            jobs.append((im.transpose(Image.ROTATE_270), 1.0, port_rois(), path + "#rot270"))
            jobs.append((im.transpose(Image.ROTATE_90), 1.0, port_rois(), path + "#rot90"))
        else:
            jobs.append((im, 1.0, land_rois(), path))
        break
    return jobs


def main():
    args = sys.argv[1:]
    roi_arg = None
    templates = []
    if "--roi" in args:
        i = args.index("--roi")
        roi_arg = tuple(float(args[i + k]) for k in range(1, 5))
        args = args[:i] + args[i + 5:]
    while "--template" in args:
        i = args.index("--template")
        if i + 1 < len(args):
            templates.append(args[i + 1])
            args = args[:i] + args[i + 2:]
        else:
            break
    if len(args) < 2 and not templates:
        print("usage: match.py hay.png needle.png [minScore] [--template more.png ...]", file=sys.stderr)
        return 1
    hay_path = args[0]
    if not templates:
        templates = [args[1]]
        min_score = float(args[2]) if len(args) >= 3 else 0.85
    else:
        if len(args) >= 2 and not args[1].replace(".", "", 1).isdigit():
            templates.insert(0, args[1])
            min_score = float(args[2]) if len(args) >= 3 else 0.85
        else:
            min_score = float(args[1]) if len(args) >= 2 else 0.85

    with Image.open(hay_path) as image:
        hay = image.convert("L")
    best, weak, weak_name = match_templates(hay, templates, min_score, roi_arg)
    if not best:
        print("none\t%.3f\t%s" % (weak, os.path.basename(weak_name) if weak_name else ""))
        return 0
    print("%.4f\t%.4f\t%.3f\t%.2f\t%s" % (best[1], best[2], best[0], best[3], os.path.basename(best[4])))
    return 0


def match_templates(hay, templates, min_score, roi_arg=None, cancelled=None, rotated=False):
    """在调用方指定的同一帧上识别。返回最佳命中和低于阈值的诊断分数。"""
    portrait = hay.size[1] > hay.size[0] * 1.08
    jobs = collect_templates(templates, portrait, hay.width, rotated)
    if roi_arg:
        jobs = [(im, scale, [roi_arg], name) for im, scale, _, name in jobs]

    best = None
    weak = -1.0
    weak_name = ""
    half = None
    for im, scale, rois, name in jobs:
        if cancelled and cancelled():
            break
        base = os.path.basename(name).lower()
        hay_use = hay
        prep_im = im
        # 「继续游戏」、菜单、小图标先半分辨率扫。大卡片按原图找，半分辨率会把细字分数打下去。
        if cv2 is None and (
            "hud_menu" in base or "splash_slogan" in base
            or (base.startswith("jz_") and not _jz_card(base))
        ):
            if half is None:
                half = hay.resize((max(8, hay.size[0] // 2), max(8, hay.size[1] // 2)), Image.BOX)
            hay_use = half
            prep_im = im.resize((max(8, im.size[0] // 2), max(8, im.size[1] // 2)), Image.BOX)
        full_template = base.startswith("jz_") or base in ("continue_label_land.png", "back_chevron_land.png")
        prep = prepare(prep_im, thr=0 if _jz_card(base) else 75) if cv2 is None else None
        if cv2 is None and not prep:
            continue
        step = 2 if _jz_card(base) else 1 if (
            "back_chevron" in base or "continue_label" in base
            or "hud_menu" in base or "splash_slogan" in base or base.startswith("jz_")
        ) else (
            2 if max(prep_im.size) > 40 else 1
        )
        for roi in rois:
            # 细字模板差一个像素分数就掉下去，粗扫先放低，再在附近找最高点
            floor = 0.45 if _jz_card(base) else 0.55
            if cv2 is None:
                hit = search(hay_use, prep, roi, step=step, floor=floor, cancelled=cancelled)
            else:
                w, h = hay_use.size
                x, y, rw, rh = roi
                box = (max(0, int(w*x)), max(0, int(h*y)),
                       min(w, int(w*(x+rw))), min(h, int(h*(y+rh))))
                if box[2] - box[0] < prep_im.width or box[3] - box[1] < prep_im.height:
                    continue
                hit = _fast_search(hay_use, prep_im, box, floor, full_template)
            if not hit:
                continue
            if hit[0] > weak:
                weak = hit[0]
                weak_name = name
            if hit[0] < min_score:
                continue
            fx = (hit[1] + prep_im.width / 2.0) / hay_use.size[0]
            fy = (hit[2] + prep_im.height / 2.0) / hay_use.size[1]
            cand = (hit[0], fx, fy, scale, name)
            if best is None or cand[0] > best[0]:
                best = cand
            if best[0] >= 0.90:
                return best, weak, weak_name
    return best, weak, weak_name


if __name__ == "__main__":
    sys.exit(main())
