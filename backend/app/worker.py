"""Background worker: a separate process that turns uploaded PDFs into ready books.

    python -m app.worker          # run forever (Ctrl+C / SIGTERM to stop)
    python -m app.worker --once   # process every runnable job, then exit

The API never does heavy work itself; it only inserts an ingestion_jobs row.
This loop claims those rows from PostgreSQL and runs them one at a time.
Run more copies of this process to process more books in parallel.
"""

import logging
import signal
import sys
import time

from .config import get_settings
from .logging_setup import job_id_var, setup_logging
from .services.doc_convert import find_soffice
from .services.ingestion import claim_next_job, run_job

log = logging.getLogger("worker")
_stop = False


def _request_stop(signum, _frame):
    global _stop
    _stop = True
    log.info("stopping after the current job", extra={"signal": signum})


def main(once: bool = False) -> None:
    s = get_settings()
    setup_logging(s.log_level)
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    soffice = find_soffice()
    log.info("worker started", extra={"ai_provider": s.ai_provider, "upload_dir": str(s.upload_dir),
                                      "doc_converter": soffice or "MISSING"})
    if not soffice:
        log.error("LibreOffice (soffice) not found: .doc uploads will fail until it is installed")

    while not _stop:
        try:
            job = claim_next_job()
        except Exception:
            log.exception("could not claim a job (database down?)")
            time.sleep(s.worker_poll_seconds * 5)
            continue
        if job is None:
            if once:
                break
            time.sleep(s.worker_poll_seconds)
            continue
        token = job_id_var.set(str(job.id))  # tag every log line of this job
        try:
            run_job(job)
        finally:
            job_id_var.reset(token)
    log.info("worker stopped")


if __name__ == "__main__":
    main(once="--once" in sys.argv)
