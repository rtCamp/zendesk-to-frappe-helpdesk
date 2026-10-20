"""Runs that outlive the page: background jobs that save their progress, and a watchdog that restarts them.

A run (a pull, a migration, a reset) belongs to the site. Its work happens in background jobs, each an
*attempt* with a number on the run. A job proves it is still the run's current attempt before it writes
(Lease.check), so a job from an earlier attempt that wakes up stops without writing, and it beats the run's
heartbeat as it goes. A pull checks after every page and hands over after HANDOVER seconds; a migration
checks between steps, and its ticket step resumes from its own checkpoints; a reset checks as it deletes.

A job that stops before its run is done settles the run (end_attempt): Paused when someone asked, a time to
resume (`resume_at`) after a handover, a rate limit, a transient error or the queue's time limit, or Needs
attention for what a person must fix. Transient errors and silent deaths count as failures, and the
MAX_FAILURES-th in a row, with no progress between, makes the run Needs attention instead of retrying for
ever.

The watchdog, a scheduler event at every scheduler tick, starts the next attempt of each live run whose job
the queue no longer has: when its `resume_at` has come, or at once when the job died without a word (a
killed worker's job leaves the queue when the queue notices the worker is gone). While the queue has the
job, the watchdog leaves the run alone, so a run never has two jobs. Nothing else restarts runs, and one
run at a time is live: starting or resuming one takes a lock and checks (claim, busy).

Every start, resume, wait, pause and end is noted on the run as an Info comment: its timeline.
"""

import time
import uuid

import frappe
import frappe.utils.scheduler
from frappe import _
from frappe.utils import add_to_date, get_datetime, now, now_datetime, time_diff_in_seconds
from frappe.utils.background_jobs import is_job_enqueued
from rq.timeouts import JobTimeoutException

RUN = "Zendesk Migration Run"
LIVE = ("Queued", "Running")
HANDOVER = 50 * 60  # seconds a pull's job works before it hands over to the next attempt
QUIET = 60  # a job is given this long to show up in the queue before it counts as gone
RETRY_AFTER = 15 * 60  # wait after a transient error
MAX_FAILURES = 5  # failures in a row, with no progress, before the run needs attention

# Run type -> (the job, the queue's hard time limit for one attempt). A pull hands over long before its
# limit. A migration or a reset cannot stop cleanly in the middle of a write, so theirs is only a backstop
# against a job that hangs; reaching any limit counts as a handover.
METHODS = {
    "Pull": ("frappe_zendesk_helpdesk_migrator.connector.pull.pull_job", 2 * 3600),
    "Migration": ("frappe_zendesk_helpdesk_migrator.connector.runs.run_job", 7 * 24 * 3600),
    "Reset": ("frappe_zendesk_helpdesk_migrator.connector.reset.reset_job", 7 * 24 * 3600),
}


class Stop(Exception):
    """Ends a job's work early; end_attempt settles the run."""


class Superseded(Stop):
    """The run moved on to a newer attempt, or is no longer live."""


class Paused(Stop):
    pass


class HandOver(Stop):
    pass


class Wait(Stop):
    """Resume after *seconds*: a rate limit. *reason* is the run's short "waiting for" (a Data field,
    140 characters at most); *detail* goes to the timeline."""

    def __init__(self, seconds: int, reason: str, detail: str = ""):
        super().__init__(reason)
        self.seconds, self.reason, self.detail = seconds, reason[:140], detail


class Retry(Stop):
    """A transient error: retried after RETRY_AFTER, until MAX_FAILURES in a row."""

    def __init__(self, error: Exception):
        super().__init__(f"{type(error).__name__}: {error}")


class NeedsAttention(Stop):
    """Wait for a person to fix the cause and resume: a refused sign-in, a request Zendesk refuses."""


def busy(but: str | None = None) -> bool:
    """A run (other than *but*) is queued, running or paused: one run at a time."""
    filters = {"status": ["in", [*LIVE, "Paused"]]}
    if but:
        filters["name"] = ["!=", but]
    # A locking read: after claim(), it sees runs other requests committed since this one began.
    return bool(frappe.db.get_value(RUN, filters, "name", for_update=True))


def claim():
    """Hold the runs' lock until this request commits, so two requests cannot both find no run busy and
    each start one."""
    frappe.db.get_value("DocType", RUN, "name", for_update=True)


def job_id(name: str, attempt: int) -> str:
    return f"zendesk-migration::{name}::{attempt}"


def unique_name(kind: str) -> str:
    """A name for a note or a notification about a run, apart from every name a migration's naming gives."""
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
    """What happened to the run, oldest first: its starts, waits, resumes, pauses and end."""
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
    frappe.db.commit()  # the job reads what this wrote
    method, timeout = METHODS[run.run_type]
    frappe.enqueue(
        method,
        queue="long",
        timeout=timeout,
        job_id=job_id(run.name, run.attempt),
        name=run.name,
        attempt=run.attempt,
    )


class Lease:
    """A job's hold on its run: the attempt it was started as, its heartbeat and its time."""

    def __init__(self, name: str, attempt: int):
        self.name, self.attempt = name, attempt
        self.started = time.monotonic()
        self.check()
        status = frappe.db.get_value(RUN, name, "status")
        if status not in LIVE:  # paused, failed or finished since it was queued
            raise Superseded(f"the run is {status}")
        updates = {"status": "Running", "heartbeat": now(), "resume_at": None, "wait_reason": None}
        if not frappe.db.get_value(RUN, name, "started_on"):
            updates["started_on"] = now()
        frappe.db.set_value(RUN, name, updates, update_modified=False)
        frappe.db.commit()

    def check(self):
        """Raise Stop when the run has moved on to another attempt, or someone asked it to pause."""
        frappe.db.rollback()  # read what other sessions committed
        attempt, pause = frappe.db.get_value(RUN, self.name, ["attempt", "pause_requested"])
        if attempt != self.attempt:
            raise Superseded(f"attempt {self.attempt} gave way to attempt {attempt}")
        if pause:
            raise Paused()

    def beat(self, progress: bool = False, **fields):
        """Record that the job is alive (and *fields*), and commit with what it wrote. *progress* (a page, a
        step or a batch done) ends a run of failures."""
        if progress:
            fields["failures"] = 0
        frappe.db.set_value(RUN, self.name, {"heartbeat": now(), **fields}, update_modified=False)
        frappe.db.commit()

    def due(self) -> bool:
        """The job has worked its share and should hand over."""
        return time.monotonic() - self.started > HANDOVER


def start_attempt(name: str, attempt: int) -> Lease | None:
    """The job's lease, or None when the run has moved on or was paused before the job began."""
    try:
        return Lease(name, attempt)
    except Stop as e:
        end_attempt(name, attempt, e)
        return None


def settle(name: str, attempt: int, error: Exception):
    """End an attempt that raised *error*: a Stop or the queue's time limit settles the run; anything else
    fails it, and is raised again for the worker's log."""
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
    """Settle a job that stopped before its run was done: needs attention, paused, handed over, waiting or
    retrying."""
    frappe.db.rollback()
    run = frappe.get_doc(RUN, name)
    if run.attempt != attempt or isinstance(error, Superseded):
        return  # another attempt, or no attempt, owns the run now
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
    """Mark *run* Needs attention (the caller saves it), and tell whoever started it."""
    run.update({"status": "Needs attention", "error": error, "resume_at": None, "wait_reason": None})
    note(run.name, _("Needs attention: {0}").format(error))
    notify(run, _("{0} needs attention").format(run.name), error)


def finish(run, status: str, error: str | None = None):
    """Close the run: Succeeded, Partial or Failed."""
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
    """Tell whoever started the run, in the desk's notifications (and by email, as they have it set)."""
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
    """Pause a run: at once when it has no job, else when its job next checks (a pull after its page, a
    migration after its step)."""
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
    """Paused, needing attention, failed partway, or live with no job and no watchdog to restart it."""
    return run.run_type in METHODS and (
        run.status in ("Paused", "Needs attention", "Failed") or (run.status in LIVE and stopped(run))
    )


def stopped(run) -> bool:
    """A live run that nothing will restart: its job is gone and the watchdog cannot take it on."""
    if run.status not in LIVE or job_live(run) or run.resume_at:
        return False
    return not run.attempt or frappe.utils.scheduler.is_scheduler_inactive()


def resume(name: str):
    claim()
    run = frappe.get_doc(RUN, name)
    if not resumable(run):
        raise frappe.ValidationError(_("This run cannot be resumed."))
    if busy(but=name):
        raise frappe.ValidationError(_("Another run is in progress."))
    if run.run_type == "Migration" and frappe.db.exists(  # any reset or pull at work since it started
        RUN, {"run_type": ["in", ["Reset", "Pull"]], "heartbeat": [">", run.started_on or run.creation]}
    ):
        raise frappe.ValidationError(
            _("The site was reset or Zendesk pulled again after this run started: make a new plan.")
        )
    run.update({"failures": 0, "error": None, "status": "Queued"})
    launch(run, _("Resumed by {0}.").format(frappe.session.user))


def job_live(run) -> bool:
    return bool(run.attempt) and is_job_enqueued(job_id(run.name, run.attempt))


def watchdog():
    """Settle or restart each live run whose job is gone (the scheduler calls this at every tick)."""
    # Only runs launched as attempts: a run left Running by an older version is the person's to resume.
    live = {"status": ["in", list(LIVE)], "attempt": [">", 0]}
    for name in frappe.get_all(RUN, live, pluck="name", order_by="creation"):
        run = frappe.get_doc(RUN, name)
        if run.run_type not in METHODS or job_live(run):
            continue
        if run.pause_requested:  # its job ended before it could pause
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
