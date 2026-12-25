import time

from django.core.management.base import BaseCommand

from generation.services import (
    claim_next_generation_job,
    execute_generation_job,
    reconcile_interrupted_jobs,
)


class Command(BaseCommand):
    help = "Run the local-first FIFO generation worker with startup crash reconciliation."

    def add_arguments(self, parser):
        parser.add_argument(
            "--once",
            action="store_true",
            help="Reconcile stale jobs, process at most one queued job, and exit.",
        )
        parser.add_argument(
            "--poll-interval",
            type=float,
            default=2.0,
            help="Seconds to wait between queue polls (default: 2.0).",
        )
        parser.add_argument(
            "--stale-seconds",
            type=int,
            default=300,
            help="Age threshold in seconds for reconciling interrupted jobs (default: 300).",
        )

    def handle(self, *_args, **options):
        reconciled = reconcile_interrupted_jobs(
            stale_after_seconds=options["stale_seconds"]
        )
        if reconciled:
            self.stdout.write(f"Reconciled {reconciled} interrupted generation job(s).")

        while True:
            job = claim_next_generation_job()
            if job is not None:
                result = execute_generation_job(job.pk)
                self.stdout.write(
                    f"Processed generation job {result.pk} -> {result.status}"
                )
                if options["once"]:
                    return
                continue

            if options["once"]:
                return
            time.sleep(max(options["poll_interval"], 0.2))
