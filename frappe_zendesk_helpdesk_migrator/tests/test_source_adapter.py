"""Exports with other table and column names (source/adapter.py), and the profile's value maps."""

import frappe
from frappe.tests import UnitTestCase

from frappe_zendesk_helpdesk_migrator.zendesk_migration.plan import PlanError, Planner
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import ProfileError, profile_from_data, use_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import adapt, connect
from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import unmapped_values
from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.customer_migrate import unmapped_roles
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import email_ok, valid_email

from .utils import DUMMY_PROFILE, StepTestCase

# Number of views adapt() creates for tables the dummy export lacks. The export has no user field
# definitions, so those read as empty.
ABSENT = 1

CLIENT_TICKETS = """CREATE TEMP TABLE client_tickets (
    ticket_no bigint, title text, state text, opened_by bigint, opened timestamptz, changed timestamptz,
    subject text
)"""


class TestSourceAdapter(StepTestCase):
    def setUp(self):
        self.conn = connect(readonly=False, adapted=False)
        self.cur = self.conn.cursor()

    def tearDown(self):
        self.conn.close()

    def test_an_export_with_the_standard_names_gets_no_view(self):
        self.assertEqual(adapt(self.conn, {}), ABSENT)

    def test_the_clients_table_and_columns_read_under_the_standard_names(self):
        self.cur.execute(CLIENT_TICKETS)
        self.cur.execute(
            "INSERT INTO client_tickets VALUES (7, 'Payout late', 'open', 42, now(), now(), 'not the subject')"
        )
        mapping = {
            "tables": {"tickets": "client_tickets"},
            "columns": {
                "tickets": {
                    "id": "ticket_no",
                    "subject": "title",
                    "status": "state",
                    "requester_id": "opened_by",
                    "created_at": "opened",
                    "updated_at": "changed",
                    "priority": None,
                }
            },
        }
        self.assertEqual(adapt(self.conn, mapping), 1 + ABSENT)
        self.cur.execute(
            "SELECT id, subject, status, requester_id, priority, assignee_id FROM zendesk_incremental_tickets"
        )
        # Mapped columns take the standard names, and the client's own "subject" column gives way. Unmapped
        # columns read as NULL.
        self.assertEqual(self.cur.fetchall(), [(7, "Payout late", "open", 42, None, None)])

    def test_a_view_keeps_the_rows_ctid_for_ordering_duplicates(self):
        self.cur.execute(CLIENT_TICKETS)
        self.cur.execute("INSERT INTO client_tickets (ticket_no, changed) VALUES (7, now()), (7, now())")
        adapt(
            self.conn,
            {
                "tables": {"tickets": "client_tickets", "brands": ""},
                "columns": {"tickets": {"id": "ticket_no", "updated_at": "changed"}},
            },
        )
        self.cur.execute(
            "SELECT DISTINCT ON (id) id FROM zendesk_incremental_tickets ORDER BY id, updated_at DESC NULLS LAST, ctid DESC"
        )
        self.assertEqual(self.cur.fetchall(), [(7,)])
        self.cur.execute("SELECT count(ctid) FROM zendesk_brands")
        self.assertEqual(self.cur.fetchone(), (0,))

    def test_ticket_values_the_profile_does_not_map_stop_the_tickets(self):
        self.cur.execute(
            CLIENT_TICKETS
            + "; ALTER TABLE client_tickets ADD COLUMN severity text; ALTER TABLE client_tickets ADD COLUMN kind text"
        )
        self.cur.execute(
            "INSERT INTO client_tickets (ticket_no, state, severity) VALUES (1, 'open', 'P1'), (2, 'Escalated', NULL)"
        )
        adapt(
            self.conn,
            {
                "tables": {"tickets": "client_tickets"},
                "columns": {"tickets": {"id": "ticket_no", "status": "state", "priority": "severity", "type": "kind"}},
            },
        )
        table = "zendesk_incremental_tickets"
        self.cur.execute("UPDATE client_tickets SET kind = 'Feature' WHERE ticket_no = 1")
        unmapped = unmapped_values(self.cur, table, profile_from_data({"name": "t"}, "test"))
        self.assertIn("status Escalated; priority P1; type Feature", unmapped)
        mapped = profile_from_data(
            {
                "name": "t",
                "values": {"status": {"Escalated": "Open"}, "priority": {"P1": "Urgent"}, "type": {"Feature": None}},
            },
            "test",
        )
        self.assertEqual(unmapped_values(self.cur, table, mapped), "")

    def test_data_the_export_does_not_have_reads_as_empty(self):
        adapt(self.conn, {"tables": {"brands": ""}})
        self.cur.execute("SELECT count(*), max(host_mapping) FROM zendesk_brands")
        self.assertEqual(self.cur.fetchone(), (0, None))


# Users with odd roles and emails: a role with a quote, braces and a percent sign, a role nobody mapped,
# a role left out on purpose, and an email with stray spaces.
CLIENT_PEOPLE = """CREATE TEMP TABLE client_people AS SELECT * FROM (VALUES
    (91, 'a@x.test', 'Staff''s {lead} 100%', now()),
    (92, '  B@X.TEST ', 'Customer', now()),
    (93, 'c@x.test', 'Customer', now()),
    (94, 'd@x.test', 'robot', now())
) AS t(person_id, email_address, kind, changed)"""
CLIENT_USERS = {
    "tables": {"users": "client_people"},
    "columns": {"users": {"id": "person_id", "email": "email_address", "role": "kind", "updated_at": "changed"}},
}


class TestUsersOfAnotherExport(StepTestCase):
    """Roles and emails as an export that is not Zendesk's may have them."""

    def setUp(self):
        self.conn = connect(readonly=False, adapted=False)
        self.cur = self.conn.cursor()
        self.cur.execute(CLIENT_PEOPLE)
        adapt(self.conn, CLIENT_USERS)

    def tearDown(self):
        self.conn.close()
        use_profile(DUMMY_PROFILE)

    def profile(self, roles):
        return profile_from_data({"name": "t", "source": CLIENT_USERS, "values": {"role": roles}}, "test")

    def test_a_role_nobody_mapped_stops_the_user_steps_and_none_becomes_an_agent_by_default(self):
        profile = self.profile({"Customer": "Customer"})
        self.assertEqual(
            unmapped_roles(self.cur, "zendesk_incremental_users", profile),
            "Users have roles that are not mapped: Staff's {lead} 100%, robot. Map them in values.role.",
        )
        use_profile(profile)
        with self.assertRaisesRegex(PlanError, "not mapped: Staff's"):
            Planner(self.conn).run(("agents",))

    def test_roles_choose_agents_and_customers_whatever_their_text(self):
        profile = self.profile(
            {"Staff's {lead} 100%": "Agent Manager", "Customer": "Customer", "robot": "Not migrated"}
        )
        self.assertEqual(unmapped_roles(self.cur, "zendesk_incremental_users", profile), "")
        use_profile(profile)
        planner = Planner(self.conn)
        plan = planner.run(("agents", "customers"))
        # Quotes, braces and percent signs in a role are safe in every query, formatted or with parameters.
        self.cur.execute(
            "SELECT id FROM zendesk_incremental_users WHERE " + profile.role_in(("Agent Manager",)) + " AND %s", (True,)
        )
        self.assertEqual(self.cur.fetchall(), [(91,)])
        self.assertEqual(plan["left_out"]["users whose role is not migrated"], [94])
        # The email with stray spaces is listed as the export has it, never trimmed into a customer.
        self.assertEqual(plan["left_out"]["users with an invalid email"], ["92: '  B@X.TEST '"])
        self.assertEqual(planner.create["HD Customer"] + planner.skip["HD Customer"], 1)


class TestValueMaps(UnitTestCase):
    def profile(self, values: dict):
        return profile_from_data({"name": "t", "values": values, "statuses": {"custom": {"901": "pending"}}}, "test")

    def test_without_values_the_built_in_maps_apply(self):
        profile = self.profile({})
        self.assertEqual(profile.status_map["pending"], ("Pending", "Paused"))
        self.assertEqual(profile.status_map["901"], ("Pending", "Paused"))
        self.assertEqual(profile.priority_map["normal"], "Medium")
        self.assertEqual(profile.ticket_type("payout_delay"), "Payout Delay")

    def test_values_name_other_records_and_keep_the_zendesk_category(self):
        profile = self.profile(
            {
                "status": {"pending": "Replied", "901": "Awaiting"},
                "priority": {"normal": "Low"},
                "ticket_type": {"payout_delay": "Payout"},
            }
        )
        self.assertEqual(profile.status_map["pending"], ("Replied", "Paused"))
        self.assertEqual(profile.status_map["901"], ("Awaiting", "Paused"))
        self.assertEqual(profile.priority_map["normal"], "Low")
        self.assertEqual(profile.ticket_type("payout_delay"), "Payout")

    def test_an_exports_own_status_takes_the_category_of_the_status_it_names(self):
        profile = self.profile({"status": {"Escalated": "Open", "On hold": "Hold"}})
        open_category = frappe.db.get_value("HD Ticket Status", "Open", "category")
        self.assertEqual(profile.status_map["Escalated"], ("Open", open_category))
        self.assertEqual(profile.status_map["On hold"], ("Hold", "Paused"))  # one the ticket step creates
        with self.assertRaisesRegex(ProfileError, "Escalated -> No such status"):
            self.profile({"status": {"Escalated": "No such status"}}).status_map

    def test_an_email_is_valid_only_as_it_is(self):
        for email, valid in (
            ("a@b.co", True),
            ("  a@b.co ", False),
            ("a b@c.co", False),
            ("ab.co", False),
            (None, False),
        ):
            self.assertEqual(valid_email(email), valid, email)
        self.assertIn("~", email_ok("u.email"))

    def test_zendesk_types_map_by_default_and_can_be_renamed_or_dropped(self):
        self.assertEqual(self.profile({}).type_map["incident"], "Incident")
        renamed = self.profile({"type": {"incident": "Bug", "task": None, "Feature": "Feature request"}})
        self.assertEqual(
            (renamed.type_map["incident"], renamed.type_map["task"], renamed.type_map["Feature"]),
            ("Bug", None, "Feature request"),
        )
