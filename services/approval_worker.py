"""Runs approved actions outside the web process.

    python -m services.approval_worker        (systemd: deploy/home/devops-agent-worker.service)

Before 2026-12-14 an approved action ran on a thread inside a gunicorn worker, and
every deploy restarts gunicorn: an action running at that moment died without a
result, and its card said "Running" until the 30-minute recovery. This process
is restarted separately, and on SIGTERM it stops taking work and lets the runs it
has started finish (systemd allows TimeoutStopSec for that) before it exits.

How work gets here: the web process sees this worker's heartbeat file is fresh
and, instead of starting a thread, stamps the request run_queued_at. This loop
picks those up. approval_service.run_claimed() starts a run with one atomic
UPDATE on run_started_at, so a request is never run twice, by two workers or by a
worker and a web thread, and never again after a crash.
"""
import logging
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger('approval_worker')

POLL_SECONDS = 1.0
HEARTBEAT_SECONDS = 2.0
MAX_PARALLEL = 4


class Worker:
    def __init__(self, app, max_parallel: int = MAX_PARALLEL):
        self.app = app
        self.stopping = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=max_parallel, thread_name_prefix='approval-run')
        self.in_flight = set()
        self._lock = threading.Lock()

    def heartbeat(self) -> None:
        from services.approval_service import worker_heartbeat_path
        path = worker_heartbeat_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'a'):
            os.utime(path, None)

    def _run(self, req_id: int) -> None:
        from services.approval_service import run_claimed
        try:
            with self.app.app_context():
                if run_claimed(req_id):
                    logger.info("approval %s: run finished", req_id)
        except Exception:
            logger.exception("approval %s: run failed", req_id)
        finally:
            with self._lock:
                self.in_flight.discard(req_id)

    def poll_once(self) -> int:
        """Start every queued request not already running here. Returns how many started."""
        from models import db
        from services.approval_service import queued_run_ids
        with self.app.app_context():
            try:
                ids = queued_run_ids()
            finally:
                db.session.remove()
        started = 0
        for req_id in ids:
            with self._lock:
                if req_id in self.in_flight:
                    continue
                self.in_flight.add(req_id)
            self.pool.submit(self._run, req_id)
            started += 1
        return started

    def serve(self) -> None:
        last_beat = 0.0
        while not self.stopping.is_set():
            now = time.monotonic()
            if now - last_beat >= HEARTBEAT_SECONDS:
                try:
                    self.heartbeat()
                except OSError as e:
                    logger.warning("heartbeat failed: %s", e)
                last_beat = now
            try:
                self.poll_once()
            except Exception:
                logger.exception("poll failed")
            self.stopping.wait(POLL_SECONDS)
        # Stop taking work; keep the heartbeat out so the web process stops handing
        # runs here, and let the started ones finish.
        from services.approval_service import worker_heartbeat_path
        try:
            os.remove(worker_heartbeat_path())
        except OSError:
            pass
        logger.info("stopping: waiting for %d running action(s)", len(self.in_flight))
        # cancel_futures: runs submitted but not yet started (more queued than
        # MAX_PARALLEL) must not start after SIGTERM, where systemd's stop timeout
        # could cut them off mid-way. They stay queued in the database (no
        # run_started_at), and the web process takes them back once the heartbeat
        # is gone (take_back_if_orphaned).
        self.pool.shutdown(wait=True, cancel_futures=True)
        logger.info("stopped")

    def stop(self, *_args) -> None:
        self.stopping.set()


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    from app import app  # schema sync and agent init run at import, as under gunicorn
    worker = Worker(app)
    signal.signal(signal.SIGTERM, worker.stop)
    signal.signal(signal.SIGINT, worker.stop)
    logger.info("approval worker started (pid %s)", os.getpid())
    worker.serve()


if __name__ == '__main__':
    main()
