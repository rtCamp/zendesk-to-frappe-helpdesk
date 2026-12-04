"""Logic tests: transformation code fed with dicts, no Postgres and no site data needed."""

import datetime
import json
from collections import defaultdict
from typing import ClassVar
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import UnitTestCase

from zendesk_to_frappe_helpdesk.zendesk_migration import custom_fields, targets
from zendesk_to_frappe_helpdesk.zendesk_migration.base import ZendeskMigrationBase
from zendesk_to_frappe_helpdesk.zendesk_migration.intent import (
    SENTIMENT_MAP,
    IntentMigration,
    intent_records,
    intent_title,
)
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import load_profile, use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import TicketMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.user.customer_migrate import CustomerMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import ERROR_COUNTER, get_logger, ticket_type_title
from zendesk_to_frappe_helpdesk.zendesk_migration.views.migrate import Untranslatable, ViewsMigration

from .utils import DUMMY_PROFILE, local

AGENT = "agent@example.test"
CUSTOMER = "customer@example.test"
UTC = datetime.UTC
DUMMY = load_profile(DUMMY_PROFILE)
TRIAGE = targets.TRIAGE_FIELDS


def setUpModule():
    use_profile(DUMMY)  # the rule and view translations read the active profile


def bare(cls, **attrs):
    """A migration object without its __init__, which would connect to Postgres and the site."""
    migration = object.__new__(cls)
    migration._logger = get_logger()
    migration.dry_run = False
    migration.config = {}
    migration._keyset_after = {}
    migration._hash_pool = []
    for key, value in attrs.items():
        setattr(migration, key, value)
    return migration


def ticket_migration(**attrs):
    defaults = {
        "doctype": "HD Ticket",
        "user_id_map": {"1": AGENT, "2": CUSTOMER, "3": None},
        "user_name_map": {"1": "Agent One", "2": "Customer Two", "3": "Phone Only"},
        "agent_user_ids": {"1"},
        "customer_map": {CUSTOMER: "CUST-0001"},
        "group_id_map": {"10": "Support"},
        "_ticket_fields": {
            "500": {"key": "ml_triage_intent"},
            "501": {"key": "ml_triage_sentiment"},
            "502": {"key": "ml_triage_language"},
            "503": {"key": "ml_triage_intent_confidence"},
            "504": {"key": "standard::ticket_summary"},
        },
        "profile": DUMMY,
        "_extended": True,
        "on_collision": "stop",
        "unknown_assignee": "unassigned",
        "_unknown_user_ids": defaultdict(set),
        "_skip_ticket_ids": set(),
        "_file_has_azure_flag": False,
        "_ticket_columns": set(),
        "_category_field": DUMMY.category_field,
        "_field_targets": {},
        "save_files_from_url": False,
        "ticket_file_copies": False,
        "id_from": None,
        "id_to": None,
        "_resume_after": None,
        "status": None,
        "updated_at_from": None,
        "updated_at_to": None,
    }
    migration = bare(TicketMigration, **{**defaults, **attrs})
    migration.is_agent = lambda user: user == AGENT
    return migration


def utc(*args):
    return datetime.datetime(*args, tzinfo=UTC)


class TestNames(UnitTestCase):
    def test_deterministic_name_is_stable_and_distinct(self):
        name = ZendeskMigrationBase.deterministic_name("file", 42, "Communication")
        self.assertEqual(name, ZendeskMigrationBase.deterministic_name("file", 42, "Communication"))
        self.assertNotEqual(name, ZendeskMigrationBase.deterministic_name("file", 42, "HD Ticket"))
        self.assertTrue(name.startswith("zd-file-"))

    def test_ticket_type_titles(self):
        self.assertEqual(ticket_type_title("payout_delay"), "Payout Delay")

    def test_groups_the_database_takes_as_one_get_their_own_team(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import team_names

        groups = [
            (3, "Café"),
            (1, "cafe"),
            (2, "\U0001f600 Sales"),
            (4, "\U0001f389 Sales"),
            (5, " \n "),
            (6, "x" * 200),
        ]
        self.assertEqual(
            team_names(groups),
            {
                "1": "cafe",
                "2": "\U0001f600 Sales",
                "3": "Café (2)",
                "4": "\U0001f389 Sales (2)",
                "5": "Group 5",
                "6": "x" * 140,
            },
        )

    def test_an_email_a_user_cannot_be_named_by_is_not_valid(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import valid_email

        self.assertTrue(valid_email("ada@example.test"))
        for email in (" ada@example.test", "ada@example", "ada@@example.test", None, f"{'a' * 130}@example.test"):
            self.assertFalse(valid_email(email), email)

    def test_a_users_name_splits_even_when_it_is_only_spaces(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import name_parts

        self.assertEqual(name_parts("Ada Lovelace King"), ("Ada", "Lovelace King"))
        self.assertEqual(name_parts("Ada"), ("Ada", ""))
        for empty in (None, "", "  ", "\t"):
            self.assertEqual(name_parts(empty), ("", ""))


class TestAttachments(UnitTestCase):
    """File rows for the attachments of Zendesk comments."""

    attachment: ClassVar[dict] = {"id": 31200000002910, "file_name": "shot.png", "size": 184000}

    def test_one_file_per_attachment_on_its_comment(self):
        """The agent UI reads only the comment's files, so each attachment gets one row there."""
        files = ticket_migration().attachment_files(self.attachment, "Communication", "301", 7)
        self.assertEqual(
            [(file["attached_to_doctype"], file["attached_to_name"]) for file in files], [("Communication", "301")]
        )
        self.assertEqual((files[0]["file_size"], files[0]["file_type"]), (184000, "image/png"))

    def test_ticket_copies_on_request(self):
        files = ticket_migration(ticket_file_copies=True).attachment_files(self.attachment, "Communication", "301", 7)
        self.assertEqual(
            [(file["attached_to_doctype"], file["attached_to_name"]) for file in files],
            [("Communication", "301"), ("HD Ticket", "7")],
        )

    def test_file_urls_are_relative(self):
        """No host name is baked into the File rows."""
        (file,) = ticket_migration().attachment_files(self.attachment, "Communication", "301", 7)
        self.assertTrue(file["file_url"].startswith("/") and "://" not in file["file_url"])
        self.assertTrue(file["file_url"].endswith("31200000002910/shot.png"))

    def test_names_are_deterministic_so_reruns_add_nothing(self):
        migration = ticket_migration(ticket_file_copies=True)
        first = migration.attachment_files(self.attachment, "Communication", "301", 7)
        again = migration.attachment_files(self.attachment, "Communication", "301", 7)
        self.assertEqual([file["name"] for file in first], [file["name"] for file in again])
        self.assertEqual(len({file["name"] for file in first}), 2)

    def test_an_internal_notes_file_gets_no_copy_its_customer_could_read(self):
        files = ticket_migration(ticket_file_copies=True).attachment_files(self.attachment, "Comment", "302", 7)
        self.assertEqual(
            [(file["attached_to_doctype"], file["attached_to_name"]) for file in files], [("Comment", "302")]
        )

    def test_azure_flag_only_when_the_column_exists(self):
        without = ticket_migration(_file_has_azure_flag=False).attachment_files(
            self.attachment, "Communication", "1", 1
        )
        with_flag = ticket_migration(_file_has_azure_flag=True).attachment_files(
            self.attachment, "Communication", "1", 1
        )
        self.assertTrue(without)
        self.assertTrue(with_flag)
        self.assertTrue(all("custom_uploaded_to_azure" not in file for file in without))
        self.assertTrue(all(file["custom_uploaded_to_azure"] == 1 for file in with_flag))

    def test_known_broken_file_names_are_repaired(self):
        key, fixed = next(iter(DUMMY.attachment_file_names.items()))
        files = ticket_migration().attachment_files({"id": key, "file_name": "broken"}, "Communication", "1", 1)
        self.assertEqual({file["file_name"] for file in files}, {fixed})


class TestMetricFields(UnitTestCase):
    """Response and resolution fields derived from Zendesk's ticket metric events."""

    def events(self, *items):
        return [{"metric": metric, "type": event_type, "time": time} for metric, event_type, time in items]

    def test_activate_events_set_no_response_time(self):
        doc = {"status_category": "Open", "creation": local(utc(2026, 1, 1, 9))}
        ticket_migration().apply_metric_fields(
            doc,
            self.events(
                ("reply_time", "activate", "2026-01-01T09:00:00Z"),
                ("resolution_time", "activate", "2026-01-01T09:00:00Z"),
            ),
        )
        self.assertIsNone(doc["first_responded_on"])
        self.assertIsNone(doc["last_agent_response"])
        self.assertNotIn("resolution_date", doc)

    def test_fulfil_events_set_first_and_last_response(self):
        doc = {"status_category": "Open", "creation": local(utc(2026, 1, 1, 9))}
        ticket_migration().apply_metric_fields(
            doc,
            self.events(
                ("reply_time", "activate", "2026-01-01T09:00:00Z"),
                ("reply_time", "fulfill", "2026-01-01T10:00:00Z"),
                ("reply_time", "fulfill", "2026-01-02T08:30:00Z"),
            ),
        )
        self.assertEqual(doc["first_responded_on"], local("2026-01-01T10:00:00Z"))
        self.assertEqual(doc["last_agent_response"], local("2026-01-02T08:30:00Z"))

    def test_resolution_is_a_datetime_and_seconds_only_while_resolved(self):
        created = local(utc(2026, 6, 13, 22, 55, 39))
        events = self.events(("resolution_time", "fulfill", "2026-06-14T03:40:39Z"))
        resolved = {"status_category": "Resolved", "creation": created}
        ticket_migration().apply_metric_fields(resolved, events)
        self.assertEqual(resolved["resolution_date"], local("2026-06-14T03:40:39Z"))
        self.assertEqual(resolved["resolution_time"], 17100)

        reopened = {"status_category": "Open", "creation": created}
        ticket_migration().apply_metric_fields(reopened, events)
        self.assertNotIn("resolution_date", reopened)
        self.assertNotIn("resolution_time", reopened)

    def test_last_customer_response_skips_agents_and_internal_notes(self):
        comments = [
            {"public": True, "author_id": 2, "created_at": utc(2026, 1, 1, 9)},
            {"public": True, "author_id": 1, "created_at": utc(2026, 1, 1, 11)},
            {"public": False, "author_id": 2, "created_at": utc(2026, 1, 1, 12)},
            {"public": True, "author_id": 999, "created_at": utc(2026, 1, 1, 10)},
        ]
        self.assertEqual(ticket_migration().last_customer_response(comments), local(utc(2026, 1, 1, 10)))
        self.assertIsNone(ticket_migration().last_customer_response(comments[1:2]))


class TestCommunications(UnitTestCase):
    """Public comments become Communications and internal ones Comments, Helpdesk's internal notes."""

    def comment(self, comment_id, public, author, created_at, **extra):
        return {
            "id": comment_id,
            "public": public,
            "author_id": author,
            "created_at": created_at,
            "html_body": f"<p>{comment_id}</p>",
            **extra,
        }

    def test_public_and_internal_comments_with_attachments(self):
        comments = [
            self.comment(
                301,
                True,
                2,
                utc(2026, 1, 1, 9),
                via={"source": {"from": {"address": "from@example.test", "name": "From Name"}, "to": {}}},
                attachments=[{"id": 9001, "file_name": "a.pdf", "size": 10}],
            ),
            self.comment(302, False, 1, utc(2026, 1, 1, 10), attachments=[{"id": 9002, "file_name": "b.txt"}]),
            self.comment(303, True, 1, utc(2026, 1, 1, 11)),
        ]
        rows, _ = ticket_migration().build_communications(
            comments, 7, "Subject", [{"comment_id": 303, "message_id": "<m303@example.test>"}]
        )
        communications = {communication["name"]: communication for communication in rows["Communication"]}
        self.assertEqual(set(communications), {"301", "303"})
        self.assertEqual(communications["301"]["sender"], "from@example.test")
        self.assertEqual(communications["301"]["sent_or_received"], "Received")
        self.assertEqual(communications["303"]["sent_or_received"], "Sent")
        self.assertEqual(communications["303"]["in_reply_to"], "301")
        self.assertEqual(communications["303"]["message_id"], "<m303@example.test>")
        self.assertEqual(communications["301"]["communication_date"], local(utc(2026, 1, 1, 9)))
        (note,) = rows["Comment"]
        self.assertEqual(
            {key: note[key] for key in ("name", "comment_type", "reference_doctype", "reference_name")},
            {"name": "302", "comment_type": "Comment", "reference_doctype": "HD Ticket", "reference_name": 7},
        )
        self.assertEqual((note["comment_email"], note["comment_by"]), (rows["Comment"][0]["owner"], "Agent One"))
        self.assertEqual(
            sorted((file["attached_to_doctype"], file["attached_to_name"]) for file in rows["File"]),
            [("Comment", "302"), ("Communication", "301")],
        )

    def test_author_without_email_gets_a_placeholder_sender(self):
        rows, _ = ticket_migration().build_communications(
            [self.comment(401, True, 3, utc(2026, 1, 1, 9))], 7, "Subject", []
        )
        communication = rows["Communication"][0]
        self.assertEqual(communication["sender"], "zendesk-user-3@example.invalid")
        self.assertEqual(communication["sender_full_name"], "Phone Only")


class TestTicketBatch(UnitTestCase):
    """Every row derived from a ticket is built before the insert."""

    def ticket(self, **overrides):
        created = local(utc(2026, 1, 1, 9))
        return {
            "name": 5,
            "subject": "Payout question",
            "description": "",
            "creation": created,
            "modified": created + datetime.timedelta(hours=2),
            "status": "Open",
            "status_category": "Open",
            "assignee": AGENT,
            "submitter": None,
            "requester": CUSTOMER,
            "_zd_triage": {
                TRIAGE["intent"]: "intent__account__activation__waiting",
                TRIAGE["sentiment"]: "sentiment__neutral",
            },
            "_zd_status": "open",
            "_zd_satisfaction": None,
            "_zd_tags": ["vip", "vip", "billing", ""],
            "_zd_followers": [1, 999],
            **overrides,
        }

    def batch(self, doc, migration=None):
        rows, _ = (migration or ticket_migration())._process_ticket_batch([doc], {}, {}, {}, {})
        return rows

    def test_tags_become_user_tags_and_tag_links(self):
        rows = self.batch(self.ticket())
        self.assertEqual(rows["HD Ticket"][0]["_user_tags"], "vip,billing")
        links = rows["Tag Link"]
        self.assertEqual(sorted(link["tag"] for link in links), ["billing", "vip"])
        self.assertTrue(all(link["document_name"] == "5" and link["title"] == "Payout question" for link in links))
        # Named after the ticket and tag, so a second run finds the same rows instead of adding copies.
        names = [link["name"] for link in links]
        self.assertEqual(len(set(names)), len(links))
        self.assertTrue(all(name.startswith("zd-") for name in names))
        self.assertEqual(names, [link["name"] for link in self.batch(self.ticket())["Tag Link"]])

    def test_followers_become_liked_by_and_follows_without_unknown_users(self):
        rows = self.batch(self.ticket())
        self.assertEqual(json.loads(rows["HD Ticket"][0]["_liked_by"]), [AGENT])
        self.assertEqual(
            [(follow["ref_docname"], follow["user"]) for follow in rows["Document Follow"]], [("5", AGENT)]
        )

    def test_assignee_gets_an_open_todo_even_when_resolved(self):
        """Helpdesk keeps the ToDo open, because a closed ToDo would take the agent out of `_assign`."""
        open_todo = self.batch(self.ticket())["ToDo"][0]
        self.assertEqual(
            (open_todo["allocated_to"], open_todo["reference_name"], open_todo["status"]), (AGENT, "5", "Open")
        )
        closed = self.batch(self.ticket(status="Closed", status_category="Resolved"))["ToDo"][0]
        self.assertEqual(closed["status"], "Open")
        self.assertNotIn("ToDo", self.batch(self.ticket(assignee=None)))

    def test_triage_is_on_the_ticket_linking_records_by_name(self):
        ticket = self.batch(self.ticket())["HD Ticket"][0]
        self.assertEqual(ticket[TRIAGE["sentiment"]], "Neutral")
        self.assertEqual(ticket[TRIAGE["intent"]], "intent__account__activation__waiting")
        self.assertEqual(ticket[TRIAGE["status"]], targets.TRIAGE_DONE)
        # Without an intent the ticket was never triaged, so no triage field is set.
        untriaged = self.batch(self.ticket(_zd_triage={TRIAGE["sentiment"]: "sentiment__neutral"}))["HD Ticket"][0]
        self.assertFalse(set(TRIAGE.values()) & set(untriaged))

    def test_extended_timestamps(self):
        events = [
            {"metric": "resolution_time", "type": "fulfill", "time": utc(2026, 1, 1, 10)},
            {"metric": "resolution_time", "type": "fulfill", "time": utc(2026, 1, 1, 12)},
        ]
        doc = {"modified": local(utc(2026, 1, 1, 13))}
        TicketMigration.apply_extended_timestamps(doc, events, "closed", "offered", None)
        self.assertEqual(
            [doc[field] for field in targets.TICKET_TIMESTAMPS], [doc["modified"], local(utc(2026, 1, 1, 12)), None, 1]
        )
        closed = {"modified": local(utc(2026, 1, 1, 13))}
        TicketMigration.apply_extended_timestamps(closed, [], "closed", None, None)
        self.assertEqual(
            [closed[field] for field in targets.TICKET_TIMESTAMPS], [closed["modified"], None, closed["modified"], 0]
        )
        rated = {"modified": None}
        TicketMigration.apply_extended_timestamps(rated, [], "open", None, {"score": "good"})
        self.assertEqual(rated[targets.SATISFACTION_OFFERED], 1)

    def test_stock_helpdesk_gets_no_triage_or_extended_fields(self):
        ticket = self.batch(self.ticket())["HD Ticket"][0]
        self.assertTrue(all(field in ticket for field in targets.TICKET_TIMESTAMPS))
        stock = self.batch(self.ticket(), ticket_migration(_extended=False))
        self.assertFalse(set(TRIAGE.values()) & set(stock["HD Ticket"][0]))
        self.assertFalse(set(targets.TICKET_TIMESTAMPS) & set(stock["HD Ticket"][0]))
        self.assertFalse(any(field.startswith("_zd_") for field in stock["HD Ticket"][0]))


class TestTicketMapping(UnitTestCase):
    """Status, priority and type mapping, naive datetimes and the unknown-assignee policy."""

    def raw_ticket(self, **overrides):
        return {
            "id": 77,
            "subject": "x" * 200,
            "description": "Body",
            "created_at": utc(2026, 3, 1, 4, 5, 6),
            "updated_at": utc(2026, 3, 2, 4, 5, 6),
            "due_at": utc(2026, 3, 5),
            "type": "question",
            "status": "pending",
            "priority": "normal",
            "via": {"channel": "web"},
            "group_id": 10,
            "assignee_id": 999,
            "submitter_id": 1,
            "requester_id": 2,
            "tags": ["vip"],
            "follower_ids": [1],
            "custom_fields": [
                {"id": 500, "value": "intent__x"},
                {"id": 502, "value": "language__en"},
                {"id": 503, "value": "intent_confidence__high"},
                {"id": 504, "value": "A summary"},
            ],
            **overrides,
        }

    def mapped(self, migration=None, **overrides):
        migration = migration or ticket_migration()
        migration._fetch_tickets_postgres = lambda *args, **kwargs: [self.raw_ticket(**overrides)]
        return next(migration.get_data(start=0, limit=10))

    def test_field_mapping(self):
        doc = self.mapped()
        self.assertEqual((doc["status"], doc["status_category"]), ("Pending", "Paused"))
        self.assertEqual(doc["priority"], "Medium")
        self.assertEqual(doc["ticket_type"], "Question")
        self.assertEqual(doc["via_customer_portal"], 1)
        self.assertEqual(doc["agent_group"], "Support")
        self.assertEqual(len(doc["subject"]), 140)
        self.assertEqual((doc["submitter"], doc["requester"]), (AGENT, CUSTOMER))
        self.assertEqual(doc["summary"], "A summary")
        triage = doc["_zd_triage"]
        self.assertEqual((triage[TRIAGE["language"]], triage[TRIAGE["confidence_intent"]]), ("English", 0.9))
        self.assertEqual((doc["_zd_tags"], doc["_zd_followers"]), (["vip"], [1]))

    def test_category_sets_the_type_and_a_mapped_field_its_field(self):
        """The profile's category field sets the ticket type, which rules, views and macros compare.

        Any other mapped field goes to its target field, and a drop-down value becomes its option's label.
        """
        options = [{"value": "pay_late", "name": "Payment is late"}, {"value": "eu", "name": "Europe"}]
        migration = ticket_migration(
            _field_targets={"20": "custom_reason", "21": "custom_regions", "22": "custom_vip"},
            _ticket_fields={
                "20": custom_fields.definition("tagger", options),
                "21": custom_fields.definition("multiselect", options),
                "22": custom_fields.definition("checkbox", None),
            },
        )
        fields = [
            {"id": int(DUMMY.category_field), "value": "payout"},
            {"id": 20, "value": "pay_late"},
            {"id": 21, "value": ["eu", "pay_late"]},
            {"id": 22, "value": True},
            {"id": 23, "value": "not migrated"},
        ]
        doc = self.mapped(migration, custom_fields=fields)
        self.assertEqual(
            (doc["ticket_type"], doc["custom_reason"], doc["custom_regions"], doc["custom_vip"]),
            ("Payout", "Payment is late", "Europe, Payment is late", 1),
        )
        self.assertNotIn("not migrated", doc.values())
        # Without a category value, the ticket keeps Zendesk's own type.
        self.assertEqual(self.mapped(migration)["ticket_type"], "Question")

    def test_unknown_status_falls_back_to_open(self):
        doc = self.mapped(status="something_new")
        self.assertEqual((doc["status"], doc["status_category"]), ("Open", "Open"))

    def test_datetimes_are_naive_site_local(self):
        doc = self.mapped()
        for field in ("creation", "modified", "resolution_by"):
            self.assertIsNone(doc[field].tzinfo, field)
        self.assertEqual(doc["creation"], local(utc(2026, 3, 1, 4, 5, 6)))
        self.assertEqual(doc["opening_date"], doc["creation"].date())

    def test_unknown_assignee_is_left_out_or_given_to_administrator(self):
        migration = ticket_migration()
        self.assertIsNone(self.mapped(migration)["assignee"])
        self.assertEqual(migration._unknown_user_ids["assignee"], {"999"})
        self.assertEqual(self.mapped(ticket_migration(unknown_assignee="administrator"))["assignee"], "Administrator")
        self.assertEqual(ticket_migration().get_agent_user(1, "follower"), AGENT)

    def test_collision_ids_are_skipped(self):
        migration = ticket_migration(_skip_ticket_ids={77})
        migration._fetch_tickets_postgres = lambda *args, **kwargs: [self.raw_ticket()]
        self.assertEqual(list(migration.get_data(start=0, limit=10)), [])
        self.assertEqual(migration._page_rows, 1)


class TestIntentRecords(UnitTestCase):
    """Triage records are named by their Zendesk key, and their titles are readable and unique."""

    def test_titles(self):
        self.assertEqual(intent_title("intent__software__sync_issue"), "Software / Sync Issue")
        records = intent_records(["intent__a__b_c", "intent__a__b__c", "intent__x"], taken=["X"])
        self.assertEqual(
            [record[targets.TITLE_FIELD] for record in records],
            ["A / B C", "A / B / C", "X (intent__x)"],
        )

    def test_names_and_titles(self):
        created = {}
        migration = bare(IntentMigration, doctype=targets.INTENT)
        migration._insert_missing = lambda doctype, records: created.setdefault(doctype, records)
        migration.migrate_intent()
        migration.migrate_sub_intent()
        migration.migrate_sentiment()
        title = targets.TITLE_FIELD
        intents = created[targets.INTENT]
        self.assertEqual([record["name"] for record in intents], DUMMY.intents)
        self.assertEqual(intents[0][title], intent_title(DUMMY.intents[0]))
        self.assertEqual(len({record[title] for record in intents}), len(intents))
        self.assertEqual({record["name"]: record[title] for record in created[targets.SUB_INTENT]}, DUMMY.sub_intents)
        self.assertEqual(
            [record["name"] for record in created[targets.SENTIMENT]],
            [sentiment[0] for sentiment in SENTIMENT_MAP.values()],
        )

    def test_nothing_without_helpdesk_essentials(self):
        migration = bare(IntentMigration, doctype=targets.INTENT)
        migration.migrate_intent = lambda: self.fail("intents written without frappe_helpdesk_essentials")
        with patch.object(targets, "extended", return_value=False):
            migration.migrate()


class TestCustomerNames(UnitTestCase):
    """A name that more than one customer carries gets the email appended."""

    def test_unique_names_stay(self):
        self.assertEqual(CustomerMigration.customer_name("Jane Doe", "jane@example.test", set()), "Jane Doe")

    def test_shared_names_get_the_email(self):
        # The set holds the names as stored. They collide when MariaDB compares them as the unique index does.
        duplicates = {"Jane Doe", "JANE DOE"}
        self.assertEqual(
            CustomerMigration.customer_name("Jane Doe", "jane@example.test", duplicates), "Jane Doe (jane@example.test)"
        )
        self.assertEqual(
            CustomerMigration.customer_name("JANE DOE", "j2@example.test", duplicates), "JANE DOE (j2@example.test)"
        )

    def test_names_carry_no_markup(self):
        self.assertEqual(CustomerMigration.customer_name("<script>Acme</script>", "a@example.test", set()), "Acme")
        self.assertEqual(
            # The duplicates are the names as written: plain, without markup.
            CustomerMigration.customer_name("<b>Jane</b>", "j@example.test", {"Jane"}),
            "Jane (j@example.test)",
        )

    def test_names_stay_within_140_characters(self):
        name = CustomerMigration.customer_name("N" * 200, "long@example.test", {"N" * 140})
        self.assertLessEqual(len(name), 140)
        self.assertTrue(name.endswith("(long@example.test)"))


class TestIndexRestore(UnitTestCase):
    """An index that cannot be recreated fails the step."""

    def test_failed_restore_raises(self):
        migration = bare(ZendeskMigrationBase, doctype="HD Customer")
        index = {
            "key_name": "customer_name",
            "non_unique": 0,
            "index_type": "BTREE",
            "columns": [(1, "customer_name", None)],
        }

        def sql(query, *args, **kwargs):
            if query.startswith("CREATE"):
                raise Exception("Duplicate entry for key customer_name")

        with patch.object(frappe.db, "sql", side_effect=sql), patch.object(frappe.db, "commit"):
            with self.assertRaises(RuntimeError):
                migration._restore_doctype_indexes("HD Customer", [index])


class TestViewFilters(UnitTestCase):
    """A condition that Helpdesk cannot express sends the view to manual review."""

    def view(self, *conditions, any_=()):
        return {"conditions": {"all": list(conditions), "any": list(any_)}}

    def migration(self):
        return bare(
            ViewsMigration,
            group_id_map={"10": "Support", "11": "Billing"},
            user_id_map={"7": "agent@example.test"},
            unmapped_group_ids=set(),
            ticket_field_keys={"500": "ml_triage_sentiment", "501": "other"},
            ticket_fields={},
            _hd_status_order=[(1, "Open"), (2, "Pending"), (3, "Solved"), (4, "Closed")],
        )

    def filters(self, *conditions, any_=()):
        return self.migration().build_filters(self.view(*conditions, any_=any_))[0]

    def test_untranslatable_conditions_need_manual_review(self):
        """Dropping any of these would widen the view."""
        for condition in (
            {"field": "group_id", "operator": "is", "value": "current_groups"},
            {"field": "group_id", "operator": "is", "value": "99"},
            {"field": "satisfaction_score", "operator": "is", "value": "offered"},
            {"field": "organization_id", "operator": "is", "value": "123"},
            {"field": "support_type", "operator": "is", "value": "ai_agent"},
            {"field": "support_type", "operator": "is", "value": "1"},
            {"field": "support_type", "operator": "is_not", "value": "0"},
            {"field": "current_via_id", "operator": "is", "value": "4"},
            {"field": "current_tags", "operator": "includes", "value": "vip urgent"},
            {"field": "custom_fields_501", "operator": "is", "value": "x"},
            {"field": "satisfaction_score", "operator": "includes", "value": "bad"},  # one value, not a list
            {"field": "custom_fields_501", "operator": "is", "value": ["a", "b"]},
        ):
            self.assertIsNone(self.filters(condition), condition)
        # An OR with an unassigned branch, or across fields, has no single filter.
        for any_ in (
            [
                {"field": "assignee_id", "operator": "is", "value": "7"},
                {"field": "assignee_id", "operator": "is", "value": ""},
            ],
            [
                {"field": "group_id", "operator": "is", "value": "10"},
                {"field": "priority", "operator": "is", "value": "urgent"},
            ],
        ):
            self.assertIsNone(self.filters(any_=any_), any_)

    def test_status_and_priority_ranges_are_lists_in_zendesk_order(self):
        """Helpdesk's own status order differs per site (its stock Closed ranks before Solved), and "<" on
        a priority link compares names as text."""
        self.assertEqual(
            self.filters({"field": "custom_status_id", "operator": "greater_than", "value": "pending"}),
            {"status": ["in", ["Hold", "Solved", "Closed"]]},
        )
        self.assertEqual(
            self.filters({"field": "priority", "operator": "greater_than", "value": "normal"}),
            {"priority": ["in", ["High", "Urgent"]]},
        )
        self.assertIsNone(self.filters({"field": "priority", "operator": "greater_than", "value": "urgent"}))

    def test_hours_since_status_need_helpdesk_essentials(self):
        solved = {"field": "SOLVED", "operator": "less_than", "value": "24"}
        pending = {"field": "PENDING", "operator": "greater_than", "value": "168"}
        with patch.object(targets, "extended", return_value=False):
            self.assertIsNone(self.filters(solved))
        with patch.object(targets, "extended", return_value=True):
            self.assertEqual(self.filters(solved), {targets.SOLVED_ON: ["timespan", "today"]})
            # "Longer ago than" has no timespan, so the view goes to manual review.
            self.assertIsNone(self.filters(pending))

    def test_tags_triage_and_category(self):
        self.assertEqual(
            self.filters({"field": "current_tags", "operator": "includes", "value": "vip"}),
            {"_user_tags": ["like", "%vip%"]},
        )
        self.assertEqual(
            self.filters({"field": "current_tags", "operator": "not_includes", "value": "vip"}),
            {"_user_tags": ["not like", "%vip%"]},
        )
        for operator, value in (("is", "human"), ("is_not", "ai_agent"), ("is", "0"), ("is", 0), ("is_not", "1")):
            support_type = {"field": "support_type", "operator": operator, "value": value}
            self.assertEqual(self.filters(support_type), {}, support_type)
        sentiment = {"field": "custom_fields_500", "operator": "is", "value": "sentiment__negative"}
        with patch.object(targets, "extended", return_value=True):
            self.assertEqual(self.filters(sentiment), {TRIAGE["sentiment"]: "Negative"})
        with patch.object(targets, "extended", return_value=False):
            self.assertIsNone(self.filters(sentiment))
        category = {"field": f"custom_fields_{DUMMY.category_field}", "operator": "is", "value": "payout"}
        self.assertEqual(self.filters(category), {"ticket_type": "Payout"})

    def test_present_and_not_present_filter_on_whether_the_field_is_set(self):
        def condition(field, operator, value=None):
            return {"field": field, "operator": operator, "value": value}

        category = f"custom_fields_{DUMMY.category_field}"
        self.assertEqual(self.filters(condition(category, "present")), {"ticket_type": ["is", "set"]})
        self.assertEqual(self.filters(condition(category, "not_present")), {"ticket_type": ["is", "not set"]})
        with patch.object(targets, "extended", return_value=True):
            self.assertEqual(
                self.filters(condition("custom_fields_500", "present")), {TRIAGE["sentiment"]: ["is", "set"]}
            )
        self.assertEqual(self.filters(condition("current_tags", "present")), {"_user_tags": ["is", "set"]})
        self.assertEqual(self.filters(condition("assignee_id", "present")), {"_assign": ["is", "set"]})
        self.assertEqual(self.filters(condition("assignee_id", "not_present")), {"_assign": ["is", "not set"]})
        # "Present" adds nothing to a value on the same field; "not present" and a value cannot both hold.
        payout = condition(category, "is", "payout")
        self.assertEqual(self.filters(condition(category, "present"), payout), {"ticket_type": "Payout"})
        self.assertIsNone(self.filters(condition(category, "not_present"), payout))
        self.assertIsNone(self.filters(condition(category, "present"), condition(category, "not_present")))
        # A field that was not migrated, or has no Helpdesk filter, still goes to manual review.
        for untranslatable in (
            condition("custom_fields_501", "present"),
            condition("due_at", "present"),
            condition("organization_id", "not_present"),
            condition("via_id", "present"),
        ):
            self.assertIsNone(self.filters(untranslatable), untranslatable)
        with patch.object(frappe.db, "exists", return_value=False):
            self.assertEqual(self.migration().validate_filters({"ticket_type": ["is", "set"]}), [])

    def test_personal_views_keep_their_owner(self):
        migration = self.migration()
        with (
            patch.object(targets, "extended", return_value=False),
            patch.object(frappe.db, "exists", return_value=True),
        ):
            access = migration._build_access({"restriction": {"type": "User", "id": 7}}, [])
            self.assertEqual(access, {"public": 0, "user": "agent@example.test"})
            with self.assertRaises(Untranslatable):
                migration._build_access({"restriction": {"type": "User", "id": 8}}, [])

    def test_a_title_longer_than_a_label_is_cut(self):
        migration = self.migration()
        migration.dry_run = True
        view = {"id": 5, "title": "T" * 300, **self.view({"field": "status", "operator": "is", "value": "open"})}
        with patch.object(frappe.db, "exists", return_value=False):
            label = migration.migrate_view(view)["label"]
        self.assertEqual((len(label), label[-1]), (140, "\u2026"))

    def test_satisfaction_filters_on_the_rating(self):
        self.assertEqual(
            self.filters({"field": "satisfaction_score", "operator": "is", "value": "bad"}), {"feedback_rating": 0.2}
        )
        column = self.migration()._map_column({"id": "satisfaction_score", "title": "Satisfaction"})
        self.assertEqual(column["key"], "feedback_rating")

    def test_translated_conditions(self):
        self.assertEqual(
            self.filters(
                {"field": "status", "operator": "less_than", "value": "solved"},
                {"field": "group_id", "operator": "is", "value": "10"},
            ),
            {"status": ["in", ["New", "Open", "Pending", "Hold"]], "agent_group": "Support"},
        )
        self.assertEqual(
            self.filters(
                any_=[
                    {"field": "group_id", "operator": "is", "value": "10"},
                    {"field": "group_id", "operator": "is", "value": "11"},
                ]
            ),
            {"agent_group": ["in", ["Support", "Billing"]]},
        )
        self.assertEqual(
            self.filters({"field": "assignee_id", "operator": "is", "value": "current_user"}),
            {"_assign": ["like", "%@me%"]},
        )


class TestExitCodes(UnitTestCase):
    """A command that logged an error exits 1, even when it ran to the end."""

    def test_logged_errors_exit_non_zero(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.cli import exit_on_logged_errors

        saved = ERROR_COUNTER.count
        try:
            ERROR_COUNTER.count = 0
            self.assertIsNone(exit_on_logged_errors())
            get_logger().error("test error")
            with self.assertRaises(SystemExit) as raised:
                exit_on_logged_errors()
            self.assertEqual(raised.exception.code, 1)
        finally:
            ERROR_COUNTER.count = saved


class TestAgentState(UnitTestCase):
    def test_suspended_or_deactivated_agents_are_inactive(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.user.agent_migrate import agent_active

        cases = {(True, False): 1, (True, True): 0, (False, False): 0, (False, None): 0, (True, None): 1}
        for (active, suspended), expected in cases.items():
            self.assertEqual(agent_active({"active": active, "suspended": suspended}), expected, (active, suspended))


class TestCommands(UnitTestCase):
    def test_ticket_clean_takes_yes(self):
        """`ticket clean` takes --yes, so it can run without a prompt."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket import clean

        self.assertIn("--yes", [opt for param in clean.params for opt in param.opts])

    def test_ticket_run_policies(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket import run

        # When unset, the profile decides. The defaults stop on a collision and leave unknown assignees out.
        options = {param.name: param for param in run.params}
        self.assertIsNone(options["on_collision"].default)
        self.assertIsNone(options["unknown_assignee"].default)
        defaults = load_profile("default")
        self.assertEqual((defaults.on_collision, defaults.unknown_assignee), ("stop", "unassigned"))

    def test_one_command_name_no_other_app_registers(self):
        import click

        from zendesk_to_frappe_helpdesk.commands import commands

        self.assertEqual([command.name for command in commands], ["zendesk-to-frappe-helpdesk"])
        context = commands[0].make_context("zendesk-to-frappe-helpdesk", ["source", "--help"], resilient_parsing=True)
        self.assertIn("source", context.command.commands)
        self.assertIsInstance(context.command.commands["source"], click.Group)

    def test_bench_commands_load_no_migration_code(self):
        """Every bench command, `bench build` included, imports the app's commands. Loading the migration there
        made `bench build` abort at exit on Python 3.14, so the group must load it only when one of its commands
        runs."""
        import subprocess
        import sys

        probe = (
            "import sys, zendesk_to_frappe_helpdesk.commands\n"
            "print(sorted(m for m in sys.modules if m.startswith('zendesk_to_frappe_helpdesk.zendesk_migration')"
            " or m in ('duckdb', 'psycopg2')))"
        )
        loaded = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
        self.assertEqual(loaded.stdout.strip(), "[]")


class TestLoadControl(UnitTestCase):
    """Ranges for parallel jobs, checkpoint keys, and no network calls during the load."""

    def test_ranges_are_contiguous_and_cover_every_id(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import ranges_from_cuts

        self.assertEqual(ranges_from_cuts(1, 2000, [668, 1335]), [(1, 667), (668, 1334), (1335, 2000)])
        self.assertEqual(ranges_from_cuts(1, 10, []), [(1, 10)])
        # Repeated or out-of-range cuts never make empty ranges.
        self.assertEqual(ranges_from_cuts(5, 9, [5, 7, 7, 12]), [(5, 6), (7, 9)])

    def test_checkpoint_key_follows_the_selection(self):
        migration = ticket_migration(id_from=1, id_to=500)
        key = migration.checkpoint_job()
        self.assertEqual(key, ticket_migration(id_from=1, id_to=500).checkpoint_job())
        self.assertNotEqual(key, ticket_migration(id_from=501, id_to=1000).checkpoint_job())
        self.assertNotEqual(key, ticket_migration(id_from=1, id_to=500, status="hold").checkpoint_job())
        self.assertTrue(key.endswith("|ids=1..500"))

    def test_range_filters_and_resume_point(self):
        migration = ticket_migration(id_from=10, id_to=20)
        migration._resume_after = 15
        _conditions, params = migration._ticket_filters()
        self.assertEqual(params, [10, 20, 15])
        self.assertEqual(migration._ticket_filters(resume=False)[1], [10, 20])

    def test_no_downloads_during_the_load_by_default(self):
        migration = ticket_migration()
        calls = []
        migration.upload_attachment_from_url = lambda **kwargs: calls.append(kwargs)
        url = f"{DUMMY.attachment_url_prefixes[0]}token/x/?name=a.png"
        migration.save_url_attachments({"301": (7, [url])})
        self.assertEqual(calls, [])

    def test_cli_defaults(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket import run

        options = {param.name: param.default for param in run.params}
        self.assertFalse(options["save_files_from_url"])
        self.assertIsNone(options["drop_indexes"])  # decided by --workers
        self.assertFalse(options["ticket_file_copies"])
        self.assertTrue(options["post_load"])
        self.assertEqual(options["workers"], 1)

    def test_several_workers_drop_indexes_unless_told_to_keep_them(self):
        decide = TicketMigration.resolve_drop_indexes
        self.assertTrue(decide(None, workers=4, skip_setup=False))
        self.assertFalse(decide(None, workers=1, skip_setup=False))
        self.assertFalse(decide(None, workers=4, skip_setup=True))  # a range job never touches indexes
        self.assertFalse(decide(False, workers=4, skip_setup=False))  # --keep-indexes
        self.assertTrue(decide(True, workers=1, skip_setup=False))


class TestDeadlocks(UnitTestCase):
    """Parallel range jobs can deadlock. A deadlocked page is rolled back and retried, never half kept."""

    def test_bulk_insert_does_not_fall_back_after_a_deadlock(self):
        migration = bare(ZendeskMigrationBase, doctype="HD Ticket")
        with (
            patch.object(frappe.db, "sql", side_effect=frappe.QueryDeadlockError("deadlock")),
            patch.object(ZendeskMigrationBase, "_insert_record") as row_by_row,
            self.assertRaises(frappe.QueryDeadlockError),
        ):
            migration.bulk_insert([{"name": 1}])
        row_by_row.assert_not_called()

    def test_deadlocked_page_is_rolled_back_and_retried(self):
        migration = ticket_migration(_page_last_id=10)
        attempts = []

        def insert(data, checkpoint, rows_done):
            attempts.append(rows_done)
            if len(attempts) < 3:
                raise frappe.QueryDeadlockError("deadlock")

        migration.insert_ticket_page = insert
        with patch.object(frappe.db, "rollback") as rollback, patch("time.sleep"):
            migration.insert_page_with_retry([], None, 1000)
        self.assertEqual(attempts, [1000, 1000, 1000])
        self.assertEqual(rollback.call_count, 2)

    def test_retries_give_up_and_raise(self):
        migration = ticket_migration(_page_last_id=10)

        def insert(data, checkpoint, rows_done):
            raise frappe.QueryTimeoutError("lock wait timeout")

        migration.insert_ticket_page = insert
        with patch.object(frappe.db, "rollback"), patch("time.sleep"), self.assertRaises(frappe.QueryTimeoutError):
            migration.insert_page_with_retry([], None, 1000)


class TestInsertIgnore(UnitTestCase):
    """The ticket load's insert path, with the driver's escaping and statements split by rows and by size."""

    def statements(self, values, **limits):
        from zendesk_to_frappe_helpdesk.zendesk_migration import base

        sent, original_sql = [], frappe.db.sql

        def capture(query, *args, **kwargs):
            # Capture only the inserts. Formatting a time also reads the site's settings through frappe.db.sql.
            if str(query).startswith("INSERT IGNORE"):
                return sent.append(query)
            return original_sql(query, *args, **kwargs)

        with (
            patch.object(frappe.db, "sql", side_effect=capture),
            patch.multiple(base, **limits) if limits else patch.object(base, "INSERT_MAX_ROWS", base.INSERT_MAX_ROWS),
        ):
            base.insert_ignore("Tag", ["name", "data"], values)
        return sent

    def test_values_are_escaped_as_the_driver_does(self):
        (sql,) = self.statements(
            [
                ["it's", {"a": 1}],
                ["back\\slash", datetime.datetime(2026, 1, 2, 3, 4, 5)],
                ["n", None],
                ["t", datetime.time(14, 50, 15, 698613)],
            ]
        )
        self.assertTrue(sql.startswith("INSERT IGNORE INTO `tabTag` (`name`, `data`) VALUES "))
        self.assertIn("('it\\'s','{\\\"a\\\": 1}')", sql)
        self.assertIn("('back\\\\slash','2026-01-02 03:04:05.000000')", sql)
        self.assertIn("('n',NULL)", sql)
        self.assertIn("('t','14:50:15')", sql)  # as Frappe's query builder renders a time

    def test_statements_split_by_rows_and_by_size(self):
        rows = [[f"t{i}", "x" * 50] for i in range(10)]
        self.assertEqual(len(self.statements(rows, INSERT_MAX_ROWS=4)), 3)
        self.assertEqual(len(self.statements(rows, INSERT_MAX_BYTES=130)), 5)
        self.assertEqual(self.statements([]), [])

    def test_text_is_made_safe_as_a_save_would(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.base import safe_values

        script = '<b>Hi</b><script>alert(1)</script><img src=x onerror="alert(2)">'
        fields = ["name", "subject", "customer", "raised_by", "description"]
        ((name, subject, customer, raised_by, description),) = safe_values(
            "HD Ticket", fields, [["<x>1", script, f"Acme {script}", "a<b@example.test", script]]
        )
        for text in (subject, description):
            self.assertNotIn("<script", text)
            self.assertNotIn("onerror", text)
            self.assertIn("<b>Hi</b>", text)  # Harmless markup stays, as Frappe keeps it.
        # A name and a link to one lose their angle brackets, the same way every step names the document.
        self.assertEqual(name, "1")
        self.assertNotIn("<", customer)
        self.assertEqual(raised_by, "a<b@example.test")  # Frappe leaves emails as typed.
        # Plain text and the comment HTML the step sanitised already are left alone.
        rows = [["1", "Price < 100", "Acme", "a@example.test", "plain"]]
        self.assertEqual(safe_values("HD Ticket", fields, rows), rows)
        html = [[script]]
        self.assertEqual(safe_values("Communication", ["content"], html), html)

    def test_ticket_types_carry_no_markup(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.profile import profile_from_data

        profile = profile_from_data(
            {"values": {"type": {"incident": "<b>Bug</b>"}, "ticket_type": {"refund": "<i>Refund</i> & more"}}}, "test"
        )
        self.assertEqual(profile.type_map["incident"], "Bug")
        self.assertEqual(profile.ticket_type("refund"), "Refund & more")
        self.assertEqual(profile.ticket_type("<b>bold</b>_reset"), "Bold Reset")

    def test_sanitising_never_makes_a_value_too_long_for_its_column(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.base import safe_values

        # Escaping "<" as "&lt;" lengthens a subject already cut to 140 characters.
        subject = "s" * 120 + "<b>bold<</b><i>more</i>"
        ((stored,),) = safe_values("HD Ticket", ["subject"], [[subject[:140]]])
        self.assertLessEqual(len(stored), 140)
        self.assertFalse(stored.endswith("&"))  # No entity or tag split by the cut.
        self.assertNotIn("&l", stored[-3:])


class TestAutoTriage(UnitTestCase):
    """frappe_helpdesk_essentials would send every migrated ticket to its AI provider and overwrite its triage."""

    def problem(self, extended, settings):
        with (
            patch.object(targets, "extended", return_value=extended),
            patch.object(frappe.db, "get_single_value", side_effect=lambda doctype, field: settings[field]),
        ):
            return targets.auto_triage_problem()

    def test_refused_only_while_triage_runs_on_new_tickets(self):
        enabled = {"ai_enabled": 1, "auto_triage_on_create": 1}
        self.assertIn("auto triage on create", self.problem(True, enabled))
        self.assertEqual(self.problem(True, {**enabled, "auto_triage_on_create": 0}), "")
        self.assertEqual(self.problem(True, {**enabled, "ai_enabled": 0}), "")
        self.assertEqual(self.problem(False, enabled), "")


def agent_step(rows=(), **attrs):
    """An agent step without a site or an export: one page of *rows*, and a count of them."""
    from unittest.mock import MagicMock

    from zendesk_to_frappe_helpdesk.zendesk_migration.user.agent_migrate import AgentMigration

    defaults = {
        "doctype": "User",
        "collection_name": "zendesk_incremental_users",
        "start": 0,
        "limit": 1000,
        "zendesk_group_map": {},
        "zendesk_users_role_map": {},
        "zendesk_user_email_map": {},
    }
    migration = bare(AgentMigration, **{**defaults, **attrs})
    migration.postgres_conn = MagicMock()
    migration.postgres_conn.cursor.return_value.__enter__.return_value.fetchone.return_value = (len(rows),)

    def get_data(start=None, limit=None):
        page = list(rows) if not start else []
        migration._page_rows = len(page)
        yield from page

    migration.get_data = get_data
    return migration


class TestAgentStepWrites(UnitTestCase):
    """What the agent step writes, with the export and the site mocked."""

    def test_unmapped_roles_stop_the_step_before_any_team_is_created(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.user import agent_migrate

        migration = agent_step()
        with (
            patch.object(agent_migrate, "unmapped_roles", return_value="Users have roles that are not mapped: x."),
            patch.object(migration, "migrate_group") as migrate_group,
            patch.object(migration, "bulk_insert") as bulk_insert,
        ):
            migration.migrate()
        migrate_group.assert_not_called()
        bulk_insert.assert_not_called()

    def test_an_agent_without_a_name_is_migrated(self):
        from unittest.mock import MagicMock

        from zendesk_to_frappe_helpdesk.zendesk_migration.user import agent_migrate

        rows = [{"id": 1, "email": AGENT, "name": None, "role": "agent", "active": True, "suspended": False}]
        migration = agent_step(rows)
        with (
            patch.object(agent_migrate, "unmapped_roles", return_value=""),
            patch.object(agent_migrate, "db", MagicMock()),
            patch.object(migration, "migrate_group"),
            patch.object(migration, "migrate_user_roles"),
            patch.object(migration, "migrate_group_membership"),
            patch.object(migration, "migrate_assignment_rule"),
            patch.object(migration, "bulk_insert") as bulk_insert,
        ):
            migration.migrate()
        batches = {call.kwargs.get("doctype", "User"): call.args[0] for call in bulk_insert.call_args_list}
        self.assertEqual([user["full_name"] for user in batches["User"]], [""])
        self.assertEqual([agent["agent_name"] for agent in batches["HD Agent"]], [AGENT])

    def test_a_dry_run_links_no_team_to_a_rule(self):
        from unittest.mock import MagicMock

        from zendesk_to_frappe_helpdesk.zendesk_migration.user import agent_migrate

        migration = agent_step(dry_run=True, zendesk_group_map={1: "Support"})
        db = MagicMock()
        db.get_value.return_value = None
        db.get_all.return_value = []
        with (
            patch.object(agent_migrate, "db", db),
            patch.object(agent_migrate, "append_number_if_name_exists", side_effect=lambda doctype, name: name),
        ):
            migration.migrate_assignment_rule()
        db.set_value.assert_not_called()

    def test_roles_are_added_once_and_only_to_users_on_the_site(self):
        from unittest.mock import MagicMock

        from zendesk_to_frappe_helpdesk.zendesk_migration.user import agent_migrate

        migration = agent_step(
            zendesk_users_role_map={"Jane@Example.test": ["Agent", "Agent Manager"], "ghost@example.test": ["Agent"]}
        )
        site = {
            "User": ["jane@example.test"],
            "Has Role": [frappe._dict(parent="jane@example.test", role="Agent")],
        }
        db = MagicMock()
        db.get_all.side_effect = lambda doctype, **kwargs: site[doctype]
        with patch.object(agent_migrate, "db", db), patch.object(migration, "bulk_insert") as bulk_insert:
            migration.migrate_user_roles()
        written = [(row["parent"], row["role"]) for call in bulk_insert.call_args_list for row in call.args[0]]
        self.assertEqual(written, [("jane@example.test", "Agent Manager")])


class TestCustomerStepWrites(UnitTestCase):
    """What the customer step writes, with the export and the site mocked."""

    ROW: ClassVar[dict] = {"id": 1, "email": CUSTOMER, "name": "Jane Doe", "active": True, "suspended": False}

    def run_step(self, dry_run=False, users=(), contacts=(), customers=()):
        from contextlib import nullcontext
        from unittest.mock import MagicMock

        from zendesk_to_frappe_helpdesk.zendesk_migration.user import customer_migrate

        migration = bare(
            CustomerMigration,
            doctype="User",
            collection_name="zendesk_incremental_users",
            start=0,
            limit=1000,
            dry_run=dry_run,
        )
        migration.postgres_conn = MagicMock()
        migration.postgres_conn.cursor.return_value.__enter__.return_value.fetchone.return_value = (1,)
        migration.get_data = lambda start=None, limit=None: iter([dict(self.ROW)] if not start else [])
        db = MagicMock()
        db.get_all.side_effect = lambda doctype, **kwargs: list({"User": users, "Contact": contacts}.get(doctype, []))
        with (
            patch.object(customer_migrate, "db", db),
            patch.object(customer_migrate, "unmapped_roles", return_value=""),
            patch.object(customer_migrate, "customer_emails", return_value=set(customers)),
            patch.object(migration, "_duplicate_customer_names", return_value=set()),
            patch.object(migration, "managed_indexes", return_value=nullcontext()) as managed_indexes,
            patch.object(migration, "bulk_insert") as bulk_insert,
        ):
            migration.migrate()
        return managed_indexes, bulk_insert

    def test_a_dry_run_leaves_the_indexes_alone(self):
        managed_indexes, _bulk_insert = self.run_step(dry_run=True)
        managed_indexes.assert_not_called()

    def test_records_on_the_site_are_found_whatever_the_case_of_the_email(self):
        stored = CUSTOMER.upper()
        _managed_indexes, bulk_insert = self.run_step(users=[stored], contacts=[stored], customers=[stored])
        bulk_insert.assert_not_called()

    def test_a_user_without_a_name_gets_a_customer_named_by_the_email(self):
        for name in (None, "", "   "):
            self.assertEqual(CustomerMigration.customer_name(name, CUSTOMER, {""}), CUSTOMER, repr(name))


class TestUserCleanCommands(UnitTestCase):
    def test_clean_customers_removes_the_customer_members(self):
        """`user clean-customers` clears HD Customer Member: a row left behind would make the next run skip that
        customer."""
        import importlib
        import inspect

        user = importlib.import_module("zendesk_to_frappe_helpdesk.zendesk_migration.user")
        with (
            patch.object(user, "guard_destructive"),
            patch.object(frappe.db, "truncate") as truncate,
            patch.object(frappe.db, "delete"),
            patch.object(frappe.db, "commit"),
        ):
            inspect.unwrap(user.clean.callback)(None)
        self.assertIn("HD Customer Member", [call.args[0] for call in truncate.call_args_list])


class TestGuardDestructive(UnitTestCase):
    def test_a_site_written_as_text_is_matched_whole(self):
        import click

        from zendesk_to_frappe_helpdesk.zendesk_migration import utils

        site = frappe.local.site
        config = {"migration": {"clean_sites": f"not-{site}-either"}}
        with patch.object(utils, "read_config", return_value=config), self.assertRaises(click.UsageError):
            utils.guard_destructive()
        with patch.object(utils, "read_config", return_value={"migration": {"clean_sites": site}}):
            utils.guard_destructive()


class TestSiteContext(UnitTestCase):
    """A command runs only on a site, and releases the site however it ends."""

    def invoke(self, sites, body):
        import types

        import click
        from click.testing import CliRunner

        from zendesk_to_frappe_helpdesk.zendesk_migration import utils

        @click.command()
        @utils.init_site_context
        def command(ctx):
            body()

        with patch.object(utils, "frappe") as site_frappe:
            result = CliRunner().invoke(command, [], obj=types.SimpleNamespace(sites=sites, profile=False))
        return result, site_frappe

    def test_a_command_without_a_site_does_not_run(self):
        calls = []
        result, _site_frappe = self.invoke([], lambda: calls.append(1))
        self.assertEqual(calls, [])
        self.assertNotEqual(result.exit_code, 0)

    def test_the_site_is_released_when_the_command_raises(self):
        def fail():
            raise RuntimeError("boom")

        result, site_frappe = self.invoke(["site.test"], fail)
        self.assertIsInstance(result.exception, RuntimeError)
        site_frappe.destroy.assert_called_once()


TICKET_MODULE = "zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate"


def response(status_code, content=b""):
    """A requests response usable as a context manager."""
    from unittest.mock import MagicMock

    mock = MagicMock(status_code=status_code, content=content)
    mock.__enter__.return_value = mock
    return mock


class TestRetriedPage(UnitTestCase):
    """A page rolled back after a deadlock is inserted again with every row it had the first time."""

    def test_a_page_retried_after_a_deadlock_builds_the_same_rows(self):
        import copy

        created = local(utc(2026, 1, 1, 9))
        ticket = {
            "name": 5,
            "subject": "Payout question",
            "description": "",
            "creation": created,
            "modified": created,
            "status": "Open",
            "status_category": "Open",
            "key": "fixed-key",
            "assignee": AGENT,
            "submitter": AGENT,
            "requester": CUSTOMER,
            "_zd_triage": {TRIAGE["intent"]: "intent__account__activation__waiting"},
            "_zd_status": "open",
            "_zd_satisfaction": "offered",
            "_zd_tags": ["vip"],
            "_zd_followers": [1],
        }
        migration = ticket_migration(_page_last_id=5)
        for fetch in (
            "get_comments_for_tickets",
            "get_matrix_for_tickets",
            "get_scores_for_tickets",
            "get_notifications_for_tickets",
        ):
            setattr(migration, fetch, lambda ids: {})
        migration.ensure_tags = migration.ensure_ticket_types = migration.ensure_intents = lambda keys: None
        attempts = []

        def bulk_insert(rows, doctype=None):
            if doctype == "HD Ticket":
                attempts.append({})
            attempts[-1][doctype] = copy.deepcopy(rows)
            if len(attempts) == 1 and doctype == "ToDo":
                raise frappe.QueryDeadlockError("deadlock")

        migration.bulk_insert = bulk_insert
        with patch.object(frappe.db, "rollback"), patch.object(frappe.db, "commit"), patch("time.sleep"):
            migration.insert_page_with_retry([ticket], None, 1)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1], attempts[0])
        retried = attempts[1]["HD Ticket"][0]
        self.assertEqual((retried["raised_by"], retried["owner"]), (CUSTOMER, AGENT))
        self.assertEqual([todo["allocated_to"] for todo in attempts[1]["ToDo"]], [AGENT])
        self.assertEqual([link["tag"] for link in attempts[1]["Tag Link"]], ["vip"])


class TestBulkInsertFallback(UnitTestCase):
    """A batch the database refuses is inserted row by row, still without Frappe's document insert."""

    def test_rows_of_a_failed_batch_keep_their_values_and_run_no_hooks(self):
        from unittest.mock import MagicMock

        from zendesk_to_frappe_helpdesk.zendesk_migration import base

        created = datetime.datetime(2020, 1, 2, 3, 4, 5)
        migration = bare(ZendeskMigrationBase, doctype="HD Ticket", error_csv=MagicMock())
        calls = []

        def insert(doctype, fields, values):
            calls.append((fields, values))
            if len(values) > 1:
                raise Exception("Got a packet bigger than 'max_allowed_packet' bytes")
            if values[0][fields.index("name")] == "b":
                raise Exception("Incorrect value")

        batch = [{"name": "a", "creation": created, "owner": AGENT}, {"name": "b", "creation": created}]
        with patch.object(base, "insert_ignore", side_effect=insert), patch.object(frappe, "get_doc") as get_doc:
            migration.bulk_insert(batch)
        get_doc.assert_not_called()
        self.assertEqual(calls[1], (["creation", "name", "owner"], [[created, "a", AGENT]]))
        migration.error_csv.add_row.assert_called_once()
        self.assertEqual(migration.error_csv.add_row.call_args.args[0][0], "b")

    def test_statement_size_counts_bytes_not_characters(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration import base

        sent = []
        frappe.get_meta("Tag")  # The insert reads the doctype's fields; read them before the database is stubbed.
        with (
            patch.object(frappe.db, "sql", side_effect=lambda query, *args, **kwargs: sent.append(query)),
            patch.object(base, "INSERT_MAX_BYTES", 200),
        ):
            # Each row is 39 characters but 129 bytes, so no two rows fit in 200 bytes.
            base.insert_ignore("Tag", ["name", "data"], [[f"t{i}", "\U0001f600" * 30] for i in range(4)])
        self.assertEqual(len(sent), 4)
        self.assertTrue(all(len(statement.encode()) < 200 + 60 for statement in sent))


class TestManagedIndexes(UnitTestCase):
    """Indexes dropped for a bulk load are recorded first, unique ones stay, and every one comes back as it was."""

    def test_unique_indexes_stay_and_the_others_are_restored(self):
        def index(name, non_unique):
            return {
                "key_name": name,
                "non_unique": non_unique,
                "index_type": "BTREE",
                "columns": [(1, name, None, "A")],
            }

        indexes = {"username": index("username", 0), "user_type": index("user_type", 1)}
        present, state, during = set(indexes), {}, []

        def ddl(query, *args, **kwargs):
            name = query.split("`")[1]
            if query.startswith("DROP"):
                present.discard(name)
            else:
                present.add(name)

        def sql(query, *args, **kwargs):
            query = str(query)
            if query.startswith("SHOW TABLES"):
                return [("state",)]
            if query.startswith("SELECT detail"):
                return [(state["detail"],)] if "detail" in state else []
            if query.lstrip().startswith("INSERT INTO"):
                state["detail"] = args[0][1]
                return []
            if query.startswith("DELETE"):
                state.pop("detail", None)
                return []
            return ddl(query)

        migration = bare(ZendeskMigrationBase, doctype="User")
        with (
            patch.object(frappe.db, "sql", side_effect=sql),
            patch.object(frappe.db, "sql_ddl", side_effect=ddl),
            patch.object(frappe.db, "commit"),
            patch.object(
                ZendeskMigrationBase, "_get_table_indexes", lambda self, doctype: [indexes[n] for n in sorted(present)]
            ),
        ):
            with migration.managed_indexes("User"):
                during.extend(sorted(present))
                self.assertIn("detail", state)
        self.assertEqual(during, ["username"])
        self.assertEqual(present, {"username", "user_type"})
        self.assertNotIn("detail", state)

    def test_descending_columns_are_restored_descending(self):
        migration = bare(ZendeskMigrationBase, doctype="HD Ticket")
        index = {
            "key_name": "creation_name",
            "non_unique": 1,
            "index_type": "BTREE",
            "columns": [(1, "creation", None, "D"), (2, "name", 10, "A")],
        }
        sent = []
        with (
            patch.object(frappe.db, "sql", side_effect=lambda query, *args, **kwargs: sent.append(query)),
            patch.object(frappe.db, "commit"),
        ):
            migration._restore_doctype_indexes("HD Ticket", [index])
        self.assertEqual(len(sent), 1)
        self.assertIn("(`creation` DESC, `name`(10))", sent[0])


class TestRunMissingTickets(UnitTestCase):
    """`ticket run-missing` writes what `ticket run` writes, under Frappe's names, and only there."""

    def frappe_style(self, **attrs):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate_frappe_style import (
            TicketFrappeStyleMigration,
        )

        migration = ticket_migration(**attrs)
        migration.__class__ = TicketFrappeStyleMigration
        return migration

    def test_tags_go_only_to_tickets_in_the_id_map(self):
        migration = self.frappe_style(_zendesk_to_frappe={"5": "9001"})
        with patch.object(TicketMigration, "_apply_tags_page") as apply:
            migration._apply_tags_page({"5": ["vip"], "6": ["billing"]}, {"5": "Mapped", "6": "Not migrated"})
        apply.assert_called_once_with({"9001": ["vip"]}, {"9001": "Mapped"})

    def test_insert_sends_no_acknowledgement_and_keeps_the_owner(self):
        seen = {}

        class Doc:
            def __init__(self):
                self.flags = frappe._dict()
                self.name = "9001"

            def insert(self, **kwargs):
                seen["initial_sync"] = frappe.flags.initial_sync

        created = local(utc(2026, 1, 1, 9))
        migration = self.frappe_style()
        with patch.object(frappe, "get_doc", return_value=Doc()), patch.object(frappe.db, "set_value") as set_value:
            names = migration._insert_ticket_frappe_style(
                {"name": 5, "owner": AGENT, "creation": created, "modified": created, "subject": "Payout question"}
            )
        self.assertEqual(names, ("5", "9001"))
        self.assertTrue(seen["initial_sync"])
        self.assertFalse(frappe.flags.initial_sync)
        self.assertEqual(set_value.call_args.args[2], {"creation": created, "modified": created, "owner": AGENT})

    def test_a_ticket_committed_before_its_mapping_was_logged_is_found_again(self):
        migration = self.frappe_style(_zendesk_to_frappe={})
        logged, inserted = [], []
        migration._log_id_mapping = lambda zendesk_id, frappe_name: logged.append((zendesk_id, frappe_name))
        migration.bulk_insert = lambda rows, doctype=None: inserted.extend(rows)
        migration._add_source_comment("9001", "5")
        source = inserted[0]["name"]

        def get_value(doctype, name, field):
            return "9001" if (doctype, name, field) == ("Comment", source, "reference_name") else None

        with patch.object(frappe.db, "get_value", side_effect=get_value):
            self.assertEqual(migration._recover_committed_ticket("5"), "9001")
            self.assertIsNone(migration._recover_committed_ticket("6"))
        self.assertEqual(logged, [("5", "9001")])

    def test_ticket_gets_the_fields_ticket_run_writes(self):
        created = local(utc(2026, 1, 1, 8))
        modified = local(utc(2026, 1, 1, 12))
        doc = {
            "name": 5,
            "subject": "Payout question",
            "description": "",
            "creation": created,
            "modified": modified,
            "status": "Closed",
            "status_category": "Resolved",
            "assignee": AGENT,
            "submitter": None,
            "requester": CUSTOMER,
            "_zd_status": "closed",
            "_zd_satisfaction": "offered",
            "_zd_tags": [],
            "_zd_followers": [],
        }
        comments = [{"id": 1, "public": True, "author_id": 2, "created_at": utc(2026, 1, 1, 9)}]
        with patch.object(targets, "extended", return_value=True):
            frappe_doc = self.frappe_style()._build_single_ticket_docs(doc, {}, {}, comments)
        self.assertEqual(frappe_doc["last_customer_response"], local(utc(2026, 1, 1, 9)))
        self.assertEqual(frappe_doc[targets.DIRECT_CLOSED_ON], modified)
        self.assertEqual(frappe_doc[targets.SATISFACTION_OFFERED], 1)


class TestAttachmentCopies(UnitTestCase):
    """`ticket attachments` puts each file where the ticket step put its comment."""

    def migration(self, **attrs):
        from zendesk_to_frappe_helpdesk.zendesk_migration.attachments import AttachmentMigration

        return bare(AttachmentMigration, profile=DUMMY, **attrs)

    def test_a_comment_with_no_public_flag_is_the_internal_note_on_its_site_ticket(self):
        def get_all(doctype, filters, fields=None, pluck=None):
            if doctype == "Comment" and "301" in filters["name"][1]:
                return [frappe._dict(name="301", reference_name="9001")] if fields else ["301"]
            return []

        attachment = {"id": 77, "file_name": "a.png", "content_url": "https://dummy.zendesk.com/attachments/a"}
        with patch.object(frappe, "get_all", side_effect=get_all):
            items = self.migration().missing([(301, 5, None, [attachment])])
        self.assertEqual(
            [(item["doctype"], item["docname"], item["ticket"]) for item in items],
            [("Comment", "301", "9001")],
        )

    def test_credentials_are_never_sent_over_plain_http(self):
        migration = self.migration(config={"zendesk": {"email": "admin@example.test", "token": "secret"}})
        self.assertIsNotNone(migration.auth_for("https://dummy.zendesk.com/attachments/token/a"))
        self.assertIsNone(migration.auth_for("http://dummy.zendesk.com/attachments/token/a"))
        self.assertIsNone(migration.auth_for("https://elsewhere.example/attachments/token/a"))


class TestCommentEdgeCases(UnitTestCase):
    """Comments and inline images as the export can really hold them."""

    def test_a_comment_without_a_creation_time_does_not_stop_the_page(self):
        def comment(comment_id, created_at):
            return {"id": comment_id, "public": True, "author_id": 2, "created_at": created_at, "html_body": "x"}

        rows, _ = ticket_migration().build_communications(
            [comment(301, utc(2026, 1, 1, 9)), comment(302, None)], 7, "Subject", []
        )
        self.assertEqual([row["name"] for row in rows["Communication"]], ["302", "301"])

    def test_inline_images_quoted_either_way_with_entities_decoded(self):
        body = (
            "<p><img alt='a' src='https://dummy.zendesk.com/attachments/token/a/?name=a.png&amp;x=1'>"
            '<IMG data-src="https://other.example/b.png" SRC="https://dummy.zendesk.com/attachments/token/b/?name=b.png">'
            "</p>"
        )
        self.assertEqual(
            ticket_migration().extract_url_img_tag(body),
            [
                "https://dummy.zendesk.com/attachments/token/a/?name=a.png&x=1",
                "https://dummy.zendesk.com/attachments/token/b/?name=b.png",
            ],
        )

    def test_downloads_only_from_the_accounts_hosts_under_a_safe_file_name(self):
        migration = ticket_migration(config={"zendesk": {"email": "admin@example.test", "token": "secret"}})
        with patch("requests.get", return_value=response(200, b"data")) as get:
            with self.assertRaises(ValueError):
                migration._download_attachment("https://elsewhere.example/attachments/token/a/?name=a.png")
            get.assert_not_called()
            downloaded = migration._download_attachment(
                "https://dummy.zendesk.com/attachments/token/a/?name=../../site_config.json"
            )
        self.assertEqual(downloaded, ("site_config.json", b"data"))

    def test_a_failed_download_is_logged(self):
        from unittest.mock import MagicMock

        migration = ticket_migration(config={"zendesk": {"email": "admin@example.test", "token": "secret"}})
        migration._logger = MagicMock()
        with patch("requests.get", return_value=response(404)):
            self.assertIsNone(migration._download_attachment("https://dummy.zendesk.com/attachments/token/a/"))
        migration._logger.warning.assert_called_once()


class TestRunSelection(UnitTestCase):
    """The run's filters select what collision checks, backfills and range jobs look at."""

    def test_collisions_are_checked_only_for_the_selected_tickets(self):
        from unittest.mock import MagicMock

        executed = []
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchall.return_value = []
        cursor.execute.side_effect = lambda query, params: executed.append(params)
        migration = ticket_migration(status="open", collection_name="zendesk_incremental_tickets")
        migration.postgres_conn = MagicMock()
        migration.postgres_conn.cursor.return_value = cursor
        self.assertTrue(migration.check_collisions())
        self.assertEqual(executed, [[None, None, "open"]])

    def test_tag_and_follower_backfills_follow_the_filters(self):
        from unittest.mock import MagicMock

        migration = ticket_migration(
            only_tags=True,
            only_follower=True,
            only_files=False,
            only_missing=False,
            only_missing_communications=False,
            skip_setup=True,
            collection_name="zendesk_incremental_tickets",
        )
        migration.postgres_conn = MagicMock()
        with (
            patch(f"{TICKET_MODULE}.unmapped_values", return_value=""),
            patch.object(TicketMigration, "add_tags") as add_tags,
            patch.object(TicketMigration, "add_follower") as add_follower,
            patch.object(TicketMigration, "log_unknown_users"),
        ):
            migration.migrate()
        add_tags.assert_called_once_with()
        add_follower.assert_called_once_with()

    def test_a_range_job_gone_from_the_queue_unfinished_is_reported(self):
        from unittest.mock import MagicMock

        finished = MagicMock()
        finished.get_status.return_value = "finished"
        states = [
            frappe._dict(job="tickets|status=|updated=..|ids=1..10", rows_done=4, finished=0),
            frappe._dict(job="tickets|status=|updated=..|ids=11..20", rows_done=10, finished=1),
        ]
        migration = ticket_migration(on_page=None)
        migration.count_tickets = lambda: 20
        migration._logger = MagicMock()
        with (
            patch(
                "frappe.utils.background_jobs.get_job",
                side_effect=lambda job_id: finished if job_id.endswith("-11-20") else None,
            ),
            patch(f"{TICKET_MODULE}.checkpoints", return_value=states),
            patch.object(frappe.db, "commit"),
            patch("time.sleep"),
        ):
            migration.wait_for_ranges(
                [(1, 10), (11, 20)],
                ["zendesk-to-frappe-helpdesk-tickets-1-10", "zendesk-to-frappe-helpdesk-tickets-11-20"],
            )
        migration._logger.error.assert_called_once()
        self.assertEqual(migration._logger.error.call_args.args[1], ["1..10"])


class TestReconcileRunMissing(UnitTestCase):
    """Reconciliation finds a ticket `ticket run-missing` inserted under its Frappe name."""

    def test_a_renamed_ticket_is_compared_under_its_frappe_name(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration import reconcile
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket import migrate_frappe_style

        created = utc(2026, 1, 1, 9)

        class Planner:
            def rows(self, query, params):
                return [(5, "Payout question", "Can I get paid?", "open", None, created, CUSTOMER, True, 2, 0, 0, 0)]

        ticket = frappe._dict(
            subject="Payout question",
            status=DUMMY.status_map["open"][0],
            priority=DUMMY.priority_map.get(""),
            creation=local(created),
            raised_by=CUSTOMER,
        )

        def get_all(doctype, filters, pluck=None):
            # The source note that run-missing adds is the ticket's only internal comment.
            return ["source-note"] if doctype == "Comment" and filters["reference_name"] == "9001" else []

        with (
            patch.object(migrate_frappe_style, "load_id_map", return_value={"5": "9001"}),
            patch.object(
                frappe.db,
                "get_value",
                side_effect=lambda doctype, name, *args, **kwargs: ticket if name == "9001" else None,
            ),
            patch.object(frappe, "get_all", side_effect=get_all),
            patch.object(frappe.db, "count", return_value=0),
        ):
            result = reconcile.sample_tickets(Planner(), 1)
        self.assertEqual(result, {"checked": 1, "mismatches": []})


class TestErrorFile(UnitTestCase):
    """The error CSV: a header row, then the rows, with minimal quoting."""

    def test_written_file_content(self):
        import os
        import tempfile

        from zendesk_to_frappe_helpdesk.zendesk_migration.csv_generator import CSVGenerator

        with tempfile.TemporaryDirectory() as directory:
            errors = CSVGenerator(
                columns=["record_id", "error", "record_data"], filename="errors", output_dir=directory, buffer_size=2
            )
            errors.add_row([1, 'a, "b"', None])
            errors.add_row(["x", "line\nbreak", '{"k": 1}'])
            errors.add_row([3, "plain", ""])
            errors.force_flush()
            with open(errors.filepath, "rb") as written:
                content = written.read()
        lines = ["record_id,error,record_data", '1,"a, ""b""",', 'x,"line\nbreak","{""k"": 1}"', "3,plain,"]
        self.assertEqual(content, (os.linesep.join(lines) + os.linesep).encode())


class TestCommentContent(UnitTestCase):
    """Comment HTML is stored as Frappe stores a Text Editor value."""

    def test_scripts_and_event_handlers_are_removed(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import comment_content

        html = '<p onclick="steal()">Hi<script>steal()</script></p><img src="x" onerror="steal()">'
        stored = comment_content({"html_body": html})
        self.assertNotIn("script", stored)
        self.assertNotIn("onclick", stored)
        self.assertNotIn("onerror", stored)
        self.assertIn("<p>Hi", stored)

    def test_plain_text_is_kept_as_it_is(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import comment_content

        self.assertEqual(comment_content({"html_body": "a & b"}), "a & b")
        self.assertEqual(comment_content({"html_body": None}), "")

    def test_built_rows_hold_the_sanitised_html(self):
        comment = {"id": 1, "public": True, "html_body": "<p>Hi<script>x()</script></p>", "created_at": None}
        rows, _ = ticket_migration().build_communications([comment], "5", "Subject", [])
        self.assertNotIn("script", rows["Communication"][0]["content"])


class TestTicketTags(UnitTestCase):
    """Zendesk allows tags longer than a Tag's name; Helpdesk gets each cut to fit, once."""

    def test_long_tags_are_cut_and_repeats_and_blanks_dropped(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import ticket_tags
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import NAME_LENGTH

        long_tag = "x" * 204
        tags = ticket_tags(["billing", "", None, "billing", long_tag, long_tag + "y"])
        self.assertEqual(tags, ["billing", "x" * NAME_LENGTH])

    def test_tags_and_team_names_carry_no_markup(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import ticket_tags
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import team_names

        self.assertEqual(ticket_tags(["<script>x</script>", "<>", "a<b"]), ["x", "ab"])
        self.assertEqual(team_names([(1, "<img src=x onerror=alert(1)>Sales")]), {"1": "Sales"})


class TestMergeActions(UnitTestCase):
    """A macro that repeats a field ends as Zendesk leaves the ticket, in one row per field."""

    def test_tag_actions_fold_in_order_and_any_other_field_ends_with_its_last_value(self):
        import copy

        from zendesk_to_frappe_helpdesk.zendesk_migration import targets
        from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import merge_actions

        field, value = targets.MACRO_ACTION_FIELDS["field"], targets.MACRO_ACTION_FIELDS["value"]

        def row(name, text):
            return {field: name, value: text}

        actions = [
            row("_add_tags", "vip,refund"),
            row("_remove_tags", "old"),
            row("priority", "low"),
            row("_add_tags", "refund,billing,"),
            row("_remove_tags", "stale,old"),
            row("priority", "urgent"),
            row("_set_tags", "a"),
            row("_set_tags", "b"),
        ]
        given = copy.deepcopy(actions)
        # A set replaces every tag, so the additions and removals before it come to nothing, and the last set wins.
        self.assertEqual(merge_actions(actions), [row("_set_tags", "b"), row("priority", "urgent")])
        self.assertEqual(actions, given)
        self.assertEqual(
            merge_actions(actions[:6]),
            [row("_add_tags", "vip,refund,billing"), row("_remove_tags", "old,stale"), row("priority", "urgent")],
        )
        self.assertEqual(merge_actions([row("_add_tags", ""), row("_add_tags", "a")]), [row("_add_tags", "a")])
        # Zendesk applies each action in turn: what a later action adds or removes overrides an earlier one.
        cases = {
            (("_add_tags", "x"), ("_set_tags", "y"), ("_add_tags", "z")): [row("_set_tags", "y,z")],
            (("_add_tags", "a"), ("_remove_tags", "a"), ("_add_tags", "a")): [row("_add_tags", "a")],
            (("_add_tags", "a"), ("_remove_tags", "a")): [row("_remove_tags", "a")],
            (("_set_tags", "a,b"), ("_remove_tags", "a,b")): [row("_set_tags", "")],
        }
        for given_actions, expected in cases.items():
            with self.subTest(given_actions):
                self.assertEqual(merge_actions([row(*action) for action in given_actions]), expected)


class TestNotificationSettings(UnitTestCase):
    """A migrated user gets every email notification on, whichever way the Frappe version names the user."""

    def settings(self, has_user_field):
        from zendesk_to_frappe_helpdesk.zendesk_migration.user import customer_migrate

        meta = MagicMock()
        meta.has_field.side_effect = lambda fieldname: fieldname == "user" and has_user_field
        with patch.object(customer_migrate, "get_meta", return_value=meta) as get_meta:
            row = customer_migrate.notification_settings("jane@example.test")
        get_meta.assert_called_once_with("Notification Settings")
        return row

    def test_the_user_field_is_written_only_where_the_doctype_has_it(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.user import agent_migrate, customer_migrate

        older, newer = self.settings(True), self.settings(False)
        self.assertEqual(older.pop("user"), "jane@example.test")
        self.assertNotIn("user", newer)
        self.assertEqual(older, newer)  # Nothing else differs between the versions.
        self.assertEqual(
            (newer["doctype"], newer["name"], newer["enabled"]), ("Notification Settings", "jane@example.test", 1)
        )
        emails = {key: value for key, value in newer.items() if key.startswith("enable_email")}
        self.assertEqual(len(emails), 6)
        self.assertEqual(set(emails.values()), {1})
        self.assertIs(agent_migrate.notification_settings, customer_migrate.notification_settings)


class TestRuleRotation(UnitTestCase):
    """Each team rule rotates through the members in the order the members were added."""

    def run_step(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.user import agent_migrate

        migration = agent_step(
            zendesk_group_map={1: "Support", 2: "Billing"}, _hash_pool=[f"hash-{index}" for index in range(50)]
        )
        members = {
            "Support": ["u3@example.test", "u1@example.test", "u2@example.test"],
            "Billing": ["u1@example.test", "u3@example.test", "u2@example.test"],
        }
        member_queries = []

        def get_all(doctype, **kwargs):
            if doctype == "HD Team Member":
                member_queries.append(kwargs)
                return list(members[kwargs["filters"]["parent"]])
            return ["u1@example.test"]  # Assignment Rule User of Billing's own rule.

        db = MagicMock()
        db.get_value.side_effect = lambda doctype, team, field: "Billing rule" if team == "Billing" else None
        db.get_all.side_effect = get_all
        with (
            patch.object(agent_migrate, "db", db),
            patch.object(agent_migrate, "append_number_if_name_exists", side_effect=lambda doctype, name: name),
            patch.object(migration, "bulk_insert") as bulk_insert,
        ):
            migration.migrate_assignment_rule()
        written = {call.kwargs["doctype"]: call.args[0] for call in bulk_insert.call_args_list}
        return written, member_queries

    def test_each_team_rotates_in_member_order_and_a_rule_it_had_keeps_its_members(self):
        written, member_queries = self.run_step()
        self.assertEqual([query["order_by"] for query in member_queries], ["name asc", "name asc"])
        rules = {row["name"] for row in written["Assignment Rule"]}
        self.assertEqual(len(rules), 1)  # Billing keeps the rule it has.
        (new_rule,) = rules
        rotation = {}
        for row in written["Assignment Rule User"]:
            rotation.setdefault(row["parent"], []).append((row["idx"], row["user"]))
        self.assertEqual(
            {parent: sorted(users) for parent, users in rotation.items()},
            {
                new_rule: [(1, "u3@example.test"), (2, "u1@example.test"), (3, "u2@example.test")],
                "Billing rule": [(2, "u3@example.test"), (3, "u2@example.test")],  # u1 is in it already, at 1.
            },
        )
