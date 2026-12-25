"""Measure local restic backup performance using disposable synthetic data."""

import argparse
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from urllib.request import urlopen
from uuid import uuid4

from accounts import AccountStore
from ops.backup_gate import BackupGate
from ops.imprint_backup import DATA_DIRS, GIB, MIB, Restic, create_full, require_space


@contextmanager
def loopback_server(binary, repo_root, *, append_only=True):
    with socket.socket() as handle:
        handle.bind(("127.0.0.1", 0))
        port = handle.getsockname()[1]
    args = [binary, "--listen", f"127.0.0.1:{port}", "--path", str(repo_root), "--no-auth"]
    if append_only:
        args.append("--append-only")
    with subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as server:
        try:
            url = f"http://127.0.0.1:{port}"
            for _ in range(50):
                try:
                    with urlopen(f"{url}/", timeout=0.2):
                        break
                except OSError:
                    if server.poll() is not None:
                        raise RuntimeError("local rest-server exited")
                    # An HTTP error also proves the listener is ready.
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.05)
            else:
                raise RuntimeError("local rest-server startup timed out")
            yield server, f"rest:{url}/imprint"
        finally:
            if server.poll() is None:
                server.terminate()
                server.wait(timeout=10)


class ResourceSample:
    def __init__(self, disk, scratch, roots):
        import psutil

        self.psutil = psutil
        self.disk = disk
        self.scratch = scratch
        self.peak_scratch = 0
        self.roots = [psutil.Process(pid) for pid in roots]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run)
        self.peak_rss = 0
        self.free_start = self.free_min = shutil.disk_usage(self.disk).free
        self.samples = {}
        self.initial_cpu = self.cpu()

    def cpu(self):
        processes = {root.pid: root for root in self.roots}
        for root in self.roots:
            processes.update({child.pid: child for child in root.children(recursive=True)})
        rss = 0
        for process in processes.values():
            try:
                cpu = process.cpu_times()
                self.samples[process.pid] = cpu.user + cpu.system
                rss += process.memory_info().rss
            except self.psutil.Error:
                pass
        self.peak_rss = max(self.peak_rss, rss)
        self.free_min = min(self.free_min, shutil.disk_usage(self.disk).free)
        try:
            scratch_bytes = sum(p.stat().st_size for p in self.scratch.rglob("*") if p.is_file())
        except FileNotFoundError:
            scratch_bytes = 0
        self.peak_scratch = max(self.peak_scratch, scratch_bytes)
        return sum(self.samples.values())

    def run(self):
        while not self.stop.wait(0.1):
            self.cpu()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *errors):
        self.stop.set()
        self.thread.join()
        self.cpu_seconds = self.cpu() - self.initial_cpu


def make_sample(root, size):
    for name in DATA_DIRS:
        (root / name).mkdir(parents=True)
    AccountStore(root / "user_data/accounts.sqlite3").initialize(recover=False)
    for index, offset in enumerate(range(0, size, 32 * MIB)):
        folder = root / ("exports" if index % 3 == 0 else "projects")
        with (folder / f"sample-{index:05d}.bin").open("wb") as stream:
            for block in range(offset, min(size, offset + 32 * MIB), 4 * MIB):
                stream.write(os.urandom(min(4 * MIB, size - block)))


def isolated_rates(root, total):
    """Measure AES-GCM and loopback transfer separately from restic's pipeline."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    encryptor = AESGCM(AESGCM.generate_key(bit_length=256))
    block = (root / "exports/sample-00000.bin").open("rb")
    with block:
        data = block.read(4 * MIB)
    crypto_seconds = 0.0
    encrypted = b""
    for index, offset in enumerate(range(0, total, len(data))):
        started = time.monotonic()
        encrypted = encryptor.encrypt(index.to_bytes(12, "big"), data[:min(len(data), total - offset)], None)
        crypto_seconds += time.monotonic() - started

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def consume():
            connection, _ = listener.accept()
            with connection:
                buffer = bytearray(MIB)
                while connection.recv_into(buffer):
                    pass

        worker = threading.Thread(target=consume)
        worker.start()
        started = time.monotonic()
        try:
            with socket.create_connection(listener.getsockname()) as connection:
                for offset in range(0, total, len(encrypted)):
                    connection.sendall(encrypted[:min(len(encrypted), total - offset)])
        finally:
            worker.join()
        return {"aes_gcm_isolated_seconds": crypto_seconds, "tcp_loopback_isolated_seconds": time.monotonic() - started}


def benchmark(size, base, restic, rest_server):
    require_space(base, 2 * size + 8 * GIB)
    with tempfile.TemporaryDirectory(prefix="imprint-benchmark-", dir=base) as temp:
        work = Path(temp)
        source, scratch, gates = work / "source", work / "scratch", work / "gate"
        scratch.mkdir()
        gates.mkdir()
        print(json.dumps({"target_bytes": size, "stage": "generating synthetic source"}), flush=True)
        make_sample(source, size)
        rates = isolated_rates(source, size)
        print(json.dumps({"target_bytes": size, "stage": "restic backup", **rates}), flush=True)
        with loopback_server(rest_server, work / "vault") as (server, endpoint):
            repository = Restic(restic, env={**os.environ, "RESTIC_REPOSITORY": endpoint, "RESTIC_PASSWORD": uuid4().hex})
            repository.run("init")
            with ResourceSample(base, scratch, (os.getpid(), server.pid)) as resources:
                result = create_full(source, scratch, repository, BackupGate(gates),
                                     nullcontext(lambda _: source), free_floor=4 * GIB)
            print(json.dumps({
                "target_bytes": size, **rates, **result["metrics"], "file_count": result["file_count"],
                "repository_packed_payload_bytes": result["restic"]["data_added_packed"],
                "backup_cpu_seconds_sampled": resources.cpu_seconds,
                "backup_peak_rss_bytes_sampled": resources.peak_rss,
                "peak_disk_free_decrease_bytes_sampled": resources.free_start - resources.free_min,
                "repository_file_bytes": sum(path.stat().st_size for path in (work / "vault").rglob("*") if path.is_file()),
                "scratch_peak_bytes_sampled": resources.peak_scratch,
                "scratch_file_bytes_after": sum(path.stat().st_size for path in scratch.rglob("*") if path.is_file()),
            }), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--restic", default="restic")
    parser.add_argument("--rest-server", default="rest-server")
    parser.add_argument("--sizes-gb", default="1,10,50")
    args = parser.parse_args()
    for size in (int(value) * 10 ** 9 for value in args.sizes_gb.split(",")):
        if size <= 0:
            raise ValueError("benchmark sizes must be positive")
        benchmark(size, args.scratch, args.restic, args.rest_server)


if __name__ == "__main__":
    main()
