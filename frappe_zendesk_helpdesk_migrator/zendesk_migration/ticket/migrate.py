import html
import json
import mimetypes
import os
import random
import re
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager

import frappe
from frappe import db, get_doc, session
from frappe import scrub as frappe_scrub
from frappe.utils import convert_utc_to_system_timezone, get_datetime, get_time, getdate
from frappe.utils.html_utils import sanitize_html
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from rich.progress import Progress

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import team_names, valid_email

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
# Parallel range jobs can deadlock on shared rows such as Tag records and unique keys, so a page is retried.
PAGE_RETRIES = 5

# Bulk-insert order for one page of tickets. The tickets come first, then the rows that point at them.
BATCH_DOCTYPES = [
    "HD Ticket",
    "Communication",
    "HD Ticket Comment",
    "File",
    "Tag Link",
    "Document Follow",
    "ToDo",
]

# Source columns that no step reads: the plain and raw copies of a comment's body, its metadata and
# uploads, the SLA policies of metric events, and Airbyte's own columns. Leaving them out of the page
# reads saves most of the bytes Postgres sends and psycopg2 decodes.
UNUSED_SOURCE_COLUMNS = frozenset(
    {"body", "plain_body", "metadata", "uploads", "audit_id", "sla", "group_sla"}
    | {"_airbyte_raw_id", "_airbyte_extracted_at", "_airbyte_meta", "_airbyte_generation_id"}
)


def site_ticket_creations(ids) -> dict[int, object]:
    """Map each ticket id the site already uses to that ticket's creation time.

    Stock Helpdesk names tickets by a zero-padded naming series, so its sample ticket is "0001". A site may
    use an integer id instead. The names are looked up as text in both forms and returned as integers.
    """
    if not ids:
        return {}
    padding = (frappe.get_meta("HD Ticket").autoname or "").count("#")
    names = {str(ticket_id) for ticket_id in ids} | {str(ticket_id).zfill(padding) for ticket_id in ids}
    rows = db.sql(  # nosemgrep
        "SELECT name, creation FROM `tabHD Ticket` WHERE name IN %(names)s", {"names": tuple(names)}
    )
    return {int(name): creation for name, creation in rows if str(name).isdigit()}


def local_datetime(value):
    """A Zendesk UTC timestamp as the naive site-local datetime Frappe stores."""
    if not value:
        return None
    return convert_utc_to_system_timezone(get_datetime(value)).replace(tzinfo=None)


def comment_order(comment: dict):
    """Sort key that orders comments by creation time, with any comment that has none first."""
    created_at = comment.get("created_at")
    return (created_at is not None, created_at if created_at is not None else 0)


def safe_file_name(name: str) -> str:
    """The last part of *name*, so a file name taken from a URL cannot point outside the files folder."""
    name = os.path.basename(name.replace("\\", "/")).replace("\x00", "")
    return name if name.strip(".") else "attachment"


def _numeric_ids(ids) -> list[int]:
    """The ids that are whole numbers, as integers for the source's integer id columns."""
    return [int(ticket_id) for ticket_id in ids if str(ticket_id).isdigit()]


def _fulfilled_times(events: list[dict], metric: str) -> list:
    """The local times at which the metric events of *metric* were fulfilled, in event order."""
    return [
        local_datetime(event.get("time"))
        for event in events
        if event.get("metric") == metric and event.get("type") == "fulfill" and event.get("time")
    ]


def unmapped_values(cursor, table: str, profile) -> str:
    """Describe the ticket statuses, priorities and types in *table* that the profile does not map.

    Returns "" when every value is mapped. A ticket never gets a status or a priority by guess.
    """
    problems = []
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
        missing = sorted(
            value or "(empty)" for (value,) in cursor.fetchall() if value not in mapped and not (blank_ok and not value)
        )
        if missing:
            problems.append(f"{column} {', '.join(missing)}")
    if not problems:
        return ""
    columns = " and ".join(problem.split()[0] for problem in problems)
    return f"Tickets use values with no Helpdesk {columns}: {'; '.join(problems)}. Map them in values."


def comment_content(comment: dict) -> str:
    """A comment's HTML as Frappe stores a Text Editor value, with scripts and unsafe attributes removed.

    The rows are bulk inserted, which skips the sanitising Frappe applies on a normal insert, and Helpdesk
    renders Communication content in an unsandboxed iframe on the site's own origin.
    """
    html = comment.get("html_body") or ""
    if "<" not in html and ">" not in html:
        return html
    return sanitize_html(html, linkify=True)


def triage_fields(triage: dict) -> dict:
    """Return a ticket's Zendesk triage as helpdesk_extended's ticket fields, marked as done.

    Returns an empty dict when the triage has no intent.
    """
    fields = targets.TRIAGE_FIELDS
    if not triage.get(fields["intent"]):
        return {}
    out = {**triage, fields["status"]: targets.TRIAGE_DONE}
    # Zendesk sentiment keys such as "sentiment__neutral" become sentiment record names such as "Neutral".
    if out.get(fields["sentiment"]) in SENTIMENT_MAP:
        out[fields["sentiment"]] = SENTIMENT_MAP[out[fields["sentiment"]]][0]
    return out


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
        # Called after each committed page, as the run's heartbeat.
        kwargs.setdefault("on_page", None)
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
        # What to do with a source ticket id that the site already uses for another ticket. "stop" stops
        # before writing anything and "skip" skips that ticket. None uses the profile's tickets.on_collision.
        kwargs.setdefault("on_collision", None)
        # What to do with an assignee or follower id that is not in the users export. "unassigned" leaves it
        # out and "administrator" gives it to Administrator. None uses the profile's users.unknown_assignee.
        kwargs.setdefault("unknown_assignee", None)
        # Load control: an id range, resuming from the last checkpoint, and parallel workers over id ranges.
        kwargs.setdefault("id_from", None)
        kwargs.setdefault("id_to", None)
        kwargs.setdefault("restart", False)
        kwargs.setdefault("workers", 1)
        # Run the ranges one after another in this process.
        kwargs.setdefault("inline", False)
        # None drops the indexes when several workers load at once. Their concurrent commits otherwise
        # contend on the secondary indexes, the full-text ones most of all. Four workers took 32 minutes for
        # 100k tickets with the indexes and 95 seconds without them.
        kwargs.setdefault("drop_indexes", None)
        # True in a range job, whose coordinating run did the setup.
        kwargs.setdefault("skip_setup", False)
        kwargs.setdefault("skip_ticket_ids", [])
        kwargs.setdefault("post_load", True)
        # Each attachment gets one File on its comment. True also adds a copy on the ticket, for Desk's sidebar.
        kwargs.setdefault("ticket_file_copies", False)
        if kwargs.get("id_from") is not None or kwargs.get("id_to") is not None:
            # Range jobs run side by side, so each one writes its own error file.
            kwargs.setdefault(
                "error_csv",
                CSVGenerator(
                    columns=self.ERROR_CSV_COLUMNS,
                    filename=f"migration_errors_hd_ticket_{kwargs.get('id_from')}_{kwargs.get('id_to')}",
                    delete_old_file=True,
                ),
            )
        # Record names are taken from a pool of hashes generated up front, which is cheaper than one at a time.
        self._hash_pool_size = 5000
        super().__init__("HD Ticket", **kwargs)
        self.profile = active_profile()
        self.on_collision, self.unknown_assignee = self.resolve_policies(
            self.profile, self.on_collision, self.unknown_assignee
        )
        if self.updated_at_from:
            self.updated_at_from = get_datetime(self.updated_at_from)
        if self.updated_at_to:
            self.updated_at_to = get_datetime(self.updated_at_to)
        self.get_ticket_fields()
        self._prefetch_group_ids()
        self._prefetch_users()
        self._prefetch_customers()
        # Both are optional. The Azure storage app adds the File flag. helpdesk_extended adds the triage
        # fields and the extended ticket timestamps.
        self._file_has_azure_flag = "custom_uploaded_to_azure" in db.get_table_columns("File")
        self._extended = targets.extended()
        problem = targets.auto_triage_problem()
        if problem:
            frappe.throw(problem)
        self._ticket_columns = set(db.get_table_columns(self.doctype))
        # The category drop-down field sets the ticket type. Every other mapped field is written to its
        # HD Ticket field. A field the site lacks is logged as an error, not skipped silently.
        self._category_field = self.profile.category_field
        self._field_targets = self.profile.ticket_field_targets
        missing = sorted({field for field in self._field_targets.values() if field not in self._ticket_columns})
        if missing:
            self._logger.error("HD Ticket has no field %s: those ticket fields are not written.", ", ".join(missing))
            self._field_targets = {
                field_id: field for field_id, field in self._field_targets.items() if field in self._ticket_columns
            }
        self._unknown_user_ids: dict[str, set] = defaultdict(set)
        self._site_agents: set[str] | None = None
        self._column_lists: dict[str, sql.Composable] = {}
        self._skip_ticket_ids: set[int] = {int(ticket_id) for ticket_id in self.skip_ticket_ids}
        self._resume_after = None
        self._page_last_id = None
        self.drop_indexes = self.resolve_drop_indexes(self.drop_indexes, self.workers, self.skip_setup)

    @staticmethod
    def resolve_policies(profile, on_collision, unknown_assignee) -> tuple[str, str]:
        """Use --on-collision and --unknown-assignee, else the profile's tickets.on_collision and
        users.unknown_assignee."""
        return on_collision or profile.on_collision, unknown_assignee or profile.unknown_assignee

    @staticmethod
    def resolve_drop_indexes(drop_indexes: bool | None, workers: int, skip_setup: bool) -> bool:
        """Use --drop-indexes or --keep-indexes as given. When neither is given, drop the indexes only when
        several workers load at once."""
        if skip_setup:
            return False
        if drop_indexes is None:
            return workers > 1
        return drop_indexes

    def get_data(self, start: int | None = None, limit: int | None = None, ticket_ids: list | None = None):
        page_start = start if start is not None else self.start
        page_limit = limit if limit is not None else self.limit

        raw_tickets = list(self._fetch_tickets_postgres(page_start, page_limit, ticket_ids=ticket_ids))
        self._page_rows = len(raw_tickets)
        self._page_last_id = raw_tickets[-1].get("id") if raw_tickets else None
        for ticket in raw_tickets:
            if ticket.get("id") in self._skip_ticket_ids:
                continue
            via_channel = (ticket.get("via") or {}).get("channel", "")
            created_at = local_datetime(ticket.get("created_at"))
            updated_at = local_datetime(ticket.get("updated_at"))

            doc = {
                # Direct mappings
                "name": ticket.get("id"),
                "subject": ticket.get("subject")[0:140] if ticket.get("subject") else "",
                "description": ticket.get("description"),
                "creation": created_at,
                "opening_date": getdate(created_at) if created_at else None,
                "opening_time": get_time(created_at) if created_at else None,
                "modified": updated_at,
                "resolution_by": local_datetime(ticket.get("due_at")),
                "ticket_type": self.profile.type_map.get(ticket.get("type") or ""),
                # Value-mapped fields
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
                    # Stock Helpdesk has no triage fields, so they are kept under _zd_triage and popped
                    # before insert.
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

            # Source values the batch needs. They are popped before insert.
            doc["_zd_satisfaction"] = (ticket.get("satisfaction_rating") or {}).get("score")
            doc["_zd_status"] = ticket.get("status")
            doc["_zd_tags"] = ticket.get("tags") or []
            doc["_zd_followers"] = ticket.get("follower_ids") or []
            yield doc

    def _fetch_tickets_postgres(self, start: int, limit: int | None, ticket_ids: list | None = None):
        if ticket_ids is not None:
            query = sql.SQL("SELECT * FROM {} WHERE id = ANY(%s) ORDER BY id").format(
                sql.Identifier(self.collection_name)
            )
            with self.postgres_conn.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(query, [_numeric_ids(ticket_ids)])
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
        status_conditions, status_params = self._status_and_date_filters()
        return conditions + status_conditions, params + status_params

    def _status_and_date_filters(self) -> tuple[list, list]:
        """WHERE terms and values for --status and --updated-at-from/-to."""
        conditions, params = [], []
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

    def _count_source_tickets(self, conditions: list, params: list) -> int:
        """Count the source tickets that match the WHERE terms."""
        query = sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(self.collection_name))
        if conditions:
            query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions)
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(query, params)
            return cursor.fetchone()[0]

    def migrate_status(self):
        self._logger.info("Migrating HD Ticket Statuses...")
        for order, zendesk_status in enumerate(ZENDESK_STATUS_ORDER, start=1):
            hd_status, hd_category = self.profile.status_map[zendesk_status]
            if db.exists("HD Ticket Status", hd_status):
                continue
            if self.dry_run:
                self._logger.info("[Dry Run] Would create HD Ticket Status %s", hd_status)
                continue
            doc = {
                "doctype": "HD Ticket Status",
                "name": hd_status,
                "label_agent": hd_status,
                "category": hd_category,
                "enabled": 1,
                "order": order,
                "modified_by": session.user,
                "owner": session.user,
                "docstatus": 0,
            }
            get_doc(doc).insert(ignore_permissions=True)
        db.commit()  # nosemgrep

    def migrate_type(self):
        self._logger.info("Migrating HD Ticket Types...")
        for hd_type in sorted({ticket_type for ticket_type in self.profile.type_map.values() if ticket_type}):
            if db.exists("HD Ticket Type", hd_type):
                continue
            if self.dry_run:
                self._logger.info("[Dry Run] Would create HD Ticket Type %s", hd_type)
                continue
            doc = {
                "doctype": "HD Ticket Type",
                "__newname": hd_type,
                "modified_by": session.user,
                "owner": session.user,
                "docstatus": 0,
            }
            get_doc(doc).insert(ignore_permissions=True)
        db.commit()  # nosemgrep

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
        self.ensure_intents({row.get(targets.TRIAGE_FIELDS["intent"]) for row in rows.get("HD Ticket", [])} - {None})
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
        """Make Frappe name new tickets after the highest ticket id.

        Tickets are inserted under their Zendesk ids, which moves neither an id sequence nor a naming
        series. Without this step the next ticket created on the site would get a taken id. Stock Helpdesk
        names tickets by a naming series (".####"), and a site may use an id sequence instead.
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
            # The counter of the series with no prefix holds the last number used.
            db.sql(  # nosemgrep
                """INSERT INTO `tabSeries` (name, current) VALUES ('', %(n)s)
                ON DUPLICATE KEY UPDATE current = GREATEST(current, %(n)s)""",
                {"n": int(highest)},
            )
            next_val = int(highest) + 1
        db.commit()  # nosemgrep
        self._logger.info("Next %s id set to %d.", self.doctype, next_val)

    def ensure_intents(self, keys: set[str]):
        """Create the intents this page's tickets use that the site lacks, so no link dangles."""
        if not keys or self.dry_run:
            return
        from ..intent import intent_records, intent_title

        present = set(db.get_all(targets.INTENT, {"name": ["in", list(keys)]}, pluck="name"))
        new = sorted(keys - present)
        titles = [intent_title(key) for key in new]
        taken = (
            db.get_all(targets.INTENT, {targets.TITLE_FIELD: ["in", titles]}, pluck=targets.TITLE_FIELD) if new else []
        )
        missing = [{"doctype": targets.INTENT, **record} for record in intent_records(new, taken)]
        if missing:
            self.bulk_insert(missing, doctype=targets.INTENT)

    def ensure_tags(self, tags: set[str]):
        """Create the Tag records a page of tickets uses. A Tag is named by the tag itself."""
        if not tags or self.dry_run:
            return
        db.bulk_insert("Tag", fields=["name"], values=[[tag] for tag in sorted(tags)], ignore_duplicates=True)

    def ensure_ticket_types(self, types: set[str]):
        """Create the HD Ticket Types a page of tickets uses, so no link dangles. A type is named by itself."""
        if not types or self.dry_run:
            return
        now = frappe.utils.now()
        db.bulk_insert(
            "HD Ticket Type",
            fields=["name", "creation", "modified", "owner", "modified_by"],
            values=[[ticket_type, now, now, session.user, session.user] for ticket_type in sorted(types)],
            ignore_duplicates=True,
        )

    # ------------------------------------------------------------------
    # Ticket id collisions
    # ------------------------------------------------------------------

    def find_collisions(self, conditions: list | None = None, params: list | None = None) -> list[int]:
        """Source ticket ids that the site already uses for a different ticket.

        A migrated ticket keeps Zendesk's created_at as its creation, to the microsecond, so a local
        ticket with a Zendesk id and another creation time is not that Zendesk ticket. Source ids are
        read in pages and looked up by primary key, whatever type the site's ticket names have. Only the
        source tickets that match the WHERE terms *conditions* are checked.
        """
        collisions = []
        last = None
        query = sql.SQL("SELECT id, created_at FROM {} WHERE (%s IS NULL OR id > %s)").format(
            sql.Identifier(self.collection_name)
        )
        for condition in conditions or []:
            query += sql.SQL(" AND ") + condition
        query += sql.SQL(" ORDER BY id LIMIT 10000")
        while True:
            with self.postgres_conn.cursor() as cursor:
                cursor.execute(query, [last, last, *(params or [])])
                page = cursor.fetchall()
            if not page:
                break
            last = page[-1][0]
            local = site_ticket_creations([ticket_id for ticket_id, _ in page])
            collisions.extend(
                ticket_id
                for ticket_id, created in page
                if ticket_id in local and local[ticket_id] != local_datetime(created)
            )
        return collisions

    def check_collisions(self) -> bool:
        """Apply --on-collision to the tickets this run selects, before writing anything. Returns False when
        the run must stop."""
        collisions = self.find_collisions(*self._ticket_filters(resume=False))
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
            self.migrate_status()
            self.migrate_type()
            # helpdesk_extended's triage fields link to intents, sub-intents and sentiments.
            IntentMigration(dry_run=self.dry_run).run()

        if is_backfill:
            if self.only_tags:
                self.add_tags(apply_filters=True)
            if self.only_follower:
                self.add_follower(apply_filters=True)
            if self.only_files:
                self.add_files_from_url()
            if self.only_missing:
                self.import_missing_tickets()
            if self.only_missing_communications:
                self.import_missing_communications()
            self.log_unknown_users()
            return

        if self.skip_setup:
            # A range job loads only its range. The coordinating run does the rest.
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
        """Insert a page. On a deadlock or lock timeout, roll it back and insert it again."""
        for attempt in range(1, PAGE_RETRIES + 1):
            try:
                self.insert_ticket_page(data, checkpoint, rows_done)
                return
            except (frappe.QueryDeadlockError, frappe.QueryTimeoutError) as error:
                db.rollback()
                if attempt == PAGE_RETRIES:
                    raise
                self._logger.warning(
                    "Page ending at ticket %s hit %s; retrying (%d of %d)",
                    self._page_last_id,
                    type(error).__name__,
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
        """Checkpoint key. The same command over the same tickets resumes the same job."""
        return (
            f"tickets|status={self.status or ''}|updated={self.updated_at_from or ''}..{self.updated_at_to or ''}"
            f"|ids={self.id_from if self.id_from is not None else ''}..{self.id_to if self.id_to is not None else ''}"
        )

    def count_tickets(self) -> int:
        return self._count_source_tickets(*self._ticket_filters(resume=False))

    def load_tickets(self):
        """Load the selected tickets page by page, committing a checkpoint with each page.

        A run that stopped part way resumes after its last committed page. --restart starts over.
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
                # Count the rows fetched, not the rows kept, so tickets skipped as collisions do not end
                # the run early.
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
            for part in range(1, parts):
                cursor.execute(
                    sql.SQL("SELECT id FROM {}").format(table) + where + sql.SQL(" ORDER BY id OFFSET %s LIMIT 1"),
                    [*params, total * part // parts],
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
        """Load the tickets as one job per id range. The jobs run in the background, or one after another
        in this process with --inline."""
        from .parallel import run_range

        ranges = self.split_ranges(self.workers)
        self._logger.info("Loading %d id ranges: %s", len(ranges), ranges)
        if self.inline:
            for low, high in ranges:
                run_range(**self.range_kwargs(low, high))
            return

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
            # Ending the transaction makes the checkpoints the jobs have committed visible.
            db.commit()
            states = {}
            for (low, high), job_id in zip(ranges, job_ids, strict=True):
                job = get_job(job_id)
                states[(low, high)] = job.get_status() if job else "gone"
            done = sum(
                checkpoint.rows_done
                for checkpoint in checkpoints("tickets|")
                if self._in_ranges(checkpoint.job, ranges)
            )
            running = [
                id_range
                for id_range, status in states.items()
                if status in ("queued", "started", "deferred", "scheduled")
            ]
            self._logger.info("Loaded %d of %d tickets; %d range job(s) running", done, total, len(running))
            if self.on_page:
                self.on_page()
            if not running:
                break
        # A job that failed, was stopped or has expired from the queue leaves its checkpoint unfinished. A
        # range job marks its checkpoint finished as its last step.
        finished = {checkpoint.job for checkpoint in checkpoints("tickets|") if checkpoint.finished}
        failed = [
            f"{low}..{high}"
            for low, high in ranges
            if states[(low, high)] == "failed" or self.range_checkpoint_job(low, high) not in finished
        ]
        if failed:
            self._logger.error(
                "Range job(s) %s failed; see the worker log. Run the same command again to resume them.", failed
            )

    def range_checkpoint_job(self, low: int, high: int) -> str:
        """The checkpoint key of the range job for ids *low* to *high*."""
        return self.checkpoint_job().rsplit("|ids=", 1)[0] + f"|ids={low}..{high}"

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

        for source in data:
            # A copy, because the source keys are popped below and a page retried after a deadlock is
            # built again from the same dicts.
            doc = dict(source)
            ticket_name = doc["name"]
            customer = self.get_customer(doc.get("requester"))
            assigned_to = doc.pop("assignee", None)
            owner = doc.pop("submitter", None) or session.user
            requester = doc.pop("requester", None)
            tags = [tag for tag in dict.fromkeys(doc.pop("_zd_tags", None) or []) if tag]
            follower_users = (
                self.get_agent_user(follower_id, "follower") for follower_id in doc.pop("_zd_followers", None) or []
            )
            followers = [user for user in dict.fromkeys(follower_users) if user]
            ticket_rating = rating_map.get(str(ticket_name), None)
            comments = comment_map.get(str(ticket_name), [])

            triage = doc.pop("_zd_triage", None) or {}
            satisfaction = doc.pop("_zd_satisfaction", None)
            zendesk_status = doc.pop("_zd_status", None)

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
            if self._extended:
                frappe_doc.update(triage_fields(triage))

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
        """Set response and resolution fields from Zendesk metric events, which are ordered by time.

        Only fulfill events mark the moment an agent replied or the ticket was solved. Activate events
        only start the clock. As in Helpdesk, resolution fields exist only while the ticket is
        resolved, and resolution_time is the seconds from opening to resolution.
        """
        replies = _fulfilled_times(events, "reply_time")
        resolutions = _fulfilled_times(events, "resolution_time")
        frappe_doc["first_responded_on"] = replies[0] if replies else None
        frappe_doc["last_agent_response"] = replies[-1] if replies else None
        if frappe_doc.get("status_category") == "Resolved" and resolutions:
            created = frappe_doc.get("creation")
            frappe_doc["resolution_date"] = resolutions[-1]
            frappe_doc["resolution_time"] = max((resolutions[-1] - created).total_seconds(), 0) if created else None

    @staticmethod
    def apply_extended_timestamps(frappe_doc: dict, events: list[dict], status, satisfaction, rating):
        """Set helpdesk_extended's ticket timestamps from the same page of metric events.

        Status-change audits are not in the export, so the last status change is the ticket's last
        update. The ticket was solved when a resolution was fulfilled, and the latest one counts. A
        closed ticket that was never solved was closed directly, at its last update. Satisfaction was
        offered when Zendesk lists a rating or an offer for it.
        """
        solved = _fulfilled_times(events, "resolution_time")
        frappe_doc[targets.STATUS_CHANGED_ON] = frappe_doc.get("modified")
        frappe_doc[targets.SOLVED_ON] = solved[-1] if solved else None
        frappe_doc[targets.DIRECT_CLOSED_ON] = frappe_doc.get("modified") if status == "closed" and not solved else None
        frappe_doc[targets.SATISFACTION_OFFERED] = int(bool(rating) or satisfaction in ("offered", "good", "bad"))

    def last_customer_response(self, comments: list[dict]):
        """Time of the last public comment not written by an agent."""
        times = [
            comment.get("created_at")
            for comment in comments
            if comment.get("public")
            and comment.get("created_at")
            and str(comment.get("author_id")) not in self.agent_user_ids
        ]
        return local_datetime(max(times)) if times else None

    def _get_remote_ticket_ids(self) -> set[str]:
        """Return all ticket ids of the source as strings."""
        ids: set[str] = set()
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id FROM {}").format(sql.Identifier(self.collection_name)))
            for (row_id,) in cursor.fetchall():
                ids.add(str(row_id))
        return ids

    def _get_local_ticket_ids(self) -> set[str]:
        """Return all HD Ticket names on the site as strings."""
        rows = db.sql("SELECT name FROM `tabHD Ticket`", as_dict=False)  # nosemgrep
        return {str(row[0]) for row in rows}

    def verify_missing_tickets(self) -> list[str]:
        """Return the sorted ids of source tickets that are not on the site, and log id collisions.

        A collision is an id that the site uses for a different ticket. It does not count as present.
        It is reported as an error and not imported, since the id is taken.
        """
        self._logger.info("Fetching remote ticket IDs...")
        remote_ids = self._get_remote_ticket_ids()
        self._logger.info("Found %d tickets in remote DB.", len(remote_ids))

        self._logger.info("Fetching local ticket IDs...")
        local_ids = self._get_local_ticket_ids()
        self._logger.info("Found %d tickets in local helpdesk.", len(local_ids))

        collisions = self.find_collisions()
        taken = {str(ticket_id) for ticket_id in collisions}
        missing = sorted(
            remote_ids - local_ids - taken, key=lambda ticket_id: int(ticket_id) if ticket_id.isdigit() else ticket_id
        )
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
        """Import the source tickets that are not on the site."""
        missing_ids = self.verify_missing_tickets()
        if not missing_ids:
            self._logger.info("No missing tickets found. Nothing to import.")
            return

        self._logger.info("Importing %d missing tickets...", len(missing_ids))

        page_size = self.limit or 1000

        with Progress() as progress:
            task = progress.add_task("[cyan]Importing missing tickets...", total=len(missing_ids))

            for offset in range(0, len(missing_ids), page_size):
                batch_ids = missing_ids[offset : offset + page_size]
                data = list(self.get_data(ticket_ids=batch_ids))
                if data:
                    self.insert_ticket_page(data)
                progress.update(task, advance=len(batch_ids))

        self.advance_ticket_sequence()
        self._logger.info("Completed import of missing tickets.")

    def import_missing_communications(self):
        """Import the communications and comments missing from already-migrated tickets.

        The status and updated_at filters select which tickets to inspect.
        """
        page_size = self.limit or 1000
        current_start = self.start
        total = self._count_source_tickets(*self._status_and_date_filters())

        self._logger.info("Scanning %d tickets for missing communications...", total)

        missing_communication_count = 0
        with Progress() as progress:
            task = progress.add_task("[cyan]Importing missing communications...", total=total)

            while True:
                data = list(self.get_data(start=current_start, limit=page_size))
                if not data:
                    break

                ticket_names = [str(doc["name"]) for doc in data]

                # Only tickets that already exist on the site are inspected.
                placeholders = ",".join(["%s"] * len(ticket_names))
                existing_tickets = {
                    str(row[0])
                    for row in db.sql(  # nosemgrep
                        f"SELECT name FROM `tab{self.doctype}` WHERE name IN ({placeholders})",
                        ticket_names,
                    )
                }

                if existing_tickets:
                    comment_map = self.get_comments_for_tickets(list(existing_tickets))
                    notification_map = self.get_notifications_for_tickets(list(existing_tickets))

                    all_comment_ids = [
                        str(comment.get("id"))
                        for ticket_name in existing_tickets
                        for comment in comment_map.get(ticket_name, [])
                        if comment.get("id")
                    ]

                    if all_comment_ids:
                        id_placeholders = ",".join(["%s"] * len(all_comment_ids))
                        existing_ids = {
                            str(row[0])
                            for row in db.sql(  # nosemgrep
                                f"SELECT name FROM `tabHD Ticket Comment` WHERE name IN ({id_placeholders})",
                                all_comment_ids,
                            )
                        } | {
                            str(row[0])
                            for row in db.sql(  # nosemgrep
                                f"SELECT name FROM `tabCommunication` WHERE name IN ({id_placeholders})",
                                all_comment_ids,
                            )
                        }

                        for doc in data:
                            ticket_name = str(doc["name"])
                            if ticket_name not in existing_tickets:
                                continue
                            missing_comments = [
                                comment
                                for comment in comment_map.get(ticket_name, [])
                                if str(comment.get("id")) not in existing_ids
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
        """The ToDo that makes *user* the ticket's assignee in Helpdesk.

        It stays open on a resolved ticket, as Helpdesk leaves it. A closed ToDo takes the user out of
        `_assign` the next time Frappe rebuilds it.
        """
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
        """Apply tags to a batch of tickets in bulk, with one query per step rather than one per tag.

        1. Create the Tag records that do not exist yet.
        2. Read the current _user_tags of every ticket.
        3. Read the existing Tag Link records of every ticket.
        4. Update _user_tags once per ticket and collect the missing Tag Links.
        5. Insert the missing Tag Links.
        """
        from frappe.utils import unique

        if not ticket_tag_map:
            return

        # 1. Create the Tag records that do not exist yet.
        all_tags = {tag for tags in ticket_tag_map.values() for tag in tags if tag}
        if all_tags:
            placeholders = ",".join(["%s"] * len(all_tags))
            existing_tag_names = {
                row[0]
                for row in db.sql(  # nosemgrep
                    f"SELECT name FROM `tabTag` WHERE name IN ({placeholders})", list(all_tags)
                )
            }
            new_tags = all_tags - existing_tag_names
            if new_tags:
                frappe.db.bulk_insert(
                    "Tag", fields=["name"], values=[[tag] for tag in new_tags], ignore_duplicates=True
                )

        # 2. Read the current _user_tags. This doubles as an existence check: tickets missing from the
        # result are not on the site and are skipped.
        ticket_names = list(ticket_tag_map.keys())
        placeholders = ",".join(["%s"] * len(ticket_names))
        current_tags_map: dict[str, set[str]] = {
            str(row[0]): {tag.strip() for tag in (row[1] or "").split(",") if tag.strip()}
            for row in db.sql(  # nosemgrep
                f"SELECT name, _user_tags FROM `tab{self.doctype}` WHERE name IN ({placeholders})",
                ticket_names,
            )
        }
        ticket_tag_map = {name: tags for name, tags in ticket_tag_map.items() if name in current_tags_map}
        if not ticket_tag_map:
            return

        # 3. Read the existing Tag Links of all tickets in one query.
        existing_links_rows = frappe.get_all(
            "Tag Link",
            filters={"document_type": self.doctype, "document_name": ["in", list(ticket_tag_map.keys())]},
            fields=["document_name", "tag"],
        )
        existing_tag_links: dict[str, set[str]] = {}
        for row in existing_links_rows:
            existing_tag_links.setdefault(str(row.document_name), set()).add(row.tag)

        # 4. Update _user_tags with the merged tags and collect the missing Tag Links.
        tag_link_batch: list[dict] = []
        for ticket_name, new_tags in ticket_tag_map.items():
            current = current_tags_map.get(ticket_name, set())
            merged = current | {tag for tag in new_tags if tag}
            merged_str = ",".join(unique(tag for tag in sorted(merged) if tag))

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

        # 5. Insert the missing Tag Links.
        if tag_link_batch:
            self.bulk_insert(tag_link_batch, doctype="Tag Link")

    def add_tags(self, apply_filters: bool = False):
        page_size = self.limit or 1000
        current_start = self.start if apply_filters else 0
        conditions, params = self._status_and_date_filters() if apply_filters else ([], [])
        total = self._count_source_tickets(conditions, params)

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
                        tags = json.loads(tags)
                    tags = [tag for tag in (tags or []) if tag]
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

    def _follower_ticket_name(self, ticket_id) -> str | None:
        """The site's name for a source ticket, or None when it has none."""
        return str(ticket_id)

    def add_follower(self, apply_filters: bool = False):
        page_size = self.limit or 1000
        current_start = self.start if apply_filters else 0
        conditions, params = self._status_and_date_filters() if apply_filters else ([], [])
        total = self._count_source_tickets(conditions, params)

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
                    ticket_name = self._follower_ticket_name(ticket_id)
                    if ticket_name:
                        if isinstance(follower_ids, str):
                            follower_ids = json.loads(follower_ids)
                        if follower_ids and db.exists(self.doctype, ticket_name):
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
        """Read the Zendesk ticket field definitions, keyed by field id."""
        with self.postgres_conn.cursor() as cursor:
            self._ticket_fields = custom_fields.definitions(cursor, self.ticket_fields_collection_name)

    def _prefetch_group_ids(self):
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id, name FROM {}").format(sql.Identifier(self.group_collection_name)))
            self.group_id_map = team_names(cursor.fetchall())

    def get_assignee_name(self, assignee_id: str | None) -> str:
        """Email of a requester, submitter or comment author.

        Ids missing from the export become the profile's users.unknown_author, which is Administrator by
        default.
        """
        if not assignee_id:
            return None
        return self.user_id_map.get(assignee_id, self.profile.unknown_author)

    def get_agent_user(self, user_id, role: str) -> str | None:
        """Email of an assignee or follower.

        Ids missing from the users export belong to deleted users and follow --unknown-assignee. They are
        left out ("unassigned") or given to Administrator. Either way they are counted and reported.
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
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.constant import AGENT_KINDS

        with self.postgres_conn.cursor() as cursor:
            # The latest version comes last, so it wins when Airbyte holds several rows for one user.
            cursor.execute(
                sql.SQL("SELECT id, email, name, role FROM {} ORDER BY id, updated_at NULLS FIRST").format(
                    sql.Identifier(self.user_collection_name)
                )
            )
            rows = cursor.fetchall()
        self.user_id_map = {str(user_id): email if valid_email(email) else None for user_id, email, _, _ in rows}
        self.user_name_map = {str(user_id): name for user_id, _, name, _ in rows}
        roles = self.profile.role_map
        self.agent_user_ids = {str(user_id) for user_id, _, _, role in rows if roles.get(role) in AGENT_KINDS}

    def _prefetch_customers(self):
        """Map each end user's Contact to their HD Customer.

        Each migrated end user has a Contact named by their email, which is a member of their HD Customer.
        """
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
        self.insert_communications(rows)
        if self.dry_run:
            return
        db.commit()  # nosemgrep
        self.save_url_attachments(url_attachments)

    def insert_communications(self, rows: dict[str, list[dict]]) -> None:
        """Insert the Communication, HD Ticket Comment and File rows that build_communications returns."""
        for doctype in ("Communication", "HD Ticket Comment", "File"):
            if rows.get(doctype):
                self.bulk_insert(rows[doctype], doctype=doctype)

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
        for notification in notifications:
            notification_by_comment.setdefault(str(notification.get("comment_id")), notification)
        comments = sorted(comments, key=comment_order)
        for comment in comments:
            is_public = comment.get("public", True)
            author_id = str(comment.get("author_id"))
            via = comment.get("via") or {}
            author = self.get_assignee_name(author_id)
            is_agent = self.is_agent(author)
            created_at = local_datetime(comment.get("created_at"))
            docname = str(comment.get("id"))
            if not is_public:
                doctype = "HD Ticket Comment"
                rows[doctype].append(
                    {
                        "name": docname,
                        "doctype": doctype,
                        "modified_by": author,
                        "owner": author,
                        "content": comment_content(comment),
                        "creation": created_at,
                        "modified": created_at,
                        "commented_by": author,
                        "reference_ticket": ticket_name,
                    }
                )
            else:
                doctype = "Communication"
                notification = notification_by_comment.get(docname)
                via_source = via.get("source", {})
                via_to = via_source.get("to", {})
                via_from = via_source.get("from", {})
                recipients = via_to.get("address", None)
                # Authors without an email, such as phone-only users, get a placeholder that cannot receive mail.
                sender = via_from.get("address") or author or f"zendesk-user-{author_id}@invalid"

                ccs = []
                cc_ids = via_to.get("email_ccs", [])
                if cc_ids:
                    for cc_id in cc_ids:
                        ccs.append(self.get_assignee_name(str(cc_id)))
                rows[doctype].append(
                    {
                        "name": docname,
                        "communication_type": "Communication",
                        "content": comment_content(comment),
                        "doctype": doctype,
                        "communication_medium": "Email",
                        "sender": sender,
                        "cc": ", ".join([cc for cc in ccs if cc]) if ccs else None,
                        "communication_date": created_at,
                        "creation": created_at,
                        "sender_full_name": via_from.get("name") or self.user_name_map.get(author_id) or "",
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
                url_attachments[docname] = (ticket_name, self.extract_url_img_tag(comment.get("html_body") or ""))
                in_reply_to = docname

            # Files the team placed under attachments.file_url are linked here. Otherwise the attachments
            # step copies each one into the site's storage.
            if self.profile.get("attachments", "file_url"):
                for attachment in comment.get("attachments") or []:
                    rows["File"].extend(self.attachment_files(attachment, doctype, docname, ticket_name))

        return rows, url_attachments

    def attachment_files(self, attachment: dict, doctype: str, docname: str, ticket_name) -> list[dict]:
        """File rows for one Zendesk attachment.

        One row is attached to its comment's document. With ticket_file_copies, a second row is attached to
        its ticket, because Helpdesk's agent UI reads only the comment's files. The rows are named by the
        attachment id, so a re-run finds the same names instead of adding copies.
        """
        key = attachment.get("id")
        file_name = self.profile.attachment_file_names.get(key) or attachment.get("file_name") or str(key)
        # The URL is relative to the profile's attachments.file_url, so the File rows keep working if the
        # site's host name changes.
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
        """Download the inline images of each Communication from Zendesk, when save_files_from_url is set."""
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
                except Exception as error:
                    self._logger.warning(
                        f"Failed to upload attachment from URL {url} for Communication {docname}: {error}"
                    )
        db.commit()  # nosemgrep

    def add_files_from_url(self):
        """Add the attachment Files of already-migrated comments, or download their inline images.

        With ``from_attachment``, File records are built from each comment's ``attachments`` field and
        bulk-inserted, linking to attachments.file_url as the ticket load does. Without it, the images that
        ``<img>`` tags in ``html_body`` reference are downloaded and saved with Frappe's file manager.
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
        total = self._count_source_tickets(*self._status_and_date_filters())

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
                    # Build File records from the attachments field, as build_communications does.
                    attachment_batch = []
                    for doc in data:
                        ticket_name = str(doc["name"])
                        comments = sorted(comment_map.get(ticket_name, []), key=comment_order)
                        for comment in comments:
                            doctype = "Communication" if comment.get("public", True) else "HD Ticket Comment"
                            docname = str(comment.get("id"))
                            for attachment in comment.get("attachments") or []:
                                attachment_batch.extend(
                                    self.attachment_files(attachment, doctype, docname, ticket_name)
                                )
                    self._logger.info("Prepared %d attachment Files for bulk insertion.", len(attachment_batch))
                    if attachment_batch:
                        self.bulk_insert(attachment_batch, doctype="File")
                else:
                    # Each work item is (url, docname, ticket_name).
                    work_items: list[tuple[str, str, str]] = []
                    for doc in data:
                        ticket_name = str(doc["name"])
                        comments = sorted(comment_map.get(ticket_name, []), key=comment_order)
                        for comment in comments:
                            if not comment.get("public", True):
                                continue
                            docname = str(comment.get("id"))
                            for url in self.extract_url_img_tag(comment.get("html_body") or ""):
                                # Only URLs on the account's attachment hosts (the profile's zendesk.hosts)
                                # are downloaded, and the download goes to the first host.
                                download_url = self.profile.attachment_download_url(url)
                                if download_url:
                                    work_items.append((download_url, docname, ticket_name))

                    # Download in parallel. The workers only make HTTP requests and never touch the database.
                    # Each downloaded item is (file_name, content, docname, ticket_name).
                    downloaded: list[tuple[str, bytes, str, str]] = []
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
                                except Exception as error:
                                    self._logger.warning(
                                        f"Failed to download attachment {url} for Communication {docname}: {error}"
                                    )

                    # Save one file at a time, because Frappe's database connection is not thread-safe.
                    from frappe.utils.file_manager import save_file

                    for file_name, file_content, docname, ticket_name in downloaded:
                        try:
                            save_file(
                                fname=file_name, content=file_content, dt="Communication", dn=docname, is_private=1
                            )
                            save_file(
                                fname=file_name, content=file_content, dt=self.doctype, dn=ticket_name, is_private=1
                            )
                        except Exception as error:
                            self._logger.warning(
                                f"Failed to save attachment {file_name} for Communication {docname}: {error}"
                            )

                db.commit()  # nosemgrep
                progress.update(task, advance=len(data))

                if len(data) < page_size:
                    break

                current_start += page_size

        self._logger.info("Completed URL attachment migration.")

    def extract_url_img_tag(self, html_content: str) -> list[str]:
        """Extract image URLs from HTML content, quoted either way, with HTML entities such as &amp; decoded."""
        return [
            html.unescape(double or single)
            for double, single in re.findall(
                r"""<img\s[^>]*?(?<=\s)src\s*=\s*(?:"([^"]+)"|'([^']+)')""", html_content, re.IGNORECASE
            )
        ]

    def _download_attachment(self, url: str) -> tuple[str, bytes] | None:
        """Fetch one attachment URL and return (file_name, content). Does not touch the database.

        The Zendesk credentials go only to https attachment URLs on the account's own hosts; any other URL
        raises. A response other than 200 is logged and returns None.
        """
        from urllib.parse import parse_qs, urlparse

        import requests

        if not url.startswith(self.profile.attachment_url_prefixes):
            raise ValueError(f"{url} is not an attachment URL on the account's hosts (zendesk.hosts)")
        email = self.config.get("zendesk", {}).get("email")
        api_token = self.config.get("zendesk", {}).get("token")
        auth = (f"{email}/token", api_token)

        parsed = urlparse(url)
        file_name = safe_file_name(parse_qs(parsed.query).get("name", [None])[0] or parsed.path.rstrip("/"))

        with requests.get(url, auth=auth, timeout=60) as response:
            if response.status_code != 200:
                self._logger.warning(
                    "Attachment %s not downloaded: Zendesk answered HTTP %s", url, response.status_code
                )
                return None
            return file_name, response.content

    def upload_attachment_from_url(self, url: str, attached_to_doctype: str, attached_to_name: str, ticket_name: str):
        """Download one attachment and save it on its document and on its ticket."""
        from frappe.utils.file_manager import save_file

        downloaded = self._download_attachment(url)
        if not downloaded:
            return
        file_name, file_content = downloaded
        save_file(fname=file_name, content=file_content, dt=attached_to_doctype, dn=attached_to_name, is_private=1)
        save_file(fname=file_name, content=file_content, dt=self.doctype, dn=ticket_name, is_private=1)

    def is_agent(self, user_id: str) -> bool:
        """Whether *user_id*, an email, is an agent on the site. The agents are read once per run."""
        if self._site_agents is None:
            self._site_agents = set(db.get_all("HD Agent", pluck="user"))
        return user_id in self._site_agents

    def _source_columns(self, table: str) -> sql.Composable:
        """The columns of a source table that the migration reads, which are all but the unused bulky ones."""
        if table not in self._column_lists:
            from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import table_columns

            with self.postgres_conn.cursor() as cursor:
                columns = [column for column in table_columns(cursor, table) if column not in UNUSED_SOURCE_COLUMNS]
            self._column_lists[table] = (
                sql.SQL(", ").join(sql.Identifier(column) for column in columns) if columns else sql.SQL("*")
            )
        return self._column_lists[table]

    def get_comments_for_tickets(self, ticket_ids: list[str]) -> dict:
        """Fetch the comments of the tickets, grouped by ticket id."""
        comments_map: dict = {}
        if not ticket_ids:
            return comments_map

        with self.postgres_conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                sql.SQL("SELECT {} FROM {} WHERE ticket_id = ANY(%s)").format(
                    self._source_columns(self.ticket_comment_collection_name),
                    sql.Identifier(self.ticket_comment_collection_name),
                ),
                [_numeric_ids(ticket_ids)],
            )
            for comment in cursor.fetchall():
                ticket_id = str(comment.get("ticket_id"))
                comments_map.setdefault(ticket_id, []).append(comment)

        return comments_map

    def get_scores_for_tickets(self, ticket_ids: list[str]) -> dict:
        """Fetch the satisfaction score of the tickets, keyed by ticket id."""
        scores_map: dict = {}
        if not ticket_ids:
            return scores_map

        with self.postgres_conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                sql.SQL("SELECT * FROM {} WHERE ticket_id = ANY(%s)").format(
                    sql.Identifier(self.ticket_score_collection_name)
                ),
                [_numeric_ids(ticket_ids)],
            )
            for score in cursor.fetchall():
                ticket_id = str(score.get("ticket_id"))
                scores_map[ticket_id] = score

        return scores_map

    def get_notifications_for_tickets(self, ticket_ids: list[str]) -> dict:
        """Fetch the email notifications of the tickets, grouped by ticket id."""
        notification_map: dict = {}
        if not ticket_ids:
            return notification_map

        with self.postgres_conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                sql.SQL("SELECT * FROM {} WHERE ticket_id = ANY(%s)").format(
                    sql.Identifier(self.ticket_notification_collection_name)
                ),
                [_numeric_ids(ticket_ids)],
            )
            for notification in cursor.fetchall():
                ticket_id = str(notification.get("ticket_id"))
                notification_map.setdefault(ticket_id, []).append(notification)

        return notification_map

    def get_matrix_for_tickets(self, ticket_ids: list[str]) -> dict:
        """Fetch the reply and resolution metric events of the tickets, grouped by ticket id and ordered by time."""
        matrix_map: dict = {}
        if not ticket_ids:
            return matrix_map

        with self.postgres_conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                sql.SQL(
                    "SELECT {} FROM {} WHERE ticket_id = ANY(%s) AND metric IN ({}) ORDER BY ticket_id,time"
                ).format(
                    self._source_columns(self.ticket_matrix_collection_name),
                    sql.Identifier(self.ticket_matrix_collection_name),
                    sql.SQL(",").join([sql.Literal(metric) for metric in MATRIX_FIELDS]),
                ),
                [_numeric_ids(ticket_ids)],
            )
            for event in cursor.fetchall():
                ticket_id = str(event.get("ticket_id"))
                matrix_map.setdefault(ticket_id, []).append(event)

        return matrix_map


def ranges_from_cuts(low: int, high: int, cuts: list[int]) -> list[tuple[int, int]]:
    """Id ranges [low, cut1 - 1], [cut1, cut2 - 1], ..., [last cut, high], without empty ranges."""
    bounds = [low, *sorted({cut for cut in cuts if low < cut <= high}), high + 1]
    return [(bounds[index], bounds[index + 1] - 1) for index in range(len(bounds) - 1)]
