"""Ticket batches for a pull and migrate run, written on the assumption that every write can fail.

The ticket step reads a round's slice file (source/ready.py) as it reads any pulled file. This subclass changes
how each page of tickets is written:

- A ticket's rows are built on their own, then checked against the database's column sizes (when the database
  would refuse a value that is too long). A ticket that fails the check is recorded as Failed with the field and
  never touches the database.
- A batch is one transaction: the rows of every ticket in it, their ledger rows and the step's counter. Before it
  commits, the batch checks that none of its rows were on the site already and that all of them are there now.
- A deadlock, a lock timeout or a lost connection rolls the batch back and tries it again, with a growing wait.
  Bad data (a duplicate key, a value the database refuses, rows that did not land) splits the batch in halves,
  down to the one ticket at fault, which is recorded as Failed while every other ticket is written.
- Nothing falls back to row-by-row inserts, so a ticket is in Helpdesk with all its rows or not at all.
"""

import contextlib
import random
import time
from collections import defaultdict

import frappe
import pymysql
from frappe import db

from zendesk_to_frappe_helpdesk.zendesk_migration import ledger

from ..base import insert_ignore
from .migrate import BATCH_DOCTYPES, TicketMigration, local_datetime, site_ticket_creations


def site_updates(ids) -> dict[int, object]:
    """Each ticket id's last change on the site, as naive UTC, the form the ledger keeps Zendesk's updated_at in."""
    from datetime import UTC
    from zoneinfo import ZoneInfo

    from frappe.utils import get_system_timezone

    if not ids:
        return {}
    zone = ZoneInfo(get_system_timezone())
    padding = (frappe.get_meta("HD Ticket").autoname or "").count("#")
    names = {str(ticket_id) for ticket_id in ids} | {str(ticket_id).zfill(padding) for ticket_id in ids}
    rows = db.sql(  # nosemgrep
        "SELECT name, modified FROM `tabHD Ticket` WHERE name IN %(names)s", {"names": tuple(names)}
    )
    return {
        int(name): modified.replace(tzinfo=zone).astimezone(UTC).replace(tzinfo=None)
        for name, modified in rows
        if str(name).isdigit() and modified
    }


STEP_TABLE = "tabZendesk Migration Run Step"
RETRIES = 5
NAME_CHUNK = 1000
# MariaDB error codes. A lost connection is worth another try; the others are about the data in the batch.
CONNECTION_LOST = {2003, 2006, 2013}
LOCKED = {1205, 1213}
BAD_DATA = {1048, 1062, 1153, 1264, 1265, 1292, 1366, 1406, 1452, 4025}


class BatchRejected(Exception):
    """The batch cannot be written as built: rows already on the site, or rows that did not land."""


class DatabaseUnavailable(Exception):
    """The database kept failing after every retry, so the batch stops rather than write half-understood data."""


def error_code(error: Exception) -> int | None:
    code = error.args[0] if getattr(error, "args", None) else None
    return code if isinstance(code, int) else None


def is_transient(error: Exception) -> bool:
    if isinstance(error, frappe.QueryDeadlockError | frappe.QueryTimeoutError | pymysql.err.InterfaceError):
        return True
    return error_code(error) in CONNECTION_LOST | LOCKED


def is_bad_data(error: Exception) -> bool:
    return isinstance(error, BatchRejected | pymysql.err.IntegrityError | pymysql.err.DataError) or (
        error_code(error) in BAD_DATA
    )


class LiveTicketMigration(TicketMigration):
    def __init__(self, run: str, step: str, source_updated: dict, **kwargs):
        # A pull and migrate run never stops a round for a used ticket id: the ticket is recorded as Failed and
        # the rest move. Inline images stay off, as in a migration run, and so does post_load.
        kwargs.update(
            {"on_collision": "skip", "post_load": False, "save_files_from_url": False, "restart": True, "workers": 1}
        )
        self.run_name, self.step_name, self.source_updated = run, step, source_updated
        self.migrated = self.failed = 0
        super().__init__(**kwargs)
        mode = db.sql("SELECT @@SESSION.sql_mode")[0][0] or ""
        self._strict = "STRICT" in mode.upper()
        self._column_limits: dict[str, dict[str, int]] = {}

    def checkpoint_job(self) -> str:
        return f"live|{self.run_name}"

    def check_collisions(self) -> bool:
        """Record the slice's tickets that the site already has, and leave them out of the round.

        A ticket with the same creation is this Zendesk ticket, written before: it counts as Migrated as of the copy
        that was migrated, which the ledger has, or else the site's last change to the ticket. A newer copy in
        Zendesk then counts as changed after migration. A ticket with another creation
        is a different ticket that holds the id: this one is Failed, and nothing is overwritten."""
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(f'SELECT id, created_at FROM "{self.collection_name}"')
            rows = cursor.fetchall()
        local = site_ticket_creations([ticket_id for ticket_id, _ in rows])
        found = [ticket_id for ticket_id, created in rows if ticket_id in local]
        # The ledger's time is Zendesk's, while the site's own changes to a ticket would hide a later Zendesk change.
        held = {**site_updates(found), **ledger.source_times(found)}
        decided, newer = [], []
        for ticket_id, created in rows:
            if ticket_id not in local:
                continue
            same = local[ticket_id] == local_datetime(created)
            pulled = self.source_updated.get(int(ticket_id))
            on_site = held.get(int(ticket_id)) if same else pulled
            decided.append(
                (
                    ticket_id,
                    ledger.MIGRATED if same else ledger.FAILED,
                    "Already on the site" if same else "The site uses this ticket ID for another ticket",
                    on_site,
                )
            )
            if same and pulled and on_site and pulled > on_site:
                newer.append((ticket_id, pulled))
        if decided:
            failed = sum(1 for row in decided if row[1] == ledger.FAILED)
            ledger.record(self.run_name, decided)
            ledger.mark_changed(newer)
            self._count(failed=failed)
            db.commit()  # nosemgrep
            self.failed += failed
            self._skip_ticket_ids = {int(row[0]) for row in decided}
        return True

    def bulk_insert(self, batch: list[dict], doctype: str | None = None):
        """Insert the rows in bulk and let any error reach the batch, which rolls back and decides what next."""
        if self.dry_run or not batch:
            return
        fields = sorted({key for record in batch for key in record if key != "doctype"})
        insert_ignore(doctype or self.doctype, fields, [[record.get(field) for field in fields] for record in batch])

    def insert_page_with_retry(self, data: list[dict], checkpoint, rows_done: int):
        """Write one page: build each ticket, set aside the ones that fail the checks, write the rest."""
        known = ledger.outcomes([doc["name"] for doc in data])
        data = [doc for doc in data if known.get(int(doc["name"])) not in (ledger.MIGRATED, ledger.FAILED)]
        if not data:
            return
        names = [doc["name"] for doc in data]
        maps = (
            self.get_comments_for_tickets(names),
            self.get_matrix_for_tickets(names),
            self.get_scores_for_tickets(names),
            self.get_notifications_for_tickets(names),
        )
        built, failures = {}, []
        for doc in data:
            try:
                rows, urls = self._process_ticket_batch([doc], *maps)
            except Exception as error:
                failures.append((doc["name"], f"Could not be built: {type(error).__name__}: {error}"))
                continue
            problem = self.check_rows(rows)
            if problem:
                failures.append((doc["name"], problem))
            else:
                built[doc["name"]] = (rows, urls)
        if failures:
            self.record_failures(failures)
        self.write(list(built), built)

    def write(self, names: list, built: dict):
        """Write the tickets *names*. Bad data splits them in halves until the ticket at fault is alone."""
        if not names:
            return
        try:
            self.write_with_retry(names, built)
        except Exception as error:
            if not is_bad_data(error):
                raise
            if len(names) == 1:
                self.record_failures([(names[0], f"{type(error).__name__}: {error}")])
                return
            self._logger.warning("A batch of %d tickets was refused (%s); splitting it.", len(names), error)
            half = len(names) // 2
            self.write(names[:half], built)
            self.write(names[half:], built)

    def write_with_retry(self, names: list, built: dict):
        for attempt in range(1, RETRIES + 1):
            try:
                self.write_once(names, built)
                return
            except Exception as error:
                with contextlib.suppress(Exception):
                    db.rollback()  # A lost connection fails this too; the reconnect below replaces it.
                if not is_transient(error):
                    raise
                if error_code(error) in CONNECTION_LOST or isinstance(error, pymysql.err.InterfaceError):
                    self.reconnect()
                if attempt == RETRIES:
                    raise DatabaseUnavailable(f"{type(error).__name__}: {error}") from error
                self._logger.warning("A batch hit %s; trying again (%d of %d).", error, attempt, RETRIES - 1)
                time.sleep(min(60, 2**attempt) + random.random())

    def write_once(self, names: list, built: dict):
        """One transaction: the tickets' rows, their ledger rows and the counter, checked before the commit."""
        rows: dict[str, list[dict]] = defaultdict(list)
        for name in names:
            for doctype, docs in built[name][0].items():
                rows[doctype].extend(docs)
        before = self.existing_names(rows)
        taken = {doctype: found for doctype, found in before.items() if found and doctype != "File"}
        if taken:
            doctype, found = next(iter(taken.items()))
            raise BatchRejected(f"{len(found)} {doctype} rows are already on the site, such as {sorted(found)[0]}")
        self.ensure_tags({link["tag"] for link in rows.get("Tag Link", [])})
        self.ensure_ticket_types({row.get("ticket_type") for row in rows.get("HD Ticket", [])} - {None, ""})
        self.ensure_intents(
            {row.get(self._intent_field) for row in rows.get("HD Ticket", [])} - {None} if self._intent_field else set()
        )
        self.ensure_options(rows.get("HD Ticket", []))
        for doctype in BATCH_DOCTYPES:
            if rows.get(doctype):
                self.bulk_insert(rows[doctype], doctype=doctype)
        self.verify(rows)
        ledger.record(
            self.run_name, [(name, ledger.MIGRATED, None, self.source_updated.get(int(name))) for name in names]
        )
        self._count(ok=len(names))
        db.commit()  # nosemgrep
        self.migrated += len(names)

    @property
    def _intent_field(self) -> str | None:
        from zendesk_to_frappe_helpdesk.zendesk_migration import targets

        return targets.TRIAGE_FIELDS["intent"] if self._extended else None

    def existing_names(self, rows: dict) -> dict[str, set]:
        found = {}
        for doctype, docs in rows.items():
            names = sorted({str(doc["name"]) for doc in docs if doc.get("name")})
            present = set()
            for start in range(0, len(names), NAME_CHUNK):
                chunk = names[start : start + NAME_CHUNK]
                present.update(
                    row[0]
                    for row in db.sql(  # nosemgrep
                        f"SELECT name FROM `tab{doctype}` WHERE name IN %(names)s", {"names": tuple(chunk)}
                    )
                )
            found[doctype] = present
        return found

    def verify(self, rows: dict):
        """Raise BatchRejected unless every row the batch built is on the site now."""
        after = self.existing_names(rows)
        for doctype, docs in rows.items():
            wanted = {str(doc["name"]) for doc in docs if doc.get("name")}
            missing = wanted - after.get(doctype, set())
            if missing:
                raise BatchRejected(
                    f"{len(missing)} of {len(wanted)} {doctype} rows did not land, such as {sorted(missing)[0]}"
                )

    def check_rows(self, rows: dict) -> str | None:
        """What the database would refuse in these rows, or None. Only checked when it refuses long values."""
        if not self._strict:
            return None
        for doctype, docs in rows.items():
            limits = self.column_limits(doctype)
            for doc in docs:
                for field, value in doc.items():
                    limit = limits.get(field)
                    if limit and isinstance(value, str) and len(value) > limit:
                        return f"{doctype} {field} is {len(value)} characters; the column holds {limit}"
        return None

    def column_limits(self, doctype: str) -> dict[str, int]:
        if doctype not in self._column_limits:
            self._column_limits[doctype] = {
                column: int(length)
                for column, length in db.sql(
                    """SELECT column_name, character_maximum_length FROM information_schema.columns
                    WHERE table_schema = DATABASE() AND table_name = %s AND data_type IN ('varchar', 'char')""",
                    f"tab{doctype}",
                )
                if length
            }
        return self._column_limits[doctype]

    def record_failures(self, failures: list[tuple]):
        """Record tickets that could not be written, in their own transaction, so the rest carry on."""
        for ticket_id, reason in failures:
            self._logger.error("Ticket %s was not migrated: %s", ticket_id, reason)
        ledger.record(
            self.run_name,
            [
                (ticket_id, ledger.FAILED, reason, self.source_updated.get(int(ticket_id)))
                for ticket_id, reason in failures
            ],
        )
        self._count(failed=len(failures))
        db.commit()  # nosemgrep
        self.failed += len(failures)

    def _count(self, ok: int = 0, failed: int = 0):
        db.sql(  # nosemgrep
            f"UPDATE `{STEP_TABLE}` SET ok = coalesce(ok, 0) + %s, failed = coalesce(failed, 0) + %s WHERE name = %s",
            (ok, failed, self.step_name),
        )

    def reconnect(self):
        try:
            db.close()
        except Exception:  # The connection is already gone.
            pass
        db.connect()
