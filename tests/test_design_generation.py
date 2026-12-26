"""Local server-side acceptance and simulated generation tests."""
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from PIL import Image

import web_server
from workbench_core import ModelProfile


class DesignGenerationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="pod-design-test-")))
        self.profile = ModelProfile("seedream", "test", "https://example.test/v1",
                                    "seedream-image-v5.0-pro", "tokenhub_seedream", revision="test-revision")
        self.enterContext(patch.object(web_server, "USER_DIR", root / "user_data"))
        self.enterContext(patch.object(web_server, "PROJECT_DIR", root / "projects"))
        self.enterContext(patch.object(web_server, "_profile", side_effect=lambda _: self.profile))
        self.enterContext(patch.object(web_server, "_get_api_key", return_value="test-only"))
        self.body = {"profile_id": "seedream", "prompt": "  红色赛车\n保留字样？  ",
                     "design_plan": {"preset": "retro", "layout": "guidance", "keep": "全部车轮"}}

    def confirm(self, body=None):
        request = body or self.body
        preview = web_server.prompt_preview(request)
        response = web_server.confirm_design({**request, "fingerprint": preview["fingerprint"]})
        return preview, response["confirmation_id"]

    def test_preview_changes_invalidate_confirmation(self):
        preview = web_server.prompt_preview(self.body)
        with self.assertRaises(HTTPException) as error:
            web_server.confirm_design({**self.body, "prompt": "另一个描述", "fingerprint": preview["fingerprint"]})
        self.assertEqual(error.exception.status_code, 409)
        long = {**self.body, "prompt": "长" * 601}
        preview = web_server.prompt_preview(long)
        with self.assertRaises(HTTPException) as error:
            web_server.confirm_design({**long, "fingerprint": preview["fingerprint"]})
        self.assertEqual(error.exception.status_code, 422)

    def test_new_submission_has_no_queue_without_valid_confirmation(self):
        _, confirmation = self.confirm()
        self.profile.revision = "new-revision"
        request = {"profile_id": "seedream", "confirmation_id": confirmation, "submission_id": str(uuid4())}
        with patch.object(web_server, "_queue_job") as queue:
            with self.assertRaises(HTTPException) as error:
                web_server.create_generation(request)
            self.assertEqual(error.exception.status_code, 409)
            with self.assertRaises(HTTPException):
                web_server.create_generation(self.body)
            queue.assert_not_called()

    def test_worker_receives_exact_preview_and_ignores_unconfirmed_post_fields(self):
        preview, confirmation = self.confirm()
        with patch.object(web_server, "_queue_job", return_value=None) as queue:
            web_server.create_generation({"profile_id": "seedream", "confirmation_id": confirmation,
                                          "submission_id": str(uuid4()), "prompt": "伪造请求字段"})
        job, _, worker, frozen, profile, key = queue.call_args.args
        self.assertIs(worker, web_server._run_generation)
        self.assertEqual(frozen["prompt"], self.body["prompt"])
        with patch.object(web_server, "generate_image", return_value=Image.new("RGB", (16, 32))) as provider:
            web_server._generate_for_job(job["job_id"], frozen, profile, key, None)
        self.assertEqual(provider.call_args.args[-1], preview["prompt"])
        self.assertEqual(provider.call_args.kwargs["output_size"], preview["snapshot"]["model"]["output_size"])

    def test_confirmed_text_double_submit_reuses_same_task(self):
        _, confirmation = self.confirm()
        request = {"profile_id": "seedream", "confirmation_id": confirmation, "submission_id": str(uuid4())}
        with patch.dict(web_server.JOBS, {}, clear=True), patch.object(web_server.GENERATION_EXECUTOR, "submit") as submit:
            first = web_server.create_generation(request)
            second = web_server.create_generation(request)
            self.assertEqual(first, second)
            submit.assert_called_once()

    def reference_fixture(self, color="salmon"):
        data = io.BytesIO()
        Image.new("RGB", (80, 168), color).save(data, "JPEG")
        return data.getvalue()

    def test_each_reference_is_bound_before_queue_or_charge(self):
        one, two = self.reference_fixture(), self.reference_fixture("blue")
        a, b = str(uuid4()), str(uuid4())
        descriptors = [{"submission_id": item_id, "sha256": hashlib.sha256(data).hexdigest()}
                       for item_id, data in ((a, one), (b, two))]
        design = {**self.body, "references": descriptors}
        preview, confirmation = self.confirm(design)
        reversed_preview = web_server.prompt_preview({**design, "references": list(reversed(descriptors))})
        self.assertNotEqual(preview["fingerprint"], reversed_preview["fingerprint"])
        request = {"profile_id": "seedream", "confirmation_id": confirmation, "submission_id": a}
        simulated = []

        def queue(job, profile, worker, frozen, *unused, reference_file):
            with reference_file:
                simulated.append((job, frozen, reference_file.read()))

        with patch.object(web_server, "_queue_job", side_effect=queue) as admit:
            with self.assertRaises(HTTPException) as changed:
                web_server._submit_generation(request, upload=UploadFile(io.BytesIO(two), filename="same.jpg"))
            self.assertEqual(changed.exception.detail["code"], "design_changed")
            admit.assert_not_called()
            web_server._submit_generation(request, upload=UploadFile(io.BytesIO(one), filename="same.jpg"))
            web_server._submit_generation({**request, "submission_id": b},
                                          upload=UploadFile(io.BytesIO(two), filename="same.jpg"))
        results = [pair[1]["reference_record"] for pair in simulated]
        self.assertEqual([item["confirmed_item_id"] for item in results], [a, b])
        self.assertEqual(results[0]["source_sha256"], hashlib.sha256(one).hexdigest())
        for (_, frozen, sent), proof in zip(simulated, results):
            self.assertTrue(sent.startswith(b"\x89PNG"))
            self.assertEqual(proof["sent_sha256"], hashlib.sha256(sent).hexdigest())
            self.assertEqual(frozen["enriched_prompt"], preview["prompt"])

    def test_batch_confirmation_freezes_individual_styles_prompts_and_records(self):
        images = [self.reference_fixture("salmon"), self.reference_fixture("blue"),
                  self.reference_fixture("yellow"), self.reference_fixture("green")]
        submission_ids = [str(uuid4()) for _ in images]
        descriptors = [
            {"submission_id": item_id, "sha256": hashlib.sha256(image).hexdigest()}
            for item_id, image in zip(submission_ids, images)
        ]
        plan = {
            "preset": "style_library",
            "style_ids": ["dreamy_fairytale", "cyberpunk", "american_vintage", "watercolor"],
            "style_mode": "batch",
            "selection_method": "manual",
        }
        request = {**self.body, "design_plan": plan, "references": descriptors}
        preview = web_server.prompt_preview(request)
        assignments = preview["batch_previews"]
        self.assertEqual([item["reference_id"] for item in assignments], submission_ids)
        assigned_styles = [item["style_ids"][0] for item in assignments]
        self.assertEqual(len(set(assigned_styles)), 4)
        self.assertEqual(preview["can_generate"], True)
        default = web_server.prompt_preview({
            **request, "design_plan": {**plan, "style_ids": [], "palette_direction": "warm"},
        })
        self.assertEqual(default["plan"]["style_ids"], [])
        self.assertEqual(default["plan"]["style_configs"], {})
        self.assertEqual(len({tuple(item["style_ids"]) for item in default["batch_previews"]}), len(images))
        self.assertEqual({item["palette_direction"] for item in default["batch_previews"]}, {"warm"})
        confirmation = web_server.confirm_design({**request, "fingerprint": preview["fingerprint"]})
        queued = []

        def capture(job, profile, worker, frozen, passed_profile, api_key, *, reference_file):
            with reference_file:
                queued.append((frozen, reference_file.read()))

        with patch.object(web_server, "_queue_job", side_effect=capture) as admit:
            for submission_id, image in zip(submission_ids, images):
                web_server._submit_generation(
                    {"profile_id": "seedream", "confirmation_id": confirmation["confirmation_id"],
                     "submission_id": submission_id},
                    upload=UploadFile(io.BytesIO(image), filename="batch.jpg"),
                )

        self.assertEqual(admit.call_count, len(images))
        for index, (frozen, sent) in enumerate(queued):
            expected = assignments[index]
            proof = frozen["reference_record"]
            item = frozen["confirmed_design_item"]
            self.assertEqual(item["prompt"], expected["prompt"])
            self.assertEqual(item["plan"]["style_ids"], expected["style_ids"])
            self.assertEqual(item["plan"]["palette_direction"], expected["palette_direction"])
            self.assertEqual(frozen["enriched_prompt"], expected["prompt"])
            self.assertEqual(proof["confirmed_item_id"], submission_ids[index])
            self.assertEqual(proof["sent_sha256"], hashlib.sha256(sent).hexdigest())

            folder = web_server.PROJECT_DIR / f"batch-artwork-{index}"
            folder.mkdir(parents=True)
            web_server._save_generation_record(folder, frozen, self.profile)
            record = web_server.load_json(folder / "generation_record.json", {})
            self.assertEqual(record["plan"]["style_ids"], expected["style_ids"])
            self.assertEqual(record["prompt"], expected["prompt"])
            self.assertEqual(record["batch_style_assignment"]["palette_direction"], expected["palette_direction"])

    def test_retry_requires_failed_original_and_uses_frozen_item(self):
        payload = self.reference_fixture()
        original, retry = str(uuid4()), str(uuid4())
        _, confirmation = self.confirm({**self.body, "references": [
            {"submission_id": original, "sha256": hashlib.sha256(payload).hexdigest()},
        ]})
        request = {"profile_id": "seedream", "confirmation_id": confirmation,
                   "submission_id": retry, "retry_of": original}
        _, previous_id = web_server._reference_submission(original)
        previous = {"design_confirmation": confirmation, "design_reference_id": original, "status": "succeeded"}
        with patch.dict(web_server.JOBS, {previous_id: previous}, clear=True), patch.object(
                web_server, "_queue_job", side_effect=lambda *a, reference_file: reference_file.close()) as admit:
            with self.assertRaises(HTTPException):
                web_server._submit_generation(request, upload=UploadFile(io.BytesIO(payload), filename="ref.jpg"))
            admit.assert_not_called()
            previous["status"] = "failed"
            web_server._submit_generation(request, upload=UploadFile(io.BytesIO(payload), filename="ref.jpg"))
            record = admit.call_args.args[3]["reference_record"]
            self.assertEqual(record["confirmed_item_id"], original)
            self.assertEqual(record["submission_id"], retry)

    def test_frozen_record_is_saved_with_new_artwork_and_old_artwork_is_readable(self):
        preview, confirmation = self.confirm()
        request = {"profile_id": "seedream", "confirmation_id": confirmation, "submission_id": str(uuid4())}
        with patch.object(web_server, "_queue_job", return_value=None) as queue:
            web_server.create_generation(request)
        job, _, _, frozen, profile, key = queue.call_args.args
        with patch.object(web_server, "_generate_for_job", return_value=Image.new("RGB", (80, 160))), patch.object(
                web_server, "_render_artwork_scene"):
            web_server._run_generation(job["job_id"], frozen, profile, key)
        folder, = web_server.PROJECT_DIR.iterdir()
        record = web_server.artwork_generation_record(folder.name)["record"]
        self.assertEqual(record["raw_description"], self.body["prompt"])
        self.assertEqual(record["prompt"], preview["prompt"])
        self.assertEqual(record["model"]["model_id"], self.profile.model)
        self.assertNotIn("api_key", record["model"])
        with patch.object(web_server, "_read_generation_record", return_value=None):
            self.assertIsNone(web_server.artwork_generation_record(folder.name)["record"])
            self.assertEqual(web_server.get_artwork(folder.name)["artwork_id"], folder.name)

    def test_bad_reference_creates_no_real_sqlite_job_or_reservation_and_duplicate_charges_once(self):
        store = web_server.accounts()
        store.initialize(recover=False)
        store.bootstrap("design-admin@example.test", "local-test-password")
        session_key = store.login("design-admin@example.test", "local-test-password", "127.0.0.1")
        context = web_server.ACCOUNT.set(store.session(session_key))
        self.addCleanup(web_server.ACCOUNT.reset, context)
        original, _incorrect = self.reference_fixture(), self.reference_fixture("yellow")
        submission = str(uuid4())
        _, confirmation = self.confirm({**self.body, "references": [
            {"submission_id": submission, "sha256": hashlib.sha256(original).hexdigest()},
        ]})
        request = {"profile_id": "seedream", "confirmation_id": confirmation, "submission_id": submission}
        with self.assertRaises(HTTPException):
            web_server._submit_generation(request, upload=UploadFile(io.BytesIO(_incorrect), filename="ref.jpg"))
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM charges").fetchone()[0], 0)

        with patch.dict(web_server.JOBS, {}, clear=True), patch.object(web_server.BACKUP_GATE, "start_thread") as spawn:
            accepted = web_server._submit_generation(request, upload=UploadFile(io.BytesIO(original), filename="ref.jpg"))
            duplicate = web_server._submit_generation(request, upload=UploadFile(io.BytesIO(original), filename="ref.jpg"))
            self.assertEqual(accepted, duplicate)
            spawn.assert_called_once()
            spawn.call_args.args[1][-1].close()
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM charges").fetchone()[0], 1)

    def test_confirmation_cannot_be_reused_across_owners(self):
        _, confirmation = self.confirm()
        with patch.object(web_server, "_design_owner", return_value="different-owner"), patch.object(web_server, "_queue_job") as queue:
            with self.assertRaises(HTTPException):
                web_server.create_generation({"profile_id": "seedream", "confirmation_id": confirmation,
                                              "submission_id": str(uuid4())})
            queue.assert_not_called()
