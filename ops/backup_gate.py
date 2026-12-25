"""Coordinate short backup captures with the web process through OS file locks."""

from contextlib import contextmanager
from pathlib import Path
import threading
import time


class CaptureBusy(RuntimeError):
    pass


class BackupGate:
    def __init__(self, directory=None):
        self.directory = Path(directory).resolve() if directory else None

    def _lock(self, name, *, exclusive, deadline=None):
        if self.directory is None:
            return None
        import portalocker

        # The service operator provisions a private directory. Never unlink
        # the lock files, since another process may still hold their inodes.
        stream = (self.directory / name).open("ab")
        mode = portalocker.LOCK_EX if exclusive else portalocker.LOCK_SH
        try:
            while True:
                try:
                    portalocker.lock(stream, mode | portalocker.LOCK_NB)
                    return stream
                except portalocker.exceptions.AlreadyLocked as exc:
                    if deadline is None or time.monotonic() >= deadline:
                        raise CaptureBusy("backup capture lock unavailable") from exc
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        except BaseException:
            stream.close()
            raise

    @contextmanager
    def operation(self):
        admission = self._lock("admission.lock", exclusive=False)
        try:
            activity = self._lock("activity.lock", exclusive=False)
        finally:
            if admission is not None:
                admission.close()
        try:
            yield
        finally:
            if activity is not None:
                activity.close()

    @contextmanager
    def capture(self, timeout):
        if self.directory is None:
            raise ValueError("a configured gate is required for live capture")
        started = time.monotonic()
        elapsed_from = time.perf_counter()
        with self._lock("admission.lock", exclusive=True):
            with self._lock("activity.lock", exclusive=True, deadline=started + timeout):
                yield elapsed_from

    @contextmanager
    def backup_run(self):
        with self._lock("backup-run.lock", exclusive=True):
            yield

    @contextmanager
    def service(self, source):
        if self.directory is None:
            yield
            return
        with self._lock("service.lock", exclusive=True):
            with self.operation():
                (self.directory / "source-root").write_text(str(source.resolve()), encoding="utf-8")
            yield

    def require_service(self, source):
        try:
            free_lock = self._lock("service.lock", exclusive=True)
        except CaptureBusy:
            registered = (self.directory / "source-root").read_text(encoding="utf-8")
            if Path(registered) == source.resolve():
                return
            raise ValueError("the backup gate belongs to a different app directory")
        free_lock.close()
        raise ValueError("the running application is not using this backup gate")

    def submit(self, executor, function, *args):
        # Called while an admitted HTTP operation still holds activity.
        activity = self._lock("activity.lock", exclusive=False)
        try:
            future = executor.submit(function, *args)
        except BaseException:
            if activity is not None:
                activity.close()
            raise
        if activity is not None:
            future.add_done_callback(lambda _: activity.close())
        return future

    def start_thread(self, function, args, name):
        activity = self._lock("activity.lock", exclusive=False)

        def run():
            try:
                function(*args)
            finally:
                if activity is not None:
                    activity.close()

        try:
            threading.Thread(target=run, name=name, daemon=True).start()
        except BaseException:
            if activity is not None:
                activity.close()
            raise

    async def request(self, request, call_next):
        if self.directory is None or not request.url.path.startswith("/api/"):
            return await call_next(request)
        if request.method in {"GET", "HEAD"} and request.url.path == "/api/health":
            return await call_next(request)
        try:
            with self.operation():
                return await call_next(request)
        except CaptureBusy:
            from starlette.responses import JSONResponse

            return JSONResponse(
                {"detail": "正在捕获备份快照，请稍后重试。"},
                status_code=503,
                headers={"Retry-After": "3", "Cache-Control": "no-store"},
            )
