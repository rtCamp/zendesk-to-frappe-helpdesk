"""Ticket and user custom fields (zendesk_migration/custom_fields.py): how values are written, the fields a
run creates, and what the plan counts and lists."""

from types import SimpleNamespace

import frappe
from frappe.tests import UnitTestCase

from frappe_zendesk_helpdesk_migrator.zendesk_migration import custom_fields
from frappe_zendesk_helpdesk_migrator.zendesk_migration.plan import Planner
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import profile_from_data, use_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import adapt, connect

from .utils import DUMMY_PROFILE, StepTestCase

# A field created on a doctype no test fingerprints, and removed again.
NOTE_FIELD = {"doctype": "Note", "fieldname": "zendesk_test_order", "label": "Order", "fieldtype": "Int"}


class TestValues(UnitTestCase):
    def test_values_are_written_as_helpdesk_fields_hold_them(self):
        tagger = custom_fields.definition("tagger", [{"value": "eu", "name": "Europe"}])
        self.assertEqual(custom_fields.ticket_value(tagger, "eu"), "Europe")
        self.assertEqual(custom_fields.ticket_value(tagger, "gone"), "gone")  # A removed option keeps its value.
        self.assertEqual(custom_fields.ticket_value(tagger, ["eu", "gone"]), "Europe, gone")
        self.assertEqual(custom_fields.ticket_value(custom_fields.definition("checkbox", None), False), 0)
        self.assertIsNone(custom_fields.ticket_value(tagger, ""))
        self.assertEqual(custom_fields.user_value(["a", 1]), "a, 1")
        self.assertEqual(custom_fields.user_value({"b": 1}), '{"b": 1}')
        self.assertEqual(custom_fields.user_value(42), "42")

    def test_a_value_goes_only_where_it_fits(self):
        self.assertEqual(custom_fields.compatible("checkbox"), ("Check",))
        self.assertNotIn("Data", custom_fields.compatible("textarea"))  # Data holds 140 characters.
        self.assertEqual(custom_fields.created_fieldtype("tagger"), "Select")
        self.assertEqual(custom_fields.created_fieldtype("text"), "Small Text")
        self.assertFalse(custom_fields.is_custom({"type": "subject"}))
        self.assertFalse(custom_fields.is_custom({"type": "tagger", "key": "ml_triage_intent"}))


class TestFieldsToCreate(UnitTestCase):
    def tearDown(self):
        frappe.delete_doc("Custom Field", "Note-zendesk_test_order", force=True, ignore_missing=True)
        frappe.db.commit()

    def test_a_field_is_created_once(self):
        profile = SimpleNamespace(get=lambda *keys, default=None: [NOTE_FIELD])  # Note is not a profile doctype.
        self.assertEqual(custom_fields.create_fields(profile), 1)
        self.assertEqual(frappe.get_meta("Note").get_field("zendesk_test_order").fieldtype, "Int")
        self.assertEqual(custom_fields.create_fields(profile), 0)  # A second run finds it.

    def test_a_field_the_site_neither_has_nor_creates_is_refused(self):
        profile_data = {"name": "t", "ticket_fields": {"fields": {"20": "zendesk_order"}}}
        self.assertEqual(
            custom_fields.missing_fields(profile_from_data(profile_data, "test")),
            "The profile writes to fields the site does not have: HD Ticket.zendesk_order. "
            "Add them, or list them in create_fields.",
        )
        created = {"doctype": "HD Ticket", "fieldname": "zendesk_order", "label": "Order", "fieldtype": "Data"}
        self.assertEqual(
            custom_fields.missing_fields(profile_from_data({**profile_data, "create_fields": [created]}, "t")), ""
        )


class TestPlanFields(StepTestCase):
    """The plan counts the fields the run creates and lists every field with values that is not migrated."""

    def setUp(self):
        self.conn = connect(readonly=False, adapted=False)
        cursor = self.conn.cursor()
        cursor.execute(
            """CREATE TEMP TABLE t_fields AS SELECT * FROM (VALUES
                (1, 'subject', NULL, 'Subject'), (20, 'text', NULL, 'Order number'),
                (21, 'tagger', NULL, 'Region'), (22, 'checkbox', NULL, 'Unused')
            ) t(id, type, key, title)"""
        )
        cursor.execute(
            """CREATE TEMP TABLE t_tickets AS SELECT * FROM (VALUES
                (1, '[{"id": 20, "value": "A-1"}, {"id": 21, "value": "eu"}, {"id": 22, "value": null}]'::jsonb),
                (2, '[{"id": 20, "value": "A-2"}]'::jsonb)
            ) t(id, custom_fields)"""
        )
        cursor.execute(
            """CREATE TEMP TABLE t_users AS SELECT * FROM (VALUES
                (1, '{"plan": "gold", "empty": null}'::jsonb), (2, '{"plan": "basic"}'::jsonb)
            ) t(id, user_fields)"""
        )
        adapt(self.conn, {"tables": {"ticket_fields": "t_fields", "tickets": "t_tickets", "users": "t_users"}})

    def tearDown(self):
        self.conn.close()
        use_profile(DUMMY_PROFILE)

    def test_created_fields_are_counted_and_fields_not_migrated_listed(self):
        create = {"doctype": "HD Ticket", "fieldname": "zendesk_region", "label": "Region", "fieldtype": "Select"}
        use_profile(
            profile_from_data(
                {"name": "t", "ticket_fields": {"fields": {"21": "zendesk_region"}}, "create_fields": [create]}, "t"
            )
        )
        planner = Planner(self.conn)
        planner.plan_fields()
        self.assertEqual(planner.create["Custom Field"], 1)
        self.assertEqual(planner.left_out["ticket fields not migrated"], ["Order number (20): 2 tickets"])
        self.assertEqual(planner.left_out["user fields not migrated"], ["plan: 2 users"])
