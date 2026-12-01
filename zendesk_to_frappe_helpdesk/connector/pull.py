"""Pulls copy a Zendesk account through its API into the site's pull file, in the background.

A pull is a Zendesk Migration Run of type Pull. It has a step per stream (source/streams.py) and a last step that
seals the file. Each page is written to the pull file before its stream's cursor is saved on the step. A pull that
stops anywhere (paused, handed over, rate limited, or its worker restarted) therefore resumes from the page after
the last one saved. At worst a page is written twice, and the seal keeps one copy. Each new pull starts its
streams where the last pull left them, so a top-up before cutover fetches only what changed.

A cursor is only valid for the pull file it was saved with. The file records the account it holds and an id, and
every cursor carries that id. A pull whose cursors belong to another file, because the file was deleted or
replaced, pulls every stream again from the start. A pull file that holds another account must be deleted by a
person first.

The seal writes the pulled file that migrations read and makes it the site's active one. Files stay until someone
deletes them (delete_files). Nothing deletes a file on its own.
"""

import json
import os
import shutil

import duckdb
import frappe
from frappe import _
from frappe.utils import convert_utc_to_system_timezone, get_datetime, now

from zendesk_to_frappe_helpdesk.connector import jobs, oauth, runs
from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.zendesk_migration import ledger
from zendesk_to_frappe_helpdesk.zendesk_migration.source import staging, streams
from zendesk_to_frappe_helpdesk.zendesk_migration.source.zendesk_api import (
    Client,
    RateLimited,
    Refused,
    ZendeskError,
)

RUN = jobs.RUN
SEAL = "seal"
# Pull scopes. A fields pull reads the account's fields and settings, and a data pull reads everything.
FIELDS, DATA = "fields", "data"


def client(on_wait=None, **options) -> Client:
    account = conf.zendesk_account()
    if account.get("auth") == oauth.OAUTH:
        return Client(account.get("url"), bearer=oauth.access_token, on_wait=on_wait, **options)
    return Client(account.get("url"), account.get("email"), account.get("token"), on_wait=on_wait, **options)


def chosen_streams(scope: str = DATA) -> list[streams.Stream]:
    """The streams of a fields pull (streams.FIELDS), or every stream except the optional ones the settings omit."""
    if scope == FIELDS:
        return [stream for stream in streams.STREAMS if stream.entity in streams.FIELDS]
    doc = conf.settings()
    wanted = {"metrics": doc.pull_metric_events, "notifications": doc.pull_email_notifications}
    return [stream for stream in streams.STREAMS if not stream.optional or wanted.get(stream.entity)]


def pull_path() -> str:
    return staging.path_of(staging.PULL_FILE)


def start(scope: str = DATA) -> dict:
    """Queue a pull.

    A fields pull reads the account's fields, settings and rules, so the mapping can be decided before the data is
    pulled. A data pull reads everything and needs a locked mapping. Each stream starts where the last pull that
    read it left off.
    """
    jobs.claim()
    if scope not in (FIELDS, DATA):
        raise conf.ConnectorError(_("Unknown pull: {0}").format(scope))
    if conf.settings().source != conf.ZENDESK:
        raise conf.ConnectorError(_("Choose the Zendesk account as the source first."))
    if scope == DATA:
        require_mapping()
    if jobs.busy():
        raise conf.ConnectorError(_("A run is already in progress."))
    try:
        api = client()
    except ZendeskError as e:
        raise conf.ConnectorError(str(e)) from e
    if problem := ledger.refusal(api.base):
        raise conf.ConnectorError(problem)
    cursors = saved_cursors()
    run = frappe.get_doc(
        {
            "doctype": RUN,
            "run_type": "Pull",
            "status": "Queued",
            "steps": [
                {
                    "step": stream.entity,
                    "source": stream.path,
                    "target": stream.table,
                    "status": "Pending",
                    "cursor": cursors.get(stream.entity),
                }
                for stream in chosen_streams(scope)
            ]
            + [{"step": SEAL, "source": staging.PULL_FILE, "target": "", "status": "Pending"}],
        }
    ).insert()
    jobs.launch(run, _("Started by {0}.").format(frappe.session.user))
    return runs.view(run)


# Rough disk use of one pulled ticket, with its share of comments, users and lists. An export shaped like a real
# account's takes about 3.5 KB a ticket, and the figure is doubled for accounts with longer conversations.
TICKET_BYTES = 8_000
USER_BYTES = 1_000
FILE_BYTES = 4_000_000  # Size of a file before its records. A file holding only the fields is about this size.


def data_pulled() -> bool:
    """Whether the active pulled file holds the account's data, not only its fields."""
    name = conf.settings().staging_file
    return bool(name) and staging.has_table(name, streams.by_entity("tickets").table)


def storage() -> dict:
    """What a data pull needs on this site's disk, and what the disk has.

    The need is a rough estimate. Zendesk's counts of tickets and users are taken at TICKET_BYTES and USER_BYTES
    each, FILE_BYTES is added, and the sum is doubled for the pull file and the sealed copy the migration reads.
    Both files stay until someone deletes them.
    """
    try:
        api = client()
    except ZendeskError as e:
        raise conf.ConnectorError(str(e)) from e
    tickets, users = api.count("tickets"), api.count("users")
    if tickets is None or users is None:
        raise conf.ConnectorError(_("Zendesk did not give its counts of tickets and users."))
    disk = shutil.disk_usage(staging.folder())
    return {
        "tickets": tickets,
        "users": users,
        "needed": 2 * (FILE_BYTES + tickets * TICKET_BYTES + users * USER_BYTES),
        "free": disk.free,
        "files": sum(file["size"] for file in files()),
    }


def require_mapping():
    """Raise unless the mapping is locked. The data is pulled only after the mapping is decided from the fields."""
    if not conf.settings().mapping_locked:
        raise conf.ConnectorError(_("Lock the mapping before pulling the data."))


def saved_cursors() -> dict:
    """Stream -> its cursor, from the latest pull (or pull and migrate run) that read the stream. A fields pull reads
    only some streams."""
    cursors = {}
    entities = {stream.entity for stream in streams.STREAMS}
    kinds = ["Pull", "Pull and migrate"]
    for name in frappe.get_all(RUN, {"run_type": ["in", kinds]}, pluck="name", order_by="creation desc"):
        for row in frappe.get_doc(RUN, name).steps:
            if row.step in entities:
                cursors.setdefault(row.step, row.cursor)
        if len(cursors) >= len(streams.STREAMS):
            break
    return cursors


def holds_data(run) -> bool:
    """Whether *run* is a data pull, which is a pull that read the tickets."""
    return any(row.step == "tickets" for row in run.steps)


def pull_job(name: str, attempt: int) -> None:
    """One attempt of a pull. It pulls the streams not done yet, then seals the file."""
    lease = jobs.start_attempt(name, attempt)
    if not lease:
        return
    try:
        run_pull(lease)
    except RateLimited as e:
        jobs.settle(name, attempt, jobs.Wait(e.seconds, _("Waiting for Zendesk's rate limit")))
    except (Refused, staging.StagingError) as e:  # A person must fix the token, the account or the file.
        jobs.settle(name, attempt, jobs.NeedsAttention(str(e)))
    except (ZendeskError, duckdb.IOException) as e:  # Zendesk is unreachable, or the file is still locked.
        jobs.settle(name, attempt, jobs.Retry(e))
    except Exception as e:
        jobs.settle(name, attempt, e)


def run_pull(lease: jobs.Lease):
    run = frappe.get_doc(RUN, lease.name)

    # A short rate-limit wait is slept inside the job. A pause still takes effect during it.
    def waiting(seconds: int):
        lease.beat(wait_reason=_("Zendesk's rate limit, {0} s").format(seconds))
        lease.check()

    api = client(on_wait=waiting)
    ledger.claim(api.base)  # A pull of another account than the site's migrated tickets came from is refused.
    rows = [row for row in run.steps if row.step != SEAL]
    with staging.Writer(pull_path()) as writer:
        file_id = writer.identify(api.base)
        if any(row.cursor and json.loads(row.cursor).get("file") != file_id for row in rows):
            for row in rows:
                row.update({"status": "Pending", "cursor": None, "ok": 0, "through": None})
                row.db_update()
            jobs.note(
                run.name,
                _("The pull file is not the one this pull's cursors were saved with: every stream starts again."),
            )
        for row in rows:
            if row.status != "Succeeded":
                pull_stream(lease, api, writer, file_id, row, streams.by_entity(row.step))
    lease.check()
    seal(run, next(row for row in run.steps if row.step == SEAL))
    if holds_data(run):
        check_mapping(run)
    jobs.finish(run, "Succeeded")


def check_mapping(run):
    """Check the mapping against the data after a data pull.

    The data can hold values the fields did not show, such as the status of deleted tickets, an option removed
    since, or a user field with no definition. The mapping is suggested again from the data, and every value the
    user decided stays. The mapping is locked again when nothing new waits for a decision. Otherwise it stays
    unlocked and the run's timeline says what to decide.
    """
    from zendesk_to_frappe_helpdesk.connector import mapping

    if not conf.settings().mapping_locked:
        return
    mapping.unlock()
    try:
        conf.detect_tables()  # The data's tables exist now.
        mapping.refresh()
    except Exception as e:  # The pull succeeded; the mapping stays unlocked, since it was not checked.
        jobs.note(
            run.name,
            _("The mapping could not be checked against the data: {0}. Check it and lock it again.").format(e),
        )
        frappe.db.commit()
        return
    problems = mapping.blockers()
    if problems:
        jobs.note(
            run.name,
            _("The data holds values the mapping has not decided ({0}): decide them and lock it again.").format(
                "; ".join(problems)
            ),
        )
    else:
        mapping.lock()
    frappe.db.commit()


def pull_stream(lease: jobs.Lease, api: Client, writer: staging.Writer, file_id: str, row, stream: streams.Stream):
    """Pull one stream from its saved cursor to the end, saving the cursor with each page.

    On a pull step, `planned` holds Zendesk's count and `ok` the number of records pulled.
    """
    saved = json.loads(row.cursor) if row.cursor else {}
    saved.pop("file", None)
    if row.status in ("Running", "Failed"):  # An earlier attempt began this stream. Carry on from its cursor.
        row.status = "Running"
    else:
        row.update({"status": "Running", "started_on": now(), "ok": 0, "through": None})
        if stream.counted:
            row.planned = api.count(stream.entity)
    if stream.whole and not saved.get("next"):
        writer.clear(stream.table)  # The stream is read whole on every pull, so records Zendesk deleted go too.
    writer.ensure(stream.table, stream.columns)
    row.db_update()
    lease.beat(wait_reason=None)
    tickets_table = streams.by_entity("tickets").table

    def tickets(since: int, ticket: int, limit: int) -> list:
        return writer.updated_after(tickets_table, since, ticket, limit)

    def uncommented(after: int, upto: int | None, limit: int) -> tuple[list, int]:
        return writer.uncommented_tickets(tickets_table, stream.table, after, upto, limit)

    for records, state, done in streams.pages(api, stream, saved, tickets, uncommented):
        lease.check()
        writer.write(stream.table, stream.columns, records)
        row.update({"cursor": json.dumps({**state, "file": file_id}), "ok": (row.ok or 0) + len(records)})
        if reached := streams.through(records):
            reached = convert_utc_to_system_timezone(get_datetime(reached)).replace(tzinfo=None)
            row.through = max(reached, get_datetime(row.through)) if row.through else reached
        row.db_update()
        lease.beat(progress=True, wait_reason=None)
        if not done and lease.due():
            raise jobs.HandOver()
    row.update({"status": "Succeeded", "completed_on": now()})
    row.db_update()
    lease.beat(progress=True)


def seal(run, row):
    """Write the pulled file from the pull file and make it the one migrations read."""
    row.update({"status": "Running", "started_on": now()})
    row.db_update()
    frappe.db.commit()
    name = staging.sealed_name(run.name)
    counts = staging.seal(pull_path(), staging.path_of(name))
    row.update({"status": "Succeeded", "completed_on": now(), "ok": sum(counts.values()), "target": name})
    row.db_update()
    run.staging_file = name
    frappe.db.set_single_value(conf.SETTINGS, "staging_file", name)
    jobs.note(
        run.name,
        _("The data is ready to migrate: {0} records in {1} tables.").format(sum(counts.values()), len(counts)),
    )


# ---------------------------------------------------------------------------
# Files, deleted only on request
# ---------------------------------------------------------------------------


def files() -> list[dict]:
    """The files on the site for the All runs list: each pulled file a run sealed, and the pull file."""
    active = conf.settings().staging_file
    out = [
        {
            "run": run.name,
            "file": run.staging_file,
            "size": staging.size_of(run.staging_file),
            "active": run.staging_file == active,
        }
        for run in frappe.get_all(
            RUN,
            {
                "run_type": ["in", ["Pull", "Pull and migrate"]],
                "staging_file": ["is", "set"],
                "file_deleted_on": ["is", "not set"],
            },
            ["name", "staging_file"],
            order_by="creation desc",
        )
    ]
    if os.path.exists(pull_path()):
        out.append(
            {"run": None, "file": staging.PULL_FILE, "size": staging.size_of(staging.PULL_FILE), "active": False}
        )
    return out


def delete_files(names: list[str]) -> None:
    """Delete the files *names*, which are pulled files or the pull file.

    Each file is checked first, so either all are deleted or none. The runs stay, marked with when and by whom
    their file was deleted. Deleting the pull file makes the next pull start afresh.
    """
    jobs.claim()
    listed = {file["file"]: file for file in files()}
    for name in names:
        if name not in listed:
            raise conf.ConnectorError(_("{0} is not a file on this site.").format(name))
        if jobs.busy() and (name == staging.PULL_FILE or listed[name]["active"]):
            raise conf.ConnectorError(_("A run is using {0}; delete it when the run is over.").format(name))
    for name in names:
        staging.delete(name)
        if listed[name]["active"]:
            frappe.db.set_single_value(conf.SETTINGS, "staging_file", "")
        if run := listed[name]["run"]:
            frappe.db.set_value(RUN, run, {"file_deleted_on": now(), "file_deleted_by": frappe.session.user})
            jobs.note(run, _("{0} deleted by {1}.").format(name, frappe.session.user))
