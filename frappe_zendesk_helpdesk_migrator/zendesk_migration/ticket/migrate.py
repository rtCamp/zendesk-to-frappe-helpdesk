import json
import mimetypes
import os
import re
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager

import frappe
from frappe import db, get_doc, get_site_path, session
from frappe import scrub as frappe_scrub
from frappe.utils import convert_utc_to_system_timezone, get_datetime, get_time, get_url, getdate
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from rich.progress import Progress

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import sanitize_group_name, valid_email

from .. import custom_fields
from ..base import ZendeskMigrationBase
from ..csv_generator import CSVGenerator
from ..intent import SENTIMENT_MAP, IntentMigration
from ..load_state import Checkpoint, IndexGuard, checkpoints
from ..profile import ZENDESK_STATUS_ORDER, active_profile
from .constant import (
    CUSTOMER_PORTAL_CHANNELS,
    INTENT_CONFIDENCE_MAP,
    LANGUAGE_CONFIDENCE_MAP,
    LANGUAGE_MAP,
    SENTIMENT_CONFIDENCE_MAP,
)

MATRIX_FIELDS = ["reply_time", "resolution_time"]

RATING_MAP = {"good": 0.8, "bad": 0.2}

# Tables whose non-unique indexes --drop-indexes removes for the load and restores afterwards.
LOAD_INDEX_DOCTYPES = ("HD Ticket", "Communication", "File")
RANGE_JOB_METHOD = "frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.parallel.run_range"
POLL_SECONDS = 5
PAGE_RETRIES = 5  # parallel range jobs can deadlock on shared rows (Tag, unique keys); a page is retried

# Bulk-insert order for one page of tickets: the tickets first, then rows that point at them.
BATCH_DOCTYPES = [
    "HD Ticket",
    targets.TRIAGE,  # only with helpdesk_extended
    "Communication",
    "HD Ticket Comment",
    "File",
    "Tag Link",
    "Document Follow",
    "ToDo",
]


# Source columns no step reads: the comments' raw and plain copies of the body, their metadata and
# uploads, the metric events' SLA policies, and Airbyte's own columns. Leaving them out of the page reads
# saves most of the bytes Postgres sends and psycopg2 decodes.
UNUSED_SOURCE_COLUMNS = frozenset(
    {"body", "plain_body", "metadata", "uploads", "audit_id", "sla", "group_sla"}
    | {"_airbyte_raw_id", "_airbyte_extracted_at", "_airbyte_meta", "_airbyte_generation_id"}
)


def site_ticket_creations(ids) -> dict[int, object]:
    """Ticket id -> creation, for the ids the site already uses. Stock Helpdesk names tickets by a
    naming series (text, zero-padded: its sample ticket is "0001"); a site may use an integer id. Asked
    as text in both forms, read back as integers."""
    if not ids:
        return {}
    pad = (frappe.get_meta("HD Ticket").autoname or "").count("#")
    names = {str(i) for i in ids} | {str(i).zfill(pad) for i in ids}
    rows = db.sql(  # nosemgrep
        "SELECT name, creation FROM `tabHD Ticket` WHERE name IN %(names)s", {"names": tuple(names)}
    )
    return {int(name): creation for name, creation in rows if str(name).isdigit()}


def local_datetime(value):
    """A Zendesk UTC timestamp as the naive site-local datetime Frappe stores."""
    if not value:
        return None
    return convert_utc_to_system_timezone(get_datetime(value)).replace(tzinfo=None)


def unmapped_values(cursor, table: str, profile) -> str:
    """The ticket statuses and priorities in *table* the profile maps to nothing, as a message ("" when
    there are none). A ticket never gets a status or a priority by guess."""
    out = []
    checks = (
        ("status", profile.status_map, False),
        ("priority", profile.priority_map, True),
        ("type", profile.type_map, True),
    )
    for column, mapped, blank_ok in checks:
        cursor.execute(
            sql.SQL("SELECT DISTINCT coalesce({}::text, '') FROM {}").format(
                sql.Identifier(column), sql.Identifier(table)
            )
        )
        missing = sorted(v or "(empty)" for (v,) in cursor.fetchall() if v not in mapped and not (blank_ok and not v))
        if missing:
            out.append(f"{column} {', '.join(missing)}")
    return (
        f"Tickets use values with no Helpdesk {' and '.join(c.split()[0] for c in out)}: {'; '.join(out)}. Map them in values."
        if out
        else ""
    )


class TicketMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "zendesk_incremental_tickets")
        kwargs.setdefault("ticket_fields_collection_name", "zendesk_ticket_fields")
        kwargs.setdefault("user_collection_name", "zendesk_incremental_users")
        kwargs.setdefault("ticket_comment_collection_name", "zendesk_ticket_comments")
        kwargs.setdefault("ticket_matrix_collection_name", "zendesk_ticket_metric_events")
        kwargs.setdefault("group_collection_name", "zendesk_groups")
        kwargs.setdefault("ticket_score_collection_name", "zendesk_ticket_scores")
        kwargs.setdefault("ticket_notification_collection_name", "zendesk_email_notifications")
        kwargs.setdefault("status", None)
        kwargs.setdefault("on_page", None)  # called after each committed page: a run's heartbeat
        kwargs.setdefault("updated_at_from", None)
        kwargs.setdefault("updated_at_to", None)
        kwargs.setdefault("only_tags", False)
        kwargs.setdefault("only_follower", False)
        kwargs.setdefault("only_files", False)
        kwargs.setdefault("only_missing", False)
        kwargs.setdefault("only_missing_communications", False)
        # Inline images are downloaded by the separate --only-files pass, never during the load.
        kwargs.setdefault("save_files_from_url", False)
        kwargs.setdefault("url_upload_workers", 8)
        kwargs.setdefault("from_attachment", False)
        kwargs.setdefault("user_id_map", {})
        kwargs.setdefault("customer_map", {})
        kwargs.setdefault("_ticket_fields", {})
        kwargs.setdefault("group_id_map", {})
        kwargs.setdefault("user_name_map", {})
        kwargs.setdefault("agent_user_ids", set())
        # A source ticket id already used on the site by another ticket: "stop" before writing, or "skip" it.
        # None: the profile's tickets.on_collision.
        kwargs.setdefault("on_collision", None)
        # Assignee or follower id that is not in the users export: "unassigned" leaves it out, "administrator"
        # gives it to Administrator. None: the profile's users.unknown_assignee.
        kwargs.setdefault("unknown_assignee", None)
        # Load control: an id range, resuming from the last checkpoint, parallel workers over id ranges.
        kwargs.setdefault("id_from", None)
        kwargs.setdefault("id_to", None)
        kwargs.setdefault("restart", False)
        kwargs.setdefault("workers", 1)
        kwargs.setdefault("inline", False)  # run the ranges one after another in this process
        # None: drop them when loading with several workers, whose concurrent commits otherwise contend on
        # the secondary (notably full-text) indexes: 4 workers took 32 min for 100k tickets, 95 s without them.
        kwargs.setdefault("drop_indexes", None)
        kwargs.setdefault("skip_setup", False)  # a range job: the coordinating run did the setup
        kwargs.setdefault("skip_ticket_ids", [])
        kwargs.setdefault("post_load", True)
        # One File per attachment, on its comment; True adds a copy on the ticket (Desk's sidebar list).
        kwargs.setdefault("ticket_file_copies", False)
        if kwargs.get("id_from") is not None or kwargs.get("id_to") is not None:
            # Range jobs run side by side: each writes its own error file.
            kwargs.setdefault(
                "error_csv",
                CSVGenerator(
                    columns=self.ERROR_CSV_COLUMNS,
                    filename=f"migration_errors_hd_ticket_{kwargs.get('id_from')}_{kwargs.get('id_to')}",
                    delete_old_file=True,
                ),
            )
        self._hash_pool_size = 5000  # Pre-generate a pool of hashes to use for record names, to avoid expensive generation during migration
        super().__init__("HD Ticket", **kwargs)
        self.profile = active_profile()
        self.on_collision, self.unknown_assignee = self.resolve_policies(
            self.profile, self.on_collision, self.unknown_assignee
        )
        if self.updated_at_from:
            self.updated_at_from = get_datetime(self.updated_at_from)
        if self.updated_at_to:
            self.updated_at_to = get_datetime(self.updated_at_to)
        self.get_ticket_fields()  # Pre-fetch ticket fields for later use in adding tags
        self._prefetch_group_ids()
        self._prefetch_users()
        self._prefetch_customers()
        self._site_url = get_url()
        # Optional: the Azure storage app adds the File flag; helpdesk_extended the triage rows and the
        # extended ticket timestamps.
        self._file_has_azure_flag = "custom_uploaded_to_azure" in db.get_table_columns("File")
        self._extended = targets.extended()
        self._ticket_columns = set(db.get_table_columns(self.doctype))
        # The client's category drop-down sets the ticket type; every other mapped field is written to its
        # HD Ticket field. One the site lacks is an error, not a silent skip.
        self._category_field = self.profile.category_field
        self._field_targets = self.profile.ticket_field_targets
        missing = sorted({f for f in self._field_targets.values() if f not in self._ticket_columns})
        if missing:
            self._logger.error("HD Ticket has no field %s: those ticket fields are not written.", ", ".join(missing))
            self._field_targets = {i: f for i, f in self._field_targets.items() if f in self._ticket_columns}
        self._unknown_user_ids: dict[str, set] = defaultdict(set)
        self._site_agents: set[str] | None = None
        self._column_lists: dict[str, sql.Composable] = {}
        self._skip_ticket_ids: set[int] = {int(i) for i in self.skip_ticket_ids}
        self._resume_after = None
        self._page_last_id = None
        self.drop_indexes = self.resolve_drop_indexes(self.drop_indexes, self.workers, self.skip_setup)

    @staticmethod
    def resolve_policies(profile, on_collision, unknown_assignee) -> tuple[str, str]:
        """--on-collision and --unknown-assignee, else the profile's tickets.on_collision and users.unknown_assignee."""
        return on_collision or profile.on_collision, unknown_assignee or profile.unknown_assignee

    @staticmethod
    def resolve_drop_indexes(drop_indexes: bool | None, workers: int, skip_setup: bool) -> bool:
        """--drop-indexes / --keep-indexes as given; unset, drop them when several workers load at once."""
        if skip_setup:
            return False
        if drop_indexes is None:
            return workers > 1
        return drop_indexes

    def get_data(self, start: int | None = None, limit: int | None = None, ticket_ids: list | None = None):
        _start = start if start is not None else self.start
        _limit = limit if limit is not None else self.limit

        raw_tickets = self._fetch_tickets_postgres(_start, _limit, ticket_ids=ticket_ids)

        raw_tickets = list(raw_tickets)
        self._page_rows = len(raw_tickets)
        self._page_last_id = raw_tickets[-1].get("id") if raw_tickets else None
        for ticket in raw_tickets:
            if ticket.get("id") in self._skip_ticket_ids:
                continue
            via_channel = (ticket.get("via") or {}).get("channel", "")
            _ticket_created_at = local_datetime(ticket.get("created_at"))
            _ticket_updated_at = local_datetime(ticket.get("updated_at"))

            doc = {
                # --- direct mappings ---
                "name": ticket.get("id"),
                "subject": ticket.get("subject")[0:140] if ticket.get("subject") else "",
                "description": ticket.get("description"),
                "creation": _ticket_created_at,
                "opening_date": getdate(_ticket_created_at) if _ticket_created_at else None,
                "opening_time": get_time(_ticket_created_at) if _ticket_created_at else None,
                "modified": _ticket_updated_at,
                "resolution_by": local_datetime(ticket.get("due_at")),
                "ticket_type": self.profile.type_map.get(ticket.get("type") or ""),
                # --- value-mapped fields ---
                "status": self.profile.status_map.get(ticket.get("status", ""), ("Open", "Open"))[0],
                "status_category": self.profile.status_map.get(ticket.get("status", ""), ("Open", "Open"))[1],
                "priority": self.profile.priority_map.get(ticket.get("priority") or "", None),
                "via_customer_portal": 1 if via_channel in CUSTOMER_PORTAL_CHANNELS else 0,
                "agent_group": self.group_id_map.get(str(ticket.get("group_id")), None)
                if ticket.get("group_id")
                else None,
                "key": str(uuid.uuid4()),
                "assignee": self.get_agent_user(ticket.get("assignee_id"), "assignee"),
                "submitter": self.get_assignee_name(str(ticket.get("submitter_id")))
                if ticket.get("submitter_id")
                else None,
                "requester": self.get_assignee_name(str(ticket.get("requester_id")))
                if ticket.get("requester_id")
                else None,
            }
            for field in ticket.get("custom_fields") or []:
                field_id = str(field.get("id"))
                field_name = self._ticket_fields.get(field_id, {}).get("key", "")
                if field_name == "standard::ticket_summary":
                    doc["summary"] = field.get("value")
                if isinstance(field.get("value"), str) and field.get("value") and field_id == self._category_field:
                    doc["ticket_type"] = self.profile.ticket_type(field.get("value"))
                if field_id in self._field_targets:
                    value = custom_fields.ticket_value(self._ticket_fields.get(field_id), field.get("value"))
                    if value is not None:
                        doc[self._field_targets[field_id]] = value
                if field_name in targets.TRIAGE_SOURCE_FIELDS:
                    # Kept aside under _zd_triage and popped before insert: the ticket has no such fields.
                    triage = doc.setdefault("_zd_triage", {})
                    target = targets.TRIAGE_SOURCE_FIELDS[field_name]
                    value = field.get("value")
                    if target == targets.TRIAGE_FIELDS["language"]:
                        triage[target] = LANGUAGE_MAP.get(value, None)
                    elif target == targets.TRIAGE_FIELDS["confidence_sentiment"]:
                        triage[target] = SENTIMENT_CONFIDENCE_MAP.get(value, 0)
                    elif target == targets.TRIAGE_FIELDS["confidence_intent"]:
                        triage[target] = INTENT_CONFIDENCE_MAP.get(value, 0)
                    elif target == targets.TRIAGE_FIELDS["confidence_language"]:
                        triage[target] = LANGUAGE_CONFIDENCE_MAP.get(value, 0)
                    else:
                        triage[target] = value

            # Source values the batch needs; popped before insert.
            doc["_zd_satisfaction"] = (ticket.get("satisfaction_rating") or {}).get("score")
            doc["_zd_status"] = ticket.get("status")
            doc["_zd_tags"] = ticket.get("tags") or []
            doc["_zd_followers"] = ticket.get("follower_ids") or []
            yield doc

    def _fetch_tickets_postgres(self, start: int, limit: int | None, ticket_ids: list | None = None):
        from psycopg2.extras import RealDictCursor

        if ticket_ids is not None:
            ticket_ids_int = [int(i) for i in ticket_ids if str(i).isdigit()]
            query = sql.SQL("SELECT * FROM {} WHERE id = ANY(%s) ORDER BY id").format(
                sql.Identifier(self.collection_name)
            )
            with self.postgres_conn.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(query, [ticket_ids_int])
                return cursor.fetchall()

        conditions, params = self._ticket_filters()
        select = sql.SQL("SELECT * FROM {}").format(sql.Identifier(self.collection_name))
        return self._pg_page(
            "tickets", select, start, limit, conditions=conditions, params=params, cursor_factory=RealDictCursor
        )

    def _ticket_filters(self, apply_filters: bool = True, resume: bool = True) -> tuple[list, list]:
        """WHERE terms and values for --status, --updated-at-from/-to, the id range and the resume point."""
        conditions, params = [], []
        if not apply_filters:
            return conditions, params
        if self.id_from is not None:
            conditions.append(sql.SQL("id >= %s"))
            params.append(int(self.id_from))
        if self.id_to is not None:
            conditions.append(sql.SQL("id <= %s"))
            params.append(int(self.id_to))
        if resume and self._resume_after is not None:
            conditions.append(sql.SQL("id > %s"))
            params.append(int(self._resume_after))
        if self.status:
            conditions.append(sql.SQL("status = %s"))
            params.append(self.status)
        if self.updated_at_from:
            conditions.append(sql.SQL("updated_at >= %s"))
            params.append(self.updated_at_from)
        if self.updated_at_to:
            conditions.append(sql.SQL("updated_at < %s"))
            params.append(self.updated_at_to)
        return conditions, params

    def migrate_status(self):
        self._logger.info("Migrating HD Ticket Statuses...")
        for idx, standard in enumerate(ZENDESK_STATUS_ORDER, start=1):
            hd_status, hd_category = self.profile.status_map[standard]
            if db.exists("HD Ticket Status", hd_status):
                continue
            doc = {
                "doctype": "HD Ticket Status",
                "name": hd_status,
                "label_agent": hd_status,
                "category": hd_category,
                "enabled": 1,
                "order": idx,
                "modified_by": session.user,
                "owner": session.user,
                "docstatus": 0,
            }
            get_doc(doc).insert(ignore_permissions=True)

        if not self.dry_run:
            db.commit()  # nosemgrep

    def migrate_type(self):
        self._logger.info("Migrating HD Ticket Types...")
        for hd_type in sorted({t for t in self.profile.type_map.values() if t}):
            if db.exists("HD Ticket Type", hd_type):
                continue
            doc = {
                "doctype": "HD Ticket Type",
                "__newname": hd_type,
                "modified_by": session.user,
                "owner": session.user,
                "docstatus": 0,
            }
            get_doc(doc).insert(ignore_permissions=True)
        if not self.dry_run:
            db.commit()  # nosemgrep

    def handle_special_characters(self, text: str) -> str:
        """Handle special characters in the text to prevent issues during migration."""
        if not text:
            return text
        text = text.replace("\n", "<br>")
        return text

    def insert_ticket_page(self, data: list[dict], checkpoint: Checkpoint | None = None, rows_done: int = 0):
        """Build every row one page of tickets needs, insert each doctype once, and commit.

        The checkpoint for the page is written in the same transaction, so it never runs ahead of
        the data it describes.
        """
        names = [doc["name"] for doc in data]
        rows, url_attachments = self._process_ticket_batch(
            data,
            self.get_comments_for_tickets(names),
            self.get_matrix_for_tickets(names),
            self.get_scores_for_tickets(names),
            self.get_notifications_for_tickets(names),
        )
        self.ensure_tags({link["tag"] for link in rows.get("Tag Link", [])})
        self.ensure_ticket_types({row.get("ticket_type") for row in rows.get("HD Ticket", [])} - {None, ""})
        self.ensure_intents({row[targets.TRIAGE_FIELDS["intent"]] for row in rows.get(targets.TRIAGE, [])})
        for doctype in BATCH_DOCTYPES:
            if rows.get(doctype):
                self.bulk_insert(rows[doctype], doctype=doctype)
        if self.dry_run:
            return
        if checkpoint and self._page_last_id is not None:
            checkpoint.save(self._page_last_id, rows_done)
        db.commit()  # nosemgrep
        self.save_url_attachments(url_attachments)

    def advance_ticket_sequence(self):
        """Move what Frappe names new tickets from past the highest ticket id.

        Tickets are inserted under their Zendesk ids, which moves neither an id sequence nor a naming
        series; without this the next ticket created on the site would get a taken id. Stock Helpdesk
        names tickets by a naming series (".####"), a site may use an id sequence instead.
        """
        from frappe.database.sequence import get_next_val, set_next_val

        if self.dry_run:
            return
        highest = (
            db.sql(f"SELECT MAX(CAST(name AS UNSIGNED)) FROM `tab{self.doctype}`")[0][0] or 0  # nosemgrep
        )
        sequence = f"{frappe_scrub(self.doctype)}_id_seq"
        if db.sql(
            "SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s", sequence
        ):
            next_val = max(get_next_val(self.doctype), int(highest) + 1)
            set_next_val(self.doctype, next_val)
        else:
            autoname = frappe.get_meta(self.doctype).autoname or ""
            prefix, _, digits = autoname.rpartition(".")
            if not digits or set(digits) != {"#"} or prefix:
                self._logger.warning(
                    "%s is named by %r: make sure new tickets cannot take a migrated id.", self.doctype, autoname
                )
                return
            # The series with no prefix: its counter is the last number used.
            db.sql(  # nosemgrep
                """INSERT INTO `tabSeries` (name, current) VALUES ('', %(n)s)
                ON DUPLICATE KEY UPDATE current = GREATEST(current, %(n)s)""",
                {"n": int(highest)},
            )
            next_val = int(highest) + 1
        db.commit()  # nosemgrep
        self._logger.info("Next %s id set to %d.", self.doctype, next_val)

    def ensure_intents(self, keys: set[str]):
        """Create the intents this page's triage rows use that the site lacks, so no link dangles."""
        if not keys or self.dry_run:
            return
        from ..intent import intent_records, intent_title

        present = set(db.get_all(targets.INTENT, {"name": ["in", list(keys)]}, pluck="name"))
        new = sorted(keys - present)
        titles = [intent_title(k) for k in new]
        taken = (
            db.get_all(targets.INTENT, {targets.TITLE_FIELD: ["in", titles]}, pluck=targets.TITLE_FIELD) if new else []
        )
        missing = [{"doctype": targets.INTENT, **r} for r in intent_records(new, taken)]
        if missing:
            self.bulk_insert(missing, doctype=targets.INTENT)

    def ensure_tags(self, tags: set[str]):
        """Create the Tag records a page of tickets uses (Tag is named by the tag itself)."""
        if not tags or self.dry_run:
            return
        db.bulk_insert("Tag", fields=["name"], values=[[t] for t in sorted(tags)], ignore_duplicates=True)

    def ensure_ticket_types(self, types: set[str]):
        """Create the HD Ticket Types a page of tickets uses (named by the type), so no link dangles."""
        if not types or self.dry_run:
            return
        now = frappe.utils.now()
        db.bulk_insert(
            "HD Ticket Type",
            fields=["name", "creation", "modified", "owner", "modified_by"],
            values=[[t, now, now, session.user, session.user] for t in sorted(types)],
            ignore_duplicates=True,
        )

    # ------------------------------------------------------------------
    # Ticket id collisions
    # ------------------------------------------------------------------

    def find_collisions(self) -> list[int]:
        """Source ticket ids that the site already uses for a different ticket.

        A migrated ticket keeps Zendesk's created_at as its creation, to the microsecond, so a local
        ticket with a Zendesk id and another creation time is not that Zendesk ticket. Source ids are
        read in pages and looked up by primary key, whatever type the site's ticket names have.
        """
        collisions = []
        last = None
        while True:
            with self.postgres_conn.cursor() as cursor:
                cursor.execute(
                    sql.SQL(
                        "SELECT id, created_at FROM {} WHERE (%s IS NULL OR id > %s) ORDER BY id LIMIT 10000"
                    ).format(sql.Identifier(self.collection_name)),
                    [last, last],
                )
                page = cursor.fetchall()
            if not page:
                break
            last = page[-1][0]
            local = site_ticket_creations([tid for tid, _ in page])
            collisions.extend(tid for tid, created in page if tid in local and local[tid] != local_datetime(created))
        return collisions

    def check_collisions(self) -> bool:
        """Apply --on-collision before writing anything. Returns False when the run must stop."""
        collisions = self.find_collisions()
        if not collisions:
            return True
        message = (
            f"Ticket id collisions: {len(collisions)} Zendesk ticket id(s) are already used on this site "
            f"by other tickets: {collisions[:20]}"
        )
        if self.on_collision == "skip":
            self._logger.warning("%s. Skipping them (--on-collision skip).", message)
            self._skip_ticket_ids = set(collisions)
            return True
        self._logger.error(
            "%s. Nothing was migrated. Delete or renumber those tickets, migrate them with `ticket run-missing`, "
            "or rerun with --on-collision skip.",
            message,
        )
        return False

    def migrate(self):
        with self.postgres_conn.cursor() as cursor:
            unmapped = unmapped_values(cursor, self.collection_name, self.profile)
        if unmapped:
            self._logger.error("%s Nothing was migrated.", unmapped)
            return
        is_backfill = (
            self.only_tags
            or self.only_follower
            or self.only_files
            or self.only_missing
            or self.only_missing_communications
        )
        if not self.skip_setup:
            if not is_backfill and not self.check_collisions():
                return
            self.migrate_status()  # Ensure statuses are in place before migrating tickets
            self.migrate_type()  # Ensure types are in place before migrating tickets
            IntentMigration().run()  # Intents, sub-intents and sentiments before triage rows (helpdesk_extended)

        if is_backfill:
            if self.only_tags:
                self.add_tags()
            if self.only_follower:
                self.add_follower()
            if self.only_files:
                self.add_files_from_url()
            if self.only_missing:
                self.import_missing_tickets()
            if self.only_missing_communications:
                self.import_missing_communications()
            self.log_unknown_users()
            return

        if self.skip_setup:  # a range job: load its range, the coordinating run does the rest
            self.load_tickets()
            self.log_unknown_users()
            return

        with self.load_indexes():
            if self.workers > 1:
                self.run_parallel()
            else:
                self.load_tickets()
        self.finish_load()

    @contextmanager
    def load_indexes(self):
        """With --drop-indexes, run the load without secondary indexes and always restore them."""
        if not self.drop_indexes or self.dry_run:
            yield
            return
        guard = IndexGuard(self, LOAD_INDEX_DOCTYPES)
        guard.drop()
        try:
            yield
        finally:
            self._logger.info("Restoring the indexes dropped for the load...")
            guard.restore()

    def insert_page_with_retry(self, data: list[dict], checkpoint, rows_done: int):
        """Insert a page; on a deadlock or lock timeout roll it back and insert it again."""
        import random

        import frappe

        for attempt in range(1, PAGE_RETRIES + 1):
            try:
                self.insert_ticket_page(data, checkpoint, rows_done)
                return
            except (frappe.QueryDeadlockError, frappe.QueryTimeoutError) as e:
                db.rollback()
                if attempt == PAGE_RETRIES:
                    raise
                self._logger.warning(
                    "Page ending at ticket %s hit %s; retrying (%d of %d)",
                    self._page_last_id,
                    type(e).__name__,
                    attempt,
                    PAGE_RETRIES - 1,
                )
                time.sleep(attempt + random.random())

    def finish_load(self):
        if self.dry_run:
            return
        self.advance_ticket_sequence()
        self.log_unknown_users()
        if self.post_load:
            from .post_load import enqueue_post_load

            enqueue_post_load()

    def checkpoint_job(self) -> str:
        """Checkpoint key: the same command over the same tickets resumes the same job."""
        return (
            f"tickets|status={self.status or ''}|updated={self.updated_at_from or ''}..{self.updated_at_to or ''}"
            f"|ids={self.id_from if self.id_from is not None else ''}..{self.id_to if self.id_to is not None else ''}"
        )

    def count_tickets(self) -> int:
        conditions, params = self._ticket_filters(resume=False)
        query = sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(self.collection_name))
        if conditions:
            query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions)
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(query, params)
            return cursor.fetchone()[0]

    def load_tickets(self):
        """Load the selected tickets page by page, committing a checkpoint with each page.

        A run that stopped part way resumes after its last committed page; --restart starts over.
        """
        page_size = self.limit or 1000
        checkpoint = None if self.dry_run else Checkpoint(self.checkpoint_job())
        done = 0
        current_start = self.start
        state = checkpoint.load() if checkpoint else None
        if checkpoint and (self.restart or (state and state.finished)):
            checkpoint.reset()
            state = None
        if state and state.last_id is not None:
            self._resume_after = state.last_id
            done = state.rows_done
            current_start = 0
            self._logger.info("Resuming after ticket %s: %d tickets were already loaded.", state.last_id, done)

        total = self.count_tickets()
        self._logger.info("Loading tickets. Count %s", total)

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating tickets...", total=total, completed=done)
            while True:
                data = list(self.get_data(start=current_start, limit=page_size))
                if self._page_rows:
                    done += self._page_rows
                    self.insert_page_with_retry(data, checkpoint, done)
                    if self.on_page:
                        self.on_page()
                progress.update(task, completed=done)
                # Rows fetched, not kept: tickets skipped as collisions do not end the run early.
                if self._page_rows < page_size:
                    break
                current_start += page_size

        if checkpoint:
            checkpoint.finish()
            db.commit()  # nosemgrep

    # ------------------------------------------------------------------
    # Parallel load over id ranges
    # ------------------------------------------------------------------

    def split_ranges(self, parts: int) -> list[tuple[int, int]]:
        """Contiguous id ranges holding about the same number of selected tickets each."""
        conditions, params = self._ticket_filters(resume=False)
        where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions) if conditions else sql.SQL("")
        table = sql.Identifier(self.collection_name)
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT COUNT(*), MIN(id), MAX(id) FROM {}").format(table) + where, params)
            total, low, high = cursor.fetchone()
            if not total:
                return []
            cuts = []
            for i in range(1, parts):
                cursor.execute(
                    sql.SQL("SELECT id FROM {}").format(table) + where + sql.SQL(" ORDER BY id OFFSET %s LIMIT 1"),
                    [*params, total * i // parts],
                )
                cuts.append(cursor.fetchone()[0])
        return ranges_from_cuts(low, high, cuts)

    def range_kwargs(self, low: int, high: int) -> dict:
        names = (
            "collection_name ticket_fields_collection_name user_collection_name ticket_comment_collection_name "
            "ticket_matrix_collection_name group_collection_name ticket_score_collection_name "
            "ticket_notification_collection_name status updated_at_from updated_at_to limit restart "
            "save_files_from_url unknown_assignee ticket_file_copies"
        ).split()
        return {
            **{name: getattr(self, name) for name in names},
            "profile": self.profile.path,
            "id_from": low,
            "id_to": high,
            "skip_ticket_ids": sorted(self._skip_ticket_ids),
        }

    def run_parallel(self):
        """Load the tickets as one job per id range: background jobs, or one after another with --inline."""
        from .parallel import run_range

        ranges = self.split_ranges(self.workers)
        self._logger.info("Loading %d id ranges: %s", len(ranges), ranges)
        if self.inline:
            for low, high in ranges:
                run_range(**self.range_kwargs(low, high))
            return
        import frappe

        db.commit()  # nosemgrep
        job_ids = []
        for low, high in ranges:
            job_id = f"zendesk-helpdesk-migrator-tickets-{low}-{high}"
            frappe.enqueue(
                RANGE_JOB_METHOD, queue="long", timeout=48 * 3600, job_id=job_id, **self.range_kwargs(low, high)
            )
            job_ids.append(job_id)
        self.wait_for_ranges(ranges, job_ids)

    def wait_for_ranges(self, ranges, job_ids):
        """Report progress from the range checkpoints until every range job has ended."""
        from frappe.utils.background_jobs import get_job

        total = self.count_tickets()
        while True:
            time.sleep(POLL_SECONDS)
            db.commit()  # see the jobs' committed checkpoints
            states = {}
            for (low, high), job_id in zip(ranges, job_ids, strict=True):
                job = get_job(job_id)
                states[(low, high)] = job.get_status() if job else "gone"
            done = sum(c.rows_done for c in checkpoints("tickets|") if self._in_ranges(c.job, ranges))
            running = [r for r, s in states.items() if s in ("queued", "started", "deferred", "scheduled")]
            self._logger.info("Loaded %d of %d tickets; %d range job(s) running", done, total, len(running))
            if self.on_page:
                self.on_page()
            if not running:
                break
        failed = [f"{low}..{high}" for (low, high), s in states.items() if s == "failed"]
        if failed:
            self._logger.error(
                "Range job(s) %s failed; see the worker log. Run the same command again to resume them.", failed
            )

    @staticmethod
    def _in_ranges(job, ranges):
        return any(job.endswith(f"|ids={low}..{high}") for low, high in ranges)

    def _process_ticket_batch(
        self,
        data: list[dict],
        comment_map: dict,
        matrix_map: dict,
        rating_map: dict,
        notification_map: dict,
    ) -> tuple[dict[str, list[dict]], dict]:
        """Transform one page of tickets into every row it needs, keyed by doctype.

        Tags, followers, assignment, response and resolution times are all derived here, so each
        row is inserted once and never updated afterwards. Also returns the inline-image URLs to
        download per Communication.
        """
        rows: dict[str, list[dict]] = defaultdict(list)
        url_attachments: dict = {}

        for doc in data:
            ticket_name = doc["name"]
            customer = self.get_customer(doc.get("requester"))
            assigned_to = doc.pop("assignee", None)
            owner = doc.pop("submitter", None) or session.user
            requester = doc.pop("requester", None)
            tags = [t for t in dict.fromkeys(doc.pop("_zd_tags", None) or []) if t]
            followers = [
                u
                for u in dict.fromkeys(self.get_agent_user(f, "follower") for f in doc.pop("_zd_followers", None) or [])
                if u
            ]
            ticket_rating = rating_map.get(str(ticket_name), None)
            comments = comment_map.get(str(ticket_name), [])

            triage = doc.pop("_zd_triage", None) or {}
            satisfaction = doc.pop("_zd_satisfaction", None)
            zendesk_status = doc.pop("_zd_status", None)
            triage_doc = None
            if self._extended and triage.get(targets.TRIAGE_FIELDS["intent"]):
                fields = targets.TRIAGE_FIELDS
                triage_doc = {
                    "doctype": targets.TRIAGE,
                    "modified_by": session.user,
                    "owner": owner,
                    fields["ticket"]: ticket_name,
                    fields["status"]: "Completed",
                    "name": self.deterministic_name("triage", ticket_name),
                    "docstatus": 0,
                    "creation": doc.get("creation"),
                    "modified": doc.get("modified"),
                    **triage,
                }
                # Zendesk sentiment keys ("sentiment__neutral") -> sentiment record names ("Neutral")
                if triage_doc.get(fields["sentiment"]) in SENTIMENT_MAP:
                    triage_doc[fields["sentiment"]] = SENTIMENT_MAP[triage_doc[fields["sentiment"]]][0]

            frappe_doc = {
                "doctype": self.doctype,
                "modified_by": session.user,
                "owner": owner,
                "docstatus": 0,
                **doc,
                "description": doc.get("description", ""),
                "subject": doc.get("subject", ""),
                "customer": customer,
                "contact": requester if customer else None,
                "raised_by": requester,
                "_assign": json.dumps([assigned_to]) if assigned_to else None,
                "_user_tags": ",".join(tags) if tags else None,
                "_liked_by": json.dumps(followers) if followers else None,
                "last_customer_response": self.last_customer_response(comments),
            }

            if ticket_rating:
                rating = RATING_MAP.get(ticket_rating.get("score"), None)
                if rating is not None:
                    frappe_doc["feedback_rating"] = rating
                    frappe_doc["feedback_extra"] = (
                        f"{ticket_rating.get('reason', '')}: {ticket_rating.get('comment', '')}"
                    )

            self.apply_metric_fields(frappe_doc, matrix_map.get(str(ticket_name), []))
            if self._extended:
                self.apply_extended_timestamps(
                    frappe_doc, matrix_map.get(str(ticket_name), []), zendesk_status, satisfaction, ticket_rating
                )

            comment_rows, urls = self.build_communications(
                comments,
                ticket_name,
                frappe_doc["subject"],
                requester,
                notification_map.get(str(ticket_name), []),
            )
            for doctype, docs in comment_rows.items():
                rows[doctype].extend(docs)
            url_attachments.update(urls)

            rows[self.doctype].append(frappe_doc)
            if triage_doc:
                rows[targets.TRIAGE].append(triage_doc)
            title = (frappe_doc["subject"] or "")[:140]
            for tag in tags:
                rows["Tag Link"].append(
                    {
                        "doctype": "Tag Link",
                        "name": self.deterministic_name("tag", ticket_name, tag),
                        "document_type": self.doctype,
                        "document_name": str(ticket_name),
                        "title": title,
                        "tag": tag,
                        "creation": frappe_doc.get("creation"),
                        "modified": frappe_doc.get("creation"),
                        "owner": session.user,
                        "modified_by": session.user,
                    }
                )
            for user in followers:
                rows["Document Follow"].append(
                    {
                        "doctype": "Document Follow",
                        "name": self.deterministic_name("follow", ticket_name, user),
                        "ref_doctype": self.doctype,
                        "ref_docname": str(ticket_name),
                        "user": user,
                    }
                )
            todo = self.get_assignee_doc(assigned_to, ticket_name, frappe_doc)
            if todo:
                rows["ToDo"].append(todo)

        return rows, url_attachments

    def apply_metric_fields(self, frappe_doc: dict, events: list[dict]):
        """Set response and resolution fields from Zendesk metric events (ordered by time).

        Only fulfil events mark the moment an agent replied or the ticket was solved; activate events
        only start the clock. As in Helpdesk, resolution fields exist only while the ticket is
        resolved, and resolution_time is the seconds from opening to resolution.
        """
        replies = [
            local_datetime(e.get("time"))
            for e in events
            if e.get("metric") == "reply_time" and e.get("type") == "fulfill" and e.get("time")
        ]
        resolutions = [
            local_datetime(e.get("time"))
            for e in events
            if e.get("metric") == "resolution_time" and e.get("type") == "fulfill" and e.get("time")
        ]
        frappe_doc["first_responded_on"] = replies[0] if replies else None
        frappe_doc["last_agent_response"] = replies[-1] if replies else None
        if frappe_doc.get("status_category") == "Resolved" and resolutions:
            created = frappe_doc.get("creation")
            frappe_doc["resolution_date"] = resolutions[-1]
            frappe_doc["resolution_time"] = max((resolutions[-1] - created).total_seconds(), 0) if created else None

    @staticmethod
    def apply_extended_timestamps(frappe_doc: dict, events: list[dict], status, satisfaction, rating):
        """helpdesk_extended's ticket timestamps, from the same page of metric events.

        Status-change audits are not in the export, so the last status change is the ticket's last
        update. The ticket was solved when a resolution was fulfilled (the latest one counts); a
        closed ticket never solved was closed directly, at its last update. Satisfaction was offered
        when Zendesk lists a rating or an offer for it.
        """
        solved = [
            local_datetime(e.get("time"))
            for e in events
            if e.get("metric") == "resolution_time" and e.get("type") == "fulfill" and e.get("time")
        ]
        frappe_doc[targets.STATUS_CHANGED_ON] = frappe_doc.get("modified")
        frappe_doc[targets.SOLVED_ON] = solved[-1] if solved else None
        frappe_doc[targets.DIRECT_CLOSED_ON] = frappe_doc.get("modified") if status == "closed" and not solved else None
        frappe_doc[targets.SATISFACTION_OFFERED] = int(bool(rating) or satisfaction in ("offered", "good", "bad"))

    def last_customer_response(self, comments: list[dict]):
        """Time of the last public comment not written by an agent."""
        times = [
            c.get("created_at")
            for c in comments
            if c.get("public") and c.get("created_at") and str(c.get("author_id")) not in self.agent_user_ids
        ]
        return local_datetime(max(times)) if times else None

    def _get_remote_ticket_ids(self) -> set[str]:
        """Return all ticket IDs from the remote DB as strings."""
        ids: set[str] = set()
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id FROM {}").format(sql.Identifier(self.collection_name)))
            for (row_id,) in cursor.fetchall():
                ids.add(str(row_id))
        return ids

    def _get_local_ticket_ids(self) -> set[str]:
        """Return all HD Ticket names from the local Frappe DB as strings."""
        rows = db.sql("SELECT name FROM `tabHD Ticket`", as_dict=False)  # nosemgrep
        return {str(r[0]) for r in rows}

    def verify_missing_tickets(self) -> list[str]:
        """Return sorted ids of source tickets that are not on the site, and log id collisions.

        A collision (the id is used on the site by a different ticket) is not "present": it is
        reported as an error and not imported, since the id is taken.
        """
        self._logger.info("Fetching remote ticket IDs...")
        remote_ids = self._get_remote_ticket_ids()
        self._logger.info("Found %d tickets in remote DB.", len(remote_ids))

        self._logger.info("Fetching local ticket IDs...")
        local_ids = self._get_local_ticket_ids()
        self._logger.info("Found %d tickets in local helpdesk.", len(local_ids))

        collisions = self.find_collisions()
        taken = {str(c) for c in collisions}
        missing = sorted(remote_ids - local_ids - taken, key=lambda x: int(x) if x.isdigit() else x)
        self._logger.info("Found %d missing tickets.", len(missing))

        if collisions:
            self._logger.error(
                "Ticket id collisions: %d Zendesk ticket id(s) are already used on this site by other tickets: %s. "
                "They cannot be imported under their own id; use `ticket run-missing` for them.",
                len(collisions),
                collisions[:20],
            )
        return missing

    def import_missing_tickets(self):
        """Find tickets present in the remote DB but absent from helpdesk and import them."""
        missing_ids = self.verify_missing_tickets()
        if not missing_ids:
            self._logger.info("No missing tickets found. Nothing to import.")
            return

        self._logger.info("Importing %d missing tickets...", len(missing_ids))

        page_size = self.limit or 1000

        with Progress() as progress:
            task = progress.add_task("[cyan]Importing missing tickets...", total=len(missing_ids))

            for i in range(0, len(missing_ids), page_size):
                batch_ids = missing_ids[i : i + page_size]
                data = list(self.get_data(ticket_ids=batch_ids))
                if data:
                    self.insert_ticket_page(data)
                progress.update(task, advance=len(batch_ids))

        self.advance_ticket_sequence()
        self._logger.info("Completed import of missing tickets.")

    def import_missing_communications(self):
        """Import communications/comments missing from already-migrated tickets.

        Respects status, updated_at_from, and updated_at_to filters when selecting
        which tickets to inspect.
        """
        page_size = self.limit or 1000
        current_start = self.start

        with self.postgres_conn.cursor() as _cur:
            count_conditions = []
            count_params = []
            if self.status:
                count_conditions.append(sql.SQL("status = %s"))
                count_params.append(self.status)
            if self.updated_at_from:
                count_conditions.append(sql.SQL("updated_at >= %s"))
                count_params.append(self.updated_at_from)
            if self.updated_at_to:
                count_conditions.append(sql.SQL("updated_at < %s"))
                count_params.append(self.updated_at_to)
            count_query = sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(self.collection_name))
            if count_conditions:
                count_query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(count_conditions)
            _cur.execute(count_query, count_params)
            total = _cur.fetchone()[0]

        self._logger.info("Scanning %d tickets for missing communications...", total)

        missing_communication_count = 0
        with Progress() as progress:
            task = progress.add_task("[cyan]Importing missing communications...", total=total)

            while True:
                data = list(self.get_data(start=current_start, limit=page_size))
                if not data:
                    break

                ticket_names = [str(doc["name"]) for doc in data]

                # Only inspect tickets that already exist locally
                placeholders = ",".join(["%s"] * len(ticket_names))
                existing_tickets = {
                    str(r[0])
                    for r in db.sql(  # nosemgrep
                        f"SELECT name FROM `tab{self.doctype}` WHERE name IN ({placeholders})",
                        ticket_names,
                    )
                }

                if existing_tickets:
                    comment_map = self.get_comments_for_tickets(list(existing_tickets))
                    notification_map = self.get_notifications_for_tickets(list(existing_tickets))

                    # Collect every remote comment ID across this page in one pass
                    all_comment_ids = [
                        str(c.get("id"))
                        for ticket_name in existing_tickets
                        for c in comment_map.get(ticket_name, [])
                        if c.get("id")
                    ]

                    if all_comment_ids:
                        id_placeholders = ",".join(["%s"] * len(all_comment_ids))
                        existing_ids = {
                            str(r[0])
                            for r in db.sql(  # nosemgrep
                                f"SELECT name FROM `tabHD Ticket Comment` WHERE name IN ({id_placeholders})",
                                all_comment_ids,
                            )
                        } | {
                            str(r[0])
                            for r in db.sql(  # nosemgrep
                                f"SELECT name FROM `tabCommunication` WHERE name IN ({id_placeholders})",
                                all_comment_ids,
                            )
                        }

                        for doc in data:
                            ticket_name = str(doc["name"])
                            if ticket_name not in existing_tickets:
                                continue
                            missing_comments = [
                                c for c in comment_map.get(ticket_name, []) if str(c.get("id")) not in existing_ids
                            ]
                            if not missing_comments:
                                continue
                            missing_communication_count += len(missing_comments)
                            self.add_communication(
                                missing_comments,
                                ticket_name,
                                doc.get("subject", ""),
                                doc.get("requester"),
                                notification_map.get(ticket_name, []),
                            )

                if not self.dry_run:
                    db.commit()  # nosemgrep

                progress.update(task, advance=len(data))

                if len(data) < page_size:
                    break

                current_start += page_size

        print(f"Missing communications found and imported: {missing_communication_count}")
        self._logger.info("Completed import of missing communications.")

    def get_assignee_doc(self, user: str | None, ticket, frappe_doc: dict):
        """The ToDo that makes *user* the ticket's assignee in Helpdesk. It stays open on a resolved ticket,
        as Helpdesk leaves it: a closed ToDo takes the user out of `_assign` the next time Frappe rebuilds it."""
        if not user:
            return None
        return {
            "name": self.deterministic_name("todo", ticket, user),
            "doctype": "ToDo",
            "allocated_to": user,
            "assigned_by": session.user,
            "reference_type": self.doctype,
            "reference_name": str(ticket),
            "description": f"Assignment for ticket {ticket}",
            "status": "Open",
            "priority": "Medium",
            "creation": frappe_doc.get("creation"),
            "modified": frappe_doc.get("modified"),
            "owner": session.user,
            "modified_by": session.user,
        }

    def _apply_tags_page(self, ticket_tag_map: dict[str, list[str]], ticket_title_map: dict[str, str]):
        """
        Apply tags to a batch of tickets in bulk.

        Replaces the per-tag, per-ticket add_tag() loop with four batched queries:
          1. Ensure all unique Tag records exist (one bulk-insert).
          2. Fetch current _user_tags for all tickets (one SELECT).
          3. Fetch existing Tag Link records for all tickets (one SELECT).
          4. Insert only missing Tag Link records (one bulk-insert).
          5. Update _user_tags per ticket (one SET VALUE per ticket, not per tag).
        """
        import frappe as _frappe
        from frappe.utils import unique

        if not ticket_tag_map:
            return

        # 1. Ensure all unique Tag records exist
        all_tags = {tag for tags in ticket_tag_map.values() for tag in tags if tag}
        if all_tags:
            placeholders = ",".join(["%s"] * len(all_tags))
            existing_tag_names = {
                r[0]
                for r in db.sql(  # nosemgrep
                    f"SELECT name FROM `tabTag` WHERE name IN ({placeholders})", list(all_tags)
                )
            }
            new_tags = all_tags - existing_tag_names
            if new_tags:
                _frappe.db.bulk_insert("Tag", fields=["name"], values=[[t] for t in new_tags], ignore_duplicates=True)

        # 2. Fetch current _user_tags (doubles as existence check — tickets missing from the
        #    result do not exist in the DB and are silently skipped)
        ticket_names = list(ticket_tag_map.keys())
        placeholders = ",".join(["%s"] * len(ticket_names))
        current_tags_map: dict[str, set[str]] = {
            str(row[0]): {t.strip() for t in (row[1] or "").split(",") if t.strip()}
            for row in db.sql(  # nosemgrep
                f"SELECT name, _user_tags FROM `tab{self.doctype}` WHERE name IN ({placeholders})",
                ticket_names,
            )
        }
        ticket_tag_map = {k: v for k, v in ticket_tag_map.items() if k in current_tags_map}
        if not ticket_tag_map:
            return

        # 3. Fetch existing Tag Links for all tickets in one query
        existing_links_rows = _frappe.get_all(
            "Tag Link",
            filters={"document_type": self.doctype, "document_name": ["in", list(ticket_tag_map.keys())]},
            fields=["document_name", "tag"],
        )
        existing_tag_links: dict[str, set[str]] = {}
        for row in existing_links_rows:
            existing_tag_links.setdefault(str(row.document_name), set()).add(row.tag)

        # 4. Compute merged tag strings and new Tag Link records
        tag_link_batch: list[dict] = []
        for ticket_name, new_tags in ticket_tag_map.items():
            current = current_tags_map.get(ticket_name, set())
            merged = current | {t for t in new_tags if t}
            merged_str = ",".join(unique(t for t in sorted(merged) if t))

            db.set_value(self.doctype, ticket_name, "_user_tags", merged_str, update_modified=False)

            existing = existing_tag_links.get(ticket_name, set())
            title = (ticket_title_map.get(ticket_name) or "")[:140]
            for tag in merged - existing:
                tag_link_batch.append(
                    {
                        "doctype": "Tag Link",
                        "name": self.deterministic_name("tag", ticket_name, tag),
                        "document_type": self.doctype,
                        "document_name": ticket_name,
                        "title": title,
                        "tag": tag,
                    }
                )

        # 5. Bulk-insert new Tag Links
        if tag_link_batch:
            self.bulk_insert(tag_link_batch, doctype="Tag Link")

    def add_tags(self, apply_filters: bool = False):
        self._add_tags_postgres(apply_filters=apply_filters)

    def _add_tags_postgres(self, apply_filters: bool = False):
        import json as _json

        page_size = self.limit or 1000
        current_start = self.start if apply_filters else 0

        conditions = []
        params = []
        if apply_filters:
            if self.status:
                conditions.append(sql.SQL("status = %s"))
                params.append(self.status)
            if self.updated_at_from:
                conditions.append(sql.SQL("updated_at >= %s"))
                params.append(self.updated_at_from)
            if self.updated_at_to:
                conditions.append(sql.SQL("updated_at < %s"))
                params.append(self.updated_at_to)

        count_query = sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(self.collection_name))
        if conditions:
            count_query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions)
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(count_query, params)
            total = cursor.fetchone()[0]

        with Progress() as progress:
            task = progress.add_task("[cyan]Adding tags to tickets...", total=total)

            while True:
                select_query = sql.SQL("SELECT id, tags, subject FROM {}").format(sql.Identifier(self.collection_name))
                page = self._pg_page(
                    "tags", select_query, current_start, page_size, conditions=conditions, params=params
                )

                if not page:
                    break

                ticket_tag_map: dict[str, list[str]] = {}
                ticket_title_map: dict[str, str] = {}
                for ticket_id, tags, subject in page:
                    if isinstance(tags, str):
                        tags = _json.loads(tags)
                    tags = [t for t in (tags or []) if t]
                    if tags:
                        ticket_name = str(ticket_id)
                        ticket_tag_map[ticket_name] = tags
                        ticket_title_map[ticket_name] = (subject or "")[:140]

                if not self.dry_run:
                    self._apply_tags_page(ticket_tag_map, ticket_title_map)
                    db.commit()  # nosemgrep

                progress.update(task, advance=len(page))

                if len(page) < page_size:
                    break

                current_start += page_size

        self._logger.info("Completed adding tags to tickets.")

    def add_follower(self, apply_filters: bool = False):
        self._add_follower_postgres(apply_filters=apply_filters)

    def _add_follower_postgres(self, apply_filters: bool = False):
        import json as _json

        page_size = self.limit or 1000
        current_start = self.start if apply_filters else 0

        conditions = []
        params = []
        if apply_filters:
            if self.status:
                conditions.append(sql.SQL("status = %s"))
                params.append(self.status)
            if self.updated_at_from:
                conditions.append(sql.SQL("updated_at >= %s"))
                params.append(self.updated_at_from)
            if self.updated_at_to:
                conditions.append(sql.SQL("updated_at < %s"))
                params.append(self.updated_at_to)

        count_query = sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(self.collection_name))
        if conditions:
            count_query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions)
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(count_query, params)
            total = cursor.fetchone()[0]

        with Progress() as progress:
            task = progress.add_task("[cyan]Adding followers to tickets...", total=total)

            while True:
                select_query = sql.SQL("SELECT id, follower_ids FROM {}").format(sql.Identifier(self.collection_name))
                page = self._pg_page(
                    "followers", select_query, current_start, page_size, conditions=conditions, params=params
                )

                if not page:
                    break

                for ticket_id, follower_ids in page:
                    ticket_name = str(ticket_id)
                    if isinstance(follower_ids, str):
                        follower_ids = _json.loads(follower_ids)
                    if (follower_ids or []) and db.exists(self.doctype, ticket_name):
                        for follower_id in follower_ids:
                            user = self.get_agent_user(follower_id, "follower")
                            if user:
                                self._toggle_like(self.doctype, ticket_name, user)
                    progress.update(task, advance=1)

                if not self.dry_run:
                    db.commit()  # nosemgrep
                if len(page) < page_size:
                    break

                current_start += page_size

        self._logger.info("Completed adding followers to tickets.")

    def get_ticket_fields(self):
        """Get ticket fields for adding tags in a later step."""
        self._get_ticket_fields_postgres()

    def _get_ticket_fields_postgres(self):
        with self.postgres_conn.cursor() as cursor:
            self._ticket_fields = custom_fields.definitions(cursor, self.ticket_fields_collection_name)

    def _prefetch_group_ids(self):
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id, name FROM {}").format(sql.Identifier(self.group_collection_name)))
            self.group_id_map = {str(row[0]): sanitize_group_name(row[1]) for row in cursor.fetchall()}

    def get_assignee_name(self, assignee_id: str | None) -> str:
        """Email of a requester, submitter or comment author; ids missing from the export become the
        profile's users.unknown_author (Administrator by default)."""
        if not assignee_id:
            return None
        return self.user_id_map.get(assignee_id, self.profile.unknown_author)

    def get_agent_user(self, user_id, role: str) -> str | None:
        """Email of an assignee or follower.

        Ids missing from the users export (deleted users) follow --unknown-assignee: left out
        ("unassigned") or given to Administrator. Either way they are counted and reported.
        """
        if not user_id:
            return None
        key = str(user_id)
        if key in self.user_id_map:
            return self.user_id_map[key]
        self._unknown_user_ids[role].add(key)
        return "Administrator" if self.unknown_assignee == "administrator" else None

    def log_unknown_users(self):
        for role, ids in sorted(self._unknown_user_ids.items()):
            self._logger.warning(
                "%d %s id(s) are not in the users export; %s (--unknown-assignee %s): %s",
                len(ids),
                role,
                "given to Administrator" if self.unknown_assignee == "administrator" else "left out",
                self.unknown_assignee,
                sorted(ids)[:20],
            )

    def _prefetch_users(self):
        """Prefetch user emails, names and which ids are agents, to avoid lookups per ticket."""
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            # Latest version last, so it wins when Airbyte holds several rows for one user.
            cursor.execute(
                sql.SQL("SELECT id, email, name, role FROM {} ORDER BY id, updated_at NULLS FIRST").format(
                    sql.Identifier(self.user_collection_name)
                )
            )
            rows = cursor.fetchall()
        self.user_id_map = {str(r[0]): r[1] if valid_email(r[1]) else None for r in rows}
        self.user_name_map = {str(r[0]): r[2] for r in rows}
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.constant import AGENT_KINDS

        roles = self.profile.role_map
        self.agent_user_ids = {str(r[0]) for r in rows if roles.get(r[3]) in AGENT_KINDS}

    def _prefetch_customers(self):
        """Each migrated end user has a Contact named by their email, a member of their HD Customer."""
        self.customer_map = dict(
            db.sql(  # nosemgrep
                """SELECT contact_name, parent FROM `tabHD Customer Member` WHERE parenttype = 'HD Customer'"""
            )
        )

    def get_customer(self, name: str):
        return self.customer_map.get(name, None)

    def _toggle_like(self, doctype, name, user):
        liked_by = db.get_value(doctype, name, "_liked_by")

        if liked_by:
            liked_by = json.loads(liked_by)
        else:
            liked_by = []

        if user not in liked_by:
            liked_by.append(user)
            doc = {
                "doctype": "Document Follow",
                "ref_doctype": doctype,
                "ref_docname": name,
                "user": user,
                "name": self.deterministic_name("follow", name, user),
            }

            self.bulk_insert([doc], doctype="Document Follow")

        db.set_value(doctype, name, "_liked_by", json.dumps(liked_by), update_modified=False)

    def add_communication(
        self, comments: list[dict], ticket_name: str, subject: str, raised_by: str, notifications: list[dict]
    ):
        """Insert one ticket's comments and their attachment Files, then commit."""
        rows, url_attachments = self.build_communications(comments, ticket_name, subject, raised_by, notifications)
        for doctype in ("Communication", "HD Ticket Comment", "File"):
            if rows.get(doctype):
                self.bulk_insert(rows[doctype], doctype=doctype)
        if self.dry_run:
            return
        db.commit()  # nosemgrep
        self.save_url_attachments(url_attachments)

    def build_communications(
        self, comments: list[dict], ticket_name, subject: str, raised_by: str, notifications: list[dict]
    ) -> tuple[dict[str, list[dict]], dict]:
        """Communications (public), HD Ticket Comments (internal) and attachment Files for one ticket.

        Returns the rows keyed by doctype, and the inline-image URLs found per Communication.
        """
        rows: dict[str, list[dict]] = defaultdict(list)
        url_attachments = {}
        in_reply_to = None
        notification_by_comment = {}
        for n in notifications:
            notification_by_comment.setdefault(str(n.get("comment_id")), n)
        comments = sorted(comments, key=lambda x: x.get("created_at", ""))
        for comment in comments:
            is_comment = comment.get("public", True)
            author_id = str(comment.get("author_id"))
            via = comment.get("via") or {}
            author = self.get_assignee_name(author_id)
            is_agent = self.is_agent(author)
            created_at = local_datetime(comment.get("created_at"))
            docname = str(comment.get("id"))
            if not is_comment:
                doctype = "HD Ticket Comment"
                rows[doctype].append(
                    {
                        "name": docname,
                        "doctype": doctype,
                        "modified_by": author,
                        "owner": author,
                        "content": comment.get("html_body", ""),
                        "creation": created_at,
                        "modified": created_at,
                        "commented_by": author,
                        "reference_ticket": ticket_name,
                    }
                )
            else:
                doctype = "Communication"
                notification = notification_by_comment.get(docname)
                via_info = via.get("source", {})
                to = via_info.get("to", {})
                _from = via_info.get("from", {})
                recipients = to.get("address", None)
                # Authors without an email (phone-only users) get a placeholder that cannot receive mail.
                sender = _from.get("address") or author or f"zendesk-user-{author_id}@invalid"

                ccs = []
                cc_list = to.get("email_ccs", [])
                if cc_list:
                    for cc in cc_list:
                        ccs.append(self.get_assignee_name(str(cc)))
                rows[doctype].append(
                    {
                        "name": docname,
                        "communication_type": "Communication",
                        "content": comment.get("html_body", ""),
                        "doctype": doctype,
                        "communication_medium": "Email",
                        "sender": sender,
                        "cc": ", ".join([c for c in ccs if c]) if ccs else None,
                        "communication_date": created_at,
                        "creation": created_at,
                        "sender_full_name": _from.get("name") or self.user_name_map.get(author_id) or "",
                        "modified": created_at,
                        "owner": author,
                        "in_reply_to": in_reply_to,
                        "reference_owner": author,
                        "recipients": recipients,
                        "read_by_recipient": 1,
                        "subject": subject if is_agent else f"Re: {subject}",
                        "reference_doctype": self.doctype,
                        "reference_name": ticket_name,
                        "sent_or_received": "Sent" if is_agent else "Received",
                        "status": "Linked",
                        "message_id": notification.get("message_id") if notification else None,
                    }
                )
                url_attachments[docname] = (ticket_name, self.extract_url_img_tag(comment.get("html_body", "")))
                in_reply_to = docname

            # Files placed by the team are linked here; otherwise the attachments step copies each one in.
            if self.profile.get("attachments", "file_url"):
                for attachment in comment.get("attachments") or []:
                    rows["File"].extend(self.attachment_files(attachment, doctype, docname, ticket_name))

        return rows, url_attachments

    def attachment_files(self, attachment: dict, doctype: str, docname: str, ticket_name) -> list[dict]:
        """File rows for one Zendesk attachment: one on its comment's document, plus one on its ticket
        with ticket_file_copies (Helpdesk's agent UI reads only the comment's files).

        Named by the attachment id, so a re-run finds the same names instead of adding copies.
        """
        key = attachment.get("id")
        file_name = self.profile.attachment_file_names.get(key) or attachment.get("file_name") or str(key)
        # Relative (the profile's attachments.file_url), so the File rows keep working if the site's host
        # name changes.
        file_url = self.profile.attachment_url(key, file_name)
        base = {
            "doctype": "File",
            "file_name": file_name,
            "file_url": file_url,
            "file_type": mimetypes.guess_type(file_name)[0],
            "is_private": 1,
            "file_size": attachment.get("size") or 0,
        }
        if self._file_has_azure_flag:
            base["custom_uploaded_to_azure"] = 1
        files = [
            {
                **base,
                "attached_to_doctype": doctype,
                "attached_to_name": docname,
                "name": self.deterministic_name("file", key, doctype),
            }
        ]
        if self.ticket_file_copies:
            files.append(
                {
                    **base,
                    "attached_to_doctype": self.doctype,
                    "attached_to_name": str(ticket_name),
                    "name": self.deterministic_name("file", key, self.doctype),
                }
            )
        return files

    def save_url_attachments(self, url_attachments: dict):
        """Download inline images from Zendesk for each Communication (only with save_files_from_url)."""
        if not self.save_files_from_url:
            return
        for docname, (ticket_name, urls) in url_attachments.items():
            for url in urls:
                try:
                    download_url = self.profile.attachment_download_url(url)
                    if not download_url:
                        continue
                    self.upload_attachment_from_url(
                        url=download_url,
                        attached_to_doctype="Communication",
                        attached_to_name=docname,
                        ticket_name=ticket_name,
                    )
                except Exception as e:
                    self._logger.warning(f"Failed to upload attachment from URL {url} for Communication {docname}: {e}")
        db.commit()  # nosemgrep

    def add_files_from_url(self):
        """Bulk-insert attachment File records or re-upload URL-embedded images for already-migrated Communications.

        Controlled by the ``from_attachment`` flag:
        - ``from_attachment=True``: reads the ``attachments`` field on each comment and bulk-inserts
          File records pointing to Azure Blob Storage (mirrors the attachment path in add_communication).
        - ``from_attachment=False`` (default): downloads inline images referenced in ``html_body``
          via ``<img>`` tags and saves them with frappe's file manager.
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        if self.dry_run:
            self._logger.info("Dry run: skipping file migration.")
            return

        if not self.from_attachment and not self.save_files_from_url:
            self._logger.info("Skipping URL attachment migration: save_files_from_url is disabled.")
            return

        page_size = self.limit or 1000
        current_start = self.start

        with self.postgres_conn.cursor() as _cur:
            count_conditions = []
            count_params = []
            if self.status:
                count_conditions.append(sql.SQL("status = %s"))
                count_params.append(self.status)
            if self.updated_at_from:
                count_conditions.append(sql.SQL("updated_at >= %s"))
                count_params.append(self.updated_at_from)
            if self.updated_at_to:
                count_conditions.append(sql.SQL("updated_at < %s"))
                count_params.append(self.updated_at_to)
            count_query = sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(self.collection_name))
            if count_conditions:
                count_query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(count_conditions)
            _cur.execute(count_query, count_params)
            total = _cur.fetchone()[0]

        self._logger.info("Starting URL attachment migration for existing Communications...")

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating files from URL...", total=total)

            while True:
                data = list(self.get_data(start=current_start, limit=page_size))
                if not data:
                    break

                comment_map = self.get_comments_for_tickets([doc["name"] for doc in data])

                if self.from_attachment and not self.profile.get("attachments", "file_url"):
                    self._logger.error("--from-attachment links to attachments.file_url, which is not set.")
                    return
                if self.from_attachment:
                    # --- Attachment-column mode ---
                    # Build File records from the attachments field and bulk-insert them,
                    # mirroring the attachment path in add_communication.
                    attachment_batch = []
                    for doc in data:
                        ticket_name = str(doc["name"])
                        comments = sorted(comment_map.get(ticket_name, []), key=lambda x: x.get("created_at", ""))
                        for comment in comments:
                            is_public = comment.get("public", True)
                            doctype = "Communication" if is_public else "HD Ticket Comment"
                            docname = str(comment.get("id"))
                            for attachment in comment.get("attachments") or []:
                                attachment_batch.extend(
                                    self.attachment_files(attachment, doctype, docname, ticket_name)
                                )
                    self._logger.info("Prepared %d attachment Files for bulk insertion.", len(attachment_batch))
                    if attachment_batch:
                        self.bulk_insert(attachment_batch, doctype="File")
                else:
                    # --- URL mode ---
                    # Collect all download work items for this page: (url, docname, ticket_name)
                    work_items: list[tuple[str, str, str]] = []
                    for doc in data:
                        ticket_name = str(doc["name"])
                        comments = sorted(comment_map.get(ticket_name, []), key=lambda x: x.get("created_at", ""))
                        for comment in comments:
                            if not comment.get("public", True):
                                continue
                            docname = str(comment.get("id"))
                            for url in self.extract_url_img_tag(comment.get("html_body", "")):
                                # The account's attachment hosts (profile zendesk.hosts); downloads go to the first.
                                download_url = self.profile.attachment_download_url(url)
                                if download_url:
                                    work_items.append((download_url, docname, ticket_name))

                    # Phase 1: download files in parallel (pure HTTP I/O, no DB)
                    downloaded: list[tuple[str, bytes, str, str]] = []  # (file_name, content, docname, ticket_name)
                    if work_items:
                        with ThreadPoolExecutor(max_workers=self.url_upload_workers) as executor:
                            future_to_item = {
                                executor.submit(self._download_attachment, url): (url, docname, ticket_name)
                                for url, docname, ticket_name in work_items
                            }
                            for future in as_completed(future_to_item):
                                url, docname, ticket_name = future_to_item[future]
                                try:
                                    result = future.result()
                                    if result:
                                        file_name, file_content = result
                                        downloaded.append((file_name, file_content, docname, ticket_name))
                                except Exception as e:
                                    self._logger.warning(
                                        f"Failed to download attachment {url} for Communication {docname}: {e}"
                                    )

                    # Phase 2: save to DB serially (frappe DB writes are not thread-safe)
                    from frappe.utils.file_manager import save_file

                    for file_name, file_content, docname, ticket_name in downloaded:
                        try:
                            save_file(
                                fname=file_name, content=file_content, dt="Communication", dn=docname, is_private=1
                            )
                            save_file(
                                fname=file_name, content=file_content, dt=self.doctype, dn=ticket_name, is_private=1
                            )
                        except Exception as e:
                            self._logger.warning(
                                f"Failed to save attachment {file_name} for Communication {docname}: {e}"
                            )

                db.commit()  # nosemgrep
                progress.update(task, advance=len(data))

                if len(data) < page_size:
                    break

                current_start += page_size

        self._logger.info("Completed URL attachment migration.")

    def extract_url_img_tag(self, html_content: str) -> list[str]:
        """Extract image URLs from HTML content."""
        img_tags = re.findall(r'<img [^>]*src="([^"]+)"', html_content)
        return img_tags

    def _download_attachment(self, url: str) -> tuple[str, bytes] | None:
        """Fetch a single attachment URL and return (file_name, content). No DB interaction."""
        from urllib.parse import parse_qs, urlparse

        import requests

        email = self.config.get("zendesk", {}).get("email")
        api_token = self.config.get("zendesk", {}).get("token")
        auth = (f"{email}/token", api_token)

        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        file_name = qs.get("name", [None])[0] or url.split("/")[-1]

        with requests.get(url, auth=auth, timeout=60) as response:
            if response.status_code != 200:
                return None
            return file_name, response.content

    def upload_attachment_from_url(self, url: str, attached_to_doctype: str, attached_to_name: str, ticket_name: str):
        from urllib.parse import parse_qs, urlparse

        import requests
        from frappe.utils.file_manager import save_file

        email = self.config.get("zendesk", {}).get("email")
        api_token = self.config.get("zendesk", {}).get("token")
        auth = (f"{email}/token", api_token)

        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        file_name = qs.get("name", [None])[0] or url.split("/")[-1]

        with requests.get(url, auth=auth, timeout=60) as response:
            if response.status_code != 200:
                return

            file_content = response.content

        save_file(fname=file_name, content=file_content, dt=attached_to_doctype, dn=attached_to_name, is_private=1)
        save_file(fname=file_name, content=file_content, dt=self.doctype, dn=ticket_name, is_private=1)

    def log_attachment_error(self, id: str):
        log_filename = os.path.join(get_site_path(), "attachment_migration_errors.log")

        with open(log_filename, "a") as log_file:  # nosemgrep
            log_file.write(str(id) + "\n")

    def is_agent(self, user_id: str) -> bool:
        """Whether *user_id* (an email) is an agent on the site; the agents are read once per run."""
        if self._site_agents is None:
            self._site_agents = set(db.get_all("HD Agent", pluck="user"))
        return user_id in self._site_agents

    def _source_columns(self, table: str) -> sql.Composable:
        """The columns of a source table the migration reads: all but the bulky ones it never uses."""
        if table not in self._column_lists:
            from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import table_columns

            with self.postgres_conn.cursor() as cursor:
                columns = [c for c in table_columns(cursor, table) if c not in UNUSED_SOURCE_COLUMNS]
            self._column_lists[table] = (
                sql.SQL(", ").join(sql.Identifier(c) for c in columns) if columns else sql.SQL("*")
            )
        return self._column_lists[table]

    def get_comments_for_tickets(self, ticket_ids: list[str]):
        """Fetch comments for a list of ticket IDs."""
        return self._get_comments_for_tickets_postgres(ticket_ids)

    def get_scores_for_tickets(self, ticket_ids: list[str]):
        """Fetch score events for a list of ticket IDs."""
        return self.get_scores_for_tickets_postgres(ticket_ids)

    def get_scores_for_tickets_postgres(self, ticket_ids: list[str]) -> dict:
        scores_map: dict = {}
        if not ticket_ids:
            return scores_map

        ticket_ids_int = [int(i) for i in ticket_ids if str(i).isdigit()]
        with self.postgres_conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                sql.SQL("SELECT * FROM {} WHERE ticket_id = ANY(%s)").format(
                    sql.Identifier(self.ticket_score_collection_name)
                ),
                [ticket_ids_int],
            )
            for score in cursor.fetchall():
                ticket_id = str(score.get("ticket_id"))
                scores_map[ticket_id] = score

        return scores_map

    def get_notifications_for_tickets(self, ticket_ids: list[str]):
        """Fetch notification events for a list of ticket IDs."""
        return self.get_notifications_for_tickets_postgres(ticket_ids)

    def get_notifications_for_tickets_postgres(self, ticket_ids: list[str]) -> dict:
        notification_map: dict = {}
        if not ticket_ids:
            return notification_map

        ticket_ids_int = [int(i) for i in ticket_ids if str(i).isdigit()]
        with self.postgres_conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                sql.SQL("SELECT * FROM {} WHERE ticket_id = ANY(%s)").format(
                    sql.Identifier(self.ticket_notification_collection_name)
                ),
                [ticket_ids_int],
            )
            for notification in cursor.fetchall():
                ticket_id = str(notification.get("ticket_id"))
                notification_map.setdefault(ticket_id, []).append(notification)

        return notification_map

    def get_matrix_for_tickets(self, ticket_ids: list[str]):
        """Fetch metric events for a list of ticket IDs."""
        return self._get_matrix_for_tickets_postgres(ticket_ids)

    def _get_matrix_for_tickets_postgres(self, ticket_ids: list[str]) -> dict:
        matrix_map: dict = {}
        if not ticket_ids:
            return matrix_map

        ticket_ids_int = [int(i) for i in ticket_ids if str(i).isdigit()]
        with self.postgres_conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                sql.SQL(
                    "SELECT {} FROM {} WHERE ticket_id = ANY(%s) AND metric IN ({}) ORDER BY ticket_id,time"
                ).format(
                    self._source_columns(self.ticket_matrix_collection_name),
                    sql.Identifier(self.ticket_matrix_collection_name),
                    sql.SQL(",").join([sql.Literal(f) for f in MATRIX_FIELDS]),
                ),
                [ticket_ids_int],
            )
            for event in cursor.fetchall():
                ticket_id = str(event.get("ticket_id"))
                matrix_map.setdefault(ticket_id, []).append(event)

        return matrix_map

    def _get_comments_for_tickets_postgres(self, ticket_ids: list[str]) -> dict:
        comments_map: dict = {}
        if not ticket_ids:
            return comments_map

        ticket_ids_int = [int(i) for i in ticket_ids if str(i).isdigit()]
        with self.postgres_conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                sql.SQL("SELECT {} FROM {} WHERE ticket_id = ANY(%s)").format(
                    self._source_columns(self.ticket_comment_collection_name),
                    sql.Identifier(self.ticket_comment_collection_name),
                ),
                [ticket_ids_int],
            )
            for comment in cursor.fetchall():
                ticket_id = str(comment.get("ticket_id"))
                comments_map.setdefault(ticket_id, []).append(comment)

        return comments_map


def ranges_from_cuts(low: int, high: int, cuts: list[int]) -> list[tuple[int, int]]:
    """Id ranges [low, cut1 - 1], [cut1, cut2 - 1], ..., [last cut, high], without empty ranges."""
    bounds = [low, *sorted(set(c for c in cuts if low < c <= high)), high + 1]
    return [(bounds[i], bounds[i + 1] - 1) for i in range(len(bounds) - 1)]
