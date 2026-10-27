"""Logic tests: transformation code fed with dicts, no Postgres and no site data needed."""

import datetime
import json
from collections import defaultdict
from typing import ClassVar
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from frappe_zendesk_helpdesk_migrator.zendesk_migration import custom_fields, targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.base import ZendeskMigrationBase
from frappe_zendesk_helpdesk_migrator.zendesk_migration.intent import (
    SENTIMENT_MAP,
    IntentMigration,
    intent_records,
    intent_title,
)
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import load_profile, use_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import TicketMigration
from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.customer_migrate import CustomerMigration
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import ERROR_COUNTER, get_logger, ticket_type_title
from frappe_zendesk_helpdesk_migrator.zendesk_migration.views.migrate import Untranslatable, ViewsMigration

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
    migration.config = {"env": {"db_type": "postgres"}}
    migration._keyset_after = {}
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
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import team_names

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
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import valid_email

        self.assertTrue(valid_email("ada@example.test"))
        for email in (" ada@example.test", "ada@example", "ada@@example.test", None, f"{'a' * 130}@example.test"):
            self.assertFalse(valid_email(email), email)

    def test_a_users_name_splits_even_when_it_is_only_spaces(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import name_parts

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
        first = migration.attachment_files(self.attachment, "HD Ticket Comment", "301", 7)
        again = migration.attachment_files(self.attachment, "HD Ticket Comment", "301", 7)
        self.assertEqual([file["name"] for file in first], [file["name"] for file in again])
        self.assertEqual(len({file["name"] for file in first}), 2)

    def test_azure_flag_only_when_the_column_exists(self):
        without = ticket_migration(_file_has_azure_flag=False).attachment_files(
            self.attachment, "Communication", "1", 1
        )
        with_flag = ticket_migration(_file_has_azure_flag=True).attachment_files(
            self.attachment, "Communication", "1", 1
        )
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
    """Public comments become Communications and internal ones HD Ticket Comments."""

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
            comments, 7, "Subject", CUSTOMER, [{"comment_id": 303, "message_id": "<m303@example.test>"}]
        )
        communications = {communication["name"]: communication for communication in rows["Communication"]}
        self.assertEqual(set(communications), {"301", "303"})
        self.assertEqual(communications["301"]["sender"], "from@example.test")
        self.assertEqual(communications["301"]["sent_or_received"], "Received")
        self.assertEqual(communications["303"]["sent_or_received"], "Sent")
        self.assertEqual(communications["303"]["in_reply_to"], "301")
        self.assertEqual(communications["303"]["message_id"], "<m303@example.test>")
        self.assertEqual(communications["301"]["communication_date"], local(utc(2026, 1, 1, 9)))
        self.assertEqual(
            [(comment["name"], comment["reference_ticket"]) for comment in rows["HD Ticket Comment"]], [("302", 7)]
        )
        self.assertEqual(
            sorted((file["attached_to_doctype"], file["attached_to_name"]) for file in rows["File"]),
            [("Communication", "301"), ("HD Ticket Comment", "302")],
        )

    def test_author_without_email_gets_a_placeholder_sender(self):
        rows, _ = ticket_migration().build_communications(
            [self.comment(401, True, 3, utc(2026, 1, 1, 9))], 7, "Subject", None, []
        )
        communication = rows["Communication"][0]
        self.assertEqual(communication["sender"], "zendesk-user-3@invalid")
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
        self.assertEqual(
            [link["name"] for link in links], [link["name"] for link in self.batch(self.ticket())["Tag Link"]]
        )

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

    def test_nothing_without_helpdesk_extended(self):
        migration = bare(IntentMigration, doctype=targets.INTENT)
        migration.migrate_intent = lambda: self.fail("intents written without helpdesk_extended")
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

    def test_hours_since_status_need_helpdesk_extended(self):
        solved = {"field": "SOLVED", "operator": "less_than", "value": "24"}
        pending = {"field": "PENDING", "operator": "greater_than", "value": "168"}
        with patch.object(targets, "extended", return_value=False):
            self.assertIsNone(self.filters(solved))
        with patch.object(targets, "extended", return_value=True):
            self.assertEqual(self.filters(solved), {targets.SOLVED_ON: ["timespan", "today"]})
            self.assertEqual(
                self.filters(pending), {"status": "Pending", targets.STATUS_CHANGED_ON: ["timespan", "last month"]}
            )

    def test_tags_triage_and_category(self):
        self.assertEqual(
            self.filters({"field": "current_tags", "operator": "includes", "value": "vip"}),
            {"_user_tags": ["like", "%vip%"]},
        )
        self.assertEqual(
            self.filters({"field": "current_tags", "operator": "not_includes", "value": "vip"}),
            {"_user_tags": ["not like", "%vip%"]},
        )
        self.assertEqual(self.filters({"field": "support_type", "operator": "is", "value": "human"}), {})
        sentiment = {"field": "custom_fields_500", "operator": "is", "value": "sentiment__negative"}
        with patch.object(targets, "extended", return_value=True):
            self.assertEqual(self.filters(sentiment), {TRIAGE["sentiment"]: "Negative"})
        with patch.object(targets, "extended", return_value=False):
            self.assertIsNone(self.filters(sentiment))
        category = {"field": f"custom_fields_{DUMMY.category_field}", "operator": "is", "value": "payout"}
        self.assertEqual(self.filters(category), {"ticket_type": "Payout"})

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
        from frappe_zendesk_helpdesk_migrator.zendesk_migration import exit_on_logged_errors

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
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.agent_migrate import agent_active

        cases = {(True, False): 1, (True, True): 0, (False, False): 0, (False, None): 0, (True, None): 1}
        for (active, suspended), expected in cases.items():
            self.assertEqual(agent_active({"active": active, "suspended": suspended}), expected, (active, suspended))


class TestCommands(UnitTestCase):
    def test_ticket_clean_takes_yes(self):
        """`ticket clean --yes` runs without a prompt."""
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket import clean

        self.assertIn("--yes", [opt for param in clean.params for opt in param.opts])

    def test_ticket_run_policies(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket import run

        # When unset, the profile decides. The defaults stop on a collision and leave unknown assignees out.
        options = {param.name: param for param in run.params}
        self.assertIsNone(options["on_collision"].default)
        self.assertIsNone(options["unknown_assignee"].default)
        defaults = load_profile("default")
        self.assertEqual((defaults.on_collision, defaults.unknown_assignee), ("stop", "unassigned"))

    def test_one_command_name_no_other_app_registers(self):
        from frappe_zendesk_helpdesk_migrator.commands import commands

        self.assertEqual([command.name for command in commands], ["zendesk-helpdesk-migrator"])
        self.assertIn("source", commands[0].commands)


class TestLoadControl(UnitTestCase):
    """Ranges for parallel jobs, checkpoint keys, and no network calls during the load."""

    def test_ranges_are_contiguous_and_cover_every_id(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import ranges_from_cuts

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
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket import run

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
        from frappe_zendesk_helpdesk_migrator.zendesk_migration import base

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


class TestAutoTriage(UnitTestCase):
    """helpdesk_extended would send every migrated ticket to its AI provider and overwrite its triage."""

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
