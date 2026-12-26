"""Rules for compiling a confirmed POD print design."""
from __future__ import annotations

import copy
import hashlib
import json
import random
from pathlib import Path
import re

from model_providers import PROVIDER_OPTIONS, SEEDREAM_PROMPT_MAX_CHARS

RULE_VERSION = "pod-print-1"
REFERENCE_VERSION = "normalized-reference-1"
SAFETY = "只画1:2满版平面印花，背景到四边。关键轮廓、标题和标志完整纳入横20–80%、纵40–90%，顶部40%仅放非关键背景。避开开孔、圆角、壳边；不画样机或校对线。"
PRESETS = json.loads(Path(__file__).with_name("design_presets.json").read_text(encoding="utf-8"))
STYLE_CATALOG = PRESETS["styles"]
LEGACY_PRESETS = PRESETS["legacy_presets"]
STYLE_MODES = {"single", "blend", "batch"}
SELECTION_METHODS = {"manual", "random", "legacy", "batch"}
LAYOUTS = {
    "lower": ("下部单主体", "下部单焦点，横向主图占窗口宽{w}%，纵长图占窗口高{h}%，按长向保形", (75, 84, 92), (70, 80, 90)),
    "badge": ("对称徽章", "徽章下部对称，核心占窗口宽{w}%，外围纹样可延伸", (70, 80, 90), (0, 0, 0)),
    "comic": ("漫画分区拼贴", "主格占窗口宽{w}%，关键面板分布于窗口高{h}%，逐格保护人脸和字", (60, 70, 80), (75, 85, 95)),
    "guidance": ("场景引导线", "道路或纹理由边缘引向焦点，焦点占窗口宽{w}%", (40, 52, 65), (0, 0, 0)),
    "landscape": ("自然风景或环境场景", "以前中远景建立重心；若有关键景物约占窗口宽{w}%", (45, 57, 70), (0, 0, 0)),
}
SIZES = {"compact": "紧凑", "standard": "标准", "prominent": "醒目"}
SOURCES = {"unspecified": "未指定", "flat": "平面图案", "case": "手机壳成品照"}
PURPOSES = {
    "preserve": ("尽量保留原图", "尽量保留主体、姿态、配色与细节，只优化大小、构图和必要补边"),
    "background": ("保留主体，重做背景", "尽量保留可辨认主体，只按方案重新设计背景"),
    "style": ("保留风格，重做内容", "沿用参考图的线条、质感和色块关系，按新主题改画内容"),
    "colors": ("保留颜色，改变构图", "沿用参考图颜色关系，按新布局重新布置主体"),
    "extract": ("从实物照片提取印花", "仅重绘壳面可见印花，忽略承载物和环境，遮挡处用相邻纹理补全"),
}
SHELLS = {"auto": "随方案", "black": "黑色", "white": "白色", "light": "浅色", "dark": "深色"}
SHELL_GUIDANCE = {
    "black": "深主体可用较亮轮廓与黑壳分离",
    "dark": "用适度提亮的轮廓或层次分离深壳",
    "white": "浅主体可用较深轮廓与白壳分离",
    "light": "给浅主体保留清楚的轮廓明度差",
}
PALETTE_LABELS = {"primary": "主色", "secondary": "辅色", "accent": "点缀"}
FIELD_LABELS = {"theme": "主题", "subject": "主体", "background": "背景", "density": "装饰",
                "texture": "线条质感", "text": "文字", "keep": "必留", "exclude": "禁止"}


def _validate_style_catalog():
    required = {"id", "label", "english", "category", "visual", "subject", "composition",
                "line", "material", "motifs", "density", "palette_directions", "prompt", "diversity"}
    categories = PRESETS["categories"]
    categorized = [style_id for category in categories.values() for style_id in category["style_ids"]]
    if len(categories) != 6 or len(categorized) != 50 or len(STYLE_CATALOG) != 50 or set(categorized) != set(STYLE_CATALOG):
        raise RuntimeError("POD 标准风格库必须包含 50 种且每种只属于一个系列。")
    for style_id, style in STYLE_CATALOG.items():
        if (style_id != style.get("id") or required - style.keys()
                or style_id not in categories.get(style["category"], {}).get("style_ids", [])):
            raise RuntimeError(f"POD 风格配置不完整：{style_id}")
        if any(not isinstance(style[key], str) or not style[key].strip()
               for key in required - {"palette_directions", "diversity"}):
            raise RuntimeError(f"POD 风格缺少独立视觉规则：{style_id}")
        if not isinstance(style["palette_directions"], list) or len(style["palette_directions"]) < 3:
            raise RuntimeError(f"POD 风格配色建议不足：{style_id}")
        if not isinstance(style["diversity"], dict) or len(style["diversity"]) < 3:
            raise RuntimeError(f"POD 风格多样性轴配置不足：{style_id}")


_validate_style_catalog()
if set(LEGACY_PRESETS) != set(PRESETS["legacy_palette_defaults"]):
    raise RuntimeError("旧版风格迁移配置必须同时包含风格映射和配色默认值。")
for legacy, style_id in LEGACY_PRESETS.items():
    if style_id not in STYLE_CATALOG or any(
        not re.fullmatch(r"#[0-9A-Fa-f]{6}", color)
        for color in PRESETS["legacy_palette_defaults"][legacy].values()
    ):
        raise RuntimeError(f"旧版风格迁移配置无效：{legacy}")


def digest(value):
    """Canonical, UTF-8 JSON SHA-256 for the server's confirmation records."""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def options():
    return {
        **copy.deepcopy(PRESETS),
        "presets": {key: copy.deepcopy(STYLE_CATALOG[style_id])
                    for key, style_id in LEGACY_PRESETS.items()},
        "style_modes": {"single": "单选", "blend": "多选融合", "batch": "批次分配"},
        "layouts": {key: data[0] for key, data in LAYOUTS.items()},
        "sizes": SIZES, "sources": SOURCES, "purposes": {key: data[0] for key, data in PURPOSES.items()},
        "shells": SHELLS, "palette_labels": PALETTE_LABELS,
    }


def _choice(value, allowed, fallback):
    if value is None:
        return fallback
    if not isinstance(value, str) or value not in allowed:
        raise ValueError("设计方案选项无效。")
    return value


def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"设计字段须为文本且不超过 {limit} 字符。")
    return value


def _colors(plan, defaults):
    original = plan.get("palette", {})
    if not isinstance(original, dict) or original.keys() - PALETTE_LABELS.keys():
        raise ValueError("配色方案无效。")
    palette = {}
    suggestions = {}
    shell = plan.get("shell")
    for key in PALETTE_LABELS:
        entry = original.get(key, {})
        if not isinstance(entry, dict) or entry.keys() - {"color", "locked"}:
            raise ValueError("配色字段无效。")
        color = entry.get("color", defaults.get(key, ""))
        locked = entry.get("locked", False)
        if (not isinstance(color, str) or (color and not re.fullmatch(r"#[0-9A-Fa-f]{6}", color))
                or not isinstance(locked, bool) or locked and not color):
            raise ValueError("颜色须为 #RRGGBB，锁色时须指定颜色。")
        palette[key] = {"color": color.upper(), "locked": locked}
        if locked or key == "primary" or shell not in SHELL_GUIDANCE:
            continue
        tone = "#C6C9D0" if shell in ("black", "dark") else "#353843"
        if color:
            channels = [int(color[index:index + 2], 16) for index in (1, 3, 5)]
            luma = sum(channel * weight for channel, weight in zip(channels, (0.2126, 0.7152, 0.0722)))
            light = shell in ("black", "dark")
            if (light and luma >= 145) or (not light and luma <= 115):
                continue
            target = 255 if light else 0
            tone = "#" + "".join(f"{round(channel * .58 + target * .42):02X}" for channel in channels)
        suggestions[key] = tone
    return palette, suggestions


def _style_selection(inputs, reference):
    legacy = inputs.get("preset")
    if legacy is None:
        legacy = "reference" if reference else "custom"
    if not isinstance(legacy, str) or legacy not in {*LEGACY_PRESETS, "custom", "reference", "style_library"}:
        raise ValueError("设计风格选项无效。")
    requested = inputs.get("style_ids")
    selection_method = _choice(inputs.get("selection_method"), SELECTION_METHODS,
                               "legacy" if requested is None else "manual")
    if requested is None:
        style_ids = [LEGACY_PRESETS[legacy]] if legacy in LEGACY_PRESETS else []
    else:
        if (not isinstance(requested, list) or len(requested) > len(STYLE_CATALOG)
                or any(not isinstance(style_id, str) or style_id not in STYLE_CATALOG for style_id in requested)
                or len(set(requested)) != len(requested)):
            raise ValueError("风格选择列表无效或含有重复风格。")
        style_ids = list(requested)
    mode = _choice(inputs.get("style_mode"), STYLE_MODES, "single" if len(style_ids) <= 1 else "blend")
    if mode == "single" and len(style_ids) > 1:
        raise ValueError("单选模式只能选择一种风格。")
    if mode == "blend" and len(style_ids) < 2:
        raise ValueError("融合模式至少选择两种风格。")
    if mode == "batch" and (not reference or len(style_ids) == 1):
        raise ValueError("批量分配需要多张参考图，并使用完整风格库或至少两种候选风格。")
    palette_direction = _choice(inputs.get("palette_direction"), PRESETS["palette_directions"], "auto")
    seed = inputs.get("random_seed", "")
    if not isinstance(seed, str) or len(seed) > 128:
        raise ValueError("随机选择编号无效。")
    return legacy, style_ids, mode, selection_method, seed, palette_direction


def _style_prompt(style_ids, mode):
    sections = []
    for index, style_id in enumerate(style_ids):
        style = STYLE_CATALOG[style_id]
        role = "主风格" if index == 0 else "融合风格"
        sections.append(f"{role}「{style['label']}」：{style['prompt']}")
    if mode == "blend":
        sections.append("第一种风格设定视觉基调，其余风格融合兼容的细节，主体保持统一。")
    return sections


def assign_batch_styles(style_ids, reference_ids, seed, palette_direction="auto"):
    if (not isinstance(style_ids, list) or len(style_ids) < 2
            or any(not isinstance(style_id, str) or style_id not in STYLE_CATALOG for style_id in style_ids)
            or len(set(style_ids)) != len(style_ids)):
        raise ValueError("批次至少需要两种互不重复的候选风格。")
    if (not isinstance(reference_ids, list) or not 2 <= len(reference_ids) <= 2000
            or any(not isinstance(item_id, str) or not item_id for item_id in reference_ids)
            or len(set(reference_ids)) != len(reference_ids)):
        raise ValueError("批次参考图编号无效。")
    if not isinstance(seed, str) or not 8 <= len(seed) <= 128:
        raise ValueError("批次风格分配需要有效随机编号。")
    rng = random.Random(int.from_bytes(hashlib.sha256(seed.encode("utf-8")).digest(), "big"))
    recent = []
    assignments = []
    direction_ids = ([palette_direction] if palette_direction != "auto" else
                     [key for key in PRESETS["palette_directions"] if key != "auto"])
    recent_directions = []
    unused = set(style_ids)

    def similarity(left_id, right_id):
        left, right = STYLE_CATALOG[left_id], STYLE_CATALOG[right_id]
        axes = left["diversity"]
        other = right["diversity"]
        return (
            1000 * (left_id == right_id)
            + 4 * (left["category"] == right["category"])
            + 3 * (axes["composition"] == other["composition"])
            + 2 * (axes["line"] == other["line"])
            + 2 * (axes["material"] == other["material"])
            + 3 * (axes["ornament"] == other["ornament"])
        )

    for reference_id in reference_ids:
        candidates = [style_id for style_id in style_ids if not unused or style_id in unused]
        scored = [(sum(weight * similarity(style_id, old) for weight, old in enumerate(recent, 1)), style_id)
                  for style_id in candidates if not recent or style_id != recent[-1]]
        best = min(score for score, _ in scored)
        choice = rng.choice([style_id for score, style_id in scored if score == best])
        unused.discard(choice)
        direction_pool = [value for value in direction_ids if value not in recent_directions[-3:]] or direction_ids
        direction = rng.choice(direction_pool)
        assignments.append({"reference_id": reference_id, "style_ids": [choice], "style_mode": "single",
                            "palette_direction": direction})
        recent.append(choice)
        recent = recent[-3:]
        recent_directions.append(direction)
    return assignments


def compile_plan(raw, description, inputs, *, reference, model):
    raw = _text(raw, 8000)
    description = raw if description is None else _text(description, 8000)
    if not isinstance(inputs, dict):
        raise ValueError("设计方案格式无效。")
    available = set(FIELD_LABELS) | {"preset", "style", "style_ids", "style_mode", "selection_method",
                                   "random_seed", "palette_direction", "layout", "size", "placement", "source",
                                   "purpose", "shell", "palette", "original_palette", "adapt_shell"}
    if inputs.keys() - available:
        raise ValueError("设计方案含有未知字段或尝试修改印花安全规则。")
    preset, style_ids, style_mode, selection_method, random_seed, palette_direction = _style_selection(
        inputs, reference
    )
    if preset == "reference" and not reference and not style_ids:
        raise ValueError("随参考图风格需要绑定参考图。")
    layout = _choice(inputs.get("layout"), LAYOUTS, "lower")
    size = _choice(inputs.get("size"), SIZES, "standard")
    placement = _choice(inputs.get("placement"), {"full", "local"}, "full")
    source = _choice(inputs.get("source"), SOURCES, "unspecified") if reference else None
    purpose = _choice(inputs.get("purpose"), PURPOSES, "preserve") if reference else None
    shell = _choice(inputs.get("shell"), SHELLS, "auto")
    adapt_shell = inputs.get("adapt_shell", False)
    if not isinstance(adapt_shell, bool):
        raise ValueError("壳底适配选项无效。")
    fields = {key: _text(inputs.get(key, ""), 1200) for key in FIELD_LABELS}
    # Even an accidental legacy style value cannot override an explicit “follow reference”.
    style = "" if preset == "reference" and not style_ids else _text(inputs.get("style", ""), 1200)
    palette, suggestions = _colors({**inputs, "shell": shell}, {})
    original_palette = inputs.get("original_palette", {})
    if (not isinstance(original_palette, dict) or original_palette.keys() - PALETTE_LABELS.keys()
            or any(not isinstance(color, str) or (color and not re.fullmatch(r"#[0-9A-Fa-f]{6}", color))
                   for color in original_palette.values())):
        raise ValueError("原始配色格式无效。")
    original_palette = {key: original_palette.get(key, entry["color"]).upper() for key, entry in palette.items()}
    if not reference and not (description.strip() or fields["theme"].strip() or fields["subject"].strip()):
        raise ValueError("请填写图案描述、主题或主体。")
    if reference and purpose == "extract" and source == "flat":
        raise ValueError("从实物照提取印花需要将参考来源选为成品照或未指定。")
    no_text = {"无", "无文字", "不要文字", "禁止文字"}
    if re.search(r"(?:不要|禁止|不加)(?:任何)?文字|无文字", description):
        if fields["text"] and fields["text"].strip() not in no_text:
            raise ValueError("发送描述要求无文字，与方案文字字段冲突。")
        fields["text"] = "无文字"
    if fields["text"].strip() in no_text and re.search(r"文字|文案|标语|标题|口号|字样", fields["keep"]):
        raise ValueError("文字要求和必留元素冲突，请先调整设计方案。")
    _, layout_text, widths, heights = LAYOUTS[layout]
    index = list(SIZES).index(size)
    sections = [description] if description else []
    sections += [f"{label}：{fields[key]}" for key, label in FIELD_LABELS.items()
                 if fields[key] and f"{label}：{fields[key]}" not in description]
    if style_ids and style_mode != "batch":
        sections.extend(_style_prompt(style_ids, style_mode))
    if style and style not in description:
        sections.append(f"风格补充：{style}")
    if reference:
        parts = [PURPOSES[purpose][1]]
        if preset == "reference" and not style_ids:
            parts.append("沿用参考图绘画方式")
        if source == "case" and purpose != "extract":
            parts.append("实物照只参考壳面印花，忽略承载物")
        elif source == "flat":
            parts.append("按独立平面图处理")
        sections.append("；".join(parts) + "。")
    visual = layout_text.format(w=widths[index], h=heights[index])
    edge = "背景纹样贯穿四边" if placement == "full" else "关注中央区域，边缘装饰低密度"
    sections.append(f"布局：{visual}；{edge}。")
    if palette_direction != "auto":
        sections.append(f"配色方向：{PRESETS['palette_directions'][palette_direction]}。")
    elif style_ids:
        sections.append("配色按主题自由确定，不套用风格示例色值。")
    colors = "、".join(f"{PALETTE_LABELS[key]}{item['color']}{'固定' if item['locked'] else ''}"
                      for key, item in palette.items() if item["color"])
    if colors:
        sections.append(colors + "。")
    if shell in SHELL_GUIDANCE:
        sections.append(f"适配{SHELLS[shell]}壳" + (f"：{SHELL_GUIDANCE[shell]}，保持锁定色。" if adapt_shell else "。"))
    if style_ids or style or palette_direction != "auto":
        sections.append("明确描述、方案布局、必留元素和锁定颜色优先，风格规则仅作补充。")
    sections.append(SAFETY)
    prompt = "\n".join(sections)
    max_chars = SEEDREAM_PROMPT_MAX_CHARS if model.strip().lower() == PROVIDER_OPTIONS["tokenhub_seedream"]["model"] else None
    plan = {**fields, "preset": preset, "style": style, "style_ids": style_ids, "style_mode": style_mode,
            "selection_method": selection_method, "random_seed": random_seed,
            "style_configs": {} if style_mode == "batch" else
            {style_id: copy.deepcopy(STYLE_CATALOG[style_id]) for style_id in style_ids},
            "palette_direction": palette_direction, "layout": layout, "size": size, "placement": placement,
            "source": source, "purpose": purpose, "shell": shell, "palette": palette,
            "original_palette": original_palette, "adapt_shell": adapt_shell}
    return {"raw_description": raw, "send_description": description, "plan": plan, "prompt": prompt,
            "suggestions": suggestions, "prompt_chars": len(prompt), "max_chars": max_chars,
            "can_generate": max_chars is None or len(prompt) <= max_chars,
            "rule_version": RULE_VERSION, "preset_version": PRESETS["version"]}
