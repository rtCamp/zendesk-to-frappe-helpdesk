"""Step tests: the ticket migration and its re-run, collision, backfill and clean paths, against the dummy export."""

import json
import logging
import os
from collections import defaultdict

import frappe

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.intent import SENTIMENT_MAP
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import active_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket import clean_ticket_data
from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.constant import (
    CUSTOMER_PORTAL_CHANNELS,
    INTENT_CONFIDENCE_MAP,
    LANGUAGE_CONFIDENCE_MAP,
    LANGUAGE_MAP,
    SENTIMENT_CONFIDENCE_MAP,
)
from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import RATING_MAP, TicketMigration
from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate_frappe_style import TicketFrappeStyleMigration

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
    "HD Ticket Comment": {},
    "File": {"attached_to_doctype": ["in", ["HD Ticket", "Communication", "HD Ticket Comment"]]},
    "Tag Link": {"document_type": "HD Ticket"},
    "Document Follow": {"ref_doctype": "HD Ticket"},
    "ToDo": {"reference_type": "HD Ticket"},
}
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import defaults

# What Zendesk's own values become, as default.yaml has them (the dummy profile keeps them).
STATUS_MAP, PRIORITY_MAP, TICKET_TYPE_MAP = defaults().status_map, defaults().priority_map, defaults().type_map


def reset_ticket_sequence():
    """Put HD Ticket's id sequence back where a fresh site has it (deleting tickets does not).

    MariaDB's SETVAL never moves a sequence backwards, so this restarts it.
    """
    if frappe.db.sql(
        "SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'hd_ticket_id_seq'"
    ):
        frappe.db.sql_ddl("ALTER SEQUENCE `hd_ticket_id_seq` RESTART WITH 2")
    else:  # stock Helpdesk: the naming series with no prefix
        frappe.db.sql("UPDATE `tabSeries` SET current = 1 WHERE name = ''")
        frappe.db.commit()


def ticket_side_counts():
    side = {**TICKET_SIDE, **({targets.TRIAGE: {}} if targets.extended() else {})}
    return {doctype: count(doctype, filters) for doctype, filters in side.items()}


def migrate_tickets(case_cls, **kwargs):
    kwargs.setdefault("post_load", False)
    return case_cls.run_step(TicketMigration, save_files_from_url=False, **kwargs)


def capture_logs():
    capture = LogCapture()
    logging.getLogger("frappe_zendesk_helpdesk_migrator").addHandler(capture)
    return capture


def release_logs(capture):
    logging.getLogger("frappe_zendesk_helpdesk_migrator").removeHandler(capture)
    return "\n".join(capture.messages)


class TestTicketStep(StepTestCase):
    """One run over every ticket of the dummy export, then each table checked against the source."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ensure_people(cls.src)
        clean_tickets()
        reset_ticket_sequence()
        cls.indexes_before = {dt: table_indexes(dt) for dt in ("HD Ticket", "Communication", "File", "Tag Link")}
        cls.errors = migrate_tickets(cls)

        src = cls.src
        cls.tickets = {r["id"]: r for r in src.rows("SELECT * FROM {tickets} ORDER BY id")}
        cls.comments = defaultdict(list)
        for c in src.rows(
            "SELECT id, ticket_id, public, author_id, created_at, via, attachments FROM {comments} "
            "ORDER BY ticket_id, created_at, id"
        ):
            cls.comments[c["ticket_id"]].append(c)
        cls.metrics = defaultdict(list)
        for e in src.rows(
            "SELECT ticket_id, metric, type, time FROM {metrics} "
            "WHERE metric IN ('reply_time', 'resolution_time') ORDER BY ticket_id, time"
        ):
            cls.metrics[e["ticket_id"]].append(e)
        cls.target = {
            int(r.name): r
            for r in frappe.db.sql(
                """SELECT t.*, c.email_id AS customer_user FROM `tabHD Ticket` t
                LEFT JOIN `tabHD Customer` c ON c.name = t.customer""",
                as_dict=True,
            )
        }

    def fulfils(self, ticket_id, metric):
        return [e for e in self.metrics.get(ticket_id, []) if e["metric"] == metric and e["type"] == "fulfill"]

    def test_no_errors_logged(self):
        """Also covers plan item 16: no bulk insert fell back to row-by-row inserts."""
        self.assertEqual(self.errors, 0)

    def test_every_ticket_keeps_its_zendesk_id_and_subject(self):
        """Plan item 5: no Zendesk ticket is shadowed by another ticket with its id."""
        self.assertEqual(set(self.target), set(self.tickets))
        shadowed = [
            i for i, t in self.tickets.items() if norm(self.target[i].subject) != norm((t["subject"] or "")[:140])
        ]
        self.assertEqual(shadowed, [])

    def test_mapped_fields(self):
        scores = {r["ticket_id"]: r for r in self.src.rows("SELECT * FROM {scores}")}
        expected = {}
        category_field = active_profile().category_field
        for tid, t in self.tickets.items():
            created = local(t["created_at"])
            status = STATUS_MAP.get(t["status"] or "", ("Open", "Open"))
            # The client's category drop-down is the type; without a value, Zendesk's own type.
            category = next(
                (f["value"] for f in t["custom_fields"] or [] if str(f["id"]) == category_field and f["value"]), None
            )
            requester = self.src.user_email(t["requester_id"])
            assignee = self.src.agent_user(t["assignee_id"])
            rating = scores.get(tid)
            score = RATING_MAP.get(rating["score"]) if rating else None
            expected[tid] = {
                "subject": (t["subject"] or "")[:140],
                "creation": created,
                "opening_date": created.date(),
                # The column keeps whole seconds; sub-second precision of the opening time does not matter.
                "opening_time": created.time().replace(microsecond=0),
                "resolution_by": local(t["due_at"]),
                "ticket_type": category.replace("_", " ").title() if category else TICKET_TYPE_MAP.get(t["type"] or ""),
                "status": status[0],
                "status_category": status[1],
                "priority": PRIORITY_MAP.get(t["priority"] or ""),
                "via_customer_portal": 1 if (t["via"] or {}).get("channel", "") in CUSTOMER_PORTAL_CHANNELS else 0,
                "agent_group": self.src.groups.get(t["group_id"]) if t["group_id"] else None,
                "owner": self.src.user_email(t["submitter_id"]) or "Administrator",
                "raised_by": requester,
                "customer_user": requester if requester in self.src.customer_users else None,
                "contact": requester if requester in self.src.customer_users else None,
                "_assign": json.dumps([assignee]) if assignee else None,
                "summary": self.src.custom_field_values(t).get("standard::ticket_summary"),
                "feedback_rating": score,
                "feedback_extra": f"{rating.get('reason', '')}: {rating.get('comment', '')}"
                if score is not None
                else None,
            }
        self.assertEqual(mismatches(expected, self.target), {})

    def test_last_agent_response_comes_from_fulfil_events(self):
        """Plan item 6."""
        expected = {}
        for tid in self.tickets:
            fulfils = self.fulfils(tid, "reply_time")
            expected[tid] = {"last_agent_response": local(fulfils[-1]["time"]) if fulfils else None}
        self.assertEqual(mismatches(expected, self.target), {})

    def test_resolved_tickets_carry_resolution_datetime_and_seconds(self):
        """N2: as in Helpdesk, only resolved tickets keep resolution fields."""
        expected, actual = {}, {}
        for tid, t in self.tickets.items():
            fulfils = self.fulfils(tid, "resolution_time")
            resolved = STATUS_MAP.get(t["status"] or "", ("Open", "Open"))[1] == "Resolved"
            at = local(fulfils[-1]["time"]) if fulfils and resolved else None
            expected[tid] = {
                "resolution_date": at,
                "resolution_time": round((at - local(t["created_at"])).total_seconds()) if at else None,
            }
            row = self.target[tid]
            seconds = row.resolution_time
            actual[tid] = {
                "resolution_date": row.resolution_date,
                "resolution_time": round(seconds) if seconds is not None else None,
            }
        self.assertEqual(mismatches(expected, actual), {})

    def test_derived_fields_and_assignment_todos(self):
        """Plan item 7."""
        todos = {
            (int(r.reference_name), r.allocated_to): r.status
            for r in frappe.get_all(
                "ToDo", {"reference_type": "HD Ticket"}, ["reference_name", "allocated_to", "status"]
            )
        }
        expected, actual = {}, {}
        for tid, t in self.tickets.items():
            replies = self.fulfils(tid, "reply_time")
            customer_comments = [
                c["created_at"]
                for c in self.comments.get(tid, [])
                if c["public"] and c["author_id"] not in self.src.agent_ids
            ]
            assignee = self.src.agent_user(t["assignee_id"])
            row = self.target[tid]
            expected[tid] = {
                "first_responded_on": local(replies[0]["time"]) if replies else None,
                "last_customer_response": local(max(customer_comments)) if customer_comments else None,
                "assignment_todo": "Open" if assignee else None,
            }
            actual[tid] = {
                "first_responded_on": row.first_responded_on,
                "last_customer_response": row.last_customer_response,
                "assignment_todo": todos.get((tid, assignee)) if assignee else None,
            }
        self.assertEqual(mismatches(expected, actual), {})
        self.assertEqual(
            count("ToDo", {"reference_type": "HD Ticket"}), sum(1 for k in expected.values() if k["assignment_todo"])
        )

    def test_tags_become_user_tags_and_tag_links(self):
        """Plan item 1."""
        links = defaultdict(set)
        for r in frappe.get_all("Tag Link", {"document_type": "HD Ticket"}, ["document_name", "tag"]):
            links[int(r.document_name)].add(r.tag)
        wrong = []
        for tid, t in self.tickets.items():
            tags = {x for x in (t["tags"] or []) if x}
            user_tags = {x for x in (self.target[tid]._user_tags or "").split(",") if x}
            if links.get(tid, set()) != tags or user_tags != tags:
                wrong.append(tid)
        self.assertEqual(wrong, [])
        self.assertEqual(
            sum(len(v) for v in links.values()),
            sum(len({x for x in (t["tags"] or []) if x}) for t in self.tickets.values()),
        )

    def test_followers_become_document_follows_and_liked_by(self):
        follows = defaultdict(set)
        for r in frappe.get_all("Document Follow", {"ref_doctype": "HD Ticket"}, ["ref_docname", "user"]):
            follows[int(r.ref_docname)].add(r.user)
        wrong = []
        for tid, t in self.tickets.items():
            users = {u for u in (self.src.agent_user(f) for f in t["follower_ids"] or []) if u}
            liked = set(json.loads(self.target[tid]._liked_by or "[]"))
            if follows.get(tid, set()) != users or liked != users:
                wrong.append(tid)
        self.assertEqual(wrong, [])

    def test_public_comments_are_communications_and_internal_ones_ticket_comments(self):
        notifications = {}
        for r in self.src.rows(
            "SELECT comment_id, message_id FROM {notifications} ORDER BY comment_id, notification_id"
        ):
            notifications.setdefault(r["comment_id"], r["message_id"])
        comms = {r.name: r for r in frappe.get_all("Communication", {"reference_doctype": "HD Ticket"}, ["*"])}
        notes = {r.name: r for r in frappe.get_all("HD Ticket Comment", fields=["*"])}
        expected, actual = {}, {}
        for comments in self.comments.values():
            for c in comments:
                cid = str(c["id"])
                author = self.src.user_email(c["author_id"])
                if c["public"]:
                    expected[cid] = {
                        "in": "Communication",
                        "reference": f"HD Ticket/{c['ticket_id']}",
                        "date": local(c["created_at"]),
                        "sent_or_received": "Sent" if author in self.src.agent_users else "Received",
                        "message_id": notifications.get(c["id"]),
                        # Plan item 10: authors without an email get a placeholder sender.
                        "sender": ((c["via"] or {}).get("source", {}).get("from", {}) or {}).get("address")
                        or author
                        or f"zendesk-user-{c['author_id']}@invalid",
                    }
                    row = comms.get(cid)
                    actual[cid] = row and {
                        "in": "Communication",
                        "reference": f"{row.reference_doctype}/{row.reference_name}",
                        "date": row.communication_date,
                        "sent_or_received": row.sent_or_received,
                        "message_id": row.message_id,
                        "sender": row.sender,
                    }
                else:
                    expected[cid] = {
                        "in": "HD Ticket Comment",
                        "reference": str(c["ticket_id"]),
                        "date": local(c["created_at"]),
                        "by": author,
                    }
                    row = notes.get(cid)
                    actual[cid] = row and {
                        "in": "HD Ticket Comment",
                        "reference": str(row.reference_ticket),
                        "date": row.creation,
                        "by": row.commented_by,
                    }
                actual[cid] = actual[cid] or {}
        self.assertEqual(mismatches(expected, actual), {})
        self.assertEqual(len(comms), self.src.value("SELECT COUNT(*) FROM {comments} WHERE public"))
        self.assertEqual(
            len(notes), self.src.value("SELECT COUNT(*) FROM {comments} WHERE NOT COALESCE(public, false)")
        )

    def test_every_communication_has_a_sender(self):
        """Plan item 10."""
        self.assertEqual(count("Communication", {"reference_doctype": "HD Ticket", "sender": ["in", ["", None]]}), 0)
        self.assertEqual(count("Communication", {"reference_doctype": "HD Ticket", "sender": ["is", "not set"]}), 0)

    def test_each_attachment_has_a_file_on_its_comment(self):
        """Plan item 2, with Phase 2 item 3: one File per attachment, on its comment."""
        rows = self.src.rows(
            "SELECT COALESCE(public, false) AS public, COUNT(*) AS n FROM {comments}, "
            "jsonb_array_elements(COALESCE(attachments, '[]'::jsonb)) GROUP BY 1"
        )
        by_public = {r["public"]: r["n"] for r in rows}
        expected = {
            "Communication": by_public.get(True, 0),
            "HD Ticket Comment": by_public.get(False, 0),
            "HD Ticket": 0,  # no ticket copies by default (Phase 2 item 3)
        }
        self.assertEqual({dt: count("File", {"attached_to_doctype": dt}) for dt in expected}, expected)

    def test_statuses_and_types_of_the_mapping_exist(self):
        for status in {v[0] for v in STATUS_MAP.values()}:
            self.assertTrue(frappe.db.exists("HD Ticket Status", status), status)
        for ticket_type in set(TICKET_TYPE_MAP.values()):
            self.assertTrue(frappe.db.exists("HD Ticket Type", ticket_type), ticket_type)

    def intent_key(self):
        return next(k for k, v in targets.TRIAGE_SOURCE_FIELDS.items() if v == targets.TRIAGE_FIELDS["intent"])

    def test_extended_timestamps(self):
        """helpdesk_extended's ticket timestamps, from the ticket's last update and its metric events."""
        extended_or_skip()
        offered = {r["ticket_id"] for r in self.src.rows("SELECT ticket_id FROM {scores}")}
        expected, actual = {}, {}
        for tid, t in self.tickets.items():
            solved = self.fulfils(tid, "resolution_time")
            row = self.target[tid]
            expected[tid] = {
                targets.STATUS_CHANGED_ON: local(t["updated_at"]),
                targets.SOLVED_ON: local(solved[-1]["time"]) if solved else None,
                targets.DIRECT_CLOSED_ON: local(t["updated_at"]) if t["status"] == "closed" and not solved else None,
                targets.SATISFACTION_OFFERED: int(
                    tid in offered or (t["satisfaction_rating"] or {}).get("score") in ("offered", "good", "bad")
                ),
            }
            actual[tid] = {field: row.get(field) for field in expected[tid]}
        self.assertEqual(mismatches(expected, actual), {})

    def test_tickets_with_an_ai_intent_have_one_triage_row(self):
        extended_or_skip()
        fields = targets.TRIAGE_FIELDS
        intent_key = self.intent_key()
        triage = {int(r[fields["ticket"]]): r for r in frappe.get_all(targets.TRIAGE, fields=["*"])}
        expected = {}
        for tid, t in self.tickets.items():
            values = self.src.custom_field_values(t)
            if not values.get(intent_key):
                continue
            row = {fields["status"]: "Completed"}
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
            expected[tid] = row
        self.assertEqual(set(triage), set(expected))
        self.assertEqual(mismatches(expected, triage), {})

    def test_every_ai_intent_and_sub_intent_exists(self):
        """Plan item 3."""
        extended_or_skip()
        intent_fields = [fid for fid, key in self.src.field_keys.items() if key == self.intent_key()]
        used = {
            r["value"]
            for r in self.src.rows(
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
        """Plan item 4."""
        extended_or_skip()
        f = targets.TRIAGE_FIELDS
        dangling = frappe.db.sql(
            f"""SELECT COUNT(*) FROM `tab{targets.TRIAGE}` t
            LEFT JOIN `tab{targets.INTENT}` i ON i.name = t.`{f["intent"]}`
            LEFT JOIN `tab{targets.SENTIMENT}` s ON s.name = t.`{f["sentiment"]}`
            WHERE (COALESCE(t.`{f["intent"]}`, '') <> '' AND i.name IS NULL)
               OR (COALESCE(t.`{f["sentiment"]}`, '') <> '' AND s.name IS NULL)"""
        )[0][0]
        self.assertEqual(dangling, 0)
        sentiment_key = next(k for k, v in targets.TRIAGE_SOURCE_FIELDS.items() if v == f["sentiment"])
        triage = {
            int(r[f["ticket"]]): r
            for r in frappe.get_all(targets.TRIAGE, fields=[f["ticket"], f["intent"], f["sentiment"]])
        }
        wrong = []
        for tid, row in triage.items():
            values = self.src.custom_field_values(self.tickets[tid])
            sentiment = values.get(sentiment_key)
            if row[f["intent"]] != values.get(self.intent_key()):
                wrong.append(tid)
            elif sentiment and SENTIMENT_MAP.get(sentiment, (None,))[0] != row[f["sentiment"]]:
                wrong.append(tid)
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
            # Stock Helpdesk: the naming series with no prefix continues after its counter.
            (current,) = frappe.db.sql("SELECT current FROM `tabSeries` WHERE name = ''")[0]
            self.assertGreaterEqual(int(current), int(highest))

    def test_indexes_are_intact(self):
        for doctype, before in self.indexes_before.items():
            self.assertEqual(table_indexes(doctype), before, doctype)


class TestTicketRerun(StepTestCase):
    """Plan item 11: running `ticket run` again adds no rows."""

    def setUp(self):
        ensure_people(self.src)
        clean_tickets()
        self.assertEqual(migrate_tickets(self), 0)

    def test_second_run_adds_nothing(self):
        before = ticket_side_counts()
        self.assertEqual(migrate_tickets(self), 0)
        self.assertEqual(ticket_side_counts(), before)


class TestTicketCollisions(StepTestCase):
    """Plan item 5: a Zendesk id used by another ticket stops the run, or is skipped, and is always reported."""

    def setUp(self):
        ensure_people(self.src)
        clean_tickets()
        # A ticket that is not from Zendesk but holds a Zendesk id, like Helpdesk's sample ticket "0001":
        # the naming series pads the number, Zendesk ids are not padded.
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
    """Plan item 15: `ticket run-missing` inserts each selected ticket under a new id."""

    def setUp(self):
        ensure_people(self.src)
        clean_tickets()
        self.assertEqual(migrate_tickets(self), 0)
        # As on a site whose tickets were loaded before the sequence fix: run-missing must move it itself.
        reset_ticket_sequence()

    def test_selected_tickets_are_inserted_under_new_ids(self):
        expected = self.src.value("SELECT COUNT(*) FROM {tickets} WHERE status = %s", (RUN_MISSING_STATUS,))
        before = count("HD Ticket")
        self.assertEqual(
            self.run_step(TicketFrappeStyleMigration, status=RUN_MISSING_STATUS, save_files_from_url=False), 0
        )
        with open(frappe.get_site_path("zendesk_ticket_id_map.jsonl")) as f:
            mapped = [json.loads(line) for line in f if line.strip()]
        self.assertEqual(len(mapped), expected)
        self.assertEqual(count("HD Ticket") - before, expected)
        highest = self.src.value("SELECT max(id) FROM {tickets}")
        self.assertTrue(all(int(m["frappe_name"]) > highest for m in mapped))

    def tearDown(self):
        path = frappe.get_site_path("zendesk_ticket_id_map.jsonl")
        if os.path.exists(path):
            os.remove(path)


class TestTicketClean(StepTestCase):
    """Plan item 12: `ticket clean` removes every ticket-side row."""

    def setUp(self):
        ensure_people(self.src)
        clean_tickets()
        self.assertEqual(migrate_tickets(self), 0)

    def test_clean_removes_every_ticket_side_row(self):
        self.assertTrue(all(ticket_side_counts()[dt] for dt in ("HD Ticket", "Tag Link", "Document Follow", "ToDo")))
        clean_ticket_data()
        self.assertEqual({dt: n for dt, n in ticket_side_counts().items() if n}, {})
