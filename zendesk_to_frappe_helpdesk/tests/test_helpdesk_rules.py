"""What Helpdesk and Frappe require of the records the migration writes, so that agents can open and save them."""

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase
from frappe.utils import validate_email_address

from zendesk_to_frappe_helpdesk.connector import reset
from zendesk_to_frappe_helpdesk.zendesk_migration import custom_fields, targets
from zendesk_to_frappe_helpdesk.zendesk_migration.base import insert_ignore
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.rule_translation import TRIGGER, Untranslatable, leaf
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import comment_content, feedback_text
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import (
    NO_SUBJECT,
    placeholder_email,
    requester_email,
    ticket_subject,
    ticket_tags,
)

from .test_logic import DUMMY, bare
from .test_rule_translation import translator


def setUpModule():
    use_profile(DUMMY)


class TestTicketFields(UnitTestCase):
    """A ticket keeps what a save requires: a subject and a requester's email."""

    def test_a_ticket_without_a_subject_takes_the_first_line_of_its_description(self):
        cases = {
            ("Refund", "anything"): "Refund",
            ("   ", "\n\nMy order is late\nPlease help"): "My order is late",
            (None, "<p>Card <b>declined</b></p>"): "Card declined",
            ("", ""): NO_SUBJECT,
            (None, None): NO_SUBJECT,
        }
        for (subject, description), expected in cases.items():
            with self.subTest(subject=subject, description=description):
                self.assertEqual(ticket_subject(subject, description), expected)
        self.assertEqual(len(ticket_subject(None, "x" * 500)), 140)

    def test_a_requester_without_an_email_gets_one_frappe_accepts_and_nobody_receives(self):
        self.assertEqual(requester_email("jane@example.test", 7), "jane@example.test")
        # An address Zendesk allows but Frappe refuses on save, such as a non-ASCII one, counts as none.
        for email in (
            None,
            "",
            "Administrator",
            "not an email",
            "user@exämple.test",
            "ÄNN@example.test",
            "a..b@x.test",
        ):
            with self.subTest(email=email):
                placeholder = requester_email(email, 7)
                self.assertEqual(placeholder, placeholder_email(7))
                self.assertEqual(validate_email_address(placeholder), placeholder)
                self.assertTrue(placeholder.endswith(".invalid"))
        self.assertEqual(requester_email(None, None), placeholder_email(None))

    def test_the_email_check_goes_into_any_query_as_written(self):
        from psycopg2 import sql

        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import email_ok

        check = email_ok("u.email")
        # No query parameter, no early end of its string, and no psycopg2 placeholder.
        for character in "%{}":
            self.assertNotIn(character, check)
        self.assertEqual(check.count("'"), 2)
        sql.SQL("SELECT 1 FROM {users} u WHERE " + check).format(users=sql.Identifier("t"))

    def test_a_rating_keeps_only_the_parts_it_has(self):
        self.assertEqual(feedback_text({"reason": "Slow", "comment": "Took days"}), "Slow: Took days")
        self.assertEqual(feedback_text({"reason": None, "comment": "Thanks"}), "Thanks")
        self.assertEqual(feedback_text({"reason": None, "comment": None}), "")


class TestCommentSafety(UnitTestCase):
    """A comment cannot carry a script or a form into an agent's view, whatever its shape."""

    def test_text_that_parses_as_json_is_still_sanitised(self):
        for body in ('"<img src=x onerror=alert(1)>"', '{"a": "<svg onload=alert(1)>"}'):
            with self.subTest(body=body):
                html = comment_content({"html_body": body})
                self.assertNotIn("onerror", html)
                self.assertNotIn("onload", html)

    def test_form_controls_are_dropped(self):
        html = comment_content({"html_body": '<p>Sign in</p><form action="https://x.test"><input name="p"></form>'})
        self.assertIn("Sign in", html)
        for tag in ("<form", "<input"):
            self.assertNotIn(tag, html)


class TestRuleTags(UnitTestCase):
    """A rule names the tags the migrated tickets carry, and holds only conditions Helpdesk accepts."""

    def test_a_long_tag_is_cut_as_the_ticket_step_cuts_it(self):
        long = "t" * 300
        action = translator(TRIGGER).actions([{"field": "current_tags", "value": f"vip {long}"}])[0]
        self.assertEqual(action["value"], ",".join(ticket_tags(["vip", long])))
        self.assertEqual(len(action["value"].split(",")[1]), 140)

    def test_a_tag_action_without_tags_is_untranslatable(self):
        with self.assertRaises(Untranslatable):
            translator(TRIGGER).actions([{"field": "remove_tags", "value": "  "}])

    def test_a_condition_needs_its_field_unless_it_is_on_the_current_user(self):
        self.assertEqual(leaf("Current User", "", "==", "(end-user)"), ["Current User", "", "==", "(end-user)"])
        for incomplete in (("Ticket", "", "==", "x"), ("Ticket", "status", "", "x"), ("", "status", "==", "x")):
            with self.subTest(incomplete), self.assertRaises(Untranslatable):
                leaf(*incomplete)


class TestMacroResponses(UnitTestCase):
    """A macro's response is checked as it is stored, and one Helpdesk would refuse leaves the macro out."""

    def build(self, response, *more):
        from zendesk_to_frappe_helpdesk.zendesk_migration.macros import migrate as macros

        migration = bare(
            macros.MacrosMigration,
            doctype=targets.MACRO,
            dry_run=True,
            user_id_map={},
            group_id_map={},
            ticket_field_keys={},
            ticket_fields={},
            left_out_items=[],
        )
        migration._logger = MagicMock()
        actions = [{"field": "comment_value_html", "value": response}, *more]
        return migration.transform_macro({"id": 900, "title": "Reply", "actions": actions})

    def test_a_response_of_only_an_image_leaves_the_macro_out(self):
        _parent, _rows, stats = self.build(
            '<p><img src="https://x.test/sig.png"></p>', {"field": "status", "value": "solved"}
        )
        self.assertIn("only an image", stats["refusal"])

    def test_a_template_that_sanitising_breaks_leaves_the_macro_out(self):
        # Sanitising drops a script element with everything after it, which here cuts the template mid-statement.
        _parent, _rows, stats = self.build('{% if ticket.subject == "<script>" %}Hi{% endif %}')
        self.assertIn("cannot read", stats["refusal"])

    def test_zendesks_list_form_of_a_comment_is_its_text(self):
        parent, _rows, stats = self.build(["channel:all", "<p>Thanks for writing</p>"])
        self.assertIsNone(stats["refusal"])
        self.assertIn("Thanks for writing", parent[targets.MACRO_FIELDS["response"]])


class TestDropDownValues(UnitTestCase):
    """Zendesk keeps a ticket's value after its option is removed, and Frappe saves no record holding such a value."""

    def test_the_values_a_drop_down_lacks_are_compared_as_frappe_compares_them(self):
        df = frappe._dict(fieldtype="Select", options="\nRed\nBlue")
        self.assertEqual(custom_fields.missing_options(df, {"Red", " Green ", None, "", 42}), ["42", "Green"])
        self.assertEqual(custom_fields.missing_options(frappe._dict(fieldtype="Data", options=None), {"x"}), [])
        self.assertEqual(custom_fields.missing_options(None, {"x"}), [])

    def test_an_option_with_markup_is_the_value_a_ticket_stores(self):
        field = custom_fields.definition("tagger", [{"value": "order", "name": "order <script>alert(1)</script>"}])
        label = field["labels"]["order"]
        self.assertNotIn("<script", label)
        self.assertEqual(custom_fields.ticket_value(field, "order"), label)
        df = frappe._dict(fieldtype="Select", options="\n" + label)
        self.assertEqual(custom_fields.missing_options(df, {custom_fields.ticket_value(field, "order")}), [])
        self.assertEqual(custom_fields.missing_options(df, {"gone <b>x</b> "}), ["gone <b>x</b>"])

    def test_a_macro_that_sets_a_removed_option_skips_that_action(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.macros import migrate as macros

        migration = bare(
            macros.MacrosMigration,
            ticket_field_keys={},
            ticket_fields={"77": {"type": "tagger", "key": None, "labels": {"red": "Red"}}},
        )
        profile = MagicMock()
        profile.ticket_field_target.return_value = "zendesk_colour"
        with patch.object(macros, "active_profile", return_value=profile):
            self.assertEqual(migration._custom_field_action("77", "red"), ("zendesk_colour", "Red"))
            for removed in ("removed_option", 42):
                with self.subTest(removed=removed), self.assertRaises(macros.MacroActionSkipped):
                    migration._custom_field_action("77", removed)


class TestNames(UnitTestCase):
    """A name from Zendesk is one Frappe can link to: no markup and no surrounding whitespace, which Frappe trims."""

    def test_a_ticket_type_from_a_label_with_whitespace_is_trimmed(self):
        profile = MagicMock()
        profile.get.return_value = {"attached": "attached \t", "x": "<b>Bold</b> "}
        from zendesk_to_frappe_helpdesk.zendesk_migration.profile import Profile

        self.assertEqual(Profile.ticket_type(profile, "attached"), "attached")
        self.assertEqual(Profile.ticket_type(profile, "x"), "Bold")


class TestTagStep(UnitTestCase):
    """The tag step names a Tag as tickets, rules, the plan and reset do, so none is left behind or counted twice."""

    def test_tags_are_plain_trimmed_and_once(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.tag.migrate import TagMigration

        migration = bare(TagMigration, doctype="Tag", start=0, limit=10, dry_run=False)
        migration._logger = MagicMock()
        migration.get_count = lambda: 4
        migration.get_data = lambda start, limit: iter(
            [{"name": "\tvip"}, {"name": "vip"}, {"name": "<b>gold</b> "}, {"name": "  "}]
        )
        written = []
        migration.bulk_insert = lambda batch, **kwargs: written.extend(doc["name"] for doc in batch)
        with patch("zendesk_to_frappe_helpdesk.zendesk_migration.tag.migrate.helpdesk_tag_fields", return_value={}):
            migration.migrate()
        self.assertEqual(written, ["vip", "gold"])


class TestCreatedFields(UnitTestCase):
    """A field the migration creates on a ticket is for agents, unless Zendesk showed it to end users."""

    def test_permission_level_follows_zendesks_portal_flag(self):
        self.assertEqual(custom_fields.ticket_permlevel({"doctype": "HD Ticket"}), {"permlevel": 8})
        self.assertEqual(
            custom_fields.ticket_permlevel({"doctype": "HD Ticket", "customer_visible": True}), {"permlevel": 7}
        )
        self.assertEqual(custom_fields.ticket_permlevel({"doctype": "Contact"}), {})

    def test_a_source_without_the_portal_flag_shows_no_field(self):
        cursor = MagicMock()
        cursor.description = [("id",), ("title",)]
        self.assertEqual(custom_fields.portal_field_ids(cursor), set())
        cursor.description = [("id",), ("visible_in_portal",)]
        cursor.fetchall.return_value = [(1, True), (2, False), (3, "true"), (4, None)]
        self.assertEqual(custom_fields.portal_field_ids(cursor), {"1", "3"})


class TestNotificationTypes(UnitTestCase):
    """A migrated user is emailed for the notification types a new user gets."""

    def test_each_user_gets_the_default_types_where_frappe_keeps_them(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.user import customer_migrate

        meta = MagicMock()
        meta.has_field.return_value = True
        with (
            patch.object(customer_migrate, "get_meta", return_value=meta),
            patch(
                "frappe.desk.doctype.notification_settings.notification_settings.get_default_email_notification_types",
                return_value=["Mention", "Assignment"],
            ),
        ):
            rows = customer_migrate.notification_type_rows(["a@example.test"])
        self.assertEqual(
            [(row["parent"], row["parentfield"], row["idx"], row["notification_type"]) for row in rows],
            [
                ("a@example.test", "email_notification_types", 1, "Assignment"),
                ("a@example.test", "email_notification_types", 2, "Mention"),
            ],
        )
        meta.has_field.return_value = False
        with patch.object(customer_migrate, "get_meta", return_value=meta):
            self.assertEqual(customer_migrate.notification_type_rows(["a@example.test"]), [])


class TestResetKeepsWhatItDidNotCreate(UnitTestCase):
    """Reset deletes only what the migration created: a ticket or user the site had keeps its creation time."""

    def test_a_ticket_the_site_had_under_a_zendesk_id_is_kept(self):
        source = {
            "1": {"2026-01-01T09:00:00Z"},
            "2": {"2026-01-02T09:00:00Z"},
            "3": {None},
            "4": {"2026-01-04T09:00:00Z"},
        }
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import local_datetime

        site = [
            frappe._dict(name="1", creation=local_datetime("2026-01-01T09:00:00Z")),  # migrated
            frappe._dict(name="2", creation=local_datetime("2025-06-01T09:00:00Z")),  # the site's own
            frappe._dict(name="3", creation=local_datetime("2025-06-01T09:00:00Z")),  # cannot be told apart
        ]
        with patch.object(reset.frappe, "get_all", return_value=site):
            # Ticket 4 is not on the site: the rows hanging off it still go.
            self.assertEqual(reset.written_tickets(source), ["1", "3", "4"])

    def test_a_user_the_site_had_is_kept(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import local_datetime

        source = {"New@Example.test": {"2026-01-01T09:00:00Z"}, "old@example.test": {"2026-01-01T09:00:00Z"}}
        site = [
            frappe._dict(name="new@example.test", creation=local_datetime("2026-01-01T09:00:00Z")),
            frappe._dict(name="old@example.test", creation=local_datetime("2024-03-01T09:00:00Z")),
        ]
        with patch.object(reset.frappe, "get_all", return_value=site):
            self.assertEqual(reset.users_the_site_had(source), {"old@example.test"})


class TestResetKeepsWhatTheSitesTicketsUse(UnitTestCase):
    """A ticket the site raised after go-live keeps the migrated people and team it links to, so it still saves."""

    def test_the_people_a_remaining_ticket_links_to_are_kept(self):
        answers = {
            ("HD Ticket", "raised_by"): ["jane@example.test"],
            ("HD Ticket", "contact"): ["jane@example.test"],
            ("HD Ticket", "customer"): ["Acme"],
            ("HD Customer", "email_id"): ["acme@example.test"],
            ("ToDo", "allocated_to"): ["agent@example.test", None],
        }
        with patch.object(
            reset.frappe, "get_all", side_effect=lambda doctype, filters, pluck, **kw: answers[(doctype, pluck)]
        ):
            self.assertEqual(
                reset.people_kept_tickets_use(), {"jane@example.test", "acme@example.test", "agent@example.test"}
            )

    def test_a_team_a_remaining_ticket_is_in_is_kept(self):
        answers = {"HD Team Member": [], "HD Ticket": ["Sales"]}
        with (
            patch.object(reset.frappe, "get_all", side_effect=lambda doctype, *a, **kw: answers.get(doctype, [])),
            patch.object(reset.frappe.db, "exists", return_value=True),
            patch.object(reset, "delete_in") as delete_in,
        ):
            reset.delete_teams(["Sales", "Support"], lambda *a: None)
        deleted_teams = next(call.args[2] for call in delete_in.call_args_list if call.args[0] == "HD Team")
        self.assertEqual(deleted_teams, ["Support"])


class TestRawInserts(IntegrationTestCase):
    """The raw insert stores text exactly as given, and takes only real column names."""

    def tearDown(self):
        frappe.db.rollback()

    def test_text_holding_an_ifnull_call_is_stored_unchanged(self):
        name = "zd-test IFNULL(a, b) ifnull(c,d)"
        insert_ignore("Tag", ["name"], [[name]])
        self.assertTrue(frappe.db.exists("Tag", name))

    def test_a_column_name_that_is_not_one_is_refused(self):
        with self.assertRaises(ValueError):
            insert_ignore("Tag", ["name`) VALUES ('x'); --"], [["x"]])


class TestLiveRunFindsATicketOnTheSite(UnitTestCase):
    """A ticket an earlier migration wrote counts as migrated as of the copy the site holds."""

    def test_the_sites_copy_is_dated_in_utc_as_the_ledger_keeps_zendesks_times(self):
        import datetime

        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket import live

        meta = MagicMock()
        meta.autoname = ".####"
        with (
            patch.object(live.frappe, "get_meta", return_value=meta),
            patch.object(live.db, "sql", return_value=[("0042", datetime.datetime(2026, 3, 1, 15, 30))]) as sql,
            patch("frappe.utils.get_system_timezone", return_value="Asia/Kolkata"),
        ):
            self.assertEqual(live.site_updates([42]), {42: datetime.datetime(2026, 3, 1, 10, 0)})
        self.assertEqual(set(sql.call_args.args[1]["names"]), {"42", "0042"})
