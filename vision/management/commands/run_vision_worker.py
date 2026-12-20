import signal
import threading
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connections

from vision.pipeline import DEFAULT_STALE_SECONDS, process_next_job, requeue_stale_jobs


def _refresh_connections():
    if not any(conn.in_atomic_block for conn in connections.all(initialized_only=True)):
        close_old_connections()


class Command(BaseCommand):
    help = "Run the durable background worker that processes queued VisionJob records."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Drain currently queued jobs and exit.")
        parser.add_argument(
            "--poll-interval",
            type=float,
            default=2.0,
            help="Seconds to sleep when the queue is empty (default: 2.0).",
        )
        parser.add_argument(
            "--stale-seconds",
            type=int,
            default=DEFAULT_STALE_SECONDS,
            help=f"Seconds before a RUNNING job is considered stale (default: {DEFAULT_STALE_SECONDS}).",
        )
        parser.add_argument(
            "--max-jobs",
            type=int,
            default=0,
            help="Stop after processing this many jobs (0 = unlimited).",
        )

    def handle(self, *args, **options):
        once = options["once"]
        poll_interval = max(0.05, float(options["poll_interval"]))
        stale_seconds = max(1, int(options["stale_seconds"]))
        max_jobs = max(0, int(options["max_jobs"]))

        stop = threading.Event()

        def _handle_stop(signum, frame):
            stop.set()

        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, _handle_stop)
                except (ValueError, OSError):
                    pass

        processed = 0
        last_stale_check = 0.0
        stale_check_interval = min(60.0, max(1.0, stale_seconds / 2))

        try:
            while not stop.is_set():
                _refresh_connections()
                now = time.monotonic()
                if last_stale_check == 0.0 or (now - last_stale_check) >= stale_check_interval:
                    requeue_stale_jobs(stale_seconds)
                    last_stale_check = now

                job = process_next_job()
                _refresh_connections()

                if job is not None:
                    processed += 1
                    self.stdout.write(f"Processed vision job {job.pk}: {job.status}")
                    if max_jobs and processed >= max_jobs:
                        break
                    continue

                if once:
                    break
                stop.wait(poll_interval)
        finally:
            _refresh_connections()
