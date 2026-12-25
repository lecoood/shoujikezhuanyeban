"""Check each PSD scene with synthetic artwork, independently of paid models."""
import unittest

import cv2
import numpy as np
from PIL import Image, ImageChops

from workbench_core import (
    Artwork, MOCKUP_HEIGHT, MOCKUP_WIDTH, PRINT_HEIGHT, PRINT_WIDTH,
    build_template_overlay, ensure_scenes, fit_print_canvas, load_calibrations, render_scene,
)


class DesignSceneSafetyTests(unittest.TestCase):
    def test_eight_scene_masks_preserve_hardware_and_show_central_title(self):
        scenes, calibrations = ensure_scenes(), load_calibrations()
        self.assertEqual(len(scenes), 8)
        self.assertEqual([calibration["index"] for calibration in calibrations], list(range(1, 9)))
        size = (MOCKUP_WIDTH, MOCKUP_HEIGHT)
        corners = np.float32([(0, 0), (size[0] - 1, 0), (size[0] - 1, size[1] - 1), (0, size[1] - 1)])
        for scene, calibration in zip(scenes, calibrations):
            with self.subTest(scene=calibration["index"], name=calibration["name"]):
                red = np.asarray(render_scene(scene, Image.new("RGBA", size, "#EA3153"), calibration), dtype=np.int16)
                blue = np.asarray(render_scene(scene, Image.new("RGBA", size, "#1ABEF0"), calibration), dtype=np.int16)
                active = (np.abs(red - blue).max(axis=2) > 35).astype(np.uint8)
                with Image.open(calibration["print_mask"]) as mask:
                    self.assertFalse(np.any(active[np.asarray(mask.convert("L")) == 0]))
                inverse = cv2.getPerspectiveTransform(np.float32(calibration["quad"]), corners)
                scale = np.diag([400 / size[0], 800 / size[1], 1])
                visible = cv2.warpPerspective(active, scale @ inverse, (400, 800), flags=cv2.INTER_NEAREST)
                self.assertLess(visible[:175, :88].mean(), 0.05, "top-left camera region must stay protected")
                self.assertGreater(visible[352:388, 120:280].mean(), 0.99, "central title sample must stay visible")
                central_subject = visible[408:636, 90:310]
                self.assertGreater(central_subject.mean(), 0.95)
                lower_text = visible[672:712, 120:280].mean()
                if calibration["index"] == 2:
                    self.assertLess(lower_text, 0.90, "the existing hand can cover the lower-left area")
                else:
                    self.assertGreater(lower_text, 0.99)

    def test_estimated_guides_are_separate_from_print_pixels(self):
        source = Image.new("RGBA", (120, 240), "#208777")
        artwork = Artwork("fixture", "fixture", "", "", "", "", "", [], "满版", "", "", render_mode="direct")
        print_image = fit_print_canvas(source, artwork)
        overlay = build_template_overlay(direct=True)
        self.assertEqual(print_image.size, (PRINT_WIDTH, PRINT_HEIGHT))
        self.assertEqual(overlay.size, print_image.size)
        self.assertEqual(print_image.getpixel((PRINT_WIDTH // 2, PRINT_HEIGHT // 2)), (32, 135, 119, 255))
        with_guides = Image.alpha_composite(print_image, overlay)
        self.assertIsNotNone(ImageChops.difference(with_guides.convert("RGB"), print_image.convert("RGB")).getbbox())
