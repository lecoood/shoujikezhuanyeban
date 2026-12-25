"""Capture, upload and verify coordinated workbench backups using restic."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import tempfile
import time
from urllib.request import Request, urlopen
from uuid import uuid4

from ops.backup_gate import BackupGate


LOG = logging.getLogger("imprint-backup")
DATA_DIRS = ("projects", "user_data", "exports", "assets")
ROOT_FILES = ("web_server.py", "accounts.py", "workbench_core.py", "model_providers.py",
              "app.py", "requirements.txt", "requirements-web.txt", "requirements-backup.txt")
OPTIONAL_ROOTS = ("web", "ops", "recovery_config", *ROOT_FILES)
DB = "accounts.sqlite3"
RAW_FILES = frozenset(f"user_data/{DB}{suffix}" for suffix in ("", "-wal", "-shm", "-journal"))
KEY_FILE = "user_data/api_keys.json"
ID = re.compile(r"[0-9a-f]{64}\Z")
MIB = 1024 ** 2
GIB = 1024 ** 3


class BackupError(RuntimeError):
    pass


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def require_space(path, reserve):
    if shutil.disk_usage(path).free < reserve:
        raise BackupError("free-space floor breached")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path, value):
    fd, temp = tempfile.mkstemp(prefix=".imprint-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def roots_at(root):
    for name in DATA_DIRS:
        if not (root / name).is_dir():
            raise BackupError(f"missing required directory: {name}")
    return (*DATA_DIRS, *(name for name in OPTIONAL_ROOTS if (root / name).exists()))


def inventory(root, roots=None, *, hash_files=False, guard=lambda: None):
    """Examine logical size and, where available, allocated size."""
    todo = sorted(root / name for name in (roots if roots is not None else roots_at(root)))
    entries = {}
    scan_seconds = hash_seconds = 0.0
    started = time.perf_counter()
    while todo:
        item = todo.pop()
        name = item.relative_to(root).as_posix()
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise BackupError("symbolic links or reparse points in backup scope")
        if name in RAW_FILES and roots is not None:
            continue
        if stat.S_ISDIR(info.st_mode):
            todo.extend(item.iterdir())
            continue
        if not stat.S_ISREG(info.st_mode):
            raise BackupError("non-regular file in backup scope")
        guard()
        if hash_files:
            before = time.perf_counter()
            sha256 = digest(item)
            hash_seconds += time.perf_counter() - before
            after = item.stat()
            if (info.st_mtime_ns, info.st_size) != (after.st_mtime_ns, after.st_size):
                raise BackupError("captured file changed while hashing")
        else:
            sha256 = None
        entries[name] = {"bytes": info.st_size, "mtime_ns": info.st_mtime_ns,
                         "allocated_bytes": getattr(info, "st_blocks", 0) * 512 if hasattr(info, "st_blocks") else None,
                         "sha256": sha256}
    scan_seconds = time.perf_counter() - started - hash_seconds
    return dict(sorted(entries.items())), {"scan_seconds": scan_seconds, "hash_seconds": hash_seconds}


def totals(entries):
    allocated = [item["allocated_bytes"] for item in entries.values()]
    return {"file_count": len(entries), "logical_bytes": sum(e["bytes"] for e in entries.values()),
            "allocated_bytes": sum(allocated) if all(x is not None for x in allocated) else None}


TABLES = ("accounts", "jobs", "charges")


def database_summary(path, *, integrity=False):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if integrity and db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise BackupError("SQLite integrity check failed")
        return {
            "rows": {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in TABLES},
            "jobs_by_status": dict(db.execute("SELECT status, count(*) FROM jobs GROUP BY status")),
            "charges_by_state": dict(db.execute("SELECT state, count(*) FROM charges GROUP BY state")),
        }


def copy_database(source, destination, deadline):
    if source.is_symlink() or source.parent.is_symlink() or not source.is_file():
        raise BackupError("safe SQLite source file is required")
    checkpoint = utc()

    def progress(status, remaining, total):
        if time.monotonic() >= deadline:
            raise BackupError("SQLite backup exceeded capture deadline")

    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as original:
        with closing(sqlite3.connect(destination, timeout=0.25)) as copy:
            original.backup(copy, pages=128, sleep=0.02, progress=progress)
    if os.name == "posix":
        destination.chmod(0o600)
    return checkpoint


class Restic:
    def __init__(self, binary="restic", *, guard=lambda: None, env=None):
        self.binary = binary
        self.guard = guard
        self.env = os.environ.copy() if env is None else env.copy()

    def run(self, *args, cwd=None, timeout=None, readonly=False):
        flags = ["--no-cache"]
        if readonly:
            flags.append("--no-lock")
        argv = [self.binary, *flags, *args]
        self.guard()
        deadline = time.monotonic() + timeout if timeout is not None else None
        with subprocess.Popen(argv, cwd=cwd, env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8", errors="replace") as process:
            try:
                while True:
                    try:
                        output, _ = process.communicate(timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        self.guard()
                        if deadline is not None and time.monotonic() >= deadline:
                            raise BackupError("restic exceeded operation deadline")
            except BaseException:
                process.kill()
                process.communicate()
                raise
        if process.returncode:
            # Restic stderr can contain credentials, storage URLs and customer paths.
            raise BackupError(f"restic operation failed with code {process.returncode}")
        self.guard()
        return output

    def add(self, root, names, kind, snapshot_id, *, exclude=()):
        exclusions = [argument for path in sorted(exclude) for argument in ("--exclude", f"**/{path}")]
        # Group by role, not by a scratch directory name that changes between runs.
        raw = self.run("backup", "--json", "--group-by", "host", "--host", f"imprint-{kind}",
                       "--tag", f"imprint-{kind}", "--tag", snapshot_id, *exclusions, "--", *names, cwd=root)
        summary = next((item for line in reversed(raw.splitlines()) if line
                        and (item := json.loads(line)).get("message_type") == "summary"), None)
        if not summary or not ID.fullmatch(summary.get("snapshot_id", "")):
            raise BackupError("restic did not return a snapshot identifier")
        return summary

    def file_sizes(self, snapshot, *, readonly=False):
        files = {}
        for line in self.run("ls", "--json", snapshot, readonly=readonly).splitlines():
            data = json.loads(line)
            if data.get("type") == "file":
                files[data["path"].removeprefix("/")] = data["size"]
        return files


def _btrfs(args, *, timeout):
    result = subprocess.run(["btrfs", *args], timeout=timeout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise BackupError("btrfs snapshot command failed")
    return result.stdout


def check_btrfs_source(source):
    if not Path("/proc/self/mountinfo").is_file():
        raise BackupError("live capture requires Linux Btrfs")
    _btrfs(["subvolume", "show", str(source)], timeout=10)
    if _btrfs(["subvolume", "list", "-o", str(source)], timeout=10).strip():
        raise BackupError("nested Btrfs subvolumes are outside snapshot coverage")
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        mount = re.sub(r"\\([0-7]{3})", lambda value: chr(int(value[1], 8)), line.split()[4])
        mount = Path(mount).resolve()
        if source in mount.parents:
            raise BackupError("nested mounts are outside snapshot coverage")


@contextmanager
def btrfs_snapshot(source, destination):
    def create(remaining):
        if remaining <= 0:
            raise BackupError("capture deadline elapsed before filesystem snapshot")
        _btrfs(["subvolume", "snapshot", "-r", str(source), str(destination)], timeout=remaining)
        return destination

    try:
        yield create
    finally:
        if destination.exists():
            _btrfs(["subvolume", "delete", str(destination)], timeout=15)


def create_full(source, scratch, repository, gate, source_snapshot, *,
                free_floor=GIB, drain_seconds=20, capture_seconds=10, snapshot_space=None):
    source, scratch = source.resolve(), scratch.resolve()
    if source == scratch or source in scratch.parents or scratch in source.parents:
        raise BackupError("scratch and source must use separate directory trees")
    sid = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex
    require_space(scratch, free_floor)
    source_db = source / "user_data" / DB
    if source_db.is_symlink() or source_db.parent.is_symlink() or not source_db.is_file():
        raise BackupError("safe SQLite source file is required")
    require_space(scratch, free_floor + 2 * source_db.stat().st_size + 64 * MIB)
    repo_id = json.loads(repository.run("cat", "config"))["id"]
    version = repository.run("version").strip()
    LOG.info("snapshot=%s phase=capture", sid)
    with gate.backup_run(), tempfile.TemporaryDirectory(prefix="imprint-meta-", dir=scratch) as meta_dir:
        meta = Path(meta_dir)
        metrics = {}
        with source_snapshot as freeze:
            with gate.capture(drain_seconds) as paused_at:
                captured_at = time.perf_counter()
                deadline = time.monotonic() + capture_seconds
                db_time = copy_database(source_db, meta / DB, deadline)
                db_finished = utc()
                require_space(scratch, free_floor)
                view = freeze(deadline - time.monotonic())
                filesystem_time = utc()
                metrics["capture_seconds"] = time.perf_counter() - captured_at
            metrics["write_pause_seconds"] = time.perf_counter() - paused_at
            summary = database_summary(meta / DB, integrity=True)
            if (any(summary["jobs_by_status"].get(status) for status in ("queued", "running"))
                    or any(summary["charges_by_state"].get(state) for state in ("in_flight", "reserved"))):
                raise BackupError("database contains undrained tasks or reservations")

            def guard():
                require_space(scratch, free_floor)
                if snapshot_space is not None:
                    require_space(snapshot_space, free_floor)

            LOG.info("snapshot=%s phase=inventory", sid)
            scope = roots_at(view)
            files, measured = inventory(view, scope, hash_files=True, guard=guard)
            metrics.update(measured)
            LOG.info("snapshot=%s phase=file-upload", sid)
            start = time.perf_counter()
            payload = repository.add(view, scope, "files", sid, exclude=RAW_FILES)
            metrics["restic_files_seconds"] = time.perf_counter() - start
            if repository.file_sizes(payload["snapshot_id"]) != {path: value["bytes"] for path, value in files.items()}:
                raise BackupError("file snapshot does not match the captured inventory")
        manifest = {
            "schema": 1, "kind": "full", "snapshot_id": sid, "db_backup_started_at": db_time,
            "db_backup_completed_at": db_finished, "file_snapshot_at": filesystem_time,
            "repository_id": repo_id, "tool": version,
            "file_snapshot": payload["snapshot_id"], "files": files, **totals(files),
            "sqlite": {"sha256": digest(meta / DB), "bytes": (meta / DB).stat().st_size, **summary},
            "source_root": str(source), "excluded_running_db_files": sorted(RAW_FILES),
        }
        write_json(meta / "manifest.json", manifest)
        LOG.info("snapshot=%s phase=commit", sid)
        committed = repository.add(meta, ("manifest.json", DB), "commit", sid)
        return {"snapshot_id": sid, "commit": committed["snapshot_id"], "file_snapshot": payload["snapshot_id"],
                "repository_id": repo_id, "metrics": metrics, "restic": payload, **totals(files)}


def safe_rel(name):
    parsed = PurePosixPath(name)
    if parsed.is_absolute() or not parsed.parts or ".." in parsed.parts or "\\" in name or ":" in name:
        raise BackupError("invalid path in snapshot manifest")
    return parsed


def create_db_checkpoint(source, scratch, repository, gate, parent):
    """Store a ledger checkpoint paired with a full backup, for reconciliation."""
    if not ID.fullmatch(parent):
        raise BackupError("a coordinated parent commit ID is required")
    parent_manifest = json.loads(repository.run("dump", parent, "/manifest.json"))
    repo_id = json.loads(repository.run("cat", "config"))["id"]
    if (parent_manifest.get("kind") != "full" or parent_manifest.get("repository_id") != repo_id
            or parent_manifest.get("source_root") != str(source.resolve())):
        raise BackupError("database checkpoint has a different source or repository")
    sid = str(uuid4())
    with gate.backup_run(), tempfile.TemporaryDirectory(prefix="imprint-db-checkpoint-", dir=scratch) as directory:
        temp = Path(directory)
        start = copy_database(source / "user_data" / DB, temp / DB, time.monotonic() + 10)
        metadata = {"schema": 1, "kind": "database-only", "snapshot_id": sid,
                    "repository_id": repo_id, "parent_commit": parent, "db_backup_started_at": start,
                    "db_backup_completed_at": utc(),
                    "parent_file_snapshot_at": parent_manifest["file_snapshot_at"],
                    "tool": repository.run("version").strip(),
                    "sqlite": {"sha256": digest(temp / DB), **database_summary(temp / DB, integrity=True)}}
        write_json(temp / "manifest.json", metadata)
        snapshot = repository.add(temp, ("manifest.json", DB), "db-checkpoint", sid)
    return {"id": snapshot["snapshot_id"], "parent_commit": parent}


def prepare_test_artwork_paths(root, source_root):
    """Relocate only verified workbench artwork records in an isolated restore."""
    for metadata in (root / "projects").rglob("artwork.json"):
        folder = metadata.parent
        parts = folder.relative_to(root / "projects").parts
        if len(parts) != 1 and (len(parts) != 3 or parts[0] != "members"):
            continue
        data = json.loads(metadata.read_text(encoding="utf-8"))
        if "image_path" not in data:
            continue
        relative = (folder / "artwork.png").relative_to(root).as_posix()
        original = data["image_path"].replace("\\", "/")
        expected = source_root.replace("\\", "/").rstrip("/") + "/" + relative
        if original not in {relative, expected} or not (folder / "artwork.png").is_file():
            raise BackupError("artwork source path does not match the isolated copy")
        data["image_path"] = str(folder / "artwork.png")
        write_json(metadata, data)


def restore_full(repository, snapshot_id, destination, *, include_secrets=False, readonly=False, relocate_artwork=False):
    if not ID.fullmatch(snapshot_id) or destination.exists():
        raise BackupError("recovery requires a full commit ID and a new destination")
    manifest = json.loads(repository.run("dump", snapshot_id, "/manifest.json", readonly=readonly))
    repo_id = json.loads(repository.run("cat", "config", readonly=readonly))["id"]
    if (manifest.get("kind") != "full" or manifest.get("schema") != 1
            or not ID.fullmatch(manifest.get("file_snapshot", "")) or manifest.get("repository_id") != repo_id):
        raise BackupError("expected a coordinated full backup commit from this repository")
    files = manifest["files"]
    for name in files:
        safe_rel(name)
    measured = totals(files)
    if set(files) & RAW_FILES or any(measured[k] != manifest[k] for k in ("file_count", "logical_bytes")):
        raise BackupError("inconsistent file manifest")
    exclusions = () if include_secrets else ("--exclude", f"/{KEY_FILE}")
    destination.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="imprint-restore-meta-", dir=destination.parent) as staging:
        repository.run("restore", manifest["file_snapshot"], "--target", str(destination), "--verify",
                       *exclusions, readonly=readonly)
        repository.run("restore", snapshot_id, "--target", staging, "--verify", readonly=readonly)
        restored_db = Path(staging) / DB
        if digest(restored_db) != manifest["sqlite"]["sha256"]:
            raise BackupError("SQLite backup checksum mismatch")
        for key, value in database_summary(restored_db, integrity=True).items():
            if manifest["sqlite"].get(key) != value:
                raise BackupError("SQLite restored rows differ from the manifest")
        expected = files.keys() if include_secrets else files.keys() - {KEY_FILE}
        actual, _ = inventory(destination, hash_files=True)
        if actual.keys() != expected or any(
                (actual[name]["sha256"], actual[name]["bytes"]) != (files[name]["sha256"], files[name]["bytes"])
                for name in expected):
            raise BackupError("restored files differ from the manifest")
        user_data = destination / "user_data"
        with (user_data / DB).open("xb") as target:
            with restored_db.open("rb") as copy:
                shutil.copyfileobj(copy, target)
        if os.name == "posix":
            (user_data / DB).chmod(0o600)
        if relocate_artwork:
            prepare_test_artwork_paths(destination, manifest["source_root"])
        return manifest


def freshness(status_file, max_age_hours):
    try:
        value = json.loads(status_file.read_text(encoding="utf-8"))
        stamp = datetime.fromisoformat(value["last_success_at"])
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise BackupError("no readable successful-backup marker") from exc
    if age < 0 or age > max_age_hours * 3600:
        raise BackupError("last successful backup is stale")
    return {"age_hours": round(age / 3600, 2)}


def notify(url_file, category):
    if url_file is None:
        return
    url = url_file.read_text(encoding="utf-8").strip()
    if not url.startswith("https://"):
        raise BackupError("backup notification requires HTTPS")
    body = json.dumps({"service": "imprint-backup", "event": category, "time": utc()}).encode()
    with urlopen(Request(url, data=body, headers={"Content-Type": "application/json"}), timeout=8):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restic", default="restic")
    parser.add_argument("--alert-url-file", type=Path)
    subcommands = parser.add_subparsers(dest="action", required=True)
    estimate = subcommands.add_parser("estimate")
    estimate.add_argument("source", type=Path)
    full = subcommands.add_parser("full")
    for option in ("source", "scratch", "gate", "capture-path", "status"):
        full.add_argument(f"--{option}", type=Path, required=True)
    full.add_argument("--free-floor-gib", type=int, default=4)
    full.add_argument("--max-hold-minutes", type=float, default=120)
    hourly = subcommands.add_parser("db-checkpoint")
    for option in ("source", "scratch", "gate"):
        hourly.add_argument(f"--{option}", type=Path, required=True)
    hourly.add_argument("--parent", required=True)
    restore = subcommands.add_parser("restore")
    restore.add_argument("commit")
    restore.add_argument("target", type=Path)
    restore.add_argument("--include-secrets", action="store_true")
    restore.add_argument("--immutable-replica", action="store_true")
    restore.add_argument("--relocate-artwork", action="store_true")
    fresh = subcommands.add_parser("freshness")
    fresh.add_argument("status", type=Path)
    fresh.add_argument("--max-age-hours", type=float, default=27)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    def abort(signum, frame):
        raise BackupError("backup operator cancelled the operation")

    signal.signal(signal.SIGTERM, abort)
    try:
        if args.action == "estimate":
            entries, metrics = inventory(args.source, roots_at(args.source))
            by_directory = {
                root: totals({name: item for name, item in entries.items() if name.startswith(root + "/")})
                for root in DATA_DIRS
            }
            print(json.dumps({**totals(entries), **metrics, "by_directory": by_directory,
                              "source_sqlite_bytes": (args.source / "user_data" / DB).stat().st_size}))
        elif args.action == "freshness":
            print(json.dumps(freshness(args.status, args.max_age_hours)))
        elif args.action == "restore":
            manifest = restore_full(Restic(args.restic), args.commit, args.target.resolve(),
                                    include_secrets=args.include_secrets, readonly=args.immutable_replica,
                                    relocate_artwork=args.relocate_artwork)
            print(json.dumps({key: manifest[key] for key in ("snapshot_id", "file_count", "logical_bytes")}))
        elif args.action == "db-checkpoint":
            require_space(args.scratch, GIB)
            print(json.dumps(create_db_checkpoint(args.source, args.scratch, Restic(args.restic),
                                                  BackupGate(args.gate), args.parent)))
        else:
            source = args.source.resolve()
            capture = args.capture_path.resolve()
            scratch = args.scratch.resolve()
            if (args.free_floor_gib < 1 or not 0 < args.max_hold_minutes <= 1440 or args.capture_path.is_symlink()
                    or source in capture.parents or capture in source.parents or capture == source
                    or capture.exists() or not capture.parent.is_dir()):
                raise BackupError("invalid Btrfs capture path or free-space reserve")
            check_btrfs_source(source)
            floor = args.free_floor_gib * GIB
            gate = BackupGate(args.gate)
            gate.require_service(source)
            deadline = time.monotonic() + args.max_hold_minutes * 60

            def guard():
                require_space(scratch, floor)
                require_space(capture.parent, floor)
                if time.monotonic() >= deadline:
                    raise BackupError("backup exceeded filesystem snapshot holding budget")

            result = create_full(source, scratch, Restic(args.restic, guard=guard), gate,
                                 btrfs_snapshot(source, capture), free_floor=floor, snapshot_space=capture.parent)
            write_json(args.status, {"last_success_at": utc(), "commit": result["commit"],
                                     "snapshot_id": result["snapshot_id"]})
            print(json.dumps(result))
    except Exception as exc:
        LOG.error("action=%s error=%s", args.action, exc if isinstance(exc, (BackupError, CaptureBusy)) else type(exc).__name__)
        try:
            notify(args.alert_url_file, f"{args.action}_failed")
        except Exception:
            LOG.error("backup notification failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
