from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, nullcontext
from dataclasses import asdict
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

from ops.backup_gate import BackupGate, CaptureBusy
from ops.benchmark_backup import loopback_server
from ops.imprint_backup import (
    BackupError, DATA_DIRS, Restic, copy_database, create_db_checkpoint, create_full,
    database_summary, freshness, inventory, restore_full, write_json,
)


def fixture(root):
    from accounts import AccountStore

    for name in DATA_DIRS:
        (root / name).mkdir(parents=True)
    store = AccountStore(root / "user_data/accounts.sqlite3")
    store.initialize(recover=False)
    return store


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory(prefix="imprint-backup-test-"))
        self.root = Path(self.temp)
        self.gate_dir = self.root / "gate"
        self.gate_dir.mkdir()
        self.gate = BackupGate(self.gate_dir)

    def test_gate_drains_scheduled_work_and_releases_on_timeout(self):
        release = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                with self.gate.operation():
                    first = self.gate.submit(pool, release.wait, 3)
                    second = self.gate.submit(pool, lambda: 42)
                with self.assertRaises(CaptureBusy):
                    with self.gate.capture(0.05):
                        self.fail("the gate allowed capture before scheduled work finished")
                with self.gate.operation():
                    pass
            finally:
                release.set()
            first.result(3)
            self.assertEqual(second.result(3), 42)
        with self.assertRaisesRegex(BackupError, "simulated disk"):
            with self.gate.capture(0.5):
                with self.assertRaises(CaptureBusy):
                    with self.gate.operation():
                        pass
                raise BackupError("simulated disk exhaustion")
        with self.gate.operation():
            pass

    def test_gate_matches_running_service_and_source(self):
        with self.assertRaisesRegex(ValueError, "not using"):
            self.gate.require_service(self.root)
        with self.gate.service(self.root):
            self.gate.require_service(self.root)
            with self.assertRaisesRegex(ValueError, "different"):
                self.gate.require_service(self.gate_dir)
        with self.assertRaisesRegex(ValueError, "not using"):
            self.gate.require_service(self.root)

    def test_sqlite_backup_reads_committed_wal_and_ignores_uncommitted_write(self):
        store = fixture(self.root / "source")
        destination = self.root / "snapshot.sqlite3"
        with closing(sqlite3.connect(store.path)) as active:
            active.execute("PRAGMA journal_mode=WAL")
            active.execute("INSERT INTO accounts(id,email,role) VALUES('a','a@example.test','member')")
            active.commit()
            active.execute("INSERT INTO accounts(id,email,role) VALUES('b','b@example.test','member')")
            copy_database(store.path, destination, time.monotonic() + 3)
            self.assertEqual(database_summary(destination, integrity=True)["rows"]["accounts"], 1)
            self.assertEqual(active.execute("SELECT count(*) FROM accounts").fetchone(), (2,))

    def test_capture_failure_publishes_nothing_and_unblocks_site(self):
        source = self.root / "source"
        fixture(source)
        scratch = self.root / "scratch"
        scratch.mkdir()

        class Repository:
            def run(self, *args):
                return '{"id":"test"}' if args[0] == "cat" else "test"

            def add(self, *args, **kwargs):
                raise AssertionError("incomplete capture must not publish")

        def disk_failed(_):
            raise BackupError("disk exhaustion in capture")

        with self.assertRaisesRegex(BackupError, "disk exhaustion"):
            create_full(source, scratch, Repository(), self.gate, nullcontext(disk_failed), free_floor=0)
        self.assertEqual(list(scratch.iterdir()), [])
        with self.gate.operation():
            pass

    def test_inventory_and_freshness(self):
        source = self.root / "source"
        fixture(source)
        (source / "projects/image.png").write_bytes(b"synthetic")
        entries, metrics = inventory(source, DATA_DIRS, hash_files=True)
        self.assertEqual(set(entries), {"projects/image.png"})
        self.assertEqual(entries["projects/image.png"]["sha256"], hashlib.sha256(b"synthetic").hexdigest())
        self.assertGreaterEqual(metrics["hash_seconds"], 0)
        marker = self.root / "status.json"
        with self.assertRaises(BackupError):
            freshness(marker, 27)
        write_json(marker, {"last_success_at": "2000-01-01T00:00:00+00:00"})
        with self.assertRaisesRegex(BackupError, "stale"):
            freshness(marker, 27)


RESTIC = os.environ.get("IMPRINT_TEST_RESTIC")
REST_SERVER = os.environ.get("IMPRINT_TEST_REST_SERVER")


@unittest.skipUnless(RESTIC and REST_SERVER, "local restic and rest-server binaries required")
class ResticIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="imprint-restic-test-")))
        self.source = self.root / "source"
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        (self.root / "gate").mkdir()
        self.gate = BackupGate(self.root / "gate")
        self.store = fixture(self.source)
        self.vault = self.root / "vault"
        self.online_password = uuid4().hex
        self.server, self.endpoint = self.enterContext(loopback_server(REST_SERVER, self.vault))
        self.env = {**os.environ, "RESTIC_REPOSITORY": self.endpoint, "RESTIC_PASSWORD": self.online_password}
        self.restic = Restic(RESTIC, env=self.env)
        self.restic.run("init")

    def backup(self):
        return create_full(self.source, self.scratch, self.restic, self.gate, nullcontext(lambda _: self.source), free_floor=0)

    def test_append_only_incremental_verification_and_interrupted_request(self):
        (self.source / "projects/big.png").write_bytes(os.urandom(6_000_000))
        first = self.backup()
        address = self.endpoint.split("://", 1)[1].split("/", 1)[0]
        transport = http.client.HTTPConnection(address, timeout=6)
        object_name = hashlib.sha256(b"a deliberately incomplete request").hexdigest()
        try:
            transport.putrequest("POST", f"/imprint/data/{object_name}")
            transport.putheader("Content-Length", "4096")
            transport.endheaders()
            transport.send(b"a deliberately incomplete request")
        finally:
            transport.close()
        payload = first["file_snapshot"]
        transport = http.client.HTTPConnection(address, timeout=6)
        try:
            transport.request("DELETE", f"/imprint/snapshots/{payload}")
            response = transport.getresponse()
            self.assertIn(response.status, (403, 405))
            response.read()
            transport.request("POST", f"/imprint/snapshots/{payload}", body=b"overwrite")
            response = transport.getresponse()
            self.assertGreaterEqual(response.status, 400)
            response.read()
        finally:
            transport.close()
        (self.source / "exports/next.zip").write_bytes(os.urandom(10_000))
        second = self.backup()
        self.assertNotEqual(second["commit"], first["commit"])
        self.assertEqual(second["restic"]["files_unmodified"], 1)
        self.assertLess(second["restic"]["data_added_packed"], 100_000)
        self.assertEqual(len(self.restic.file_sizes(payload)), 1)
        self.assertGreaterEqual(len(self.restic.run("list", "index").splitlines()), 1)
        self.restic.run("check", "--read-data")
        restored = self.root / "restored"
        restore_full(self.restic, second["commit"], restored)
        self.assertEqual((restored / "projects/big.png").read_bytes(), (self.source / "projects/big.png").read_bytes())

    def test_checkpoint_tracks_parent_but_cannot_be_restored_as_a_full_snapshot(self):
        full = self.backup()
        self.store.bootstrap("later@example.test", "sample-password-for-test")
        checkpoint = create_db_checkpoint(self.source, self.scratch, self.restic, self.gate, full["commit"])
        metadata = json.loads(self.restic.run("dump", checkpoint["id"], "/manifest.json"))
        self.assertEqual(metadata["parent_commit"], full["commit"])
        self.assertEqual(metadata["sqlite"]["rows"]["accounts"], 1)
        with self.assertRaisesRegex(BackupError, "expected a coordinated"):
            restore_full(self.restic, checkpoint["id"], self.root / "wrong")

    def test_offline_password_and_independent_replica_restore_website(self):
        from PIL import Image
        import requests
        import uvicorn
        import web_server
        from accounts import money

        admin, member, other = "admin@example.test", "member@example.test", "other@example.test"
        password = "only-for-local-restore-fixture"
        self.store.bootstrap(admin, password)
        for email in (member, other):
            token = self.store.invite(email, 7, None, "shared", 10, money(10), '["demo"]', False)
            self.store.redeem(token, password, "activate")
        member_id = next(row["id"] for row in self.store.members() if row["email"] == member)
        job = {"job_id": "restore-fixture-job", "status": "queued"}
        self.store.submit(member_id, job, money(1), "shared")
        self.store.start_charge(job["job_id"], 1, money(1), "demo", False)
        self.store.settle(job["job_id"], 1, 0.6, money(1))
        self.store.save_job({**job, "status": "succeeded"})

        folder = Path("projects") / "members" / member_id / "test-print"
        work = self.source / folder
        work.mkdir(parents=True)
        image = Image.new("RGB", (32, 64), (172, 70, 20))
        image.save(work / "artwork.png")
        image.save(work / "reference.png")
        scenes = work / "previews" / web_server.DIRECT_RENDERER_VERSION
        scenes.mkdir(parents=True)
        (scenes / "renderer_version.txt").write_text(web_server.DIRECT_RENDERER_VERSION, encoding="utf-8")
        for index in range(1, 9):
            image.save(scenes / f"scene_{index:02d}.png")
        art = web_server.Artwork(
            "test-print", "恢复演练测试图", "", "test", "test", "test", "test", [],
            "满版", "2026-01-01", (folder / "artwork.png").as_posix(),
            render_mode="direct", reference_name="reference.png",
        )
        write_json(work / "artwork.json", asdict(art))
        delivery = self.source / "exports" / "members" / member_id
        delivery.mkdir(parents=True)
        zip_path = delivery / "fixture.zip"
        with zipfile.ZipFile(zip_path, "w") as archive:
            archive.writestr("delivery_manifest.json", json.dumps({
                "product_id": "SH01", "artwork_id": "exported-fixture", "created_at": "2026-01-01",
            }))
        (self.source / "user_data/api_keys.json").write_text('{"stub":"test-key-only"}', encoding="utf-8")

        offline = self.root / "offline-password"
        offline.write_text(uuid4().hex, encoding="utf-8")
        future = self.backup()
        self.restic.run("key", "add", "--new-password-file", str(offline))
        replica = self.root / "independent-replica"
        shutil.copytree(self.vault / "imprint", replica)
        self.server.terminate()
        self.server.wait(timeout=5)
        # This client has neither the online password nor a REST/cloud endpoint.
        recovery = Restic(RESTIC, env={"RESTIC_REPOSITORY": str(replica), "RESTIC_PASSWORD_FILE": str(offline),
                                     "SystemRoot": os.environ.get("SystemRoot", ""), "PATH": os.environ["PATH"]})
        wrong_password = Restic(RESTIC, env={**recovery.env, "RESTIC_PASSWORD_FILE": "",
                                             "RESTIC_PASSWORD": uuid4().hex})
        with self.assertRaises(BackupError):
            wrong_password.run("cat", "config", readonly=True)
        recovery.run("check", "--read-data", readonly=True)
        restored = self.root / "isolated"
        manifest = restore_full(recovery, future["commit"], restored, readonly=True, relocate_artwork=True)
        self.assertEqual(manifest["sqlite"]["rows"], {"accounts": 3, "jobs": 1, "charges": 1})
        self.assertFalse((restored / "user_data/api_keys.json").exists())

        with ExitStack() as stack:
            for name, value in {
                "APP_ROOT": restored, "PROJECT_DIR": restored / "projects",
                "USER_DIR": restored / "user_data", "EXPORT_DIR": restored / "exports",
                "SETTINGS_PATH": restored / "user_data/settings.json",
                "API_KEYS_PATH": restored / "user_data/api_keys.json",
            }.items():
                stack.enter_context(patch.object(web_server, name, value))
            stack.enter_context(patch.dict(os.environ, {"IMPRINT_PUBLIC_URL": "", "IMPRINT_TEMP_HTTP_ACCOUNTS": "0"}))
            stack.enter_context(patch.object(web_server, "generate_image", side_effect=AssertionError("model call")))
            stack.enter_context(patch.object(web_server, "edit_image", side_effect=AssertionError("model call")))
            stack.enter_context(patch.object(web_server.BACKUP_GATE, "directory", self.gate.directory))
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                address = f"http://127.0.0.1:{listener.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(web_server.app, log_level="critical", access_log=False))
                thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
                thread.start()
                try:
                    for _ in range(100):
                        if server.started:
                            break
                        time.sleep(0.05)
                    self.assertTrue(server.started)
                    self.assertEqual(requests.get(f"{address}/api/health", timeout=3).status_code, 200)

                    def login(email):
                        client = stack.enter_context(requests.Session())
                        response = client.post(f"{address}/api/auth/login", timeout=5, headers={"Origin": address},
                                               json={"email": email, "password": password})
                        self.assertEqual(response.status_code, 200, response.text)
                        return client

                    owner = login(member)
                    outsider = login(other)
                    administrator = login(admin)
                    with self.gate.capture(1):
                        self.assertEqual(requests.get(f"{address}/api/health", timeout=3).status_code, 200)
                        blocked = owner.put(f"{address}/api/draft", json={"prompt": "during capture"},
                                            headers={"Origin": address}, timeout=3)
                        self.assertEqual(blocked.status_code, 503)
                        self.assertIn("Retry-After", blocked.headers)
                    resume = owner.put(f"{address}/api/draft", json={"prompt": "after capture"},
                                       headers={"Origin": address}, timeout=3)
                    self.assertEqual(resume.status_code, 200)
                    self.assertEqual(len(owner.get(f"{address}/api/artworks", timeout=5).json()), 1)
                    source = f"{address}/api/artworks/test-print/reference.png"
                    self.assertEqual(owner.get(source, timeout=5).content, (restored / folder / "reference.png").read_bytes())
                    self.assertEqual(outsider.get(source, timeout=5).status_code, 404)
                    for index in range(1, 9):
                        self.assertEqual(owner.get(
                            f"{address}/api/artworks/test-print/previews/{index}.png", timeout=5).status_code, 200)
                    package = owner.get(f"{address}/api/exports/fixture.zip", timeout=5)
                    self.assertEqual(owner.get(f"{address}/api/exports", timeout=5).json()["exports"][0]["product_id"], "SH01")
                    with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
                        self.assertIsNone(archive.testzip())
                    self.assertEqual(outsider.get(f"{address}/api/exports/fixture.zip", timeout=5).status_code, 404)
                    ledger = administrator.get(f"{address}/api/admin/accounts/{member_id}/usage", timeout=5).json()
                    self.assertEqual(ledger["spent_rmb"], 0.6)
                    self.assertEqual(ledger["charges"][0]["state"], "actual")
                finally:
                    server.should_exit = True
                    thread.join(5)
