import unittest

from design_plans import LAYOUTS, PRESETS, SAFETY, compile_plan, digest


class DesignPlanTests(unittest.TestCase):
    def compile(self, plan=None, raw="  宁静的海岸？\n保持细节。  ", send=None, reference=False):
        return compile_plan(raw, send, plan or {}, reference=reference, model="seedream-image-v5.0-pro")

    def test_sha256_fixed_json_vector(self):
        self.assertEqual(digest({}), "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a")
        self.assertEqual(digest({"b": 2, "a": 1}), digest({"a": 1, "b": 2}))

    def test_description_unmodified_and_length_budget(self):
        raw = "  原文？\n第二行  "
        result = self.compile(raw=raw)
        self.assertEqual(result["raw_description"], raw)
        self.assertTrue(result["prompt"].startswith(raw))
        alternate = self.compile(raw=raw, send="明确选用的发送文字")
        self.assertEqual(alternate["raw_description"], raw)
        self.assertTrue(alternate["prompt"].startswith("明确选用的发送文字"))
        too_long = self.compile(raw="字" * 601)
        self.assertFalse(too_long["can_generate"])
        self.assertTrue(too_long["prompt"].startswith("字" * 601))

    def test_five_presets_and_layouts_are_independent(self):
        prompts = {self.compile({"preset": preset})["prompt"] for preset in PRESETS["presets"]}
        self.assertEqual(len(prompts), 5)
        for layout in LAYOUTS:
            result = self.compile({"preset": "dark", "layout": layout, "size": "prominent"})
            self.assertEqual(result["plan"]["layout"], layout)
            self.assertIn(SAFETY, result["prompt"])
            self.assertNotIn("31%", result["prompt"])

    def test_explicit_choices_and_locked_colors(self):
        colors = {"primary": {"color": "#111111", "locked": True},
                  "accent": {"color": "#242424", "locked": True}}
        result = self.compile({"preset": "dark", "subject": "银色鲸鱼", "layout": "comic", "text": "无文字",
                               "keep": "右鳍", "exclude": "烟雾", "shell": "black", "palette": colors})
        self.assertEqual(result["plan"]["subject"], "银色鲸鱼")
        self.assertEqual(result["plan"]["text"], "无文字")
        self.assertEqual(result["plan"]["palette"]["primary"], colors["primary"])
        self.assertNotIn("accent", result["suggestions"])
        self.assertIn("必留：右鳍", result["prompt"])

    def test_user_no_text_overrides_preset_and_literal_keep_stays_explicit(self):
        result = self.compile({"preset": "retro", "keep": "鲸鱼"}, raw="画一条鲸鱼，不要文字。")
        self.assertEqual(result["plan"]["text"], "无文字")
        self.assertIn("必留：鲸鱼", result["prompt"])
        self.assertNotIn("标题与辅助字", result["prompt"])
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.compile({"preset": "retro", "text": "加入复古标题"}, raw="画一条鲸鱼，不要文字。")

    def test_reference_no_stale_style_and_uses_placement(self):
        first = self.compile({"style": "水彩绘画", "placement": "full"}, reference=True)
        local = self.compile({"style": "水彩绘画", "placement": "local"}, reference=True)
        self.assertNotIn("水彩绘画", first["prompt"])
        self.assertNotEqual(first["prompt"], local["prompt"])
        self.assertIn("沿用参考图绘画方式", first["prompt"])

    def test_safety_and_conflicts_are_validated(self):
        with self.assertRaisesRegex(ValueError, "安全"):
            self.compile({"safety": "none"})
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.compile({"text": "无文字", "keep": "标题"})
        with self.assertRaisesRegex(ValueError, "参考来源"):
            self.compile({"source": "flat", "purpose": "extract"}, reference=True)
