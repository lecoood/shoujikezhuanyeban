import unittest

from design_plans import LAYOUTS, PRESETS, SAFETY, STYLE_CATALOG, assign_batch_styles, compile_plan, digest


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

    def test_all_fifty_style_configs_are_independent_complete_and_color_unbound(self):
        expected_labels = [
            "梦幻童话风", "韩系治愈风", "奶油马卡龙风", "3D立体卡通风", "日系可爱风",
            "梦幻仙境风", "毛绒玩具风", "手绘涂鸦萌系风", "朋克街头风", "赛博朋克风",
            "Y2K 千禧潮流风", "街头涂鸦风", "美式波普风", "极繁主义风", "蒸汽波风", "甜酷少女风",
            "美式复古风", "70年代复古风", "维多利亚复古风", "学院复古风", "复古拼贴风",
            "复古海报风", "复古植物标本风", "美式西部风", "水彩手绘风", "油画艺术风",
            "极简线条风", "日系浮世绘风", "美式漫画风", "几何抽象风", "版画艺术风",
            "超现实主义风", "森林自然风", "星空宇宙风", "波西米亚风", "北欧插画风",
            "海洋梦境风", "魔法森林风", "神秘星月风", "热带植物风", "轻奢鎏金风",
            "哥特暗黑风", "新艺术装饰风", "浮雕雕刻风", "镭射幻彩风", "大理石纹理风",
            "透明玻璃风", "黏土手办风", "像素游戏风", "欧式华丽装饰风",
        ]
        self.assertEqual([style["label"] for style in STYLE_CATALOG.values()], expected_labels)
        self.assertEqual(len(STYLE_CATALOG), 50)
        self.assertEqual(len(PRESETS["categories"]), 6)
        self.assertEqual(sum(len(item["style_ids"]) for item in PRESETS["categories"].values()), 50)
        required = {"visual", "subject", "composition", "line", "material", "motifs",
                    "density", "palette_directions", "prompt", "diversity"}
        self.assertTrue(all(required <= style.keys() for style in STYLE_CATALOG.values()))
        self.assertEqual(len({style["prompt"] for style in STYLE_CATALOG.values()}), 50)
        prompts = {self.compile({"style_ids": [style_id], "style_mode": "single"})["prompt"]
                   for style_id in STYLE_CATALOG}
        self.assertEqual(len(prompts), 50)
        for style_id, style in STYLE_CATALOG.items():
            result = self.compile({"style_ids": [style_id], "style_mode": "single"})
            self.assertTrue(result["can_generate"], style_id)
            self.assertEqual(result["plan"]["palette"], {
                "primary": {"color": "", "locked": False},
                "secondary": {"color": "", "locked": False},
                "accent": {"color": "", "locked": False},
            })
            self.assertNotRegex(result["prompt"], r"#[0-9A-Fa-f]{6}")
            self.assertEqual(result["plan"]["style_configs"][style_id], style)

    def test_layout_rules_remain_independently_editable(self):
        for layout in LAYOUTS:
            result = self.compile({"style_ids": ["gothic_dark"], "style_mode": "single",
                                   "layout": layout, "size": "prominent"})
            self.assertEqual(result["plan"]["layout"], layout)
            self.assertIn(SAFETY, result["prompt"])
            self.assertNotIn("31%", result["prompt"])

    def test_explicit_choices_and_locked_colors(self):
        colors = {"primary": {"color": "#111111", "locked": True},
                  "accent": {"color": "#242424", "locked": True}}
        result = self.compile({"style_ids": ["gothic_dark"], "style_mode": "single",
                               "subject": "银色鲸鱼", "layout": "comic", "text": "无文字",
                               "keep": "右鳍", "exclude": "烟雾", "shell": "black", "palette": colors})
        self.assertEqual(result["plan"]["subject"], "银色鲸鱼")
        self.assertEqual(result["plan"]["text"], "无文字")
        self.assertEqual(result["plan"]["palette"]["primary"], colors["primary"])
        self.assertNotIn("accent", result["suggestions"])
        self.assertIn("必留：右鳍", result["prompt"])
        self.assertIn("#111111固定", result["prompt"])
        self.assertIn("#242424固定", result["prompt"])

    def test_user_no_text_overrides_style_and_literal_keep_stays_explicit(self):
        result = self.compile({"style_ids": ["retro_poster"], "style_mode": "single", "keep": "鲸鱼"},
                              raw="画一条鲸鱼，不要文字。")
        self.assertEqual(result["plan"]["text"], "无文字")
        self.assertIn("必留：鲸鱼", result["prompt"])
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.compile({"style_ids": ["retro_poster"], "style_mode": "single",
                          "text": "加入复古标题"}, raw="画一条鲸鱼，不要文字。")

    def test_reference_no_stale_manual_style_and_uses_placement(self):
        first = self.compile({"preset": "reference", "style": "水彩绘画", "placement": "full"}, reference=True)
        local = self.compile({"preset": "reference", "style": "水彩绘画", "placement": "local"}, reference=True)
        self.assertNotIn("水彩绘画", first["prompt"])
        self.assertNotEqual(first["prompt"], local["prompt"])
        self.assertIn("沿用参考图绘画方式", first["prompt"])

    def test_palette_direction_changes_without_binding_style(self):
        base = self.compile({"style_ids": ["gothic_dark"], "style_mode": "single"})
        alternate = self.compile({"style_ids": ["gothic_dark"], "style_mode": "single",
                                  "palette_direction": "pastel"})
        self.assertEqual(base["plan"]["style_ids"], alternate["plan"]["style_ids"])
        self.assertNotEqual(base["prompt"], alternate["prompt"])
        self.assertNotIn("#1D2028", base["prompt"])
        custom = self.compile({"palette_direction": "warm"})
        self.assertIn(f"配色方向：{PRESETS['palette_directions']['warm']}", custom["prompt"])

    def test_blend_applies_all_selected_styles_and_preserves_user_description(self):
        raw = "主体必须是一只白猫，保留蓝色项圈，不要金色。"
        result = self.compile({"style_ids": ["dreamy_fairytale", "minimal_line"], "style_mode": "blend",
                               "keep": "蓝色项圈", "exclude": "金色装饰"}, raw=raw)
        self.assertEqual(result["raw_description"], raw)
        self.assertEqual(result["plan"]["style_ids"], ["dreamy_fairytale", "minimal_line"])
        self.assertIn("梦幻童话风", result["prompt"])
        self.assertIn("极简线条风", result["prompt"])
        self.assertIn(raw, result["prompt"])
        self.assertIn("不要金色", result["prompt"])

    def test_batch_distribution_is_deterministic_unique_first_and_diverse(self):
        candidates = list(STYLE_CATALOG)
        reference_ids = [f"ref-{index}" for index in range(12)]
        first = assign_batch_styles(candidates, reference_ids, "fixed-test-seed")
        second = assign_batch_styles(candidates, reference_ids, "fixed-test-seed")
        self.assertEqual(first, second)
        assigned = [item["style_ids"][0] for item in first]
        self.assertEqual(len(set(assigned)), 12)
        for left_id, right_id in zip(assigned, assigned[1:]):
            left, right = STYLE_CATALOG[left_id], STYLE_CATALOG[right_id]
            self.assertNotEqual(left["category"], right["category"])
            self.assertNotEqual(left["diversity"]["line"], right["diversity"]["line"])
            self.assertNotEqual(left["diversity"]["ornament"], right["diversity"]["ornament"])
        directions = [item["palette_direction"] for item in first]
        self.assertGreater(len(set(directions)), 1)
        limited = assign_batch_styles(candidates[:3], reference_ids, "fixed-test-seed", "warm")
        self.assertEqual({item["palette_direction"] for item in limited}, {"warm"})
        self.assertTrue(all(left["style_ids"] != right["style_ids"] for left, right in zip(limited, limited[1:])))

    def test_legacy_presets_map_to_standard_style_configs(self):
        for legacy, style_id in PRESETS["legacy_presets"].items():
            compiled = self.compile({"preset": legacy})
            self.assertEqual(compiled["plan"]["style_ids"], [style_id])
            self.assertEqual(compiled["plan"]["preset"], legacy)

    def test_safety_conflicts_and_invalid_batch_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "未知字段"):
            self.compile({"safety": "none"})
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.compile({"text": "无文字", "keep": "标题"})
        with self.assertRaisesRegex(ValueError, "参考来源"):
            self.compile({"source": "flat", "purpose": "extract"}, reference=True)
        with self.assertRaisesRegex(ValueError, "批量分配"):
            self.compile({"style_ids": ["dreamy_fairytale", "cyberpunk"], "style_mode": "batch"})
