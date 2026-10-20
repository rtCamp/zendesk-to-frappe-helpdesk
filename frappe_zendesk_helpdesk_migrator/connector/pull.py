"""Pulls: copy a Zendesk account through its API into the site's pull file, in the background.

A pull is a Zendesk Migration Run of type Pull, with a step per stream (source/streams.py) and a last step
that seals the file. Each page is written to the pull file, then its stream's cursor is saved on the step,
so a pull stopped anywhere (paused, handed over, rate limited, its worker restarted) resumes from the page
after the last one saved; at worst a page is written twice, and the seal keeps one copy. Each new pull
starts its streams where the last pull left them, so a top-up before cutover fetches only what changed.

A cursor is only good in the pull file it was saved with: the file records the account it holds and an id,
and every cursor carries that id. A pull whose cursors belong to another file (it was deleted, or replaced)
pulls every stream again from the start; a pull file that holds another account needs a person to delete
it first.

The seal writes the pulled file migrations read and makes it the site's active one. Files stay until
someone deletes them (delete_files); nothing deletes one on its own.
"""

import json
import os

import duckdb
import frappe
from frappe import _
from frappe.utils import convert_utc_to_system_timezone, get_datetime, now

from frappe_zendesk_helpdesk_migrator.connector import jobs, runs
from frappe_zendesk_helpdesk_migrator.connector import settings as conf
from frappe_zendesk_helpdesk_migrator.zendesk_migration.source import staging, streams
from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.zendesk_api import (
    Client,
    RateLimited,
    Refused,
    ZendeskError,
)

RUN = jobs.RUN
SEAL = "seal"


def client(on_wait=None) -> Client:
    account = conf.zendesk_account()
    return Client(account.get("url"), account.get("email"), account.get("token"), on_wait=on_wait)


def chosen_streams() -> list[streams.Stream]:
    """Every stream but the optional ones the settings leave out."""
    doc = conf.settings()
    wanted = {"metrics": doc.pull_metric_events, "notifications": doc.pull_email_notifications}
    return [s for s in streams.STREAMS if not s.optional or wanted.get(s.entity)]


def pull_path() -> str:
    return staging.path_of(staging.PULL_FILE)


def start() -> dict:
    """Queue a pull of every chosen stream, each from where the last pull left it."""
    jobs.claim()
    if conf.settings().source != conf.ZENDESK:
        raise conf.ConnectorError(_("Choose the Zendesk account as the source first."))
    if jobs.busy():
        raise conf.ConnectorError(_("A run is already in progress."))
    try:
        client()
    except ZendeskError as e:
        raise conf.ConnectorError(str(e)) from e
    previous = runs.latest("Pull")
    cursors = {row.step: row.cursor for row in previous.steps} if previous else {}
    run = frappe.get_doc(
        {
            "doctype": RUN,
            "run_type": "Pull",
            "status": "Queued",
            "steps": [
                {
                    "step": s.entity,
                    "source": s.path,
                    "target": s.table,
                    "status": "Pending",
                    "cursor": cursors.get(s.entity),
                }
                for s in chosen_streams()
            ]
            + [{"step": SEAL, "source": staging.PULL_FILE, "target": "", "status": "Pending"}],
        }
    ).insert()
    jobs.launch(run, _("Started by {0}.").format(frappe.session.user))
    return runs.view(run)


def pull_job(name: str, attempt: int) -> None:
    """One attempt of a pull: the streams not done yet, then the seal."""
    lease = jobs.start_attempt(name, attempt)
    if not lease:
        return
    try:
        run_pull(lease)
    except RateLimited as e:
        jobs.settle(name, attempt, jobs.Wait(e.seconds, _("Waiting for Zendesk's rate limit")))
    except (Refused, staging.StagingError) as e:  # a person must fix it: the token, the account, the file
        jobs.settle(name, attempt, jobs.NeedsAttention(str(e)))
    except (ZendeskError, duckdb.IOException) as e:  # Zendesk unreachable, or the file still locked
        jobs.settle(name, attempt, jobs.Retry(e))
    except Exception as e:
        jobs.settle(name, attempt, e)


def run_pull(lease: jobs.Lease):
    run = frappe.get_doc(RUN, lease.name)

    def waiting(seconds: int):  # a short rate-limit wait, slept in the job: a pause still takes effect
        lease.beat(wait_reason=_("Zendesk's rate limit, {0} s").format(seconds))
        lease.check()

    api = client(on_wait=waiting)
    rows = [row for row in run.steps if row.step != SEAL]
    with staging.Writer(pull_path()) as writer:
        file = writer.identify(api.base)
        if any(row.cursor and json.loads(row.cursor).get("file") != file for row in rows):
            for row in rows:
                row.update({"status": "Pending", "cursor": None, "ok": 0, "through": None})
                row.db_update()
            jobs.note(
                run.name,
                _("The pull file is not the one this pull's cursors were saved with: every stream starts again."),
            )
        for row in rows:
            if row.status != "Succeeded":
                pull_stream(lease, api, writer, file, row, streams.by_entity(row.step))
    lease.check()
    seal(run, next(row for row in run.steps if row.step == SEAL))
    jobs.finish(run, "Succeeded")


def pull_stream(lease: jobs.Lease, api: Client, writer: staging.Writer, file: str, row, stream: streams.Stream):
    """Pull one stream from its saved cursor to the end, saving the cursor with each page. On a pull step,
    `planned` holds Zendesk's count and `ok` the records pulled."""
    saved = json.loads(row.cursor) if row.cursor else {}
    saved.pop("file", None)
    if row.status in ("Running", "Failed"):  # an earlier attempt's: carry on from its cursor
        row.status = "Running"
    else:
        row.update({"status": "Running", "started_on": now(), "ok": 0, "through": None})
        if stream.counted:
            row.planned = api.count(stream.entity)
    if stream.whole and not saved.get("next"):
        writer.clear(stream.table)  # read whole on every pull: what Zendesk deleted goes too
    writer.ensure(stream.table, stream.columns)
    row.db_update()
    lease.beat(wait_reason=None)
    for records, state, done in streams.pages(api, stream, saved):
        lease.check()
        writer.write(stream.table, stream.columns, records)
        row.update({"cursor": json.dumps({**state, "file": file}), "ok": (row.ok or 0) + len(records)})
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
    run.staging_file = name
    frappe.db.set_single_value(conf.SETTINGS, "staging_file", name)
    jobs.note(run.name, _("Sealed {0}: {1} records in {2} tables.").format(name, sum(counts.values()), len(counts)))


# ---------------------------------------------------------------------------
# Files, deleted only on request
# ---------------------------------------------------------------------------


def files() -> list[dict]:
    """The files on the site, for All runs: each pull's pulled file, and the pull file."""
    active = conf.settings().staging_file
    out = [
        {
            "run": r.name,
            "file": r.staging_file,
            "size": staging.size_of(r.staging_file),
            "active": r.staging_file == active,
        }
        for r in frappe.get_all(
            RUN,
            {"run_type": "Pull", "staging_file": ["is", "set"], "file_deleted_on": ["is", "not set"]},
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
    """Delete the files *names* (pulled files, or the pull file), all or none: each is checked first. The
    runs stay, marked with when and by whom; deleting the pull file makes the next pull start afresh."""
    jobs.claim()
    listed = {f["file"]: f for f in files()}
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
