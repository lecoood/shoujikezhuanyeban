from __future__ import annotations

import asyncio
import argparse
import getpass
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import logging
import os
import random
import re
import shutil
import socket
import stat
import tempfile
import threading
import time
import uuid
import webbrowser
import zipfile
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar, copy_context
from dataclasses import asdict
from datetime import datetime
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlparse

import keyring
import numpy as np
import requests
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from PIL import Image, ImageCms, ImageOps
import uvicorn

from accounts import AccountStore, BEIJING, email_address, money, now, status as account_status
from design_plans import (
    PRESETS as DESIGN_PRESETS, REFERENCE_VERSION, RULE_VERSION as DESIGN_RULE_VERSION,
    assign_batch_styles, compile_plan, digest as design_digest, options as design_options,
)
from ops.backup_gate import BackupGate, CaptureBusy

from model_providers import (
    PROVIDER_OPTIONS,
    ProviderConnectTimeout,
    ProviderConcurrencyLimit,
    ProviderSubmissionUnconfirmed,
    build_request_payload,
    direct_generation_size,
    format_api_error,
    generate_image,
    model_catalog_url,
    supports_reference_image,
)
from workbench_core import (
    APP_NAME,
    APP_ROOT,
    ASSET_PSD,
    CASE_SURFACE_AUTO_CONFIDENCE,
    EXPORT_DIR,
    CUSTOMER_IMAGE_BUDGET_RMB,
    KEYRING_SERVICE,
    PRINT_DPI,
    PRINT_HEIGHT,
    PRINT_WIDTH,
    COMPOSITION_WIDTH,
    COMPOSITION_HEIGHT,
    PROJECT_DIR,
    SCENE_NAMES,
    SETTINGS_PATH,
    USER_DIR,
    Artwork,
    ModelProfile,
    RepairProfile,
    RENDERER_VERSION,
    build_image_prompt,
    build_template_overlay,
    detect_case_surface,
    extract_case_print,
    check_direct_artwork_format,
    compose_customer_subject,
    ensure_scenes,
    fit_print_canvas,
    fit_mockup_canvas,
    fit_without_cropping,
    load_calibrations,
    load_json,
    model_profile_from_data,
    render_scene,
    resolve_direct_artwork_review,
    safe_name,
    save_json,
    segment_customer_subject,
    validate_customer_image,
    validate_case_corners,
)
from model_providers import edit_image, probe_image_edit_endpoint


WEB_DIR = APP_ROOT / "web"
JOBS: dict[str, dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()
MAX_GENERATION_WORKERS = 5
MAX_REFERENCE_GENERATION_SLOTS = 5
REFERENCE_MAX_PROVIDER_RETRIES = 10
REFERENCE_CONNECT_RETRY_DELAYS = (5, 15)
GENERATION_EXECUTOR = ThreadPoolExecutor(
    max_workers=MAX_GENERATION_WORKERS,
    thread_name_prefix="imprint-generation",
)
PREVIEW_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="imprint-preview")
THUMBNAIL_EDGE = 384
PRINT_DISPLAY_EDGE = 960
DISPLAY_VERSION = "webp1"
OVERLAY_VERSION = "bottom-up-1"
REVALIDATE_IMAGE = "private, no-cache, must-revalidate"
PRINT_PREVIEW_LOCKS: dict[str, threading.Lock] = {}
PRINT_PREVIEW_LOCKS_GUARD = threading.Lock()
IMAGE_CACHE_CONTROL = "private, max-age=31536000, immutable"
TEMPLATE_OVERLAY: Image.Image | None = None
DIRECT_RENDERER_VERSION = "direct-full-frame-2-pale-highlight-protection"
PROVIDER_LABELS = {
    "tokenhub_seedream": "TokenHub · Seedream v5 Pro",
    "tokenhub_hy": "TokenHub · Hy Image 3.5",
    "tokenhub_wand": "TokenHub · WAND Vega Image",
    "tokenhub_kling": "TokenHub · Kling Image v3 Omni",
    "openai_images": "OpenAI 兼容图片接口",
}
STYLE_OPTIONS = ["细腻纹理", "平面插画", "几何图形", "字体排版", "写实摄影", "水彩绘画"]
PLACEMENT_OPTIONS = ["满版", "局部构图"]

ACCOUNT = ContextVar("workbench_account", default=None)
BACKUP_GATE = BackupGate(os.environ.get("IMPRINT_BACKUP_GATE_DIR"))
SESSION_COOKIE = "imprint_session"
TEMPORARY_HTTP_ORIGIN = "http://81.70.213.82:8088"
SETTINGS_LOCK = threading.RLock()
EXPORT_INDEX_LOCK = threading.RLock()
EXPORT_SCOPE_LOCKS: dict[Path, threading.Lock] = {}


def public_origin():
    configured = os.environ.get("IMPRINT_PUBLIC_URL")
    if configured:
        return configured.rstrip("/")
    if os.environ.get("IMPRINT_TEMP_HTTP_ACCOUNTS") == "1":
        return TEMPORARY_HTTP_ORIGIN
    return ""


def account_mode():
    return bool(public_origin() or os.environ.get("IMPRINT_ACCOUNTS") == "1"
                or (USER_DIR / "accounts.sqlite3").is_file())


def accounts():
    return AccountStore(USER_DIR / "accounts.sqlite3")


def _expire_waiting_jobs():
    try:
        with BACKUP_GATE.operation(), JOBS_LOCK:
            accounts().cancel_inactive()
    except CaptureBusy:
        return


async def _monitor_expiry():
    while True:
        await asyncio.sleep(5)
        await run_in_threadpool(_expire_waiting_jobs)


@asynccontextmanager
async def _workbench_lifespan(app):
    configured = os.environ.get("IMPRINT_PUBLIC_URL")
    if configured:
        public = urlparse(configured)
        if (public.scheme != "https" or not public.hostname or public.username or public.password
                or public.path not in {"", "/"} or public.query or public.fragment):
            raise RuntimeError("IMPRINT_PUBLIC_URL 须为 HTTPS 站点根地址。")
    if account_mode():
        with BACKUP_GATE.operation():
            accounts().initialize()
    monitor = asyncio.create_task(_monitor_expiry()) if account_mode() else None
    provider_logger = logging.getLogger("model_providers")
    service_logger = logging.getLogger("uvicorn")
    handlers = [handler for handler in service_logger.handlers if handler not in provider_logger.handlers]
    previous_log_level = provider_logger.level
    if handlers:
        for handler in handlers:
            provider_logger.addHandler(handler)
        provider_logger.setLevel(service_logger.getEffectiveLevel())
    try:
        yield
    finally:
        if monitor:
            monitor.cancel()
            with suppress(asyncio.CancelledError):
                await monitor
        if handlers:
            for handler in handlers:
                provider_logger.removeHandler(handler)
            provider_logger.setLevel(previous_log_level)


@asynccontextmanager
async def lifespan(app):
    with BACKUP_GATE.service(APP_ROOT):
        async with _workbench_lifespan(app):
            yield


app = FastAPI(title=APP_NAME, docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
app.middleware("http")(BACKUP_GATE.request)


API_KEYS_PATH = USER_DIR / "api_keys.json"
API_KEYS_LOCK = threading.Lock()
CUSTOMER_IMAGE_MAX_BYTES = 20 * 1024 * 1024
CUSTOMER_IMAGE_MAX_PIXELS = 30_000_000
REFERENCE_IMAGE_MAX_ENCODED_BYTES = 12 * 1024 * 1024
REFERENCE_IMAGE_MAX_EDGE = 2560
CUSTOMER_IMAGE_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "TIFF": ".tif"}


def _ensure_local_request(request: Request) -> None:
    hostname = request.url.hostname
    allowed_hosts = {"127.0.0.1", "localhost", "testserver"}
    public_host = urlparse(public_origin()).hostname
    if public_host:
        allowed_hosts.add(public_host)
    if os.environ.get("IMPRINT_ALLOW_REMOTE", "").lower() in {"1", "true", "yes"}:
        allowed_hosts.update(
            host.strip().lower()
            for host in os.environ.get("IMPRINT_ALLOWED_HOSTS", "").split(",")
            if host.strip()
        )
    if hostname not in allowed_hosts:
        raise HTTPException(status_code=403, detail="工作台只允许本机访问。")
    origin = request.headers.get("origin")
    if origin:
        parsed_origin = urlparse(origin)
        if parsed_origin.hostname not in allowed_hosts:
            raise HTTPException(status_code=403, detail="请求来源不属于本机工作台。")
        if parsed_origin.netloc.lower() != request.headers.get("host", "").lower():
            raise HTTPException(status_code=403, detail="网页来源与工作台地址不一致。")


def _member():
    account = ACCOUNT.get()
    return account if account and account["role"] == "member" else None


def _scoped(root: Path) -> Path:
    member = _member()
    return root / "members" / member["id"] if member else root


def _export_index_path() -> Path:
    return _scoped(USER_DIR) / "export_index.json"


def _valid_export_filename(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9._-]{1,180}\.zip", value))


def _valid_export_record(record: Any) -> bool:
    return (
        isinstance(record, dict)
        and _valid_export_filename(record.get("filename"))
        and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(record.get("artwork_id", ""))))
        and bool(str(record.get("product_id", "")))
    )


def _archive_manifest(path: Path) -> dict[str, Any] | None:
    try:
        with zipfile.ZipFile(path) as archive:
            manifest_info = next(
                (item for item in archive.infolist() if item.filename.rsplit("/", 1)[-1] == "delivery_manifest.json"),
                None,
            )
            if manifest_info is None or manifest_info.file_size > 1_000_000:
                return None
            manifest = json.loads(archive.read(manifest_info).decode("utf-8"))
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError, RuntimeError, EOFError, NotImplementedError):
        return None
    if not isinstance(manifest, dict):
        return None
    artwork_id = str(manifest.get("artwork_id", ""))
    product_id = str(manifest.get("product_id", ""))
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", artwork_id) or not product_id:
        return None
    return manifest


def _export_record_from_manifest(filename: str, manifest: dict[str, Any]) -> dict[str, Any]:
    artwork_id = str(manifest["artwork_id"])
    product_id = safe_name(str(manifest.get("product_id", "")))
    try:
        artwork_folder = _artwork_folder(artwork_id)
        artwork_data = load_json(artwork_folder / "artwork.json", {})
        if not isinstance(artwork_data, dict):
            artwork_data = {}
    except HTTPException:
        artwork_data = {}
    export_id = str(manifest.get("export_id", ""))
    if not re.fullmatch(r"[a-f0-9]{32}", export_id):
        export_id = hashlib.sha256(f"{filename}:{artwork_id}".encode("utf-8")).hexdigest()[:32]
    return {
        "export_id": export_id,
        "artwork_id": artwork_id,
        "artwork_title": str(manifest.get("artwork_title") or artwork_data.get("title") or product_id),
        "model": str(manifest.get("model") or artwork_data.get("model") or ""),
        "product_id": product_id,
        "filename": filename,
        "exported_at": str(manifest.get("created_at", "")),
    }


def _scan_export_archives() -> list[dict[str, Any]]:
    export_root = _scoped(EXPORT_DIR)
    if not export_root.is_dir():
        return []
    resolved_root = export_root.resolve()
    records = []
    for path in sorted(export_root.glob("*.zip")):
        try:
            if path.is_symlink() or path.resolve().parent != resolved_root:
                continue
        except OSError:
            continue
        manifest = _archive_manifest(path)
        if manifest is not None:
            record = _export_record_from_manifest(path.name, manifest)
            if _valid_export_record(record):
                records.append(record)
    return records


def _load_export_records_locked() -> list[dict[str, Any]]:
    index_path = _export_index_path()
    index = load_json(index_path, {})
    if not isinstance(index, dict) or index.get("version") != 1 or index.get("history_scanned") is not True:
        index = {"version": 1, "history_scanned": True, "records": _scan_export_archives()}
        save_json(index_path, index)
    records = index.get("records", [])
    if not isinstance(records, list):
        return []
    return [record for record in records if _valid_export_record(record)]


def _load_export_records() -> list[dict[str, Any]]:
    with EXPORT_INDEX_LOCK:
        return list(_load_export_records_locked())


def _export_scope_lock() -> threading.Lock:
    with EXPORT_INDEX_LOCK:
        return EXPORT_SCOPE_LOCKS.setdefault(_export_index_path(), threading.Lock())


def _export_timestamp(record: dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(record.get("exported_at", ""))).timestamp()
    except (ValueError, OverflowError, OSError):
        return float("-inf")


def _next_export_product_id(records: list[dict[str, Any]]) -> str:
    numbered = []
    for record in records:
        product_id = str(record["product_id"])
        if len(product_id) > 120:
            continue
        match = re.fullmatch(r"([A-Za-z0-9._-]*?)([0-9]+)", product_id)
        if match:
            prefix, suffix = match.groups()
            numbered.append((prefix, suffix, _export_timestamp(record)))
    if not numbered:
        return "SH01"

    # Prefer the last registered record when timestamps have the same resolution.
    prefix, last_suffix, _ = max(reversed(numbered), key=lambda item: item[2])
    highest = max(int(suffix) for name, suffix, _ in numbered if name.casefold() == prefix.casefold())
    product_id = f"{prefix}{highest + 1:0{len(last_suffix)}d}"
    if len(product_id) > 120:
        raise HTTPException(status_code=400, detail="自动商品 ID 超过 120 个字符，请手动输入更短的编号。")
    return product_id


def _exported_artwork_ids() -> set[str]:
    return {str(record["artwork_id"]) for record in _load_export_records()}


def _record_export(artwork: Artwork, zip_path: Path, product_id: str) -> dict[str, Any]:
    filename = zip_path.name
    if not _valid_export_filename(filename) or not zip_path.is_file():
        raise OSError("The export ZIP is missing or invalid.")
    export_id = filename.split("--", 1)[0]
    record = {
        "export_id": export_id if re.fullmatch(r"[a-f0-9]{32}", export_id) else uuid.uuid4().hex,
        "artwork_id": artwork.artwork_id,
        "artwork_title": artwork.title,
        "model": artwork.model,
        "product_id": product_id,
        "filename": filename,
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    with EXPORT_INDEX_LOCK:
        index_path = _export_index_path()
        index = load_json(index_path, {})
        if not isinstance(index, dict) or index.get("version") != 1 or index.get("history_scanned") is not True:
            index = {"version": 1, "history_scanned": True, "records": _scan_export_archives()}
        records = index.get("records", [])
        if not isinstance(records, list):
            records = []
        records = [item for item in records if _valid_export_record(item) and item.get("filename") != filename]
        records.append(record)
        index["records"] = records
        save_json(index_path, index)
    return record


def _public_export_record(record: dict[str, Any]) -> dict[str, Any]:
    value = dict(record)
    filename = str(value["filename"])
    value["download_url"] = f"/api/exports/{filename}"
    export_root = _scoped(EXPORT_DIR).resolve()
    original_archive_path = export_root / filename
    archive_path = original_archive_path.resolve()
    value["download_available"] = (
        not original_archive_path.is_symlink()
        and archive_path.parent == export_root
        and archive_path.is_file()
    )
    artwork_id = str(value.get("artwork_id", ""))
    try:
        artwork_folder = _artwork_folder(artwork_id).resolve()
        artwork_data = load_json(artwork_folder / "artwork.json", {})
        image_value = artwork_data.get("image_path", "") if isinstance(artwork_data, dict) else ""
        image_path = Path(image_value) if image_value else Path()
        if image_value and not image_path.is_absolute():
            image_path = (APP_ROOT / image_path).resolve()
        value["artwork_available"] = bool(
            image_value and image_path.resolve().parent == artwork_folder and image_path.is_file()
        )
        value["thumbnail_url"] = f"/api/artworks/{artwork_id}/thumbnail.webp" if value["artwork_available"] else ""
    except (HTTPException, OSError, RuntimeError, TypeError, ValueError):
        value["thumbnail_url"] = ""
        value["artwork_available"] = False
    return value

def _key_scope(profile_id: str):
    member = _member()
    return f"member:{member['id']}:{profile_id}" if member and member["billing"] == "own" else profile_id


def _require_model_write():
    member = _member()
    if member and member["billing"] != "own":
        raise HTTPException(403, "共享模型由管理员配置。")


def _serialize_settings(func):
    @wraps(func)
    def locked(*args, **kwargs):
        with SETTINGS_LOCK:
            return func(*args, **kwargs)
    return locked


def _service_url(base_url: str):
    if _member() and base_url not in _permitted_services():
        raise HTTPException(400, "请选择管理员允许的模型服务地址。")


def _profile_id(value):
    profile_id = str(value or uuid.uuid4().hex)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", profile_id):
        raise HTTPException(400, "模型配置编号无效。")
    return profile_id


def _permitted_services():
    defaults = {option["base_url"] for option in PROVIDER_OPTIONS.values()}
    configured = os.environ.get("IMPRINT_MEMBER_MODEL_URLS")
    if configured is not None:
        return sorted({entry.strip().rstrip("/") for entry in configured.split(",") if entry.strip().startswith("https://")})
    return sorted(defaults)


def _read_api_keys() -> dict[str, str]:
    try:
        data = json.loads(API_KEYS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_api_keys(data: dict[str, str]) -> None:
    API_KEYS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = API_KEYS_PATH.with_suffix(".json.tmp")
    file_descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(file_descriptor, "w", encoding="utf-8") as destination:
        json.dump(data, destination, ensure_ascii=False, indent=2)
        destination.flush()
        os.fsync(destination.fileno())
    temporary.replace(API_KEYS_PATH)
    if os.name != "nt":
        os.chmod(API_KEYS_PATH, stat.S_IRUSR | stat.S_IWUSR)


def _get_api_key(profile_id: str) -> str | None:
    profile_id = _key_scope(profile_id)
    try:
        api_key = keyring.get_password(KEYRING_SERVICE, profile_id)
    except keyring.errors.KeyringError:
        api_key = None
    if api_key:
        return api_key
    with API_KEYS_LOCK:
        return _read_api_keys().get(profile_id)


def _set_api_key(profile_id: str, api_key: str) -> None:
    profile_id = _key_scope(profile_id)
    try:
        keyring.set_password(KEYRING_SERVICE, profile_id, api_key)
    except keyring.errors.KeyringError:
        with API_KEYS_LOCK:
            credentials = _read_api_keys()
            credentials[profile_id] = api_key
            _write_api_keys(credentials)
        return
    with API_KEYS_LOCK:
        credentials = _read_api_keys()
        if profile_id in credentials:
            del credentials[profile_id]
            _write_api_keys(credentials)


def _delete_api_key(profile_id: str) -> None:
    profile_id = _key_scope(profile_id)
    try:
        keyring.delete_password(KEYRING_SERVICE, profile_id)
    except (keyring.errors.KeyringError, keyring.errors.PasswordDeleteError):
        pass
    with API_KEYS_LOCK:
        credentials = _read_api_keys()
        if profile_id in credentials:
            del credentials[profile_id]
            _write_api_keys(credentials)


@app.middleware("http")
async def local_only(request: Request, call_next):
    token = None
    path = request.url.path
    try:
        _ensure_local_request(request)
        reference_account = request.headers.get("X-Imprint-Reference-Account") if path.startswith("/api/generations") else None
        if not account_mode():
            if reference_account is not None and reference_account != "local":
                raise HTTPException(403, "登录账号已变更，请刷新后继续提交参考图。")
            if path.startswith(("/api/auth/", "/api/admin/")) and path != "/api/auth/session":
                raise HTTPException(404, "账号功能未启用。")
            return await call_next(request)
        public = urlparse(public_origin())
        if public.netloc and (
            request.url.scheme != public.scheme or request.headers.get("host", "").lower() != public.netloc.lower()
        ):
            raise HTTPException(403, "请使用工作台配置的登录地址。")
        if not public.netloc and (
            request.url.hostname not in {"127.0.0.1", "localhost", "testserver"}
            or (request.client and request.client.host not in {"127.0.0.1", "::1", "testclient"})
        ):
            raise HTTPException(403, "远程账号模式需要配置 HTTPS 入口。")
        if not path.startswith("/api/") or path == "/api/health":
            response = await call_next(request)
            response.headers["Referrer-Policy"] = "no-referrer"
            return response
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            expected = f"{request.url.scheme}://{request.headers.get('host', '').lower()}"
            if request.headers.get("origin", "").lower() != expected:
                raise HTTPException(403, "请从工作台页面提交操作。")
        account = await run_in_threadpool(accounts().session, request.cookies.get(SESSION_COOKIE))
        token = ACCOUNT.set(account)
        if account and reference_account is not None and reference_account != account["id"]:
            raise HTTPException(403, "登录账号已变更，请刷新后继续提交参考图。")
        if path not in {"/api/auth/session", "/api/auth/login", "/api/auth/logout", "/api/auth/redeem"}:
            if not account:
                raise HTTPException(401, "请先登录。")
            current_status = account_status(account, now())
            if current_status not in {"active", "retrieval"}:
                raise HTTPException(403, "账号已到期或停用，请联系管理员。", {"X-Imprint-Session-Ended": "1"})
            if path.startswith("/api/admin/") and account["role"] != "admin":
                raise HTTPException(403, "需要管理员权限。")
            if current_status == "retrieval" and request.method != "GET" and not (
                request.method == "POST" and re.fullmatch(r"/api/artworks/[^/]+/export", path)
            ):
                raise HTTPException(403, "资料取回期可查看和导出已有作品。")
        response = await call_next(request)
        image_response = path.startswith(("/api/artworks/", "/api/scenes/", "/api/template/")) and (
            response.headers.get("content-type", "").startswith("image/")
            or response.status_code == 304 and "etag" in response.headers
        )
        response.headers["Cache-Control"] = REVALIDATE_IMAGE if image_response else "no-store"
        return response
    except HTTPException as exc:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                            headers={"Cache-Control": "no-store", **(exc.headers or {})})
    finally:
        if token is not None:
            ACCOUNT.reset(token)


def _settings_path():
    member = _member()
    return _scoped(USER_DIR) / "settings.json" if member else SETTINGS_PATH


def _settings() -> dict[str, Any]:
    with SETTINGS_LOCK:
        return _read_settings()


def _read_settings() -> dict[str, Any]:
    member = _member()
    shared = member and member["billing"] == "shared"
    path = SETTINGS_PATH if shared else _settings_path()
    data = load_json(path, {"profiles": [], "active_profile": ""})
    if shared:
        allowed = json.loads(member["allowed_models"])
        profiles = [
            {key: value for key, value in item.items() if key != "api_key"}
            for item in data.get("profiles", []) if item["profile_id"] in allowed
        ]
        selection = load_json(_settings_path().with_name("shared_selection.json"), {})
        return {
            "profiles": profiles,
            "active_profile": selection.get("active_profile") or (profiles[0]["profile_id"] if profiles else ""),
            "repair_profile": (
                {key: value for key, value in data["repair_profile"].items() if key != "api_key"}
                if member["shared_repair"] and isinstance(data.get("repair_profile"), dict) else None
            ),
        }
    profiles = []
    for item in data.get("profiles", []):
        legacy_key = str(item.pop("api_key", "")).strip()
        profile = model_profile_from_data(item)
        if legacy_key:
            _set_api_key(profile.profile_id, legacy_key)
        profiles.append(asdict(profile))
    if profiles != data.get("profiles", []):
        data["profiles"] = profiles
        save_json(path, data)
    return data


def _profiles_public(settings: dict[str, Any]) -> list[dict[str, Any]]:
    results = []
    for item in settings.get("profiles", []):
        profile = {key: value for key, value in item.items() if key != "revision"}
        profile["has_api_key"] = bool(_get_api_key(profile["profile_id"]))
        config = model_profile_from_data(item)
        profile["direct_mode_available"] = direct_generation_size(config.provider_type, config.model) is not None
        profile["reference_image_available"] = supports_reference_image(config.provider_type, config.model)
        if _job_billing() == "shared":
            profile.pop("base_url", None)
            profile.pop("estimated_cost_rmb", None)
            profile.pop("max_cost_rmb", None)
        results.append(profile)
    return results


def _profile(profile_id: str) -> ModelProfile:
    settings = _settings()
    item = next((value for value in settings.get("profiles", []) if value.get("profile_id") == profile_id), None)
    if item is None:
        raise HTTPException(status_code=404, detail="模型配置不存在。")
    if _job_billing() == "own":
        _service_url(item["base_url"])
    return model_profile_from_data(item)


def _repair_key_id(profile_id: str) -> str:
    return f"customer-image-repair:{profile_id}"


def _repair_profile(settings: dict[str, Any] | None = None) -> RepairProfile | None:
    settings = settings or _settings()
    raw = settings.get("repair_profile")
    if not isinstance(raw, dict):
        return None
    if _job_billing() == "own":
        _service_url(raw["base_url"])
    return RepairProfile(**raw)


def _public_repair_profile(profile: RepairProfile | None) -> dict[str, Any] | None:
    if profile is None:
        return None
    value = asdict(profile)
    value["has_api_key"] = bool(_get_api_key(_repair_key_id(profile.profile_id)))
    if _job_billing() == "shared":
        value.pop("base_url", None)
    return value


def _customer_intake_folder(intake_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", intake_id):
        raise HTTPException(status_code=400, detail="来图编号格式无效。")
    root = _scoped(PROJECT_DIR).resolve()
    folder = (root / f"intake_{intake_id}").resolve()
    if folder.parent != root:
        raise HTTPException(status_code=400, detail="来图路径无效。")
    return folder


def _save_customer_intake(intake_id: str, value: dict[str, Any]) -> None:
    save_json(_customer_intake_folder(intake_id) / "processing.json", value)


def _normalize_customer_image(image: Image.Image) -> Image.Image:
    oriented = ImageOps.exif_transpose(image)
    normalized = oriented.convert("RGBA")
    icc_profile = oriented.info.get("icc_profile")
    if not icc_profile:
        return normalized
    try:
        converted_rgb = ImageCms.profileToProfile(
            normalized.convert("RGB"),
            ImageCms.ImageCmsProfile(io.BytesIO(icc_profile)),
            ImageCms.createProfile("sRGB"),
            outputMode="RGB",
        )
    except Exception as exc:
        raise ValueError(f"无法将图片色彩配置转换为 sRGB：{exc}") from exc
    converted = converted_rgb.convert("RGBA")
    converted.putalpha(normalized.getchannel("A"))
    return converted


def _fetch_model_catalog(profile: ModelProfile, api_key: str) -> requests.Response:
    return requests.get(
        model_catalog_url(profile.base_url),
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=15,
    )


def _template_overlay() -> Image.Image:
    global TEMPLATE_OVERLAY
    if TEMPLATE_OVERLAY is not None:
        return TEMPLATE_OVERLAY
    try:
        TEMPLATE_OVERLAY = build_template_overlay(direct=True)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return TEMPLATE_OVERLAY


def _artwork_folder(artwork_id: str, *, create: bool = False) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", artwork_id):
        raise HTTPException(status_code=400, detail="作品编号格式无效。")
    root = _scoped(PROJECT_DIR)
    if create:
        # Windows can resolve the parent differently once another writer creates it.
        root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    candidate = root / artwork_id
    folder = candidate.resolve()
    if candidate.is_symlink() or folder.parent != root:
        raise HTTPException(status_code=400, detail="作品路径无效。")
    if create:
        folder.mkdir(exist_ok=True)
    return folder


def _load_artwork(artwork_id: str) -> Artwork:
    folder = _artwork_folder(artwork_id)
    data = load_json(folder / "artwork.json", None)
    if not isinstance(data, dict):
        raise HTTPException(status_code=404, detail="作品不存在。")
    artwork = Artwork(**data)
    image_path = Path(artwork.image_path)
    if not image_path.is_absolute():
        image_path = (APP_ROOT / image_path).resolve()
    if image_path.parent != folder.resolve() or not image_path.is_file():
        raise HTTPException(status_code=404, detail="作品图案文件不存在。")
    artwork.image_path = str(image_path)
    if artwork.render_mode == "direct":
        artwork.composition_check = resolve_direct_artwork_review(artwork)
    return artwork


def _renderer_version(render_mode: str) -> str:
    return DIRECT_RENDERER_VERSION if render_mode == "direct" else RENDERER_VERSION


def _scene_preview_dir(artwork_id: str, render_mode: str) -> Path:
    folder = _artwork_folder(artwork_id) / "previews"
    if render_mode == "direct":
        return folder / DIRECT_RENDERER_VERSION
    return folder


def _preview_renderer_version_path(artwork_id: str, render_mode: str = "legacy") -> Path:
    return _scene_preview_dir(artwork_id, render_mode) / "renderer_version.txt"


def _read_preview_renderer_version(artwork_id: str, render_mode: str = "legacy") -> str:
    try:
        return _preview_renderer_version_path(artwork_id, render_mode).read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _write_preview_renderer_version(artwork_id: str, render_mode: str = "legacy") -> None:
    path = _preview_renderer_version_path(artwork_id, render_mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".txt.tmp")
    temporary.write_text(_renderer_version(render_mode), encoding="ascii")
    temporary.replace(path)


def _direct_artwork_is_blocked(artwork: Artwork) -> bool:
    return artwork.render_mode == "direct" and artwork.composition_check.get("status") != "manual"


def _require_direct_artwork_format(artwork: Artwork) -> None:
    if _direct_artwork_is_blocked(artwork):
        raise ValueError(artwork.composition_check.get("message") or "原图格式暂不支持整幅直出。")


def _public_artwork(artwork: Artwork) -> dict[str, Any]:
    value = asdict(artwork)
    image_stat = Path(artwork.image_path).stat()
    image_version = f"{image_stat.st_mtime_ns:x}-{image_stat.st_size:x}"
    cache_suffix = "&account=1" if ACCOUNT.get() else ""
    value["image_url"] = f"/api/artworks/{artwork.artwork_id}/image?v={image_version}{cache_suffix}"
    value["thumbnail_url"] = f"/api/artworks/{artwork.artwork_id}/thumbnail.webp?v={DISPLAY_VERSION}-{image_version}"
    if artwork.reference_name:
        value["reference_image_url"] = f"/api/artworks/{artwork.artwork_id}/reference.png?v={image_version}{cache_suffix}"
    value["print_preview_version"] = _print_preview_version(artwork)
    value["print_display_url"] = (
        f"/api/artworks/{artwork.artwork_id}/print-display.webp?v={DISPLAY_VERSION}-{value['print_preview_version']}"
    )
    value["preview_renderer_version"] = _read_preview_renderer_version(artwork.artwork_id, artwork.render_mode)
    value["expected_preview_renderer_version"] = _renderer_version(artwork.render_mode)
    value.pop("image_path", None)
    preview_dir = _scene_preview_dir(artwork.artwork_id, artwork.render_mode)
    blocked = _direct_artwork_is_blocked(artwork)
    previews = []
    for index in range(1, 9):
        image_path = preview_dir / f"scene_{index:02d}.png"
        ready = not blocked and value["preview_renderer_version"] == value["expected_preview_renderer_version"]
        version = ""
        if ready:
            try:
                version = _scene_file_version(image_path)
            except FileNotFoundError:
                ready = False
        request_version = version or value["print_preview_version"]
        previews.append({
            "index": index,
            "name": SCENE_NAMES[index - 1],
            "url": f"/api/artworks/{artwork.artwork_id}/previews/{index}.png?v={request_version}{cache_suffix}",
            "thumbnail_url": f"/api/artworks/{artwork.artwork_id}/previews/{index}.webp?v={DISPLAY_VERSION}-{request_version}",
            "version": version,
            "ready": ready,
        })
    value["previews"] = previews
    return value


def _print_preview_version(artwork: Artwork) -> str:
    source_stat = Path(artwork.image_path).stat()
    signature = (
        _renderer_version(artwork.render_mode),
        bool(ACCOUNT.get()),
        source_stat.st_mtime_ns,
        source_stat.st_size,
        artwork.scale,
        artwork.rotation,
        artwork.opacity,
        artwork.x_offset,
        artwork.y_offset,
        artwork.visible,
        artwork.placement,
    )
    return hashlib.sha256(repr(signature).encode("utf-8")).hexdigest()[:24]


def _print_preview_lock(artwork_id: str) -> threading.Lock:
    with PRINT_PREVIEW_LOCKS_GUARD:
        return PRINT_PREVIEW_LOCKS.setdefault(artwork_id, threading.Lock())


def _ensure_print_preview(artwork: Artwork, version: str, overlay: bool = False) -> Path:
    folder = _artwork_folder(artwork.artwork_id) / "previews"
    suffix = f"_overlay-{OVERLAY_VERSION}" if overlay else ""
    output_path = folder / f"print_{version}{suffix}.png"
    if output_path.is_file():
        return output_path
    with _print_preview_lock(artwork.artwork_id):
        if output_path.is_file():
            return output_path
        _load_artwork(artwork.artwork_id)
        with Image.open(artwork.image_path) as source:
            canvas = fit_print_canvas(source, artwork)
        if overlay:
            canvas.alpha_composite(_template_overlay())
        folder.mkdir(parents=True, exist_ok=True)
        temporary = output_path.with_suffix(".png.tmp")
        canvas.save(temporary, format="PNG", optimize=True)
        temporary.replace(output_path)

        cached_versions = sorted(
            folder.glob("print_*.png"),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
        for stale_path in cached_versions[4:]:
            stale_path.unlink(missing_ok=True)
    return output_path


def _scene_file_version(path: Path) -> str:
    file_stat = path.stat()
    return f"{file_stat.st_mtime_ns:x}-{file_stat.st_size:x}"


async def _preview_work(function, *args):
    return await asyncio.wrap_future(BACKUP_GATE.submit(PREVIEW_EXECUTOR, copy_context().run, function, *args))


def _preview_file(request: Request, path: Path, media_type: str, cache_control: str = REVALIDATE_IMAGE):
    response = FileResponse(
        path, media_type=media_type, stat_result=path.stat(), headers={"Cache-Control": cache_control}
    )
    etag = response.headers["etag"]
    validators = request.headers.get("if-none-match", "").split(",")
    if any(value.strip().removeprefix("W/") in {etag, "*"} for value in validators):
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": cache_control})
    return response


def _render_display(folder: Path, name: str, version: str, image: Image.Image, edge: int) -> Path:
    path = folder / f"{name}_{DISPLAY_VERSION}-{version}.webp"
    image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    folder.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".webp.tmp")
    try:
        image.save(temporary, format="WEBP", quality=85, method=4)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    for old in folder.glob(f"{name}_*.webp"):
        if old != path:
            old.unlink(missing_ok=True)
    return path


def _display_from_source(folder: Path, name: str, source: Path) -> Path:
    version = _scene_file_version(source)
    path = folder / f"{name}_{DISPLAY_VERSION}-{version}.webp"
    if path.is_file():
        return path
    with Image.open(source) as image:
        return _render_display(folder, name, version, image, THUMBNAIL_EDGE)


def _artwork_display_path(artwork: Artwork, *, print_display: bool) -> Path:
    source = Path(artwork.image_path)
    version = _print_preview_version(artwork) if print_display else _scene_file_version(source)
    name = "print" if print_display else "artwork"
    return source.parent / "previews" / "display" / f"{name}_{DISPLAY_VERSION}-{version}.webp"


def _ensure_artwork_display(artwork_id: str, print_display: bool) -> Path:
    with _print_preview_lock(artwork_id):
        artwork = _load_artwork(artwork_id)
        if print_display:
            _require_direct_artwork_format(artwork)
        path = _artwork_display_path(artwork, print_display=print_display)
        if path.is_file():
            return path
        source = Path(artwork.image_path)
        if not print_display:
            return _display_from_source(path.parent, "artwork", source)
        version = _print_preview_version(artwork)
        with Image.open(source) as image:
            canvas = fit_print_canvas(image, artwork)
        return _render_display(path.parent, "print", version, canvas, PRINT_DISPLAY_EDGE)


def _cached_scene_path(artwork: Artwork, index: int, thumbnail: bool) -> Path | None:
    if _read_preview_renderer_version(artwork.artwork_id, artwork.render_mode) != _renderer_version(artwork.render_mode):
        return None
    path = _scene_preview_dir(artwork.artwork_id, artwork.render_mode) / f"scene_{index:02d}.png"
    try:
        if thumbnail:
            version = _scene_file_version(path)
            path = path.parent / "display" / f"{path.stem}_{DISPLAY_VERSION}-{version}.webp"
        return path if path.is_file() else None
    except FileNotFoundError:
        return None


def _prepare_scene_cache_unlocked(artwork: Artwork) -> Path:
    folder = _scene_preview_dir(artwork.artwork_id, artwork.render_mode)
    if _read_preview_renderer_version(artwork.artwork_id, artwork.render_mode) != _renderer_version(artwork.render_mode):
        for path in folder.glob("scene_??.png"):
            path.unlink(missing_ok=True)
        _write_preview_renderer_version(artwork.artwork_id, artwork.render_mode)
    return folder


def _ensure_scene_unlocked(artwork: Artwork, index: int, *, force: bool = False) -> Path:
    _require_direct_artwork_format(artwork)
    folder = _prepare_scene_cache_unlocked(artwork)
    path = folder / f"scene_{index:02d}.png"
    if path.is_file() and not force:
        return path
    return _render_artwork_scene_unlocked(artwork, index)


def _ensure_artwork_previews_unlocked(artwork: Artwork, force: bool = False) -> list[Path]:
    return [_ensure_scene_unlocked(artwork, index, force=force) for index in range(1, 9)]


def _all_artworks() -> list[Artwork]:
    artworks = []
    root = _scoped(PROJECT_DIR)
    if not root.is_dir():
        return []
    for folder in root.iterdir():
        if not folder.is_dir() or folder.is_symlink():
            continue
        data = load_json(folder / "artwork.json", None)
        if not isinstance(data, dict):
            continue
        try:
            artwork = Artwork(**data)
            if Path(artwork.image_path).is_file():
                if artwork.render_mode == "direct":
                    artwork.composition_check = resolve_direct_artwork_review(artwork)
                artworks.append(artwork)
        except (TypeError, OSError):
            continue
    return sorted(artworks, key=lambda item: item.created_at, reverse=True)


def _save_artwork(artwork: Artwork) -> None:
    folder = _artwork_folder(artwork.artwork_id, create=True)
    image_path = folder / "artwork.png"
    if Path(artwork.image_path).is_absolute() and Path(artwork.image_path) != image_path:
        artwork.image_path = str(image_path)
    save_json(folder / "artwork.json", asdict(artwork))


def _render_artwork_scene(artwork: Artwork, index: int) -> Path:
    return PREVIEW_EXECUTOR.submit(copy_context().run, _prepare_artwork_scene, artwork.artwork_id, index).result()


def _prepare_artwork_scene(artwork_id: str, index: int, force: bool = False, thumbnail: bool = False) -> Path:
    with _print_preview_lock(artwork_id):
        artwork = _load_artwork(artwork_id)
        path = _ensure_scene_unlocked(artwork, index, force=force)
        return _display_from_source(path.parent / "display", path.stem, path) if thumbnail else path


def _render_artwork_scene_unlocked(artwork: Artwork, index: int) -> Path:
    _require_direct_artwork_format(artwork)
    scenes = ensure_scenes()
    calibrations = load_calibrations()
    if len(scenes) != 8 or len(calibrations) != 8:
        raise ValueError("PSD 场景或透视标定未完整配置，无法生成成品预览。")
    if index < 1 or index > 8:
        raise ValueError("场景编号必须为 1 到 8。")
    if artwork.render_mode == "direct":
        mockup_art = _cached_direct_mockup_canvas(artwork.image_path, _print_preview_version(artwork))
    else:
        mockup_art = _cached_legacy_mockup_canvas(artwork)
    result = render_scene(scenes[index - 1], mockup_art, calibrations[index - 1])
    preview_dir = _scene_preview_dir(artwork.artwork_id, artwork.render_mode)
    preview_dir.mkdir(parents=True, exist_ok=True)
    output_path = preview_dir / f"scene_{index:02d}.png"
    temporary = output_path.with_suffix(".png.tmp")
    result.save(temporary, format="PNG")
    temporary.replace(output_path)
    return output_path


@lru_cache(maxsize=6)
def _cached_direct_mockup_canvas(image_path: str, version: str) -> Image.Image:
    del version
    with Image.open(image_path) as source:
        return fit_mockup_canvas(source, direct=True)


@lru_cache(maxsize=2)
def _legacy_mockup_for_revision(
    image_path: str,
    modified_ns: int,
    file_size: int,
    artwork_id: str,
    scale: int,
    rotation: int,
    opacity: int,
    x_offset: int,
    y_offset: int,
    visible: bool,
    placement: str,
    renderer_version: str,
) -> Image.Image:
    del modified_ns, file_size, renderer_version
    source_path = Path(image_path)
    with Image.open(source_path) as source:
        data = load_json(source_path.parent / "artwork.json", {})
        data.update({
            "artwork_id": artwork_id,
            "image_path": image_path,
            "scale": scale,
            "rotation": rotation,
            "opacity": opacity,
            "x_offset": x_offset,
            "y_offset": y_offset,
            "visible": visible,
            "placement": placement,
        })
        canvas = fit_print_canvas(source, Artwork(**data))
    return fit_mockup_canvas(canvas)


def _cached_legacy_mockup_canvas(artwork: Artwork) -> Image.Image:
    image_path = Path(artwork.image_path)
    stat = image_path.stat()
    return _legacy_mockup_for_revision(
        str(image_path.resolve()),
        stat.st_mtime_ns,
        stat.st_size,
        artwork.artwork_id,
        artwork.scale,
        artwork.rotation,
        artwork.opacity,
        artwork.x_offset,
        artwork.y_offset,
        artwork.visible,
        artwork.placement,
        RENDERER_VERSION,
    )


def _update_job(job_id: str, **values: Any) -> None:
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(values)
            if ACCOUNT.get():
                accounts().save_job(JOBS[job_id])


def _job_billing():
    member = _member()
    return member["billing"] if member else "admin"


def _job_cost(profile, repair=False):
    estimate = profile.estimated_cost_rmb
    ceiling = profile.max_cost_rmb or estimate
    if repair and ceiling > CUSTOMER_IMAGE_BUDGET_RMB:
        raise HTTPException(400, "单次最高费用超出来图预算。")
    if _job_billing() == "shared" and (estimate is None or ceiling is None):
        raise HTTPException(409, "请管理员先设置共享模型单次估价和最高费用。")
    return (money(estimate) if estimate is not None else None, money(ceiling or 0))


def _configured_costs(raw, maximum=1_000_000, required=False):
    estimate = raw.get("estimated_cost_rmb")
    ceiling = raw.get("max_cost_rmb")
    if estimate in (None, "") and ceiling in (None, "") and not required:
        return None, None
    estimate = money(estimate, maximum)
    ceiling = money(ceiling, maximum) if ceiling not in (None, "") else estimate
    if not 0 < estimate <= ceiling:
        raise HTTPException(400, "单次估价须大于零且不超过单次最高费用。")
    return estimate / 1_000_000, ceiling / 1_000_000


def _find_generation_job_unlocked(job_id: str) -> dict[str, Any] | None:
    account = ACCOUNT.get()
    if account:
        try:
            return accounts().job(account["id"], job_id)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            return None
    job = JOBS.get(job_id)
    return dict(job) if job is not None else None


def _reference_slots_available_unlocked() -> int:
    occupied = sum(
        1 for job in JOBS.values()
        if job.get("job_type") == "reference_image"
        and job["status"] in {"queued", "running"}
        and job["stage"] != "rendering_previews"
    )
    return max(0, MAX_REFERENCE_GENERATION_SLOTS - occupied)


def _require_reference_slot_unlocked() -> None:
    if not _reference_slots_available_unlocked():
        raise HTTPException(
            409,
            detail={"code": "reference_slots_full", "message": "参考图生图槽位已满，等待空位后再提交。"},
        )


def _queue_job(job, profile, worker, *args, prepare=None, reference_file=None):
    account = ACCOUNT.get()
    with JOBS_LOCK:
        if job.get("submission_id"):
            existing = _find_generation_job_unlocked(job["job_id"])
            if existing is not None:
                if reference_file is not None:
                    reference_file.close()
                return existing
        if reference_file is not None:
            _require_reference_slot_unlocked()
        if account:
            _, ceiling = _job_cost(profile, repair=job.get("job_type") == "customer_image")
            accounts().submit(account["id"], job, ceiling, _job_billing())
        JOBS[job["job_id"]] = job
    try:
        if prepare:
            prepare()
        if reference_file is not None:
            # Reference jobs already hold a slot. The executor serves text and customer-image tasks.
            BACKUP_GATE.start_thread(
                copy_context().run,
                (_run_reference_job, worker, job["job_id"], args, reference_file),
                name=f"imprint-reference-{job['job_id'][:8]}",
            )
        elif account:
            BACKUP_GATE.submit(GENERATION_EXECUTOR, copy_context().run, _run_account_job, worker, job["job_id"], args)
        else:
            BACKUP_GATE.submit(GENERATION_EXECUTOR, worker, job["job_id"], *args)
    except Exception:
        _update_job(job["job_id"], status="failed", stage="failed", message="任务保存或调度失败，请重试。")
        if account:
            with JOBS_LOCK:
                JOBS.pop(job["job_id"], None)
        raise
    return None


def _run_reference_job(worker, job_id, args, reference_file):
    with reference_file:
        generation_args = (*args, reference_file)
        if ACCOUNT.get():
            _run_account_job(worker, job_id, generation_args)
        else:
            worker(job_id, *generation_args)


def _run_account_job(worker, job_id, args):
    store = accounts()
    account_id = ACCOUNT.get()["id"]
    with JOBS_LOCK:
        if store.job(account_id, job_id)["status"] != "queued":
            JOBS.pop(job_id, None)
            return
        try:
            store.check_job(account_id, _job_billing())
        except HTTPException as exc:
            job = JOBS[job_id]
            job.update(status="cancelled", stage="cancelled", message=exc.detail)
            store.save_job(job)
            JOBS.pop(job_id, None)
            return
        JOBS[job_id]["status"] = "running"
        store.save_job(JOBS[job_id])
    try:
        worker(job_id, *args)
    except Exception:
        _update_job(job_id, status="failed", stage="failed", message="任务处理失败。")
        raise
    finally:
        with JOBS_LOCK:
            JOBS.pop(job_id, None)


def _start_charge(job_id, attempt, profile, repair=False):
    if ACCOUNT.get():
        if _job_billing() == "own":
            _service_url(profile.base_url)
        if _job_billing() == "shared":
            configured = _settings()
            if repair:
                current = _repair_profile(configured)
            else:
                data = next((item for item in configured["profiles"] if item["profile_id"] == profile.profile_id), None)
                current = model_profile_from_data(data) if data else None
            key_id = _repair_key_id(profile.profile_id) if repair else profile.profile_id
            if current != profile or not _get_api_key(key_id):
                raise HTTPException(403, "共享模型配置已变更，请重新提交任务。")
        estimate, ceiling = _job_cost(profile, repair)
        accounts().start_charge(job_id, attempt, ceiling, profile.profile_id, repair)
        return estimate
    return None


def _settle_charge(job_id, attempt, actual, estimate, failed=False):
    if ACCOUNT.get():
        accounts().settle(job_id, attempt, actual, estimate, failed)


def _job_error(exc, api_key):
    return _redact_customer_secret(str(exc.detail if isinstance(exc, HTTPException) else exc), api_key)


def _verify_job_active():
    if ACCOUNT.get():
        accounts().check_job(ACCOUNT.get()["id"], _job_billing())


def _provider_retry_delay(attempt: int, retry_after: float | None) -> float:
    backoff = min(60, 5 * 2 ** (attempt - 1))
    return max(backoff, retry_after or 0) + random.uniform(0, 3)


def _generate_for_job(job_id, body, profile, api_key, reference_image):
    retry_count = 0
    connect_retry_count = 0
    while True:
        estimate = _start_charge(job_id, 1, profile)
        actual = None

        def record_cost(amount):
            nonlocal actual
            actual = amount

        options = {"report_cost": record_cost} if ACCOUNT.get() else {}
        if reference_image is not None:
            options["reference_image"] = reference_image
        try:
            image = generate_image(
                profile.provider_type, profile.base_url, profile.model, api_key, body["enriched_prompt"],
                output_size=body["output_size"], **options,
            )
        except ProviderConnectTimeout:
            if ACCOUNT.get():
                accounts().restore_rejected_charge(job_id, 1)
            if reference_image is None or connect_retry_count >= len(REFERENCE_CONNECT_RETRY_DELAYS):
                _update_job(job_id, failure_code="provider_connect_timeout")
                raise
            delay = REFERENCE_CONNECT_RETRY_DELAYS[connect_retry_count] + random.uniform(0, 2)
            connect_retry_count += 1
            _update_job(
                job_id, stage="waiting_provider_connection", connect_retry_count=connect_retry_count,
                message=f"连接图像模型超时，正在等待第 {connect_retry_count} 次自动重试。",
            )
            time.sleep(delay)
            _update_job(job_id, stage="generating", message="正在重新连接图像模型。")
        except ProviderConcurrencyLimit as exc:
            if ACCOUNT.get():
                accounts().restore_rejected_charge(job_id, 1)
            if reference_image is None:
                raise
            if retry_count >= REFERENCE_MAX_PROVIDER_RETRIES or (exc.retry_after or 0) > 120:
                _update_job(job_id, retryable_provider_limit=True)
                raise
            retry_count += 1
            _update_job(
                job_id, stage="waiting_provider_capacity", retry_count=retry_count,
                message="模型并发名额暂满，正在等待后重试。",
            )
            time.sleep(_provider_retry_delay(retry_count, exc.retry_after))
            _update_job(job_id, stage="generating", message="正在重新请求模型。")
        except ProviderSubmissionUnconfirmed:
            _settle_charge(job_id, 1, actual, estimate, failed=True)
            _update_job(job_id, failure_code="provider_submission_unconfirmed")
            raise
        except Exception:
            _settle_charge(job_id, 1, actual, estimate, failed=True)
            if reference_image is not None:
                _update_job(job_id, failure_code="generation_failed")
            raise
        else:
            _settle_charge(job_id, 1, actual, estimate)
            return image


def _run_generation(
    job_id: str, body: dict[str, Any], profile: ModelProfile, api_key: str, reference_file: BinaryIO | None = None,
) -> None:
    is_reference_generation = reference_file is not None
    _update_job(
        job_id,
        status="running",
        stage="generating",
        progress=2,
        message="正在根据参考图重绘完整印花。" if is_reference_generation else "正在调用图像模型。",
    )
    prompt = body["prompt"]
    style = body["style"]
    placement = body["placement"]
    try:
        reference_image = None
        if reference_file is not None:
            with reference_file:
                reference_image = reference_file.read()
        if reference_image is not None:
            proof = body.get("reference_record")
            if proof and proof["sent_sha256"] != hashlib.sha256(reference_image).hexdigest():
                raise ValueError("冻结的参考图摘要不匹配。")
            _update_job(
                job_id,
                stage="generating",
                progress=3,
                message="模型正在按安全构图重绘主体与协调背景。",
            )
        image = _generate_for_job(job_id, body, profile, api_key, reference_image)
        image = ImageOps.exif_transpose(image)
        composition_check = check_direct_artwork_format(image)
        artwork_id = uuid.uuid4().hex
        folder = _artwork_folder(artwork_id, create=True)
        image_path = folder / "artwork.png"
        image.save(image_path, format="PNG")
        reference_name = body.get("reference_name", "")
        if reference_image is not None:
            (folder / "reference.png").write_bytes(reference_image)
        artwork = Artwork(
            artwork_id=artwork_id,
            title=body["title"],
            prompt=prompt,
            profile_id=profile.profile_id,
            model=profile.model,
            provider_type=profile.provider_type,
            template="UV Apple iPhone 17 Pro Max · 天眼阶梯",
            style=style,
            palette=[],
            placement=placement,
            created_at=datetime.now().isoformat(timespec="seconds"),
            image_path=str(image_path),
            render_mode="direct",
            composition_check=composition_check,
            reference_name=reference_name,
        )
        with _print_preview_lock(artwork_id):
            _save_generation_record(folder, body, profile)
            _save_artwork(artwork)
            _update_job(job_id, artwork_id=artwork_id)
        if _direct_artwork_is_blocked(artwork):
            _update_job(
                job_id, status="failed", stage="failed", progress=100,
                message=artwork.composition_check["message"], completed_at=datetime.now().isoformat(timespec="seconds"),
            )
            return
        _update_job(job_id, stage="rendering_previews", progress=10, artwork_id=artwork_id, message="图案已保存，正在合成 8 张场景预览。")
        preview_errors = []
        for index in range(1, 9):
            try:
                _render_artwork_scene(artwork, index)
            except Exception as exc:
                preview_errors.append({"index": index, "message": str(exc)})
            _update_job(
                job_id,
                progress=10 + index * 11,
                message=f"场景预览 {index}/8 已处理。",
                preview_errors=preview_errors,
            )
        _update_job(
            job_id,
            status="succeeded",
            stage="complete",
            progress=100,
            message="作品已保存。" if not preview_errors else "作品已保存，部分场景预览失败，可逐张重试。",
            artwork_id=artwork_id,
            preview_errors=preview_errors,
            completed_at=datetime.now().isoformat(timespec="seconds"),
        )
    except Exception as exc:
        _update_job(
            job_id,
            status="failed",
            stage="failed",
            message=_job_error(exc, api_key),
            completed_at=datetime.now().isoformat(timespec="seconds"),
        )


def _save_generation_record(folder, body, profile):
    confirmed = body.get("confirmed_design")
    reference = body.get("reference_record")
    if confirmed:
        snapshot = confirmed["snapshot"]
        item = body.get("confirmed_design_item") or snapshot
        record = {key: item[key] for key in ("raw_description", "send_description", "plan", "prompt")}
        record.update(rule_version=item["rule_version"], preset_version=item["preset_version"],
                      model=snapshot["model"], fingerprint=confirmed["fingerprint"],
                      batch_count=len(snapshot["references"]),
                      batch_style_assignment=body.get("batch_style_assignment"))
    else:
        record = {"raw_description": body.get("raw_description", body["prompt"]), "send_description": body["prompt"],
                  "prompt": body["enriched_prompt"], "plan": None, "rule_version": "legacy-direct",
                  "preset_version": None, "model": _design_model_spec(profile, bool(reference))}
    record.update(schema=1, reference=reference)
    save_json(folder / "generation_record.json", record)


def _customer_intake_state(intake_id: str, job: dict[str, Any]) -> None:
    folder = _customer_intake_folder(intake_id)
    save_json(folder / "processing.json", {
        "intake_id": intake_id,
        "job_id": job.get("job_id", ""),
        "source_type": "customer_upload",
        "original_name": job.get("original_name", ""),
        "description": job.get("description", ""),
        "status": job.get("status", ""),
        "stage": job.get("stage", ""),
        "progress": job.get("progress", 0),
        "message": job.get("message", ""),
        "attempt": job.get("attempt", 0),
        "spent_rmb": round(float(job.get("spent_rmb", 0)), 4),
        "budget_rmb": CUSTOMER_IMAGE_BUDGET_RMB,
        "actual_artwork_id": job.get("artwork_id", ""),
        "validation": job.get("validation", {}),
        "attempt_log": job.get("attempt_log", []),
        "created_at": job.get("created_at", ""),
        "completed_at": job.get("completed_at", ""),
    })


def _customer_job_update(job_id: str, **values: Any) -> dict[str, Any]:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            raise ValueError("客户来图任务状态已丢失。")
        job.update(values)
        snapshot = dict(job)
        snapshot.setdefault("spent_rmb", 0.0)
        snapshot.setdefault("budget_rmb", CUSTOMER_IMAGE_BUDGET_RMB)
        if ACCOUNT.get():
            accounts().save_job(snapshot)
    _customer_intake_state(snapshot["intake_id"], snapshot)
    return snapshot


def _redact_customer_secret(message: str, api_key: str) -> str:
    return message.replace(api_key, "[redacted]") if api_key else message


def _create_customer_artwork(
    job: dict[str, Any],
    processed_image: Image.Image,
    repair_profile: RepairProfile,
    validation: dict[str, Any],
) -> Artwork:
    artwork_id = uuid.uuid4().hex
    _update_job(job["job_id"], artwork_id=artwork_id)
    folder = _artwork_folder(artwork_id, create=True)
    image_path = folder / "artwork.png"
    processed_image.convert("RGBA").save(image_path, format="PNG")
    source_folder = folder / "customer_source"
    source_folder.mkdir(parents=True, exist_ok=True)
    intake_folder = _customer_intake_folder(job["intake_id"])
    source_path = intake_folder / "original_upload"
    source_extension = Path(job.get("original_name", "")).suffix.lower()
    allowed_extensions = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}
    if source_extension not in allowed_extensions:
        source_extension = ".img"
    shutil.copyfile(source_path, source_folder / f"original{source_extension}")
    metadata = {
        "intake_id": job["intake_id"],
        "original_name": job.get("original_name", ""),
        "repair_model": repair_profile.model,
        "repair_profile_id": repair_profile.profile_id,
        "estimated_cost_per_call_rmb": repair_profile.estimated_cost_rmb,
        "spent_rmb": round(float(job.get("spent_rmb", 0)), 4),
        "budget_rmb": CUSTOMER_IMAGE_BUDGET_RMB,
        "attempt": job.get("attempt", 0),
        "validation": validation,
        "attempt_log": job.get("attempt_log", []),
        "mask_source": "local-rembg",
        "safe_area_source": "vendor-reference-estimate",
    }
    save_json(source_folder / "processing.json", metadata)
    artwork = Artwork(
        artwork_id=artwork_id,
        title=(Path(job.get("original_name", "")).stem or "客户来图")[:36],
        prompt=job.get("description", "") or "客户来图自动适配与背景修整",
        profile_id=repair_profile.profile_id,
        model=repair_profile.model,
        template="UV Apple iPhone 17 Pro Max · 天眼阶梯",
        style="客户来图修整",
        palette=[],
        placement="满版",
        created_at=datetime.now().isoformat(timespec="seconds"),
        image_path=str(image_path),
        source_type="customer_upload",
        validation_status="passed",
        customer_intake_id=job["intake_id"],
        repair_cost_rmb=float(job.get("spent_rmb", 0)),
    )
    _save_artwork(artwork)
    return artwork


def _case_extraction_folder(intake_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", intake_id):
        raise HTTPException(status_code=400, detail="提取编号格式无效。")
    root = _scoped(PROJECT_DIR).resolve()
    folder = (root / f"case_extraction_{intake_id}").resolve()
    if folder.parent != root:
        raise HTTPException(status_code=400, detail="提取路径无效。")
    return folder


def _require_case_extraction_owner(intake_id: str) -> Path:
    folder = _case_extraction_folder(intake_id)
    state = load_json(folder / "processing.json", None)
    current_account = ACCOUNT.get()["id"] if ACCOUNT.get() else "local"
    if not isinstance(state, dict) or state.get("account_id", "local") != current_account:
        raise HTTPException(status_code=404, detail="提取记录不存在。")
    if current_account != "local" and state.get("job_id"):
        try:
            accounts().job(current_account, state["job_id"])
        except HTTPException as exc:
            raise HTTPException(status_code=404, detail="提取记录不存在。") from exc
    return folder


def _case_extraction_state(intake_id: str, job: dict[str, Any]) -> None:
    save_json(_case_extraction_folder(intake_id) / "processing.json", {
        "intake_id": intake_id,
        "job_id": job.get("job_id", ""),
        "account_id": job.get("account_id", "local"),
        "job_type": "case_extraction",
        "source_type": "case_extraction",
        "original_name": job.get("original_name", ""),
        "status": job.get("status", ""),
        "stage": job.get("stage", ""),
        "progress": job.get("progress", 0),
        "message": job.get("message", ""),
        "corners": job.get("corners", []),
        "confidence": job.get("confidence", 0),
        "diagnostics": job.get("diagnostics", {}),
        "artwork_id": job.get("artwork_id", ""),
        "created_at": job.get("created_at", ""),
        "completed_at": job.get("completed_at", ""),
    })


def _case_extraction_update(job_id: str, **values: Any) -> dict[str, Any]:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            raise ValueError("提取任务状态已丢失。")
        job.update(values)
        snapshot = dict(job)
        _case_extraction_state(snapshot["intake_id"], snapshot)
        if ACCOUNT.get():
            accounts().save_job(snapshot)
    return snapshot


def _create_case_extraction_artwork(job: dict[str, Any], extracted: Image.Image, corners, confidence: float) -> Artwork:
    artwork_id = uuid.uuid4().hex
    folder = _artwork_folder(artwork_id, create=True)
    image_path = folder / "artwork.png"
    extracted.convert("RGBA").save(image_path, format="PNG")
    source_folder = folder / "case_source"
    source_folder.mkdir(parents=True, exist_ok=True)
    intake_folder = _case_extraction_folder(job["intake_id"])
    source_path = intake_folder / "original_upload"
    extension = Path(job.get("original_name", "")).suffix.lower()
    if extension not in {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}:
        extension = ".img"
    shutil.copyfile(source_path, source_folder / f"original{extension}")
    save_json(source_folder / "processing.json", {
        "intake_id": job["intake_id"],
        "original_name": job.get("original_name", ""),
        "corners": [[round(float(x), 3), round(float(y), 3)] for x, y in corners],
        "confidence": float(confidence),
        "method": "local-perspective-opencv",
        "camera_hole_repair": "opencv-inpaint",
    })
    artwork = Artwork(
        artwork_id=artwork_id,
        title=(Path(job.get("original_name", "")).stem or "手机壳印花提取")[:36],
        prompt="手机壳印花本地提取与透视校正",
        profile_id="local-case-extraction",
        model="local-opencv",
        template="UV Apple iPhone 17 Pro Max · 天眼阶梯",
        style="手机壳印花提取",
        palette=[],
        placement="满版",
        created_at=datetime.now().isoformat(timespec="seconds"),
        image_path=str(image_path),
        source_type="case_extraction",
        validation_status="passed",
        customer_intake_id=job["intake_id"],
        render_mode="direct",
        composition_check=check_direct_artwork_format(extracted),
        reference_name=job.get("original_name", ""),
    )
    _save_artwork(artwork)
    _case_extraction_update(job["job_id"], artwork_id=artwork_id)
    return artwork


def _run_case_extraction_job(job_id: str, corners=None) -> None:
    with JOBS_LOCK:
        initial = dict(JOBS.get(job_id) or {})
    if not initial:
        return
    folder = _case_extraction_folder(initial["intake_id"])
    try:
        _case_extraction_update(job_id, status="running", stage="detecting", progress=8, message="正在识别手机壳印花区域。")
        with Image.open(folder / "original_normalized.png") as source_image:
            source = ImageOps.exif_transpose(source_image).convert("RGBA")
        try:
            detected, confidence = detect_case_surface(source, corners)
        except ValueError:
            if corners is not None:
                raise
            detected, confidence = (), 0.0
        normalized_corners = [[round(float(x), 3), round(float(y), 3)] for x, y in detected]
        if confidence < CASE_SURFACE_AUTO_CONFIDENCE:
            _case_extraction_update(
                job_id, status="needs_correction", stage="needs_correction",
                corners=normalized_corners, confidence=float(confidence),
                message="壳面边缘识别不确定。请把四个角拖到印花内边缘，再点「重新提取」。",
            )
            return
        _case_extraction_update(job_id, corners=normalized_corners, confidence=float(confidence), stage="extracting", progress=35, message="正在透视校正并修复镜头孔与遮挡区域。")
        extracted = extract_case_print(source, detected, (COMPOSITION_WIDTH, COMPOSITION_HEIGHT))
        extracted.save(folder / "extracted.png", format="PNG")
        artwork = _create_case_extraction_artwork({**initial, "corners": normalized_corners}, extracted, detected, confidence)
        _case_extraction_update(job_id, status="running", stage="rendering_previews", progress=70, artwork_id=artwork.artwork_id, message="印花已提取，正在生成 8 张商品场景预览。")
        preview_errors = []
        for index in range(1, 9):
            try:
                _render_artwork_scene(artwork, index)
            except Exception as exc:
                preview_errors.append({"index": index, "message": str(exc)})
        _case_extraction_update(job_id, status="succeeded", stage="complete", progress=100, artwork_id=artwork.artwork_id, preview_errors=preview_errors, message="手机壳印花提取完成，作品已加入作品列表。" if not preview_errors else "印花已提取，但部分场景预览失败。", completed_at=datetime.now().isoformat(timespec="seconds"))
    except Exception as exc:
        _case_extraction_update(job_id, status="failed", stage="failed", progress=100, message=str(exc)[:800], diagnostics={"error": str(exc)[:800]}, completed_at=datetime.now().isoformat(timespec="seconds"))


def _run_queued_case_extraction(job: dict[str, Any], corners) -> None:
    job_id = job["job_id"]
    account = ACCOUNT.get()
    try:
        if account:
            if accounts().job(account["id"], job_id)["status"] != "queued":
                return
            try:
                _verify_job_active()
            except HTTPException as exc:
                _case_extraction_update(job_id, status="cancelled", stage="cancelled", message=exc.detail)
                return
        _run_case_extraction_job(job_id, corners)
    finally:
        with JOBS_LOCK:
            if JOBS.get(job_id) is job:
                JOBS.pop(job_id)


def _queue_case_extraction(job: dict[str, Any]) -> None:
    account = ACCOUNT.get()
    with JOBS_LOCK:
        if account:
            accounts().submit(account["id"], job, 0, _job_billing())
        JOBS[job["job_id"]] = job
        _case_extraction_state(job["intake_id"], job)
    BACKUP_GATE.submit(GENERATION_EXECUTOR, copy_context().run, _run_queued_case_extraction, job, None)


def _customer_repair_prompt(description: str, attempt: int, validation: dict[str, Any] | None) -> str:
    prompt = (
        "Edit the supplied phone-case artwork canvas. Preserve the customer's main subject identity and recognizable details. "
        "Keep the complete subject inside the protected opaque mask and inside the yellow safe area. "
        "The subject must remain no wider than 70% and no taller than 35% of the 1132x2264 portrait canvas. "
        "Keep the top 35% free of important subject details for the camera cutout. "
        "Extend or harmonize only the editable background to every canvas edge. Do not add a phone case, camera holes, logos, text, or watermark."
    )
    if description:
        prompt += f" Customer direction: {description[:1200]}"
    if attempt > 1 and validation:
        prompt += (
            " The previous result failed automatic safe-area validation. "
            f"Measured subject bounds: {validation.get('subject_bounds')}; "
            f"subject pixels outside safe area: {validation.get('outside_safe_ratio', 0):.3%}; "
            f"size limit passed: {validation.get('within_size_cap')}. "
            "Make the complete subject smaller and keep it centered in the lower safe zone."
        )
    return prompt


def _run_customer_image_job(
    job_id: str,
    repair_profile: RepairProfile,
    api_key: str,
) -> None:
    with JOBS_LOCK:
        initial_job = dict(JOBS[job_id])
    intake_id = initial_job["intake_id"]
    intake_folder = _customer_intake_folder(intake_id)
    spent = 0.0
    attempt_log: list[dict[str, Any]] = []
    current_validation: dict[str, Any] = {}
    try:
        _verify_job_active()
        source_path = intake_folder / "original_normalized.png"
        with Image.open(source_path) as source_image:
            source = ImageOps.exif_transpose(source_image).convert("RGBA")
        _customer_job_update(
            job_id,
            status="running",
            stage="segmenting",
            progress=5,
            message="正在识别并分割主体。",
        )
        subject_mask, subject_bounds, confidence = segment_customer_subject(source)
        prepared, keep_mask = compose_customer_subject(source, subject_mask, subject_bounds)
        prepared.save(intake_folder / "prepared.png", format="PNG")
        keep_mask.save(intake_folder / "keep_subject_mask.png", format="PNG")

        current_image = prepared
        estimated_cost = float(repair_profile.estimated_cost_rmb)
        maximum_cost = repair_profile.max_cost_rmb or estimated_cost
        attempt = 0
        passed = False
        final_validation: dict[str, Any] = {
            "initial_subject_bounds": list(subject_bounds),
            "initial_subject_coverage": confidence,
        }
        while spent + maximum_cost <= CUSTOMER_IMAGE_BUDGET_RMB + 1e-9:
            attempt += 1
            _customer_job_update(
                job_id,
                status="running",
                stage="editing",
                attempt=attempt,
                progress=min(15 + attempt * 12, 75),
                spent_rmb=spent,
                attempt_log=attempt_log,
                message=f"正在修整背景并验证主体安全区，第 {attempt} 轮。",
            )
            round_prompt = _customer_repair_prompt(
                initial_job.get("description", ""),
                attempt,
                current_validation,
            )
            estimate = _start_charge(job_id, attempt, repair_profile, repair=True)
            reported_cost = None
            def record_cost(amount):
                nonlocal reported_cost
                reported_cost = amount
            try:
                options = {"report_cost": record_cost} if ACCOUNT.get() else {}
                candidate, actual_cost = edit_image(
                    repair_profile.base_url,
                    repair_profile.model,
                    api_key,
                    round_prompt,
                    current_image,
                    keep_mask,
                    **options,
                )
            except Exception as exc:
                failed_cost = reported_cost if reported_cost is not None else maximum_cost
                _settle_charge(job_id, attempt, reported_cost, estimate, failed=True)
                spent = round(spent + failed_cost, 6)
                attempt_log.append({
                    "attempt": attempt,
                    "status": "request_failed",
                    "message": _redact_customer_secret(str(exc), api_key)[:800],
                    "charged_cost_rmb": failed_cost,
                })
                raise

            _settle_charge(job_id, attempt, actual_cost, estimate)
            charged_cost = estimated_cost if actual_cost is None else actual_cost
            spent = round(spent + charged_cost, 6)
            candidate = fit_without_cropping(candidate, (COMPOSITION_WIDTH, COMPOSITION_HEIGHT))
            candidate.save(intake_folder / f"candidate_{attempt:02d}.png", format="PNG")
            try:
                passed, current_validation, candidate_subject_mask = validate_customer_image(candidate)
            except Exception as exc:
                passed = False
                current_validation = {"validation_error": str(exc)[:500]}
                candidate_subject_mask = keep_mask
            final_validation = {
                **current_validation,
                "initial_subject_bounds": list(subject_bounds),
                "initial_subject_coverage": confidence,
            }
            attempt_log.append({
                "attempt": attempt,
                "status": "passed" if passed else "validation_failed",
                "actual_cost_rmb": actual_cost,
                "charged_cost_rmb": charged_cost,
                "validation": current_validation,
            })
            _customer_job_update(
                job_id,
                attempt=attempt,
                spent_rmb=spent,
                attempt_log=attempt_log,
                validation=final_validation,
                progress=min(20 + attempt * 14, 82),
                stage="validating",
                message=(
                    "主体安全区检查通过，正在生成作品与 8 张场景图。"
                    if passed else "主体尚未完全进入安全区，将在预算内自动修整重试。"
                ),
            )
            enforced_ceiling = ACCOUNT.get() or repair_profile.max_cost_rmb is not None
            if not passed and enforced_ceiling and actual_cost is not None and actual_cost > maximum_cost:
                raise ValueError("服务商报告的费用超过单次最高费用，已停止重试。")
            if passed:
                break
            if spent + maximum_cost > CUSTOMER_IMAGE_BUDGET_RMB + 1e-9:
                break
            current_image = candidate
            keep_mask = candidate_subject_mask

        if not passed:
            if spent >= CUSTOMER_IMAGE_BUDGET_RMB:
                reason = f"已达到每张 ¥{CUSTOMER_IMAGE_BUDGET_RMB:.2f} 修整预算，主体仍未通过安全区校验。"
            else:
                reason = "剩余预算不足以再完成一轮修整，主体未通过安全区校验。"
            _customer_job_update(
                job_id,
                status="failed",
                stage="failed",
                progress=100,
                spent_rmb=spent,
                attempt_log=attempt_log,
                validation=final_validation,
                message=reason,
                completed_at=datetime.now().isoformat(timespec="seconds"),
            )
            return

        if spent > CUSTOMER_IMAGE_BUDGET_RMB + 1e-9:
            raise ValueError(
                f"修图接口报告费用 ¥{spent:.2f}，超过每张 ¥{CUSTOMER_IMAGE_BUDGET_RMB:.2f} 上限；结果保留但不允许导出。"
            )
        _customer_job_update(
            job_id,
            stage="rendering_previews",
            progress=85,
            spent_rmb=spent,
            attempt_log=attempt_log,
            validation=final_validation,
            message="安全区检查通过，正在生成印刷稿与 8 张样品图。",
        )
        output_art = fit_without_cropping(current_image, (COMPOSITION_WIDTH, COMPOSITION_HEIGHT))
        artwork = _create_customer_artwork(
            {**initial_job, "intake_id": intake_id, "spent_rmb": spent, "attempt": attempt, "attempt_log": attempt_log},
            output_art,
            repair_profile,
            final_validation,
        )
        preview_errors = []
        for index in range(1, 9):
            try:
                _render_artwork_scene(artwork, index)
            except Exception as exc:
                preview_errors.append({"index": index, "message": str(exc)})
        _customer_job_update(
            job_id,
            status="succeeded",
            stage="complete",
            progress=100,
            artwork_id=artwork.artwork_id,
            preview_errors=preview_errors,
            spent_rmb=spent,
            attempt=attempt,
            validation=final_validation,
            attempt_log=attempt_log,
            message=(
                "来图修整与安全区校验完成，作品可导出。"
                if not preview_errors else "来图修整通过，但部分场景预览失败。"
            ),
            completed_at=datetime.now().isoformat(timespec="seconds"),
        )
    except Exception as exc:
        _customer_job_update(
            job_id,
            status="failed",
            stage="failed",
            progress=100,
            spent_rmb=spent,
            attempt_log=attempt_log,
            validation=current_validation,
            message=_job_error(exc, api_key),
            completed_at=datetime.now().isoformat(timespec="seconds"),
        )


@app.get("/", response_class=HTMLResponse)
def index():
    return (WEB_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/api/auth/session")
def auth_session():
    account = ACCOUNT.get()
    public = accounts().public(account) if account else None
    if public and public["status"] not in {"active", "retrieval"}:
        public = None
    return {"enabled": account_mode(), "account": public, "service_urls": _permitted_services() if _member() else [],
            "temporary_http": public_origin() == TEMPORARY_HTTP_ORIGIN}


@app.post("/api/auth/login")
def auth_login(request: Request, response: Response, body: dict[str, Any]):
    email = email_address(body.get("email", ""))
    password = str(body.get("password", ""))
    if not 12 <= len(password) <= 128:
        raise HTTPException(401, "邮箱或密码错误。")
    previous = request.cookies.get(SESSION_COOKIE)
    token = accounts().login(email, password, request.client.host if request.client else "")
    if previous:
        accounts().logout(previous)
    response.set_cookie(SESSION_COOKIE, token, max_age=7 * 86400, httponly=True,
                        secure=request.url.scheme == "https", samesite="strict")
    return {"ok": True}


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        accounts().logout(token)
    response.delete_cookie(SESSION_COOKIE, httponly=True, secure=request.url.scheme == "https", samesite="strict")
    return {"ok": True}


@app.post("/api/auth/redeem")
def auth_redeem(body: dict[str, Any]):
    kind = body.get("kind")
    token = str(body.get("token", ""))
    if kind not in {"activate", "reset"} or not 32 <= len(token) <= 128:
        raise HTTPException(400, "链接格式无效。")
    accounts().redeem(token, str(body.get("password", "")), kind)
    return {"ok": True}


@app.get("/api/account/usage")
def account_usage():
    user = ACCOUNT.get()
    if not user:
        raise HTTPException(404, "账号功能未启用。")
    return accounts().member_usage(user["id"])


def _member_settings(body):
    billing = body.get("billing", "shared")
    daily = body.get("daily_limit", 10)
    allowed = body.get("allowed_models", [])
    if billing not in {"shared", "own"} or type(daily) is not int or not 0 <= daily <= 10000:
        raise HTTPException(400, "请选择付费方式，并填写每日任务上限。")
    if not isinstance(allowed, list) or any(not isinstance(item, str) for item in allowed):
        raise HTTPException(400, "共享模型列表无效。")
    configured = {item["profile_id"] for item in _settings()["profiles"]}
    if not set(allowed) <= configured:
        raise HTTPException(400, "共享模型已变更，请刷新后重试。")
    return billing, daily, money(body.get("budget_rmb", 10)), json.dumps(sorted(set(allowed))), bool(body.get("shared_repair"))


def _invite_url(request, token, kind):
    origin = public_origin() or str(request.base_url)
    return {"url": f"{origin.rstrip('/')}/#{kind}={token}"}


def _account_cutoff(value):
    try:
        cutoff = int(datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=BEIJING).timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        raise HTTPException(400, "请填写北京时间截止时间。")
    if cutoff <= now():
        raise HTTPException(400, "截止时间应晚于现在。")
    return cutoff


@app.get("/api/admin/accounts")
def list_accounts():
    return accounts().members()


@app.get("/api/admin/accounts/{account_id}/usage")
def admin_usage(account_id: str):
    return accounts().member_usage(account_id)


@app.post("/api/admin/accounts")
def invite_account(request: Request, body: dict[str, Any]):
    email = email_address(body.get("email", ""))
    duration = body.get("duration_days", 7)
    cutoff = None
    if duration is None:
        cutoff = _account_cutoff(body.get("cutoff_beijing"))
    elif type(duration) is not int or duration not in {7, 30}:
        raise HTTPException(400, "请选择 7 天、30 天或指定截止时间。")
    billing, daily, budget, allowed, repair = _member_settings(body)
    token = accounts().invite(email, duration, cutoff, billing, daily, budget, json.loads(allowed), repair)
    return _invite_url(request, token, "activate")


@app.post("/api/admin/accounts/{account_id}/{action}")
def manage_account(request: Request, account_id: str, action: str, body: dict[str, Any]):
    values = None
    if action == "settings":
        values = _member_settings(body)
    elif action == "renew":
        values = body.get("days")
        if type(values) is not int or not 1 <= values <= 3650:
            raise HTTPException(400, "续期天数须为 1 至 3650 天。")
    elif action == "deadline":
        duration = body.get("duration_days")
        if duration is not None and (type(duration) is not int or duration not in {7, 30}):
            raise HTTPException(400, "请选择有效期。")
        if duration is not None and accounts().member_usage(account_id)["status"] != "invited":
            raise HTTPException(400, "已激活的账号请使用指定截止时间或续期。")
        values = (duration, _account_cutoff(body.get("cutoff_beijing")) if duration is None else None)
    elif action not in {"invite", "reset", "disable", "enable"}:
        raise HTTPException(404, "未知的账号操作。")
    with JOBS_LOCK:
        old = accounts().member_usage(account_id) if action == "settings" else None
        token = accounts().change_member(account_id, action, values)
        if action == "disable" or (old and old["billing"] != values[0]):
            accounts().cancel_waiting(account_id)
    if token:
        return _invite_url(request, token, "activate" if action == "invite" else "reset")
    return {"ok": True}


@app.get("/api/health")
def health():
    return {"ok": True, "app": APP_NAME}


@app.get("/api/providers")
def providers():
    return [
        {"id": provider_id, "label": PROVIDER_LABELS.get(provider_id, provider_id), **option}
        for provider_id, option in PROVIDER_OPTIONS.items()
    ]


@app.get("/api/models")
def list_models():
    settings = _settings()
    return {"profiles": _profiles_public(settings), "active_profile": settings.get("active_profile", "")}


@app.put("/api/models")
@_serialize_settings
def save_models(body: dict[str, Any]):
    _require_model_write()
    raw_profiles = body.get("profiles")
    if not isinstance(raw_profiles, list):
        raise HTTPException(status_code=400, detail="配置列表格式无效。")
    previous = _settings()
    previous_profiles = {item["profile_id"]: item for item in previous.get("profiles", [])}
    previous_ids = set(previous_profiles)
    saved_profiles = []
    seen_ids = set()
    for raw in raw_profiles:
        provider_type = raw.get("provider_type")
        if provider_type not in PROVIDER_OPTIONS:
            raise HTTPException(status_code=400, detail="请选择支持的接口类型。")
        profile_id = _profile_id(raw.get("profile_id"))
        if profile_id in seen_ids:
            raise HTTPException(status_code=400, detail="配置编号重复。")
        seen_ids.add(profile_id)
        name = str(raw.get("name", "")).strip()
        base_url = str(raw.get("base_url", "")).strip().rstrip("/")
        model = str(raw.get("model", "")).strip()
        if not name or not base_url or not model:
            raise HTTPException(status_code=400, detail="每套配置都需要名称、API 地址和模型 ID。")
        if urlparse(base_url).scheme not in {"http", "https"} or not urlparse(base_url).netloc:
            raise HTTPException(status_code=400, detail=f"配置“{name}”的 API 地址无效。")
        _service_url(base_url)
        estimate, ceiling = _configured_costs(raw)
        api_key = str(raw.get("api_key", "")).strip()
        if api_key:
            _set_api_key(profile_id, api_key)
        prior = previous_profiles.get(profile_id)
        profile = ModelProfile(profile_id, name, base_url, model, provider_type, estimate, ceiling,
                               revision=prior.get("revision", "") if prior else "")
        if api_key or asdict(profile) != prior:
            profile.revision = uuid.uuid4().hex
        saved_profiles.append(asdict(profile))
    active_profile = str(body.get("active_profile", ""))
    if active_profile not in seen_ids:
        active_profile = saved_profiles[0]["profile_id"] if saved_profiles else ""
    data = {**previous, "profiles": saved_profiles, "active_profile": active_profile}
    save_json(_settings_path(), data)
    for removed_id in previous_ids - seen_ids:
        _delete_api_key(removed_id)
    return {"profiles": _profiles_public(data), "active_profile": active_profile}


@app.put("/api/models/active")
@_serialize_settings
def set_active_model(body: dict[str, Any]):
    profile_id = str(body.get("profile_id", ""))
    settings = _settings()
    if profile_id and not any(item.get("profile_id") == profile_id for item in settings.get("profiles", [])):
        raise HTTPException(status_code=404, detail="模型配置不存在。")
    settings["active_profile"] = profile_id
    if _job_billing() == "shared":
        save_json(_settings_path().with_name("shared_selection.json"), {"active_profile": profile_id})
    else:
        save_json(_settings_path(), settings)
    return {"active_profile": profile_id}


@app.post("/api/models/test")
def test_model_connection(body: dict[str, Any]):
    _require_model_write()
    profile = _profile(str(body.get("profile_id", "")))
    api_key = _get_api_key(profile.profile_id)
    if not api_key:
        raise HTTPException(status_code=400, detail="请先保存 API Key。")
    try:
        response = _fetch_model_catalog(profile, api_key)
    except requests.RequestException as exc:
        return {"ok": False, "message": f"无法访问模型目录：{exc}"}
    if not response.ok:
        if response.status_code in {404, 405, 501}:
            return {"ok": False, "message": f"服务可访问，但未提供兼容的模型列表接口（HTTP {response.status_code}）。"}
        return {"ok": False, "message": format_api_error(response)}
    try:
        payload = response.json()
    except ValueError:
        return {"ok": False, "message": "服务可访问，但模型列表返回格式不是 JSON。"}
    models = payload.get("data", []) if isinstance(payload, dict) else []
    found = any(isinstance(item, dict) and item.get("id") == profile.model for item in models)
    if not found:
        return {"ok": False, "message": f"地址与鉴权可访问，但目录中未找到模型 ID {profile.model}。此测试没有生成图片。"}
    return {"ok": True, "message": "连接成功，当前模型可在目录中找到。此测试没有生成图片。"}


@app.get("/api/repair-model")
def get_repair_model():
    return {"profile": _public_repair_profile(_repair_profile())}


@app.put("/api/repair-model")
@_serialize_settings
def save_repair_model(body: dict[str, Any]):
    _require_model_write()
    previous_settings = _settings()
    previous = _repair_profile(previous_settings)
    if body.get("enabled") is False:
        if previous:
            _delete_api_key(_repair_key_id(previous.profile_id))
        updated = {key: value for key, value in previous_settings.items() if key != "repair_profile"}
        save_json(_settings_path(), updated)
        return {"profile": None}

    profile_id = _profile_id(body.get("profile_id") or (previous.profile_id if previous else None))
    name = str(body.get("name", "")).strip()
    base_url = str(body.get("base_url", "")).strip().rstrip("/")
    model = str(body.get("model", "")).strip()
    estimated_cost, ceiling = _configured_costs(body, CUSTOMER_IMAGE_BUDGET_RMB, required=True)
    if not name or not base_url or not model:
        raise HTTPException(status_code=400, detail="修图模型需要名称、API 地址和模型 ID。")
    parsed_url = urlparse(base_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        raise HTTPException(status_code=400, detail="修图模型 API 地址无效。")
    _service_url(base_url)
    if not 0 < estimated_cost <= CUSTOMER_IMAGE_BUDGET_RMB:
        raise HTTPException(
            status_code=400,
            detail=f"单次修图估价必须大于 ¥0 且不高于每张 ¥{CUSTOMER_IMAGE_BUDGET_RMB:.2f} 预算。",
        )
    api_key = str(body.get("api_key", "")).strip()
    if api_key:
        _set_api_key(_repair_key_id(profile_id), api_key)
    elif previous is None and not _get_api_key(_repair_key_id(profile_id)):
        raise HTTPException(status_code=400, detail="请填写修图模型 API Key。")
    profile = RepairProfile(profile_id, name, base_url, model, estimated_cost, ceiling)
    updated = {**previous_settings, "repair_profile": asdict(profile)}
    save_json(_settings_path(), updated)
    if previous and previous.profile_id != profile_id:
        _delete_api_key(_repair_key_id(previous.profile_id))
    return {"profile": _public_repair_profile(profile)}


@app.post("/api/repair-model/test")
def test_repair_model():
    _require_model_write()
    profile = _repair_profile()
    if profile is None:
        raise HTTPException(status_code=400, detail="请先保存修图模型配置。")
    api_key = _get_api_key(_repair_key_id(profile.profile_id))
    if not api_key:
        raise HTTPException(status_code=400, detail="请先保存修图模型 API Key。")
    model_profile = ModelProfile(
        profile.profile_id,
        profile.name,
        profile.base_url,
        profile.model,
        "openai_images",
    )
    try:
        catalog = _fetch_model_catalog(model_profile, api_key)
    except requests.RequestException as exc:
        return {"ok": False, "message": f"无法访问模型目录：{exc}"}
    if not catalog.ok:
        if catalog.status_code in {404, 405, 501}:
            return {"ok": False, "message": f"服务未提供兼容模型目录（HTTP {catalog.status_code}）。"}
        return {"ok": False, "message": format_api_error(catalog)}
    try:
        payload = catalog.json()
    except ValueError:
        return {"ok": False, "message": "模型目录返回的不是 JSON。"}
    models = payload.get("data", []) if isinstance(payload, dict) else []
    if not any(isinstance(item, dict) and item.get("id") == profile.model for item in models):
        return {"ok": False, "message": f"模型目录中未找到 {profile.model}。未发送图片，也未产生费用。"}
    route_ok, route_message = probe_image_edit_endpoint(profile.base_url, api_key)
    return {
        "ok": route_ok,
        "message": f"模型目录可访问。{route_message} 此测试没有发送图片或产生修图费用。",
    }


@app.post("/api/customer-images")
async def create_customer_image(
    file: UploadFile = File(...),
    description: str = Form(""),
):
    repair_profile = _repair_profile()
    if repair_profile is None:
        raise HTTPException(status_code=400, detail="请先在模型配置中保存独立修图模型。")
    api_key = _get_api_key(_repair_key_id(repair_profile.profile_id))
    if not api_key:
        raise HTTPException(status_code=400, detail="请先保存修图模型 API Key。")
    if repair_profile.estimated_cost_rmb > CUSTOMER_IMAGE_BUDGET_RMB:
        raise HTTPException(
            status_code=400,
            detail=f"修图模型单次估价高于每张 ¥{CUSTOMER_IMAGE_BUDGET_RMB:.2f} 上限，无法启动自动修整。",
        )

    contents = await file.read(CUSTOMER_IMAGE_MAX_BYTES + 1)
    await file.close()
    if len(contents) > CUSTOMER_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="来图文件超过 20 MB 上限。")
    try:
        with Image.open(io.BytesIO(contents)) as probe:
            image_format = (probe.format or "").upper()
            width, height = probe.size
            if image_format not in CUSTOMER_IMAGE_FORMATS:
                raise HTTPException(status_code=415, detail="仅支持 JPEG、PNG、WebP 或 TIFF 图片。")
            if width < 64 or height < 64 or width * height > CUSTOMER_IMAGE_MAX_PIXELS:
                raise HTTPException(status_code=413, detail="图片尺寸须至少为 64 × 64，且不超过 3000 万像素。")
            probe.verify()
        with Image.open(io.BytesIO(contents)) as source:
            normalized = _normalize_customer_image(source)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无法读取客户图片：{exc}") from exc

    intake_id = uuid.uuid4().hex
    folder = _customer_intake_folder(intake_id)
    extension = CUSTOMER_IMAGE_FORMATS[image_format]
    original_name = Path(file.filename or f"customer-image{extension}").name[:180]
    prompt = str(description).strip()[:1200]
    job_id = uuid.uuid4().hex
    job = {
        "job_id": job_id,
        "job_type": "customer_image",
        "intake_id": intake_id,
        "title": f"客户来图 · {Path(original_name).stem[:28]}",
        "status": "queued",
        "stage": "queued",
        "progress": 0,
        "message": "来图已保存，等待主体识别。",
        "artwork_id": "",
        "preview_errors": [],
        "attempt": 0,
        "spent_rmb": 0.0,
        "budget_rmb": CUSTOMER_IMAGE_BUDGET_RMB,
        "attempt_log": [],
        "validation": {},
        "original_name": original_name,
        "description": prompt,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    def save_intake():
        folder.mkdir(parents=True, exist_ok=False)
        (folder / "original_upload").write_bytes(contents)
        normalized.save(folder / "original_normalized.png", format="PNG")
        _customer_intake_state(intake_id, job)

    _queue_job(job, repair_profile, _run_customer_image_job, repair_profile, api_key, prepare=save_intake)
    return {"job_id": job_id, "intake_id": intake_id, "status": "queued"}


@app.get("/api/customer-images/{intake_id}")
def get_customer_image_processing(intake_id: str):
    path = _customer_intake_folder(intake_id) / "processing.json"
    data = load_json(path, None)
    if not isinstance(data, dict):
        raise HTTPException(status_code=404, detail="来图处理记录不存在。")
    account = ACCOUNT.get()
    if account and data.get("job_id"):
        job = accounts().job(account["id"], data["job_id"])
        if job["status"] in {"cancelled", "failed"} and data["status"] in {"queued", "running"}:
            data.update(status=job["status"], stage=job["stage"], message=job["message"])
    return data


def _public_case_extraction(job: dict[str, Any]) -> dict[str, Any]:
    intake_id = str(job.get("intake_id", ""))
    folder = _case_extraction_folder(intake_id)
    value = dict(job)
    value["job_id"] = str(job.get("job_id", ""))
    value["source_url"] = f"/api/case-extractions/{intake_id}/source"
    try:
        with Image.open(folder / "original_normalized.png") as source:
            value["source_size"] = [source.width, source.height]
    except OSError:
        value["source_size"] = []
    if value.get("artwork_id"):
        value["result_url"] = f"/api/artworks/{value['artwork_id']}/image"
    elif (folder / "extracted.png").is_file():
        value["result_url"] = f"/api/case-extractions/{intake_id}/result"
    return value


@app.post("/api/case-extractions")
async def create_case_extraction(file: UploadFile = File(...)):
    contents = await file.read(CUSTOMER_IMAGE_MAX_BYTES + 1)
    await file.close()
    if len(contents) > CUSTOMER_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="手机壳照片超过 20 MB 限制。")
    try:
        with Image.open(io.BytesIO(contents)) as probe:
            image_format = (probe.format or "").upper()
            width, height = probe.size
            if image_format not in CUSTOMER_IMAGE_FORMATS:
                raise HTTPException(status_code=415, detail="只支持 JPEG、PNG、WebP 或 TIFF 图片。")
            if width < 64 or height < 64 or width * height > CUSTOMER_IMAGE_MAX_PIXELS:
                raise HTTPException(status_code=413, detail="图片至少为 64 × 64，且不得超过 3000 万像素。")
            probe.verify()
        with Image.open(io.BytesIO(contents)) as source:
            normalized = _normalize_customer_image(source)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无法读取手机壳照片：{exc}") from exc
    intake_id = uuid.uuid4().hex
    job_id = uuid.uuid4().hex
    original_name = Path(file.filename or "case-extraction.png").name[:180]
    folder = _case_extraction_folder(intake_id)
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "original_upload").write_bytes(contents)
    normalized.save(folder / "original_normalized.png", format="PNG")
    job = {
        "job_id": job_id, "job_type": "case_extraction", "intake_id": intake_id,
        "account_id": ACCOUNT.get()["id"] if ACCOUNT.get() else "local",
        "original_name": original_name, "status": "queued", "stage": "queued",
        "progress": 0, "message": "原图已保存，等待本地识别。", "corners": [],
        "confidence": 0.0, "diagnostics": {}, "artwork_id": "", "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    _queue_case_extraction(job)
    return _public_case_extraction(job)


@app.get("/api/case-extractions/{intake_id}")
def get_case_extraction(intake_id: str):
    folder = _case_extraction_folder(intake_id)
    account_id = ACCOUNT.get()["id"] if ACCOUNT.get() else "local"
    with JOBS_LOCK:
        job = next((dict(item) for item in JOBS.values() if item.get("intake_id") == intake_id and item.get("job_type") == "case_extraction" and item.get("account_id", "local") == account_id), None)
    if job is None:
        job = load_json(folder / "processing.json", None)
    if isinstance(job, dict) and job.get("account_id", "local") != account_id:
        job = None
    if account_id != "local" and isinstance(job, dict) and job.get("job_id"):
        try:
            job = accounts().job(account_id, job["job_id"])
        except HTTPException:
            job = None
    if not isinstance(job, dict):
        raise HTTPException(status_code=404, detail="提取任务不存在。")
    return _public_case_extraction(job)


@app.put("/api/case-extractions/{intake_id}/corners")
def retry_case_extraction(intake_id: str, body: dict[str, Any]):
    folder = _require_case_extraction_owner(intake_id)
    corners = body.get("corners")
    if not isinstance(corners, list) or len(corners) != 4:
        raise HTTPException(status_code=400, detail="需要提供四个角点。")
    try:
        with Image.open(folder / "original_normalized.png") as source:
            parsed = validate_case_corners(corners, source.size).tolist()
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=400, detail="四角无效。请把角点放在照片内，并沿壳面边缘依次排列。") from exc
    account = ACCOUNT.get()
    with JOBS_LOCK:
        job = load_json(folder / "processing.json", {})
        if account:
            _verify_job_active()
            job = accounts().job(account["id"], job["job_id"])
        else:
            job = dict(JOBS.get(job["job_id"], job))
        if job.get("status") not in {"needs_correction", "failed"}:
            raise HTTPException(status_code=409, detail="当前任务不能重新提交角点。")
        job.update(status="queued", stage="queued", progress=0, message="已收到校正角点，等待重新提取。",
                   corners=parsed, diagnostics={}, completed_at="")
        _case_extraction_state(intake_id, job)
        if account:
            accounts().save_job(job)
        JOBS[job["job_id"]] = job
    BACKUP_GATE.submit(GENERATION_EXECUTOR, copy_context().run, _run_queued_case_extraction, job, parsed)
    return _public_case_extraction(job)


@app.get("/api/case-extractions/{intake_id}/source")
def case_extraction_source(intake_id: str):
    folder = _require_case_extraction_owner(intake_id)
    path = folder / "original_normalized.png"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="原始照片不存在。")
    return FileResponse(path, media_type="image/png")


@app.get("/api/case-extractions/{intake_id}/result")
def case_extraction_result(intake_id: str):
    folder = _require_case_extraction_owner(intake_id)
    path = folder / "extracted.png"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="提取结果尚未生成。")
    return FileResponse(path, media_type="image/png")


@app.get("/api/templates")
def templates():
    scenes = ensure_scenes()
    available = len(scenes) == 8 and len(load_calibrations()) == 8
    return {
        "template": "UV Apple iPhone 17 Pro Max · 天眼阶梯",
        "width_px": PRINT_WIDTH,
        "height_px": PRINT_HEIGHT,
        "dpi": PRINT_DPI,
        "composition_canvas": {"width_px": 1132, "height_px": 2264, "aspect_ratio": "1:2"},
        "printable_area": {"source": "vendor-reference-estimate", "mask_available": True},
        "renderer_version": RENDERER_VERSION,
        "source_psd": ASSET_PSD.name,
        "scenes": [
            {
                "index": index,
                "name": SCENE_NAMES[index - 1],
                "available": available,
                "url": f"/api/scenes/{index}.png?v={_scene_file_version(scenes[index - 1])}",
                "thumbnail_url": f"/api/scenes/{index}.webp?v={DISPLAY_VERSION}-{_scene_file_version(scenes[index - 1])}",
            }
            for index in range(1, 9)
        ],
        "styles": STYLE_OPTIONS,
        "placements": PLACEMENT_OPTIONS,
        "design_options": design_options(),
    }


def _design_owner():
    account = ACCOUNT.get()
    return account["id"] if account else "local"


def _reference_recipe():
    return f"{REFERENCE_VERSION}:pillow-{Image.__version__}"


def _design_references(value):
    if not isinstance(value, list) or len(value) > 2000:
        raise ValueError("参考图列表无效。")
    items = {}
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError("参考图标识无效。")
        submission, _ = _reference_submission(str(entry.get("submission_id", "")))
        sha = entry.get("sha256", "")
        artwork_id = entry.get("artwork_id", "")
        if (submission in items or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)
                or not isinstance(artwork_id, str) or (artwork_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", artwork_id))):
            raise ValueError("参考图内容摘要、作品编号或提交编号无效。")
        items[submission] = {"sha256": sha, "artwork_id": artwork_id}
    return items


def _design_model_spec(profile, reference):
    size = direct_generation_size(profile.provider_type, profile.model)
    if size is None or reference and not supports_reference_image(profile.provider_type, profile.model):
        raise HTTPException(422, "当前模型不支持所选的整幅直出方式。")
    payload = build_request_payload(profile.provider_type, profile.model, "", output_size=size)
    return {"profile_id": profile.profile_id, "model_id": profile.model,
            "config_revision": design_digest(asdict(profile)),
            "provider": profile.provider_type, "output_size": size,
            "parameters": {key: value for key, value in payload.items() if key not in {"prompt", "messages"}},
            "prompt_field": "messages" if "messages" in payload else "prompt",
            "references_per_request": int(reference)}


def _design_preview(body):
    try:
        references = _design_references(body.get("references", []))
        profile = _profile(str(body.get("profile_id", "")))
        compiled = compile_plan(body.get("prompt", ""), body.get("send_description"), body.get("design_plan"),
                                reference=bool(references), model=profile.model)
        batch_previews = []
        batch_assignments = {}
        batch_variants = {}
        if compiled["plan"]["style_mode"] == "batch":
            plan = compiled["plan"]
            candidates = plan["style_ids"] or list(DESIGN_PRESETS["styles"])
            seed = plan["random_seed"] or design_digest({
                "references": list(references), "description": compiled["send_description"],
                "style_ids": candidates, "preset_version": DESIGN_PRESETS["version"],
            })
            assignments = assign_batch_styles(candidates, list(references), seed, plan["palette_direction"])
            compiled["plan"]["random_seed"] = seed
            for assignment in assignments:
                item_plan = {
                    **{key: value for key, value in plan.items() if key != "style_configs"},
                    "style_ids": assignment["style_ids"],
                    "style_mode": "single",
                    "palette_direction": assignment["palette_direction"],
                    "selection_method": "batch",
                    "random_seed": seed,
                }
                variant_key = design_digest({
                    "style_ids": item_plan["style_ids"],
                    "palette_direction": item_plan["palette_direction"],
                })
                variant = batch_variants.get(variant_key)
                if variant is None:
                    variant = compile_plan(
                        compiled["raw_description"], compiled["send_description"], item_plan,
                        reference=True, model=profile.model,
                    )
                    batch_variants[variant_key] = {key: variant[key] for key in (
                        "raw_description", "send_description", "plan", "prompt", "rule_version",
                        "preset_version", "prompt_chars", "can_generate",
                    )}
                reference_id = assignment["reference_id"]
                batch_assignments[reference_id] = variant_key
                batch_previews.append({
                    **assignment,
                    "variant_key": variant_key,
                    "prompt": variant["prompt"],
                    "prompt_chars": variant["prompt_chars"],
                    "can_generate": variant["can_generate"],
                })
            first_variant = batch_variants[batch_assignments[assignments[0]["reference_id"]]]
            compiled.update(
                prompt=first_variant["prompt"],
                prompt_chars=max(item["prompt_chars"] for item in batch_previews),
                can_generate=all(item["can_generate"] for item in batch_previews),
            )
        snapshot = {key: compiled[key] for key in ("raw_description", "send_description", "plan", "prompt",
                                                    "rule_version", "preset_version")}
        snapshot.update(model=_design_model_spec(profile, bool(references)),
                        references=references, reference_order=list(references),
                        reference_recipe=_reference_recipe() if references else None)
        if batch_previews:
            snapshot.update(batch_assignments=batch_assignments, batch_variants=batch_variants)
        return {**compiled, "batch_previews": batch_previews,
                "snapshot": snapshot, "fingerprint": design_digest(snapshot)}
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc


def _design_confirmation_path(confirmation_id):
    if not isinstance(confirmation_id, str) or not re.fullmatch(r"[a-f0-9]{32}", confirmation_id):
        raise HTTPException(409, detail={"code": "design_changed", "message": "请重新确认设计方案。"})
    return _scoped(USER_DIR) / "design_confirmations" / f"{confirmation_id}.json"


def _design_changed():
    return HTTPException(409, detail={"code": "design_changed", "message": "方案、模型或参考图已变化，请重新确认。"})


@app.post("/api/design-confirmations")
def confirm_design(body: dict[str, Any]):
    result = _design_preview(body)
    if not result["can_generate"]:
        raise HTTPException(422, "提示词超出模型字符上限，请先修改发送描述。")
    if result["fingerprint"] != body.get("fingerprint"):
        raise _design_changed()
    confirmation_id = uuid.uuid4().hex
    save_json(_design_confirmation_path(confirmation_id),
              {"owner": _design_owner(), "fingerprint": result["fingerprint"], "snapshot": result["snapshot"]})
    return {"confirmation_id": confirmation_id, "fingerprint": result["fingerprint"]}


def _confirmed_design(confirmation_id, profile, submission_id, reference, reference_id, retry_of=""):
    record = load_json(_design_confirmation_path(confirmation_id), {})
    if not isinstance(record, dict) or record.get("owner") != _design_owner():
        raise _design_changed()
    snapshot = record.get("snapshot", {})
    if (design_digest(snapshot) != record.get("fingerprint") or snapshot.get("rule_version") != DESIGN_RULE_VERSION
            or snapshot.get("preset_version") != DESIGN_PRESETS["version"]
            or snapshot.get("model") != _design_model_spec(profile, reference)):
        raise _design_changed()
    refs = snapshot["references"]
    item_id = submission_id
    if reference and retry_of and item_id not in refs:
        _, previous_job = _reference_submission(retry_of)
        with JOBS_LOCK:
            previous = _find_generation_job_unlocked(previous_job)
        if (not previous or previous.get("status") != "failed"
                or previous.get("design_confirmation") != confirmation_id):
            raise _design_changed()
        item_id = previous.get("design_reference_id")
    if (bool(refs) != reference or (reference and (item_id not in refs
            or refs[item_id]["artwork_id"] != reference_id
            or snapshot["reference_recipe"] != _reference_recipe()))):
        raise _design_changed()
    return record, item_id


def _confirmed_design_item(record, item_id):
    snapshot = record["snapshot"]
    if not snapshot.get("batch_assignments"):
        return {key: snapshot[key] for key in ("raw_description", "send_description", "plan", "prompt",
                                                "rule_version", "preset_version")}
    variant_key = snapshot["batch_assignments"].get(item_id)
    item = snapshot.get("batch_variants", {}).get(variant_key)
    if not isinstance(item, dict):
        raise _design_changed()
    return {key: item[key] for key in ("raw_description", "send_description", "plan", "prompt",
                                       "rule_version", "preset_version")}


@app.post("/api/prompt-preview")
def prompt_preview(body: dict[str, Any]):
    if "design_plan" in body:
        return _design_preview(body)
    prompt = str(body.get("prompt", "")).strip()
    style = body.get("style")
    placement = body.get("placement")
    reference = body.get("reference") is True
    if not prompt and not reference:
        raise HTTPException(status_code=400, detail="请先填写图案描述。")
    if style not in STYLE_OPTIONS or placement not in PLACEMENT_OPTIONS:
        raise HTTPException(status_code=400, detail="绘画方式或构图区域不受支持。")
    profile_id = str(body.get("profile_id", "")).strip()
    model = _profile(profile_id).model if profile_id else str(body.get("model", "")).strip()[:200]
    return {"prompt": _direct_prompt(prompt, style, placement, model, reference=reference)}


def _direct_prompt(prompt: str, style: str, placement: str, model: str, *, reference: bool = False) -> str:
    try:
        return build_image_prompt(prompt, style, placement, model, direct=True, reference=reference)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/scenes/{index}.png")
def scene_image(index: int, request: Request):
    scenes = ensure_scenes()
    if index < 1 or index > len(scenes):
        raise HTTPException(status_code=404, detail="场景不存在。")
    return _preview_file(request, scenes[index - 1], "image/png", IMAGE_CACHE_CONTROL)


def _ensure_template_display(index: int) -> Path:
    scenes = ensure_scenes()
    if index < 1 or index > len(scenes):
        raise HTTPException(status_code=404, detail="场景不存在。")
    with _print_preview_lock(f"template-scene-{index}"):
        return _display_from_source(USER_DIR / "scene_display", f"scene_{index:02d}", scenes[index - 1])


@app.get("/api/scenes/{index}.webp")
async def template_display(index: int, request: Request):
    path = await _preview_work(_ensure_template_display, index)
    return _preview_file(request, path, "image/webp", IMAGE_CACHE_CONTROL)


@app.get("/api/template/overlay.png")
def template_overlay():
    output = io.BytesIO()
    _template_overlay().save(output, format="PNG")
    return Response(output.getvalue(), media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/api/draft")
def get_draft():
    return load_json(_scoped(USER_DIR) / "current_draft.json", {})


@app.put("/api/draft")
def save_draft(body: dict[str, Any]):
    allowed_styles = set(STYLE_OPTIONS)
    allowed_placements = set(PLACEMENT_OPTIONS)
    prompt = body.get("prompt", "")
    design_drafts = body.get("design_drafts", {})
    if (not isinstance(prompt, str) or len(prompt) > 8000 or not isinstance(design_drafts, dict)
            or len(json.dumps(design_drafts, ensure_ascii=False)) > 45000):
        raise HTTPException(422, "草稿超过大小限制，原文未截断。")
    value = {
        "prompt": prompt,
        "style": body.get("style") if body.get("style") in allowed_styles else STYLE_OPTIONS[0],
        "placement": body.get("placement") if body.get("placement") in allowed_placements else PLACEMENT_OPTIONS[0],
        "artwork_id": str(body.get("artwork_id", ""))[:100],
    }
    with SETTINGS_LOCK:
        if value["artwork_id"]:
            try:
                _load_artwork(value["artwork_id"])
            except HTTPException:
                value["artwork_id"] = ""
        path = _scoped(USER_DIR) / "current_draft.json"
        if "design_drafts" not in body:
            design_drafts = load_json(path, {}).get("design_drafts", {})
        if design_drafts:
            value["design_drafts"] = design_drafts
        save_json(path, value)
    return value


@app.get("/api/artworks")
def list_artworks():
    results = []
    exported_ids = _exported_artwork_ids()
    for artwork in _all_artworks():
        if artwork.artwork_id in exported_ids:
            continue
        try:
            results.append(_public_artwork(artwork))
        except FileNotFoundError:
            # A concurrent deletion can remove a project after the directory listing.
            continue
    return results


def _create_local_artwork(contents: bytes, filename: str) -> tuple[Artwork, list[dict[str, Any]]]:
    try:
        with Image.open(io.BytesIO(contents)) as probe:
            image_format = (probe.format or "").upper()
            width, height = probe.size
            if image_format not in CUSTOMER_IMAGE_FORMATS:
                raise HTTPException(status_code=415, detail="仅支持 JPEG、PNG、WebP 或 TIFF 图片。")
            if width < 64 or height < 64 or width * height > CUSTOMER_IMAGE_MAX_PIXELS:
                raise HTTPException(status_code=413, detail="图片尺寸须至少为 64 × 64，且不超过 3000 万像素。")
            probe.verify()
        with Image.open(io.BytesIO(contents)) as source:
            normalized = _normalize_customer_image(source)
    except HTTPException:
        raise
    except Image.DecompressionBombError as exc:
        raise HTTPException(status_code=413, detail="图片像素数超过安全上限。") from exc
    except (OSError, ValueError, Image.DecompressionBombWarning) as exc:
        raise HTTPException(status_code=400, detail=f"无法读取本地照片：{exc}") from exc

    if normalized.getchannel("A").getextrema()[0] < 255:
        raise HTTPException(status_code=422, detail="暂不支持带透明区域的图片，请先导出为不透明的 JPG 或 PNG。")

    print_artwork = fit_without_cropping(normalized.convert("RGB"), (PRINT_WIDTH, PRINT_HEIGHT)).convert("RGB")
    composition_check = check_direct_artwork_format(print_artwork)
    if composition_check.get("status") != "manual":
        raise HTTPException(status_code=422, detail=composition_check.get("message", "照片无法适配当前印刷画布。"))

    safe_filename = Path(filename.replace("\\", "/")).name
    safe_filename = re.sub(r"[\x00-\x1f\x7f]", " ", safe_filename).strip()[:180] or "本地照片"
    title = re.sub(r"[\r\n\t]", " ", Path(safe_filename).stem).strip()[:36] or "本地照片"
    artwork_id = uuid.uuid4().hex
    folder = _artwork_folder(artwork_id, create=True)
    image_path = folder / "artwork.png"
    temporary_path = image_path.with_suffix(".png.tmp")
    artwork = Artwork(
        artwork_id=artwork_id,
        title=title,
        prompt=f"本地导入的平面印花：{safe_filename}",
        profile_id="local-upload",
        model="本地照片导入",
        template="UV Apple iPhone 17 Pro Max · 天眼阶梯",
        style="本地上传",
        palette=[],
        placement="满版",
        created_at=datetime.now().isoformat(timespec="seconds"),
        image_path=str(image_path),
        provider_type="local_upload",
        source_type="local_upload",
        render_mode="direct",
        composition_check=composition_check,
    )
    try:
        with _print_preview_lock(artwork_id):
            print_artwork.save(temporary_path, format="PNG", dpi=(PRINT_DPI, PRINT_DPI), optimize=True)
            temporary_path.replace(image_path)
            _save_artwork(artwork)
            _display_from_source(folder / "previews" / "display", "artwork", image_path)
            preview_errors = []
            for index in range(1, 9):
                try:
                    scene_path = _ensure_scene_unlocked(artwork, index)
                    _display_from_source(scene_path.parent / "display", scene_path.stem, scene_path)
                except Exception as exc:
                    preview_errors.append({"index": index, "message": str(exc)[:500]})
    except Exception:
        temporary_path.unlink(missing_ok=True)
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return artwork, preview_errors


@app.post("/api/artworks/import", status_code=201)
async def import_local_artwork(file: UploadFile = File(...)):
    try:
        contents = await file.read(CUSTOMER_IMAGE_MAX_BYTES + 1)
    finally:
        await file.close()
    if len(contents) > CUSTOMER_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="照片文件超过 20 MB 上限。")
    filename = file.filename or "本地照片"
    try:
        artwork, preview_errors = await _preview_work(_create_local_artwork, contents, filename)
    except HTTPException:
        raise
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(status_code=422, detail=f"添加照片失败：{exc}") from exc
    result = _public_artwork(artwork)
    result["preview_errors"] = preview_errors
    return JSONResponse(result, status_code=201)


@app.get("/api/exports")
def list_exports():
    with EXPORT_INDEX_LOCK:
        records = _load_export_records_locked()
    public_records = [_public_export_record(record) for record in records]
    public_records.sort(key=lambda record: str(record.get("exported_at", "")), reverse=True)
    return {"exports": public_records}


@app.get("/api/exports/next-product-id")
def next_export_product_id():
    product_id = _next_export_product_id(_load_export_records())
    return JSONResponse({"product_id": product_id}, headers={"Cache-Control": "no-store"})


@app.get("/api/artworks/{artwork_id}")
def get_artwork(artwork_id: str):
    artwork = _load_artwork(artwork_id)
    result = _public_artwork(artwork)
    record = _read_generation_record(artwork_id)
    plan = record.get("plan") if record else None
    if isinstance(plan, dict):
        result["design_shell"] = plan.get("shell")
    return result


def _read_generation_record(artwork_id):
    path = _artwork_folder(artwork_id) / "generation_record.json"
    record = None if path.is_symlink() else load_json(path, None)
    return record if isinstance(record, dict) else None


@app.get("/api/artworks/{artwork_id}/generation-record")
def artwork_generation_record(artwork_id: str):
    artwork = _load_artwork(artwork_id)
    return {"record": _read_generation_record(artwork_id),
            "artwork_id": artwork.artwork_id, "has_reference": bool(artwork.reference_name)}


@app.get("/api/artworks/{artwork_id}/image")
def artwork_image(artwork_id: str, request: Request):
    artwork = _load_artwork(artwork_id)
    return _preview_file(request, Path(artwork.image_path), "image/png", IMAGE_CACHE_CONTROL)


async def _artwork_display_response(artwork_id: str, request: Request, print_display: bool):
    artwork = await run_in_threadpool(_load_artwork, artwork_id)
    try:
        if print_display:
            _require_direct_artwork_format(artwork)
        path = _artwork_display_path(artwork, print_display=print_display)
        if not path.is_file():
            path = await _preview_work(_ensure_artwork_display, artwork_id, print_display)
        return _preview_file(request, path, "image/webp")
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/artworks/{artwork_id}/thumbnail.webp")
async def artwork_thumbnail(artwork_id: str, request: Request):
    return await _artwork_display_response(artwork_id, request, False)


@app.get("/api/artworks/{artwork_id}/print-display.webp")
async def artwork_print_display(artwork_id: str, request: Request):
    return await _artwork_display_response(artwork_id, request, True)


def _reference_image_path(artwork: Artwork) -> Path:
    path = _artwork_folder(artwork.artwork_id) / "reference.png"
    if not artwork.reference_name or path.is_symlink() or not path.is_file():
        raise HTTPException(status_code=404, detail="作品的参考图不存在。")
    return path


def _file_sha256(stream):
    stream.seek(0)
    sha = hashlib.file_digest(stream, "sha256").hexdigest()
    stream.seek(0)
    return sha


@app.get("/api/artworks/{artwork_id}/reference-identity")
def artwork_reference_identity(artwork_id: str):
    artwork = _load_artwork(artwork_id)
    with _reference_image_path(artwork).open("rb") as source:
        return {"sha256": _file_sha256(source), "artwork_id": artwork_id}


@app.get("/api/artworks/{artwork_id}/reference.png")
def artwork_reference_image(artwork_id: str):
    return FileResponse(
        _reference_image_path(_load_artwork(artwork_id)), media_type="image/png",
        headers={"Cache-Control": "private, no-cache, must-revalidate"},
    )


@app.get("/api/artworks/{artwork_id}/print-preview.png")
def print_preview(artwork_id: str, request: Request, overlay: bool = False):
    artwork = _load_artwork(artwork_id)
    try:
        _require_direct_artwork_format(artwork)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    version = _print_preview_version(artwork)
    preview_path = _ensure_print_preview(artwork, version, overlay)
    return _preview_file(request, preview_path, "image/png", IMAGE_CACHE_CONTROL)


@app.put("/api/artworks/{artwork_id}")
def update_artwork(artwork_id: str, body: dict[str, Any]):
    with _print_preview_lock(artwork_id):
        return _update_artwork(artwork_id, body)


@app.delete("/api/artworks/{artwork_id}", status_code=204, response_class=Response)
def delete_artwork(artwork_id: str):
    folder = _artwork_folder(artwork_id)
    _load_artwork(artwork_id)
    lock = _print_preview_lock(artwork_id)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="作品正在处理，请稍后再删除。")
    try:
        _load_artwork(artwork_id)
        with JOBS_LOCK:
            if any(job.get("artwork_id") == artwork_id and job["status"] in {"queued", "running"}
                   for job in JOBS.values()):
                raise HTTPException(status_code=409, detail="作品正在生成，请等待任务结束后删除。")
        try:
            shutil.rmtree(folder)
        except OSError as exc:
            raise HTTPException(status_code=500, detail="作品文件删除失败，请刷新作品列表后重试。") from exc
        with SETTINGS_LOCK:
            draft_path = _scoped(USER_DIR) / "current_draft.json"
            draft = load_json(draft_path, {})
            if isinstance(draft, dict) and draft.get("artwork_id") == artwork_id:
                draft["artwork_id"] = ""
                save_json(draft_path, draft)
    finally:
        lock.release()
    return Response(status_code=204)


def _update_artwork(artwork_id, body):
    artwork = _load_artwork(artwork_id)
    if artwork.render_mode == "direct":
        raise HTTPException(status_code=409, detail="整幅直出使用原图构图，尺寸、位置等图层参数已锁定。")
    previous_version = _print_preview_version(artwork)
    limits = {
        "scale": (10, 200),
        "rotation": (-180, 180),
        "opacity": (0, 100),
        "x_offset": (-PRINT_WIDTH, PRINT_WIDTH),
        "y_offset": (-PRINT_HEIGHT, PRINT_HEIGHT),
    }
    for field, (minimum, maximum) in limits.items():
        if field in body:
            try:
                value = int(body[field])
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f"{field} 必须是整数。") from exc
            if value < minimum or value > maximum:
                raise HTTPException(status_code=400, detail=f"{field} 超出允许范围。")
            setattr(artwork, field, value)
    if "visible" in body:
        artwork.visible = bool(body["visible"])
    if previous_version != _print_preview_version(artwork):
        _preview_renderer_version_path(artwork_id, artwork.render_mode).unlink(missing_ok=True)
    _save_artwork(artwork)
    return _public_artwork(artwork)


@app.post("/api/artworks/{artwork_id}/direct-fit")
async def direct_fit_artwork(artwork_id: str):
    return await _preview_work(_direct_fit_artwork, artwork_id)


def _direct_fit_artwork(artwork_id: str):
    with _print_preview_lock(artwork_id):
        artwork = _load_artwork(artwork_id)
        if artwork.source_type != "generated":
            raise HTTPException(status_code=409, detail="用原图直接合成仅适用于生图作品。")
        try:
            if artwork.render_mode != "direct" or _direct_artwork_is_blocked(artwork):
                with Image.open(artwork.image_path) as source:
                    artwork.composition_check = check_direct_artwork_format(source)
                artwork.render_mode = "direct"
            _ensure_artwork_previews_unlocked(artwork)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _save_artwork(artwork)
        return _public_artwork(artwork)


@app.post("/api/generations")
def create_generation(body: dict[str, Any]):
    reference_id = str(body.get("reference_artwork_id") or "").strip()
    return _submit_generation(body, reference_id=reference_id)


@app.post("/api/generations/reference")
def create_reference_generation(
    file: UploadFile = File(...), prompt: str = Form(""), profile_id: str = Form(...),
    style: str = Form(""), placement: str = Form(""), submission_id: str = Form(""),
    confirmation_id: str = Form(""), retry_of: str = Form(""),
):
    body = {"prompt": prompt, "profile_id": profile_id, "style": style, "placement": placement,
            "submission_id": submission_id, "confirmation_id": confirmation_id, "retry_of": retry_of}
    return _submit_generation(body, upload=file)


def _write_reference_png(upload: UploadFile, output: BinaryIO) -> None:
    upload.file.seek(0, io.SEEK_END)
    if upload.file.tell() > CUSTOMER_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="参考图文件超过 20 MB 上限。")
    upload.file.seek(0)
    try:
        with Image.open(upload.file) as source:
            if source.format not in CUSTOMER_IMAGE_FORMATS:
                raise HTTPException(status_code=415, detail="参考图支持 JPEG、PNG、WebP 和 TIFF。")
            width, height = source.size
            if min(width, height) <= 14 or width * height > CUSTOMER_IMAGE_MAX_PIXELS:
                raise HTTPException(status_code=413, detail="参考图宽高须大于 14 px，总像素数最多 3000 万。")
            if not 1 / 16 <= width / height <= 16:
                raise HTTPException(
                    status_code=422,
                    detail={"code": "invalid_reference_file", "message": "参考图宽高比须在 1:16 到 16:1 之间。"},
                )
            normalized = _normalize_customer_image(source)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_reference_file", "message": "无法读取参考图，请换一张图片。"},
        ) from exc
    if normalized.getchannel("A").getextrema() == (255, 255):
        normalized = normalized.convert("RGB")
    normalized.info.clear()
    normalized.thumbnail((REFERENCE_IMAGE_MAX_EDGE, REFERENCE_IMAGE_MAX_EDGE), Image.Resampling.LANCZOS)
    normalized.save(output, format="PNG")
    if output.tell() > REFERENCE_IMAGE_MAX_ENCODED_BYTES:
        output.seek(0)
        output.truncate()
        normalized.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        normalized.save(output, format="PNG")


def _reference_submission(submission_id: str) -> tuple[str, str]:
    try:
        canonical_id = str(uuid.UUID(submission_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="参考图提交编号格式无效。") from exc
    account = ACCOUNT.get()
    scope = account["id"] if account else "local"
    job_id = hashlib.sha256(f"reference:{scope}:{canonical_id}".encode()).hexdigest()[:32]
    return canonical_id, job_id


def _generation_receipt(job: dict[str, Any]) -> dict[str, Any]:
    receipt = {"job_id": job["job_id"], "status": job["status"]}
    if job.get("reference_name"):
        receipt["reference_name"] = job["reference_name"]
    if job.get("submission_id"):
        receipt["submission_id"] = job["submission_id"]
    return receipt


def _submit_generation(body: dict[str, Any], *, upload: UploadFile | None = None, reference_id: str = ""):
    prompt = str(body.get("prompt", "")).strip()
    reference = upload is not None or bool(reference_id)
    confirmation_id = body.get("confirmation_id")
    if "design_plan" in body and not confirmation_id:
        raise _design_changed()
    submission_id = str(body.get("submission_id") or "").strip() if reference or confirmation_id else ""
    if confirmation_id and not submission_id:
        raise HTTPException(400, "已确认的任务需要提交编号。")
    if submission_id:
        submission_id, job_id = _reference_submission(submission_id)
    else:
        job_id = uuid.uuid4().hex
    if reference or submission_id:
        with JOBS_LOCK:
            existing = _find_generation_job_unlocked(job_id) if submission_id else None
            if existing is not None:
                return _generation_receipt(existing)
            if reference:
                _require_reference_slot_unlocked()
    if not prompt and not reference and not confirmation_id:
        raise HTTPException(status_code=400, detail="请填写图案提示词。")
    profile_id = str(body.get("profile_id", ""))
    profile = _profile(profile_id)
    if reference and not supports_reference_image(profile.provider_type, profile.model):
        raise HTTPException(status_code=422, detail="参考图生图需要选择 Seedream v5 Pro。")
    output_size = direct_generation_size(profile.provider_type, profile.model)
    if output_size is None:
        raise HTTPException(status_code=422, detail="当前模型尚未支持接近 1:2 的整幅直出尺寸，请选择 Seedream v5 Pro 或 Hy Image 3.5。")
    api_key = _get_api_key(profile.profile_id)
    if not api_key:
        raise HTTPException(status_code=400, detail="此模型配置尚未保存 API Key。")
    if confirmation_id:
        record, design_reference_id = _confirmed_design(
            confirmation_id, profile, submission_id, reference, reference_id, str(body.get("retry_of") or ""))
        snapshot = record["snapshot"]
        item_snapshot = _confirmed_design_item(record, design_reference_id)
        prompt = item_snapshot["raw_description"]
        style = item_snapshot["plan"]["style"] or ("随参考图" if reference else "自定义")
        placement = "满版" if item_snapshot["plan"]["placement"] == "full" else "局部构图"
        enriched_prompt = item_snapshot["prompt"]
    else:
        record = None
        style = body.get("style")
        placement = body.get("placement")
        if style not in STYLE_OPTIONS or placement not in PLACEMENT_OPTIONS:
            raise HTTPException(status_code=400, detail="绘画方式或构图区域不受支持。")
        enriched_prompt = _direct_prompt(prompt, style, placement, profile.model, reference=reference)
    clean_body = {"prompt": prompt, "style": style, "placement": placement, "raw_description": str(body.get("prompt", "")),
                  "enriched_prompt": enriched_prompt, "output_size": output_size, "confirmed_design": record,
                  "confirmed_design_item": item_snapshot if confirmation_id else None,
                  "batch_style_assignment": (
                      {"style_ids": item_snapshot["plan"]["style_ids"],
                       "palette_direction": item_snapshot["plan"]["palette_direction"]}
                      if confirmation_id and record["snapshot"].get("batch_assignments") else None
                  )}
    reference_path = None
    reference_name = ""
    if upload is not None:
        reference_name = (upload.filename or "参考图.png").replace("\\", "/").rsplit("/", 1)[-1][:180] or "参考图.png"
    elif reference_id:
        artwork = _load_artwork(reference_id)
        reference_path = _reference_image_path(artwork)
        reference_name = artwork.reference_name
    clean_body["reference_name"] = reference_name
    clean_body["title"] = (Path(reference_name).stem or prompt).replace("\n", " ")[:36] or "未命名作品"
    job = {
        "job_id": job_id,
        "title": clean_body["title"],
        "status": "queued",
        "stage": "queued",
        "progress": 0,
        "message": "已进入本机生成任务。",
        "artwork_id": "",
        "preview_errors": [],
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    if reference:
        job.update(reference_name=reference_name, job_type="reference_image")
        if record:
            job.update(design_confirmation=confirmation_id, design_reference_id=design_reference_id)
    if submission_id:
        job["submission_id"] = submission_id
    args = (clean_body, profile, api_key)
    reference_file = tempfile.TemporaryFile() if reference else None
    try:
        if reference_file is not None:
            if upload is not None:
                upload.file.seek(0, io.SEEK_END)
                if upload.file.tell() > CUSTOMER_IMAGE_MAX_BYTES:
                    raise HTTPException(413, "参考图文件超过 20 MB 上限。")
                upload.file.seek(0)
                source_sha = _file_sha256(upload.file)
                if record and source_sha != snapshot["references"][design_reference_id]["sha256"]:
                    raise _design_changed()
                _write_reference_png(upload, reference_file)
            else:
                try:
                    with reference_path.open("rb") as source:
                        source_sha = _file_sha256(source)
                        if record and source_sha != snapshot["references"][design_reference_id]["sha256"]:
                            raise _design_changed()
                        shutil.copyfileobj(source, reference_file)
                except FileNotFoundError as exc:
                    raise HTTPException(404, "作品的参考图不存在。") from exc
            sent_sha = _file_sha256(reference_file)
            with Image.open(reference_file) as sent_image:
                dimensions = list(sent_image.size)
            proof = {"submission_id": submission_id, "name": reference_name, "source_sha256": source_sha,
                     "source_artwork_id": reference_id or None, "sent_sha256": sent_sha, "sent_size": dimensions,
                     "recipe": _reference_recipe()}
            original_sha = source_sha if upload is not None else None
            if reference_id:
                prior = _read_generation_record(reference_id)
                prior_proof = prior.get("reference") if isinstance(prior, dict) else None
                if isinstance(prior_proof, dict) and prior_proof.get("sent_sha256") == source_sha:
                    original_sha = prior_proof.get("original_upload_sha256")
            proof["original_upload_sha256"] = original_sha
            if record:
                proof.update(confirmed_item_id=design_reference_id, request_fingerprint=design_digest({
                    "confirmation": record["fingerprint"], "item": design_reference_id,
                    "submission": submission_id, "source": source_sha, "sent": sent_sha,
                }))
            clean_body["reference_record"] = proof
            reference_file.seek(0)
        with SETTINGS_LOCK:
            if record and _profile(profile_id) != profile:
                raise _design_changed()
            existing = _queue_job(job, profile, _run_generation, *args, reference_file=reference_file)
        if existing is not None:
            return _generation_receipt(existing)
    except BaseException:
        if reference_file is not None:
            reference_file.close()
        raise
    return _generation_receipt({**job, "status": "queued"})


@app.get("/api/generations")
def list_generations():
    if ACCOUNT.get():
        return accounts().jobs(ACCOUNT.get()["id"])
    with JOBS_LOCK:
        active_jobs = [
            dict(job)
            for job in JOBS.values()
            if job.get("status") in {"queued", "running"}
        ]
        recent_references = [
            dict(job) for job in reversed(JOBS.values())
            if job.get("reference_name") and job.get("status") not in {"queued", "running"}
        ][:100]
    return sorted(active_jobs, key=lambda job: job.get("created_at", "")) + recent_references


@app.get("/api/generations/reference-slots")
def reference_generation_slots():
    with JOBS_LOCK:
        return {"limit": MAX_REFERENCE_GENERATION_SLOTS, "available": _reference_slots_available_unlocked()}


@app.get("/api/generations/submission/{submission_id}")
def get_reference_submission(submission_id: str):
    _, job_id = _reference_submission(submission_id)
    with JOBS_LOCK:
        job = _find_generation_job_unlocked(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="尚未找到这次参考图提交。")
    return job


@app.get("/api/generations/{job_id}")
def get_generation(job_id: str):
    if ACCOUNT.get():
        return accounts().job(ACCOUNT.get()["id"], job_id)
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="生成任务不存在或本机服务已重启。")
        return dict(job)


def _rerender_artwork(artwork_id: str):
    with _print_preview_lock(artwork_id):
        artwork = _load_artwork(artwork_id)
        _ensure_artwork_previews_unlocked(artwork, force=True)
        return _public_artwork(artwork)


@app.post("/api/artworks/{artwork_id}/previews")
async def render_all_previews(artwork_id: str):
    try:
        return await _preview_work(_rerender_artwork, artwork_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/artworks/{artwork_id}/previews/{index}")
async def render_one_preview(artwork_id: str, index: int):
    if not 1 <= index <= 8:
        raise HTTPException(status_code=404, detail="场景不存在。")
    try:
        output_path = await _preview_work(_prepare_artwork_scene, artwork_id, index, True)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    value = await run_in_threadpool(get_artwork, artwork_id)
    value["rendered_scene"] = {"index": index, "file": output_path.name}
    return value


async def _scene_response(artwork_id: str, index: int, request: Request, thumbnail: bool):
    artwork = await run_in_threadpool(_load_artwork, artwork_id)
    if not 1 <= index <= 8:
        raise HTTPException(status_code=404, detail="场景不存在。")
    try:
        _require_direct_artwork_format(artwork)
        path = _cached_scene_path(artwork, index, thumbnail)
        if path is None:
            path = await _preview_work(_prepare_artwork_scene, artwork_id, index, False, thumbnail)
        media_type = "image/webp" if thumbnail else "image/png"
        versioned_png = not thumbnail and request.query_params.get("v") == _scene_file_version(path)
        cache_control = IMAGE_CACHE_CONTROL if versioned_png else REVALIDATE_IMAGE
        return _preview_file(request, path, media_type, cache_control)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/artworks/{artwork_id}/previews/{index}.png")
async def preview_image(artwork_id: str, index: int, request: Request):
    return await _scene_response(artwork_id, index, request, False)


@app.get("/api/artworks/{artwork_id}/previews/{index}.webp")
async def preview_thumbnail(artwork_id: str, index: int, request: Request):
    return await _scene_response(artwork_id, index, request, True)


def _create_delivery(artwork: Artwork, product_id_value: str) -> Path:
    _require_direct_artwork_format(artwork)
    if artwork.source_type == "customer_upload" and artwork.validation_status != "passed":
        raise ValueError("客户来图未通过黄色安全区校验，禁止导出生产文件。")
    with Image.open(artwork.image_path) as source:
        production = fit_print_canvas(source, artwork)
    if artwork.source_type == "customer_upload":
        validation_canvas = fit_without_cropping(production, (COMPOSITION_WIDTH, COMPOSITION_HEIGHT))
        passed, details, _ = validate_customer_image(validation_canvas)
        if not passed:
            raise ValueError(f"当前图案变换后未通过黄色安全区复检，禁止导出。检查结果：{details}")
    product_id = safe_name(product_id_value)
    export_root = _scoped(EXPORT_DIR)
    export_root.mkdir(parents=True, exist_ok=True)
    export_id = uuid.uuid4().hex
    export_folder = export_root / export_id
    export_folder.mkdir()
    zip_path = export_root / f"{export_id}--{product_id[:120]}.zip"
    temporary_zip = export_root / f".{export_id}.zip.tmp"
    try:
        _ensure_artwork_previews_unlocked(artwork)
        preview_dir = _scene_preview_dir(artwork.artwork_id, artwork.render_mode)
        production_path = export_folder / f"{product_id}_print.tif"
        production.save(production_path, format="TIFF", dpi=(PRINT_DPI, PRINT_DPI), compression="tiff_lzw")
        production.save(export_folder / f"{product_id}_print_check.png", format="PNG")
        scene_entries = []
        calibrations = load_calibrations()
        for index in range(1, 9):
            image_path = preview_dir / f"scene_{index:02d}.png"
            with Image.open(image_path) as scene_image:
                scene_image.convert("RGB").save(
                    export_folder / f"{product_id}_scene_{index:02d}.jpg", format="JPEG", quality=95,
                )
            scene_entries.append({"index": index, "name": SCENE_NAMES[index - 1], "calibration": calibrations[index - 1]})
        settings = _settings()
        profile_data = next((item for item in settings.get("profiles", []) if item["profile_id"] == artwork.profile_id), {})
        profile_data = {key: value for key, value in profile_data.items() if key != "revision"}
        repair_model_data = settings.get("repair_profile", {}) if artwork.source_type == "customer_upload" else {}
        if _job_billing() == "shared":
            profile_data = {key: value for key, value in profile_data.items() if key in {"profile_id", "name", "model", "provider_type"}}
            repair_model_data = {key: value for key, value in (repair_model_data or {}).items() if key in {"profile_id", "name", "model"}}
        manifest = {
            "export_id": export_id,
            "artwork_title": artwork.title,
            "product_id": product_id,
            "artwork_id": artwork.artwork_id,
            "prompt": artwork.prompt,
            "model": artwork.model,
            "profile_id": artwork.profile_id,
            "model_config": profile_data,
            "source_type": artwork.source_type,
            "validation_status": artwork.validation_status,
            "render_mode": artwork.render_mode,
            "composition_check": artwork.composition_check,
            "customer_intake_id": artwork.customer_intake_id,
            "repair_cost_rmb": artwork.repair_cost_rmb,
            "repair_model_config": repair_model_data,
            "template": artwork.template,
            "production_canvas": {"width_px": PRINT_WIDTH, "height_px": PRINT_HEIGHT, "dpi": PRINT_DPI},
            "scene_source": ASSET_PSD.name,
            "scenes": scene_entries,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        save_json(export_folder / "delivery_manifest.json", manifest)
        with zipfile.ZipFile(temporary_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(export_folder.iterdir()):
                if path.is_file():
                    archive.write(path, arcname=f"{product_id}/{path.name}")
        with zipfile.ZipFile(temporary_zip) as archive:
            if archive.testzip() is not None:
                raise OSError("The export ZIP failed its integrity check.")
        temporary_zip.replace(zip_path)
        return zip_path
    except Exception:
        temporary_zip.unlink(missing_ok=True)
        shutil.rmtree(export_folder, ignore_errors=True)
        raise

@app.post("/api/artworks/{artwork_id}/export")
async def export_artwork(artwork_id: str, body: dict[str, Any]):
    return await _preview_work(_export_artwork, artwork_id, body)


def _export_artwork(artwork_id: str, body: dict[str, Any]):
    zip_path = None
    with _export_scope_lock(), _print_preview_lock(artwork_id):
        artwork = _load_artwork(artwork_id)
        requested_id = body.get("product_id")
        requested_id = "" if requested_id is None else str(requested_id).strip()
        # Import history before creating the ZIP so an in-flight export is never imported as history.
        try:
            records = _load_export_records()
        except OSError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        product_id = safe_name(requested_id) if requested_id else _next_export_product_id(records)
        if len(product_id) > 120:
            raise HTTPException(status_code=400, detail="请填写不超过 120 个文件名字符的商品 ID。")
        try:
            zip_path = _create_delivery(artwork, product_id)
            record = _record_export(artwork, zip_path, product_id)
        except Exception as exc:
            if zip_path is not None:
                with suppress(OSError):
                    zip_path.unlink(missing_ok=True)
                export_id = zip_path.name.split("--", 1)[0]
                if re.fullmatch(r"[a-f0-9]{32}", export_id):
                    export_folder = _scoped(EXPORT_DIR) / export_id
                    shutil.rmtree(export_folder, ignore_errors=True)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    public_record = _public_export_record(record)
    return {
        "product_id": product_id,
        "download_url": public_record["download_url"],
        "export": public_record,
    }

@app.get("/api/exports/{filename}")
def download_export(filename: str):
    if not _valid_export_filename(filename):
        raise HTTPException(status_code=400, detail="导出文件名无效。")
    root = _scoped(EXPORT_DIR).resolve()
    path = (root / filename).resolve()
    if path.parent != root or not path.is_file():
        raise HTTPException(status_code=404, detail="导出文件不存在。")
    download_name = filename
    unique_name = re.fullmatch(r"[a-f0-9]{32}--(.+\.zip)", filename)
    if unique_name:
        download_name = unique_name.group(1)
    return FileResponse(path, media_type="application/zip", filename=download_name)

@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


def _open_web_workbench() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 8088))
    except OSError:
        listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    listener.setblocking(False)
    port = listener.getsockname()[1]
    url = f"http://127.0.0.1:{port}/"
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)

    def serve() -> None:
        asyncio.run(server.serve(sockets=[listener]))

    thread = threading.Thread(target=serve, name="imprint-web-server", daemon=True)
    thread.start()
    import time

    deadline = time.monotonic() + 20
    while thread.is_alive() and time.monotonic() < deadline:
        try:
            if requests.get(f"http://127.0.0.1:{port}/api/health", timeout=0.5).ok:
                print(f"{APP_NAME} 网页工作台已启动：{url}")
                webbrowser.open(url)
                thread.join()
                return
        except requests.RequestException:
            time.sleep(0.2)
    server.should_exit = True
    thread.join(timeout=3)
    raise RuntimeError("本机网页服务启动失败。")


if __name__ == "__main__":
    try:
        parser = argparse.ArgumentParser()
        commands = parser.add_mutually_exclusive_group()
        commands.add_argument("--create-admin", metavar="EMAIL")
        commands.add_argument("--revoke-login-links", action="store_true")
        args = parser.parse_args()
        if args.create_admin:
            password = getpass.getpass("管理员密码（12 至 128 个字符）：")
            if password != getpass.getpass("再次输入密码："):
                parser.exit(1, "两次密码不一致。\n")
            with BACKUP_GATE.operation():
                accounts().initialize(recover=False)
                accounts().bootstrap(args.create_admin, password)
            print("管理员账号已创建。")
        elif args.revoke_login_links:
            if not accounts().path.is_file():
                parser.exit(1, "找不到账号数据库。\n")
            with BACKUP_GATE.operation():
                accounts().revoke_login_links()
            print("已撤销登录会话、邀请和密码重置链接。")
        else:
            _open_web_workbench()
    except (HTTPException, ValueError) as exc:
        raise SystemExit(exc.detail if isinstance(exc, HTTPException) else str(exc)) from exc
    except KeyboardInterrupt:
        pass
