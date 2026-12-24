import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageDraw
from unittest.mock import patch

import app
import workbench_core as core
from workbench_core import (
    _make_background_plate,
    check_direct_artwork_format,
    composite_reference_subject,
    detect_phone_case_surface,
    extract_phone_case_print,
    fit_without_cropping,
    prepare_reference_subject,
    segment_customer_subject,
    validate_customer_image,
)


class PrintWorkflowTests(unittest.TestCase):
    def test_phone_case_print_extracts_manual_perspective_to_full_canvas(self):
        source = Image.new("RGB", (640, 900), (30, 35, 42))
        source_pixels = np.asarray(source).copy()
        polygon = np.asarray([[150, 80], [500, 130], [470, 820], [120, 770]], dtype=np.int32)
        cv2.fillConvexPoly(source_pixels, polygon, (235, 190, 80))
        cv2.circle(source_pixels, (190, 165), 25, (20, 20, 20), -1)
        cv2.circle(source_pixels, (245, 180), 18, (20, 20, 20), -1)
        source = Image.fromarray(source_pixels, "RGB")

        extracted = extract_phone_case_print(source, polygon.tolist(), output_size=(220, 440))

        self.assertEqual(extracted.size, (220, 440))
        pixels = np.asarray(extracted)
        self.assertEqual(pixels.shape, (440, 220, 4))
        self.assertTrue(np.all(pixels[:, :, 3] == 255))
        # The camera-hole repair is local to the upper-left face and restores the
        # surrounding print colour instead of leaving dark hardware in the output.
        self.assertGreater(float(pixels[65:110, 20:70, :3].mean()), 120)

    def test_phone_case_surface_detection_returns_ordered_largest_quad(self):
        source = Image.new("RGB", (640, 900), (25, 30, 35))
        pixels = np.asarray(source).copy()
        polygon = np.asarray([[145, 70], [505, 120], [475, 830], [115, 770]], dtype=np.int32)
        cv2.fillConvexPoly(pixels, polygon, (220, 220, 220))
        cv2.polylines(pixels, [polygon], True, (5, 5, 5), 12)
        corners, confidence = detect_phone_case_surface(Image.fromarray(pixels, "RGB"))
        self.assertGreater(confidence, 0.2)
        self.assertEqual(len(corners), 4)
        self.assertLess(corners[0][0], corners[1][0])
        self.assertLess(corners[0][1], corners[3][1])
        detected_area = cv2.contourArea(np.asarray(corners, dtype=np.float32).reshape(-1, 1, 2))
        self.assertGreater(detected_area, 640 * 900 * 0.2)

    def test_phone_case_print_removes_a_light_camera_module_with_multiple_lenses(self):
        source = Image.new("RGB", (240, 480), (110, 20, 38))
        draw = ImageDraw.Draw(source)
        draw.rounded_rectangle((12, 16, 124, 129), radius=14, fill=(232, 221, 197))
        for x, y in ((41, 43), (92, 69), (43, 101)):
            draw.ellipse((x - 15, y - 15, x + 15, y + 15), fill=(17, 18, 20))
        draw.rectangle((82, 300, 158, 360), fill=(36, 90, 170))
        corners = [[0, 0], [239, 0], [239, 479], [0, 479]]

        result = extract_phone_case_print(source, corners, output_size=source.size)

        np.testing.assert_allclose(result.getpixel((90, 69))[:3], (110, 20, 38), atol=10)
        self.assertEqual(result.getpixel((120, 330))[:3], (36, 90, 170))

    def test_prompt_guidance_is_valid_utf8_chinese(self):
        prompt_constants = (
            core.AUTO_PALETTE_GUIDANCE,
            core.CAMERA_SAFE_COMPOSITION_GUIDANCE,
            core.DIRECT_COMPOSITION_GUIDANCE,
            core.REFERENCE_IMAGE_GUIDANCE,
        )
        for guidance in prompt_constants:
            with self.subTest(guidance=guidance[:24]):
                self.assertNotIn("?", guidance)
                self.assertNotIn("\ufffd", guidance)

        reference_prompt = app.build_image_prompt(
            "", "平面插画", "满版", "seedream-image-v5.0-pro", direct=True, reference=True,
        )
        direct_prompt = app.build_image_prompt(
            "蓝金赛车，车身和轮胎完整", "平面插画", "满版", "seedream-image-v5.0-pro", direct=True,
        )
        for prompt in (reference_prompt, direct_prompt):
            with self.subTest(prompt=prompt[:24]):
                self.assertNotIn("?", prompt)
                self.assertNotIn("\ufffd", prompt)

        for requirement in (
            "完整的 1:2 竖版平面印花图稿，图案覆盖整幅画布",
            "若参考图包含实物展示，只取其中的印花内容",
            "若参考图为平面图案，保留主体并按原风格延展背景",
            "顶部40%仅放背景纹理，不得出现标题、文字、标志或主体细节",
            "主图、标题、副标题、标志、口号和关联装饰视为一组",
            "完整落在横向20%–80%、纵向40%–90%",
            "整组宽≤60%、高≤31%，放不下时整体缩小并下移",
            "横向20%–80%、纵向40%–90%",
            "背景色彩与质感和主体协调，连续铺满四边",
            "不绘制任何额外矩形框、边框线、裁切标记、测量线、网格或参考标记，只输出图案本身",
        ):
            self.assertIn(requirement, reference_prompt)
        self.assertNotIn("紫色", reference_prompt)
        self.assertNotIn("黄色", reference_prompt)
        for requirement in ("主体", "黄色安全线", "镜头", "背景"):
            self.assertIn(requirement, direct_prompt)
        self.assertLessEqual(len(reference_prompt), 600)

        prompt_with_question = app.build_image_prompt(
            "参考图上的字样是问句吗？请保留。",
            "平面插画",
            "满版",
            "seedream-image-v5.0-pro",
            direct=True,
            reference=True,
        )
        self.assertIn("字样是问句吗？", prompt_with_question)

        with patch.object(core, "REFERENCE_IMAGE_GUIDANCE", "损坏???"):
            with self.assertRaisesRegex(ValueError, "编码损坏"):
                core.build_image_prompt(
                    "", "平面插画", "满版", "seedream-image-v5.0-pro", direct=True, reference=True,
                )

    def test_reference_prompt_reconstructs_one_subject_and_avoids_camera_area(self):
        prompt = app.build_image_prompt(
            "",
            "平面插画",
            "满版",
            "seedream-image-v5.0-pro",
            direct=True,
            reference=True,
        )
        for requirement in (
            "竖版平面印花图稿，图案覆盖整幅画布",
            "若参考图包含实物展示，只取其中的印花内容",
            "若参考图为平面图案，保留主体并按原风格延展背景",
            "构图画布 1132 × 2264 px（1:2）",
            "顶部40%仅放背景纹理，不得出现标题、文字、标志或主体细节",
            "主图、标题、副标题、标志、口号和关联装饰视为一组",
            "完整落在横向20%–80%、纵向40%–90%",
            "整组宽≤60%、高≤31%，放不下时整体缩小并下移",
            "同一主体默认只保留一个最大版本",
            "背景色彩与质感和主体协调，连续铺满四边",
            "不绘制任何额外矩形框、边框线、裁切标记、测量线、网格或参考标记，只输出图案本身",
            "绘画方式：平面插画",
        ):
            self.assertIn(requirement, prompt)
        self.assertNotIn("紫色", prompt)
        self.assertNotIn("黄色", prompt)
        self.assertNotIn("摄像头", prompt)
        self.assertNotIn("镜头孔", prompt)
        self.assertNotIn("手机壳", prompt)
        self.assertLessEqual(len(prompt), 600)

        explicit_multiple_prompt = app.build_image_prompt(
            "保留两个并列人物",
            "平面插画",
            "满版",
            "seedream-image-v5.0-pro",
            direct=True,
            reference=True,
        )
        self.assertIn("保留两个并列人物", explicit_multiple_prompt)
        self.assertIn("用户明确要求多个主体时遵从", explicit_multiple_prompt)
        text_removal_prompt = app.build_image_prompt(
            "移除全部文字",
            "平面插画",
            "满版",
            "seedream-image-v5.0-pro",
            direct=True,
            reference=True,
        )
        self.assertIn("移除全部文字", text_removal_prompt)

    def test_reference_subject_composites_original_cutout_over_generated_background(self):
        source = Image.new("RGBA", (100, 140), (255, 255, 255, 255))
        ImageDraw.Draw(source).ellipse((25, 25, 75, 95), fill=(224, 177, 52, 255))
        subject_mask = Image.new("L", source.size, 0)
        ImageDraw.Draw(subject_mask).ellipse((25, 25, 75, 95), fill=255)

        overlay = prepare_reference_subject(
            source,
            subject_mask,
            (25, 25, 76, 96),
            (1504, 3008),
        )
        result = composite_reference_subject(Image.new("RGB", (1504, 3008), (16, 24, 42)), overlay)

        self.assertEqual(result.size, (1504, 3008))
        self.assertEqual(result.getpixel((0, 0))[:3], (16, 24, 42))
        self.assertEqual(result.getpixel((1503, 3007))[:3], (16, 24, 42))
        colors = np.asarray(result.convert("RGB"))
        self.assertGreater(np.count_nonzero((colors[:, :, 0] > 200) & (colors[:, :, 1] > 140)), 1000)
        self.assertLess(np.count_nonzero(np.all(colors == (255, 255, 255), axis=2)), 20)

    def test_image_prompt_protects_camera_crop_zone_and_honors_explicit_upper_placement(self):
        default_prompt = app.build_image_prompt("一只白色猫咪", "平面插画", "满版")
        self.assertIn("1132 × 2264 px", default_prompt)
        self.assertIn("比例 1:2", default_prompt)
        self.assertIn("主体完整位于紫色打印区和黄色安全框内", default_prompt)
        self.assertIn("避开镜头、壳边和圆角", default_prompt)
        self.assertIn("宽≤画布70%、高≤35%", default_prompt)
        self.assertIn("中心在高度60%–75%", default_prompt)
        self.assertIn("顶部35%仅放背景与非关键装饰", default_prompt)
        self.assertIn("背景铺满四边，不裁主体", default_prompt)
        self.assertIn("紫色打印区与黄色安全框仅作隐形定位", default_prompt)
        self.assertIn("不绘制色块、框线、辅助线、网格或标记", default_prompt)
        self.assertIn("大特写或上方构图也须遵守上述限制", default_prompt)

        long_prompt = app.build_image_prompt("风" * 150, "平面插画", "满版", "seedream-image-v5.0-pro")
        self.assertLessEqual(len(long_prompt), 600)

        explicit_prompt = app.build_image_prompt("主体明确放在画面上方", "平面插画", "局部构图")
        self.assertTrue(explicit_prompt.startswith("主体明确放在画面上方\n"))
        self.assertIn("大特写或上方构图也须遵守上述限制", explicit_prompt)

    def test_direct_prompt_preserves_design_description_and_protects_related_subjects(self):
        text = "圣诞老人、完整驯鹿、雪橇和礼物，背景是冬夜街景"
        prompt = app.build_image_prompt(text, "平面插画", "满版", "seedream-image-v5.0-pro", direct=True)
        self.assertTrue(prompt.startswith(text + "\n"))
        for requirement in (
            "1132 × 2264 px", "比例 1:2", "顶部 40%", "底部 10%",
            "所有关联物体的完整轮廓", "紫色打印区域内", "黄色安全线", "背景自然连续铺满四边",
            "紫色打印区与黄色安全框仅作隐形定位", "不绘制色块、框线、辅助线、网格或标记",
        ):
            self.assertIn(requirement, prompt)
        self.assertLessEqual(len(prompt), 600)

    def test_direct_prompt_prioritizes_size_and_position_limits_for_the_entire_racecar_group(self):
        text = "赛车大特写，车身尽量撑满画面，标志放顶部。"
        prompt = app.build_image_prompt(text, "写实摄影", "满版", "seedream-image-v5.0-pro", direct=True)
        description, _, instructions = prompt.partition("\n")
        self.assertEqual(description, text)
        self.assertRegex(instructions, r"宽(?:度)?(?:不得超过|不超过|≤)\s*(?:画布的?\s*)?60%")
        self.assertRegex(instructions, r"高(?:度)?(?:不得超过|不超过|≤)\s*(?:画布的?\s*)?31%")
        self.assertRegex(instructions, r"(?:必须|须)落在横向\s*20%[–-]80%、纵向\s*40%[–-]90%")
        self.assertRegex(instructions, r"车头[^。]*车尾[^。]*车轮[^。]*标志[^。]*文字[^。]*(?:一组|同一范围)")
        self.assertRegex(instructions, r"优先于[^。]*特写[^。]*标志[^。]*(?:顶部|上方)")

    def test_direct_seedream_prompt_accepts_exact_limit_without_truncating_description(self):
        for reference in (False, True):
            with self.subTest(reference=reference):
                def build(description):
                    return app.build_image_prompt(
                        description, "写实摄影", "满版", "seedream-image-v5.0-pro", direct=True, reference=reference,
                    )

                available = 600 - len(build("车")) + 1
                description = "车" * available
                prompt = build(description)
                self.assertEqual(len(prompt), 600)
                self.assertTrue(prompt.startswith(description + "\n"))
                with self.assertRaisesRegex(ValueError, "600"):
                    build(description + "车")

    def test_direct_format_check_leaves_composition_to_manual_review(self):
        image = Image.new("RGB", (160, 320), (36, 62, 90))
        ImageDraw.Draw(image).rectangle((0, 0, 59, 110), fill="red")
        translucent = image.convert("RGBA")
        translucent.putpixel((0, 0), (0, 0, 0, 100))
        with patch("workbench_core.segment_customer_subject", side_effect=RuntimeError("unavailable")) as segment:
            self.assertEqual(check_direct_artwork_format(image)["status"], "manual")
            self.assertEqual(check_direct_artwork_format(Image.new("RGBA", image.size, "red"))["status"], "manual")
            for unsupported in (Image.new("RGB", (160, 240)), translucent):
                with self.subTest(size=unsupported.size, mode=unsupported.mode):
                    details = check_direct_artwork_format(unsupported)
                    self.assertEqual(details["status"], "incompatible")
                    self.assertTrue(details["message"])
        segment.assert_not_called()

    def test_direct_canvases_preserve_original_edges_without_legacy_adaptation(self):
        source = Image.new("RGBA", (150, 300), (24, 47, 89, 255))
        draw = ImageDraw.Draw(source)
        draw.line((0, 0, 0, 299), fill=(255, 0, 0, 255), width=3)
        draw.line((149, 0, 149, 299), fill=(0, 255, 0, 255), width=3)
        draw.line((0, 0, 149, 0), fill=(0, 0, 255, 255), width=3)
        draw.line((0, 299, 149, 299), fill=(255, 255, 0, 255), width=3)
        artwork = app.Artwork("id", "title", "prompt", "profile", "model", "template", "style", [], "满版", "now", "", render_mode="direct")
        with patch("workbench_core._artwork_subject_mask", side_effect=AssertionError("legacy fitting")), \
             patch("workbench_core.fit_without_cropping", side_effect=AssertionError("legacy fitting")):
            print_canvas = app.fit_print_canvas(source, artwork)
            mockup_canvas = app.fit_mockup_canvas(source, direct=True)
        self.assertEqual(print_canvas.size, (1618, 3289))
        self.assertEqual(mockup_canvas.size, (1575, 3150))
        for canvas in (print_canvas, mockup_canvas):
            self.assertIsNone(ImageChops.difference(canvas.convert("RGB"), source.convert("RGB").resize(canvas.size, Image.Resampling.LANCZOS)).getbbox())
            self.assertEqual(canvas.getchannel("A").getextrema(), (255, 255))

    def test_legacy_seedream_profile_migrates_to_tokenhub_seedream_adapter(self):
        profile = app.model_profile_from_data({
            "profile_id": "legacy",
            "name": "seedream",
            "base_url": "https://tokenhub.tencentmaas.com/v1",
            "model": "seedream-image-v5.0-pro",
        })
        self.assertEqual(profile.provider_type, "tokenhub_seedream")

    def test_api_error_shows_provider_detail_instead_of_only_status(self):
        response = unittest.mock.Mock()
        response.json.return_value = {"error": {"code": "invalid_parameter", "message_zh": "当前模型不支持该尺寸", "request_id": "req-123"}}
        response.status_code = 400
        response.headers = {}
        message = app.response_error(response)
        self.assertIn("当前模型不支持该尺寸", message)
        self.assertIn("req-123", message)

    def test_provider_error_preserves_tokenhub_message_without_unverified_advice(self):
        response = unittest.mock.Mock()
        response.json.return_value = {"error": {"message_zh": "请求中的模型或服务 ID kling-image-v3-omni 不存在，请检查服务 ID 是否正确"}}
        response.status_code = 400
        response.headers = {}
        message = app.response_error(response)
        self.assertIn("kling-image-v3-omni", message)
        self.assertIn("HTTP 400", message)

    def test_source_psd_produces_eight_square_scenes(self):
        scenes = app.ensure_scenes()
        self.assertEqual(len(scenes), 8)
        sizes = []
        for path in scenes:
            with Image.open(path) as image:
                sizes.append(image.size)
        self.assertEqual(sizes, [(1000, 1000)] * 8)

    def test_vendor_reference_retains_500_dpi_and_scene_calibrations(self):
        reference_path = app.APP_ROOT / "assets" / "templates" / "uv_17promax_reference.tif"
        with Image.open(reference_path) as reference:
            self.assertEqual(reference.size, (1618, 3289))
            self.assertEqual(reference.info["dpi"], (500.0, 500.0))
        calibrations = app.load_calibrations()
        self.assertEqual(len(calibrations), 8)
        self.assertTrue(all(len(scene["quad"]) == 4 for scene in calibrations))
        self.assertEqual([scene["smart_object_source_size"] for scene in calibrations], [[1575, 3150]] * 8)
        self.assertEqual(calibrations[3]["print_mask"], "assets/scenes/face_mask_04.png")
        self.assertEqual(calibrations[3]["smart_object_layer_index"], 7)

    def test_all_eight_psd_face_masks_are_covered_by_smart_object_warps(self):
        calibrations = app.load_calibrations()
        target = np.asarray([[0, 0], [1574, 0], [1574, 3149], [0, 3149]], dtype=np.float32)
        for calibration in calibrations:
            with Image.open(app.APP_ROOT / calibration["print_mask"]) as source_mask:
                face_mask = np.asarray(source_mask.convert("L"))
            quad = np.asarray(calibration["quad"], dtype=np.float32)
            transform = cv2.getPerspectiveTransform(target, quad)
            projected = cv2.warpPerspective(
                np.full((3150, 1575), 255, dtype=np.uint8),
                transform,
                (1000, 1000),
                flags=cv2.INTER_LINEAR,
            )
            face_pixels = face_mask > 127
            covered_pixels = (projected > 127) & face_pixels
            self.assertGreaterEqual(
                np.count_nonzero(covered_pixels) / np.count_nonzero(face_pixels),
                0.995,
                f"场景 {calibration['index']:02d} 的智能对象变形没有覆盖完整壳面",
            )

    def test_print_canvas_uses_vendor_uv_dimensions(self):
        artwork = app.Artwork("id", "title", "prompt", "profile", "model", "template", "style", [], "满版", "now", "")
        canvas = app.fit_print_canvas(Image.new("RGBA", (300, 600), (255, 0, 0, 255)), artwork)
        self.assertEqual(canvas.size, (1618, 3289))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "print.tif"
            canvas.save(path, format="TIFF", dpi=(500, 500), compression="tiff_lzw")
            with Image.open(path) as exported:
                self.assertEqual(exported.size, (1618, 3289))
                self.assertEqual(exported.info["dpi"], (500.0, 500.0))

    def test_fit_without_cropping_preserves_source_content_and_fills_both_canvas_ratios(self):
        source = Image.new("RGBA", (300, 450), (20, 40, 60, 255))
        draw = ImageDraw.Draw(source)
        draw.rectangle((140, 5, 160, 25), fill=(255, 0, 0, 255))
        draw.rectangle((140, 425, 160, 445), fill=(0, 255, 0, 255))
        draw.rectangle((5, 215, 25, 235), fill=(0, 0, 255, 255))
        draw.rectangle((275, 215, 295, 235), fill=(255, 255, 0, 255))

        composition = fit_without_cropping(source, (1132, 2264))
        mockup = app.fit_mockup_canvas(Image.new("RGBA", (300, 600), (20, 40, 60, 255)))
        self.assertEqual(composition.size, (1132, 2264))
        self.assertEqual(mockup.size, (1575, 3150))
        self.assertEqual(composition.getpixel((566, 343)), (255, 0, 0, 255))
        self.assertEqual(composition.getpixel((566, 1921)), (0, 255, 0, 255))
        self.assertEqual(composition.getpixel((57, 1132)), (0, 0, 255, 255))
        self.assertEqual(composition.getpixel((1075, 1132)), (255, 255, 0, 255))
        self.assertEqual(composition.getpixel((566, 1))[3], 255)

    def test_customer_subject_validation_uses_transparency_and_safe_area_bounds(self):
        image = Image.new("RGBA", (100, 200), (0, 0, 0, 0))
        ImageDraw.Draw(image).rectangle((42, 125, 57, 150), fill=(220, 30, 40, 255))
        mask, bounds, coverage = segment_customer_subject(image)
        self.assertEqual(bounds, (42, 125, 58, 151))
        self.assertGreater(coverage, 0)
        self.assertEqual(mask.getbbox(), bounds)

        safe_mask = np.zeros((2264, 1132), dtype=np.uint8)
        safe_mask[1000:2200, 100:1032] = 255
        with tempfile.TemporaryDirectory() as directory:
            safe_path = Path(directory) / "safe.png"
            Image.fromarray(safe_mask).save(safe_path)
            passed, details, _ = validate_customer_image(image, safe_path)
            self.assertTrue(passed, details)
            self.assertTrue(details["within_size_cap"])

            unsafe = Image.new("RGBA", (100, 200), (0, 0, 0, 0))
            ImageDraw.Draw(unsafe).rectangle((40, 5, 60, 35), fill=(220, 30, 40, 255))
            passed, details, _ = validate_customer_image(unsafe, safe_path)
            self.assertFalse(passed)
            self.assertGreater(details["outside_safe_ratio"], 0.003)

    def test_template_overlay_shows_estimated_print_and_subject_safe_areas(self):
        overlay = app.build_template_overlay()
        self.assertEqual(overlay.size, (app.PRINT_WIDTH, app.PRINT_HEIGHT))
        self.assertGreater(overlay.getpixel((app.PRINT_WIDTH // 2, app.PRINT_HEIGHT // 2))[3], 0)
        self.assertEqual(overlay.getpixel((0, 0))[3], 0)
        metadata = app.load_json(
            app.APP_ROOT / "assets" / "templates" / "printable_area_metadata.json",
            {},
        )
        self.assertEqual(metadata["canvas_size_px"], [1132, 2264])
        self.assertEqual(metadata["measurement_status"], "estimated_from_vendor_reference_image")

    def test_print_canvas_scales_subject_to_80_percent_and_never_extends_subject_at_edges(self):
        source = Image.new("RGBA", (300, 600), (245, 245, 245, 255))
        ImageDraw.Draw(source).rectangle((80, 180, 220, 420), fill=(230, 20, 40, 255))
        subject_mask = Image.new("L", source.size, 0)
        ImageDraw.Draw(subject_mask).rectangle((80, 180, 220, 420), fill=255)
        artwork = app.Artwork("id", "title", "prompt", "profile", "model", "template", "style", [], "满版", "now", "")

        with patch("workbench_core._artwork_subject_mask", return_value=subject_mask):
            output = app.fit_print_canvas(source, artwork)
        pixels = np.asarray(output)
        subject = (pixels[:, :, 0] > 200) & (pixels[:, :, 1] < 80)
        ys, xs = np.where(subject)

        self.assertEqual(output.size, (app.PRINT_WIDTH, app.PRINT_HEIGHT))
        self.assertGreaterEqual(xs.min(), round(app.PRINT_WIDTH * 0.30))
        self.assertLessEqual(xs.max(), round(app.PRINT_WIDTH * 0.70))
        self.assertGreaterEqual(ys.min(), round(app.PRINT_HEIGHT * 0.30))
        self.assertLessEqual(ys.max(), round(app.PRINT_HEIGHT * 0.70))
        self.assertTrue(np.allclose(output.getpixel((0, 0)), (245, 245, 245, 255), atol=2))
        self.assertTrue(np.allclose(output.getpixel((app.PRINT_WIDTH - 1, app.PRINT_HEIGHT - 1)), (245, 245, 245, 255), atol=2))
        self.assertFalse(np.any(subject[:, :round(app.PRINT_WIDTH * 0.08)]))
        self.assertFalse(np.any(subject[:, -round(app.PRINT_WIDTH * 0.08):]))
        self.assertTrue(np.all(pixels[:, :, 3] == 255))

        portrait_source = Image.new("RGBA", (300, 450), (245, 245, 245, 255))
        ImageDraw.Draw(portrait_source).rectangle((80, 150, 220, 300), fill=(230, 20, 40, 255))
        portrait_mask = Image.new("L", portrait_source.size, 0)
        ImageDraw.Draw(portrait_mask).rectangle((80, 150, 220, 300), fill=255)
        with patch("workbench_core._artwork_subject_mask", return_value=portrait_mask):
            portrait_output = app.fit_print_canvas(portrait_source, artwork)
        portrait_pixels = np.asarray(portrait_output)
        portrait_subject = (portrait_pixels[:, :, 0] > 200) & (portrait_pixels[:, :, 1] < 80)
        portrait_ys, portrait_xs = np.where(portrait_subject)
        self.assertTrue(np.any(portrait_subject))
        self.assertTrue(np.all(portrait_pixels[:, :, 3] == 255))
        self.assertGreaterEqual(portrait_xs.min(), round(app.PRINT_WIDTH * 0.30))
        self.assertLessEqual(portrait_xs.max(), round(app.PRINT_WIDTH * 0.70))
        self.assertGreaterEqual(portrait_ys.min(), round(app.PRINT_HEIGHT * 0.30))
        self.assertLessEqual(portrait_ys.max(), round(app.PRINT_HEIGHT * 0.70))

    def test_background_fill_never_repeats_subjects_touching_source_edges(self):
        source = Image.new("RGBA", (300, 600), (30, 75, 110, 255))
        draw = ImageDraw.Draw(source)
        draw.rectangle((0, 220, 54, 300), fill=(235, 20, 30, 255))
        draw.rectangle((246, 260, 299, 340), fill=(245, 205, 20, 255))
        subject_mask = Image.new("L", source.size, 0)
        ImageDraw.Draw(subject_mask).rectangle((0, 220, 54, 300), fill=255)
        ImageDraw.Draw(subject_mask).rectangle((246, 260, 299, 340), fill=255)
        artwork = app.Artwork("id", "title", "prompt", "profile", "model", "template", "style", [], "满版", "now", "")

        with patch("workbench_core._artwork_subject_mask", return_value=subject_mask):
            output = app.fit_print_canvas(source, artwork)

        pixels = np.asarray(output)
        red = (pixels[:, :, 0] > 180) & (pixels[:, :, 1] < 75)
        yellow = (pixels[:, :, 0] > 180) & (pixels[:, :, 1] > 140) & (pixels[:, :, 2] < 75)
        self.assertFalse(np.any(red[:, :150]), "red edge subject leaked into left fill")
        self.assertFalse(np.any(yellow[:, -150:]), "yellow edge subject leaked into right fill")
        self.assertGreater(np.count_nonzero(red[:, 160:400]), 0, "original red subject was not preserved")
        self.assertGreater(np.count_nonzero(yellow[:, -400:-160]), 0, "original yellow subject was not preserved")

    def test_segmentation_fallback_uses_low_detail_fill_without_repeated_subjects(self):
        source = Image.new("RGB", (240, 480), (30, 90, 150))
        ImageDraw.Draw(source).rectangle((0, 190, 36, 280), fill=(255, 0, 0))
        artwork = app.Artwork("id", "title", "prompt", "profile", "model", "template", "style", [], "满版", "now", "")

        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "artwork.png"
            source.save(image_path)
            artwork.image_path = str(image_path)
            with patch("workbench_core.segment_customer_subject", side_effect=RuntimeError("Numba cache is unavailable")) as segment:
                output = app.fit_print_canvas(source, artwork)
            segment.assert_called_once()

        pixels = np.asarray(output)
        crisp_red = (pixels[:, :, 0] > 220) & (pixels[:, :, 1] < 40)
        self.assertFalse(np.any(crisp_red[:, :150]), "fallback duplicated a crisp subject on the left")
        self.assertGreater(np.count_nonzero(crisp_red), 0, "fallback should retain the original input image once")

    def test_background_plate_removes_all_masked_subject_pixels_before_extension(self):
        source = Image.new("RGBA", (240, 480), (35, 90, 145, 255))
        ImageDraw.Draw(source).rectangle((0, 190, 54, 280), fill=(255, 0, 0, 255))
        mask = Image.new("L", source.size, 0)
        ImageDraw.Draw(mask).rectangle((0, 190, 54, 280), fill=255)

        background = _make_background_plate(source, mask)
        pixels = np.asarray(background)
        crisp_red = (pixels[:, :, 0] > 220) & (pixels[:, :, 1] < 40)
        self.assertEqual(background.size, source.size)
        self.assertFalse(np.any(crisp_red), "inpainted background still contains masked subject pixels")
        self.assertTrue(np.all(pixels[:, :, 3] == 255))

    def test_transparent_artwork_keeps_empty_background_transparent_after_fit(self):
        source = Image.new("RGBA", (240, 480), (0, 0, 0, 0))
        ImageDraw.Draw(source).ellipse((80, 170, 160, 300), fill=(30, 150, 70, 255))
        mask = source.getchannel("A")
        artwork = app.Artwork("id", "title", "prompt", "profile", "model", "template", "style", [], "满版", "now", "")

        with patch("workbench_core._artwork_subject_mask", return_value=mask):
            output = app.fit_print_canvas(source, artwork)

        alpha = np.asarray(output.getchannel("A"))
        self.assertEqual(alpha.min(), 0)
        self.assertEqual(alpha.max(), 255)
        self.assertGreater(np.count_nonzero(alpha), 0)

    def test_scene_mapping_preserves_unaffected_logo_region(self):
        scenes = app.ensure_scenes()
        calibration = app.load_calibrations()[0]
        production = Image.new("RGBA", (app.PRINT_WIDTH, app.PRINT_HEIGHT), (230, 20, 90, 255))
        artwork = app.fit_mockup_canvas(production)
        output = app.render_scene(scenes[0], artwork, calibration)
        with Image.open(scenes[0]) as source_image:
            source = source_image.convert("RGB")
        self.assertEqual(output.size, (1000, 1000))
        self.assertIsNone(ImageChops.difference(source.crop((740, 30, 980, 240)), output.crop((740, 30, 980, 240))).getbbox())

    def test_all_eight_scene_mappings_render(self):
        production = Image.new("RGBA", (app.PRINT_WIDTH, app.PRINT_HEIGHT), (180, 45, 120, 255))
        artwork = app.fit_mockup_canvas(production)
        scenes = app.ensure_scenes()
        calibrations = app.load_calibrations()
        outputs = [app.render_scene(path, artwork, calibrations[index]) for index, path in enumerate(scenes)]
        self.assertEqual([image.size for image in outputs], [(1000, 1000)] * 8)

    def test_scene_highlights_preserve_pale_artwork_texture(self):
        width = height = 32
        base = np.full((height, width, 3), 100, dtype=np.uint8)
        mask = np.full((height, width), 255, dtype=np.uint8)
        illumination = np.full((height, width), 58, dtype=np.uint8)
        illumination[: height // 2] = 142
        target = np.asarray(
            [[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]],
            dtype=np.float32,
        )
        source = np.asarray(
            [[0, 0], [core.MOCKUP_WIDTH - 1, 0],
             [core.MOCKUP_WIDTH - 1, core.MOCKUP_HEIGHT - 1],
             [0, core.MOCKUP_HEIGHT - 1]],
            dtype=np.float32,
        )
        transform = cv2.getPerspectiveTransform(source, target)
        assets = core._SceneAssets(base, mask, illumination, transform, ())

        artwork = np.zeros((core.MOCKUP_HEIGHT, core.MOCKUP_WIDTH, 4), dtype=np.uint8)
        artwork[:, :, 3] = 255
        # Pale beige highlights would clip without protection. Darker grain details
        # remain distinguishable after the scene light is applied.
        artwork[:, : core.MOCKUP_WIDTH // 3, :3] = (210, 195, 170)
        artwork[:, core.MOCKUP_WIDTH // 3 : 2 * core.MOCKUP_WIDTH // 3, :3] = (248, 246, 242)
        artwork[:, 2 * core.MOCKUP_WIDTH // 3 :, :3] = (80, 70, 60)
        for x in range(70, 430, 70):
            artwork[:, x : x + 35, :3] = (120, 105, 85)
        art_image = Image.fromarray(artwork, "RGBA")

        with patch.object(core, "_scene_assets", return_value=assets):
            output = np.asarray(core.render_scene(Path("scene.png"), art_image, {"quad": [1, 2, 3, 4]}))

        # The scene median is 100, so the bright half receives the maximum 1.42 factor.
        # The beige highlight stays below clipping and its source texture remains visible.
        beige_light = output[8, 4:8].astype(np.int16)
        self.assertLess(int(beige_light[:, 0].max()), 255)
        self.assertGreater(int(beige_light[:, 0].max() - beige_light[:, 0].min()), 5)
        self.assertLess(int(beige_light[:, 0].mean()), 250)

        # Near-white pixels receive no additional highlight, while dark art keeps it.
        white_light = output[8, 16, :].astype(np.int16)
        self.assertTrue(np.all(white_light <= np.asarray((248, 246, 242)) + 2))
        dark_light = output[8, 28, :].astype(np.int16)
        np.testing.assert_allclose(dark_light, np.asarray((80, 70, 60)) * 1.42, atol=3)
        dark_shadow = output[24, 28, :].astype(np.int16)
        np.testing.assert_allclose(dark_shadow, np.asarray((80, 70, 60)) * 0.58, atol=3)

    def test_scenes_five_through_eight_restore_psd_camera_details(self):
        camera_layers = {5: 8, 6: 7, 7: 11, 8: 6}
        production = Image.new("RGBA", (app.PRINT_WIDTH, app.PRINT_HEIGHT), (40, 170, 220, 255))
        artwork = app.fit_mockup_canvas(production)
        scenes = app.ensure_scenes()
        calibrations = app.load_calibrations()

        for scene_index, camera_layer_index in camera_layers.items():
            with self.subTest(scene=scene_index):
                calibration = calibrations[scene_index - 1]
                foreground_layers = calibration["foreground_layers"]
                foreground_indices = [layer["layer_index"] for layer in foreground_layers]
                self.assertIn(camera_layer_index, foreground_indices)

                camera_layer = next(
                    layer for layer in foreground_layers
                    if layer["layer_index"] == camera_layer_index
                )
                with Image.open(app.APP_ROOT / camera_layer["path"]) as layer_image:
                    camera_pixels = np.asarray(layer_image.convert("RGBA"))
                untouched_by_later_layers = np.ones(camera_pixels.shape[:2], dtype=bool)
                for foreground in foreground_layers:
                    if foreground["layer_index"] <= camera_layer_index:
                        continue
                    with Image.open(app.APP_ROOT / foreground["path"]) as later_image:
                        later_alpha = np.asarray(later_image.convert("RGBA"))[:, :, 3]
                    untouched_by_later_layers &= later_alpha == 0

                opaque_camera_pixels = (camera_pixels[:, :, 3] == 255) & untouched_by_later_layers
                self.assertGreater(np.count_nonzero(opaque_camera_pixels), 0)
                output = app.render_scene(scenes[scene_index - 1], artwork, calibration)
                y, x = np.argwhere(opaque_camera_pixels)[0]
                np.testing.assert_array_equal(
                    np.asarray(output)[y, x],
                    camera_pixels[y, x, :3],
                )

    def test_psd_foreground_hand_layer_overlays_new_art_instead_of_revealing_old_base(self):
        scenes = app.ensure_scenes()
        calibration = app.load_calibrations()[1]
        output = app.render_scene(
            scenes[1],
            app.fit_mockup_canvas(Image.new("RGBA", (app.PRINT_WIDTH, app.PRINT_HEIGHT), (40, 170, 220, 255))),
            calibration,
        )
        foreground = next(layer for layer in calibration["foreground_layers"] if layer["layer_index"] == 6)
        with Image.open(app.APP_ROOT / foreground["path"]) as layer_image:
            layer_pixels = np.asarray(layer_image.convert("RGBA"))
        alpha = layer_pixels[:, :, 3] > 250
        with Image.open(app.APP_ROOT / calibration["print_mask"]) as mask_image:
            alpha &= np.asarray(mask_image.convert("L")) > 250
        y, x = np.argwhere(alpha)[len(np.argwhere(alpha)) // 2]
        expected = layer_pixels[y, x, :3]
        actual = np.asarray(output)[y, x]
        np.testing.assert_allclose(actual, expected, atol=2)

    def test_scene_seven_uses_visible_finger_layer_outside_the_case_mask(self):
        scenes = app.ensure_scenes()
        calibration = app.load_calibrations()[6]
        foreground = next(
            layer for layer in calibration["foreground_layers"] if layer["layer_index"] == 8
        )
        with Image.open(app.APP_ROOT / foreground["path"]) as layer_image:
            layer_pixels = np.asarray(layer_image.convert("RGBA"))
        with Image.open(app.APP_ROOT / calibration["print_mask"]) as mask_image:
            face_mask = np.asarray(mask_image.convert("L")) > 250
        visible_finger_pixels = (layer_pixels[:, :, 3] > 250) & ~face_mask
        self.assertGreater(np.count_nonzero(visible_finger_pixels), 1000)

        production = Image.new("RGBA", (app.PRINT_WIDTH, app.PRINT_HEIGHT), (40, 170, 220, 255))
        output = app.render_scene(scenes[6], app.fit_mockup_canvas(production), calibration)
        y, x = np.argwhere(visible_finger_pixels)[len(np.argwhere(visible_finger_pixels)) // 2]
        np.testing.assert_allclose(np.asarray(output)[y, x], layer_pixels[y, x, :3], atol=2)

    def test_project_json_is_written_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            app.save_json(path, {"prompt": "天眼阶梯", "dpi": 500})
            self.assertEqual(app.load_json(path, {}), {"prompt": "天眼阶梯", "dpi": 500})


if __name__ == "__main__":
    unittest.main()
