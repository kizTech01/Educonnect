"""Durable worker for queued final-year project screening operations."""

import logging
import time

from django.core.management.base import BaseCommand

from portal.project_screening import claim_next_project_screening_run, process_project_screening_run
from portal.services import deliver_pending_project_alert_emails


LOGGER = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Process queued project screening operations in a background worker."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process at most one screening run and exit.")
        parser.add_argument("--sleep", type=float, default=5.0, help="Seconds to wait when the queue is empty.")

    def handle(self, *args, **options):
        once = options["once"]
        sleep_seconds = max(1.0, min(options["sleep"], 60.0))
        while True:
            email_result = deliver_pending_project_alert_emails()
            if email_result["failed"]:
                LOGGER.warning("project_alert_email_delivery_failed count=%s", email_result["failed"])
            run_id = claim_next_project_screening_run()
            if run_id is None:
                if once:
                    return
                time.sleep(sleep_seconds)
                continue
            try:
                status = process_project_screening_run(run_id)
                self.stdout.write(f"Screening run {run_id}: {status}")
            except Exception:
                LOGGER.exception("project_screening_worker_unhandled_error run_id=%s", run_id)
                if once:
                    raise
            if once:
                return
