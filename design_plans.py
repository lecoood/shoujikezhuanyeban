"""Rules for compiling a confirmed POD print design."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import re

from model_providers import PROVIDER_OPTIONS, SEEDREAM_PROMPT_MAX_CHARS

RULE_VERSION = "pod-print-1"
REFERENCE_VERSION = "normalized-reference-1"
SAFETY = "只画1:2满版平面印花，背景到四边。关键轮廓、标题和标志完整纳入横20–80%、纵40–90%，顶部40%仅放非关键背景。避开开孔、圆角、壳边；不画样机或校对线。"
PRESETS = json.loads(Path(__file__).with_name("design_presets.json").read_text(encoding="utf-8"))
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


def digest(value):
    """Canonical, UTF-8 JSON SHA-256 for the server's confirmation records."""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def options():
    return {
        **copy.deepcopy(PRESETS),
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


def compile_plan(raw, description, inputs, *, reference, model):
    raw = _text(raw, 8000)
    description = raw if description is None else _text(description, 8000)
    if not isinstance(inputs, dict):
        raise ValueError("设计方案格式无效。")
    available = set(FIELD_LABELS) | {"preset", "style", "layout", "size", "placement", "source",
                                   "purpose", "shell", "palette", "original_palette", "adapt_shell"}
    if inputs.keys() - available:
        raise ValueError("设计方案含有未知字段或尝试修改印花安全规则。")
    default_preset = "reference" if reference else "custom"
    presets = PRESETS["presets"]
    preset = _choice(inputs.get("preset"), {*presets, "custom", "reference"}, default_preset)
    if preset == "reference" and not reference:
        raise ValueError("随参考图风格需要绑定参考图。")
    defaults = presets.get(preset, {})
    layout = _choice(inputs.get("layout"), LAYOUTS, defaults.get("layout", "lower"))
    size = _choice(inputs.get("size"), SIZES, "standard")
    placement = _choice(inputs.get("placement"), {"full", "local"}, "full")
    source = _choice(inputs.get("source"), SOURCES, "unspecified") if reference else None
    purpose = _choice(inputs.get("purpose"), PURPOSES, "preserve") if reference else None
    shell = _choice(inputs.get("shell"), SHELLS, "auto")
    adapt_shell = inputs.get("adapt_shell", False)
    if not isinstance(adapt_shell, bool):
        raise ValueError("壳底适配选项无效。")
    fields = {key: _text(inputs.get(key, defaults.get(key, "")), 1200) for key in FIELD_LABELS}
    # Even an accidental legacy style value cannot override an explicit “follow reference”.
    style = "" if preset == "reference" else _text(inputs.get("style", defaults.get("label", "")), 1200)
    palette, suggestions = _colors({**inputs, "shell": shell}, defaults.get("palette", {}))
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
        if "text" in inputs and fields["text"] and fields["text"].strip() not in no_text and fields["text"] != defaults.get("text"):
            raise ValueError("发送描述要求无文字，与方案文字字段冲突。")
        fields["text"] = "无文字"
    if fields["text"].strip() in no_text and re.search(r"文字|文案|标语|标题|口号|字样", fields["keep"]):
        raise ValueError("文字要求和必留元素冲突，请先调整设计方案。")
    _, layout_text, widths, heights = LAYOUTS[layout]
    index = list(SIZES).index(size)
    sections = [description] if description else []
    sections += [f"{label}：{fields[key]}" for key, label in FIELD_LABELS.items()
                 if fields[key] and f"{label}：{fields[key]}" not in description]
    if style and style not in description:
        sections.append(f"风格：{style}")
    if reference:
        parts = [PURPOSES[purpose][1]]
        if preset == "reference":
            parts.append("沿用参考图绘画方式")
        if source == "case" and purpose != "extract":
            parts.append("实物照只参考壳面印花，忽略承载物")
        elif source == "flat":
            parts.append("按独立平面图处理")
        sections.append("；".join(parts) + "。")
    visual = layout_text.format(w=widths[index], h=heights[index])
    edge = "背景纹样贯穿四边" if placement == "full" else "关注中央区域，边缘装饰低密度"
    sections.append(f"布局：{visual}；{edge}。")
    colors = "、".join(f"{PALETTE_LABELS[key]}{item['color']}{'固定' if item['locked'] else ''}"
                      for key, item in palette.items() if item["color"])
    if colors:
        sections.append(colors + "。")
    if shell in SHELL_GUIDANCE:
        sections.append(f"适配{SHELLS[shell]}壳" + (f"：{SHELL_GUIDANCE[shell]}，保持锁定色。" if adapt_shell else "。"))
    if preset in presets and description.strip():
        sections.append("以用户明确要求、必留与锁色为准，预设只补充空白。")
    sections.append(SAFETY)
    prompt = "\n".join(sections)
    max_chars = SEEDREAM_PROMPT_MAX_CHARS if model.strip().lower() == PROVIDER_OPTIONS["tokenhub_seedream"]["model"] else None
    plan = {**fields, "preset": preset, "style": style, "layout": layout, "size": size, "placement": placement,
            "source": source, "purpose": purpose, "shell": shell, "palette": palette,
            "original_palette": original_palette, "adapt_shell": adapt_shell}
    return {"raw_description": raw, "send_description": description, "plan": plan, "prompt": prompt,
            "suggestions": suggestions, "prompt_chars": len(prompt), "max_chars": max_chars,
            "can_generate": max_chars is None or len(prompt) <= max_chars,
            "rule_version": RULE_VERSION, "preset_version": PRESETS["version"]}
