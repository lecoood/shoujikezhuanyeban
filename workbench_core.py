from __future__ import annotations

import json
import io
import logging
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps
from psd_tools import PSDImage

from model_providers import PROVIDER_OPTIONS, SEEDREAM_PROMPT_MAX_CHARS, infer_provider_type


APP_ROOT = Path(__file__).resolve().parent
ASSET_PSD = APP_ROOT / "assets" / "source" / "第二版天眼阶梯样机-带标志(2).psd"
SCENE_DIR = APP_ROOT / "assets" / "scenes"
PROJECT_DIR = APP_ROOT / "projects"
USER_DIR = APP_ROOT / "user_data"
EXPORT_DIR = APP_ROOT / "exports"
SETTINGS_PATH = USER_DIR / "settings.json"
APP_NAME = "印物工作台"
KEYRING_SERVICE = "印物工作台模型配置"
PRINT_WIDTH = 1618
PRINT_HEIGHT = 3289
PRINT_DPI = 500
COMPOSITION_WIDTH = 1132
COMPOSITION_HEIGHT = 2264
ARTWORK_AUTOFIT_SCALE = 0.8
RENDERER_VERSION = "background-only-extend-2"
MOCKUP_WIDTH = 1575
MOCKUP_HEIGHT = 3150
DIRECT_ASPECT_TOLERANCE = 0.02
DIRECT_CAMERA_FRACTION = 0.40
DIRECT_BOTTOM_MARGIN = 0.10
DIRECT_SUBJECT_BOTTOM = 1 - DIRECT_BOTTOM_MARGIN
TEMPLATE_REFERENCE = APP_ROOT / "assets" / "templates" / "uv_17promax_reference.tif"
PRINTABLE_AREA_MASK = APP_ROOT / "assets" / "templates" / "printable_area_1132x2264.png"
SUBJECT_SAFE_AREA_MASK = APP_ROOT / "assets" / "templates" / "subject_safe_area_1132x2264.png"
CUSTOMER_IMAGE_BUDGET_RMB = 2.0
AUTO_PALETTE_GUIDANCE = (
    "遵循指定颜色；未指定时按主体、风格和氛围自动配色，区分背景、主体与点缀，保持适合平面印花图稿的层次。"
)
PRINT_GUIDE_VISIBILITY_GUIDANCE = (
    "紫色打印区与黄色安全框仅作隐形定位，不绘制色块、框线、辅助线、网格或标记。"
)
REFERENCE_GUIDE_VISIBILITY_GUIDANCE = (
    "不绘制任何额外矩形框、边框线、裁切标记、测量线、网格或参考标记，只输出图案本身。"
)
CAMERA_SAFE_COMPOSITION_GUIDANCE = (
    "参考画布 1132 × 2264 px（1:2）。主体完整位于紫色打印区和黄色安全框内，宽≤画布70%、高≤35%，中心在高度60%–75%。"
    "顶部35%仅放背景与非关键装饰，避开镜头、壳边和圆角；背景铺满四边，不裁主体。大特写或上方构图也须遵守上述限制。"
    f"{PRINT_GUIDE_VISIBILITY_GUIDANCE}"
)
DIRECT_COMPOSITION_GUIDANCE = (
    f"按 {COMPOSITION_WIDTH} × {COMPOSITION_HEIGHT} px、比例 1:2 构图。"
    "主体和必留元素算作一组，整体宽度不得超过画布的 60%，高度不得超过画布的 31%。"
    f"从画布顶边量起，主体及所有关联物体的完整轮廓必须落在横向 20%–80%、"
    f"纵向 {DIRECT_CAMERA_FRACTION:.0%}–{DIRECT_SUBJECT_BOTTOM:.0%} 的范围内，"
    "并位于紫色打印区域内，留出黄色安全线余量。"
    f"以距底部 {DIRECT_BOTTOM_MARGIN:.0%} 的位置为主体底边，整组从 {DIRECT_SUBJECT_BOTTOM:.0%} 参考线向上构图。"
    "赛车的车头、车尾、全部车轮、必留标志和文字都算入这一组。空间不足时画小整组。"
    f"顶部 {DIRECT_CAMERA_FRACTION:.0%} 仅放背景、纹理和非关键装饰。"
    "背景自然连续铺满四边。只画平面印花，不画参考线、遮罩颜色、手机壳或镜头。"
    f"{PRINT_GUIDE_VISIBILITY_GUIDANCE}"
    "上述限制优先于大特写、主体靠上、标志放顶部或其他会导致越界的描述。"
)
REFERENCE_IMAGE_GUIDANCE = (
    "优先生成一张完整的 1:2 竖版平面印花图稿，图案覆盖整幅画布。"
    "参考图只用于识别并重绘主体、配色、风格、细节和可辨文字。"
    "若参考图包含实物展示，只取其中的印花内容，忽略承载物与环境，被遮挡处按相邻图案补全；"
    "若参考图为平面图案，保留主体并按原风格延展背景，不添加承载物。"
    f"构图画布 {COMPOSITION_WIDTH} × {COMPOSITION_HEIGHT} px（1:2）。"
    "顶部40%仅放背景纹理，不得出现标题、文字、标志或主体细节。"
    "主图、标题、副标题、标志、口号和关联装饰视为一组，完整置于指定构图安全范围内，"
    "完整落在横向20%–80%、纵向40%–90%；整组宽≤60%、高≤31%，放不下时整体缩小并下移。"
    "同一主体默认只保留一个最大版本，用户明确要求多个主体时遵从。"
    "背景色彩与质感和主体协调，连续铺满四边，不留大片空白。"
    f"{REFERENCE_GUIDE_VISIBILITY_GUIDANCE}"
)

SCENE_NAMES = [
    "正面酒红手持", "花瓶侧握", "黑壳斜握", "象牙白平铺",
    "酒红斜握", "咖色正面手持", "白壳多指手持", "黑壳近景手持",
]

for folder in (SCENE_DIR, PROJECT_DIR, USER_DIR, EXPORT_DIR):
    folder.mkdir(parents=True, exist_ok=True)


@dataclass
class ModelProfile:
    profile_id: str
    name: str
    base_url: str
    model: str
    provider_type: str = "openai_images"
    estimated_cost_rmb: float | None = None
    max_cost_rmb: float | None = None
    revision: str = ""


@dataclass
class RepairProfile:
    profile_id: str
    name: str
    base_url: str
    model: str
    estimated_cost_rmb: float
    max_cost_rmb: float | None = None


_SUBJECT_SEGMENTER = None
_SUBJECT_SEGMENTER_LOCK = threading.Lock()


def model_profile_from_data(value: dict[str, Any]) -> ModelProfile:
    data = dict(value)
    if not data.get("provider_type"):
        data["provider_type"] = infer_provider_type(data.get("model", ""), data.get("base_url", ""))
    return ModelProfile(**data)


@dataclass
class Artwork:
    artwork_id: str
    title: str
    prompt: str
    profile_id: str
    model: str
    template: str
    style: str
    palette: list[str]
    placement: str
    created_at: str
    image_path: str
    opacity: int = 100
    visible: bool = True
    scale: int = 100
    rotation: int = 0
    x_offset: int = 0
    y_offset: int = 0
    provider_type: str = "openai_images"
    source_type: str = "generated"
    validation_status: str = "not_required"
    customer_intake_id: str = ""
    repair_cost_rmb: float = 0.0
    render_mode: str = "legacy"
    composition_check: dict[str, Any] = field(default_factory=dict)
    reference_name: str = ""


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    return cleaned.strip("._-") or "case"


def build_image_prompt(
    prompt: str, style: str, placement: str, model: str = "", *, direct: bool = False, reference: bool = False,
) -> str:
    if direct:
        custom_prompt = prompt.strip()
        if reference:
            instructions = (
                REFERENCE_IMAGE_GUIDANCE,
                f"绘画方式：{style}。配色：{AUTO_PALETTE_GUIDANCE}",
            )
        else:
            instructions = (
                "产品模板：UV Apple iPhone 17 Pro Max 天眼阶梯",
                f"绘画方式：{style}。构图：{placement}。{AUTO_PALETTE_GUIDANCE}",
                DIRECT_COMPOSITION_GUIDANCE,
            )
        for instruction in instructions:
            if "?" in instruction or chr(0xFFFD) in instruction:
                raise ValueError("系统生图提示词编码损坏，请先修复工作台提示词配置。")
        enriched = "\n".join((custom_prompt, *instructions) if custom_prompt or not reference else instructions)
        if model.strip().lower() == PROVIDER_OPTIONS["tokenhub_seedream"]["model"] and len(enriched) > SEEDREAM_PROMPT_MAX_CHARS:
            available = SEEDREAM_PROMPT_MAX_CHARS - len("\n".join(("", *instructions)))
            raise ValueError(f"含构图规则的 Seedream v5 Pro 提示词最多 {SEEDREAM_PROMPT_MAX_CHARS} 字符，请将自定义描述缩短至 {available} 字符以内。")
        return enriched

    parts = [
        prompt.strip(),
        "产品模板：UV Apple iPhone 17 Pro Max 天眼阶梯",
        f"构图参考画布：{COMPOSITION_WIDTH} × {COMPOSITION_HEIGHT} px，比例 1:2",
        f"目标印刷画布：{PRINT_WIDTH} × {PRINT_HEIGHT} px，{PRINT_DPI} DPI，纵向比例约 0.492",
        f"绘画方式：{style}",
        f"配色策略：{AUTO_PALETTE_GUIDANCE}",
        f"构图：{placement}",
        f"构图与摄像头裁切保护：{CAMERA_SAFE_COMPOSITION_GUIDANCE}",
        "请生成用于手机壳印花的完整独立图案，不要生成手机壳模型、镜头孔、文字水印或展示 mockup。最终图片会按厂家画布比例适配。",
    ]
    if model:
        parts.append(f"当前模型：{model}")
    result = "\n".join(parts)
    if any("?" in instruction or chr(0xFFFD) in instruction for instruction in parts[1:]):
        raise ValueError("系统生图提示词编码损坏，请先修复工作台提示词配置。")
    return result


def fit_without_cropping(source: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Fit all source content, extending its edge background to fill the target."""
    source = ImageOps.exif_transpose(source).convert("RGBA")
    fitted = ImageOps.contain(source, size, method=Image.Resampling.LANCZOS)
    pad_left = (size[0] - fitted.width) // 2
    pad_right = size[0] - fitted.width - pad_left
    pad_top = (size[1] - fitted.height) // 2
    pad_bottom = size[1] - fitted.height - pad_top
    if not any((pad_left, pad_right, pad_top, pad_bottom)):
        return fitted
    pixels = np.asarray(fitted)
    border_mode = cv2.BORDER_REFLECT_101 if min(fitted.size) > 1 else cv2.BORDER_REPLICATE
    extended = cv2.copyMakeBorder(
        pixels,
        pad_top,
        pad_bottom,
        pad_left,
        pad_right,
        border_mode,
    )
    return Image.fromarray(extended, "RGBA")


CASE_SURFACE_AUTO_CONFIDENCE = 0.65


def _order_case_corners(points: np.ndarray) -> np.ndarray:
    """Return quadrilateral points in top-left, top-right, bottom-right, bottom-left order."""
    points = np.asarray(points, dtype=np.float32).reshape(4, 2)
    offsets = points - points.mean(axis=0)
    ordered = points[np.argsort(np.arctan2(offsets[:, 1], offsets[:, 0]))]
    return np.roll(ordered, -int(np.argmin(ordered.sum(axis=1))), axis=0)


def _quad_geometry(points: np.ndarray) -> tuple[float, float]:
    width = (np.linalg.norm(points[1] - points[0]) + np.linalg.norm(points[2] - points[3])) / 2
    height = (np.linalg.norm(points[3] - points[0]) + np.linalg.norm(points[2] - points[1])) / 2
    area = abs(float(cv2.contourArea(points)))
    return area, width / max(height, 1.0)


def detect_phone_case_surface(image: Image.Image) -> tuple[tuple[tuple[float, float], ...], float]:
    """Find the largest likely phone-case face and return ordered image-space corners.

    This deliberately reports confidence instead of silently accepting a full-image
    fallback. The caller can show the four points for manual correction when the
    photo is angled or the background is visually complex.
    """
    source = ImageOps.exif_transpose(image).convert("L")
    detection = ImageOps.contain(source, (640, 640), Image.Resampling.BILINEAR)
    gray = np.asarray(detection)
    width, height = detection.size
    image_area = width * height
    edges = cv2.Canny(gray, 45, 135)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), dtype=np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for contour in contours:
        contour_area = cv2.contourArea(contour)
        if contour_area < image_area * 0.06:
            continue
        hull = cv2.convexHull(contour)
        perimeter = cv2.arcLength(hull, True)
        for tolerance in (0.015, 0.025, 0.035):
            approximation = cv2.approxPolyDP(hull, perimeter * tolerance, True)
            if len(approximation) != 4:
                continue
            points = _order_case_corners(approximation)
            area, aspect = _quad_geometry(points)
            fill = contour_area / max(area, 1)
            if 0.30 <= aspect <= 0.75 and 0.78 <= fill <= 1.18 and _case_quad_inside(points, width, height):
                candidates.append((area, points))
            break

    if candidates:
        _, points = max(candidates, key=lambda candidate: candidate[0])
        confidence = 0.85
    else:
        points = _suggest_case_corners(gray)
        if points is None:
            raise ValueError("未找到清晰的壳面边缘。")
        confidence = 0.45
    points *= np.array([source.width / width, source.height / height], dtype=np.float32)
    return tuple((float(x), float(y)) for x, y in points), confidence


def _case_quad_inside(points: np.ndarray, width: int, height: int) -> bool:
    return bool(np.all(points >= 1) and np.all(points < (width - 1, height - 1)))


def _suggest_case_corners(gray: np.ndarray) -> np.ndarray | None:
    """Use the dark interior as an editable starting point for interrupted rims."""
    height, width = gray.shape
    candidates = []
    for threshold in (75, 95, 115):
        dark = (gray < threshold).astype(np.uint8)
        dark = cv2.morphologyEx(dark, cv2.MORPH_CLOSE, np.ones((5, 5), dtype=np.uint8))
        contours, _ = cv2.findContours(dark, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            contour_area = cv2.contourArea(contour)
            if contour_area < width * height * 0.08:
                continue
            points = _order_case_corners(cv2.boxPoints(cv2.minAreaRect(contour)))
            area, aspect = _quad_geometry(points)
            if 0.32 <= aspect <= 0.72 and contour_area >= area * 0.56 and _case_quad_inside(points, width, height):
                candidates.append((contour_area, points))
    return max(candidates, key=lambda candidate: candidate[0])[1] if candidates else None


def validate_case_corners(corners, size: tuple[int, int]) -> np.ndarray:
    width, height = size
    points = np.asarray(corners, dtype=np.float64)
    if points.shape != (4, 2) or not np.isfinite(points).all() or np.any(points < 0) or np.any(points >= size):
        raise ValueError("四角必须位于照片范围内。")
    points = points.astype(np.float32)
    area, aspect = _quad_geometry(points)
    if not cv2.isContourConvex(points) or cv2.contourArea(points, oriented=True) <= 0 or area < max(64, width * height * 0.025) or not 0.25 <= aspect <= 1.6:
        raise ValueError("请按左上、右上、右下、左下顺序调整四角，形成完整壳面。")
    return points


def _inset_case_corners(corners: np.ndarray, fraction: float = 0.035) -> np.ndarray:
    center = corners.mean(axis=0)
    return center + (corners - center) * (1.0 - fraction)


def _camera_hole_repair_mask(image: np.ndarray) -> np.ndarray:
    """Find dark camera-hole components in the upper-left face area only."""
    height, width = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    dark = np.zeros((height, width), dtype=np.uint8)
    dark[: round(height * 0.24), : round(width * 0.42)] = (
        gray[: round(height * 0.24), : round(width * 0.42)] < 72
    ).astype(np.uint8) * 255
    dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((5, 5), dtype=np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(dark, connectivity=8)
    mask = np.zeros((height, width), dtype=np.uint8)
    for component in range(1, count):
        x, y, component_width, component_height, area = stats[component]
        if area < max(40, round(width * height * 0.00015)):
            continue
        if component_width > width * 0.22 or component_height > height * 0.12:
            continue
        if component_width < 7 or component_height < 7:
            continue
        mask[labels == component] = 255
    if np.any(mask):
        mask = cv2.dilate(mask, np.ones((11, 11), dtype=np.uint8), iterations=1)
    return mask


def _camera_module_repair_mask(image: np.ndarray) -> np.ndarray:
    height, width = image.shape[:2]
    roi = image[:round(height * 0.38), :round(width * 0.70)]
    gray = cv2.cvtColor(roi, cv2.COLOR_RGB2GRAY)
    neutral = np.ptp(roi, axis=2) < 85
    dark = ((gray < 80) & neutral).astype(np.uint8)
    optics, _ = cv2.findContours(dark, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    lens_centers = []
    for lens in optics:
        x, y, lens_width, lens_height = cv2.boundingRect(lens)
        area = cv2.contourArea(lens)
        perimeter = cv2.arcLength(lens, True)
        if width * 0.07 <= lens_width <= width * 0.27 and 0.65 <= lens_height / lens_width <= 1.4:
            if perimeter and 4 * np.pi * area / perimeter ** 2 >= 0.65:
                lens_centers.append((x + lens_width / 2, y + lens_height / 2))
    mask = np.zeros((height, width), dtype=np.uint8)
    if len(lens_centers) < 2:
        return mask

    bright = ((gray > 150) & neutral).astype(np.uint8)
    bright = cv2.morphologyEx(bright, cv2.MORPH_CLOSE, np.ones((5, 5), dtype=np.uint8))
    housings, _ = cv2.findContours(bright, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for housing in housings:
        x, y, housing_width, housing_height = cv2.boundingRect(housing)
        if x + housing_width >= roi.shape[1] - 1 or y + housing_height >= roi.shape[0] - 1:
            continue
        if x > width * 0.20 or y > height * 0.15 or not 0.65 <= housing_height / housing_width <= 1.35:
            continue
        inside = sum(cv2.pointPolygonTest(housing, center, False) >= 0 for center in lens_centers)
        if inside >= 2:
            cv2.drawContours(mask, [housing], -1, 255, cv2.FILLED)
    return cv2.dilate(mask, np.ones((7, 7), dtype=np.uint8))


def extract_phone_case_print(
    source: Image.Image,
    corners: tuple[tuple[float, float], ...] | list[list[float]] | np.ndarray,
    output_size: tuple[int, int] = (COMPOSITION_WIDTH, COMPOSITION_HEIGHT),
) -> Image.Image:
    """Perspective-correct a phone-case face into a full, opaque print canvas."""
    source = ImageOps.exif_transpose(source).convert("RGB")
    points = validate_case_corners(corners, source.size)
    points = _inset_case_corners(points)
    target = np.asarray(
        [[0, 0], [output_size[0] - 1, 0], [output_size[0] - 1, output_size[1] - 1], [0, output_size[1] - 1]],
        dtype=np.float32,
    )
    transform = cv2.getPerspectiveTransform(points, target)
    warped = cv2.warpPerspective(np.asarray(source), transform, output_size, flags=cv2.INTER_CUBIC)
    repair_width = min(output_size[0], 320)
    repair_size = (repair_width, round(output_size[1] * repair_width / output_size[0]))
    small = cv2.resize(warped, repair_size, interpolation=cv2.INTER_AREA)
    module = _camera_module_repair_mask(small)
    if np.any(module):
        repaired = cv2.inpaint(small, module, 6, cv2.INPAINT_TELEA)
        full_mask = cv2.resize(module, output_size, interpolation=cv2.INTER_NEAREST) > 0
        warped[full_mask] = cv2.resize(repaired, output_size, interpolation=cv2.INTER_LINEAR)[full_mask]
    else:
        repair_mask = _camera_hole_repair_mask(warped)
        if np.any(repair_mask):
            warped = cv2.inpaint(warped, repair_mask, 17, cv2.INPAINT_TELEA)
    return Image.fromarray(warped, "RGB").convert("RGBA")


def detect_case_surface(
    image: Image.Image,
    corners: tuple[tuple[float, float], ...] | list[list[float]] | np.ndarray | None = None,
) -> tuple[tuple[tuple[float, float], ...], float]:
    """Compatibility wrapper for the case-extraction task API."""
    if corners is None:
        return detect_phone_case_surface(image)
    points = validate_case_corners(corners, ImageOps.exif_transpose(image).size)
    return tuple((float(x), float(y)) for x, y in points), 1.0


def extract_case_print(
    image: Image.Image,
    corners: tuple[tuple[float, float], ...] | list[list[float]] | np.ndarray,
    target_size: tuple[int, int] = (COMPOSITION_WIDTH, COMPOSITION_HEIGHT),
) -> Image.Image:
    """Compatibility wrapper for the case-extraction task API."""
    return extract_phone_case_print(image, corners, target_size)


def mirror_extend_to_canvas(
    source: Image.Image,
    size: tuple[int, int],
    x_offset: int = 0,
    y_offset: int = 0,
) -> Image.Image:
    source = source.convert("RGBA")
    left = (size[0] - source.width) // 2 + x_offset
    top = (size[1] - source.height) // 2 + y_offset
    crop_left = max(0, -left)
    crop_top = max(0, -top)
    crop_right = min(source.width, size[0] - left)
    crop_bottom = min(source.height, size[1] - top)
    if crop_right <= crop_left or crop_bottom <= crop_top:
        return Image.new("RGBA", size, (0, 0, 0, 0))

    visible = source.crop((crop_left, crop_top, crop_right, crop_bottom))
    target_left = max(0, left)
    target_top = max(0, top)
    target_right = size[0] - target_left - visible.width
    target_bottom = size[1] - target_top - visible.height
    pixels = np.asarray(visible)
    border_mode = cv2.BORDER_REFLECT_101 if min(visible.size) > 1 else cv2.BORDER_REPLICATE
    extended = cv2.copyMakeBorder(
        pixels,
        target_top,
        target_bottom,
        target_left,
        target_right,
        border_mode,
    )
    return Image.fromarray(extended, "RGBA")


def _fallback_background_plate(source: Image.Image, size: tuple[int, int] | None = None) -> Image.Image:
    """Create a low-detail colour background when local segmentation is unavailable."""
    size = size or source.size
    if source.getchannel("A").getextrema()[1] < 250:
        return Image.new("RGBA", size, (0, 0, 0, 0))
    pixels = np.asarray(source.convert("RGB"), dtype=np.float32)
    height, width = pixels.shape[:2]
    strip_x = max(2, round(width * 0.08))
    strip_y = max(2, round(height * 0.05))
    top_left = np.median(pixels[:strip_y, :strip_x], axis=(0, 1))
    top_right = np.median(pixels[:strip_y, -strip_x:], axis=(0, 1))
    bottom_left = np.median(pixels[-strip_y:, :strip_x], axis=(0, 1))
    bottom_right = np.median(pixels[-strip_y:, -strip_x:], axis=(0, 1))
    vertical = np.linspace(0, 1, height, dtype=np.float32)[:, None, None]
    left = top_left[None, :] * (1.0 - vertical[:, 0]) + bottom_left[None, :] * vertical[:, 0]
    right = top_right[None, :] * (1.0 - vertical[:, 0]) + bottom_right[None, :] * vertical[:, 0]
    across = np.linspace(0, 1, width, dtype=np.float32)[None, :, None]
    gradient = left[:, None, :] * (1.0 - across) + right[:, None, :] * across
    sigma = max(2.0, min(size) * 0.02)
    gradient = cv2.GaussianBlur(gradient, (0, 0), sigmaX=sigma, sigmaY=sigma)
    return Image.fromarray(np.clip(gradient, 0, 255).astype(np.uint8), "RGB").resize(
        size, Image.Resampling.BICUBIC
    ).convert("RGBA")


def _edge_feather(size: tuple[int, int], width: int = 64) -> Image.Image:
    feather = min(width, max(1, min(size) // 3))
    x = np.minimum(np.arange(size[0]) + 1, np.arange(size[0], 0, -1))
    y = np.minimum(np.arange(size[1]) + 1, np.arange(size[1], 0, -1))
    ramp_x = np.clip(x / feather, 0, 1)
    ramp_y = np.clip(y / feather, 0, 1)
    alpha = np.minimum(ramp_y[:, None], ramp_x[None, :])
    return Image.fromarray(np.round(alpha * 255).astype(np.uint8), "L")


def segment_customer_subject(image: Image.Image) -> tuple[Image.Image, tuple[int, int, int, int], float]:
    global _SUBJECT_SEGMENTER
    source = ImageOps.exif_transpose(image).convert("RGBA")
    source_alpha = source.getchannel("A")
    alpha_min, alpha_max = source_alpha.getextrema()
    if alpha_min < 250 and alpha_max > 0:
        subject_mask = source_alpha
    else:
        try:
            from rembg import new_session, remove
        except ImportError as exc:
            raise RuntimeError("客户来图主体分割组件未安装，请安装 requirements-web.txt 中的 rembg 依赖。") from exc
        with _SUBJECT_SEGMENTER_LOCK:
            if _SUBJECT_SEGMENTER is None:
                _SUBJECT_SEGMENTER = new_session("u2net")
            session = _SUBJECT_SEGMENTER
            mask_result = remove(source, session=session, only_mask=True)
        if isinstance(mask_result, Image.Image):
            subject_mask = mask_result.convert("L")
        else:
            subject_mask = Image.open(io.BytesIO(mask_result)).convert("L")
        if subject_mask.size != source.size:
            subject_mask = subject_mask.resize(source.size, Image.Resampling.BILINEAR)

    mask_pixels = np.asarray(subject_mask.convert("L"))
    binary = (mask_pixels >= 64).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
    minimum_component = max(16, round(source.width * source.height * 0.00015))
    kept = np.zeros_like(binary)
    for component in range(1, count):
        if stats[component, cv2.CC_STAT_AREA] >= minimum_component:
            kept[labels == component] = 1
    ys, xs = np.where(kept > 0)
    if not len(xs):
        raise ValueError("无法从客户图片中识别主体，请更换主体清晰、背景对比明显的图片。")
    coverage = float(np.count_nonzero(kept)) / float(source.width * source.height)
    if coverage < 0.001 or coverage > 0.92:
        raise ValueError("主体分割置信范围异常，未生成可交付作品。请更换主体与背景区分更清楚的图片。")
    bounds = (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)
    mask = Image.fromarray((kept * 255).astype(np.uint8), "L")
    return mask, bounds, coverage


@lru_cache(maxsize=4)
def _cached_artwork_subject_mask(path: str, modified_ns: int, file_size: int) -> bytes:
    """Avoid re-running the local segmenter for each of the eight scene renders."""
    del modified_ns, file_size
    with Image.open(path) as source:
        mask, _, _ = segment_customer_subject(source)
    return mask.tobytes()


def _artwork_subject_mask(source: Image.Image, artwork: Artwork) -> Image.Image | None:
    path = Path(artwork.image_path)
    try:
        if not path.is_file():
            return segment_customer_subject(source)[0]
        stat = path.stat()
        return Image.frombytes(
            "L",
            source.size,
            _cached_artwork_subject_mask(str(path.resolve()), stat.st_mtime_ns, stat.st_size),
        )
    except Exception:
        logging.getLogger(__name__).debug("Artwork segmentation failed; using low-detail background fill.", exc_info=True)
        return None


@lru_cache(maxsize=4)
def _cached_artwork_background(path: str, modified_ns: int, file_size: int) -> bytes:
    stat = Path(path).stat()
    if stat.st_mtime_ns != modified_ns or stat.st_size != file_size:
        raise OSError("Artwork changed while building a cached background.")
    with Image.open(path) as opened:
        source = ImageOps.exif_transpose(opened).convert("RGBA")
    mask_data = _cached_artwork_subject_mask(path, modified_ns, file_size)
    mask = Image.frombytes("L", source.size, mask_data) if mask_data else None
    background = _make_background_plate(source, mask)
    buffer = io.BytesIO()
    background.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _artwork_background(source: Image.Image, artwork: Artwork, subject_mask: Image.Image | None) -> Image.Image:
    if subject_mask is None:
        return _make_background_plate(source, None)
    path = Path(artwork.image_path)
    try:
        if not path.is_file():
            raise OSError("Artwork image is not saved to a regular file.")
        stat = path.stat()
        result = _cached_artwork_background(
            str(path.resolve()), stat.st_mtime_ns, stat.st_size
        )
        with Image.open(io.BytesIO(result)) as cached:
            return cached.convert("RGBA")
    except (OSError, ValueError, RuntimeError):
        return _make_background_plate(source, subject_mask)


def _make_background_plate(
    source: Image.Image,
    subject_mask: Image.Image | None,
) -> Image.Image:
    """Return a source-sized background plate with recognized subjects removed."""
    source = ImageOps.exif_transpose(source).convert("RGBA")
    alpha_min, alpha_max = source.getchannel("A").getextrema()
    if alpha_min < 250:
        # Transparent artwork has no scenery to extend. Keep its empty areas transparent.
        return Image.new("RGBA", source.size, (0, 0, 0, 0))
    if subject_mask is None:
        # Segmentation unavailable. Use a low-frequency gradient instead of reflecting
        # the original image, which could duplicate a person, vehicle, or animal.
        return _fallback_background_plate(source)
    else:
        if subject_mask.size != source.size:
            subject_mask = subject_mask.resize(source.size, Image.Resampling.BILINEAR)
        subject = np.asarray(subject_mask.convert("L")) >= 64
        if not np.any(subject):
            return _fallback_background_plate(source)
        dilation = max(11, round(min(source.size) * 0.004))
        if dilation % 2 == 0:
            dilation += 1
        cleanup = cv2.dilate(subject.astype(np.uint8), np.ones((dilation, dilation), dtype=np.uint8))
        try:
            pixels = np.asarray(source.convert("RGB"))
            clean = cv2.inpaint(pixels, cleanup, 15, cv2.INPAINT_TELEA)
            return Image.fromarray(clean, "RGB").convert("RGBA")
        except cv2.error:
            return _fallback_background_plate(source)


def _extend_background_only(background: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Extend only the cleaned background, then soften its outer seams."""
    extended = mirror_extend_to_canvas(background, size)
    left = (size[0] - background.width) // 2
    top = (size[1] - background.height) // 2
    xs = np.arange(size[0], dtype=np.float32)
    ys = np.arange(size[1], dtype=np.float32)
    right = left + background.width - 1
    bottom = top + background.height - 1
    distance_x = np.maximum(np.maximum(left - xs, xs - right), 0)
    distance_y = np.maximum(np.maximum(top - ys, ys - bottom), 0)
    pixels = np.asarray(extended).copy()
    if pixels[:, :, 3].max() == 0:
        return extended
    softened = cv2.GaussianBlur(pixels[:, :, :3], (0, 0), 12)
    for y_start in range(0, size[1], 128):
        y_end = min(y_start + 128, size[1])
        distance = np.maximum(distance_y[y_start:y_end, None], distance_x[None, :])
        blend = (0.8 * np.clip(distance / 72.0, 0, 1))[:, :, None]
        original_block = pixels[y_start:y_end, :, :3].astype(np.float32)
        smooth_block = softened[y_start:y_end].astype(np.float32)
        pixels[y_start:y_end, :, :3] = np.round(
            original_block * (1.0 - blend) + smooth_block * blend
        ).astype(np.uint8)
    return Image.fromarray(pixels, "RGBA")


def compose_customer_subject(
    source: Image.Image,
    subject_mask: Image.Image,
    subject_bounds: tuple[int, int, int, int],
) -> tuple[Image.Image, Image.Image]:
    source = ImageOps.exif_transpose(source).convert("RGBA")
    if source.getchannel("A").getextrema()[0] < 250:
        opaque_backplate = Image.new("RGBA", source.size, (245, 245, 245, 255))
        opaque_backplate.alpha_composite(source)
        source = opaque_backplate
    work_size = (COMPOSITION_WIDTH, COMPOSITION_HEIGHT)
    background = fit_without_cropping(source, work_size)

    background_pixels = np.asarray(background.convert("RGB"))
    source_mask = subject_mask.convert("L")
    fitted_mask = ImageOps.contain(source_mask, work_size, method=Image.Resampling.NEAREST)
    left = (COMPOSITION_WIDTH - fitted_mask.width) // 2
    top = (COMPOSITION_HEIGHT - fitted_mask.height) // 2
    old_mask = np.zeros((COMPOSITION_HEIGHT, COMPOSITION_WIDTH), dtype=np.uint8)
    old_mask[top:top + fitted_mask.height, left:left + fitted_mask.width] = np.asarray(fitted_mask)
    inpaint_mask = cv2.dilate(old_mask, np.ones((19, 19), dtype=np.uint8))
    clean_background = cv2.inpaint(background_pixels, inpaint_mask, 12, cv2.INPAINT_TELEA)
    background = Image.fromarray(clean_background, "RGB").convert("RGBA")

    left_bound, top_bound, right_bound, bottom_bound = subject_bounds
    subject = source.crop((left_bound, top_bound, right_bound, bottom_bound))
    mask_crop = subject_mask.crop(subject_bounds).convert("L")
    subject.putalpha(mask_crop)

    with Image.open(SUBJECT_SAFE_AREA_MASK) as safe_image:
        safe_mask = np.asarray(
            safe_image.convert("L").resize(work_size, Image.Resampling.NEAREST)
        ) > 0
    safe_y, safe_x = np.where(safe_mask)
    safe_left, safe_right = int(safe_x.min()), int(safe_x.max()) + 1
    safe_top, safe_bottom = int(safe_y.min()), int(safe_y.max()) + 1
    max_width = min(
        safe_right - safe_left,
        round(COMPOSITION_WIDTH * 0.66),
    )
    max_height = min(
        safe_bottom - safe_top,
        round(COMPOSITION_HEIGHT * 0.33),
    )
    fit_scale = min(
        max_width / subject.width,
        max_height / subject.height,
    )
    scaled_size = (max(1, round(subject.width * fit_scale)), max(1, round(subject.height * fit_scale)))
    subject = subject.resize(scaled_size, Image.Resampling.LANCZOS)

    subject_alpha = np.asarray(subject.getchannel("A"))
    subject_binary = (subject_alpha >= 64).astype(np.uint8)
    target_center_x = COMPOSITION_WIDTH // 2
    target_center_y = round(COMPOSITION_HEIGHT * 0.675)
    subject_left = target_center_x - subject.width // 2
    subject_top = target_center_y - subject.height // 2
    for _ in range(40):
        if subject_left < 0 or subject_top < 0 or subject_left + subject.width > COMPOSITION_WIDTH or subject_top + subject.height > COMPOSITION_HEIGHT:
            fit_scale *= 0.96
        else:
            placed = np.zeros_like(safe_mask)
            placed[
                subject_top:subject_top + subject.height,
                subject_left:subject_left + subject.width,
            ] = subject_binary
            if not np.any((placed > 0) & ~safe_mask):
                break
            fit_scale *= 0.96
        scaled_size = (max(1, round(subject.width * 0.96)), max(1, round(subject.height * 0.96)))
        subject = subject.resize(scaled_size, Image.Resampling.LANCZOS)
        subject_binary = (np.asarray(subject.getchannel("A")) >= 64).astype(np.uint8)
        subject_left = target_center_x - subject.width // 2
        subject_top = target_center_y - subject.height // 2
    else:
        raise ValueError("主体无法完整放入黄色安全区域，未继续修整。")

    background.alpha_composite(subject, (subject_left, subject_top))
    keep_mask = Image.new("L", work_size, 0)
    keep_mask.paste(subject.getchannel("A"), (subject_left, subject_top))
    keep_mask = keep_mask.filter(ImageFilter.MaxFilter(15))
    return background, keep_mask


def prepare_reference_subject(
    source: Image.Image,
    subject_mask: Image.Image,
    subject_bounds: tuple[int, int, int, int],
    target_size: tuple[int, int],
) -> Image.Image:
    """Create a transparent, safe-area placement of the original reference subject."""
    source = ImageOps.exif_transpose(source).convert("RGBA")
    subject_alpha = ImageChops.multiply(subject_mask.convert("L"), source.getchannel("A"))
    subject = source.crop(subject_bounds)
    subject.putalpha(subject_alpha.crop(subject_bounds))

    with Image.open(SUBJECT_SAFE_AREA_MASK) as safe_image:
        safe_pixels = np.asarray(
            safe_image.convert("L").resize(target_size, Image.Resampling.NEAREST)
        ) > 0
    safe_y, safe_x = np.where(safe_pixels)
    if not len(safe_x):
        raise ValueError("找不到可用的主体安全区域，无法安放参考图主体。")

    target_width, target_height = target_size
    safe_left, safe_right = int(safe_x.min()), int(safe_x.max()) + 1
    safe_top, safe_bottom = int(safe_y.min()), int(safe_y.max()) + 1
    max_width = min(safe_right - safe_left, round(target_width * 0.60))
    max_height = min(safe_bottom - safe_top, round(target_height * 0.31))
    scale = min(max_width / subject.width, max_height / subject.height)
    scaled_size = (max(1, round(subject.width * scale)), max(1, round(subject.height * scale)))
    subject = subject.resize(scaled_size, Image.Resampling.LANCZOS)

    subject_bottom = min(round(target_height * 0.90), safe_bottom)
    subject_left = round((safe_left + safe_right - subject.width) / 2)
    subject_top = subject_bottom - subject.height
    for _ in range(80):
        alpha = np.asarray(subject.getchannel("A")) > 0
        right = subject_left + subject.width
        bottom = subject_top + subject.height
        fits_canvas = (
            subject_left >= 0 and subject_top >= 0
            and right <= target_width and bottom <= target_height
        )
        fits_safe_area = False
        if fits_canvas:
            placed = np.zeros_like(safe_pixels)
            placed[subject_top:bottom, subject_left:right] = alpha
            fits_safe_area = not np.any(placed & ~safe_pixels)
        if fits_safe_area:
            overlay = Image.new("RGBA", target_size, (0, 0, 0, 0))
            overlay.alpha_composite(subject, (subject_left, subject_top))
            return overlay

        scaled_size = (max(1, round(subject.width * 0.96)), max(1, round(subject.height * 0.96)))
        subject = subject.resize(scaled_size, Image.Resampling.LANCZOS)
        subject_left = round((safe_left + safe_right - subject.width) / 2)
        subject_top = subject_bottom - subject.height

    raise ValueError("参考图主体无法完整放入打印安全区域。")


def composite_reference_subject(background: Image.Image, subject_overlay: Image.Image) -> Image.Image:
    """Place the preserved source subject over a full-canvas generated background."""
    background = fit_without_cropping(background, subject_overlay.size).convert("RGB").convert("RGBA")
    background.alpha_composite(subject_overlay)
    return background


def validate_customer_image(
    image: Image.Image,
    safe_mask_path: Path = SUBJECT_SAFE_AREA_MASK,
    outside_tolerance: float = 0.003,
) -> tuple[bool, dict[str, Any], Image.Image]:
    image = fit_without_cropping(
        ImageOps.exif_transpose(image).convert("RGBA"),
        (COMPOSITION_WIDTH, COMPOSITION_HEIGHT),
    )
    subject_mask, bounds, confidence = segment_customer_subject(image)
    subject = np.asarray(subject_mask) > 127
    with Image.open(safe_mask_path) as safe_image:
        safe = np.asarray(
            safe_image.convert("L").resize((COMPOSITION_WIDTH, COMPOSITION_HEIGHT), Image.Resampling.NEAREST)
        ) > 0
    total = int(np.count_nonzero(subject))
    outside = int(np.count_nonzero(subject & ~safe))
    outside_ratio = outside / max(total, 1)
    left, top, right, bottom = bounds
    within_size_cap = (
        right - left <= round(COMPOSITION_WIDTH * 0.70)
        and bottom - top <= round(COMPOSITION_HEIGHT * 0.35)
    )
    result = {
        "subject_bounds": [left, top, right, bottom],
        "subject_coverage": confidence,
        "outside_safe_ratio": outside_ratio,
        "within_size_cap": within_size_cap,
    }
    return outside_ratio <= outside_tolerance and within_size_cap, result, subject_mask


def customer_subject_is_safe(
    image: Image.Image,
    safe_mask_path: Path = SUBJECT_SAFE_AREA_MASK,
    outside_tolerance: float = 0.003,
) -> tuple[bool, dict[str, Any]]:
    passed, details, _ = validate_customer_image(image, safe_mask_path, outside_tolerance)
    return passed, details


def _can_fit_directly(size: tuple[int, int]) -> bool:
    if min(size) <= 0:
        return False
    aspect = size[0] / size[1]
    return all(
        abs(aspect / target_aspect - 1) <= DIRECT_ASPECT_TOLERANCE
        for target_aspect in (PRINT_WIDTH / PRINT_HEIGHT, MOCKUP_WIDTH / MOCKUP_HEIGHT)
    )


def check_direct_artwork_format(image: Image.Image) -> dict[str, Any]:
    """Verify the image can be resized to both direct output canvases."""
    source = ImageOps.exif_transpose(image).convert("RGBA")
    result = {"source_size": list(source.size)}
    if not _can_fit_directly(source.size):
        return {
            **result,
            "status": "incompatible",
            "message": f"原图为 {source.width} × {source.height} px，比例不适合整幅直出。请选择支持接近 1:2 的模型。",
        }
    if source.getchannel("A").getextrema()[0] < 255:
        return {**result, "status": "incompatible", "message": "原图有透明区域。请生成背景铺满四边的作品。"}
    return {**result, "status": "manual"}


def resolve_direct_artwork_review(artwork: Artwork) -> dict[str, Any]:
    review = artwork.composition_check
    status = review.get("status")
    if status in {"manual", "incompatible"}:
        return review
    if status in {"passed", "out_of_bounds", "unverified"}:
        # Older direct artworks reached subject detection only after both format checks passed.
        manual_review = {"status": "manual"}
        if "source_size" in review:
            manual_review["source_size"] = review["source_size"]
        return manual_review
    try:
        with Image.open(artwork.image_path) as source:
            return check_direct_artwork_format(source)
    except (OSError, ValueError):
        return {"status": "incompatible", "message": "原图无法读取，请重新生成。"}


def build_template_overlay(*, direct: bool = False) -> Image.Image:
    if not TEMPLATE_REFERENCE.is_file():
        raise FileNotFoundError(f"厂家参考线文件不存在：{TEMPLATE_REFERENCE.name}")
    if not PRINTABLE_AREA_MASK.is_file() or not SUBJECT_SAFE_AREA_MASK.is_file():
        raise FileNotFoundError("厂家打印区参考遮罩文件缺失。")

    with Image.open(TEMPLATE_REFERENCE) as source:
        pixels = np.asarray(source.convert("RGBA")).copy()
    darkness = 255 - pixels[:, :, :3].min(axis=2)
    line_alpha = np.where(darkness > 18, np.minimum(230, darkness.astype(np.uint16) * 2), 0).astype(np.uint8)
    line_art = Image.fromarray(pixels, "RGBA")
    line_art.putalpha(Image.fromarray(line_alpha, "L"))
    overlay = Image.new("RGBA", (PRINT_WIDTH, PRINT_HEIGHT), (0, 0, 0, 0))

    with Image.open(PRINTABLE_AREA_MASK) as source_mask:
        print_mask = source_mask.convert("L").resize((PRINT_WIDTH, PRINT_HEIGHT), Image.Resampling.NEAREST)
    tint = Image.new("RGBA", (PRINT_WIDTH, PRINT_HEIGHT), (246, 0, 255, 34))
    tint.putalpha(print_mask.point(lambda value: round(value * 34 / 255)))
    overlay.alpha_composite(tint)
    overlay.alpha_composite(line_art)

    with Image.open(SUBJECT_SAFE_AREA_MASK) as source_mask:
        safe_mask = source_mask.convert("L").resize((PRINT_WIDTH, PRINT_HEIGHT), Image.Resampling.NEAREST)
    safe_pixels = np.asarray(safe_mask)
    contours, _ = cv2.findContours((safe_pixels > 0).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    draw = ImageDraw.Draw(overlay)
    for contour in contours:
        points = [tuple(map(int, point)) for point in contour.reshape(-1, 2)]
        if len(points) > 2:
            draw.line(points + [points[0]], fill=(255, 190, 0, 230), width=3)

    dash_width = 34
    gap_width = 20
    for fraction in (DIRECT_CAMERA_FRACTION, DIRECT_SUBJECT_BOTTOM) if direct else (0.35,):
        y = round(PRINT_HEIGHT * fraction)
        if direct:
            bounds = print_mask.crop((0, y, PRINT_WIDTH, y + 1)).getbbox()
            if bounds is None:
                continue
            left, _, right, _ = bounds
        else:
            left, right = 0, PRINT_WIDTH
        for x in range(left, right, dash_width + gap_width):
            draw.line((x, y, min(x + dash_width, right - 1), y), fill=(255, 190, 0, 230), width=3)
    return overlay


def ensure_scenes() -> list[Path]:
    paths = [SCENE_DIR / f"scene_{index:02d}.png" for index in range(1, 9)]
    if all(path.exists() for path in paths):
        return paths
    if not ASSET_PSD.exists():
        return []
    document = PSDImage.open(ASSET_PSD)
    merged = document.composite()
    if merged is None or merged.width < 1 or merged.height < 8:
        raise ValueError("PSD 没有可读取的合并画面")
    if merged.height % 8 != 0:
        raise ValueError(f"PSD 高度 {merged.height}px 不能均分为 8 个场景")
    scene_height = merged.height // 8
    for index, path in enumerate(paths):
        if path.exists():
            continue
        scene = merged.crop((0, index * scene_height, merged.width, (index + 1) * scene_height))
        scene.save(path, format="PNG")
    return paths


def fit_print_canvas(source: Image.Image, artwork: Artwork) -> Image.Image:
    canvas_size = (PRINT_WIDTH, PRINT_HEIGHT)
    if artwork.render_mode == "direct":
        return _fit_direct_canvas(source, canvas_size)
    if not artwork.visible:
        return Image.new("RGBA", canvas_size, (0, 0, 0, 0))
    source = ImageOps.exif_transpose(source).convert("RGBA")
    subject_mask = _artwork_subject_mask(source, artwork)
    effective_scale = artwork.scale / 100 * ARTWORK_AUTOFIT_SCALE
    width = max(1, round(PRINT_WIDTH * effective_scale))
    height = max(1, round(PRINT_HEIGHT * effective_scale))
    background_art = _artwork_background(source, artwork, subject_mask)
    background_layer = fit_without_cropping(background_art, (width, height))
    # Scale the cleaned background with the source artwork, then extend only that
    # background beyond the protected 80% image region.
    canvas = _extend_background_only(background_layer, canvas_size)
    if artwork.placement == "满版":
        fitted = ImageOps.contain(source, (width, height), method=Image.Resampling.LANCZOS)
    else:
        fitted = source.copy()
        fitted.thumbnail((width, height), Image.Resampling.LANCZOS)
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    layer_x = (width - fitted.width) // 2
    layer_y = (height - fitted.height) // 2
    layer.alpha_composite(fitted, (layer_x, layer_y))

    alpha = _edge_feather((width, height))
    if subject_mask is not None:
        if artwork.placement == "满版":
            fitted_subject = ImageOps.contain(subject_mask, (width, height), method=Image.Resampling.NEAREST)
        else:
            fitted_subject = subject_mask.copy()
            fitted_subject.thumbnail((width, height), Image.Resampling.NEAREST)
        subject_canvas = Image.new("L", (width, height), 0)
        subject_canvas.paste(fitted_subject, (layer_x, layer_y))
        alpha = Image.fromarray(
            np.maximum(np.asarray(alpha), np.asarray(subject_canvas)),
            "L",
        )
    layer.putalpha(ImageChops.multiply(layer.getchannel("A"), alpha))

    if artwork.rotation:
        layer = layer.rotate(-artwork.rotation, resample=Image.Resampling.BICUBIC, expand=True)
    left = (PRINT_WIDTH - layer.width) // 2 + artwork.x_offset
    top = (PRINT_HEIGHT - layer.height) // 2 + artwork.y_offset
    crop_left = max(0, -left)
    crop_top = max(0, -top)
    crop_right = min(layer.width, PRINT_WIDTH - left)
    crop_bottom = min(layer.height, PRINT_HEIGHT - top)
    if crop_right > crop_left and crop_bottom > crop_top:
        visible_layer = layer.crop((crop_left, crop_top, crop_right, crop_bottom))
        canvas.alpha_composite(visible_layer, (max(0, left), max(0, top)))
    if artwork.opacity < 100:
        canvas.putalpha(canvas.getchannel("A").point(lambda value: round(value * artwork.opacity / 100)))
    return canvas


def load_calibrations() -> list[dict[str, Any]]:
    if not ASSET_PSD.exists():
        raise ValueError(f"缺少原始 PSD 模板：{ASSET_PSD.name}")
    return _load_calibrations_cached(ASSET_PSD.stat().st_mtime_ns)


def _save_layer_rgba(layer, group, output_path: Path, source_mtime_ns: int) -> None:
    if output_path.exists() and output_path.stat().st_mtime_ns >= source_mtime_ns:
        return
    layer_image = layer.topil()
    if layer_image is None:
        raise ValueError(f"无法读取 PSD 图层 {layer.name}")
    left, top, _, _ = layer.bbox
    group_left, group_top, _, _ = group.bbox
    local_left = left - group_left
    local_top = top - group_top
    canvas_width = group.bbox[2] - group_left
    canvas_height = group.bbox[3] - group_top
    if local_left < 0 or local_top < 0 or local_left + layer_image.width > canvas_width or local_top + layer_image.height > canvas_height:
        raise ValueError(f"PSD 图层 {layer.name} 超出场景画布")
    image = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
    image.alpha_composite(layer_image.convert("RGBA"), (local_left, local_top))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_suffix(output_path.suffix + ".tmp")
    image.save(temporary, format="PNG")
    temporary.replace(output_path)


@lru_cache(maxsize=2)
def _load_calibrations_cached(source_mtime_ns: int) -> list[dict[str, Any]]:
    config = load_json(APP_ROOT / "assets" / "scene_calibration.json", {})
    scene_config = {int(item["index"]): item for item in config.get("scenes", []) if "index" in item}
    if len(scene_config) != 8:
        raise ValueError("场景标定配置必须包含 8 个场景")

    document = PSDImage.open(ASSET_PSD)
    groups = {int(layer.name): layer for layer in document if layer.is_group() and layer.name.isdigit()}
    if set(groups) != set(range(1, 9)):
        raise ValueError("原始 PSD 必须包含编号 1 至 8 的场景组")

    results = []
    for index in range(1, 9):
        group = groups[index]
        options = scene_config[index]
        smart_objects = [layer for layer in group if getattr(layer, "kind", None) == "smartobject"]
        if len(smart_objects) != 1:
            raise ValueError(f"场景 {index:02d} 应包含一个智能对象，实际找到 {len(smart_objects)} 个")
        smart_object = smart_objects[0]
        transform_box = smart_object.smart_object.transform_box
        if len(transform_box) != 8:
            raise ValueError(f"场景 {index:02d} 的智能对象没有有效透视变形")
        group_left, group_top, _, _ = group.bbox
        quad = [
            [float(transform_box[offset] - group_left), float(transform_box[offset + 1] - group_top)]
            for offset in (0, 2, 4, 6)
        ]
        mask_index = int(options.get("print_mask_layer_index", -1))
        if mask_index < 0 or mask_index >= len(group):
            raise ValueError(f"场景 {index:02d} 的 PSD 壳面遮罩图层编号无效")
        mask_layer = group[mask_index]
        if getattr(mask_layer, "kind", None) != "pixel":
            raise ValueError(f"场景 {index:02d} 的指定壳面遮罩不是像素图层")
        mask_path = SCENE_DIR / f"face_mask_{index:02d}.png"
        if not mask_path.exists() or mask_path.stat().st_mtime_ns < source_mtime_ns:
            layer_image = mask_layer.topil()
            if layer_image is None:
                raise ValueError(f"场景 {index:02d} 的 PSD 壳面遮罩图层无法读取")
            left, top, _, _ = mask_layer.bbox
            local_left = left - group_left
            local_top = top - group_top
            canvas_width = group.bbox[2] - group_left
            canvas_height = group.bbox[3] - group_top
            if local_left < 0 or local_top < 0 or local_left + layer_image.width > canvas_width or local_top + layer_image.height > canvas_height:
                raise ValueError(f"场景 {index:02d} 的壳面遮罩超出场景画布")
            mask = Image.new("L", (canvas_width, canvas_height), 0)
            mask.paste(layer_image.convert("RGBA").getchannel("A"), (local_left, local_top))
            mask_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = mask_path.with_suffix(mask_path.suffix + ".tmp")
            mask.save(temporary, format="PNG")
            temporary.replace(mask_path)

        foreground_layers = []
        for layer_index in options.get("foreground_layer_indices", []):
            layer_index = int(layer_index)
            if layer_index < 0 or layer_index >= len(group):
                raise ValueError(f"场景 {index:02d} 的前景图层编号无效：{layer_index}")
            foreground_layer = group[layer_index]
            if getattr(foreground_layer, "kind", None) != "pixel" or not foreground_layer.visible:
                raise ValueError(f"场景 {index:02d} 的前景图层 {layer_index} 不是可见像素图层")
            foreground_path = SCENE_DIR / f"foreground_{index:02d}_{layer_index:02d}.png"
            _save_layer_rgba(foreground_layer, group, foreground_path, source_mtime_ns)
            blend_name = getattr(foreground_layer.blend_mode, "name", "NORMAL").lower()
            foreground_layers.append({
                "layer_index": layer_index,
                "path": foreground_path.relative_to(APP_ROOT).as_posix(),
                "opacity": int(foreground_layer.opacity),
                "blend_mode": "multiply" if "multiply" in blend_name else "normal",
            })

        results.append({
            "index": index,
            "name": options.get("name", SCENE_NAMES[index - 1]),
            "smart_object_layer_index": next(
                layer_index for layer_index, layer in enumerate(group) if layer is smart_object
            ),
            "smart_object_source_size": [MOCKUP_WIDTH, MOCKUP_HEIGHT],
            "quad": quad,
            "print_mask": mask_path.relative_to(APP_ROOT).as_posix(),
            "foreground_layers": foreground_layers,
        })
    return results


def _fit_direct_canvas(source: Image.Image, size: tuple[int, int]) -> Image.Image:
    source = ImageOps.exif_transpose(source).convert("RGBA")
    if not _can_fit_directly(source.size):
        raise ValueError("原图比例不适合整幅直出。")
    return source.resize(size, Image.Resampling.LANCZOS)


def fit_mockup_canvas(source: Image.Image, *, direct: bool = False) -> Image.Image:
    size = (MOCKUP_WIDTH, MOCKUP_HEIGHT)
    if direct:
        return _fit_direct_canvas(source, size)
    return fit_without_cropping(source, size)


@dataclass(frozen=True)
class _SceneForeground:
    pixels: np.ndarray
    region: tuple[slice, slice]
    opacity: float
    multiply: bool


@dataclass(frozen=True)
class _SceneAssets:
    base: np.ndarray
    mask: np.ndarray
    illumination: np.ndarray
    transform: np.ndarray
    foregrounds: tuple[_SceneForeground, ...]

    @property
    def nbytes(self) -> int:
        return (
            self.base.nbytes + self.mask.nbytes + self.illumination.nbytes + self.transform.nbytes
            + sum(layer.pixels.nbytes for layer in self.foregrounds)
        )


_SCENE_ASSET_CACHE_LIMIT = 64 * 1024 * 1024
_SCENE_ASSET_CACHE: OrderedDict[tuple, _SceneAssets] = OrderedDict()
_SCENE_ASSET_CACHE_LOCK = threading.Lock()
_scene_asset_cache_bytes = 0


def _scene_file_stamp(path: Path, error: str) -> tuple[Path, int, int, int, int, int]:
    try:
        stat = path.stat()
    except OSError as exc:
        raise ValueError(error) from exc
    return path, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def _read_scene_image(path: Path, mode: str, error: str) -> Image.Image:
    try:
        with Image.open(path) as source:
            return source.convert(mode)
    except OSError as exc:
        raise ValueError(error) from exc


def _load_scene_assets(base_path: Path, calibration: dict[str, Any]) -> _SceneAssets:
    scene_index = calibration.get("index", "?")
    mask_path = APP_ROOT / calibration["print_mask"]
    base = np.asarray(_read_scene_image(base_path, "RGB", f"无法读取场景底图：{base_path.name}"))
    height, width = base.shape[:2]
    mask = np.asarray(_read_scene_image(mask_path, "L", f"场景 {scene_index:02} 的 PSD 壳面遮罩无法读取"))
    if mask.shape != (height, width):
        raise ValueError(f"场景 {scene_index:02} 的 PSD 壳面遮罩尺寸不匹配")

    target = np.asarray(
        [[0, 0], [MOCKUP_WIDTH - 1, 0], [MOCKUP_WIDTH - 1, MOCKUP_HEIGHT - 1], [0, MOCKUP_HEIGHT - 1]],
        dtype=np.float32,
    )
    quad = np.asarray(calibration["quad"], dtype=np.float32)
    transform = cv2.getPerspectiveTransform(target, quad)
    gray = cv2.cvtColor(base, cv2.COLOR_RGB2GRAY)
    illumination = cv2.GaussianBlur(gray, (0, 0), 22)
    transform.setflags(write=False)
    illumination.setflags(write=False)

    foregrounds = []
    for foreground in calibration.get("foreground_layers", []):
        image = _read_scene_image(
            APP_ROOT / foreground["path"], "RGBA",
            f"场景 {scene_index:02} 的 PSD 前景图层无法读取：{foreground.get('layer_index')}",
        )
        if image.size != (width, height):
            raise ValueError(f"场景 {scene_index:02} 的 PSD 前景图层尺寸不匹配：{foreground.get('layer_index')}")
        bounds = image.getchannel("A").getbbox()
        if bounds is None:
            continue
        left, top, right, bottom = bounds
        foregrounds.append(_SceneForeground(
            pixels=np.asarray(image.crop(bounds)),
            region=(slice(top, bottom), slice(left, right)),
            opacity=float(foreground.get("opacity", 255)) / 255.0,
            multiply=foreground.get("blend_mode") == "multiply",
        ))
    return _SceneAssets(base, mask, illumination, transform, tuple(foregrounds))


def _scene_assets(base_path: Path, calibration: dict[str, Any]) -> _SceneAssets:
    global _scene_asset_cache_bytes
    scene_index = calibration.get("index", "?")
    mask_path = calibration.get("print_mask")
    if not mask_path:
        raise ValueError(f"场景 {scene_index:02} 缺少 PSD 壳面遮罩")
    key = (
        _scene_file_stamp(base_path, f"无法读取场景底图：{base_path.name}"),
        _scene_file_stamp(APP_ROOT / mask_path, f"场景 {scene_index:02} 的 PSD 壳面遮罩无法读取"),
        tuple(tuple(point) for point in calibration["quad"]),
        tuple(
            (
                _scene_file_stamp(
                    APP_ROOT / layer["path"],
                    f"场景 {scene_index:02} 的 PSD 前景图层无法读取：{layer.get('layer_index')}",
                ),
                layer.get("opacity", 255),
                layer.get("blend_mode"),
            )
            for layer in calibration.get("foreground_layers", [])
        ),
    )
    with _SCENE_ASSET_CACHE_LOCK:
        cached = _SCENE_ASSET_CACHE.get(key)
        if cached is not None:
            _SCENE_ASSET_CACHE.move_to_end(key)
            return cached
        assets = _load_scene_assets(base_path, calibration)
        size = assets.nbytes
        if size <= _SCENE_ASSET_CACHE_LIMIT:
            while _scene_asset_cache_bytes + size > _SCENE_ASSET_CACHE_LIMIT:
                _, evicted = _SCENE_ASSET_CACHE.popitem(last=False)
                _scene_asset_cache_bytes -= evicted.nbytes
            _SCENE_ASSET_CACHE[key] = assets
            _scene_asset_cache_bytes += size
    return assets


def _protect_light_artwork_details(rgb: np.ndarray, light_factor: np.ndarray) -> np.ndarray:
    """Reduce scene highlights over bright artwork while retaining its shadows."""
    source_luminance = (
        rgb[:, :, 0].astype(np.float32) * 0.2126
        + rgb[:, :, 1].astype(np.float32) * 0.7152
        + rgb[:, :, 2].astype(np.float32) * 0.0722
    ) / 255.0
    transition = np.clip((0.90 - source_luminance) / (0.90 - 0.55), 0.0, 1.0)
    highlight_weight = transition * transition * (3.0 - 2.0 * transition)
    return np.where(
        light_factor > 1.0,
        1.0 + (light_factor - 1.0) * highlight_weight,
        light_factor,
    )


def render_scene(base_path: Path, art: Image.Image, calibration: dict[str, Any] | None) -> Image.Image:
    if not calibration or len(calibration.get("quad", [])) != 4:
        raise ValueError("PSD 智能对象透视范围缺失，无法渲染该场景")
    if art.size != (MOCKUP_WIDTH, MOCKUP_HEIGHT):
        raise ValueError(f"商品预览图必须先适配到 {MOCKUP_WIDTH} × {MOCKUP_HEIGHT} px")

    assets = _scene_assets(base_path, calibration)
    height, width = assets.base.shape[:2]
    source_rgba = np.asarray(art if art.mode == "RGBA" else art.convert("RGBA"))
    warped_rgb = cv2.warpPerspective(source_rgba[:, :, :3], assets.transform, (width, height), flags=cv2.INTER_CUBIC)
    warped_alpha = cv2.warpPerspective(source_rgba[:, :, 3], assets.transform, (width, height), flags=cv2.INTER_LINEAR)
    warped_alpha = cv2.min(warped_alpha, assets.mask)

    composed = assets.base.copy()
    left, top, face_width, face_height = cv2.boundingRect(warped_alpha)
    if face_width and face_height:
        region = (slice(top, top + face_height), slice(left, left + face_width))
        illumination = assets.illumination[region]
        alpha_bytes = warped_alpha[region]
        sample = illumination[alpha_bytes > 8]
        baseline = float(np.median(sample)) if sample.size else 128.0
        light_factor = np.clip(illumination.astype(np.float32) / max(1.0, baseline), 0.58, 1.42)
        artwork_rgb = warped_rgb[region]
        protected_factor = _protect_light_artwork_details(artwork_rgb, light_factor)
        lit_rgb = (artwork_rgb.astype(np.float32) * protected_factor[:, :, None]).clip(0, 255).astype(np.uint8)
        alpha = alpha_bytes.astype(np.float32)[:, :, None] / 255.0
        composed[region] = (
            lit_rgb.astype(np.float32) * alpha + assets.base[region].astype(np.float32) * (1 - alpha)
        ).clip(0, 255).astype(np.uint8)

    for foreground in assets.foregrounds:
        pixels = foreground.pixels
        overlay_alpha = pixels[:, :, 3].astype(np.float32) / 255.0
        overlay_alpha *= foreground.opacity
        base_float = composed[foreground.region].astype(np.float32)
        overlay_rgb = pixels[:, :, :3].astype(np.float32)
        if foreground.multiply:
            overlay_rgb = base_float * overlay_rgb / 255.0
        composed[foreground.region] = (
            overlay_rgb * overlay_alpha[:, :, None]
            + base_float * (1.0 - overlay_alpha[:, :, None])
        ).clip(0, 255).astype(np.uint8)
    return Image.fromarray(composed)
