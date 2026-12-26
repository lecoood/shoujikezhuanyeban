import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from unittest.mock import MagicMock, Mock, call, patch

import requests
import uvicorn
from PIL import Image, ImageDraw

import model_providers
import web_server
from model_providers import ProviderConcurrencyLimit, ProviderConnectTimeout, ProviderSubmissionUnconfirmed


DIRECT_SUBJECT_REQUIREMENTS = (
    "1132 × 2264 px", "顶部 40%", "底部 10%", "横向 20%–80%", "纵向 40%–90%", "60%", "31%",
)


REFERENCE_PROMPT_REQUIREMENTS = (
    "优先生成一张完整的 1:2 竖版平面印花图稿，图案覆盖整幅画布",
    "若参考图包含实物展示，只取其中的印花内容，忽略承载物与环境",
    "若参考图为平面图案，保留主体并按原风格延展背景，不添加承载物",
    "构图画布 1132 × 2264 px（1:2）",
    "顶部40%仅放背景纹理，不得出现标题、文字、标志或主体细节",
    "主图、标题、副标题、标志、口号和关联装饰视为一组",
    "完整置于指定构图安全范围内",
    "完整落在横向20%–80%、纵向40%–90%",
    "整组宽≤60%、高≤31%，放不下时整体缩小并下移",
    "同一主体默认只保留一个最大版本，用户明确要求多个主体时遵从",
    "背景色彩与质感和主体协调，连续铺满四边，不留大片空白",
    "不绘制任何额外矩形框、边框线、裁切标记、测量线、网格或参考标记，只输出图案本身",
)


class BrowserWorkbenchApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        cls.port = listener.getsockname()[1]
        listener.close()
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.server = uvicorn.Server(
            uvicorn.Config(web_server.app, host="127.0.0.1", port=cls.port, log_level="critical", access_log=False)
        )
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if requests.get(f"{cls.base_url}/api/health", timeout=0.3).ok:
                    break
            except requests.RequestException:
                time.sleep(0.05)
        else:
            raise RuntimeError("Web API test server failed to start")

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(timeout=5)

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.patches = [
            patch.object(web_server, "SETTINGS_PATH", root / "settings.json"),
            patch.object(web_server, "PROJECT_DIR", root / "projects"),
            patch.object(web_server, "USER_DIR", root / "user_data"),
            patch.object(web_server, "EXPORT_DIR", root / "exports"),
            patch.object(web_server, "API_KEYS_PATH", root / "user_data" / "api_keys.json"),
        ]
        for item in self.patches:
            item.start()
        self.keys = {}
        self.reference_segmenter = patch.object(
            web_server,
            "segment_customer_subject",
            side_effect=self.mock_reference_subject,
        )
        self.reference_segmenter.start()
        self.keyring_patch = patch.multiple(
            web_server.keyring,
            get_password=Mock(side_effect=lambda _service, profile_id: self.keys.get(profile_id)),
            set_password=Mock(side_effect=lambda _service, profile_id, value: self.keys.__setitem__(profile_id, value)),
            delete_password=Mock(side_effect=lambda _service, profile_id: self.keys.pop(profile_id, None)),
        )
        self.keyring_patch.start()
        with web_server.JOBS_LOCK:
            web_server.JOBS.clear()

    def tearDown(self):
        self.keyring_patch.stop()
        self.reference_segmenter.stop()
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    @staticmethod
    def mock_reference_subject(image):
        width, height = image.size
        left, top = round(width * 0.30), round(height * 0.24)
        right, bottom = round(width * 0.70), round(height * 0.72)
        mask = Image.new("L", image.size, 0)
        ImageDraw.Draw(mask).ellipse((left, top, right, bottom), fill=255)
        return mask, (left, top, right + 1, bottom + 1), 0.2

    def request(self, method, path, **kwargs):
        return requests.request(method, f"{self.base_url}{path}", timeout=10, **kwargs)

    def save_seedream_profile(self):
        response = self.request(
            "PUT",
            "/api/models",
            json={
                "active_profile": "seedream-test",
                "profiles": [{
                    "profile_id": "seedream-test",
                    "name": "Seedream 测试",
                    "provider_type": "tokenhub_seedream",
                    "base_url": "https://tokenhub.example.test/v1",
                    "model": "seedream-image-v5.0-pro",
                    "api_key": "test-secret-that-must-not-leak",
                }],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def wait_for_generation(self, job_id, **request_options):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            response = self.request("GET", f"/api/generations/{job_id}", **request_options)
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()
            if job["status"] in {"succeeded", "failed"}:
                return job
            time.sleep(0.1)
        self.fail(f"Generation did not finish: {job_id}")

    def save_artwork_fixture(self, artwork_id, *, account_id=None, passed=True):
        root = web_server.PROJECT_DIR
        if account_id:
            root = root / "members" / account_id
        folder = root / artwork_id
        folder.mkdir(parents=True)
        image_path = folder / "artwork.png"
        Image.new("RGB", (64, 128), "red").save(image_path)
        artwork = web_server.Artwork(
            artwork_id, artwork_id, "image prompt", "demo", "demo", "demo", "细腻纹理", [], "满版", "now", str(image_path),
            render_mode="direct", composition_check={"status": "passed" if passed else "out_of_bounds"},
        )
        web_server.save_json(folder / "artwork.json", asdict(artwork))
        return folder

    def save_export_fixture(self, artwork_id, product_id, *, account_id=None, created_at="2025-01-02T03:04:05"):
        root = web_server.EXPORT_DIR
        if account_id:
            root = root / "members" / account_id
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"{uuid.uuid4().hex}--{product_id}.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{product_id}/delivery_manifest.json", json.dumps({
                "artwork_id": artwork_id,
                "product_id": product_id,
                "created_at": created_at,
            }))
        return path

    def mock_delivery(self, artwork, product_id):
        account = web_server.ACCOUNT.get()
        member_id = account["id"] if account and account["role"] == "member" else None
        return self.save_export_fixture(artwork.artwork_id, product_id, account_id=member_id)

    def next_export_product_id(self, **request_options):
        response = self.request("GET", "/api/exports/next-product-id", **request_options)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["product_id"]

    def test_local_workbench_serves_template_and_rejects_non_local_host(self):
        page = self.request("GET", "/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("PHONE CASE STUDIO", page.text)
        self.assertIn('id="print-art"', page.text)
        self.assertIn('id="scene-large-overlay"', page.text)
        self.assertIn('id="add-artwork-photo"', page.text)
        self.assertIn('id="empty-add-artwork-photo"', page.text)
        self.assertIn('id="artwork-photo-file"', page.text)
        frontend = (web_server.WEB_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("openPrintArtwork", frontend)
        self.assertIn("openArtworkReview", frontend)
        self.assertIn("submitArtworkQuickExport", frontend)
        self.assertIn('id="artwork-review-dialog"', page.text)
        self.assertIn('id="review-scene-grid"', page.text)
        self.assertIn('id="review-export-confirm"', page.text)
        self.assertIn('id="review-export-dialog"', page.text)
        self.assertIn('id="generation-jobs"', page.text)
        self.assertNotIn('id="job-message"', page.text)
        self.assertNotIn('id="palette"', page.text)
        self.assertIn('data-screen="export-settings"', page.text)
        self.assertIn('id="screen-export-settings"', page.text)
        self.assertIn("设置 → 下载内容", page.text)
        self.assertIn("下载前询问每个文件的保存位置", page.text)
        self.assertIn("无法读取或更改 Chrome 的下载目录", page.text)
        self.assertIn('id="show-template"', page.text)
        self.assertIn("参考线仅供屏幕校对，不进入生图图案或导出文件", page.text)
        self.assertIn("用原图直接合成", page.text)
        self.assertIn("顶部 40%", page.text)
        self.assertIn("底部 10%", page.text)
        template = self.request("GET", "/api/templates").json()
        self.assertEqual((template["width_px"], template["height_px"], template["dpi"]), (1618, 3289, 500))
        self.assertEqual(template["composition_canvas"], {"width_px": 1132, "height_px": 2264, "aspect_ratio": "1:2"})
        self.assertEqual(template["printable_area"]["source"], "vendor-reference-estimate")
        self.assertEqual(template["renderer_version"], web_server.RENDERER_VERSION)
        with Image.open(io.BytesIO(self.request("GET", "/api/template/overlay.png").content)) as overlay:
            self.assertEqual(overlay.size, (1618, 3289))
            self.assertEqual(overlay.mode, "RGBA")
            guide_color = (255, 190, 0, 230)
            for fraction in (0.40, 0.90):
                y = round(overlay.height * fraction)
                guide_row = overlay.crop((0, y, overlay.width, y + 1))
                colors = {color: count for count, color in guide_row.getcolors(maxcolors=overlay.width)}
                self.assertGreater(colors.get(guide_color, 0), overlay.width // 3)
        self.assertEqual(len(template["scenes"]), 8)
        default_thumb = self.request("GET", template["scenes"][0]["thumbnail_url"])
        self.assertEqual(default_thumb.status_code, 200)
        self.assertEqual(default_thumb.headers["Content-Type"], "image/webp")
        with Image.open(io.BytesIO(default_thumb.content)) as image:
            self.assertEqual(image.size, (384, 384))
        rejected = self.request("GET", "/api/health", headers={"Host": "outside.example"})
        self.assertEqual(rejected.status_code, 403)

    def test_local_photo_import_creates_eight_scene_artwork_without_model_calls(self):
        image = io.BytesIO()
        Image.new("RGB", (140, 220), (32, 112, 156)).save(image, format="PNG")
        rendered = []

        def render_scene(artwork, index, *, force=False):
            del force
            preview_dir = web_server._scene_preview_dir(artwork.artwork_id, artwork.render_mode)
            preview_dir.mkdir(parents=True, exist_ok=True)
            web_server._write_preview_renderer_version(artwork.artwork_id, artwork.render_mode)
            output = preview_dir / f"scene_{index:02d}.png"
            Image.new("RGB", (48, 48), (index * 20, 80, 120)).save(output)
            rendered.append(index)
            return output

        with (
            patch.object(web_server, "_ensure_scene_unlocked", side_effect=render_scene),
            patch.object(web_server, "generate_image") as generate,
        ):
            response = self.request("POST", "/api/artworks/import", files={
                "file": ("harbor-design.png", image.getvalue(), "image/png"),
            })
            self.assertEqual(response.status_code, 201, response.text)
            artwork = response.json()
            self.assertEqual(artwork["title"], "harbor-design")
            self.assertEqual(artwork["source_type"], "local_upload")
            self.assertEqual(artwork["render_mode"], "direct")
            self.assertEqual(artwork["composition_check"]["status"], "manual")
            self.assertEqual(artwork["preview_errors"], [])
            self.assertEqual([item["index"] for item in artwork["previews"]], list(range(1, 9)))
            self.assertTrue(all(item["ready"] for item in artwork["previews"]))
            self.assertEqual(rendered, list(range(1, 9)))
            generate.assert_not_called()

            listed = self.request("GET", "/api/artworks")
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual([item["artwork_id"] for item in listed.json()], [artwork["artwork_id"]])
            thumbnail = self.request("GET", artwork["thumbnail_url"])
            self.assertEqual(thumbnail.status_code, 200, thumbnail.text)
            with ThreadPoolExecutor(max_workers=8) as pool:
                scenes = list(pool.map(
                    lambda item: requests.get(self.base_url + item["thumbnail_url"], timeout=10),
                    artwork["previews"],
                ))
            self.assertEqual([scene.status_code for scene in scenes], [200] * 8,
                             [scene.text for scene in scenes])
            with Image.open(io.BytesIO(self.request("GET", artwork["image_url"]).content)) as imported:
                self.assertEqual(imported.size, (web_server.PRINT_WIDTH, web_server.PRINT_HEIGHT))
                self.assertEqual(imported.mode, "RGB")
                self.assertAlmostEqual(imported.info["dpi"][0], 500.0, delta=0.01)
                self.assertAlmostEqual(imported.info["dpi"][1], 500.0, delta=0.01)

            exported = self.request("POST", f"/api/artworks/{artwork['artwork_id']}/export", json={})
            self.assertEqual(exported.status_code, 200, exported.text)
            self.assertTrue(exported.json()["download_url"].endswith(".zip"))
            download = self.request("GET", exported.json()["download_url"])
            self.assertEqual(download.status_code, 200, download.text)
            with zipfile.ZipFile(io.BytesIO(download.content)) as package:
                self.assertIsNone(package.testzip())
                production_name = f"{exported.json()['product_id']}_print.tif"
                with Image.open(io.BytesIO(package.read(f"{exported.json()['product_id']}/{production_name}"))) as production:
                    self.assertEqual(production.size, (web_server.PRINT_WIDTH, web_server.PRINT_HEIGHT))
                    self.assertAlmostEqual(production.info["dpi"][0], 500.0, delta=0.01)
                    self.assertAlmostEqual(production.info["dpi"][1], 500.0, delta=0.01)
            self.assertEqual(self.request("GET", "/api/artworks").json(), [])
        generate.assert_not_called()

    def test_local_photo_import_rejects_invalid_large_and_transparent_images(self):
        invalid = self.request("POST", "/api/artworks/import", files={
            "file": ("broken.png", b"not an image", "image/png"),
        })
        self.assertEqual(invalid.status_code, 400, invalid.text)
        oversized = self.request("POST", "/api/artworks/import", files={
            "file": ("too-large.png", b"x" * (web_server.CUSTOMER_IMAGE_MAX_BYTES + 1), "image/png"),
        })
        self.assertEqual(oversized.status_code, 413, oversized.text)
        transparent_file = io.BytesIO()
        Image.new("RGBA", (80, 160), (20, 90, 160, 120)).save(transparent_file, format="PNG")
        transparent = self.request("POST", "/api/artworks/import", files={
            "file": ("transparent.png", transparent_file.getvalue(), "image/png"),
        })
        self.assertEqual(transparent.status_code, 422, transparent.text)
        self.assertEqual(self.request("GET", "/api/artworks").json(), [])

    def test_local_photo_import_is_private_to_the_uploading_account(self):
        store = web_server.accounts()
        store.initialize()
        password = "example-password-123"
        store.bootstrap("admin@example.test", password)
        owner_invite = store.invite("owner@example.test", 7, None, "own", 10, 0, [], False)
        other_invite = store.invite("other@example.test", 7, None, "own", 10, 0, [], False)
        store.redeem(owner_invite, password, "activate")
        store.redeem(other_invite, password, "activate")
        members = {member["email"]: member["id"] for member in store.members()}
        owner_id = members["owner@example.test"]
        headers = {"Origin": self.base_url}
        owner_cookie = {web_server.SESSION_COOKIE: store.login("owner@example.test", password, "tests")}
        other_cookie = {web_server.SESSION_COOKIE: store.login("other@example.test", password, "tests")}
        image = io.BytesIO()
        Image.new("RGB", (64, 128), "teal").save(image, format="PNG")

        def render_scene(artwork, index, *, force=False):
            del force
            preview_dir = web_server._scene_preview_dir(artwork.artwork_id, artwork.render_mode)
            preview_dir.mkdir(parents=True, exist_ok=True)
            web_server._write_preview_renderer_version(artwork.artwork_id, artwork.render_mode)
            output = preview_dir / f"scene_{index:02d}.png"
            Image.new("RGB", (16, 16), "teal").save(output)
            return output

        with patch.object(web_server, "_ensure_scene_unlocked", side_effect=render_scene):
            unauthorized = self.request("POST", "/api/artworks/import", headers=headers, files={
                "file": ("private.png", image.getvalue(), "image/png"),
            })
            self.assertEqual(unauthorized.status_code, 401, unauthorized.text)
            created = self.request("POST", "/api/artworks/import", headers=headers, cookies=owner_cookie, files={
                "file": ("private.png", image.getvalue(), "image/png"),
            })
            self.assertEqual(created.status_code, 201, created.text)
            artwork = created.json()
            owner_list = self.request("GET", "/api/artworks", cookies=owner_cookie)
            other_list = self.request("GET", "/api/artworks", cookies=other_cookie)
            self.assertEqual([item["artwork_id"] for item in owner_list.json()], [artwork["artwork_id"]])
            self.assertEqual(other_list.json(), [])
            self.assertEqual(self.request("GET", artwork["image_url"], cookies=other_cookie).status_code, 404)
        usage = store.member_usage(owner_id)
        self.assertEqual(usage["daily_used"], 0)
        self.assertEqual(usage["spent_rmb"], 0)
        self.assertEqual(usage["charges"], [])

    def test_member_lifecycle_and_private_resources(self):
        store = web_server.accounts()
        store.initialize()
        password = "example-password-123"
        store.bootstrap("admin@example.test", password)
        legacy_id = "existing-work"
        folder = web_server.PROJECT_DIR / legacy_id
        folder.mkdir(parents=True)
        image = folder / "artwork.png"
        Image.new("RGB", (64, 128), "red").save(image)
        web_server._save_artwork(web_server.Artwork(
            legacy_id, "Existing", "", "legacy", "demo", "demo", "细腻纹理", [], "满版", "now", str(image)
        ))
        web_server.EXPORT_DIR.mkdir()
        (web_server.EXPORT_DIR / "old.zip").write_bytes(b"old package")

        def session(email):
            client = requests.Session()
            client.headers["Origin"] = self.base_url
            response = client.post(self.base_url + "/api/auth/login", json={"email": email, "password": password})
            self.assertEqual(response.status_code, 200, response.text)
            self.addCleanup(client.close)
            return client

        def post(client, path, **body):
            return client.post(self.base_url + path, json=body)

        def token(response):
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["url"].split("=", 1)[1]

        self.assertEqual(self.request("GET", "/api/artworks").status_code, 401)
        admin = session("admin@example.test")
        self.assertEqual(admin.get(self.base_url + f"/api/artworks/{legacy_id}/image").status_code, 200)
        self.assertEqual(admin.get(self.base_url + "/api/exports/old.zip").status_code, 200)
        old = token(post(admin, "/api/admin/accounts", email="one@example.test"))
        post(admin, "/api/admin/accounts", email="two@example.test", billing="own").raise_for_status()
        members = admin.get(self.base_url + "/api/admin/accounts").json()
        one, two = [member["id"] for member in members]
        first = token(post(admin, f"/api/admin/accounts/{one}/invite"))
        second = token(post(admin, f"/api/admin/accounts/{two}/invite"))
        redeem = "/api/auth/redeem"
        self.assertEqual(post(admin, redeem, token=old, kind="activate", password=password).status_code, 400)
        with patch("accounts.now", return_value=web_server.now() + 48 * 3600):
            self.assertEqual(post(admin, redeem, token=first, kind="activate", password=password).status_code, 400)
        for link in (first, second):
            self.assertEqual(post(admin, redeem, token=link, kind="activate", password=password).status_code, 200)
            self.assertEqual(post(admin, redeem, token=link, kind="activate", password=password).status_code, 400)
        member = session("one@example.test")
        other = session("two@example.test")
        self.assertEqual(member.get(self.base_url + "/api/artworks").json(), [])
        self.assertEqual(member.get(self.base_url + "/api/admin/accounts").status_code, 403)
        self.assertEqual(member.put(self.base_url + "/api/models", json={"profiles": []}).status_code, 403)
        self.assertEqual(member.get(self.base_url + f"/api/artworks/{legacy_id}/image").status_code, 404)
        self.assertEqual(member.get(self.base_url + "/api/exports/old.zip").status_code, 404)
        profile = {"profile_id": "same", "provider_type": "openai_images", "name": "test",
                   "model": "image-model", "base_url": "https://api.openai.com/v1", "api_key": "private-key"}
        result = other.put(self.base_url + "/api/models", json={"profiles": [profile]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("private-key", result.text)
        self.assertIn(f"member:{two}:same", self.keys)
        invalid = other.put(self.base_url + "/api/models", json={"profiles": [{**profile, "base_url": "http://127.0.0.1"}]})
        self.assertEqual(invalid.status_code, 400)
        member.put(self.base_url + "/api/draft", json={"prompt": "private draft"}).raise_for_status()
        self.assertEqual(other.get(self.base_url + "/api/draft").json(), {})
        account = store.member_usage(one)
        with store.connection(write=True) as db:
            db.execute("UPDATE accounts SET expires_at=? WHERE id=?", (web_server.now() - 1, one))
        self.assertEqual(member.get(self.base_url + "/api/account/usage").json()["status"], "retrieval")
        self.assertEqual(member.put(self.base_url + "/api/draft", json={}).status_code, 403)
        self.assertEqual(post(member, "/api/generations").status_code, 403)
        with patch("web_server.now", return_value=web_server.now() + 7 * 86400):
            self.assertEqual(member.get(self.base_url + "/api/artworks").status_code, 403)
        post(admin, f"/api/admin/accounts/{one}/renew", days=30).raise_for_status()
        self.assertGreater(store.member_usage(one)["expires_at"], account["expires_at"])
        reset = token(post(admin, f"/api/admin/accounts/{one}/reset"))
        post(admin, redeem, token=reset, kind="reset", password=password).raise_for_status()
        self.assertEqual(member.get(self.base_url + "/api/artworks").status_code, 401)
        member = session("one@example.test")
        post(admin, f"/api/admin/accounts/{one}/disable").raise_for_status()
        self.assertEqual(member.get(self.base_url + "/api/artworks").status_code, 401)

    def test_quota_reservation_and_recovery_after_service_restart(self):
        store = web_server.accounts()
        store.initialize()
        link = store.invite("member@example.test", 7, None, "shared", 10, 1_000_000, ["model"], True)
        store.redeem(link, "example-password-123", "activate")
        member = store.members()[0]
        account_id = member["id"]

        def submit(number):
            job_id = str(number)
            try:
                store.submit(account_id, {"job_id": job_id, "status": "queued"}, 600_000, "shared")
            except web_server.HTTPException as exc:
                self.assertEqual(exc.status_code, 429)
                return None
            return job_id

        with ThreadPoolExecutor(max_workers=5) as pool:
            accepted = [job_id for job_id in pool.map(submit, range(5)) if job_id is not None]
        self.assertEqual(len(accepted), 1)
        job_id = accepted[0]
        store.save_job({"job_id": job_id, "status": "running"})
        store.start_charge(job_id, 1, 600_000, "model", True)
        store.initialize()
        self.assertEqual(store.job(account_id, job_id)["status"], "failed")
        usage = store.member_usage(account_id)
        self.assertEqual(usage["spent_rmb"], 0.6)
        self.assertEqual(usage["charges"][0]["state"], "unknown")
        store.submit(account_id, {"job_id": "pending", "status": "queued"}, 400_000, "shared")
        with store.connection(write=True) as db:
            db.execute("UPDATE accounts SET expires_at=? WHERE id=?", (web_server.now() - 1, account_id))
        store.cancel_inactive()
        self.assertEqual(store.job(account_id, "pending")["status"], "cancelled")
        self.assertEqual(store.member_usage(account_id)["reserved_rmb"], 0)

    def test_shared_generation_accounts_for_actual_provider_cost(self):
        settings = self.save_seedream_profile()
        store = web_server.accounts()
        store.initialize()
        store.bootstrap("admin@example.test", "example-password-123")
        data = web_server.load_json(web_server.SETTINGS_PATH, {})
        data["profiles"][0].update(estimated_cost_rmb=0.25, max_cost_rmb=0.6)
        web_server.save_json(web_server.SETTINGS_PATH, data)
        profile_id = settings["active_profile"]
        link = store.invite("member@example.test", 7, None, "shared", 10, 1_000_000, [profile_id], False)
        store.redeem(link, "example-password-123", "activate")
        member = store.members()[0]
        cookie = {web_server.SESSION_COOKIE: store.login("member@example.test", "example-password-123", "tests")}
        headers = {"Origin": self.base_url}

        def mocked_image(*_args, report_cost, output_size):
            self.assertEqual(output_size, "1504x3008")
            report_cost(0.5)
            return Image.new("RGBA", (64, 128), "red")

        with (
            patch.object(web_server, "generate_image", side_effect=mocked_image) as generate,
            patch("workbench_core.segment_customer_subject", side_effect=AssertionError("unexpected subject detection")) as segment,
        ):
            response = self.request("POST", "/api/generations", headers=headers, cookies=cookie,
                                    json={"prompt": "blue circle", "profile_id": profile_id,
                                          "style": web_server.STYLE_OPTIONS[0], "placement": "满版"})
            self.assertEqual(response.status_code, 200, response.text)
            job_id = response.json()["job_id"]
            end = time.monotonic() + 30
            while time.monotonic() < end:
                job = store.job(member["id"], job_id)
                if job["status"] in {"succeeded", "failed"}:
                    break
                time.sleep(0.1)
            self.assertEqual(job["status"], "succeeded", job)
            self.assertFalse(job["preview_errors"], job)
            generate.assert_called_once()
            segment.assert_not_called()
        usage = store.member_usage(member["id"])
        self.assertEqual(usage["spent_rmb"], 0.5)
        self.assertEqual(usage["charges"][0]["state"], "actual")
        self.assertEqual(usage["daily_used"], 1)
        self.assertEqual(self.request("POST", "/api/generations", headers=headers, cookies=cookie,
                                      json={"prompt": "next", "profile_id": profile_id,
                                            "style": web_server.STYLE_OPTIONS[0], "placement": "满版"}).status_code, 429)
        export = self.request("POST", f"/api/artworks/{job['artwork_id']}/export", headers=headers, cookies=cookie,
                              json={"product_id": "SHARED-CASE"})
        self.assertEqual(export.status_code, 200, export.text)
        url = export.json()["download_url"]
        result = self.request("GET", url, cookies=cookie)
        self.assertEqual(result.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(result.content)) as package:
            self.assertEqual(len([name for name in package.namelist() if name.endswith(".jpg")]), 8)
            with Image.open(io.BytesIO(package.read("SHARED-CASE/SHARED-CASE_print.tif"))) as image:
                self.assertEqual(image.size, (1618, 3289))
                self.assertEqual(image.info["dpi"], (500, 500))
        admin = store.login("admin@example.test", "example-password-123", "tests")
        self.assertEqual(self.request("GET", url, cookies={web_server.SESSION_COOKIE: admin}).status_code, 404)

    def test_member_repair_uses_own_key_and_stops_retry_after_disable(self):
        store = web_server.accounts()
        store.initialize()
        password = "example-password-123"
        link = store.invite("member@example.test", 7, None, "own", 10, 0, [], False)
        store.redeem(link, password, "activate")
        account_id = store.members()[0]["id"]
        token = store.login("member@example.test", password, "tests")
        cookie = {web_server.SESSION_COOKIE: token}
        headers = {"Origin": self.base_url}
        saved = self.request("PUT", "/api/repair-model", cookies=cookie, headers=headers, json={
            "profile_id": "repair", "name": "Own repair", "model": "image-model",
            "base_url": "https://api.openai.com/v1", "api_key": "own-key",
            "estimated_cost_rmb": 0.5, "max_cost_rmb": 0.7,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertIn(f"member:{account_id}:customer-image-repair:repair", self.keys)
        source = io.BytesIO()
        prepared = Image.new("RGBA", (1132, 2264), "red")
        prepared.resize((64, 128)).save(source, format="PNG")
        mask = Image.new("L", prepared.size, 255)

        def edit(base_url, model, key, *_args, **_options):
            self.assertEqual(key, "own-key")
            store.change_member(account_id, "disable", None)
            store.cancel_waiting(account_id)
            store.change_member(account_id, "enable", None)
            return prepared, 0.4

        with patch.object(web_server, "edit_image", side_effect=edit) as editing, \
             patch.object(web_server, "segment_customer_subject", return_value=(mask, (0, 0, 64, 128), 0.2)), \
             patch.object(web_server, "compose_customer_subject", return_value=(prepared, mask)), \
             patch.object(web_server, "validate_customer_image", return_value=(False, {"within_size_cap": False}, mask)):
            response = self.request("POST", "/api/customer-images", headers=headers, cookies=cookie,
                                    files={"file": ("customer.png", source.getvalue(), "image/png")})
            self.assertEqual(response.status_code, 200, response.text)
            job_id = response.json()["job_id"]
            end = time.monotonic() + 15
            while time.monotonic() < end:
                job = store.job(account_id, job_id)
                if job["status"] == "failed":
                    break
                time.sleep(0.1)
            self.assertEqual(job["status"], "failed", job)
            editing.assert_called_once()
        usage = store.member_usage(account_id)
        self.assertEqual(usage["spent_rmb"], 0)
        self.assertEqual(usage["charges"][0]["state"], "actual")
        self.assertEqual(usage["charges"][0]["amount"], 400_000)
        self.assertEqual(self.request("GET", "/api/artworks", cookies=cookie).status_code, 401)

    def test_public_accounts_require_https_and_set_secure_session_cookie(self):
        store = web_server.accounts()
        store.initialize()
        password = "example-password-123"
        store.bootstrap("admin@example.test", password)
        with patch.dict(os.environ, {"IMPRINT_PUBLIC_URL": "https://studio.example.test"}):
            headers = {"Host": "studio.example.test", "Origin": "https://studio.example.test"}
            login = {"email": "admin@example.test", "password": password}
            self.assertEqual(self.request("POST", "/api/auth/login", headers=headers, json=login).status_code, 403)
            headers["X-Forwarded-Proto"] = "https"
            wrong_origin = self.request("POST", "/api/auth/login", headers={**headers, "Origin": "https://other.test"}, json=login)
            self.assertEqual(wrong_origin.status_code, 403)
            response = self.request("POST", "/api/auth/login", headers=headers, json=login)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn("Secure", response.headers["Set-Cookie"])
            self.assertIn("HttpOnly", response.headers["Set-Cookie"])

    def test_temporary_http_accounts_require_exact_origin_and_preserve_accounts_on_tls_cutover(self):
        store = web_server.accounts()
        store.initialize()
        password = "example-password-123"
        login = {"email": "admin@example.test", "password": password}
        store.bootstrap(login["email"], password)
        origin = "http://81.70.213.82:8088"
        headers = {"Host": "81.70.213.82:8088", "Origin": origin}
        with patch.dict(os.environ, {"IMPRINT_ALLOW_REMOTE": "1", "IMPRINT_ALLOWED_HOSTS": "81.70.213.82"}):
            self.assertEqual(self.request("POST", "/api/auth/login", headers=headers, json=login).status_code, 403)
            with patch.dict(os.environ, {"IMPRINT_TEMP_HTTP_ACCOUNTS": "1"}):
                self.assertTrue(self.request("GET", "/api/auth/session", headers=headers).json()["temporary_http"])
                self.assertEqual(self.request("GET", "/api/artworks", headers=headers).status_code, 401)
                self.assertEqual(self.request("GET", "/api/auth/session", headers={"Host": "81.70.213.82:80"}).status_code, 403)
                self.assertEqual(self.request("POST", "/api/auth/login", headers={**headers, "Origin": "https://81.70.213.82:8088"}, json=login).status_code, 403)
                response = self.request("POST", "/api/auth/login", headers=headers, json=login)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("HttpOnly", response.headers["Set-Cookie"])
                self.assertNotIn("Secure", response.headers["Set-Cookie"])
                token = response.cookies.get(web_server.SESSION_COOKIE)
                invitation = self.request("POST", "/api/admin/accounts", headers=headers,
                                          cookies={web_server.SESSION_COOKIE: token},
                                          json={"email": "member@example.test"})
                self.assertEqual(invitation.status_code, 200, invitation.text)
                self.assertTrue(invitation.json()["url"].startswith(origin + "/#activate="))
                with patch.dict(os.environ, {"IMPRINT_PUBLIC_URL": "https://ywgzt.com"}):
                    self.assertEqual(self.request("GET", "/api/auth/session", headers=headers).status_code, 403)
                    store.revoke_login_links()
                    self.assertIsNone(store.session(token))
                    with store.connection() as db:
                        self.assertFalse(db.execute("SELECT 1 FROM links").fetchone())
                    tls = {"Host": "ywgzt.com", "Origin": "https://ywgzt.com", "X-Forwarded-Proto": "https"}
                    response = self.request("POST", "/api/auth/login", headers=tls, json=login)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertIn("Secure", response.headers["Set-Cookie"])
                    self.assertEqual(store.members()[0]["email"], "member@example.test")

    def test_prompt_preview_uses_the_shared_camera_safe_prompt_builder(self):
        self.save_seedream_profile()
        fields = {
            "prompt": "主体放在画面上方",
            "style": "平面插画",
            "placement": "满版",
            "profile_id": "seedream-test",
        }
        response = self.request(
            "POST",
            "/api/prompt-preview",
            json=fields,
        )
        self.assertEqual(response.status_code, 200, response.text)
        prompt = response.json()["prompt"]
        self.assertIn(fields["prompt"], prompt)
        for requirement in DIRECT_SUBJECT_REQUIREMENTS:
            self.assertIn(requirement, prompt)
        self.assertIn("紫色", prompt)
        self.assertIn("黄色", prompt)
        self.assertIn("自动配色", prompt)
        self.assertLessEqual(len(prompt), 600)

        invalid = self.request("POST", "/api/prompt-preview", json={"prompt": ""})
        self.assertEqual(invalid.status_code, 400)
        long_fields = {**fields, "prompt": "圣诞树" * 210}
        self.assertEqual(self.request("POST", "/api/prompt-preview", json=long_fields).status_code, 422)
        with patch.object(web_server, "generate_image") as generate:
            self.assertEqual(self.request("POST", "/api/generations", json=long_fields).status_code, 422)
        generate.assert_not_called()

    def test_public_host_can_be_explicitly_enabled_and_origin_must_match(self):
        with patch.dict(os.environ, {
            "IMPRINT_ALLOW_REMOTE": "1",
            "IMPRINT_ALLOWED_HOSTS": "studio.example",
        }):
            allowed = self.request(
                "GET",
                "/api/health",
                headers={"Host": "studio.example", "Origin": "http://studio.example"},
            )
            rejected = self.request(
                "GET",
                "/api/health",
                headers={"Host": "studio.example", "Origin": "http://other.example"},
            )
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(rejected.status_code, 403)

    def test_api_keys_fall_back_to_a_private_file_without_a_system_keyring(self):
        unavailable = web_server.keyring.errors.NoKeyringError("no system keyring")
        with patch.object(web_server.keyring, "set_password", side_effect=unavailable), patch.object(
            web_server.keyring, "get_password", side_effect=unavailable
        ):
            web_server._set_api_key("profile", "server-secret")
            self.assertEqual(web_server._get_api_key("profile"), "server-secret")
        self.assertEqual(json.loads(web_server.API_KEYS_PATH.read_text(encoding="utf-8")), {"profile": "server-secret"})
        if os.name != "nt":
            self.assertEqual(web_server.API_KEYS_PATH.stat().st_mode & 0o777, 0o600)

    def test_model_key_is_saved_but_never_returned_and_catalog_test_does_not_generate(self):
        saved = self.save_seedream_profile()
        encoded = json.dumps(saved, ensure_ascii=False)
        self.assertNotIn("test-secret-that-must-not-leak", encoded)
        self.assertTrue(saved["profiles"][0]["has_api_key"])
        catalog_response = Mock(ok=True, status_code=200)
        catalog_response.json.return_value = {"data": [{"id": "seedream-image-v5.0-pro"}]}
        with patch.object(web_server, "_fetch_model_catalog", return_value=catalog_response) as catalog, patch.object(web_server, "generate_image") as generate:
            result = self.request("POST", "/api/models/test", json={"profile_id": "seedream-test"}).json()
        self.assertTrue(result["ok"])
        self.assertIn("没有生成图片", result["message"])
        catalog.assert_called_once()
        generate.assert_not_called()

    def test_customer_repair_profile_is_separate_and_key_is_not_returned(self):
        saved = self.request(
            "PUT",
            "/api/repair-model",
            json={
                "profile_id": "repair-test",
                "name": "Repair image model",
                "base_url": "https://repair.example.test/v1",
                "model": "image-edit-model",
                "estimated_cost_rmb": 0.5,
                "api_key": "repair-secret",
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        profile = saved.json()["profile"]
        self.assertTrue(profile["has_api_key"])
        self.assertNotIn("api_key", profile)
        self.assertEqual(profile["profile_id"], "repair-test")
        self.assertEqual(self.keys["customer-image-repair:repair-test"], "repair-secret")
        public = self.request("GET", "/api/repair-model").json()["profile"]
        self.assertEqual(public["model"], "image-edit-model")
        self.assertNotIn("repair-secret", json.dumps(public))

    def test_repair_model_test_checks_catalog_and_route_without_editing_an_image(self):
        self.request(
            "PUT",
            "/api/repair-model",
            json={
                "profile_id": "repair-probe",
                "name": "Repair image model",
                "base_url": "https://repair.example.test/v1",
                "model": "image-edit-model",
                "estimated_cost_rmb": 0.5,
                "api_key": "repair-secret",
            },
        )
        catalog = Mock(ok=True, status_code=200)
        catalog.json.return_value = {"data": [{"id": "image-edit-model"}]}
        with patch.object(web_server, "_fetch_model_catalog", return_value=catalog), \
             patch.object(web_server, "probe_image_edit_endpoint", return_value=(True, "edit route available")) as probe, \
             patch.object(web_server, "edit_image") as edit:
            response = self.request("POST", "/api/repair-model/test")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["ok"])
        probe.assert_called_once()
        edit.assert_not_called()

    def test_customer_upload_preserves_original_and_failed_diagnostics_without_creating_artwork(self):
        self.request(
            "PUT",
            "/api/repair-model",
            json={
                "profile_id": "repair-upload",
                "name": "Repair image model",
                "base_url": "https://repair.example.test/v1",
                "model": "image-edit-model",
                "estimated_cost_rmb": 0.5,
                "api_key": "repair-secret",
            },
        )
        image_buffer = io.BytesIO()
        Image.new("RGB", (96, 96), (120, 80, 40)).save(image_buffer, format="PNG")
        with patch.object(web_server.GENERATION_EXECUTOR, "submit", return_value=None):
            response = self.request(
                "POST",
                "/api/customer-images",
                files={"file": ("customer.png", image_buffer.getvalue(), "image/png")},
                data={"description": "keep the main subject"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        intake_folder = web_server.PROJECT_DIR / f"intake_{task['intake_id']}"
        self.assertTrue((intake_folder / "original_upload").is_file())
        with patch.object(web_server, "segment_customer_subject", side_effect=RuntimeError("mock segmentation failure")):
            web_server._run_customer_image_job(
                task["job_id"],
                web_server.RepairProfile("repair-upload", "Repair image model", "https://repair.example.test/v1", "image-edit-model", 0.5),
                "repair-secret",
            )
        processing = json.loads((intake_folder / "processing.json").read_text(encoding="utf-8"))
        self.assertEqual(processing["status"], "failed")
        self.assertIn("mock segmentation failure", processing["message"])
        self.assertTrue((intake_folder / "original_upload").is_file())
        self.assertEqual(web_server._all_artworks(), [])

    def test_case_extraction_is_local_and_creates_artwork_with_original_preserved(self):
        image_buffer = io.BytesIO()
        source = Image.new("RGB", (240, 360), (30, 30, 30))
        ImageDraw.Draw(source).rectangle((35, 20, 205, 340), outline=(230, 230, 230), width=8, fill=(180, 120, 80))
        source.save(image_buffer, format="PNG")
        with patch.object(web_server.GENERATION_EXECUTOR, "submit", return_value=None):
            response = self.request(
                "POST", "/api/case-extractions",
                files={"file": ("case.png", image_buffer.getvalue(), "image/png")},
            )
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        self.assertEqual(task["job_type"], "case_extraction")
        intake = task["intake_id"]
        folder = web_server.PROJECT_DIR / f"case_extraction_{intake}"
        self.assertTrue((folder / "original_upload").is_file())
        self.assertTrue((folder / "original_normalized.png").is_file())
        with patch.object(web_server, "detect_case_surface", return_value=(((35, 20), (205, 20), (205, 340), (35, 340)), 0.95)), \
             patch.object(web_server, "extract_case_print", return_value=Image.new("RGBA", (1132, 2264), (160, 100, 70, 255))), \
             patch.object(web_server, "_render_artwork_scene"):
            web_server._run_case_extraction_job(task["job_id"])
        result = self.request("GET", f"/api/case-extractions/{intake}").json()
        self.assertEqual(result["status"], "succeeded")
        artwork = web_server._load_artwork(result["artwork_id"])
        self.assertEqual(artwork.source_type, "case_extraction")
        self.assertEqual(artwork.model, "local-opencv")
        self.assertTrue((web_server._artwork_folder(artwork.artwork_id) / "case_source" / "original.png").is_file())

    def test_case_extraction_source_requires_matching_account_owner(self):
        intake_id = "private-case-extraction"
        owner = {"id": "case-owner", "role": "member"}
        owner_token = web_server.ACCOUNT.set(owner)
        try:
            folder = web_server._case_extraction_folder(intake_id)
            folder.mkdir(parents=True)
            web_server.save_json(folder / "processing.json", {"intake_id": intake_id, "account_id": owner["id"]})
            source = folder / "original_normalized.png"
            Image.new("RGB", (24, 48), "red").save(source)
            account_store = Mock()
            account_store.job.side_effect = lambda account_id, _job_id: (
                {"job_id": "case-job"} if account_id == owner["id"] else (_ for _ in ()).throw(web_server.HTTPException(404))
            )
            with patch.object(web_server, "accounts", return_value=account_store):
                self.assertEqual(web_server._require_case_extraction_owner(intake_id), folder)

            web_server.ACCOUNT.set({"id": "another-member", "role": "member"})
            with patch.object(web_server, "accounts", return_value=account_store):
                with self.assertRaises(web_server.HTTPException) as caught:
                    web_server._require_case_extraction_owner(intake_id)
            self.assertEqual(caught.exception.status_code, 404)
        finally:
            web_server.ACCOUNT.reset(owner_token)

    def test_case_extraction_manual_corner_retry_is_available_after_detection_failure(self):
        image_buffer = io.BytesIO()
        Image.new("RGB", (120, 180), (90, 90, 90)).save(image_buffer, format="PNG")
        with patch.object(web_server.GENERATION_EXECUTOR, "submit", return_value=None):
            response = self.request("POST", "/api/case-extractions", files={"file": ("case.png", image_buffer.getvalue(), "image/png")})
        task = response.json()
        with web_server.JOBS_LOCK:
            web_server.JOBS[task["job_id"]]["status"] = "needs_correction"
            web_server.JOBS[task["job_id"]]["stage"] = "needs_correction"
        with patch.object(web_server.GENERATION_EXECUTOR, "submit", return_value=None):
            response = self.request("PUT", f"/api/case-extractions/{task['intake_id']}/corners", json={
                "corners": [[10, 10], [110, 10], [110, 170], [10, 170]],
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "queued")
        with web_server.JOBS_LOCK:
            self.assertEqual(web_server.JOBS[task["job_id"]]["corners"], [[10.0, 10.0], [110.0, 10.0], [110.0, 170.0], [10.0, 170.0]])

    def test_case_extraction_is_local_and_creates_artwork_with_previews(self):
        source = Image.new("RGB", (600, 1000), "white")
        buffer = io.BytesIO()
        source.save(buffer, format="PNG")
        corners = ((120.0, 80.0), (470.0, 120.0), (440.0, 920.0), (140.0, 900.0))
        extracted = Image.new("RGBA", (web_server.COMPOSITION_WIDTH, web_server.COMPOSITION_HEIGHT), (20, 80, 160, 255))
        with patch.object(web_server.GENERATION_EXECUTOR, "submit", return_value=None):
            response = self.request("POST", "/api/case-extractions", files={"file": ("case.png", buffer.getvalue(), "image/png")})
        self.assertEqual(response.status_code, 200, response.text)
        receipt = response.json()
        with patch.object(web_server, "detect_case_surface", return_value=(corners, 0.91)), \
             patch.object(web_server, "extract_case_print", return_value=extracted), \
             patch.object(web_server, "_render_artwork_scene") as render_scene:
            web_server._run_case_extraction_job(receipt["job_id"])
        payload = self.request("GET", f"/api/case-extractions/{receipt['intake_id']}").json()
        self.assertEqual(payload["status"], "succeeded")
        self.assertTrue(payload["artwork_id"])
        self.assertEqual(render_scene.call_count, 8)
        artwork = self.request("GET", f"/api/artworks/{payload['artwork_id']}")
        self.assertEqual(artwork.status_code, 200, artwork.text)
        self.assertEqual(artwork.json()["source_type"], "case_extraction")

    def test_signed_in_case_extraction_retries_uncertain_corners_once(self):
        source = Image.new("RGB", (600, 1000), "white")
        buffer = io.BytesIO()
        source.save(buffer, format="PNG")
        corners = [[120, 80], [470, 120], [440, 920], [140, 900]]
        store = web_server.accounts()
        store.initialize()
        email, password = "admin@example.test", "example-password-123"
        store.bootstrap(email, password)
        session = {
            "cookies": {web_server.SESSION_COOKIE: store.login(email, password, "tests")},
            "headers": {"Origin": self.base_url},
        }
        extracted = Image.new("RGBA", (web_server.COMPOSITION_WIDTH, web_server.COMPOSITION_HEIGHT), (1, 2, 3, 255))
        with patch.object(web_server.GENERATION_EXECUTOR, "submit") as submit, \
             patch.object(web_server, "extract_case_print", return_value=extracted) as extract, \
             patch.object(web_server, "_render_artwork_scene") as render:
            response = self.request("POST", "/api/case-extractions",
                                    files={"file": ("case.png", buffer.getvalue(), "image/png")}, **session)
            self.assertEqual(response.status_code, 200, response.text)
            path = f"/api/case-extractions/{response.json()['intake_id']}"
            worker, *args = submit.call_args.args
            with patch.object(web_server, "detect_case_surface", return_value=(corners, 0.45)):
                worker(*args)
            failed = self.request("GET", path, **session).json()
            self.assertEqual(failed["status"], "needs_correction")
            self.assertEqual(failed["corners"], corners)
            extract.assert_not_called()
            invalid = self.request("PUT", path + "/corners",
                                   json={"corners": [corners[0], corners[2], corners[1], corners[3]]}, **session)
            self.assertEqual(invalid.status_code, 400, invalid.text)
            retry = self.request("PUT", path + "/corners", json={"corners": corners}, **session)
            self.assertEqual(retry.status_code, 200, retry.text)
            duplicate = self.request("PUT", path + "/corners", json={"corners": corners}, **session)
            self.assertEqual(duplicate.status_code, 409, duplicate.text)
            worker, *args = submit.call_args.args
            worker(*args)
            self.assertEqual(render.call_count, 8)
        done = self.request("GET", path, **session).json()
        self.assertEqual(done["status"], "succeeded")

    def test_customer_repair_retries_within_budget_then_saves_validated_artwork(self):
        self.request(
            "PUT",
            "/api/repair-model",
            json={
                "profile_id": "repair-success",
                "name": "Repair image model",
                "base_url": "https://repair.example.test/v1",
                "model": "image-edit-model",
                "estimated_cost_rmb": 0.5,
                "api_key": "repair-secret",
            },
        )
        image_buffer = io.BytesIO()
        Image.new("RGB", (96, 96), (120, 80, 40)).save(image_buffer, format="PNG")
        with patch.object(web_server.GENERATION_EXECUTOR, "submit", return_value=None):
            response = self.request(
                "POST",
                "/api/customer-images",
                files={"file": ("customer.png", image_buffer.getvalue(), "image/png")},
                data={"description": "keep the main subject"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()
        prepared = Image.new("RGBA", (1132, 2264), (230, 220, 210, 255))
        keep_mask = Image.new("L", prepared.size, 0)
        keep_mask.paste(255, (350, 1400, 780, 1950))
        failed_validation = {"outside_safe_ratio": 0.08, "within_size_cap": False, "subject_bounds": [0, 0, 900, 900]}
        passed_validation = {"outside_safe_ratio": 0.0, "within_size_cap": True, "subject_bounds": [350, 1400, 780, 1950]}
        validation_results = [
            (False, failed_validation, keep_mask),
            (True, passed_validation, keep_mask),
        ]
        edit_results = [(prepared.copy(), 0.4), (prepared.copy(), 0.6)]
        with patch.object(web_server, "segment_customer_subject", return_value=(keep_mask, (350, 1400, 780, 1950), 0.12)), \
             patch.object(web_server, "compose_customer_subject", return_value=(prepared.copy(), keep_mask)), \
             patch.object(web_server, "validate_customer_image", side_effect=validation_results), \
             patch("web_server.edit_image", side_effect=edit_results) as edit, \
             patch.object(web_server, "_render_artwork_scene"):
            web_server._run_customer_image_job(
                task["job_id"],
                web_server.RepairProfile("repair-success", "Repair image model", "https://repair.example.test/v1", "image-edit-model", 0.5),
                "repair-secret",
            )
        result = self.request("GET", f"/api/generations/{task['job_id']}").json()
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["attempt"], 2)
        self.assertAlmostEqual(result["spent_rmb"], 1.0)
        self.assertEqual(len(result["attempt_log"]), 2)
        self.assertEqual(edit.call_count, 2)
        artwork = web_server._load_artwork(result["artwork_id"])
        self.assertEqual(artwork.source_type, "customer_upload")
        self.assertEqual(artwork.validation_status, "passed")
        self.assertEqual(len(web_server._all_artworks()), 1)

    def test_customer_repair_stops_before_next_attempt_when_remaining_budget_is_too_low(self):
        self.request(
            "PUT",
            "/api/repair-model",
            json={
                "profile_id": "repair-budget",
                "name": "Repair image model",
                "base_url": "https://repair.example.test/v1",
                "model": "image-edit-model",
                "estimated_cost_rmb": 1.0,
                "api_key": "repair-secret",
            },
        )
        image_buffer = io.BytesIO()
        Image.new("RGB", (96, 96), (120, 80, 40)).save(image_buffer, format="PNG")
        with patch.object(web_server.GENERATION_EXECUTOR, "submit", return_value=None):
            response = self.request(
                "POST",
                "/api/customer-images",
                files={"file": ("customer.png", image_buffer.getvalue(), "image/png")},
                data={"description": "keep the main subject"},
            )
        task = response.json()
        prepared = Image.new("RGBA", (1132, 2264), (230, 220, 210, 255))
        keep_mask = Image.new("L", prepared.size, 0)
        keep_mask.paste(255, (350, 1400, 780, 1950))
        failed_validation = {"outside_safe_ratio": 0.08, "within_size_cap": False, "subject_bounds": [0, 0, 900, 900]}
        with patch.object(web_server, "segment_customer_subject", return_value=(keep_mask, (350, 1400, 780, 1950), 0.12)), \
             patch.object(web_server, "compose_customer_subject", return_value=(prepared.copy(), keep_mask)), \
             patch.object(web_server, "validate_customer_image", return_value=(False, failed_validation, keep_mask)), \
             patch("web_server.edit_image", return_value=(prepared.copy(), 1.5)) as edit:
            web_server._run_customer_image_job(
                task["job_id"],
                web_server.RepairProfile("repair-budget", "Repair image model", "https://repair.example.test/v1", "image-edit-model", 1.0),
                "repair-secret",
            )
        result = self.request("GET", f"/api/generations/{task['job_id']}").json()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["attempt"], 1)
        self.assertAlmostEqual(result["spent_rmb"], 1.5)
        self.assertEqual(edit.call_count, 1)
        self.assertIn("剩余预算", result["message"])
        self.assertEqual(web_server._all_artworks(), [])

    def test_customer_artwork_export_is_blocked_without_passed_validation(self):
        artwork = web_server.Artwork(
            "unsafe", "Unsafe upload", "", "repair", "edit-model", "template", "repair", [], "full", "now", "",
            source_type="customer_upload", validation_status="failed",
        )
        with self.assertRaisesRegex(ValueError, "禁止导出"):
            web_server._create_delivery(artwork, "TEST-UNSAFE")

    def test_customer_artwork_export_rechecks_the_current_transformed_print_canvas(self):
        artwork_folder = web_server.PROJECT_DIR / "customer-transform"
        artwork_folder.mkdir(parents=True, exist_ok=True)
        image_path = artwork_folder / "artwork.png"
        Image.new("RGBA", (1132, 2264), (200, 20, 20, 255)).save(image_path)
        artwork = web_server.Artwork(
            "customer-transform", "Transformed upload", "", "repair", "edit-model", "template", "repair", [], "full", "now", str(image_path),
            scale=200, source_type="customer_upload", validation_status="passed",
        )
        with patch.object(web_server, "validate_customer_image", return_value=(False, {"within_size_cap": False}, Image.new("L", (1132, 2264), 0))) as validate:
            with self.assertRaisesRegex(ValueError, "变换后未通过"):
                web_server._create_delivery(artwork, "TEST-TRANSFORM")
        validate.assert_called_once()
        self.assertFalse((web_server.EXPORT_DIR / "TEST-TRANSFORM").exists())

    def test_legacy_settings_key_moves_to_credential_store_before_api_response(self):
        settings_path = web_server.SETTINGS_PATH
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({
            "active_profile": "legacy-seedream",
            "profiles": [{
                "profile_id": "legacy-seedream",
                "name": "Seedream 旧配置",
                "base_url": "https://tokenhub.example.test/v1",
                "model": "seedream-image-v5.0-pro",
                "api_key": "legacy-cleartext-key",
            }],
        }), encoding="utf-8")
        response = self.request("GET", "/api/models")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("legacy-cleartext-key", response.text)
        self.assertTrue(response.json()["profiles"][0]["has_api_key"])
        disk_text = settings_path.read_text(encoding="utf-8")
        self.assertNotIn("api_key", disk_text)

    def test_direct_preview_and_delivery_share_uncropped_saved_artwork(self):
        self.save_seedream_profile()
        generated = Image.new("RGBA", (48, 96), (40, 95, 180, 255))
        draw = ImageDraw.Draw(generated)
        draw.line((0, 0, 47, 0), fill="red", width=2)
        draw.line((0, 95, 47, 95), fill="black", width=2)
        draw.line((0, 0, 0, 95), fill="yellow", width=2)
        draw.line((47, 0, 47, 95), fill="green", width=2)
        fields = {
            "prompt": "靛蓝与金色的赛车大特写，标志放顶部",
            "profile_id": "seedream-test",
            "style": "细腻纹理",
            "placement": "满版",
            "palette": ["靛蓝", "金色"],
        }
        prompt_preview = self.request("POST", "/api/prompt-preview", json=fields)
        self.assertEqual(prompt_preview.status_code, 200, prompt_preview.text)
        with (
            patch.object(web_server, "generate_image", return_value=generated) as generate,
            patch("workbench_core.segment_customer_subject", side_effect=AssertionError("unexpected subject detection")) as segment,
        ):
            response = self.request("POST", "/api/generations", json=fields)
            self.assertEqual(response.status_code, 200, response.text)
            job = self.wait_for_generation(response.json()["job_id"])
        self.assertEqual(job["status"], "succeeded", job)
        self.assertFalse(job["preview_errors"], job)
        generate.assert_called_once()
        segment.assert_not_called()
        sent_prompt = generate.call_args.args[4]
        self.assertEqual(sent_prompt, prompt_preview.json()["prompt"])
        for requirement in (*DIRECT_SUBJECT_REQUIREMENTS, "车头", "车尾", "车轮", "标志", "文字"):
            self.assertIn(requirement, sent_prompt.partition("\n")[2])
        self.assertEqual(generate.call_args.kwargs["output_size"], "1504x3008")
        artwork_id = job["artwork_id"]
        artwork_url = f"/api/artworks/{artwork_id}"
        artworks = self.request("GET", "/api/artworks").json()
        self.assertEqual(len(artworks), 1)
        self.assertEqual(artworks[0]["artwork_id"], artwork_id)
        self.assertEqual(artworks[0]["palette"], [])
        self.assertEqual(artworks[0]["render_mode"], "direct")
        self.assertEqual(artworks[0]["composition_check"]["status"], "manual")
        self.assertTrue(all(scene["ready"] for scene in artworks[0]["previews"]))
        self.assertEqual(artworks[0]["preview_renderer_version"], web_server.DIRECT_RENDERER_VERSION)
        self.assertEqual(artworks[0]["expected_preview_renderer_version"], web_server.DIRECT_RENDERER_VERSION)
        refreshed = self.request("GET", artwork_url)
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        current = refreshed.json()
        self.assertEqual(current["previews"], artworks[0]["previews"])
        self.assertIn("?v=", current["image_url"])
        self.assertTrue(all("?v=" in scene["url"] for scene in current["previews"]))
        first_print = self.request(
            "GET",
            f"{artwork_url}/print-preview.png?v={current['print_preview_version']}",
        )
        self.assertEqual(first_print.status_code, 200)
        self.assertEqual(first_print.headers.get("Cache-Control"), web_server.IMAGE_CACHE_CONTROL)
        whole_image = generated.resize((1618, 3289), Image.Resampling.LANCZOS)
        with Image.open(io.BytesIO(first_print.content)) as print_preview:
            self.assertEqual(print_preview.size, whole_image.size)
            self.assertTrue(print_preview.tobytes() == whole_image.tobytes(), "Print preview changed the original edges")
        artwork = web_server._load_artwork(artwork_id)
        first_version = web_server._print_preview_version(artwork)
        cached_path = web_server._ensure_print_preview(artwork, first_version)
        cached_mtime = cached_path.stat().st_mtime_ns
        second_print = self.request(
            "GET",
            f"{artwork_url}/print-preview.png?v={first_version}",
        )
        self.assertEqual(second_print.status_code, 200)
        self.assertEqual(cached_path.stat().st_mtime_ns, cached_mtime)
        self.assertEqual(self.request("GET", current["image_url"]).headers.get("Cache-Control"), web_server.IMAGE_CACHE_CONTROL)
        self.assertEqual(self.request("GET", current["previews"][0]["url"]).headers.get("Cache-Control"), web_server.IMAGE_CACHE_CONTROL)
        rejected = self.request("PUT", artwork_url, json={"scale": 125, "rotation": 12})
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(self.request("GET", artwork_url).json()["print_preview_version"], first_version)
        export = self.request("POST", f"{artwork_url}/export", json={"product_id": "CASE 001"})
        self.assertEqual(export.status_code, 200, export.text)
        first_record = export.json()["export"]
        self.assertEqual(first_record["product_id"], "CASE_001")
        self.assertTrue(first_record["download_available"])
        archive_response = self.request("GET", export.json()["download_url"])
        with zipfile.ZipFile(io.BytesIO(archive_response.content)) as archive:
            names = archive.namelist()
            self.assertEqual(sum(name.endswith(".jpg") for name in names), 8)
            self.assertIn("CASE_001/delivery_manifest.json", names)
            with Image.open(io.BytesIO(archive.read("CASE_001/CASE_001_print.tif"))) as production:
                self.assertEqual(production.size, (1618, 3289))
                self.assertEqual(production.info["dpi"], (500, 500))
                self.assertTrue(production.tobytes() == whole_image.tobytes(), "Print export diverged from the preview")
            for index, scene in enumerate(current["previews"], 1):
                preview = self.request("GET", scene["url"])
                self.assertEqual(preview.status_code, 200, preview.text)
                with Image.open(io.BytesIO(preview.content)) as image:
                    self.assertEqual(image.size, (1000, 1000))
                    expected_jpg = io.BytesIO()
                    image.convert("RGB").save(expected_jpg, format="JPEG", quality=95)
                self.assertTrue(
                    archive.read(f"CASE_001/CASE_001_scene_{index:02d}.jpg") == expected_jpg.getvalue(),
                    f"Scene {index} export diverged from the preview",
                )
        self.assertEqual(self.next_export_product_id(), "CASE_002")
        second_export = self.request("POST", f"{artwork_url}/export", json={})
        self.assertEqual(second_export.status_code, 200, second_export.text)
        second_result = second_export.json()
        self.assertEqual(second_result["product_id"], "CASE_002")
        self.assertNotEqual(first_record["filename"], second_result["export"]["filename"])
        second_download = self.request("GET", second_result["download_url"])
        self.assertEqual(second_download.status_code, 200)
        self.assertIn('filename="CASE_002.zip"', second_download.headers["Content-Disposition"])
        with zipfile.ZipFile(io.BytesIO(second_download.content)) as archive:
            manifest = json.loads(archive.read("CASE_002/delivery_manifest.json"))
            self.assertEqual(manifest["product_id"], "CASE_002")
            self.assertIn("CASE_002/CASE_002_print.tif", archive.namelist())
            self.assertIn("CASE_002/CASE_002_scene_08.jpg", archive.namelist())
        self.assertEqual(self.request("GET", "/api/artworks").json(), [])
        records = self.request("GET", "/api/exports").json()["exports"]
        self.assertEqual({item["product_id"] for item in records}, {"CASE_001", "CASE_002"})
        self.assertEqual(len(records), 2)

    def test_product_id_follows_successful_exports_without_advancing_on_redownload(self):
        self.save_artwork_fixture("numbered-delivery")
        path = "/api/artworks/numbered-delivery/export"
        with patch.object(web_server, "_create_delivery", side_effect=self.mock_delivery):
            self.assertEqual(self.next_export_product_id(), "SH01")
            for body, expected, following in (
                ({}, "SH01", "SH02"),
                ({"product_id": None}, "SH02", "SH03"),
                ({"product_id": "ABC007"}, "ABC007", "ABC008"),
                ({"product_id": "SAMPLE"}, "SAMPLE", "ABC008"),
                ({"product_id": "  "}, "ABC008", "ABC009"),
            ):
                with self.subTest(body=body):
                    result = self.request("POST", path, json=body)
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(result.json()["export"]["product_id"], expected)
                    self.assertEqual(self.next_export_product_id(), following)
        exports = self.request("GET", "/api/exports").json()["exports"]
        self.assertEqual({item["product_id"] for item in exports}, {"SH01", "SH02", "ABC007", "SAMPLE", "ABC008"})
        old_export = next(item for item in exports if item["product_id"] == "SH01")
        response = self.request("GET", old_export["download_url"])
        self.assertEqual(response.status_code, 200)
        self.assertIn('filename="SH01.zip"', response.headers["Content-Disposition"])
        self.assertEqual(self.next_export_product_id(), "ABC009")

    def test_product_ids_continue_from_highest_suffix_in_each_historical_series(self):
        self.save_artwork_fixture("historical-numbering")
        for index, product_id in enumerate(("ABC999", "sh99", "SH04", "SAMPLE"), 1):
            self.save_export_fixture("historical-numbering", product_id, created_at=f"2025-01-0{index}T03:04:05")
        path = "/api/artworks/historical-numbering/export"
        self.assertEqual(self.next_export_product_id(), "SH100")
        with patch.object(web_server, "_create_delivery", side_effect=self.mock_delivery):
            automatic = self.request("POST", path, json={})
            self.assertEqual(automatic.status_code, 200, automatic.text)
            self.assertEqual(automatic.json()["product_id"], "SH100")
            manual = self.request("POST", path, json={"product_id": "ABC007"})
            self.assertEqual(manual.status_code, 200, manual.text)
            self.assertEqual(manual.json()["product_id"], "ABC007")
            self.assertEqual(self.next_export_product_id(), "ABC1000")

    def test_concurrent_automatic_exports_use_distinct_numbers(self):
        artwork_ids = ("numbered-tab-one", "numbered-tab-two")
        for artwork_id in artwork_ids:
            self.save_artwork_fixture(artwork_id)
        ready = threading.Barrier(len(artwork_ids))

        def export_from_tab(artwork_id):
            self.assertEqual(self.next_export_product_id(), "SH01")
            ready.wait(timeout=5)
            result = self.request("POST", f"/api/artworks/{artwork_id}/export", json={})
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()["export"]

        def slow_delivery(artwork, product_id):
            time.sleep(0.15)
            return self.mock_delivery(artwork, product_id)

        with patch.object(web_server, "_create_delivery", side_effect=slow_delivery):
            with ThreadPoolExecutor(max_workers=len(artwork_ids)) as executor:
                records = list(executor.map(export_from_tab, artwork_ids))
        self.assertEqual({record["product_id"] for record in records}, {"SH01", "SH02"})
        self.assertEqual({record["artwork_id"] for record in records}, set(artwork_ids))
        self.assertEqual(self.next_export_product_id(), "SH03")

    def test_automatic_export_series_are_account_scoped(self):
        store = web_server.accounts()
        store.initialize()
        password = "example-password-123"
        clients = []
        for email in ("one@example.test", "two@example.test"):
            invite = store.invite(email, 7, None, "own", 10, 0, [], False)
            store.redeem(invite, password, "activate")
            account_id = next(member["id"] for member in store.members() if member["email"] == email)
            self.save_artwork_fixture("member-numbered-delivery", account_id=account_id)
            clients.append({
                "headers": {"Origin": self.base_url},
                "cookies": {web_server.SESSION_COOKIE: store.login(email, password, "tests")},
            })
        owner, other = clients
        path = "/api/artworks/member-numbered-delivery/export"
        with patch.object(web_server, "_create_delivery", side_effect=self.mock_delivery):
            manual = self.request("POST", path, json={"product_id": "ABC007"}, **owner)
            self.assertEqual(manual.status_code, 200, manual.text)
            self.assertEqual(self.next_export_product_id(**owner), "ABC008")
            self.assertEqual(self.next_export_product_id(**other), "SH01")
            automatic = self.request("POST", path, json={}, **other)
            self.assertEqual(automatic.status_code, 200, automatic.text)
            self.assertEqual(automatic.json()["product_id"], "SH01")
        self.assertEqual(self.next_export_product_id(**owner), "ABC008")
        self.assertEqual(self.next_export_product_id(**other), "SH02")

    def test_existing_delivery_manifests_are_imported_and_hide_work(self):
        self.save_artwork_fixture("historical-export")
        export_root = web_server.EXPORT_DIR
        export_root.mkdir(parents=True, exist_ok=True)
        archive_path = export_root / "historic-case.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("OLD_CASE/delivery_manifest.json", json.dumps({
                "artwork_id": "historical-export",
                "product_id": "OLD_CASE",
                "model": "previous-model",
                "created_at": "2025-01-02T03:04:05",
            }))
        self.assertEqual(self.request("GET", "/api/artworks").json(), [])
        exports = self.request("GET", "/api/exports").json()["exports"]
        self.assertEqual(len(exports), 1)
        self.assertEqual(exports[0]["filename"], "historic-case.zip")
        self.assertEqual(exports[0]["product_id"], "OLD_CASE")
        self.assertTrue(exports[0]["artwork_available"])
        self.assertEqual(self.request("GET", exports[0]["download_url"]).status_code, 200)

    def test_export_registration_failure_removes_zip_and_keeps_work_listed(self):
        self.save_artwork_fixture("registration-failure")
        path = "/api/artworks/registration-failure/export"
        with patch.object(web_server, "_create_delivery", side_effect=OSError("zip unavailable")):
            failed_zip = self.request("POST", path, json={})
        self.assertEqual(failed_zip.status_code, 422, failed_zip.text)
        self.assertEqual(self.next_export_product_id(), "SH01")
        with patch.object(web_server, "_create_delivery", side_effect=self.mock_delivery):
            with patch.object(web_server, "_record_export", side_effect=OSError("index unavailable")):
                failed_registration = self.request("POST", path, json={})
            self.assertEqual(failed_registration.status_code, 422, failed_registration.text)
            self.assertEqual(list(web_server.EXPORT_DIR.glob("*.zip")), [])
            self.assertEqual([item["artwork_id"] for item in self.request("GET", "/api/artworks").json()], ["registration-failure"])
            self.assertEqual(self.request("GET", "/api/exports").json()["exports"], [])
            self.assertEqual(self.next_export_product_id(), "SH01")
            retried = self.request("POST", path, json={})
            self.assertEqual(retried.status_code, 200, retried.text)
            self.assertEqual(retried.json()["product_id"], "SH01")
            self.assertEqual(self.next_export_product_id(), "SH02")

    def test_export_history_is_scoped_to_active_member(self):
        accounts = ("member-one", "member-two")
        for member_id, artwork_id, product_id in (
            (accounts[0], "same-id", "ONE"),
            (accounts[1], "same-id", "TWO"),
        ):
            root = web_server.EXPORT_DIR / "members" / member_id
            root.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(root / f"{product_id.lower()}.zip", "w") as archive:
                archive.writestr("case/delivery_manifest.json", json.dumps({
                    "artwork_id": artwork_id,
                    "product_id": product_id,
                }))
        previous = web_server.ACCOUNT.set({"id": accounts[0], "role": "member", "billing": "own"})
        try:
            one_exports = web_server.list_exports()["exports"]
            self.assertEqual([item["product_id"] for item in one_exports], ["ONE"])
        finally:
            web_server.ACCOUNT.reset(previous)
        previous = web_server.ACCOUNT.set({"id": accounts[1], "role": "member", "billing": "own"})
        try:
            two_exports = web_server.list_exports()["exports"]
            self.assertEqual([item["product_id"] for item in two_exports], ["TWO"])
        finally:
            web_server.ACCOUNT.reset(previous)

    def test_cold_metadata_and_single_scene_preview_recovery(self):
        artwork_id = "partial-scenes"
        folder = self.save_artwork_fixture(artwork_id)
        artwork_url = f"/api/artworks/{artwork_id}"
        rendered = Image.new("RGB", (1000, 1000), (60, 140, 214))
        with patch.object(web_server, "render_scene", return_value=rendered) as render:
            metadata = self.request("GET", artwork_url)
            self.assertEqual(metadata.status_code, 200, metadata.text)
            pending = metadata.json()["previews"]
            self.assertFalse(any(scene["ready"] for scene in pending))
            render.assert_not_called()

            scene = pending[3]
            paths = [scene["thumbnail_url"], scene["url"]]
            with ThreadPoolExecutor(max_workers=2) as clients:
                thumb, full = clients.map(lambda path: self.request("GET", path), paths)
            self.assertEqual(thumb.status_code, 200, thumb.reason)
            self.assertEqual(thumb.headers["Content-Type"], "image/webp")
            self.assertEqual(full.status_code, 200, full.reason)
            self.assertEqual(full.headers["Content-Type"], "image/png")
            with Image.open(io.BytesIO(thumb.content)) as image:
                self.assertEqual(image.size, (384, 384))
            with Image.open(io.BytesIO(full.content)) as image:
                self.assertEqual(image.size, (1000, 1000))
                self.assertEqual(image.tobytes(), rendered.tobytes())
            render.assert_called_once()

            current = self.request("GET", artwork_url).json()["previews"]
            self.assertEqual([item["index"] for item in current if item["ready"]], [4])
            first = self.request("GET", current[0]["thumbnail_url"])
            self.assertEqual(first.status_code, 200)
            self.assertEqual(render.call_count, 2)
            scene_file = next(folder.rglob("scene_04.png"))
            scene_file.unlink()
            recovered = self.request("GET", current[3]["thumbnail_url"])
            self.assertEqual(recovered.status_code, 200)
            self.assertEqual(render.call_count, 3)
            self.assertEqual([call.args[2]["index"] for call in render.call_args_list], [4, 1, 4])

            repeated = self.request("POST", f"{artwork_url}/previews/4", json={})
            self.assertEqual(repeated.status_code, 200, repeated.text)
            self.assertEqual([call.args[2]["index"] for call in render.call_args_list], [4, 1, 4, 4])
            ready = repeated.json()["previews"]
            self.assertEqual([item["index"] for item in ready if item["ready"]], [1, 4])
            self.assertNotEqual(ready[3]["thumbnail_url"], current[3]["thumbnail_url"])

    def test_display_sizes_preserve_the_original_and_transparent_print_canvas(self):
        artwork_id = "display-sizes"
        folder = self.save_artwork_fixture(artwork_id)
        Image.new("RGBA", (800, 1600), "navy").save(folder / "artwork.png")
        metadata_path = folder / "artwork.json"
        metadata = web_server.load_json(metadata_path, {})
        metadata.update(render_mode="legacy", visible=False)
        web_server.save_json(metadata_path, metadata)

        artwork = self.request("GET", f"/api/artworks/{artwork_id}").json()
        for key, expected_format, expected_size in (
            ("image_url", "PNG", (800, 1600)),
            ("thumbnail_url", "WEBP", (192, 384)),
            ("print_display_url", "WEBP", (472, 960)),
        ):
            with self.subTest(key=key):
                response = self.request("GET", artwork[key])
                self.assertEqual(response.status_code, 200)
                with Image.open(io.BytesIO(response.content)) as image:
                    self.assertEqual(image.format, expected_format)
                    self.assertEqual(image.size, expected_size)
                    if key == "print_display_url":
                        self.assertEqual(image.getchannel("A").getextrema(), (0, 0))

    def test_unsupported_direct_model_is_rejected_before_queuing(self):
        self.save_seedream_profile()
        data = web_server.load_json(web_server.SETTINGS_PATH, {})
        data["profiles"][0].update(provider_type="tokenhub_kling", model="kling-image-v3-omni")
        web_server.save_json(web_server.SETTINGS_PATH, data)
        profile = self.request("GET", "/api/models").json()["profiles"][0]
        self.assertFalse(profile["direct_mode_available"])
        self.assertTrue(profile["has_api_key"])
        with patch.object(web_server, "generate_image") as generate:
            response = self.request("POST", "/api/generations", json={
                "prompt": "赛车", "profile_id": "seedream-test", "style": "细腻纹理", "placement": "满版",
            })
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("1:2", response.json()["detail"])
            self.assertEqual(self.request("GET", "/api/generations").json(), [])
        generate.assert_not_called()

    def test_reference_generation_saves_a_reusable_private_copy_and_exports_the_result(self):
        settings = self.save_seedream_profile()
        self.assertTrue(settings["profiles"][0]["reference_image_available"])
        fields = {
            "profile_id": "seedream-test",
            "style": web_server.STYLE_OPTIONS[0],
            "placement": "满版",
        }
        preview = self.request("POST", "/api/prompt-preview", json={**fields, "reference": True})
        self.assertEqual(preview.status_code, 200, preview.text)
        prompt = preview.json()["prompt"]
        self.assertIn("参考图", prompt)
        for requirement in REFERENCE_PROMPT_REQUIREMENTS:
            self.assertIn(requirement, prompt)
        self.assertNotIn("紫色", prompt)
        self.assertNotIn("黄色", prompt)
        self.assertLessEqual(len(prompt), 600)

        # TIFF also exercises the shared server-side decoder and PNG normalization.
        original = Image.new("RGBA", (128, 96), (255, 255, 255, 255))
        ImageDraw.Draw(original).ellipse((38, 23, 90, 69), fill=(224, 177, 52, 255))
        uploaded = io.BytesIO()
        original.save(uploaded, format="TIFF")
        generated = Image.new("RGB", (64, 128), "navy")
        with (
            patch.object(web_server, "generate_image", return_value=generated) as generate,
            patch.object(
                web_server,
                "segment_customer_subject",
                side_effect=AssertionError("reference generation must not reinsert the source subject"),
            ) as segment,
        ):
            response = self.request(
                "POST", "/api/generations/reference", data=fields,
                files={"file": ("flat-art.tif", uploaded.getvalue(), "image/tiff")},
            )
            self.assertEqual(response.status_code, 200, response.text)
            job = self.wait_for_generation(response.json()["job_id"])
            self.assertEqual(job["status"], "succeeded", job)
            self.assertFalse(job["preview_errors"], job)
            generate.assert_called_once()
            call = generate.call_args
            self.assertEqual(call.args[4], prompt)
            self.assertEqual(call.kwargs["output_size"], "1504x3008")
            sent_image = call.kwargs["reference_image"]
            with Image.open(io.BytesIO(sent_image)) as normalized:
                self.assertEqual(normalized.format, "PNG")
                self.assertEqual(normalized.size, original.size)
                self.assertEqual(normalized.getpixel((0, 0)), (255, 255, 255))

            artwork_id = job["artwork_id"]
            artwork_url = f"/api/artworks/{artwork_id}"
            artwork = self.request("GET", artwork_url).json()
            self.assertEqual(artwork["prompt"], "")
            self.assertEqual(artwork["reference_name"], "flat-art.tif")
            self.assertEqual(artwork["composition_check"]["status"], "manual")
            self.assertEqual(len(artwork["previews"]), 8)
            self.assertTrue(all(scene["ready"] for scene in artwork["previews"]))
            composite = self.request("GET", artwork["image_url"])
            self.assertEqual(composite.status_code, 200, composite.text)
            with Image.open(io.BytesIO(composite.content)) as finished:
                self.assertEqual(finished.size, generated.size)
                self.assertEqual(finished.getpixel((0, 0))[:3], (0, 0, 128))
                self.assertEqual(finished.getpixel((32, 64))[:3], (0, 0, 128))
            segment.assert_not_called()
            reference_url = artwork["reference_image_url"]
            saved_image = self.request("GET", reference_url)
            self.assertEqual(saved_image.status_code, 200)
            self.assertEqual(saved_image.headers["Content-Type"], "image/png")
            self.assertEqual(saved_image.content, sent_image)

            export = self.request("POST", f"{artwork_url}/export", json={"product_id": "REFERENCE-001"})
            self.assertEqual(export.status_code, 200, export.text)
            package = self.request("GET", export.json()["download_url"])
            with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
                self.assertEqual(sum(name.endswith(".jpg") for name in archive.namelist()), 8)
                with Image.open(io.BytesIO(archive.read("REFERENCE-001/REFERENCE-001_print.tif"))) as print_image:
                    self.assertEqual(print_image.size, (1618, 3289))
                    self.assertEqual(print_image.info["dpi"], (500, 500))
                    self.assertEqual(print_image.getpixel((809, 1644))[:3], (0, 0, 128))
                    for fraction in (0.40, 0.90):
                        y = round(print_image.height * fraction)
                        self.assertEqual(print_image.getpixel((809, y))[:3], (0, 0, 128))

            description = "保留颜色，移除文字"
            reuse_preview = self.request(
                "POST", "/api/prompt-preview", json={**fields, "prompt": description, "reference": True},
            )
            self.assertEqual(reuse_preview.status_code, 200, reuse_preview.text)
            reused = self.request("POST", "/api/generations", json={
                **fields, "prompt": description, "reference_artwork_id": artwork_id,
            })
            self.assertEqual(reused.status_code, 200, reused.text)
            reused_job = self.wait_for_generation(reused.json()["job_id"])
            self.assertEqual(reused_job["status"], "succeeded", reused_job)
            self.assertEqual(generate.call_count, 2)
            self.assertIn(description, generate.call_args.args[4])
            self.assertEqual(generate.call_args.args[4], reuse_preview.json()["prompt"])
            for requirement in REFERENCE_PROMPT_REQUIREMENTS:
                self.assertIn(requirement, generate.call_args.args[4])
            self.assertNotIn("紫色", generate.call_args.args[4])
            self.assertNotIn("黄色", generate.call_args.args[4])
            self.assertEqual(generate.call_args.kwargs["reference_image"], sent_image)
            segment.assert_not_called()

        self.assertEqual(self.request("DELETE", artwork_url).status_code, 204)
        self.assertEqual(self.request("GET", reference_url).status_code, 404)
        second = self.request("GET", f"/api/artworks/{reused_job['artwork_id']}").json()
        self.assertEqual(self.request("GET", second["reference_image_url"]).content, sent_image)

    def test_reference_prompt_supports_flat_art_and_case_photo_inputs(self):
        self.save_seedream_profile()
        fields = {
            "profile_id": "seedream-test",
            "prompt": "保留蓝金配色",
            "style": web_server.STYLE_OPTIONS[0],
            "placement": "满版",
        }
        preview = self.request("POST", "/api/prompt-preview", json={**fields, "reference": True})
        self.assertEqual(preview.status_code, 200, preview.text)
        prompt = preview.json()["prompt"]
        for requirement in REFERENCE_PROMPT_REQUIREMENTS:
            self.assertIn(requirement, prompt)
        self.assertNotIn("紫色", prompt)
        self.assertNotIn("黄色", prompt)
        self.assertNotIn("摄像头", prompt)
        self.assertNotIn("镜头孔", prompt)
        self.assertNotIn("禁止出现手机", prompt)
        self.assertNotIn("手机壳", prompt)
        self.assertNotIn("?", prompt)
        self.assertNotIn("\ufffd", prompt)
        self.assertLessEqual(len(prompt), 600)

        flat_art = Image.new("RGBA", (64, 128), (0, 0, 0, 0))
        ImageDraw.Draw(flat_art).ellipse((12, 24, 52, 96), fill=(224, 177, 52, 255))
        case_photo = Image.new("RGB", (96, 192), "white")
        case_draw = ImageDraw.Draw(case_photo)
        case_draw.rounded_rectangle((12, 4, 84, 188), radius=12, fill=(38, 53, 91))
        case_draw.rectangle((18, 10, 46, 44), fill=(235, 232, 219))
        case_draw.ellipse((22, 13, 32, 23), fill=(20, 20, 24))

        upload_inputs = []
        for filename, image in (("flat-art.png", flat_art), ("case-photo.png", case_photo)):
            encoded = io.BytesIO()
            image.save(encoded, format="PNG")
            upload_inputs.append((filename, encoded.getvalue()))

        generated = Image.new("RGB", (64, 128), "navy")
        with patch.object(web_server, "generate_image", return_value=generated) as generate:
            for filename, encoded in upload_inputs:
                response = self.request(
                    "POST",
                    "/api/generations/reference",
                    data=fields,
                    files={"file": (filename, encoded, "image/png")},
                )
                self.assertEqual(response.status_code, 200, response.text)
                job = self.wait_for_generation(response.json()["job_id"])
                self.assertEqual(job["status"], "succeeded", job)

        self.assertEqual(generate.call_count, 2)
        for call in generate.call_args_list:
            self.assertEqual(call.args[4], prompt)
            self.assertEqual(call.kwargs["output_size"], "1504x3008")
        self.assertNotEqual(
            generate.call_args_list[0].kwargs["reference_image"],
            generate.call_args_list[1].kwargs["reference_image"],
        )

    def test_reference_generation_does_not_require_subject_segmentation(self):
        self.save_seedream_profile()
        fields = {
            "profile_id": "seedream-test",
            "style": web_server.STYLE_OPTIONS[0],
            "placement": web_server.PLACEMENT_OPTIONS[0],
        }
        image = io.BytesIO()
        Image.new("RGB", (96, 96), "white").save(image, format="PNG")
        generated = Image.new("RGB", (64, 128), "navy")
        with (
            patch.object(
                web_server,
                "segment_customer_subject",
                side_effect=AssertionError("reference generation should not segment the reference image"),
            ) as segment,
            patch.object(web_server, "generate_image", return_value=generated) as generate,
            patch.object(web_server, "_render_artwork_scene"),
        ):
            response = self.request(
                "POST",
                "/api/generations/reference",
                data=fields,
                files={"file": ("white-background.png", image.getvalue(), "image/png")},
            )
            self.assertEqual(response.status_code, 200, response.text)
            job = self.wait_for_generation(response.json()["job_id"])
            self.assertEqual(job["status"], "succeeded", job)
            self.assertTrue(job["artwork_id"])
            generate.assert_called_once()
            segment.assert_not_called()

    def test_invalid_reference_upload_and_unsupported_model_are_rejected_before_queuing(self):
        self.save_seedream_profile()
        fields = {"profile_id": "seedream-test", "style": web_server.STYLE_OPTIONS[0], "placement": "满版"}
        with patch.object(web_server, "_queue_job") as queue:
            invalid = self.request("POST", "/api/generations/reference", data=fields,
                                   files={"file": ("broken.png", b"invalid png", "image/png")})
            self.assertTrue(400 <= invalid.status_code < 500, invalid.text)
            self.assertEqual(invalid.json()["detail"]["code"], "invalid_reference_file")
            settings = web_server.load_json(web_server.SETTINGS_PATH, {})
            settings["profiles"][0].update(provider_type="tokenhub_hy", model="hy-image-v3.5-preview")
            web_server.save_json(web_server.SETTINGS_PATH, settings)
            profile = self.request("GET", "/api/models").json()["profiles"][0]
            self.assertTrue(profile["direct_mode_available"])
            self.assertFalse(profile["reference_image_available"])
            image = io.BytesIO()
            Image.new("RGB", (96, 96), "red").save(image, format="PNG")
            unsupported = self.request("POST", "/api/generations/reference", data=fields,
                                       files={"file": ("reference.png", image.getvalue(), "image/png")})
            self.assertTrue(400 <= unsupported.status_code < 500, unsupported.text)
            self.assertIn("参考图", unsupported.json()["detail"])
            queue.assert_not_called()

    def test_reference_slots_refill_before_preview_completion_and_keep_each_image(self):
        self.save_seedream_profile()
        release_first = threading.Event()
        release = threading.Event()
        release_rendering = threading.Event()
        five_started = threading.Event()
        sixth_started = threading.Event()
        first_rendering = threading.Event()
        two_rendering = threading.Event()
        third_rendering = threading.Event()
        received_lock = threading.Lock()
        received = set()
        rendered = {}
        active_renders = 0
        submissions = {}
        slots_path = "/api/generations/reference-slots"
        first_color = (42, 80, 40)
        fields = {"profile_id": "seedream-test", "style": web_server.STYLE_OPTIONS[0], "placement": "满版"}
        preview = self.request("POST", "/api/prompt-preview", json={**fields, "reference": True})
        self.assertEqual(preview.status_code, 200, preview.text)
        prompt = preview.json()["prompt"]
        for requirement in REFERENCE_PROMPT_REQUIREMENTS:
            self.assertIn(requirement, prompt)

        def mocked_image(*_args, output_size, reference_image):
            self.assertEqual(output_size, "1504x3008")
            with Image.open(io.BytesIO(reference_image)) as source:
                color = source.getpixel((0, 0))
            with received_lock:
                received.add(color)
                if len(received) == 5:
                    five_started.set()
                if len(received) == 6:
                    sixth_started.set()
            release_model = release_first if color == first_color else release
            if not release_model.wait(15):
                raise TimeoutError("Reference worker was not released")
            return Image.new("RGB", (64, 128), color)

        def mocked_scene(_path, image, calibration, **_options):
            nonlocal active_renders
            color = image.getpixel((0, 0))[:3]
            with received_lock:
                rendered.setdefault(color, []).append(calibration["index"])
                active_renders += 1
                if color == first_color:
                    first_rendering.set()
                if active_renders == 2:
                    two_rendering.set()
                if active_renders > 2:
                    third_rendering.set()
            try:
                if not release_rendering.wait(15):
                    raise TimeoutError("Scene renderer was not released")
                return Image.new("RGB", (48, 48), color)
            finally:
                with received_lock:
                    active_renders -= 1

        inputs = []
        for index in range(6):
            image = io.BytesIO()
            color = (42, 80, 40 + index)
            Image.new("RGB", (96, 96), color).save(image, format="PNG")
            inputs.append((str(uuid.uuid4()), f"art-{index}.png", color, image.getvalue()))

        def submit(item):
            submission_id, name, _color, content = item
            return self.request(
                "POST", "/api/generations/reference", data={**fields, "submission_id": submission_id},
                files={"file": (name, content, "image/png")},
            )

        def accept(item, response):
            submission_id, name, color, _content = item
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()
            submissions[job["job_id"]] = (submission_id, name, color)
            self.assertEqual(job["submission_id"], submission_id)
            self.assertEqual(job["reference_name"], name)
            return job["job_id"]

        with (
            patch.object(web_server, "generate_image", side_effect=mocked_image) as generate,
            patch.object(web_server, "render_scene", side_effect=mocked_scene),
        ):
            try:
                self.assertEqual(self.request("GET", slots_path).json(), {"limit": 5, "available": 5})
                first_job = accept(inputs[0], submit(inputs[0]))
                for item in inputs[1:5]:
                    accept(item, submit(item))

                self.assertTrue(five_started.wait(5), "The first five reference jobs should reach the model")
                self.assertEqual(self.request("GET", slots_path).json(), {"limit": 5, "available": 0})
                denied = submit(inputs[5])
                self.assertEqual(denied.status_code, 409, denied.text)
                self.assertEqual(denied.json()["detail"]["code"], "reference_slots_full")
                self.assertEqual(self.request("GET", f"/api/generations/submission/{inputs[5][0]}").status_code, 404)
                self.assertEqual(accept(inputs[0], submit(inputs[0])), first_job)
                self.assertEqual(generate.call_count, 5)
                active = self.request("GET", "/api/generations").json()
                self.assertEqual({job["job_id"] for job in active}, set(submissions))
                self.assertTrue(all(job["stage"] == "generating" for job in active), active)

                release_first.set()
                self.assertTrue(first_rendering.wait(5), "The first artwork should start its scene previews")
                work = self.request("GET", f"/api/generations/{first_job}").json()
                self.assertEqual(work["stage"], "rendering_previews")
                self.assertEqual(self.request("GET", f"/api/artworks/{work['artwork_id']}").status_code, 200)
                self.assertEqual(self.request("GET", slots_path).json(), {"limit": 5, "available": 1})
                accept(inputs[5], submit(inputs[5]))
                self.assertTrue(sixth_started.wait(5), "A sixth job should generate while the first still renders")
                self.assertEqual(self.request("GET", slots_path).json(), {"limit": 5, "available": 0})

                release.set()
                self.assertTrue(two_rendering.wait(5), "Two local renderers should accept work")
                self.assertFalse(third_rendering.wait(0.4), "Local rendering should run at most two scenes at a time")
            finally:
                release_first.set()
                release.set()
                release_rendering.set()
                jobs = {job_id: self.wait_for_generation(job_id) for job_id in submissions}

            self.assertEqual(self.request("GET", slots_path).json(), {"limit": 5, "available": 5})
            self.assertEqual(generate.call_count, 6)
            self.assertTrue(all(call.args[4] == prompt for call in generate.call_args_list))
            artwork_ids = set()
            for job_id, job in jobs.items():
                submission_id, name, color = submissions[job_id]
                self.assertEqual(job["status"], "succeeded", job)
                self.assertEqual(job["reference_name"], name)
                self.assertEqual(self.request("GET", f"/api/generations/submission/{submission_id}").json(), job)
                artwork_ids.add(job["artwork_id"])
                artwork = self.request("GET", f"/api/artworks/{job['artwork_id']}").json()
                self.assertEqual(artwork["reference_name"], name)
                self.assertEqual(artwork["prompt"], "")
                saved = self.request("GET", artwork["reference_image_url"])
                self.assertEqual(saved.status_code, 200)
                with Image.open(io.BytesIO(saved.content)) as source:
                    self.assertEqual(source.getpixel((0, 0)), color)
                self.assertEqual(rendered[color], list(range(1, 9)))
                self.assertTrue(all(scene["ready"] for scene in artwork["previews"]))
            self.assertEqual(len(artwork_ids), 6)

    def test_reference_slots_are_global_and_full_admission_does_not_reserve_budget(self):
        store, owner_id, owner = self.shared_reference_account(budget=10_000_000)
        email = "another-capacity@example.test"
        password = "example-password-123"
        invite = store.invite(email, 7, None, "shared", 10, 2_000_000, ["seedream-test"], False)
        store.redeem(invite, password, "activate")
        other_id = next(member["id"] for member in store.members() if member["email"] == email)
        other = {web_server.SESSION_COOKIE: store.login(email, password, "tests")}
        origin = {"Origin": self.base_url}
        fields = {"profile_id": "seedream-test", "style": web_server.STYLE_OPTIONS[0], "placement": "满版"}
        saved_id = "saved-capacity-reference"
        folder = self.save_artwork_fixture(saved_id, account_id=other_id)
        source = Image.new("RGB", (96, 96), "green")
        source.save(folder / "reference.png")
        metadata = web_server.load_json(folder / "artwork.json", {})
        metadata["reference_name"] = "saved-reference.png"
        web_server.save_json(folder / "artwork.json", metadata)
        uploaded = (folder / "reference.png").read_bytes()
        release = threading.Event()
        jobs = []
        slots_path = "/api/generations/reference-slots"

        def continue_model(*_args, report_cost, **_kwargs):
            if not release.wait(15):
                raise TimeoutError("Reference worker was not released")
            report_cost(0.5)
            return Image.new("RGB", (64, 128), "navy")

        def submit_upload(submission_id):
            return self.request(
                "POST", "/api/generations/reference", headers=origin, cookies=owner,
                data={**fields, "submission_id": submission_id},
                files={"file": ("upload.png", uploaded, "image/png")},
            )

        def submit_saved(submission_id):
            return self.request(
                "POST", "/api/generations", headers=origin, cookies=other,
                json={**fields, "submission_id": submission_id, "reference_artwork_id": saved_id},
            )

        with (
            patch.object(web_server, "generate_image", side_effect=continue_model) as generate,
            patch.object(web_server, "_render_artwork_scene"),
        ):
            try:
                self.assertEqual(self.request("GET", slots_path).status_code, 401)
                for _ in range(4):
                    jobs.append((self.submit_reference_fixture(owner), owner))
                for cookies in (owner, other):
                    self.assertEqual(self.request("GET", slots_path, cookies=cookies).json(), {"limit": 5, "available": 1})

                upload_id, saved_submission_id = (str(uuid.uuid4()) for _ in range(2))
                with ThreadPoolExecutor(max_workers=2) as workers:
                    upload = workers.submit(submit_upload, upload_id)
                    saved = workers.submit(submit_saved, saved_submission_id)
                    contenders = [
                        (upload.result(), upload_id, owner, owner_id, 4),
                        (saved.result(), saved_submission_id, other, other_id, 0),
                    ]
                for result, _submission_id, cookies, _account_id, _previous in contenders:
                    if result.status_code == 200:
                        jobs.append((result.json()["job_id"], cookies))
                self.assertEqual(sorted(item[0].status_code for item in contenders), [200, 409])
                for result, submission_id, cookies, account_id, previous in contenders:
                    accepted = result.status_code == 200
                    usage = store.member_usage(account_id)
                    expected = previous + int(accepted)
                    self.assertEqual(usage["daily_used"], expected)
                    self.assertEqual(len(usage["charges"]), expected)
                    self.assertAlmostEqual(usage["reserved_rmb"], expected * 0.6)
                    if not accepted:
                        self.assertEqual(result.json()["detail"]["code"], "reference_slots_full")
                        self.assertEqual(self.request(
                            "GET", f"/api/generations/submission/{submission_id}", cookies=cookies,
                        ).status_code, 404)
                    self.assertEqual(self.request("GET", slots_path, cookies=cookies).json(), {"limit": 5, "available": 0})
            finally:
                release.set()
                for job_id, cookies in jobs:
                    self.wait_for_generation(job_id, cookies=cookies)
            self.assertEqual(generate.call_count, 5)

    def test_reference_submission_retry_is_account_scoped_and_charges_once(self):
        self.save_seedream_profile()
        settings = web_server.load_json(web_server.SETTINGS_PATH, {})
        settings["profiles"][0].update(estimated_cost_rmb=0.25, max_cost_rmb=0.6)
        web_server.save_json(web_server.SETTINGS_PATH, settings)
        store = web_server.accounts()
        store.initialize()
        password = "example-password-123"
        account_cookies = {}
        for email in ("owner@example.test", "other@example.test"):
            invite = store.invite(email, 7, None, "shared", 1, 2_000_000, ["seedream-test"], False)
            store.redeem(invite, password, "activate")
            account_cookies[email] = {web_server.SESSION_COOKIE: store.login(email, password, "tests")}
        owner = account_cookies["owner@example.test"]
        other = account_cookies["other@example.test"]
        fields = {"profile_id": "seedream-test", "style": web_server.STYLE_OPTIONS[0], "placement": "满版"}
        image = io.BytesIO()
        Image.new("RGB", (96, 96), "green").save(image, format="PNG")
        image_bytes = image.getvalue()
        headers = {"Origin": self.base_url}

        def submit(submission_id, content=image_bytes):
            return self.request(
                "POST", "/api/generations/reference", headers=headers, cookies=owner,
                data={**fields, "submission_id": submission_id},
                files={"file": ("reference.png", content, "image/png")},
            )

        def mocked_image(*_args, report_cost, output_size, reference_image):
            self.assertEqual(output_size, "1504x3008")
            self.assertTrue(reference_image)
            report_cost(0.5)
            return Image.new("RGB", (64, 128), "navy")

        with (
            patch.object(web_server, "generate_image", side_effect=mocked_image) as generate,
            patch.object(web_server, "_render_artwork_scene"),
        ):
            submission_id = str(uuid.uuid4())
            lookup = f"/api/generations/submission/{submission_id}"
            broken = submit(submission_id, b"broken image")
            self.assertEqual(broken.status_code, 400, broken.text)
            self.assertEqual(self.request("GET", lookup, cookies=owner).status_code, 404)

            with ThreadPoolExecutor(max_workers=2) as workers:
                first, duplicate = list(workers.map(submit, [submission_id, submission_id]))
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(duplicate.status_code, 200, duplicate.text)
            job_id = first.json()["job_id"]
            self.assertEqual(duplicate.json()["job_id"], job_id)
            job = self.wait_for_generation(job_id, cookies=owner)
            self.assertEqual(job["status"], "succeeded", job)
            self.assertEqual(self.request("GET", lookup, cookies=owner).json(), job)
            self.assertEqual(self.request("GET", lookup, cookies=other).status_code, 404)

            next_id = str(uuid.uuid4())
            denied = submit(next_id)
            self.assertEqual(denied.status_code, 429, denied.text)
            self.assertEqual(self.request("GET", f"/api/generations/submission/{next_id}", cookies=owner).status_code, 404)
            store.initialize()
            repeated = submit(submission_id)
            self.assertEqual(repeated.status_code, 200, repeated.text)
            self.assertEqual(repeated.json()["job_id"], job_id)
            generate.assert_called_once()

        account_id = next(member["id"] for member in store.members() if member["email"] == "owner@example.test")
        usage = store.member_usage(account_id)
        self.assertEqual(usage["daily_used"], 1)
        self.assertEqual(usage["spent_rmb"], 0.5)

    def shared_reference_account(self, *, budget=2_000_000):
        self.save_seedream_profile()
        settings = web_server.load_json(web_server.SETTINGS_PATH, {})
        settings["profiles"][0].update(estimated_cost_rmb=0.25, max_cost_rmb=0.6)
        web_server.save_json(web_server.SETTINGS_PATH, settings)
        store = web_server.accounts()
        store.initialize()
        email = "capacity@example.test"
        password = "example-password-123"
        invite = store.invite(email, 7, None, "shared", 10, budget, ["seedream-test"], False)
        store.redeem(invite, password, "activate")
        cookies = {web_server.SESSION_COOKIE: store.login(email, password, "tests")}
        return store, store.members()[0]["id"], cookies

    def submit_reference_fixture(self, cookies):
        image = io.BytesIO()
        Image.new("RGB", (96, 96), "green").save(image, format="PNG")
        response = self.request(
            "POST", "/api/generations/reference", headers={"Origin": self.base_url}, cookies=cookies,
            data={
                "profile_id": "seedream-test", "style": web_server.STYLE_OPTIONS[0],
                "placement": web_server.PLACEMENT_OPTIONS[0], "submission_id": str(uuid.uuid4()),
            },
            files={"file": ("capacity.png", image.getvalue(), "image/png")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["job_id"]

    def test_reference_concurrency_rejection_waits_and_reuses_job_and_reservation(self):
        store, account_id, cookies = self.shared_reference_account()
        waiting = threading.Event()
        resume = threading.Event()
        update = web_server._update_job
        submitted_references = []

        def observe_job_update(job_id, **values):
            update(job_id, **values)
            if values.get("stage") == "waiting_provider_capacity":
                waiting.set()
                if not resume.wait(10):
                    raise TimeoutError("Reference worker was not released")

        def mocked_image(*_args, report_cost, output_size, reference_image):
            self.assertEqual(output_size, "1504x3008")
            self.assertTrue(reference_image)
            submitted_references.append(reference_image)
            if len(submitted_references) == 1:
                raise ProviderConcurrencyLimit("RateLimitExceeded · request capacity-1", retry_after=3)
            report_cost(0.5)
            return Image.new("RGB", (64, 128), "navy")

        with (
            patch.object(web_server, "generate_image", side_effect=mocked_image),
            patch.object(web_server, "_provider_retry_delay", return_value=0) as delay,
            patch.object(web_server, "_update_job", side_effect=observe_job_update),
            patch.object(web_server, "_render_artwork_scene"),
        ):
            job_id = self.submit_reference_fixture(cookies)
            try:
                self.assertTrue(waiting.wait(5))
                listed_jobs = self.request("GET", "/api/generations", cookies=cookies).json()
                self.assertEqual(len(listed_jobs), 1)
                self.assertEqual(listed_jobs[0]["job_id"], job_id)
                self.assertEqual(listed_jobs[0]["stage"], "waiting_provider_capacity")
                self.assertEqual(listed_jobs[0]["retry_count"], 1)
                slots = self.request("GET", "/api/generations/reference-slots", cookies=cookies)
                self.assertEqual(slots.json(), {"limit": 5, "available": 4})
                usage = store.member_usage(account_id)
                self.assertEqual(usage["daily_used"], 1)
                self.assertEqual(usage["spent_rmb"], 0)
                self.assertEqual(usage["reserved_rmb"], 0.6)
                self.assertEqual([charge["state"] for charge in usage["charges"]], ["reserved"])
            finally:
                resume.set()
                job = self.wait_for_generation(job_id, cookies=cookies)

        self.assertEqual(job["status"], "succeeded", job)
        self.assertEqual(job["job_id"], job_id)
        self.assertTrue(job["artwork_id"])
        self.assertEqual(len(submitted_references), 2)
        self.assertEqual(submitted_references[0], submitted_references[1])
        delay.assert_called_once_with(1, 3)
        usage = store.member_usage(account_id)
        self.assertEqual(usage["daily_used"], 1)
        self.assertEqual(usage["spent_rmb"], 0.5)
        self.assertEqual(usage["reserved_rmb"], 0)
        self.assertEqual([charge["state"] for charge in usage["charges"]], ["actual"])

    def test_reference_concurrency_retries_are_bounded_and_release_reservation(self):
        store, account_id, cookies = self.shared_reference_account()
        with (
            patch.object(web_server, "REFERENCE_MAX_PROVIDER_RETRIES", 2),
            patch.object(web_server, "_provider_retry_delay", return_value=0),
            patch.object(web_server, "generate_image", side_effect=[
                ProviderConcurrencyLimit(f"RateLimitExceeded · request capacity-{attempt}")
                for attempt in range(1, 4)
            ]) as generate,
            patch.object(web_server, "_render_artwork_scene") as render,
        ):
            job = self.wait_for_generation(self.submit_reference_fixture(cookies), cookies=cookies)

        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(job["retry_count"], 2)
        self.assertTrue(job["retryable_provider_limit"])
        self.assertIn("capacity-3", job["message"])
        self.assertFalse(job["artwork_id"])
        slots = self.request("GET", "/api/generations/reference-slots", cookies=cookies)
        self.assertEqual(slots.json(), {"limit": 5, "available": 5})
        self.assertEqual(generate.call_count, 3)
        render.assert_not_called()
        usage = store.member_usage(account_id)
        self.assertEqual(usage["daily_used"], 1)
        self.assertEqual(usage["spent_rmb"], 0)
        self.assertEqual(usage["reserved_rmb"], 0)
        self.assertEqual([charge["state"] for charge in usage["charges"]], ["released"])

    def test_reference_does_not_retry_ambiguous_timeouts_or_unrelated_rate_limits(self):
        store, account_id, cookies = self.shared_reference_account()
        for error in (requests.Timeout("accepted request timed out"), ValueError("HTTP 429：RateLimitExceeded：Daily limit")):
            with (
                self.subTest(error=error),
                patch.object(web_server, "_provider_retry_delay", return_value=0) as delay,
                patch.object(web_server, "generate_image", side_effect=error) as generate,
                patch.object(web_server, "_render_artwork_scene") as render,
            ):
                job = self.wait_for_generation(self.submit_reference_fixture(cookies), cookies=cookies)
                self.assertEqual(job["status"], "failed", job)
                self.assertIn(str(error), job["message"])
                self.assertFalse(job["artwork_id"])
                generate.assert_called_once()
                delay.assert_not_called()
                render.assert_not_called()

        usage = store.member_usage(account_id)
        self.assertEqual(usage["daily_used"], 2)
        self.assertEqual(usage["reserved_rmb"], 0)
        self.assertEqual([charge["state"] for charge in usage["charges"]], ["unknown", "unknown"])

    def test_reference_connect_retry_reuses_job_slot_and_charge_reservation(self):
        store, account_id, cookies = self.shared_reference_account(budget=600_000)
        waiting = threading.Event()
        resume = threading.Event()
        references = []

        def wait_for_retry(_delay):
            waiting.set()
            if not resume.wait(10):
                raise TimeoutError("Reference worker was not released")

        def mocked_image(*_args, report_cost, reference_image, **_kwargs):
            references.append(reference_image)
            if len(references) == 1:
                raise ProviderConnectTimeout()
            report_cost(0.5)
            return Image.new("RGB", (64, 128), "navy")

        duration = Mock(wraps=time)
        duration.sleep.side_effect = wait_for_retry
        with (
            patch.object(web_server, "time", duration),
            patch.object(web_server, "generate_image", side_effect=mocked_image),
            patch.object(web_server, "_render_artwork_scene"),
        ):
            job_id = self.submit_reference_fixture(cookies)
            try:
                self.assertTrue(waiting.wait(5))
                active = self.request("GET", "/api/generations", cookies=cookies).json()
                self.assertEqual([job["job_id"] for job in active], [job_id])
                self.assertEqual(active[0]["stage"], "waiting_provider_connection")
                self.assertEqual(active[0]["connect_retry_count"], 1)
                slots = self.request("GET", "/api/generations/reference-slots", cookies=cookies)
                self.assertEqual(slots.json(), {"limit": 5, "available": 4})
                usage = store.member_usage(account_id)
                self.assertEqual(usage["daily_used"], 1)
                self.assertEqual(usage["spent_rmb"], 0)
                self.assertEqual(usage["reserved_rmb"], 0.6)
                self.assertEqual(
                    [(row["job_id"], row["round"], row["state"]) for row in usage["charges"]],
                    [(job_id, 1, "reserved")],
                )
            finally:
                resume.set()
                job = self.wait_for_generation(job_id, cookies=cookies)

        self.assertEqual(job["status"], "succeeded", job)
        self.assertEqual(job["job_id"], job_id)
        self.assertTrue(job["artwork_id"])
        self.assertEqual(len(references), 2)
        self.assertTrue(references[0])
        self.assertEqual(references[0], references[1])
        usage = store.member_usage(account_id)
        self.assertEqual(usage["daily_used"], 1)
        self.assertEqual(usage["spent_rmb"], 0.5)
        self.assertEqual(usage["reserved_rmb"], 0)
        self.assertEqual([row["state"] for row in usage["charges"]], ["actual"])

    def test_reference_connect_retry_exhaustion_releases_slot_and_reservation(self):
        store, account_id, cookies = self.shared_reference_account()
        duration = Mock(wraps=time)
        duration.sleep.return_value = None
        randomness = Mock()
        randomness.uniform.return_value = 0
        with (
            patch.object(web_server, "time", duration),
            patch.object(web_server, "random", randomness),
            patch.object(web_server, "generate_image", side_effect=ProviderConnectTimeout()) as generate,
            patch.object(web_server, "_render_artwork_scene") as render,
        ):
            job = self.wait_for_generation(self.submit_reference_fixture(cookies), cookies=cookies)

        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(job["connect_retry_count"], 2)
        self.assertEqual(job["failure_code"], "provider_connect_timeout")
        self.assertFalse(job["artwork_id"])
        self.assertEqual(generate.call_count, 3)
        self.assertEqual(duration.sleep.call_args_list, [call(5), call(15)])
        render.assert_not_called()
        slots = self.request("GET", "/api/generations/reference-slots", cookies=cookies)
        self.assertEqual(slots.json(), {"limit": 5, "available": 5})
        usage = store.member_usage(account_id)
        self.assertEqual(usage["daily_used"], 1)
        self.assertEqual(usage["spent_rmb"], 0)
        self.assertEqual(usage["reserved_rmb"], 0)
        self.assertEqual([row["state"] for row in usage["charges"]], ["released"])

    def test_reference_submission_unconfirmed_is_not_retried_and_retains_unknown_charge(self):
        store, account_id, cookies = self.shared_reference_account()
        for phase in ("send", "response", "connection"):
            with (
                self.subTest(phase=phase),
                patch.object(web_server, "generate_image", side_effect=ProviderSubmissionUnconfirmed(phase=phase)) as generate,
                patch.object(web_server, "_render_artwork_scene") as render,
            ):
                job = self.wait_for_generation(self.submit_reference_fixture(cookies), cookies=cookies)
                self.assertEqual(job["status"], "failed", job)
                self.assertEqual(job["failure_code"], "provider_submission_unconfirmed")
                self.assertFalse(job["artwork_id"])
                generate.assert_called_once()
                render.assert_not_called()

        slots = self.request("GET", "/api/generations/reference-slots", cookies=cookies)
        self.assertEqual(slots.json(), {"limit": 5, "available": 5})
        usage = store.member_usage(account_id)
        self.assertEqual(usage["daily_used"], 3)
        self.assertEqual(usage["reserved_rmb"], 0)
        self.assertEqual([row["state"] for row in usage["charges"]], ["unknown"] * 3)

    def test_reference_result_download_timeout_records_cost_without_resubmitting(self):
        store, account_id, cookies = self.shared_reference_account()
        url = "https://images.example.test/result.png"
        provider = Mock(exceptions=requests.exceptions)
        response = MagicMock(status_code=200, ok=True, headers={})
        response.json.return_value = {"data": [{"url": url}], "cost_rmb": 0.5}
        response.__enter__.return_value = response
        provider.post.return_value = response
        provider.get.side_effect = requests.ConnectTimeout("result download timeout")
        with (
            patch.object(model_providers, "requests", provider),
            patch.object(web_server, "_render_artwork_scene") as render,
        ):
            job = self.wait_for_generation(self.submit_reference_fixture(cookies), cookies=cookies)

        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(job["failure_code"], "generation_failed")
        self.assertIn("result download timeout", job["message"])
        provider.post.assert_called_once()
        provider.get.assert_called_once_with(url, timeout=60)
        render.assert_not_called()
        usage = store.member_usage(account_id)
        self.assertEqual(usage["daily_used"], 1)
        self.assertEqual(usage["spent_rmb"], 0.5)
        self.assertEqual(usage["reserved_rmb"], 0)
        self.assertEqual([row["state"] for row in usage["charges"]], ["actual"])

    def test_reference_read_and_reuse_require_artwork_ownership(self):
        self.save_seedream_profile()
        settings = web_server.load_json(web_server.SETTINGS_PATH, {})
        settings["profiles"][0].update(estimated_cost_rmb=0.25, max_cost_rmb=0.6)
        web_server.save_json(web_server.SETTINGS_PATH, settings)
        store = web_server.accounts()
        store.initialize()
        password = "example-password-123"
        for email in ("owner@example.test", "other@example.test"):
            invite = store.invite(email, 7, None, "shared", 10, 1_000_000, ["seedream-test"], False)
            store.redeem(invite, password, "activate")
        headers = {"Origin": self.base_url}
        owner = {web_server.SESSION_COOKIE: store.login("owner@example.test", password, "tests")}
        other = {web_server.SESSION_COOKIE: store.login("other@example.test", password, "tests")}
        fields = {"profile_id": "seedream-test", "style": web_server.STYLE_OPTIONS[0], "placement": "满版"}
        image = io.BytesIO()
        Image.new("RGB", (96, 96), "green").save(image, format="PNG")

        def mocked_image(*_args, report_cost, output_size, reference_image):
            self.assertEqual(output_size, "1504x3008")
            self.assertTrue(reference_image)
            report_cost(0.5)
            return Image.new("RGB", (64, 128), "navy")

        with patch.object(web_server, "generate_image", side_effect=mocked_image) as generate:
            queued = self.request("POST", "/api/generations/reference", headers=headers, cookies=owner,
                                  data=fields, files={"file": ("reference.png", image.getvalue(), "image/png")})
            self.assertEqual(queued.status_code, 200, queued.text)
            job = self.wait_for_generation(queued.json()["job_id"], cookies=owner)
            self.assertEqual(job["status"], "succeeded", job)
            artwork_id = job["artwork_id"]
            path = f"/api/artworks/{artwork_id}/reference.png"
            self.assertEqual(self.request("GET", path).status_code, 401)
            self.assertEqual(self.request("GET", path, cookies=other).status_code, 404)
            private_image = self.request("GET", path, cookies=owner)
            self.assertEqual(private_image.status_code, 200)
            self.assertNotIn("public", private_image.headers.get("Cache-Control", ""))
            artwork = self.request("GET", f"/api/artworks/{artwork_id}", cookies=owner).json()
            for image_url in (
                artwork["thumbnail_url"],
                artwork["print_display_url"],
                artwork["previews"][0]["thumbnail_url"],
                artwork["previews"][0]["url"],
            ):
                with self.subTest(image_url=image_url):
                    first = self.request("GET", image_url, cookies=owner)
                    self.assertEqual(first.status_code, 200)
                    self.assertIn("no-cache", first.headers["Cache-Control"])
                    conditional = {"If-None-Match": first.headers["ETag"]}
                    cached = self.request("GET", image_url, cookies=owner, headers=conditional)
                    self.assertEqual(cached.status_code, 304)
                    self.assertEqual(cached.content, b"")
                    self.assertEqual(self.request("GET", image_url, cookies=other, headers=conditional).status_code, 404)
                    self.assertEqual(self.request("GET", image_url, headers=conditional).status_code, 401)
            reuse = self.request("POST", "/api/generations", headers=headers, cookies=other,
                                 json={**fields, "reference_artwork_id": artwork_id})
            self.assertEqual(reuse.status_code, 404, reuse.text)
            generate.assert_called_once()

        members = {member["email"]: member["id"] for member in store.members()}
        usage = store.member_usage(members["owner@example.test"])
        self.assertEqual(usage["spent_rmb"], 0.5)
        self.assertEqual(usage["daily_used"], 1)
        self.assertEqual(store.member_usage(members["other@example.test"])["daily_used"], 0)

    def test_direct_format_failures_preserve_original_without_scenes_or_retry(self):
        self.save_seedream_profile()
        fields = {"prompt": "圣诞场景", "profile_id": "seedream-test", "style": "细腻纹理", "placement": "满版"}
        for reason, source in (
            ("ratio", Image.new("RGBA", (64, 96), (40, 95, 180, 255))),
            ("transparency", Image.new("RGBA", (64, 128), (40, 95, 180, 128))),
        ):
            with self.subTest(reason=reason):
                with (
                    patch.object(web_server, "generate_image", return_value=source) as generate,
                    patch("workbench_core.segment_customer_subject", side_effect=AssertionError("unexpected subject detection")) as segment,
                    patch.object(web_server, "render_scene") as render,
                ):
                    response = self.request("POST", "/api/generations", json=fields)
                    self.assertEqual(response.status_code, 200, response.text)
                    job = self.wait_for_generation(response.json()["job_id"])
                    self.assertEqual(job["status"], "failed", job)
                    self.assertTrue(job["artwork_id"])
                    artwork_url = f"/api/artworks/{job['artwork_id']}"
                    result = self.request("GET", artwork_url)
                    self.assertEqual(result.status_code, 200, result.text)
                    artwork = result.json()
                    self.assertEqual(artwork["render_mode"], "direct")
                    self.assertEqual(artwork["composition_check"]["status"], "incompatible")
                    self.assertTrue(artwork["composition_check"]["message"])
                    self.assertTrue(all(not scene["ready"] for scene in artwork["previews"]))
                    original = self.request("GET", artwork["image_url"])
                    self.assertEqual(original.status_code, 200, original.text)
                    with Image.open(io.BytesIO(original.content)) as image:
                        self.assertEqual(image.size, source.size)
                        self.assertEqual(image.tobytes(), source.tobytes())
                    for method, route, body in (
                        ("GET", "/print-preview.png", None),
                        ("GET", "/previews/1.png", None),
                        ("POST", "/previews", {}),
                        ("POST", "/previews/1", {}),
                        ("POST", "/export", {"product_id": "BLOCKED"}),
                    ):
                        blocked = self.request(method, artwork_url + route, json=body)
                        self.assertEqual(blocked.status_code, 422, blocked.text)
                    generate.assert_called_once()
                    segment.assert_not_called()
                    render.assert_not_called()
        self.assertEqual(len(self.request("GET", "/api/artworks").json()), 2)
        self.assertFalse(web_server.EXPORT_DIR.exists())

    def test_historical_direct_artwork_reopens_after_old_subject_failures(self):
        historical_ids = {"previous-outside": "out_of_bounds", "previous-unverified": "unverified"}
        for artwork_id, status in historical_ids.items():
            folder = self.save_artwork_fixture(artwork_id, passed=False)
            metadata = web_server.load_json(folder / "artwork.json", {})
            metadata["composition_check"] = {"status": status, "message": "旧主体检查未通过"}
            web_server.save_json(folder / "artwork.json", metadata)

        with (
            patch.object(web_server, "generate_image") as generate,
            patch("workbench_core.segment_customer_subject", side_effect=AssertionError("unexpected subject detection")) as segment,
        ):
            listing = self.request("GET", "/api/artworks")
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual({item["artwork_id"]: item["composition_check"]["status"] for item in listing.json()},
                             dict.fromkeys(historical_ids, "manual"))
            for artwork_id in historical_ids:
                with self.subTest(artwork_id=artwork_id):
                    artwork_url = f"/api/artworks/{artwork_id}"
                    result = self.request("GET", artwork_url)
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(result.json()["composition_check"]["status"], "manual")
                    self.assertFalse(any(scene["ready"] for scene in result.json()["previews"]))
                    self.assertEqual(self.request("GET", f"{artwork_url}/previews/1.png").status_code, 200)
                    ready = self.request("GET", artwork_url).json()["previews"]
                    self.assertEqual([scene["index"] for scene in ready if scene["ready"]], [1])
                    self.assertEqual(self.request("GET", f"{artwork_url}/print-preview.png").status_code, 200)
            artwork_url = "/api/artworks/previous-outside"
            exported = self.request("POST", f"{artwork_url}/export", json={"product_id": "MANUAL-REVIEW"})
            self.assertEqual(exported.status_code, 200, exported.text)
        generate.assert_not_called()
        segment.assert_not_called()

    def test_legacy_artwork_converts_after_format_compatibility_without_calling_model(self):
        folder = web_server.PROJECT_DIR / "legacy"
        folder.mkdir(parents=True)
        image_path = folder / "artwork.png"
        Image.new("RGBA", (64, 128), "red").save(image_path)
        artwork = web_server.Artwork("legacy", "Existing", "", "", "", "", "细腻纹理", [], "满版", "now", str(image_path), scale=110)
        web_server._save_artwork(artwork)
        metadata_path = folder / "artwork.json"
        metadata = web_server.load_json(metadata_path, {})
        metadata.pop("render_mode", None)
        metadata.pop("composition_check", None)
        web_server.save_json(metadata_path, metadata)
        original = image_path.read_bytes()
        artwork_url = "/api/artworks/legacy"
        with (
            patch("workbench_core._artwork_subject_mask", return_value=None),
            patch.object(web_server, "generate_image") as generate,
            patch("workbench_core.segment_customer_subject", side_effect=AssertionError("unexpected subject detection")) as segment,
        ):
            response = self.request("GET", artwork_url)
            self.assertEqual(response.status_code, 200, response.text)
            before = response.json()
            self.assertEqual(before["render_mode"], "legacy")
            result = self.request("POST", f"{artwork_url}/direct-fit", json={})
            self.assertEqual(result.status_code, 200, result.text)
            after = result.json()
            self.assertEqual(after["render_mode"], "direct")
            self.assertEqual(after["composition_check"]["status"], "manual")
            self.assertNotEqual(after["print_preview_version"], before["print_preview_version"])
            self.assertNotEqual(after["preview_renderer_version"], before["preview_renderer_version"])
            self.assertTrue(all(scene["ready"] for scene in after["previews"]))
            self.assertEqual(self.request("GET", artwork_url).json()["previews"], after["previews"])
        generate.assert_not_called()
        segment.assert_not_called()
        self.assertEqual(image_path.read_bytes(), original)

    def test_legacy_artwork_remains_unchanged_when_direct_format_is_incompatible(self):
        folder = web_server.PROJECT_DIR / "legacy-ratio"
        folder.mkdir(parents=True)
        image_path = folder / "artwork.png"
        Image.new("RGB", (64, 96), "red").save(image_path)
        artwork = web_server.Artwork("legacy-ratio", "Existing", "", "", "", "", "细腻纹理", [], "满版", "now", str(image_path))
        web_server._save_artwork(artwork)
        metadata_path = folder / "artwork.json"
        original = (image_path.read_bytes(), metadata_path.read_bytes())
        with (
            patch.object(web_server, "generate_image") as generate,
            patch("workbench_core.segment_customer_subject", side_effect=AssertionError("unexpected subject detection")) as segment,
            patch.object(web_server, "render_scene") as render,
        ):
            result = self.request("POST", "/api/artworks/legacy-ratio/direct-fit", json={})
        self.assertEqual(result.status_code, 422, result.text)
        self.assertIn("1:2", result.json()["detail"])
        self.assertEqual((image_path.read_bytes(), metadata_path.read_bytes()), original)
        generate.assert_not_called()
        segment.assert_not_called()
        render.assert_not_called()

    def test_delete_artwork_removes_saved_files_and_clears_only_draft_selection(self):
        folder = self.save_artwork_fixture("remove-me")
        kept = self.save_artwork_fixture("keep-me")
        blocked = self.save_artwork_fixture("blocked-image", passed=False)
        scene_base = folder / "previews" / web_server.DIRECT_RENDERER_VERSION
        scene_base.mkdir(parents=True)
        (scene_base / "renderer_version.txt").write_text(web_server.DIRECT_RENDERER_VERSION, encoding="ascii")
        for index in range(1, 9):
            Image.new("RGB", (64, 64), "blue").save(scene_base / f"scene_{index:02d}.png")
        web_server.EXPORT_DIR.mkdir()
        package = web_server.EXPORT_DIR / "existing.zip"
        package.write_bytes(b"previously exported package")
        intake = web_server.PROJECT_DIR / "intake_existing"
        intake.mkdir()
        (intake / "original.png").write_bytes(b"older customer input")
        draft = {"prompt": "保留这段描述", "style": "细腻纹理", "placement": "满版", "artwork_id": "remove-me"}
        self.request("PUT", "/api/draft", json=draft).raise_for_status()

        artwork_url = "/api/artworks/remove-me"
        recorded = self.request("GET", artwork_url)
        self.assertEqual(recorded.status_code, 200, recorded.text)
        source_url = recorded.json()["image_url"]
        preview_url = recorded.json()["previews"][0]["url"]
        print_url = f"{artwork_url}/print-preview.png"
        for url in (source_url, preview_url, print_url):
            self.assertEqual(self.request("GET", url).status_code, 200)

        deleted = self.request("DELETE", artwork_url)
        self.assertEqual(deleted.status_code, 204, deleted.text)
        self.assertEqual(deleted.content, b"")
        self.assertFalse(folder.exists())
        self.assertTrue(kept.is_dir())
        self.assertEqual(self.request("GET", "/api/exports/existing.zip").content, b"previously exported package")
        self.assertEqual((intake / "original.png").read_bytes(), b"older customer input")
        self.assertEqual(self.request("GET", "/api/draft").json(), {**draft, "artwork_id": ""})
        stale_save = self.request("PUT", "/api/draft", json=draft)
        self.assertEqual(stale_save.status_code, 200, stale_save.text)
        self.assertEqual(stale_save.json(), {**draft, "artwork_id": ""})
        for url in (artwork_url, source_url, preview_url, print_url):
            with self.subTest(url=url):
                self.assertEqual(self.request("GET", url).status_code, 404)
        self.assertEqual(self.request("DELETE", artwork_url).status_code, 404)
        self.assertEqual(self.request("DELETE", "/api/artworks/blocked-image").status_code, 204)
        self.assertFalse(blocked.exists())
        listing = self.request("GET", "/api/artworks")
        self.assertEqual([item["artwork_id"] for item in listing.json()], ["keep-me"])

    def test_delete_artwork_is_scoped_to_active_account(self):
        store = web_server.accounts()
        store.initialize()
        password = "example-password-123"
        for email in ("one@example.test", "two@example.test"):
            link = store.invite(email, 7, None, "own", 10, 0, [], False)
            store.redeem(link, password, "activate")
        members = {member["email"]: member["id"] for member in store.members()}
        one = members["one@example.test"]
        two = members["two@example.test"]
        source = self.save_artwork_fixture("owned-by-one", account_id=one)
        retained = self.save_artwork_fixture("owned-by-two", account_id=two)
        same_identifier = self.save_artwork_fixture("owned-by-one", account_id=two)
        headers = {"Origin": self.base_url}
        login = self.request("POST", "/api/auth/login", headers=headers, json={
            "email": "one@example.test", "password": password,
        })
        self.assertEqual(login.status_code, 200, login.text)
        cookies = login.cookies
        self.assertEqual(self.request("DELETE", "/api/artworks/owned-by-one", headers=headers).status_code, 401)
        self.assertEqual(self.request("DELETE", "/api/artworks/owned-by-one", cookies=cookies).status_code, 403)
        foreign = self.request("DELETE", "/api/artworks/owned-by-two", headers=headers, cookies=cookies)
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assertTrue(retained.exists())

        with store.connection(write=True) as db:
            db.execute("UPDATE accounts SET expires_at=? WHERE id=?", (web_server.now() - 1, one))
        own_url = "/api/artworks/owned-by-one"
        denied = self.request("DELETE", own_url, headers=headers, cookies=cookies)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertTrue(source.exists())
        store.change_member(one, "renew", 7)
        allowed = self.request("DELETE", own_url, headers=headers, cookies=cookies)
        self.assertEqual(allowed.status_code, 204, allowed.text)
        self.assertFalse(source.exists())
        self.assertTrue(same_identifier.exists())

    def test_delete_artwork_rejects_active_generation_and_preview_writes(self):
        artwork_id = "busy-artwork"
        folder = self.save_artwork_fixture(artwork_id)
        artwork_url = f"/api/artworks/{artwork_id}"
        job_id = "busy-artwork-job"
        with web_server.JOBS_LOCK:
            web_server.JOBS[job_id] = {"job_id": job_id, "artwork_id": artwork_id, "status": "running"}
        try:
            rejected = self.request("DELETE", artwork_url)
            self.assertEqual(rejected.status_code, 409, rejected.text)
            self.assertTrue(folder.exists())
        finally:
            with web_server.JOBS_LOCK:
                web_server.JOBS.pop(job_id, None)
        with web_server._print_preview_lock(artwork_id):
            rejected = self.request("DELETE", artwork_url)
            self.assertEqual(rejected.status_code, 409, rejected.text)
            self.assertTrue(folder.exists())
        self.assertEqual(self.request("DELETE", artwork_url).status_code, 204)
        self.assertFalse(folder.exists())

    def test_generation_queue_runs_at_most_five_and_starts_waiting_job(self):
        self.save_seedream_profile()
        five_started = threading.Event()
        six_started = threading.Event()
        release_workers = threading.Event()
        counts_lock = threading.Lock()
        counts = {"active": 0, "started": 0, "maximum": 0}

        def blocked_worker(job_id, body, profile, api_key):
            web_server._update_job(job_id, status="running", stage="generating", progress=2)
            with counts_lock:
                counts["active"] += 1
                counts["started"] += 1
                counts["maximum"] = max(counts["maximum"], counts["active"])
                if counts["started"] >= 5:
                    five_started.set()
                if counts["started"] >= 6:
                    six_started.set()
            release_workers.wait(timeout=10)
            with counts_lock:
                counts["active"] -= 1
            web_server._update_job(
                job_id,
                status="succeeded",
                stage="complete",
                progress=100,
                message="模拟任务完成。",
            )

        job_ids = []
        try:
            with patch.object(web_server, "_run_generation", side_effect=blocked_worker):
                for index in range(6):
                    response = self.request(
                        "POST",
                        "/api/generations",
                        json={
                            "prompt": f"并发测试图案 {index}",
                            "profile_id": "seedream-test",
                            "style": "细腻纹理",
                            "placement": "满版",
                        },
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    job_ids.append(response.json()["job_id"])

                self.assertTrue(five_started.wait(timeout=5), "五个并发工作线程没有启动")
                active = self.request("GET", "/api/generations").json()
                self.assertEqual(len(active), 6)
                self.assertEqual(sum(job["status"] == "running" for job in active), 5)
                self.assertEqual(sum(job["status"] == "queued" for job in active), 1)
                self.assertEqual({job["job_id"] for job in active}, set(job_ids))
        finally:
            release_workers.set()

        self.assertTrue(six_started.wait(timeout=5), "排队中的第六条任务没有自动启动")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            statuses = [self.request("GET", f"/api/generations/{job_id}").json()["status"] for job_id in job_ids]
            if all(status == "succeeded" for status in statuses):
                break
            time.sleep(0.05)
        self.assertEqual(counts["maximum"], 5)
        self.assertTrue(all(status == "succeeded" for status in statuses), statuses)


if __name__ == "__main__":
    unittest.main()
