"""Pull and migrate together: one background job pulls the Zendesk account and migrates it as it arrives.

A run of type "Pull and migrate" moves through three phases, recorded on the run so any attempt carries on:

1. Master data. The lists (groups, fields, tags, views, rules, macros) and every user are pulled, then the
   master steps run: custom fields, tags, agents and teams, customers, trigger categories, triggers,
   automations, macros and views.
2. Pull and migrate. The conductor loops: it pulls one page of the stream that has reached least far whenever
   Zendesk's rate limit allows, and between requests it migrates rounds of ready tickets (source/ready.py) in
   batches (ticket/live.py). Users are pulled again every few minutes and new ones migrated. Each ticket moves
   as it was when pulled, whatever its status, with the comments it had then.
3. Finish. Once every stream has caught up with Zendesk and no ticket is ready, the last tickets move, including
   those whose users never came, the pull file is sealed as a pull's is, and the reconciliation runs.

The job runs without a time limit and never hands over. It still dies with its worker, so it keeps the lease,
the attempt number and the heartbeat of every run, and the watchdog starts a new attempt when it dies. Every
attempt rebuilds what it knows from what was committed: the streams' cursors on the run's steps and the ledger.

Failures are expected. Zendesk being slow, down or rate limiting only delays pulling; migrating carries on
meanwhile. A request Zendesk refuses, such as a refused sign-in, stops pulling, lets the ready tickets finish,
then asks for a person. The breaker stops the run for a person when tickets keep failing, when a sample of
migrated tickets differs from Zendesk, or when the database stays unreachable. Every attempt starts with a small
canary round whose tickets are read back and compared before full rounds go on.
"""

import datetime
import gc
import json
import os
import time
import uuid
from collections import deque

import duckdb
import frappe
from frappe import _
from frappe.utils import add_to_date, convert_utc_to_system_timezone, get_datetime, now, now_datetime

from zendesk_to_frappe_helpdesk.connector import jobs, mapping, pull, runs
from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.zendesk_migration import ledger, targets
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.source import ready, staging, streams
from zendesk_to_frappe_helpdesk.zendesk_migration.source.zendesk_api import (
    RateLimited,
    Refused,
    ZendeskError,
    account_url,
)
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import NAME_LENGTH

RUN = jobs.RUN
STEP_DOCTYPE = "Zendesk Migration Run Step"
LIVE = "Pull and migrate"
MASTER, PULLING, FINISHING = "Master data", "Pull and migrate", "Finish"
QUEUE = "zendesk_migration"  # Its own queue when the bench's workers config defines it, else the long queue.

# Rows on the run: one per stream (as a pull has), one per migration step, and the seal. Migration rows carry a
# prefix, because some streams and steps share a name.
STEP_PREFIX = "migrate_"
TICKET_STEP = f"{STEP_PREFIX}tickets"
MASTER_STEPS = (
    "fields",
    "tag",
    "agents",
    "customers",
    "trigger_categories",
    "triggers",
    "automations",
    "macros",
    "views",
)
USER_STEPS = ("agents", "customers")
GATING = ("comments", "scores", "metrics", "notifications")  # A ticket waits until these reach its update time.
# Streams that send records in time order, so how far one has reached holds in the middle of a pass. Every other
# list is trusted only after a whole pass, from the moment that pass began.
TIME_ORDERED = {"comments", "metrics"}
FAMILY = {"tickets": "incremental", "comments": "incremental", "metrics": "incremental", "users": "users"}

CANARY = 25  # Tickets in the first round of every attempt, read back and compared before full rounds.
ROUND_BATCHES = 20  # Batches in a round at most, so pulling never waits long.
ROUND_CHECKPOINT = 128 * 2**20  # Bytes of pulled pages not yet checkpointed that a round starts with at most.
ROUND_EVERY = 15 * 60  # Seconds between rounds, unless enough tickets were pulled sooner.
ROUND_TICKETS = 10  # Batches' worth of newly pulled tickets that start a round early.
POLL = {"tickets": 60, "comments": 60, "metrics": 300, "scores": 300, "notifications": 1800, "users": 600}
MARGIN = 120  # Seconds a list pass is trusted short of when it began; Zendesk leaves out the latest minute.
MAX_BACKOFF = 15 * 60
HEARTBEAT = 30
SAMPLE_EVERY = 50  # Batches between reconciliation samples.
SAMPLE = 5
DATABASE_PATIENCE = 30 * 60  # Seconds the database may stay unreachable before the breaker trips.
# The breaker trips when, among the last FAILURE_WINDOW tickets attempted, more than FAILURE_SHARE failed (and at
# least FAILURE_FLOOR did), or when SAME_ERROR tickets in a row failed for the same reason.
FAILURE_WINDOW, FAILURE_SHARE, FAILURE_FLOOR, SAME_ERROR = 1000, 0.05, 20, 25


class Tripped(Exception):
    """The breaker stopped the run. A person looks, then resumes."""


# ---------------------------------------------------------------------------
# Starting a run
# ---------------------------------------------------------------------------


def queue() -> str:
    from frappe.utils.background_jobs import get_queues_timeout

    return QUEUE if QUEUE in get_queues_timeout() else "long"


def workers_for(name: str) -> int | None:
    """How many workers serve the queue *name*, or None when the job queue (Redis) cannot be reached."""
    from frappe.utils.background_jobs import generate_qname, get_workers
    from redis.exceptions import RedisError

    qname = generate_qname(name)
    try:
        return sum(1 for worker in get_workers() if qname in worker.queue_names())
    except RedisError:
        return None


def batch_size() -> int:
    size = conf.settings().batch_size or conf.DEFAULT_BATCH
    return max(conf.MIN_BATCH, min(conf.MAX_BATCH, int(size)))


def account_base() -> str:
    """The account's base URL as pulls record it, or "" when the settings name none."""
    try:
        return account_url(conf.zendesk_account().get("url"))
    except ZendeskError:
        return ""


def preflight() -> dict:
    """What stops a pull and migrate run from starting, what to know first, and what it will do."""
    doc = conf.settings()
    problems, warnings = [], []
    if doc.source != conf.ZENDESK:
        problems.append(_("Choose the Zendesk account as the source."))
    if not doc.mapping_locked:
        problems.append(_("Lock the mapping first."))
    if jobs.busy():
        problems.append(_("Another run or a reset is in progress."))
    if problem := targets.auto_triage_problem():
        problems.append(problem)
    if doc.source == conf.ZENDESK and (problem := ledger.refusal(account_base())):
        problems.append(problem)
    if frappe.utils.scheduler.is_scheduler_inactive():
        problems.append(_("The scheduler is disabled on this site, so nothing would restart a run that stops."))
    name = queue()
    workers = workers_for(name)
    if workers is None:
        problems.append(_("The background job queue cannot be reached, so no run could start."))
    elif not workers:
        problems.append(_("No background worker serves the {0} queue.").format(name))
    elif name == "long" and workers < 2:
        warnings.append(
            _(
                "The run holds a long-queue worker until it ends, and this bench has one, so other long jobs wait "
                "meanwhile. A worker for a {0} queue avoids that."
            ).format(QUEUE)
        )
    hd = frappe.get_cached_doc("HD Settings")
    if hd.get("auto_close_tickets"):
        warnings.append(
            _(
                "Helpdesk closes tickets that wait {0} days in {1}. Migrated tickets are old, so they would be "
                "closed as they arrive, with the emails that go with it. Turn auto-close off for the run."
            ).format(hd.get("auto_close_after_days"), hd.get("auto_close_status"))
        )
    samples = sample_tickets()
    if samples:
        warnings.append(
            _(
                "Helpdesk's sample ticket ({0}) holds an ID a Zendesk ticket may use. Delete it first, or that "
                "Zendesk ticket fails as an ID the site already uses."
            ).format(", ".join(samples))
        )
    disk = None
    if not problems:
        try:
            disk = pull.storage()
            if disk["free"] < disk["needed"]:
                problems.append(_("The disk has less free space than the pull is likely to need."))
        except conf.ConnectorError as e:
            problems.append(str(e))
    return {
        "problems": problems,
        "warnings": warnings,
        "disk": disk,
        "batch_size": batch_size(),
        "lock": {"by": doc.mapping_locked_by, "on": doc.mapping_locked_on},
        "sample_tickets": samples,
    }


def sample_tickets() -> list[str]:
    """Helpdesk's own sample tickets, which hold low ticket IDs that a Zendesk account uses too."""
    return frappe.get_all("HD Ticket", runs.SAMPLE_TICKET, pluck="name")


def delete_sample_tickets() -> dict:
    """Delete Helpdesk's sample tickets before a pull and migrate run, as the Review step offers for a plan."""
    from frappe.model.delete_doc import delete_dynamic_links

    if jobs.busy():
        raise conf.ConnectorError(_("A run or a reset is in progress."))
    for ticket in sample_tickets():
        frappe.delete_doc("HD Ticket", ticket, force=True, ignore_permissions=True)
        delete_dynamic_links("HD Ticket", ticket)
    return preflight()


def start() -> dict:
    """Queue a pull and migrate run from the locked mapping."""
    jobs.claim()
    checks = preflight()
    if checks["problems"]:
        raise conf.ConnectorError("; ".join(checks["problems"]))
    profile = mapping.build_profile()
    doc = conf.settings()
    steps = [step for step in MASTER_STEPS if frappe.db.table_exists(runs.STEPS[step][1])] + ["tickets"]
    if not profile.get("attachments", "file_url"):  # Unless the ticket step links the files, they are copied.
        steps.append("attachments")
    options = {
        "on_collision": profile.on_collision,
        "unknown_assignee": profile.unknown_assignee,
        "ticket_file_copies": False,
        "rules_active": bool(doc.rules_active),
    }
    cursors = pull.saved_cursors()
    rows = [
        {
            "step": stream.entity,
            "source": stream.path,
            "target": stream.table,
            "status": "Pending",
            "cursor": cursors.get(stream.entity),
        }
        for stream in pull.chosen_streams(pull.DATA)
    ]
    rows += [
        {"step": f"{STEP_PREFIX}{step}", "source": runs.STEPS[step][0], "target": runs.STEPS[step][1]} for step in steps
    ]
    rows.append({"step": pull.SEAL, "source": staging.PULL_FILE, "target": ""})
    run = frappe.get_doc(
        {
            "doctype": RUN,
            "run_type": LIVE,
            "status": "Queued",
            "phase": MASTER,
            "profile": profile.data,
            "plan": {"steps": steps, "options": options, "batch_size": checks["batch_size"]},
            "steps": [{"status": "Pending", **row} for row in rows],
        }
    ).insert()
    jobs.launch(run, _("Started by {0}.").format(frappe.session.user))
    return runs.view(run)


def retry_failed(name: str) -> dict:
    """Give the run's failed tickets another try: they wait as parked, and the run carries on to pick them up."""
    jobs.claim()
    run = frappe.get_doc(RUN, name)
    if run.run_type != LIVE:
        raise conf.ConnectorError(_("Only a pull and migrate run retries failed tickets."))
    if run.status in jobs.LIVE:
        raise conf.ConnectorError(_("Pause the run first, or let it finish."))
    if jobs.busy(exclude=name):
        raise conf.ConnectorError(_("Another run or a reset is in progress."))
    failed = ledger.ids_with(name, ledger.FAILED)
    if not failed:
        raise conf.ConnectorError(_("No ticket failed in this run."))
    ledger.record(name, [(ticket_id, ledger.PARKED, _("Retry asked for"), None) for ticket_id in failed])
    frappe.db.sql(  # nosemgrep
        f"UPDATE `tab{STEP_DOCTYPE}` SET failed = 0, status = 'Running' WHERE parent = %s AND step = %s",
        (name, TICKET_STEP),
    )
    if run.phase == FINISHING:
        run.db_set("phase", PULLING, update_modified=False)
    run.reload()
    run.update({"status": "Queued", "failures": 0, "error": None, "completed_on": None})
    jobs.launch(run, _("{0} failed tickets retried by {1}.").format(len(failed), frappe.session.user))
    return runs.view(run)


def details(run) -> dict:
    """The ledger's view of a pull and migrate run, for the page."""
    ledger.ensure_table()
    return {
        "counts": ledger.counts(run.name),
        "parked": ledger.reasons(run.name, ledger.PARKED),
        "failed": ledger.reasons(run.name, ledger.FAILED),
        "left_out": ledger.reasons(run.name, ledger.LEFT_OUT),
    }


# Parts of a profile that mapping.build_profile derives from the export rather than from what a person decided. They
# change as the data arrives, so they never count as a change of mapping.
DERIVED = (("zendesk", "hosts"), ("statuses", "custom"), ("ai", "intents"), ("attachments", "file_names"))


def decided(profile: dict) -> dict:
    """The profile without its derived parts: what a person decided."""
    out = json.loads(json.dumps(profile, default=str))
    for section, key in DERIVED:
        if isinstance(out.get(section), dict):
            out[section].pop(key, None)
    return out


def compatible(old: dict, new: dict) -> str:
    """Why the profile *new* cannot replace *old* while a run is under way, or "" when it can.

    Only value maps may change, and only by adding a value: every value already mapped keeps its Helpdesk value,
    so no migrated ticket would have been written differently. Parts derived from the export are not compared."""
    old, new = decided(old), decided(new)
    old_values, new_values = old.get("values") or {}, new.get("values") or {}
    rest = {key: value for key, value in old.items() if key != "values"}
    if rest != {key: value for key, value in new.items() if key != "values"}:
        return _("only value maps may change while the run is under way")
    for kind, mapped in old_values.items():
        for value, target in (mapped or {}).items():
            if (new_values.get(kind) or {}).get(value) != target:
                return _("{0} {1} was mapped to {2}").format(kind, value, target)
    return ""


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------


def live_job(name: str, attempt: int) -> None:
    """One attempt of a pull and migrate run, without a time limit."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.live import DatabaseUnavailable

    lease = jobs.start_attempt(name, attempt)
    if not lease:
        return
    try:
        Conductor(lease).conduct()
    except (Refused, staging.StagingError, Tripped, DatabaseUnavailable) as e:
        jobs.settle(name, attempt, jobs.NeedsAttention(str(e)))
    # The pull file may still be held by a job that is dying, and a fresh attempt starts with fresh memory.
    except (duckdb.IOException, duckdb.OutOfMemoryException) as e:
        jobs.settle(name, attempt, jobs.Retry(e))
    except Exception as e:
        jobs.settle(name, attempt, e)
    finally:
        frappe.flags.zendesk_source_file = None


class Breaker:
    """Watches what happens to tickets and trips when the run should stop digging."""

    def __init__(self):
        self.recent = deque(maxlen=FAILURE_WINDOW)
        self.same, self.last_reason = 0, None
        self.unreachable_since = None

    def tickets(self, written: int, failures: list[str]):
        self.recent.extend([0] * written + [1] * len(failures))
        for reason in failures:
            key = (reason or "")[:80]
            self.same = self.same + 1 if key == self.last_reason else 1
            self.last_reason = key
        if self.same >= SAME_ERROR:
            raise Tripped(_("{0} tickets in a row failed for the same reason: {1}").format(self.same, failures[-1]))
        if written:
            self.same, self.last_reason = 0, None
        failed = sum(self.recent)
        if failed >= FAILURE_FLOOR and failed > FAILURE_SHARE * len(self.recent):
            raise Tripped(
                _("{0} of the last {1} tickets failed; the last: {2}").format(failed, len(self.recent), failures[-1])
            )

    def database_down(self):
        self.unreachable_since = self.unreachable_since or time.monotonic()
        if time.monotonic() - self.unreachable_since > DATABASE_PATIENCE:
            raise Tripped(
                _("The database has been unreachable for more than {0} minutes.").format(DATABASE_PATIENCE // 60)
            )

    def database_up(self):
        self.unreachable_since = None


def utc(epoch: int) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(epoch, datetime.UTC)


def naive_utc(value):
    """A DuckDB timestamp as the ledger stores it: UTC, without a zone."""
    if value is None:
        return None
    value = get_datetime(value)
    return value.astimezone(datetime.UTC).replace(tzinfo=None) if value.tzinfo else value


class Conductor:
    def __init__(self, lease: jobs.Lease):
        self.lease = lease
        self.run = frappe.get_doc(RUN, lease.name)
        self.plan = self.run.get_plan()
        self.options = self.plan["options"]
        self.batch = self.plan.get("batch_size") or conf.DEFAULT_BATCH
        self.rows = {row.step: row for row in self.run.steps}
        names = {stream.entity for stream in streams.STREAMS}
        self.streams = [streams.by_entity(row.step) for row in self.run.steps if row.step in names]
        self.adopt_mapping()
        use_profile(self.run.get_profile())
        self.api = pull.client(on_wait=None, retries=1, timeout=60, max_sleep=0)
        self.breaker = Breaker()
        self.canary = True
        self.passes: dict[str, list] = {}  # entity -> [page generator, when its pass began by Zendesk's clock]
        self.next_pass: dict[str, float] = {}  # entity -> when its next pass may begin (monotonic)
        self.allowed: dict[str, float] = {}  # rate-limit family or entity -> when it may send again (monotonic)
        self.backoff: dict[str, int] = {}
        self.caught: dict[str, float] = {}  # entity -> when a pass last reached the end (epoch)
        self.first_caught: dict[str, float] = {}  # entity -> when a pass first reached the end (epoch)
        self.last_round = 0.0  # epoch
        self.ready_left = 0  # ready tickets a round left for the next one
        self.tickets_at_round = 0
        self.users_migrated_at = self.rows["users"].ok or 0
        self.users_round = time.monotonic()
        self.batches_since_sample = 0
        self.pull_refused = None
        self.wait_reason = None
        self.last_pulled = None  # The stream that sent the last request.

    def adopt_mapping(self):
        """Take a mapping changed since the run began, when the change only adds value maps."""
        if not conf.settings().mapping_locked:
            raise jobs.NeedsAttention(_("Lock the mapping again to resume the run."))
        started = self.run.get_profile().data
        current = mapping.build_profile().data
        if decided(current) == decided(started):
            return
        problem = compatible(started, current)
        if problem:
            raise jobs.NeedsAttention(_("The mapping changed since the run began: {0}.").format(problem))
        # Only the value maps are taken; what the run derived from the export when it began stays as it was.
        adopted = {**json.loads(json.dumps(started, default=str)), "values": current.get("values") or {}}
        self.run.db_set("profile", json.dumps(adopted, default=str), update_modified=False)
        jobs.note(self.run.name, _("New value maps taken: parked tickets that use them will move."))
        frappe.db.commit()  # nosemgrep

    # ------------------------------------------------------------------
    # The phases
    # ------------------------------------------------------------------

    def conduct(self):
        ledger.claim(self.api.base)  # Commits.
        remove_slices()
        with staging.Writer(pull.pull_path()) as writer:
            self.writer, self.db = writer, writer.db
            self.file_id = writer.identify(self.api.base)
            self.check_cursors()
            ready.load_done(self.db, ledger.decided())
            if self.run.phase == MASTER:
                self.master()
                self.set_phase(PULLING)
            if self.run.phase == PULLING:
                self.pull_and_migrate()
                self.set_phase(FINISHING)
            self.final_rounds()
        self.finish()

    def set_phase(self, phase: str):
        self.run.phase = phase
        frappe.db.set_value(RUN, self.run.name, "phase", phase, update_modified=False)
        jobs.note(self.run.name, _("Phase: {0}.").format(phase))
        frappe.db.commit()  # nosemgrep

    def check_cursors(self):
        rows = [self.rows[stream.entity] for stream in self.streams]
        if any(row.cursor and json.loads(row.cursor).get("file") != self.file_id for row in rows):
            for row in rows:
                row.update({"status": "Pending", "cursor": None, "ok": 0, "through": None})
                row.db_update()
            jobs.note(
                self.run.name,
                _("The pull file is not the one this run's cursors were saved with: every stream starts again."),
            )
            frappe.db.commit()  # nosemgrep

    def master(self):
        """Pull the lists and every user, then migrate the master data."""
        for stream in self.streams:
            if stream.entity in streams.FIELDS or stream.entity == "users":
                while not self.pull_page(stream, wait=True):
                    self.lease.check()
        self.migrate_master(MASTER_STEPS)

    def pull_and_migrate(self):
        while True:
            self.lease.check()
            if self.caught_up():
                return
            pulled = self.pull_due()
            if self.round_due(idle=not pulled):
                self.migrate_round()
                continue
            if self.users_due():
                self.users_topup()
                continue
            if self.pull_refused and not self.ready_left:
                raise Refused(self.pull_refused)
            if not pulled:
                self.idle()

    def final_rounds(self):
        """Migrate what is left: users pulled since the last top-up first, then every ready ticket, counting a
        ticket whose users never came as ready."""
        self.migrate_master(USER_STEPS)
        while self.migrate_round(relax_users=True, final=True):
            self.lease.check()

    # ------------------------------------------------------------------
    # Pulling
    # ------------------------------------------------------------------

    def candidates(self) -> list[streams.Stream]:
        """The streams that may send a request now, in the order they should (priority)."""
        moment = time.monotonic()
        due = []
        for stream in self.streams:
            entity = stream.entity
            if entity in streams.FIELDS or self.pull_refused:
                continue
            if entity not in self.passes and self.next_pass.get(entity, 0) > moment and not self.finishing(entity):
                continue
            if max(self.allowed.get(FAMILY.get(entity, entity), 0), self.allowed.get(entity, 0)) > moment:
                continue
            due.append(stream)
        return sorted(due, key=self.priority)

    def finishing(self, entity: str) -> bool:
        """Whether *entity* is a stream a ticket needs that has not caught up since the tickets did. Such a stream
        checks again at once, without waiting for its poll interval, so the run can finish."""
        tickets = self.first_caught.get("tickets")
        return bool(tickets) and entity in GATING and self.caught.get(entity, 0) < tickets

    def priority(self, stream: streams.Stream) -> tuple:
        """Streams in the middle of a pass first, the one that has reached least far first. Streams that caught
        up and only check for news come after, the one checked longest ago first, so each gets its turn.

        The tickets, while in the middle of a pass, take every other request whatever their position: a ticket
        dated far in the future (accounts have them) would otherwise make the stream look ahead and starve it,
        and tickets must be in the file before their comments can make them ready."""
        entity = stream.entity
        if entity in self.caught and entity not in self.passes:
            return (2, self.caught[entity])
        if entity == "tickets" and self.last_pulled != "tickets":
            return (0, 0.0)
        return (1, self.position(entity))

    def position(self, entity: str) -> float:
        through = self.rows[entity].through
        return get_datetime(through).timestamp() if through else 0.0

    def pull_due(self) -> bool:
        """Pull one page of the stream furthest behind, if any may send a request now."""
        for stream in self.candidates():
            self.pull_page(stream)
            return True
        return False

    def pull_page(self, stream: streams.Stream, wait: bool = False) -> bool:
        """Pull one page of *stream* and save its cursor. Returns whether the stream's pass reached the end.

        With *wait*, a rate limit or an unreachable Zendesk is waited out here, as the master data has nothing
        else to do. Otherwise the stream is set aside until it may try again, and the conductor migrates."""
        entity = stream.entity
        row = self.rows[entity]
        while True:
            if entity not in self.passes:
                saved = json.loads(row.cursor) if row.cursor else {}
                for key in ("file", "complete_before"):
                    saved.pop(key, None)
                self.passes[entity] = [streams.pages(self.api, stream, saved, self.tickets, self.uncommented), None]
                if row.status != "Running":
                    row.update({"status": "Running", "started_on": row.started_on or now()})
                    if stream.counted and not row.planned:
                        row.planned = self.api.count(entity)
                self.writer.ensure(stream.table, stream.columns)
            generator, began = self.passes[entity]
            try:
                records, state, done = next(generator)
                if began is None:
                    # A pass counts from when Zendesk answered its first page, by Zendesk's own clock, so a clock
                    # on this server that runs ahead never makes data look complete too early.
                    began = self.passes[entity][1] = self.api.served_at() or time.time()
            except StopIteration:
                self.passes.pop(entity, None)
                return True
            except RateLimited as e:
                self.passes.pop(entity, None)
                self.hold(FAMILY.get(entity, entity), e.seconds, _("Zendesk's rate limit"))
                if not wait:
                    return False
                self.sleep(e.seconds)
                continue
            except Refused as e:
                self.passes.pop(entity, None)
                if wait:
                    raise
                self.pull_refused = str(e)
                jobs.note(self.run.name, _("Pulling stopped: {0} Ready tickets finish first.").format(str(e)))
                return False
            except ZendeskError as e:
                self.passes.pop(entity, None)
                seconds = min(MAX_BACKOFF, self.backoff.get(entity, 5) * 2)
                self.backoff[entity] = seconds
                self.hold(entity, seconds, _("Waiting for Zendesk: {0}").format(str(e)[:80]))
                if not wait:
                    return False
                self.sleep(seconds)
                continue
            self.backoff.pop(entity, None)
            self.last_pulled = entity
            self.save_page(stream, row, records, state, done, began)
            self.pace(FAMILY.get(entity, entity))
            if done:
                self.passes.pop(entity, None)
                self.caught[entity] = time.time()
                self.first_caught.setdefault(entity, self.caught[entity])
                self.next_pass[entity] = time.monotonic() + POLL.get(entity, 600)
            return done

    def tickets(self, since: int, ticket: int, limit: int) -> list:
        """The pulled tickets after (*since*, *ticket*), for the streams read one ticket at a time."""
        return self.writer.updated_after(streams.by_entity("tickets").table, since, ticket, limit)

    def uncommented(self, after: int, upto: int | None, limit: int) -> tuple[list, int]:
        tickets, comments = streams.by_entity("tickets").table, streams.by_entity("comments").table
        return self.writer.uncommented_tickets(tickets, comments, after, upto, limit)

    def comments_checked(self) -> int | None:
        """How far the comments stream has looked for tickets the export left without comments (streams.pages)."""
        row = self.rows.get("comments")
        if not row:
            return None
        return int((json.loads(row.cursor) if row.cursor else {}).get("checked") or 0)

    def save_page(self, stream, row, records, state, done, began):
        """Write a page to the pull file, then its cursor and how far the stream's data is complete."""
        self.writer.write(stream.table, stream.columns, records)
        saved = {**state, "file": self.file_id}
        before = json.loads(row.cursor).get("complete_before") if row.cursor else None
        if done:
            # A pass that reached the end has everything Zendesk had when it began, short of the latest minute,
            # which Zendesk leaves out. Without this the newest records would wait for the next event anywhere.
            reached = int(began - MARGIN)
        else:
            reached = None
        if stream.paging == "time":
            # The next page starts at the page's last second, so every record before it is in.
            saved["complete_before"] = max(int(state.get("start_time") or 0), reached or 0)
        elif stream.entity in TIME_ORDERED and state.get("since"):
            saved["complete_before"] = max(int(state["since"]) - 1, int(before or 0), reached or 0)
        elif stream.paging == "links":
            saved["complete_before"] = reached if done else before
        elif stream.paging == "tickets":
            # Read one pulled ticket at a time, in update order: every ticket updated before the last one read is
            # in, and at the end of a pass, the last one too. Zendesk's clock says nothing about tickets the pull
            # file did not hold yet, so the pass's start is not used.
            since = int(state.get("since") or 0)
            saved["complete_before"] = max(since + 1 if done else since, int(before or 0))
        row.update({"cursor": json.dumps(saved), "ok": (row.ok or 0) + len(records)})
        if reached := streams.through(records):
            reached = convert_utc_to_system_timezone(get_datetime(reached)).replace(tzinfo=None)
            row.through = max(reached, get_datetime(row.through)) if row.through else reached
        if done and self.run.phase == MASTER:
            row.update({"status": "Succeeded", "completed_on": now()})
        row.db_update()
        self.wait_reason = None
        self.lease.beat(progress=True, wait_reason=None)

    def pace(self, family: str):
        """Hold the family's requests when Zendesk's headers say its budget is spent until it resets."""
        headers = self.api.headers or {}
        budget = headers.get("Zendesk-RateLimit-incremental-exports") if family == "incremental" else None
        if budget:
            parts = dict(part.strip().split("=", 1) for part in budget.split(";") if "=" in part)
            remaining, resets = parts.get("remaining"), parts.get("resets")
        else:
            remaining, resets = headers.get("ratelimit-remaining"), headers.get("ratelimit-reset")
        try:
            if remaining is not None and int(remaining) <= 0:
                self.hold(family, int(resets or 60), _("Zendesk's rate limit"))
        except ValueError:  # A header in a shape this does not know: Retry-After still paces the stream.
            pass

    def hold(self, key: str, seconds: int, reason: str):
        self.allowed[key] = time.monotonic() + seconds
        until = add_to_date(now_datetime(), seconds=seconds)
        self.wait_reason = f"{reason}, until {str(until)[11:16]}"[:NAME_LENGTH]
        self.lease.beat(wait_reason=self.wait_reason)

    def complete_before(self) -> datetime.datetime | None:
        """The time (UTC) before which every stream a ticket needs is complete, or None until they all are."""
        times = []
        for entity in GATING:
            if entity not in self.rows:
                continue
            cursor = json.loads(self.rows[entity].cursor) if self.rows[entity].cursor else {}
            if not cursor.get("complete_before"):
                return None
            times.append(int(cursor["complete_before"]))
        return utc(min(times)) if times else None

    def caught_up(self) -> bool:
        """Whether the run has caught up with Zendesk: the tickets reached the end once, every stream a ticket
        needs reached the end after that, and a round after those found nothing more ready.

        It is measured from the tickets' first catch-up, so streams that keep checking for news never move the
        finish line. A ticket that changes after that moment is left for a later run."""
        moment = self.finish_line()
        return bool(moment) and not self.ready_left and self.last_round >= moment

    def finish_line(self) -> float | None:
        """When the streams a ticket needs last caught up after the tickets first did, or None before they all
        have."""
        tickets = self.first_caught.get("tickets")
        if not tickets:
            return None
        gating = [self.caught.get(entity, 0) for entity in GATING if entity in self.rows]
        if any(moment < tickets for moment in gating):
            return None
        return max([tickets, *gating])

    def idle(self):
        """Nothing may send yet: sleep until the next stream may, beating the heartbeat."""
        moment = time.monotonic()
        wake = [when for when in (*self.allowed.values(), *self.next_pass.values()) if when > moment]
        seconds = max(1.0, min(HEARTBEAT, min(wake, default=moment + HEARTBEAT) - moment))
        if not self.wait_reason:
            self.lease.beat(wait_reason=_("Waiting for new data in Zendesk"))
        self.sleep(seconds)

    def sleep(self, seconds: float):
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            time.sleep(min(HEARTBEAT, left))
            self.lease.check()
            self.lease.beat()

    # ------------------------------------------------------------------
    # Migrating
    # ------------------------------------------------------------------

    def round_due(self, idle: bool = False) -> bool:
        """Whether to migrate a round now: tickets are left from the last one, enough were pulled, nothing may be
        pulled now (the wait is free time), or the round timer is up."""
        if self.complete_before() is None:
            return False
        if self.ready_left:
            return True
        pulled = (self.rows["tickets"].ok or 0) - self.tickets_at_round
        if pulled and (self.canary or idle or pulled >= ROUND_TICKETS * self.batch):
            return True
        if pulled and time.time() - self.last_round >= ROUND_EVERY:
            return True
        # Once everything has caught up, one round after that decides whether all is done.
        moment = self.finish_line()
        return bool(moment) and self.last_round < moment

    def migrate_round(self, relax_users: bool = False, final: bool = False) -> int:
        """Migrate one round of ready tickets. Returns how many were migrated or failed in it."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.live import DatabaseUnavailable

        before = self.complete_before()
        if before is None:
            return 0
        self.last_round = time.time()
        self.tickets_at_round = self.rows["tickets"].ok or 0
        self.checkpoint()
        cap = CANARY if self.canary else ROUND_BATCHES * self.batch
        found = ready.classify(
            self.db, before, self.run.get_profile(), cap, relax_users=relax_users, checked=self.comments_checked()
        )
        self.record_classes(found)
        if final and not found["ready"] and found["waiting"]:
            jobs.note(
                self.run.name,
                _("{0} tickets changed in Zendesk while the run finished; a later run takes them.").format(
                    found["waiting"]
                ),
            )
        self.ready_left = 0
        if not found["ready"]:
            return 0
        while True:
            try:
                self.migrate_slice(found["ready"])
                self.breaker.database_up()
                break
            except DatabaseUnavailable:
                self.breaker.database_down()
                self.lease.beat(wait_reason=_("Waiting for the database"))
                self.sleep(60)
        self.ready_left = found["ready_total"] - len(found["ready"])
        return len(found["ready"])

    def checkpoint(self):
        """Write the pages pulled since the last checkpoint into the pull file, once they are many.

        The writer checkpoints only after its threshold (staging.SETTINGS), which suits a pull. A round reads
        much of the file, so it starts from a checkpointed one and its memory goes to its queries."""
        wal = f"{self.writer.path}.wal"
        if os.path.exists(wal) and os.path.getsize(wal) > ROUND_CHECKPOINT:
            self.db.execute("CHECKPOINT")

    def record_classes(self, found: dict):
        """Record the parked and left out tickets, and the migrated tickets Zendesk has sent again."""
        rows = [(ticket_id, ledger.PARKED, reason, None) for ticket_id, reason in found["parked"]]
        rows += [(ticket_id, ledger.LEFT_OUT, reason, None) for ticket_id, reason in found["left_out"]]
        if rows:
            ledger.record(self.run.name, rows)
        if mapping.add_values(found.get("unmapped") or {}):
            jobs.note(
                self.run.name,
                _("Tickets use values the mapping does not cover; they are listed in the mapping to decide."),
            )
        row = self.rows[TICKET_STEP]
        state = json.loads(row.cursor) if row.cursor else {}
        newer, top = ready.newer_copies(self.db, int(state.get("changed_seq") or 0))
        ledger.mark_changed(newer)
        row.cursor = json.dumps({**state, "changed_seq": top})
        # Only these fields: the batches add to ok and failed in SQL, which a whole-row update would undo.
        frappe.db.set_value(
            STEP_DOCTYPE,
            row.name,
            {"cursor": row.cursor, "skipped": (row.skipped or 0) + len(found["left_out"])},
            update_modified=False,
        )
        row.skipped = (row.skipped or 0) + len(found["left_out"])
        frappe.db.commit()  # nosemgrep
        ready.add_done(self.db, [ticket_id for ticket_id, _reason in found["left_out"]])

    def migrate_slice(self, ids: list[int]):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.live import LiveTicketMigration

        path = slice_path("slice", self.run.name)
        ready.build_slice(self.db, path, ids, on_part=self.lease.beat)
        updated = {
            int(ticket_id): naive_utc(updated_at)
            for ticket_id, updated_at in self.db.execute("SELECT id, updated_at FROM _live_round_tickets").fetchall()
        }
        row = self.rows[TICKET_STEP]
        if row.status != "Running":
            row.status = "Running"
            frappe.db.set_value(STEP_DOCTYPE, row.name, {"status": "Running", "started_on": row.started_on or now()})
            frappe.db.commit()  # nosemgrep
        frappe.flags.zendesk_source_file = path
        steps = []
        try:
            migration = LiveTicketMigration(
                run=self.run.name,
                step=row.name,
                source_updated=updated,
                limit=self.batch,
                unknown_assignee=self.options["unknown_assignee"],
                ticket_file_copies=self.options["ticket_file_copies"],
                on_page=self.between_batches,
            )
            steps.append(migration)
            migration.run()
            self.breaker.tickets(migration.migrated, self.round_failures(ids))
            if f"{STEP_PREFIX}attachments" in self.rows:
                self.copy_attachments(steps, self.between_batches)
            self.batches_since_sample += max(1, -(-len(ids) // self.batch))
            if self.canary or self.batches_since_sample >= SAMPLE_EVERY:
                self.check_sample(CANARY if self.canary else SAMPLE)
                self.batches_since_sample = 0
        finally:
            frappe.flags.zendesk_source_file = None
            release(steps, path)
        known = ledger.outcomes(ids)
        # A ticket the round neither wrote nor failed would come back in every round. It fails instead, so the
        # run always moves on and a person sees it.
        undecided = [ticket_id for ticket_id in ids if known.get(int(ticket_id)) in (None, ledger.PARKED)]
        if undecided:
            ledger.record(
                self.run.name,
                [
                    (ticket_id, ledger.FAILED, _("Not written in its round: see the error log"), None)
                    for ticket_id in undecided
                ],
            )
            frappe.db.sql(  # nosemgrep
                f"UPDATE `tab{STEP_DOCTYPE}` SET failed = coalesce(failed, 0) + %s WHERE name = %s",
                (len(undecided), self.rows[TICKET_STEP].name),
            )
            frappe.db.commit()  # nosemgrep
            known = ledger.outcomes(ids)
        ready.add_done(self.db, [ticket_id for ticket_id, outcome in known.items() if outcome != ledger.PARKED])
        if self.canary:
            self.canary = False
            jobs.note(self.run.name, _("Canary round checked: {0} tickets.").format(len(ids)))
        self.lease.beat(progress=True)

    def round_failures(self, ids: list[int]) -> list[str]:
        rows = frappe.db.sql(  # nosemgrep
            f"""SELECT reason FROM `{ledger.TABLE}` WHERE entity = %s AND outcome = %s AND run = %s
            AND zendesk_id IN %s ORDER BY modified""",
            (ledger.TICKET, ledger.FAILED, self.run.name, tuple(ids)),
        )
        return [reason or "" for (reason,) in rows]

    def between_batches(self):
        """After each committed batch: take a pause or a newer attempt, and send a request if one is due."""
        self.lease.check()
        self.pull_due()
        self.lease.beat(progress=True)

    def check_sample(self, size: int):
        """Read back migrated tickets of this round and compare them with the slice. A difference trips the breaker."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.discover import connect_source
        from zendesk_to_frappe_helpdesk.zendesk_migration.plan import Planner
        from zendesk_to_frappe_helpdesk.zendesk_migration.reconcile import sample_tickets

        conn = connect_source()
        try:
            result = sample_tickets(Planner(conn, {"on_collision": "skip"}), size)
        finally:
            conn.close()
        known = ledger.outcomes([mismatch["ticket"] for mismatch in result["mismatches"]])
        # Attachments are left out: a file Zendesk no longer serves fails to download, which the ticket step logs
        # with its ticket and the report counts. The ticket's own data is what must match.
        wrong = [
            m
            for m in result["mismatches"]
            if known.get(int(m["ticket"])) == ledger.MIGRATED
            and set(m.get("differs") or {"missing": 1}) - {"attachments"}
        ]
        if wrong:
            raise Tripped(
                _("A migrated ticket differs from Zendesk: {0}").format(json.dumps(wrong[0], default=str)[:300])
            )

    def migrate_master(self, steps):
        """Run master steps from a slice of the lists and the users."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.plan import run_steps

        wanted = [step for step in self.plan["steps"] if step in steps]
        if not wanted:
            return
        path = slice_path("master", self.run.name)
        build_master_slice(self.db, path)
        counts = {}

        def on_step(step: str, event: str):
            row = self.rows[f"{STEP_PREFIX}{step}"]
            if event == "start":
                self.lease.check()
                counts[step] = frappe.db.count(row.target)
                row.update({"status": "Running", "started_on": row.started_on or now()})
            else:
                written = frappe.db.count(row.target) - counts[step]
                row.update({"status": "Succeeded", "completed_on": now(), "ok": (row.ok or 0) + written})
            row.db_update()
            self.lease.beat(progress=True)

        frappe.flags.zendesk_source_file = path
        try:
            run_steps({"options": self.options, "steps": wanted}, on_step=on_step, activate=False)
        finally:
            frappe.flags.zendesk_source_file = None
            release([], path)

    def users_due(self) -> bool:
        new = (self.rows["users"].ok or 0) - self.users_migrated_at
        return new > 0 and time.monotonic() - self.users_round >= POLL["users"]

    def users_topup(self):
        """Migrate the users pulled since the last top-up, so tickets parked for them can move."""
        self.users_round = time.monotonic()
        self.users_migrated_at = self.rows["users"].ok or 0
        self.migrate_master(USER_STEPS)

    # ------------------------------------------------------------------
    # Finishing
    # ------------------------------------------------------------------

    def copy_missed_attachments(self):
        """Copy the attachments a round did not get to, from the sealed file of everything pulled.

        A round writes its tickets first and their files after; a job that dies between the two leaves those
        tickets migrated without their files, and no later round takes them again. Files already on the site are
        skipped, so this downloads only what was missed."""

        def alive():
            self.lease.check()
            self.lease.beat(progress=True)

        steps = []
        try:
            self.copy_attachments(steps, alive, final=True)
        finally:
            release(steps, None)

    def copy_attachments(self, steps: list, on_page, final: bool = False):
        """Copy the attachments of the tickets migrated so far, and count the new Files and the failures on the
        attachments row.

        A round adds the failures of its own tickets. The final copy retries every attachment still missing, so
        its failures replace the rounds': they are the attachments the run ends without.

        The step is added to *steps* before it runs, so the caller releases it whatever happens."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.attachments import AttachmentMigration
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import ERROR_COUNTER

        row = self.rows[f"{STEP_PREFIX}attachments"]
        before, errors = frappe.db.count(row.target), ERROR_COUNTER.count
        steps.append(AttachmentMigration(ticket_file_copies=self.options["ticket_file_copies"], on_page=on_page))
        steps[-1].run()
        written = frappe.db.count(row.target) - before
        failed = ERROR_COUNTER.count - errors  # The step logs one error for each attachment it could not copy.
        row.update(
            {
                "status": "Running",
                "started_on": row.started_on or now(),
                "ok": (row.ok or 0) + written,
                "failed": failed if final else (row.failed or 0) + failed,
            }
        )
        row.db_update()
        frappe.db.commit()  # nosemgrep

    def finish(self):
        """Seal the pull file, reconcile, and close the run."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.plan import PlanError
        from zendesk_to_frappe_helpdesk.zendesk_migration.reconcile import reconcile
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import ERROR_COUNTER

        self.lease.check()
        pull.seal(self.run, self.rows[pull.SEAL])
        frappe.db.set_value(RUN, self.run.name, "staging_file", self.run.staging_file, update_modified=False)
        frappe.db.commit()  # nosemgrep
        if f"{STEP_PREFIX}attachments" in self.rows:
            self.copy_missed_attachments()
        run = frappe.get_doc(RUN, self.run.name)  # The batches' counters, as committed.
        for row in run.steps:
            if row.step.startswith(STEP_PREFIX) and row.status in ("Running", "Pending"):
                row.update({"status": "Partial" if row.failed else "Succeeded", "completed_on": now()})
            elif row.status == "Running":
                row.update({"status": "Succeeded", "completed_on": now()})
        counts = ledger.counts(run.name)
        if self.options.get("rules_active"):  # Only now, with every ticket in, may the rules act on them.
            from zendesk_to_frappe_helpdesk.zendesk_migration.plan import activate_rules

            turned_on = activate_rules(self.plan["steps"])
            jobs.note(run.name, _("Rules turned on: {0}.").format({k: len(v) for k, v in turned_on.items()}))
        try:
            run.reconciliation = reconcile()
        except PlanError as e:
            # The data holds values no ticket could be written with, so those tickets wait as parked. The
            # reconciliation refuses such data; the ledger already says which tickets they are.
            run.reconciliation = {"ok": False, "error": str(e)}
            jobs.note(run.name, _("The reconciliation could not run: {0}").format(str(e)))
        run.errors = ERROR_COUNTER.count
        clean = not counts[ledger.FAILED] and not counts[ledger.PARKED] and run.get_reconciliation().get("ok")
        jobs.finish(run, "Succeeded" if clean else "Partial")


def build_master_slice(db, path: str):
    """A slice with every list and the users, the latest copy of each, for the master steps."""
    staging.remove(path)
    db.execute(f"ATTACH {ready.literal(path)} AS slice")
    try:
        for stream in streams.STREAMS:
            if (stream.entity in streams.FIELDS or stream.entity == "users") and ready.columns(db, stream.table):
                ready.copy_latest(db, f"main.{staging.quote(stream.table)}", stream.table)
    finally:
        db.execute("DETACH slice")


def slice_path(kind: str, run: str) -> str:
    """A new file for one round. A name is never used twice, so a connection a step left open on an earlier round's
    file can never collide with the next one."""
    return staging.path_of(f"{kind}-{frappe.scrub(run)}-{uuid.uuid4().hex[:8]}.duckdb")


def release(steps: list, path: str | None):
    """Close the source connections of a round's steps, let go of any they made inside, and remove the file."""
    for step in steps:
        conn = getattr(step, "postgres_conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # Already closed.
                pass
    gc.collect()  # Steps run through plan.run_steps are not reachable here; their connections close when collected.
    if path and os.path.basename(path).startswith(("slice-", "master-")):  # Only a round's own file.
        staging.remove(path)


def remove_slices():
    """Remove the slice files a killed attempt left behind. Only this module's own file names are touched."""
    for name in os.listdir(staging.folder()):
        if name.startswith(("slice-", "master-")) and name.endswith(".duckdb"):
            staging.remove(staging.path_of(name))
