"""Ticket migration with Frappe-assigned ticket ids, for sites whose ticket ids conflict with Zendesk's.

migrate.py names each ticket by its Zendesk id. This migrator calls frappe.get_doc().insert() instead, so
Frappe assigns the next sequential id and no insert collides with a ticket already on the site.

Every migrated ticket gets a new Frappe-assigned id and an internal comment that names the source Zendesk
ticket. The Zendesk to Frappe id mapping is appended to a JSONL file. Communications, Comments
and attachment Files are still bulk-inserted for speed. With frappe_helpdesk_essentials, the AI triage is written
on the ticket itself.

The run is resumable. Tickets already in the JSONL file are skipped.
"""

import json
import os
from datetime import UTC, datetime

import frappe
from frappe import db, session
from frappe.utils import get_site_path, now_datetime
from rich.progress import Progress

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.base import NOTE, insert_ignore, note_row
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import requester_email

from .migrate import RATING_MAP, TicketMigration, feedback_text, triage_fields

ID_MAP_FILENAME = "zendesk_ticket_id_map.jsonl"


def load_id_map(path: str | None = None) -> dict[str, str]:
    """The Zendesk to Frappe ticket names that `ticket run-missing` logged, from *path* or the default file."""
    path = path or os.path.join(get_site_path(), ID_MAP_FILENAME)
    mapping: dict[str, str] = {}
    if not os.path.exists(path):
        return mapping
    with open(path) as id_map_file:  # nosemgrep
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


class TicketFrappeStyleMigration(TicketMigration):
    """Migrates Zendesk tickets with Frappe-assigned IDs to avoid production ID conflicts."""

    def __init__(self, **kwargs):
        kwargs.setdefault("id_map_filename", ID_MAP_FILENAME)
        super().__init__(**kwargs)
        self._id_map_path = os.path.join(get_site_path(), self.id_map_filename)
        self._zendesk_to_frappe: dict[str, str] = {}

    def _load_existing_id_map(self) -> dict[str, str]:
        """Load the Zendesk to Frappe id mappings logged by earlier runs, so the run can resume."""
        return load_id_map(self._id_map_path)

    def _recover_committed_ticket(self, zendesk_id: str) -> str | None:
        """The Frappe name of a ticket an earlier run committed but stopped before logging, else None.

        The source comment is committed with its ticket and named by the Zendesk id, so it finds the ticket.
        A recovered mapping is logged, and the ticket is not inserted a second time.
        """
        frappe_name = db.get_value(NOTE, self.deterministic_name("source", zendesk_id), "reference_name")
        if not frappe_name:
            return None
        if not self.dry_run:
            self._log_id_mapping(zendesk_id, str(frappe_name))
        self._logger.info("Zendesk ticket #%s was committed as Frappe #%s; recorded it.", zendesk_id, frappe_name)
        return str(frappe_name)

    def _log_id_mapping(self, zendesk_id: str, frappe_name: str) -> None:
        """Append one Zendesk to Frappe id mapping to the JSONL file."""
        entry = {
            "zendesk_id": zendesk_id,
            "frappe_name": frappe_name,
            "migrated_at": datetime.now(UTC).isoformat(),
        }
        with open(self._id_map_path, "a") as id_map_file:  # nosemgrep
            id_map_file.write(json.dumps(entry) + "\n")
        self._zendesk_to_frappe[zendesk_id] = frappe_name

    def _insert_ticket_frappe_style(self, frappe_doc: dict) -> tuple[str, str]:
        """Insert one ticket with frappe.get_doc().insert() and return (zendesk_id, new_frappe_name).

        'name' is removed from frappe_doc so Frappe assigns the next sequential id. Frappe's insert()
        overwrites creation, modified and owner, and Helpdesk's own insert sets a new ticket's status, so they are
        set again afterwards with db.set_value. The assignee gets their ToDo as `ticket run` writes it.
        """
        zendesk_id = str(frappe_doc.pop("name"))
        original_creation = frappe_doc.pop("creation", None)
        original_modified = frappe_doc.pop("modified", None)
        original_owner = frappe_doc.get("owner")
        assigned = json.loads(frappe_doc.get("_assign") or "[]")

        doc = frappe.get_doc({**frappe_doc, "doctype": self.doctype})
        doc.flags.ignore_validate = True
        doc.flags.ignore_mandatory = True
        doc.flags.ignore_links = True
        # after_insert calls create_communication_via_contact, which leads to a Communication.save() that
        # calls frappe.get_doc("HD Ticket", name) before the row is committed and raises DoesNotExistError.
        # It is disabled for this one document.
        doc.create_communication_via_contact = lambda *_, **__: None
        # Helpdesk sends the requester an acknowledgement email for a new ticket unless initial_sync is set.
        # A migrated ticket is not a new request.
        # Frappe's assignment rules skip what a patch writes. A migrated ticket keeps its Zendesk assignee, and must
        # not be handed to a team's rotation, which would also notify the agent.
        initial_sync, in_patch = frappe.flags.initial_sync, frappe.flags.in_patch
        frappe.flags.initial_sync = frappe.flags.in_patch = True
        try:
            doc.insert(ignore_permissions=True)
        finally:
            frappe.flags.initial_sync, frappe.flags.in_patch = initial_sync, in_patch

        new_name = str(doc.name)
        times = {"creation": original_creation, "modified": original_modified}
        if assigned and (todo := self.get_assignee_doc(assigned[0], new_name, times)):
            self.bulk_insert([todo], doctype="ToDo")

        # Frappe's insert keeps neither the status Helpdesk sets nor the assignee list, so both are written as
        # `ticket run` writes them.
        timestamp_updates: dict = {
            field: frappe_doc[field] for field in ("status", "status_category", "_assign") if frappe_doc.get(field)
        }
        if original_creation:
            timestamp_updates["creation"] = original_creation
        if original_modified:
            timestamp_updates["modified"] = original_modified
        if original_owner:
            timestamp_updates["owner"] = original_owner
        if timestamp_updates:
            frappe.db.set_value(self.doctype, new_name, timestamp_updates, update_modified=False)

        return zendesk_id, new_name

    def insert_communications(self, rows: dict[str, list[dict]]) -> None:
        """Insert one ticket's Communications, notes and Files, and raise on any failure.

        The ticket and its rows then roll back together and a later run retries it, rather than committing the
        ticket without the rows that failed, which no later run would add."""
        for doctype in ("Communication", NOTE, "File"):
            if batch := rows.get(doctype):
                fields = sorted({key for record in batch for key in record if key != "doctype"})
                insert_ignore(doctype, fields, [[record.get(field) for field in fields] for record in batch])

    def _add_source_comment(self, ticket_name: str, zendesk_id: str) -> None:
        """Add an internal comment on the ticket that records the source Zendesk ticket id."""
        comment = note_row(
            # Named by the Zendesk id, so a run that stopped before logging the id mapping finds the ticket.
            self.deterministic_name("source", zendesk_id),
            ticket_name,
            session.user,
            frappe.utils.get_fullname(session.user),
            f"<p>Migrated from Zendesk ticket <strong>#{zendesk_id}</strong></p>",
            now_datetime(),
        )
        self.bulk_insert([comment], doctype=NOTE)

    def _build_single_ticket_docs(
        self,
        doc: dict,
        rating_map: dict,
        matrix_map: dict,
        comments: list[dict] | None = None,
    ) -> dict:
        """Build the HD Ticket document for one ticket, without writing to the database.

        frappe_doc carries the Zendesk id as 'name', which _insert_ticket_frappe_style removes so that
        Frappe assigns the id. With frappe_helpdesk_essentials it carries the ticket's AI triage fields and its
        extended timestamps, as `ticket run` writes them.
        """
        zendesk_id = str(doc["name"])
        ticket_rating = rating_map.get(zendesk_id)
        customer = self.get_customer(doc.get("requester"))
        assigned_to = doc.get("assignee")
        owner = doc.get("submitter") or session.user
        requester = doc.get("requester")
        requester_id = doc.get("_zd_requester_id")

        triage = triage_fields(doc.get("_zd_triage") or {}) if targets.extended() else {}
        satisfaction = doc.get("_zd_satisfaction")
        zendesk_status = doc.get("_zd_status")

        # These keys must not reach frappe_doc. Tags and followers are applied after the insert.
        for field in (
            "name",
            "assignee",
            "submitter",
            "requester",
            "_zd_requester_id",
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
            "raised_by": requester_email(requester, requester_id),
            "_assign": json.dumps([assigned_to]) if assigned_to else None,
            "last_customer_response": self.last_customer_response(comments or []),
            **triage,
        }

        if ticket_rating:
            rating = RATING_MAP.get(ticket_rating.get("score"))
            if rating is not None:
                frappe_doc["feedback_rating"] = rating
                frappe_doc["feedback_extra"] = feedback_text(ticket_rating)

        self.apply_metric_fields(frappe_doc, matrix_map.get(zendesk_id, []))
        if self._extended:
            self.apply_extended_timestamps(
                frappe_doc, matrix_map.get(zendesk_id, []), zendesk_status, satisfaction, ticket_rating
            )

        return frappe_doc

    def _count_tickets(self) -> int:
        total = self._count_source_tickets(*self._status_and_date_filters())
        return max(0, total - self.start)

    def _apply_tags_page(self, ticket_tag_map: dict[str, list[str]], ticket_title_map: dict[str, str]):
        """Tag the migrated tickets by their Frappe names. Tickets missing from the id map are skipped: on a
        site whose ticket ids collide, a ticket named by the Zendesk id is another ticket."""
        mapping = self._zendesk_to_frappe
        translated_tags = {
            mapping[zendesk_id]: tags for zendesk_id, tags in ticket_tag_map.items() if zendesk_id in mapping
        }
        translated_titles = {
            mapping[zendesk_id]: title for zendesk_id, title in ticket_title_map.items() if zendesk_id in mapping
        }
        super()._apply_tags_page(translated_tags, translated_titles)

    def _follower_ticket_name(self, ticket_id) -> str | None:
        """The Frappe name of a migrated Zendesk ticket. Tickets missing from the id map are skipped."""
        return self._zendesk_to_frappe.get(str(ticket_id))

    def migrate(self):
        self.migrate_status()
        self.migrate_type()

        from zendesk_to_frappe_helpdesk.zendesk_migration.intent import IntentMigration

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
            self._logger.info("Dry run: nothing is written.")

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

                    if zendesk_id in already_migrated or self._recover_committed_ticket(zendesk_id):
                        progress.update(task, advance=1)
                        continue

                    if self.dry_run:
                        self._logger.info("[Dry Run] Would migrate Zendesk ticket #%s", zendesk_id)
                        progress.update(task, advance=1)
                        continue

                    frappe_doc = self._build_single_ticket_docs(
                        doc, rating_map, matrix_map, comment_map.get(zendesk_id, [])
                    )
                    self.ensure_intents({frappe_doc.get(targets.TRIAGE_FIELDS["intent"])} - {None})
                    self.ensure_ticket_types({frappe_doc.get("ticket_type")} - {None, ""})
                    self.ensure_options([frappe_doc])

                    try:
                        self._logger.info("Inserting Zendesk ticket #%s ...", zendesk_id)
                        zendesk_id, new_name = self._insert_ticket_frappe_style(frappe_doc)
                        self._logger.debug("Ticket %s created for Zendesk ticket %s", new_name, zendesk_id)

                        self._add_source_comment(new_name, zendesk_id)

                        comments = comment_map.get(zendesk_id, [])
                        self._logger.debug("Adding %d communications to ticket %s", len(comments), new_name)
                        rows, url_attachments = self.build_communications(
                            comments, new_name, frappe_doc.get("subject", ""), notification_map.get(zendesk_id, [])
                        )
                        self.insert_communications(rows)

                        # The ticket and its comments commit together, and only a committed ticket is recorded
                        # as migrated, so a failure rolls the whole ticket back and a later run retries it.
                        db.commit()  # nosemgrep
                        self._log_id_mapping(zendesk_id, new_name)
                        self._logger.debug("Committed Zendesk ticket %s as ticket %s", zendesk_id, new_name)
                        self.save_url_attachments(url_attachments)

                    except Exception as error:
                        self._logger.error("Failed to migrate Zendesk ticket #%s: %s", zendesk_id, error)
                        db.rollback()

                    progress.update(task, advance=1)

                if len(data) < page_size:
                    break

                current_start += page_size

        self.add_tags()
        self.add_follower()

        self._logger.info("Migration complete.")
        self._logger.info("Zendesk to Helpdesk ticket ID map saved to %s", self._id_map_path)
