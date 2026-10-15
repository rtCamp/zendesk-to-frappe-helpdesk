"""
Frappe-native ticket migration for production use where ticket IDs conflict.

Unlike migrate.py which sets name = Zendesk ticket ID directly, this migrator
calls frappe.get_doc().insert() so Frappe auto-assigns new sequential ticket IDs.
This avoids duplicate-key errors against live production tickets.

Every migrated ticket gets:
  - A new Frappe-assigned auto-incremented ticket ID
  - An internal comment noting the source Zendesk ticket ID
  - The Zendesk→Frappe ID mapping logged to a JSONL file for later reference

Communications, HD Ticket Comments, files (attachment + URL), and AI triage
records still use bulk_insert for performance.

Resumable: if the JSONL log already exists, tickets already in it are skipped.
"""

import json
import os
from datetime import datetime

import frappe
from frappe import db, session
from frappe.utils import (
    convert_utc_to_system_timezone,
    get_datetime,
    get_site_path,
    get_time,
    getdate,
    now_datetime,
)
from psycopg2 import sql
from rich.progress import Progress

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets

from ..intent import SENTIMENT_MAP
from .migrate import RATING_MAP, TicketMigration


class TicketFrappeStyleMigration(TicketMigration):
    """Migrates Zendesk tickets with Frappe-assigned IDs to avoid production ID conflicts."""

    def __init__(self, **kwargs):
        kwargs.setdefault("id_map_filename", "zendesk_ticket_id_map.jsonl")
        super().__init__(**kwargs)
        self._id_map_path = os.path.join(get_site_path(), self.id_map_filename)
        self._zendesk_to_frappe: dict[str, str] = {}

    # ------------------------------------------------------------------
    # ID map helpers
    # ------------------------------------------------------------------

    def _load_existing_id_map(self) -> dict[str, str]:
        """Load previously logged Zendesk→Frappe ID mappings for resumable migration."""
        mapping: dict[str, str] = {}
        if not os.path.exists(self._id_map_path):
            return mapping
        with open(self._id_map_path) as f:  # nosemgrep
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    mapping[str(entry["zendesk_id"])] = str(entry["frappe_name"])
                except (json.JSONDecodeError, KeyError):
                    pass
        return mapping

    def _log_id_mapping(self, zendesk_id: str, frappe_name: str) -> None:
        """Append one Zendesk→Frappe mapping to the JSONL log file."""
        entry = {
            "zendesk_id": zendesk_id,
            "frappe_name": frappe_name,
            "migrated_at": datetime.utcnow().isoformat(),
        }
        with open(self._id_map_path, "a") as f:  # nosemgrep
            f.write(json.dumps(entry) + "\n")
        self._zendesk_to_frappe[zendesk_id] = frappe_name

    # ------------------------------------------------------------------
    # Ticket insertion
    # ------------------------------------------------------------------

    def _insert_ticket_frappe_style(self, frappe_doc: dict) -> tuple[str, str]:
        """
        Insert one ticket via frappe.get_doc().insert() and return (zendesk_id, new_frappe_name).

        'name' is removed from frappe_doc so Frappe auto-assigns the next sequential ID.
        creation/modified are popped before insert and restored afterward via db.set_value
        because Frappe's insert() overwrites them with the current timestamp.
        """
        zendesk_id = str(frappe_doc.pop("name"))
        original_creation = frappe_doc.pop("creation", None)
        original_modified = frappe_doc.pop("modified", None)

        doc = frappe.get_doc({**frappe_doc, "doctype": self.doctype})
        doc.flags.ignore_validate = True
        doc.flags.ignore_mandatory = True
        doc.flags.ignore_links = True
        # after_insert calls create_communication_via_contact which cascades into
        # a Communication.save() that eventually does frappe.get_doc("HD Ticket", name)
        # before the row is committed, causing DoesNotExistError. Silence it for the
        # duration of this single insert.
        doc.create_communication_via_contact = lambda *_, **__: None
        doc.insert(ignore_permissions=True)

        new_name = str(doc.name)

        timestamp_updates: dict = {}
        if original_creation:
            timestamp_updates["creation"] = original_creation
        if original_modified:
            timestamp_updates["modified"] = original_modified
        if timestamp_updates:
            frappe.db.set_value(self.doctype, new_name, timestamp_updates, update_modified=False)

        return zendesk_id, new_name

    # ------------------------------------------------------------------
    # Source comment
    # ------------------------------------------------------------------

    def _add_source_comment(self, ticket_name: str, zendesk_id: str) -> None:
        """Add an internal comment on the ticket recording the original Zendesk ticket ID."""
        comment = {
            "name": self._get_hash(),
            "doctype": "HD Ticket Comment",
            "modified_by": session.user,
            "owner": session.user,
            "content": f"<p>Migrated from Zendesk ticket <strong>#{zendesk_id}</strong></p>",
            "creation": now_datetime(),
            "modified": now_datetime(),
            "commented_by": session.user,
            "reference_ticket": ticket_name,
        }
        self.bulk_insert([comment], doctype="HD Ticket Comment")

    # ------------------------------------------------------------------
    # Per-ticket doc builder (no side-effects, no add_communication call)
    # ------------------------------------------------------------------

    def _build_single_ticket_docs(
        self,
        doc: dict,
        rating_map: dict,
        matrix_map: dict,
    ) -> tuple[dict, dict | None, str, str | None]:
        """
        Build frappe_doc and triage_doc for one ticket without any DB writes.

        frappe_doc does NOT have a 'name' key — Frappe will auto-assign the ID.
        triage_doc (only with helpdesk_extended) has no ticket yet; the caller sets it after insert.

        Returns (frappe_doc, triage_doc_or_None, zendesk_id, requester).
        """
        zendesk_id = str(doc["name"])
        ticket_rating = rating_map.get(zendesk_id)
        customer = self.get_customer(doc.get("requester"))
        assigned_to = doc.get("assignee")
        owner = doc.get("submitter") or session.user
        requester = doc.get("requester")

        triage = doc.get("_zd_triage") or {}
        fields = targets.TRIAGE_FIELDS
        triage_doc = None
        if targets.extended() and triage.get(fields["intent"]):
            triage_doc = {
                "doctype": targets.TRIAGE,
                "modified_by": session.user,
                "owner": owner,
                fields["ticket"]: None,
                fields["status"]: "Completed",
                "name": self._get_hash(),
                "docstatus": 0,
                "creation": doc.get("creation"),
                "modified": doc.get("modified"),
                **triage,
            }
            if triage_doc.get(fields["sentiment"]) in SENTIMENT_MAP:
                triage_doc[fields["sentiment"]] = SENTIMENT_MAP[triage_doc[fields["sentiment"]]][0]

        # Strip keys that must not land in frappe_doc; tags and followers are applied after insert.
        for field in (
            "name",
            "assignee",
            "submitter",
            "requester",
            "_zd_tags",
            "_zd_followers",
            "_zd_triage",
            "_zd_satisfaction",
            "_zd_status",
        ):
            doc.pop(field, None)

        frappe_doc = {
            "name": zendesk_id,  # popped (not used) in _insert_ticket_frappe_style so Frappe auto-assigns ID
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
        }

        if ticket_rating:
            rating = RATING_MAP.get(ticket_rating.get("score"))
            if rating is not None:
                frappe_doc["feedback_rating"] = rating
                frappe_doc["feedback_extra"] = f"{ticket_rating.get('reason', '')}: {ticket_rating.get('comment', '')}"

        self.apply_metric_fields(frappe_doc, matrix_map.get(zendesk_id, []))

        return frappe_doc, triage_doc, zendesk_id, requester

    # ------------------------------------------------------------------
    # Total count helper
    # ------------------------------------------------------------------

    def _count_tickets(self) -> int:
        conditions = []
        params = []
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
        with self.postgres_conn.cursor() as cur:
            cur.execute(count_query, params)
            total = cur.fetchone()[0]
        return max(0, total - self.start)

    # ------------------------------------------------------------------
    # Tags: translate Zendesk IDs to Frappe names before applying
    # ------------------------------------------------------------------

    def _apply_tags_page(self, ticket_tag_map: dict[str, list[str]], ticket_title_map: dict[str, str]):
        translated_tag = {self._zendesk_to_frappe.get(k, k): v for k, v in ticket_tag_map.items()}
        translated_title = {self._zendesk_to_frappe.get(k, k): v for k, v in ticket_title_map.items()}
        super()._apply_tags_page(translated_tag, translated_title)

    # ------------------------------------------------------------------
    # Followers: translate Zendesk IDs to Frappe names before toggling
    # ------------------------------------------------------------------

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
                    zendesk_id = str(ticket_id)
                    ticket_name = self._zendesk_to_frappe.get(zendesk_id)
                    if not ticket_name:
                        progress.update(task, advance=1)
                        continue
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

    # ------------------------------------------------------------------
    # Main migration loop
    # ------------------------------------------------------------------

    def migrate(self):
        self.migrate_status()
        self.migrate_type()

        from frappe_zendesk_helpdesk_migrator.zendesk_migration.intent import IntentMigration

        IntentMigration().run()

        # Ids from the main run were inserted without moving the sequence new ticket ids come from.
        self.advance_ticket_sequence()
        self._zendesk_to_frappe = self._load_existing_id_map()
        already_migrated = set(self._zendesk_to_frappe.keys())
        if already_migrated:
            self._logger.info("Resuming: %d tickets already in ID map, skipping.", len(already_migrated))

        page_size = self.limit or 1000
        current_start = self.start
        total = self._count_tickets()

        if self.dry_run:
            self._logger.info("Dry run — no DB changes will be made.")

        self._logger.info("Migrating %d tickets with Frappe-assigned IDs.", total)
        self._logger.info("ID map: %s", self._id_map_path)

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating tickets (Frappe-style)...", total=total)

            while True:
                data = list(self.get_data(start=current_start, limit=page_size))
                if not data:
                    break

                raw_ticket_ids = [str(doc["name"]) for doc in data]
                comment_map = self.get_comments_for_tickets(raw_ticket_ids)
                matrix_map = self.get_matrix_for_tickets(raw_ticket_ids)
                rating_map = self.get_scores_for_tickets(raw_ticket_ids)
                notification_map = self.get_notifications_for_tickets(raw_ticket_ids)

                for doc in data:
                    zendesk_id = str(doc["name"])

                    if zendesk_id in already_migrated:
                        progress.update(task, advance=1)
                        continue

                    if self.dry_run:
                        self._logger.info("[Dry Run] Would migrate Zendesk ticket #%s", zendesk_id)
                        progress.update(task, advance=1)
                        continue

                    frappe_doc, triage_doc, zendesk_id, requester = self._build_single_ticket_docs(
                        doc, rating_map, matrix_map
                    )

                    try:
                        self._logger.info("Inserting Zendesk ticket #%s ...", zendesk_id)
                        zendesk_id, new_name = self._insert_ticket_frappe_style(frappe_doc)
                        self._logger.info("  → Frappe ticket #%s created (Zendesk #%s)", new_name, zendesk_id)

                        self._log_id_mapping(zendesk_id, new_name)
                        self._add_source_comment(new_name, zendesk_id)

                        comments = comment_map.get(zendesk_id, [])
                        self._logger.info("  → Adding %d communication(s) for Frappe #%s", len(comments), new_name)
                        self.add_communication(
                            comments,
                            new_name,
                            frappe_doc.get("subject", ""),
                            requester,
                            notification_map.get(zendesk_id, []),
                        )

                        if triage_doc:
                            triage_doc[targets.TRIAGE_FIELDS["ticket"]] = new_name
                            self.ensure_intents({triage_doc[targets.TRIAGE_FIELDS["intent"]]})
                            self.bulk_insert([triage_doc], doctype=targets.TRIAGE)
                            self._logger.info("  → AI triage doc inserted for Frappe #%s", new_name)

                        db.commit()  # nosemgrep
                        self._logger.info("  ✓ Committed Zendesk #%s → Frappe #%s", zendesk_id, new_name)

                    except Exception as e:
                        self._logger.error("Failed to migrate Zendesk ticket #%s: %s", zendesk_id, e)
                        db.rollback()

                    progress.update(task, advance=1)

                if len(data) < page_size:
                    break

                current_start += page_size

        self.add_tags(apply_filters=True)
        self.add_follower(apply_filters=True)

        self._logger.info("Migration complete.")
        self._logger.info("Zendesk→Frappe ID map saved to: %s", self._id_map_path)
