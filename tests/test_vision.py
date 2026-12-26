"""Exercise the same matcher as the running service without capturing a window."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import mirror_keeper as mk


@unittest.skipUnless(mk.vision_ready(), "install requirements-vision.txt for image tests")
class VisionTests(unittest.TestCase):
    def test_square_rotation_window_is_rejected_before_reading_desktop_words(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as folder, patch.object(
                mk, "SCREENSHOT", str(Path(folder) / "frame.png")), patch.object(
                mk, "capture_window", return_value=True), patch.object(mk, "ocr_items") as read:
            Image.new("L", (1920, 1920), 55).save(mk.SCREENSHOT)
            self.assertEqual(mk.phone_screen_kind(relaxed_home=True), "rotating")
            read.assert_not_called()

    def test_switcher_requires_matching_icon_and_title_on_same_card(self):
        from PIL import Image
        frame = Image.new("L", (440, 968), 45)
        title = {"text": "燕云十六声", "x": .30, "y": .47, "w": .2, "h": .06}
        with patch.object(mk, "_read_region", return_value=[title]) as read:
            self.assertEqual(mk._switcher_card(frame)[0], "unknown")
            with Image.open(mk.YANYUN_ICON) as src:
                icon = src.convert("L").crop((9, 3, 103, 97)).resize((26, 26), Image.BILINEAR)
            frame.paste(icon, (97, 132))
            for angle in (0, -90, 90):
                with self.subTest(angle=angle):
                    turned = frame.rotate(-angle, expand=True)
                    self.assertEqual(mk._switcher_card(turned), ("yanyun", angle))
            read.return_value = []
            self.assertNotEqual(mk._switcher_card(frame)[0], "yanyun")
            read.return_value = [dict(title, text="另一个应用")]
            self.assertNotEqual(mk._switcher_card(frame)[0], "yanyun")
            read.return_value = [title]
            frame.paste(icon, (220, 132))
            frame.paste(45, (97, 132, 123, 158))
            self.assertNotEqual(mk._switcher_card(frame)[0], "yanyun")

    def test_search_target_maps_back_for_either_sideways_orientation(self):
        from PIL import Image
        phone = Image.new("L", (440, 968), 0)
        phone.putpixel((0, 0), 255)

        def entry(frame, icon, siri, clock):
            return ("search_result", (.15, .22)) if frame.getpixel((0, 0)) else (None, None)

        with patch("scripts.match.phone_entry", side_effect=entry):
            for angle, expected in ((90, (.22, .85)), (-90, (.78, .15)), (0, (.15, .22))):
                state, point = mk._phone_entry(phone.rotate(angle, expand=True), [])
                self.assertEqual(state, "search_result")
                self.assertEqual(point, expected)

    def test_second_rotation_is_only_read_when_first_one_is_inconclusive(self):
        clock = [{"text": "01:25", "x": .08, "y": .04}]
        with patch.object(mk, "ocr_roi_items", side_effect=[[], clock, clock]) as read:
            self.assertEqual(mk._sideways_phone_items(), clock)
            self.assertEqual(mk._sideways_phone_items(), clock)
            self.assertEqual([c.kwargs["rotation"] for c in read.call_args_list], [-90, 90, -90])

    def classify(self, frame, rotated=False):
        from PIL import Image
        if rotated:
            frame = frame.transpose(Image.Transpose.ROTATE_270)
        with tempfile.TemporaryDirectory() as folder, patch.object(mk, "log"), \
                patch.object(mk, "current_metrics", return_value=None), \
                patch.object(mk, "SCREENSHOT", str(Path(folder) / "frame.png")):
            frame.save(mk.SCREENSHOT)
            return mk._yanyun_frame_target("unknown", "matching", time.monotonic() + 5, rotated)

    def test_start_button_requires_the_right_title(self):
        from PIL import Image
        frame = Image.new("L", (2034, 1000), 75)
        with Image.open(mk.JZ_START) as start:
            frame.paste(start.convert("L"), (1590, 795))
        self.assertEqual(self.classify(frame), ("unexpected", None))
        with Image.open(mk.JZ_JUEZHANGLIN) as title:
            frame.paste(title.convert("L"), (650, 480))
        state, point = self.classify(frame)
        self.assertEqual(state, "match_ready")
        self.assertGreater(point[0], 0.75)
        self.assertGreater(point[1], 0.70)

    def test_loading_id_and_controls_without_role_menu_are_distinct(self):
        from PIL import Image
        frame = Image.new("L", (1394, 718), 75)
        with Image.open(mk.JZ_ID) as marker:
            frame.paste(marker.convert("L"), (120, 661))
        self.assertEqual(self.classify(frame), ("hud", None))
        with Image.open(mk.HUD_MENU_LAND) as controls:
            frame.paste(controls.convert("L"), (100, 588))
        self.assertEqual(self.classify(frame), ("missing_menu", None))
        with Image.open(mk.JZ_CHAR_MENU) as character:
            frame.paste(character.convert("L"), (1185, 87))
        state, point = self.classify(frame)
        self.assertEqual(state, "hud")
        self.assertIsNotNone(point)

    def test_rotation_and_window_scale_invert_coordinates(self):
        from PIL import Image
        frame = Image.new("L", (966, 434), 75)
        with Image.open(mk.JZ_EXIT) as exit_image:
            ratio = (966 - 92) / (2034 - 32)
            size = tuple(round(px * ratio) for px in exit_image.size)
            frame.paste(exit_image.convert("L").resize(size, Image.BILINEAR), (730, 340))
        self.assertEqual(self.classify(frame, rotated=True), ("unexpected", None))
        with Image.open(mk.JZ_JUEZHANGLIN) as title:
            title_size = tuple(round(px * ratio) for px in title.size)
            frame.paste(title.convert("L").resize(title_size, Image.BILINEAR), (320, 195))
        state, point = self.classify(frame, rotated=True)
        self.assertEqual(state, "matching")
        self.assertAlmostEqual(point[0], 1 - (340 + size[1] / 2) / 434, places=3)
        self.assertAlmostEqual(point[1], (730 + size[0] / 2) / 966, places=3)
