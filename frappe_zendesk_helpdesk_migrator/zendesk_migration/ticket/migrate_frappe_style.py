"""Ticket migration with Frappe-assigned ticket ids, for sites whose ticket ids conflict with Zendesk's.

migrate.py names each ticket by its Zendesk id. This migrator calls frappe.get_doc().insert() instead, so
Frappe assigns the next sequential id and no insert collides with a ticket already on the site.

Every migrated ticket gets a new Frappe-assigned id and an internal comment that names the source Zendesk
ticket. The Zendesk to Frappe id mapping is appended to a JSONL file. Communications, HD Ticket Comments
and attachment Files are still bulk-inserted for speed. With helpdesk_extended, the AI triage is written
on the ticket itself.

The run is resumable. Tickets already in the JSONL file are skipped.
"""

import json
import os
from datetime import datetime

import frappe
from frappe import db, session
from frappe.utils import get_site_path, now_datetime
from rich.progress import Progress

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets

from .migrate import RATING_MAP, TicketMigration, triage_fields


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
        """Load the Zendesk to Frappe id mappings logged by earlier runs, so the run can resume."""
        mapping: dict[str, str] = {}
        if not os.path.exists(self._id_map_path):
            return mapping
        with open(self._id_map_path) as id_map_file:  # nosemgrep
            for line in id_map_file:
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
        """Append one Zendesk to Frappe id mapping to the JSONL file."""
        entry = {
            "zendesk_id": zendesk_id,
            "frappe_name": frappe_name,
            "migrated_at": datetime.utcnow().isoformat(),
        }
        with open(self._id_map_path, "a") as id_map_file:  # nosemgrep
            id_map_file.write(json.dumps(entry) + "\n")
        self._zendesk_to_frappe[zendesk_id] = frappe_name

    # ------------------------------------------------------------------
    # Ticket insertion
    # ------------------------------------------------------------------

    def _insert_ticket_frappe_style(self, frappe_doc: dict) -> tuple[str, str]:
        """Insert one ticket with frappe.get_doc().insert() and return (zendesk_id, new_frappe_name).

        'name' is removed from frappe_doc so Frappe assigns the next sequential id. Frappe's insert()
        overwrites creation and modified with the current time, so they are removed before the insert
        and set again afterwards with db.set_value.
        """
        zendesk_id = str(frappe_doc.pop("name"))
        original_creation = frappe_doc.pop("creation", None)
        original_modified = frappe_doc.pop("modified", None)

        doc = frappe.get_doc({**frappe_doc, "doctype": self.doctype})
        doc.flags.ignore_validate = True
        doc.flags.ignore_mandatory = True
        doc.flags.ignore_links = True
        # after_insert calls create_communication_via_contact, which leads to a Communication.save() that
        # calls frappe.get_doc("HD Ticket", name) before the row is committed and raises DoesNotExistError.
        # It is disabled for this one document.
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
        """Add an internal comment on the ticket that records the source Zendesk ticket id."""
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
    # Per-ticket document builder
    # ------------------------------------------------------------------

    def _build_single_ticket_docs(
        self,
        doc: dict,
        rating_map: dict,
        matrix_map: dict,
    ) -> tuple[dict, str, str | None]:
        """Build the HD Ticket document for one ticket, without writing to the database.

        frappe_doc carries the Zendesk id as 'name', which _insert_ticket_frappe_style removes so that
        Frappe assigns the id. With helpdesk_extended it carries the ticket's AI triage fields.

        Returns (frappe_doc, zendesk_id, requester).
        """
        zendesk_id = str(doc["name"])
        ticket_rating = rating_map.get(zendesk_id)
        customer = self.get_customer(doc.get("requester"))
        assigned_to = doc.get("assignee")
        owner = doc.get("submitter") or session.user
        requester = doc.get("requester")

        triage = triage_fields(doc.get("_zd_triage") or {}) if targets.extended() else {}

        # These keys must not reach frappe_doc. Tags and followers are applied after the insert.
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
            # _insert_ticket_frappe_style pops the name so that Frappe assigns the id.
            "name": zendesk_id,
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
            **triage,
        }

        if ticket_rating:
            rating = RATING_MAP.get(ticket_rating.get("score"))
            if rating is not None:
                frappe_doc["feedback_rating"] = rating
                frappe_doc["feedback_extra"] = f"{ticket_rating.get('reason', '')}: {ticket_rating.get('comment', '')}"

        self.apply_metric_fields(frappe_doc, matrix_map.get(zendesk_id, []))

        return frappe_doc, zendesk_id, requester

    # ------------------------------------------------------------------
    # Total count helper
    # ------------------------------------------------------------------

    def _count_tickets(self) -> int:
        total = self._count_source_tickets(*self._status_and_date_filters())
        return max(0, total - self.start)

    # ------------------------------------------------------------------
    # Tags and followers: translate Zendesk ids to Frappe names
    # ------------------------------------------------------------------

    def _apply_tags_page(self, ticket_tag_map: dict[str, list[str]], ticket_title_map: dict[str, str]):
        translated_tags = {
            self._zendesk_to_frappe.get(zendesk_id, zendesk_id): tags for zendesk_id, tags in ticket_tag_map.items()
        }
        translated_titles = {
            self._zendesk_to_frappe.get(zendesk_id, zendesk_id): title for zendesk_id, title in ticket_title_map.items()
        }
        super()._apply_tags_page(translated_tags, translated_titles)

    def _follower_ticket_name(self, ticket_id) -> str | None:
        """The Frappe name of a migrated Zendesk ticket. Tickets missing from the id map are skipped."""
        return self._zendesk_to_frappe.get(str(ticket_id))

    # ------------------------------------------------------------------
    # Main migration loop
    # ------------------------------------------------------------------

    def migrate(self):
        self.migrate_status()
        self.migrate_type()

        from frappe_zendesk_helpdesk_migrator.zendesk_migration.intent import IntentMigration

        IntentMigration(dry_run=self.dry_run).run()

        # Tickets loaded by `ticket run` were inserted under their own ids, which does not move the
        # sequence that new ticket ids come from.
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

                    frappe_doc, zendesk_id, requester = self._build_single_ticket_docs(doc, rating_map, matrix_map)
                    self.ensure_intents({frappe_doc.get(targets.TRIAGE_FIELDS["intent"])} - {None})

                    try:
                        self._logger.info("Inserting Zendesk ticket #%s ...", zendesk_id)
                        zendesk_id, new_name = self._insert_ticket_frappe_style(frappe_doc)
                        self._logger.info("  → Frappe ticket #%s created (Zendesk #%s)", new_name, zendesk_id)

                        self._add_source_comment(new_name, zendesk_id)

                        comments = comment_map.get(zendesk_id, [])
                        self._logger.info("  → Adding %d communication(s) for Frappe #%s", len(comments), new_name)
                        rows, url_attachments = self.build_communications(
                            comments,
                            new_name,
                            frappe_doc.get("subject", ""),
                            requester,
                            notification_map.get(zendesk_id, []),
                        )
                        self.insert_communications(rows)

                        # The ticket and its comments commit together, and only a committed ticket is recorded
                        # as migrated, so a failure rolls the whole ticket back and a later run retries it.
                        db.commit()  # nosemgrep
                        self._log_id_mapping(zendesk_id, new_name)
                        self._logger.info("  ✓ Committed Zendesk #%s → Frappe #%s", zendesk_id, new_name)
                        self.save_url_attachments(url_attachments)

                    except Exception as error:
                        self._logger.error("Failed to migrate Zendesk ticket #%s: %s", zendesk_id, error)
                        db.rollback()

                    progress.update(task, advance=1)

                if len(data) < page_size:
                    break

                current_start += page_size

        self.add_tags(apply_filters=True)
        self.add_follower(apply_filters=True)

        self._logger.info("Migration complete.")
        self._logger.info("Zendesk→Frappe ID map saved to: %s", self._id_map_path)
