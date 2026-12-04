"""Background jobs for runs, and a watchdog that restarts them.

A run (a pull, a migration, a pull and migrate, or a reset) belongs to the site. Its work happens in background
jobs, and each job is an attempt with a number stored on the run. Before it writes, a job checks that it is still
the run's current attempt (Lease.check), so a job from an earlier attempt that wakes up stops without writing. A
job also updates the run's heartbeat as it works. A pull checks after every page and hands over to a new attempt
after HANDOVER seconds. A migration checks between steps, and its ticket step resumes from its own checkpoints. A
reset checks after each batch it deletes.

When a job stops before its run is done, end_attempt settles the run. The run becomes Paused when someone asked
for a pause. It gets a resume time (`resume_at`) after a handover, a rate limit, a transient error or the queue's
time limit. It becomes Needs attention when a person must fix the cause. Transient errors and jobs that die
silently count as failures. After MAX_FAILURES failures in a row with no progress in between, the run becomes
Needs attention instead of retrying forever.

The watchdog is a scheduler event that runs at every scheduler tick. It starts the next attempt of each live run
whose job is no longer in the queue. It does so once the run's `resume_at` has passed, or at once when the job
died without settling the run. A killed worker's job leaves the queue when the queue notices the worker is gone.
While the queue still has the job, the watchdog leaves the run alone, so a run never has two jobs. Nothing else
restarts runs. Only one run is live at a time, because starting or resuming a run takes a lock and checks for
another live run (claim, busy).

Every start, resume, wait, pause and end is recorded on the run as an Info comment. These comments form the
run's timeline.
"""

import time
import uuid

import frappe
import frappe.utils.scheduler
from frappe import _
from frappe.utils import add_to_date, get_datetime, now, now_datetime, time_diff_in_seconds
from frappe.utils.background_jobs import is_job_enqueued
from rq.timeouts import JobTimeoutException

from zendesk_to_frappe_helpdesk.zendesk_migration.utils import NAME_LENGTH

RUN = "Zendesk Migration Run"
LIVE = ("Queued", "Running")
HANDOVER = 50 * 60  # Seconds a pull's job works before it hands over to the next attempt.
QUIET = 60  # Seconds a job has to show up in the queue before it counts as gone.
RETRY_AFTER = 15 * 60  # Seconds to wait after a transient error.
MAX_FAILURES = 5  # Failures in a row, with no progress, before the run needs attention.

# Run type -> (the job's method, the queue's hard time limit in seconds for one attempt). A pull hands over
# long before its limit. A migration or a reset cannot stop cleanly in the middle of a write, so their limit is
# only a backstop against a job that hangs. Reaching any limit counts as a handover.
METHODS = {
    "Pull": ("zendesk_to_frappe_helpdesk.connector.pull.pull_job", 2 * 3600),
    "Migration": ("zendesk_to_frappe_helpdesk.connector.runs.run_job", 7 * 24 * 3600),
    "Reset": ("zendesk_to_frappe_helpdesk.connector.reset.reset_job", 7 * 24 * 3600),
    # Pull and migrate runs for as long as the pull does, so it has no limit (-1) and never hands over.
    "Pull and migrate": ("zendesk_to_frappe_helpdesk.connector.live.live_job", -1),
}


class Stop(Exception):
    """Ends a job's work early. end_attempt then settles the run."""


class Superseded(Stop):
    """The run moved on to a newer attempt or is no longer live."""


class Paused(Stop):
    pass


class HandOver(Stop):
    pass


class Wait(Stop):
    """Resume after *seconds*, for example after a rate limit.

    *reason* is the run's short "waiting for" text. It is stored in a Data field, so it is cut to 140
    characters. *detail* goes to the timeline.
    """

    def __init__(self, seconds: int, reason: str, detail: str = ""):
        super().__init__(reason)
        self.seconds, self.reason, self.detail = seconds, reason[:NAME_LENGTH], detail


class Retry(Stop):
    """A transient error. It is retried after RETRY_AFTER seconds, until MAX_FAILURES failures in a row."""

    def __init__(self, error: Exception):
        super().__init__(f"{type(error).__name__}: {error}")


class NeedsAttention(Stop):
    """Wait for a person to fix the cause and resume, for example a refused sign-in or a request Zendesk refuses."""


def busy(exclude: str | None = None) -> bool:
    """Whether a run other than *exclude* is queued, running or paused. Only one run may be in progress."""
    filters = {"status": ["in", [*LIVE, "Paused"]]}
    if exclude:
        filters["name"] = ["!=", exclude]
    # A locking read. After claim(), it sees runs that other requests committed since this one began.
    return bool(frappe.db.get_value(RUN, filters, "name", for_update=True))


def claim():
    """Hold the runs' lock until this request commits.

    This stops two requests from both finding no busy run and each starting one.
    """
    frappe.db.get_value("DocType", RUN, "name", for_update=True)


def job_id(name: str, attempt: int) -> str:
    return f"zendesk-migration::{name}::{attempt}"


def unique_name(kind: str) -> str:
    """A name for a note or a notification about a run that cannot clash with a name a migration gives."""
    return f"zdm-{kind}-{uuid.uuid4().hex[:16]}"


def note(name: str, text: str):
    """Add *text* to the run's timeline."""
    frappe.get_doc(
        {
            "doctype": "Comment",
            "comment_type": "Info",
            "reference_doctype": RUN,
            "reference_name": name,
            "content": text,
        }
    ).insert(ignore_permissions=True, set_name=unique_name("note"))


def timeline(name: str) -> list[dict]:
    """The run's starts, waits, resumes, pauses and end, oldest first."""
    return frappe.get_all(
        "Comment",
        {"reference_doctype": RUN, "reference_name": name, "comment_type": "Info"},
        ["creation", "content"],
        order_by="creation asc",
    )


def launch(run, text: str):
    """Start the run's next attempt in a background job."""
    run.update(
        {
            "attempt": (run.attempt or 0) + 1,
            "heartbeat": now(),
            "resume_at": None,
            "wait_reason": None,
            "pause_requested": 0,
            "status": run.status if run.status == "Running" else "Queued",
        }
    )
    run.save(ignore_permissions=True)
    note(run.name, text)
    frappe.db.commit()  # The job reads what this wrote.
    method, timeout = METHODS[run.run_type]
    if run.run_type == "Pull and migrate":
        from zendesk_to_frappe_helpdesk.connector.live import queue as live_queue

        queue = live_queue()
    else:
        queue = "long"
    frappe.enqueue(
        method,
        queue=queue,
        timeout=timeout,
        job_id=job_id(run.name, run.attempt),
        name=run.name,
        attempt=run.attempt,
    )


class Lease:
    """A job's hold on its run. It holds the attempt the job was started as and when the job started."""

    def __init__(self, name: str, attempt: int):
        self.name, self.attempt = name, attempt
        self.started = time.monotonic()
        self.check()
        status = frappe.db.get_value(RUN, name, "status")
        if status not in LIVE:  # Paused, failed or finished since the job was queued.
            raise Superseded(f"the run is {status}")
        updates = {"status": "Running", "heartbeat": now(), "resume_at": None, "wait_reason": None}
        if not frappe.db.get_value(RUN, name, "started_on"):
            updates["started_on"] = now()
        frappe.db.set_value(RUN, name, updates, update_modified=False)
        frappe.db.commit()

    def check(self):
        """Raise Stop when the run has moved on to another attempt, or someone asked it to pause."""
        frappe.db.rollback()  # Read what other sessions committed.
        attempt, pause = frappe.db.get_value(RUN, self.name, ["attempt", "pause_requested"])
        if attempt != self.attempt:
            raise Superseded(f"attempt {self.attempt} gave way to attempt {attempt}")
        if pause:
            raise Paused()

    def beat(self, progress: bool = False, **fields):
        """Record that the job is alive, save *fields*, and commit along with what the job wrote.

        *progress* means a page, a step or a batch is done. It resets the count of failures in a row.
        """
        if progress:
            fields["failures"] = 0
        frappe.db.set_value(RUN, self.name, {"heartbeat": now(), **fields}, update_modified=False)
        frappe.db.commit()

    def due(self) -> bool:
        """Whether the job has worked its share and should hand over."""
        return time.monotonic() - self.started > HANDOVER


def start_attempt(name: str, attempt: int) -> Lease | None:
    """The job's lease, or None when the run has moved on or was paused before the job began."""
    try:
        return Lease(name, attempt)
    except Stop as e:
        end_attempt(name, attempt, e)
        return None


def settle(name: str, attempt: int, error: Exception):
    """End an attempt that raised *error*.

    A Stop or the queue's time limit settles the run. Any other error fails the run and is raised again for the
    worker's log.
    """
    if isinstance(error, JobTimeoutException):
        error = HandOver()
    if isinstance(error, Stop):
        end_attempt(name, attempt, error)
        return
    frappe.db.rollback()
    run = frappe.get_doc(RUN, name)
    if run.attempt == attempt:
        for row in run.steps:
            if row.status == "Running":
                row.status = "Failed"
        finish(run, "Failed", f"{type(error).__name__}: {error}")
    raise error


def end_attempt(name: str, attempt: int, error: Stop):
    """Settle a job that stopped before its run was done.

    The run ends up needing attention, paused, handed over, waiting or retrying.
    """
    frappe.db.rollback()
    run = frappe.get_doc(RUN, name)
    if run.attempt != attempt or isinstance(error, Superseded):
        return  # Another attempt owns the run, or no attempt does.
    if isinstance(error, Retry):
        run.failures = (run.failures or 0) + 1
        if run.failures >= MAX_FAILURES:
            error = NeedsAttention(_("{0} failures in a row, the last: {1}").format(run.failures, error))
        else:
            error = Wait(RETRY_AFTER, _("Retrying after an error"), str(error))
    if isinstance(error, NeedsAttention):
        attention(run, str(error))
    elif isinstance(error, Paused) or run.pause_requested:
        run.update({"status": "Paused", "pause_requested": 0, "resume_at": None, "wait_reason": None})
        note(name, _("Paused."))
    elif isinstance(error, HandOver):
        run.update({"resume_at": now(), "wait_reason": None})
    elif isinstance(error, Wait):
        run.update({"resume_at": add_to_date(now_datetime(), seconds=error.seconds), "wait_reason": error.reason})
        detail = f" ({error.detail})" if error.detail else ""
        note(name, _("{0}{1}: resuming at {2}.").format(error.reason, detail, str(run.resume_at)[:19]))
    run.heartbeat = now()
    run.save(ignore_permissions=True)
    frappe.db.commit()


def attention(run, error: str):
    """Mark *run* as Needs attention and tell whoever started it. The caller saves the run."""
    run.update({"status": "Needs attention", "error": error, "resume_at": None, "wait_reason": None})
    note(run.name, _("Needs attention: {0}").format(error))
    notify(run, _("{0} needs attention").format(run.name), error)


def finish(run, status: str, error: str | None = None):
    """Close the run with *status*: Succeeded, Partial or Failed."""
    run.update(
        {
            "status": status,
            "completed_on": now(),
            "heartbeat": now(),
            "seconds": round(time_diff_in_seconds(now_datetime(), run.started_on), 1) if run.started_on else None,
            "resume_at": None,
            "wait_reason": None,
            "pause_requested": 0,
            "failures": 0,
        }
    )
    if error:
        run.error = error
    run.save(ignore_permissions=True)
    note(run.name, _("{0}.").format(status) if not error else _("{0}: {1}").format(status, error))
    notify(run, _("{0} {1}").format(run.name, status.lower()), error or "")
    frappe.db.commit()


def notify(run, subject: str, message: str):
    """Tell whoever started the run through the desk's notifications, and by email if their settings say so."""
    frappe.get_doc(
        {
            "doctype": "Notification Log",
            "subject": subject,
            "email_content": message,
            "for_user": run.owner,
            "type": "Alert",
            "document_type": RUN,
            "document_name": run.name,
            "from_user": "Administrator",
        }
    ).insert(ignore_permissions=True, set_name=unique_name("notification"))


# ---------------------------------------------------------------------------
# Pause, resume, and the watchdog
# ---------------------------------------------------------------------------


def pause(name: str):
    """Pause a run.

    A run with no job pauses at once. Otherwise the job pauses at its next check: after the current page for a
    pull, after the current step for a migration or a reset, and after the current page or batch for a pull and
    migrate run.
    """
    run = frappe.get_doc(RUN, name)
    if run.status not in LIVE:
        raise frappe.ValidationError(_("Only a queued or running run can be paused."))
    if job_live(run):
        run.db_set("pause_requested", 1, update_modified=False)
    else:
        run.update({"status": "Paused", "resume_at": None, "wait_reason": None})
        run.save(ignore_permissions=True)
        note(name, _("Paused."))
    frappe.db.commit()


def resumable(run) -> bool:
    """Whether the run is paused, needs attention, failed, or is live with nothing to restart it."""
    return run.status in ("Paused", "Needs attention", "Failed") or (run.status in LIVE and stopped(run))


def stopped(run) -> bool:
    """Whether a live run will never restart, because its job is gone and the watchdog cannot take it on."""
    if run.status not in LIVE or job_live(run) or run.resume_at:
        return False
    return frappe.utils.scheduler.is_scheduler_inactive()


def resume(name: str):
    claim()
    run = frappe.get_doc(RUN, name)
    if not resumable(run):
        raise frappe.ValidationError(_("This run cannot be resumed."))
    if busy(exclude=name):
        raise frappe.ValidationError(_("Another run is in progress."))
    # A reset, pull, or pull and migrate run that worked after the migration started has changed what its plan
    # counted.
    if run.run_type == "Migration" and frappe.db.exists(
        RUN,
        {
            "run_type": ["in", ["Reset", "Pull", "Pull and migrate"]],
            "heartbeat": [">", run.started_on or run.creation],
        },
    ):
        raise frappe.ValidationError(
            _("The site was reset or Zendesk pulled again after this run started: make a new plan.")
        )
    run.update({"failures": 0, "error": None, "status": "Queued"})
    launch(run, _("Resumed by {0}.").format(frappe.session.user))


def job_live(run) -> bool:
    return bool(run.attempt) and is_job_enqueued(job_id(run.name, run.attempt))


def watchdog():
    """Settle or restart each live run whose job is gone. The scheduler calls this at every tick."""
    for name in frappe.get_all(RUN, {"status": ["in", list(LIVE)]}, pluck="name", order_by="creation"):
        run = frappe.get_doc(RUN, name)
        if job_live(run):
            continue
        if run.pause_requested:  # Its job ended before it could pause.
            end_attempt(name, run.attempt, Paused())
        elif run.resume_at:
            if get_datetime(run.resume_at) <= now_datetime():
                launch(run, _("Continued."))
        elif not run.heartbeat or time_diff_in_seconds(now_datetime(), run.heartbeat) >= QUIET:
            run.failures = (run.failures or 0) + 1
            if run.failures >= MAX_FAILURES:
                attention(run, _("The job stopped without finishing {0} times in a row.").format(run.failures))
                run.save(ignore_permissions=True)
                frappe.db.commit()
            else:
                launch(run, _("Resumed: the last job stopped without finishing."))
