"""Step tests: the ticket migration and its re-run, collision, backfill and clean paths, against the dummy export."""

import json
import logging
import os
from collections import defaultdict

import frappe

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.base import NOTE, NOTE_FILTERS
from zendesk_to_frappe_helpdesk.zendesk_migration.intent import SENTIMENT_MAP
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import active_profile, defaults
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket import clean_ticket_data
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.constant import (
    CUSTOMER_PORTAL_CHANNELS,
    INTENT_CONFIDENCE_MAP,
    LANGUAGE_CONFIDENCE_MAP,
    LANGUAGE_MAP,
    SENTIMENT_CONFIDENCE_MAP,
)
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import RATING_MAP, TicketMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate_frappe_style import TicketFrappeStyleMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import placeholder_email, requester_email, ticket_subject

from .test_step_rules import LogCapture
from .utils import (
    StepTestCase,
    clean_tickets,
    count,
    ensure_people,
    extended_or_skip,
    local,
    mismatches,
    norm,
    table_indexes,
)

RUN_MISSING_STATUS = "hold"
COLLISION_CREATION = "2000-01-01 00:00:00"
TICKET_SIDE = {
    "HD Ticket": {},
    "Communication": {"reference_doctype": "HD Ticket"},
    NOTE: NOTE_FILTERS,
    "File": {"attached_to_doctype": ["in", ["HD Ticket", "Communication", NOTE]]},
    "Tag Link": {"document_type": "HD Ticket"},
    "Document Follow": {"ref_doctype": "HD Ticket"},
    "ToDo": {"reference_type": "HD Ticket"},
}

# What Zendesk's own values become, as default.yaml has them. The dummy profile keeps them.
STATUS_MAP, PRIORITY_MAP, TICKET_TYPE_MAP = defaults().status_map, defaults().priority_map, defaults().type_map


def reset_ticket_sequence():
    """Put HD Ticket's id sequence back where a fresh site has it, which deleting tickets does not do.

    MariaDB's SETVAL never moves a sequence backwards, so this restarts it.
    """
    if frappe.db.sql(
        "SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'hd_ticket_id_seq'"
    ):
        frappe.db.sql_ddl("ALTER SEQUENCE `hd_ticket_id_seq` RESTART WITH 2")
    else:  # Stock Helpdesk names tickets with a naming series that has no prefix.
        frappe.db.sql("UPDATE `tabSeries` SET current = 1 WHERE name = ''")
        frappe.db.commit()


def ticket_side_counts():
    return {doctype: count(doctype, filters) for doctype, filters in TICKET_SIDE.items()}


def migrate_tickets(case_cls, **kwargs):
    kwargs.setdefault("post_load", False)
    return case_cls.run_step(TicketMigration, save_files_from_url=False, **kwargs)


def capture_logs():
    capture = LogCapture()
    logging.getLogger("zendesk_to_frappe_helpdesk").addHandler(capture)
    return capture


def release_logs(capture):
    logging.getLogger("zendesk_to_frappe_helpdesk").removeHandler(capture)
    return "\n".join(capture.messages)


class TestTicketStep(StepTestCase):
    """One run over every ticket of the dummy export, then each table checked against the source."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ensure_people(cls.src)
        clean_tickets()
        reset_ticket_sequence()
        cls.indexes_before = {
            doctype: table_indexes(doctype) for doctype in ("HD Ticket", "Communication", "File", "Tag Link")
        }
        cls.errors = migrate_tickets(cls)

        src = cls.src
        cls.tickets = {ticket["id"]: ticket for ticket in src.rows("SELECT * FROM {tickets} ORDER BY id")}
        cls.comments = defaultdict(list)
        for comment in src.rows(
            "SELECT id, ticket_id, public, author_id, created_at, via, attachments FROM {comments} "
            "ORDER BY ticket_id, created_at, id"
        ):
            cls.comments[comment["ticket_id"]].append(comment)
        cls.metrics = defaultdict(list)
        for event in src.rows(
            "SELECT ticket_id, metric, type, time FROM {metrics} "
            "WHERE metric IN ('reply_time', 'resolution_time') ORDER BY ticket_id, time"
        ):
            cls.metrics[event["ticket_id"]].append(event)
        cls.target = {
            int(row.name): row
            for row in frappe.db.sql(
                """SELECT t.*, c.email_id AS customer_user FROM `tabHD Ticket` t
                LEFT JOIN `tabHD Customer` c ON c.name = t.customer""",
                as_dict=True,
            )
        }

    def fulfils(self, ticket_id, metric):
        return [
            event
            for event in self.metrics.get(ticket_id, [])
            if event["metric"] == metric and event["type"] == "fulfill"
        ]

    def test_no_errors_logged(self):
        """No error is logged, so no bulk insert fell back to row-by-row inserts either."""
        self.assertEqual(self.errors, 0)

    def test_every_ticket_keeps_its_zendesk_id_and_subject(self):
        """No Zendesk ticket is shadowed by another ticket with its id."""
        self.assertEqual(set(self.target), set(self.tickets))
        shadowed = [
            ticket_id
            for ticket_id, ticket in self.tickets.items()
            if norm(self.target[ticket_id].subject) != norm((ticket["subject"] or "")[:140])
        ]
        self.assertEqual(shadowed, [])

    def test_mapped_fields(self):
        scores = {score["ticket_id"]: score for score in self.src.rows("SELECT * FROM {scores}")}
        expected = {}
        category_field = active_profile().category_field
        for ticket_id, ticket in self.tickets.items():
            created = local(ticket["created_at"])
            status = STATUS_MAP.get(ticket["status"] or "", ("Open", "Open"))
            # The profile's category field sets the type. Without a value, the ticket keeps Zendesk's own type.
            category = next(
                (
                    field["value"]
                    for field in ticket["custom_fields"] or []
                    if str(field["id"]) == category_field and field["value"]
                ),
                None,
            )
            requester = self.src.user_email(ticket["requester_id"])
            assignee = self.src.agent_user(ticket["assignee_id"])
            rating = scores.get(ticket_id)
            score = RATING_MAP.get(rating["score"]) if rating else None
            expected[ticket_id] = {
                "subject": ticket_subject(ticket["subject"], ticket["description"]),
                "creation": created,
                "opening_date": created.date(),
                # The column keeps whole seconds, so sub-second precision of the opening time does not matter.
                "opening_time": created.time().replace(microsecond=0),
                "resolution_by": local(ticket["due_at"]),
                "ticket_type": category.replace("_", " ").title()
                if category
                else TICKET_TYPE_MAP.get(ticket["type"] or ""),
                "status": status[0],
                "status_category": status[1],
                "priority": PRIORITY_MAP.get(ticket["priority"] or ""),
                "via_customer_portal": 1 if (ticket["via"] or {}).get("channel", "") in CUSTOMER_PORTAL_CHANNELS else 0,
                "agent_group": self.src.groups.get(ticket["group_id"]) if ticket["group_id"] else None,
                "owner": self.src.user_email(ticket["submitter_id"]) or "Administrator",
                "raised_by": requester_email(requester, ticket["requester_id"]),
                "customer_user": requester if requester in self.src.customer_users else None,
                "contact": requester if requester in self.src.customer_users else None,
                "_assign": json.dumps([assignee]) if assignee else None,
                "summary": self.src.custom_field_values(ticket).get("standard::ticket_summary"),
                "feedback_rating": score,
                "feedback_extra": ": ".join(str(part) for part in (rating.get("reason"), rating.get("comment")) if part)
                if score is not None
                else None,
            }
        self.assertEqual(mismatches(expected, self.target), {})

    def test_last_agent_response_comes_from_fulfil_events(self):
        expected = {}
        for ticket_id in self.tickets:
            fulfils = self.fulfils(ticket_id, "reply_time")
            expected[ticket_id] = {"last_agent_response": local(fulfils[-1]["time"]) if fulfils else None}
        self.assertEqual(mismatches(expected, self.target), {})

    def test_resolved_tickets_carry_resolution_datetime_and_seconds(self):
        """As in Helpdesk, only resolved tickets keep resolution fields."""
        expected, actual = {}, {}
        for ticket_id, ticket in self.tickets.items():
            fulfils = self.fulfils(ticket_id, "resolution_time")
            resolved = STATUS_MAP.get(ticket["status"] or "", ("Open", "Open"))[1] == "Resolved"
            resolved_at = local(fulfils[-1]["time"]) if fulfils and resolved else None
            expected[ticket_id] = {
                "resolution_date": resolved_at,
                "resolution_time": round((resolved_at - local(ticket["created_at"])).total_seconds())
                if resolved_at
                else None,
            }
            row = self.target[ticket_id]
            seconds = row.resolution_time
            actual[ticket_id] = {
                "resolution_date": row.resolution_date,
                "resolution_time": round(seconds) if seconds is not None else None,
            }
        self.assertEqual(mismatches(expected, actual), {})

    def test_derived_fields_and_assignment_todos(self):
        todos = {
            (int(todo.reference_name), todo.allocated_to): todo.status
            for todo in frappe.get_all(
                "ToDo", {"reference_type": "HD Ticket"}, ["reference_name", "allocated_to", "status"]
            )
        }
        expected, actual = {}, {}
        for ticket_id, ticket in self.tickets.items():
            replies = self.fulfils(ticket_id, "reply_time")
            customer_comments = [
                comment["created_at"]
                for comment in self.comments.get(ticket_id, [])
                if comment["public"] and comment["author_id"] not in self.src.agent_ids
            ]
            assignee = self.src.agent_user(ticket["assignee_id"])
            row = self.target[ticket_id]
            expected[ticket_id] = {
                "first_responded_on": local(replies[0]["time"]) if replies else None,
                "last_customer_response": local(max(customer_comments)) if customer_comments else None,
                "assignment_todo": "Open" if assignee else None,
            }
            actual[ticket_id] = {
                "first_responded_on": row.first_responded_on,
                "last_customer_response": row.last_customer_response,
                "assignment_todo": todos.get((ticket_id, assignee)) if assignee else None,
            }
        self.assertEqual(mismatches(expected, actual), {})
        self.assertEqual(
            count("ToDo", {"reference_type": "HD Ticket"}),
            sum(1 for fields in expected.values() if fields["assignment_todo"]),
        )

    def test_tags_become_user_tags_and_tag_links(self):
        links = defaultdict(set)
        for link in frappe.get_all("Tag Link", {"document_type": "HD Ticket"}, ["document_name", "tag"]):
            links[int(link.document_name)].add(link.tag)
        wrong = []
        for ticket_id, ticket in self.tickets.items():
            tags = {tag for tag in (ticket["tags"] or []) if tag}
            user_tags = {tag for tag in (self.target[ticket_id]._user_tags or "").split(",") if tag}
            if links.get(ticket_id, set()) != tags or user_tags != tags:
                wrong.append(ticket_id)
        self.assertEqual(wrong, [])
        self.assertEqual(
            sum(len(tags) for tags in links.values()),
            sum(len({tag for tag in (ticket["tags"] or []) if tag}) for ticket in self.tickets.values()),
        )

    def test_followers_become_document_follows_and_liked_by(self):
        follows = defaultdict(set)
        for follow in frappe.get_all("Document Follow", {"ref_doctype": "HD Ticket"}, ["ref_docname", "user"]):
            follows[int(follow.ref_docname)].add(follow.user)
        wrong = []
        for ticket_id, ticket in self.tickets.items():
            users = {
                user
                for user in (self.src.agent_user(follower_id) for follower_id in ticket["follower_ids"] or [])
                if user
            }
            liked = set(json.loads(self.target[ticket_id]._liked_by or "[]"))
            if follows.get(ticket_id, set()) != users or liked != users:
                wrong.append(ticket_id)
        self.assertEqual(wrong, [])

    def test_public_comments_are_communications_and_internal_ones_notes(self):
        notifications = {}
        for notification in self.src.rows(
            "SELECT comment_id, message_id FROM {notifications} ORDER BY comment_id, notification_id"
        ):
            notifications.setdefault(notification["comment_id"], notification["message_id"])
        communications = {
            row.name: row for row in frappe.get_all("Communication", {"reference_doctype": "HD Ticket"}, ["*"])
        }
        notes = {row.name: row for row in frappe.get_all(NOTE, NOTE_FILTERS, ["*"])}
        expected, actual = {}, {}
        for comments in self.comments.values():
            for comment in comments:
                comment_id = str(comment["id"])
                author = self.src.user_email(comment["author_id"])
                if comment["public"]:
                    expected[comment_id] = {
                        "in": "Communication",
                        "reference": f"HD Ticket/{comment['ticket_id']}",
                        "date": local(comment["created_at"]),
                        "sent_or_received": "Sent" if author in self.src.agent_users else "Received",
                        "message_id": notifications.get(comment["id"]),
                        # Authors without an email get a placeholder sender.
                        "sender": ((comment["via"] or {}).get("source", {}).get("from", {}) or {}).get("address")
                        or author
                        or placeholder_email(comment["author_id"]),
                    }
                    row = communications.get(comment_id)
                    actual[comment_id] = row and {
                        "in": "Communication",
                        "reference": f"{row.reference_doctype}/{row.reference_name}",
                        "date": row.communication_date,
                        "sent_or_received": row.sent_or_received,
                        "message_id": row.message_id,
                        "sender": row.sender,
                    }
                else:
                    expected[comment_id] = {
                        "in": NOTE,
                        "reference": f"HD Ticket/{comment['ticket_id']}",
                        "date": local(comment["created_at"]),
                        "by": author,
                    }
                    row = notes.get(comment_id)
                    actual[comment_id] = row and {
                        "in": NOTE,
                        "reference": f"{row.reference_doctype}/{row.reference_name}",
                        "date": row.creation,
                        "by": row.comment_email,
                    }
                actual[comment_id] = actual[comment_id] or {}
        self.assertEqual(mismatches(expected, actual), {})
        self.assertEqual(len(communications), self.src.value("SELECT COUNT(*) FROM {comments} WHERE public"))
        self.assertEqual(
            len(notes), self.src.value("SELECT COUNT(*) FROM {comments} WHERE NOT COALESCE(public, false)")
        )

    def test_every_communication_has_a_sender(self):
        self.assertEqual(count("Communication", {"reference_doctype": "HD Ticket", "sender": ["in", ["", None]]}), 0)
        self.assertEqual(count("Communication", {"reference_doctype": "HD Ticket", "sender": ["is", "not set"]}), 0)

    def test_each_attachment_has_a_file_on_its_comment(self):
        """Each attachment gets one File, attached to its comment."""
        rows = self.src.rows(
            "SELECT COALESCE(public, false) AS public, COUNT(*) AS n FROM {comments}, "
            "jsonb_array_elements(COALESCE(attachments, '[]'::jsonb)) GROUP BY 1"
        )
        by_public = {row["public"]: row["n"] for row in rows}
        expected = {
            "Communication": by_public.get(True, 0),
            NOTE: by_public.get(False, 0),
            "HD Ticket": 0,  # No ticket copies are made by default.
        }
        self.assertEqual({doctype: count("File", {"attached_to_doctype": doctype}) for doctype in expected}, expected)

    def test_helpdesk_shows_every_message_and_note_on_the_ticket(self):
        """Helpdesk's ticket timeline lists each migrated email and internal note."""
        from frappe.desk.form.activity import get_activity_timeline

        # Tickets with an internal note, and few enough comments to fit on the timeline's first page of emails.
        tickets = [
            ticket_id
            for ticket_id, comments in self.comments.items()
            if any(not comment["public"] for comment in comments) and len(comments) <= 20
        ][:5]
        self.assertTrue(tickets)
        for ticket_id in tickets:
            shown = {activity["key"] for activity in get_activity_timeline("HD Ticket", str(ticket_id))["activities"]}
            migrated = {
                f"{'email' if comment['public'] else 'comment'}:{comment['id']}" for comment in self.comments[ticket_id]
            }
            self.assertLessEqual(migrated, shown, ticket_id)

    def test_statuses_and_types_of_the_mapping_exist(self):
        for status in {mapped[0] for mapped in STATUS_MAP.values()}:
            self.assertTrue(frappe.db.exists("HD Ticket Status", status), status)
        for ticket_type in set(TICKET_TYPE_MAP.values()):
            self.assertTrue(frappe.db.exists("HD Ticket Type", ticket_type), ticket_type)

    def intent_key(self):
        return next(
            key for key, field in targets.TRIAGE_SOURCE_FIELDS.items() if field == targets.TRIAGE_FIELDS["intent"]
        )

    def test_extended_timestamps(self):
        """frappe_helpdesk_essentials's ticket timestamps, from the ticket's last update and its metric events."""
        extended_or_skip()
        offered = {score["ticket_id"] for score in self.src.rows("SELECT ticket_id FROM {scores}")}
        expected, actual = {}, {}
        for ticket_id, ticket in self.tickets.items():
            solved = self.fulfils(ticket_id, "resolution_time")
            row = self.target[ticket_id]
            expected[ticket_id] = {
                targets.STATUS_CHANGED_ON: local(ticket["updated_at"]),
                targets.SOLVED_ON: local(solved[-1]["time"]) if solved else None,
                targets.DIRECT_CLOSED_ON: local(ticket["updated_at"])
                if ticket["status"] == "closed" and not solved
                else None,
                targets.SATISFACTION_OFFERED: int(
                    ticket_id in offered
                    or (ticket["satisfaction_rating"] or {}).get("score") in ("offered", "good", "bad")
                ),
            }
            actual[ticket_id] = {field: row.get(field) for field in expected[ticket_id]}
        self.assertEqual(mismatches(expected, actual), {})

    def test_tickets_with_an_ai_intent_hold_their_triage(self):
        extended_or_skip()
        fields = targets.TRIAGE_FIELDS
        intent_key = self.intent_key()
        triage = {ticket_id: row for ticket_id, row in self.target.items() if row.get(fields["status"])}
        expected = {}
        for ticket_id, ticket in self.tickets.items():
            values = self.src.custom_field_values(ticket)
            if not values.get(intent_key):
                continue
            row = {fields["status"]: targets.TRIAGE_DONE}
            for key, field in targets.TRIAGE_SOURCE_FIELDS.items():
                if key not in values:
                    continue
                value = values[key]
                if field == fields["language"]:
                    row[field] = LANGUAGE_MAP.get(value)
                elif field == fields["confidence_sentiment"]:
                    row[field] = SENTIMENT_CONFIDENCE_MAP.get(value, 0)
                elif field == fields["confidence_intent"]:
                    row[field] = INTENT_CONFIDENCE_MAP.get(value, 0)
                elif field == fields["confidence_language"]:
                    row[field] = LANGUAGE_CONFIDENCE_MAP.get(value, 0)
            expected[ticket_id] = row
        self.assertEqual(set(triage), set(expected))
        self.assertEqual(mismatches(expected, triage), {})

    def test_every_ai_intent_and_sub_intent_exists(self):
        extended_or_skip()
        intent_fields = [field_id for field_id, key in self.src.field_keys.items() if key == self.intent_key()]
        used = {
            row["value"]
            for row in self.src.rows(
                "SELECT DISTINCT cf->>'value' AS value FROM {tickets}, jsonb_array_elements(COALESCE(custom_fields, '[]'::jsonb)) cf "
                "WHERE cf->>'id' = ANY(%s) AND COALESCE(cf->>'value', '') <> ''",
                (intent_fields,),
            )
        }
        self.assertTrue(used)
        self.assertEqual(used - set(frappe.get_all(targets.INTENT, pluck="name")), set())
        sub_intents = set(active_profile().sub_intents)
        self.assertEqual(sub_intents - set(frappe.get_all(targets.SUB_INTENT, pluck="name")), set())

    def test_triage_links_point_at_the_right_records(self):
        extended_or_skip()
        fields = targets.TRIAGE_FIELDS
        dangling = frappe.db.sql(
            f"""SELECT COUNT(*) FROM `tabHD Ticket` t
            LEFT JOIN `tab{targets.INTENT}` i ON i.name = t.`{fields["intent"]}`
            LEFT JOIN `tab{targets.SENTIMENT}` s ON s.name = t.`{fields["sentiment"]}`
            WHERE (COALESCE(t.`{fields["intent"]}`, '') <> '' AND i.name IS NULL)
               OR (COALESCE(t.`{fields["sentiment"]}`, '') <> '' AND s.name IS NULL)"""
        )[0][0]
        self.assertEqual(dangling, 0)
        sentiment_key = next(key for key, field in targets.TRIAGE_SOURCE_FIELDS.items() if field == fields["sentiment"])
        triage = {ticket_id: row for ticket_id, row in self.target.items() if row.get(fields["intent"])}
        wrong = []
        for ticket_id, row in triage.items():
            values = self.src.custom_field_values(self.tickets[ticket_id])
            sentiment = values.get(sentiment_key)
            if row[fields["intent"]] != values.get(self.intent_key()):
                wrong.append(ticket_id)
            elif sentiment and SENTIMENT_MAP.get(sentiment, (None,))[0] != row[fields["sentiment"]]:
                wrong.append(ticket_id)
        self.assertEqual(wrong, [])

    def test_a_ticket_created_afterwards_gets_an_unused_id(self):
        highest = frappe.db.sql("SELECT MAX(CAST(name AS UNSIGNED)) FROM `tabHD Ticket`")[0][0]
        has_sequence = frappe.db.sql(
            "SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'hd_ticket_id_seq'"
        )
        if has_sequence:
            from frappe.database.sequence import get_next_val

            self.assertGreater(get_next_val("HD Ticket"), highest)
        else:
            # Stock Helpdesk's naming series has no prefix, and it continues after its counter.
            (current,) = frappe.db.sql("SELECT current FROM `tabSeries` WHERE name = ''")[0]
            self.assertGreaterEqual(int(current), int(highest))

    def test_indexes_are_intact(self):
        for doctype, before in self.indexes_before.items():
            self.assertEqual(table_indexes(doctype), before, doctype)


class TestTicketRerun(StepTestCase):
    """Running `ticket run` again adds no rows."""

    def setUp(self):
        ensure_people(self.src)
        clean_tickets()
        self.assertEqual(migrate_tickets(self), 0)

    def test_second_run_adds_nothing(self):
        before = ticket_side_counts()
        self.assertEqual(migrate_tickets(self), 0)
        self.assertEqual(ticket_side_counts(), before)


class TestTicketCollisions(StepTestCase):
    """A Zendesk id used by another ticket stops the run or is skipped, and is always reported."""

    def setUp(self):
        ensure_people(self.src)
        clean_tickets()
        # A ticket that is not from Zendesk but holds a Zendesk id, like Helpdesk's sample ticket "0001".
        # The naming series pads the number, while Zendesk ids are not padded.
        self.collided = self.src.value("SELECT MIN(id) FROM {tickets}")
        self.collided_name = str(self.collided).zfill(frappe.get_meta("HD Ticket").autoname.count("#"))
        frappe.db.bulk_insert(
            "HD Ticket",
            fields=["name", "subject", "creation", "modified", "owner", "modified_by", "status", "status_category"],
            values=[
                [
                    self.collided_name,
                    "Not from Zendesk",
                    COLLISION_CREATION,
                    COLLISION_CREATION,
                    "Administrator",
                    "Administrator",
                    "Open",
                    "Open",
                ]
            ],
        )
        frappe.db.commit()
        self.total = self.src.value("SELECT COUNT(*) FROM {tickets}")

    def run_logged(self, **kwargs):
        capture = capture_logs()
        try:
            errors = migrate_tickets(self, **kwargs)
        finally:
            log = release_logs(capture)
        return errors, log

    def assert_other_ticket_kept(self):
        row = frappe.db.get_value("HD Ticket", self.collided_name, ["subject", "creation"], as_dict=True)
        self.assertEqual((row.subject, str(row.creation)), ("Not from Zendesk", COLLISION_CREATION))

    def test_default_run_stops_before_writing_and_names_the_ids(self):
        before = ticket_side_counts()
        errors, log = self.run_logged()
        self.assertEqual(errors, 1)
        self.assertEqual(ticket_side_counts(), before)
        self.assertIn(f"already used on this site by other tickets: [{self.collided}]", log)

    def test_skip_migrates_the_rest_and_keeps_the_other_ticket(self):
        errors, log = self.run_logged(on_collision="skip")
        self.assertEqual(errors, 0)
        self.assertIn(f"already used on this site by other tickets: [{self.collided}]", log)
        self.assertEqual(count("HD Ticket"), self.total)
        self.assert_other_ticket_kept()

    def test_only_missing_reports_the_collision_and_imports_the_rest(self):
        errors, log = self.run_logged(only_missing=True)
        self.assertEqual(errors, 1)
        self.assertIn(f"already used on this site by other tickets: [{self.collided}]", log)
        self.assertEqual(count("HD Ticket"), self.total)
        self.assert_other_ticket_kept()


class TestRunMissing(StepTestCase):
    """`ticket run-missing` inserts each selected ticket under a new id."""

    def setUp(self):
        ensure_people(self.src)
        clean_tickets()
        self.assertEqual(migrate_tickets(self), 0)
        # Leave the sequence behind the loaded tickets, so run-missing has to move it forward itself.
        reset_ticket_sequence()

    def test_selected_tickets_are_inserted_under_new_ids(self):
        expected = self.src.value("SELECT COUNT(*) FROM {tickets} WHERE status = %s", (RUN_MISSING_STATUS,))
        before = count("HD Ticket")
        self.assertEqual(
            self.run_step(TicketFrappeStyleMigration, status=RUN_MISSING_STATUS, save_files_from_url=False), 0
        )
        with open(frappe.get_site_path("zendesk_ticket_id_map.jsonl")) as id_map:
            mapped = [json.loads(line) for line in id_map if line.strip()]
        self.assertEqual(len(mapped), expected)
        self.assertEqual(count("HD Ticket") - before, expected)
        highest = self.src.value("SELECT max(id) FROM {tickets}")
        self.assertTrue(all(int(entry["frappe_name"]) > highest for entry in mapped))

    def tearDown(self):
        path = frappe.get_site_path("zendesk_ticket_id_map.jsonl")
        if os.path.exists(path):
            os.remove(path)


class TestTicketClean(StepTestCase):
    """`ticket clean` removes every ticket-side row."""

    def setUp(self):
        ensure_people(self.src)
        clean_tickets()
        self.assertEqual(migrate_tickets(self), 0)

    def test_clean_removes_every_ticket_side_row(self):
        self.assertTrue(
            all(ticket_side_counts()[doctype] for doctype in ("HD Ticket", "Tag Link", "Document Follow", "ToDo"))
        )
        clean_ticket_data()
        self.assertEqual({doctype: row_count for doctype, row_count in ticket_side_counts().items() if row_count}, {})


class TestRunMissingAssignments(StepTestCase):
    """A ticket `ticket run-missing` inserts with an assignee gets the assignee's ToDo, as `ticket run` writes."""

    def setUp(self):
        ensure_people(self.src)
        clean_tickets()
        self.assertEqual(migrate_tickets(self), 0)
        reset_ticket_sequence()

    def test_assigned_tickets_get_a_todo(self):
        self.assertEqual(
            self.run_step(TicketFrappeStyleMigration, status=RUN_MISSING_STATUS, save_files_from_url=False), 0
        )
        with open(frappe.get_site_path("zendesk_ticket_id_map.jsonl")) as id_map:
            names = [json.loads(line)["frappe_name"] for line in id_map if line.strip()]
        assigned = {
            ticket.name: json.loads(ticket._assign)[0]
            for ticket in frappe.get_all(
                "HD Ticket", {"name": ["in", names], "_assign": ["is", "set"]}, ["name", "_assign"]
            )
        }
        self.assertTrue(assigned)
        # One ToDo per ticket, for its Zendesk assignee: no assignment rule handed the ticket to a rotation.
        todos = frappe.get_all(
            "ToDo", {"reference_type": "HD Ticket", "reference_name": ["in", names]}, ["reference_name", "allocated_to"]
        )
        self.assertEqual(sorted((todo.reference_name, todo.allocated_to) for todo in todos), sorted(assigned.items()))

    def tearDown(self):
        path = frappe.get_site_path("zendesk_ticket_id_map.jsonl")
        if os.path.exists(path):
            os.remove(path)
