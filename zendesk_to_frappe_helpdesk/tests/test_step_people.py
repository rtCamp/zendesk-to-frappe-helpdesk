"""Step tests: tags, agents and teams, customers, against the dummy Zendesk export."""

from collections import defaultdict

import frappe

from zendesk_to_frappe_helpdesk.zendesk_migration.tag.migrate import TagMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.user.agent_migrate import AgentMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.user.customer_migrate import CustomerMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import plain

from .utils import StepTestCase, clean_agents, clean_customers, count, delete_in, norm, table_indexes

PRE_EXISTING_TEAM = "Billing"  # A fresh Helpdesk site has this team, with its own assignment rule.


class TestTagStep(StepTestCase):
    def setUp(self):
        self.names = [tag["name"] for tag in self.src.rows("SELECT DISTINCT name FROM {tags} WHERE name IS NOT NULL")]
        delete_in("Tag", "name", self.names)
        frappe.db.commit()

    def test_every_tag_is_created(self):
        self.assertEqual(self.run_step(TagMigration), 0)
        self.assertEqual(count("Tag", {"name": ["in", self.names]}), len(self.names))


class TestAgentStep(StepTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        clean_agents(cls.src, keep_teams=(PRE_EXISTING_TEAM,))
        cls.existing_rule = cls.ensure_team_rule(PRE_EXISTING_TEAM)
        # A page ends on an agent without an email while more pages follow, and the step must keep paging.
        agents = cls.src.rows(
            "SELECT email FROM (SELECT DISTINCT ON (id) * FROM {users} WHERE role != 'end-user' "
            "ORDER BY id, updated_at DESC NULLS LAST, ctid DESC) a ORDER BY id"
        )
        cls.page_size = next(position for position, agent in enumerate(agents, start=1) if not agent["email"])
        if cls.page_size >= len(agents):
            raise RuntimeError("the dummy export needs an agent without an email before the last page")
        cls.errors = cls.run_step(AgentMigration, limit=cls.page_size)

    @staticmethod
    def ensure_team_rule(team):
        """Set the team up as on a fresh site, where it exists and has an assignment rule with no migrated members."""
        if not frappe.db.exists("HD Team", team):
            frappe.get_doc({"doctype": "HD Team", "team_name": team}).insert(ignore_permissions=True)
        rule = frappe.db.get_value("HD Team", team, "assignment_rule")
        if not rule or not frappe.db.exists("Assignment Rule", rule):
            rule = frappe.get_doc(
                {
                    "doctype": "Assignment Rule",
                    "name": f"{team} - Existing Rotation",
                    "document_type": "HD Ticket",
                    "assign_condition": f"agent_group == '{team}'",
                    "priority": 1,
                    "assignment_days": [{"day": "Monday"}],
                }
            ).insert(ignore_permissions=True)
            rule = rule.name
            frappe.db.set_value("HD Team", team, "assignment_rule", rule, update_modified=False)
        frappe.db.commit()
        return rule

    def test_no_errors_logged(self):
        self.assertEqual(self.errors, 0)

    def test_every_agent_with_an_email_is_a_system_user_enabled_as_in_zendesk(self):
        """A suspended or deactivated agent can neither sign in nor be assigned."""
        active = {
            user[0]: user[2] and not user[3] for user in self.src.users.values() if user[0] in self.src.agent_users
        }
        rows = {
            row.name: row
            for row in frappe.get_all("User", {"name": ["in", list(active)]}, ["name", "user_type", "enabled"])
        }
        self.assertEqual(set(rows), set(active))
        self.assertEqual({email for email, row in rows.items() if row.user_type != "System User"}, set())
        self.assertEqual({email for email, row in rows.items() if bool(row.enabled) != bool(active[email])}, set())
        agents = dict(frappe.get_all("HD Agent", {"name": ["in", list(active)]}, ["name", "is_active"], as_list=True))
        self.assertEqual({email for email in active if bool(agents.get(email)) != bool(active[email])}, set())
        self.assertIn(False, set(active.values()), "the dummy export should hold an agent who is not active")

    def test_every_agent_has_an_hd_agent(self):
        agents = set(frappe.get_all("HD Agent", {"user": ["in", list(self.src.agent_users)]}, pluck="user"))
        self.assertEqual(agents, set(self.src.agent_users))

    def test_roles(self):
        expected = {(email, "Agent") for email in self.src.agent_users}
        expected |= {(email, "Agent Manager") for email, role in self.src.agent_users.items() if role == "admin"}
        rows = frappe.get_all(
            "Has Role",
            {
                "parenttype": "User",
                "role": ["in", ["Agent", "Agent Manager"]],
                "parent": ["in", list(self.src.agent_users)],
            },
            ["parent", "role"],
        )
        self.assertEqual({(row.parent, row.role) for row in rows}, expected)

    def test_every_group_is_a_team(self):
        teams = set(self.src.groups.values())
        self.assertEqual(set(frappe.get_all("HD Team", {"name": ["in", list(teams)]}, pluck="name")), teams)

    def test_memberships_of_agents_are_team_members(self):
        expected = set()
        for membership in self.src.rows("SELECT user_id, group_id FROM {memberships}"):
            email = self.src.users.get(membership["user_id"], (None,))[0]
            if email in self.src.agent_users and membership["group_id"] in self.src.groups:
                expected.add((self.src.groups[membership["group_id"]], email))
        rows = frappe.get_all(
            "HD Team Member", {"parenttype": "HD Team", "user": ["in", list(self.src.agent_users)]}, ["parent", "user"]
        )
        self.assertEqual({(row.parent, row.user) for row in rows}, expected)

    def test_every_team_rule_holds_its_members(self):
        problems = {}
        for team in sorted(set(self.src.groups.values())):
            rule = frappe.db.get_value("HD Team", team, "assignment_rule")
            if not rule or not frappe.db.exists("Assignment Rule", rule):
                problems[team] = "no rule"
                continue
            members = set(frappe.get_all("HD Team Member", {"parent": team}, pluck="user"))
            users = set(frappe.get_all("Assignment Rule User", {"parent": rule}, pluck="user"))
            doc = frappe.db.get_value("Assignment Rule", rule, ["document_type", "disabled"], as_dict=True)
            if doc.document_type != "HD Ticket" or users != members:
                problems[team] = f"rule {rule} does not hold the team's members"
            elif team != PRE_EXISTING_TEAM and bool(doc.disabled) != (not members):
                problems[team] = f"rule {rule} is enabled without members or disabled with them"
        self.assertEqual(problems, {})

    def test_each_new_team_rule_rotates_in_the_order_members_were_added(self):
        for team in sorted(set(self.src.groups.values()) - {PRE_EXISTING_TEAM}):
            rule = frappe.db.get_value("HD Team", team, "assignment_rule")
            members = frappe.get_all("HD Team Member", {"parent": team}, pluck="user", order_by="name asc")
            rotation = frappe.get_all("Assignment Rule User", {"parent": rule}, pluck="user", order_by="idx asc")
            self.assertEqual(rotation, members, team)

    def test_pre_existing_team_rule_keeps_its_name_and_gets_members(self):
        """The team's own rule is kept, and the migrated members join its rotation."""
        self.assertEqual(frappe.db.get_value("HD Team", PRE_EXISTING_TEAM, "assignment_rule"), self.existing_rule)
        members = set(frappe.get_all("HD Team Member", {"parent": PRE_EXISTING_TEAM}, pluck="user"))
        self.assertTrue(members)
        self.assertEqual(
            set(frappe.get_all("Assignment Rule User", {"parent": self.existing_rule}, pluck="user")), members
        )

    def test_every_agent_has_notification_settings(self):
        emails = set(self.src.agent_users)
        self.assertEqual(
            set(frappe.get_all("Notification Settings", {"name": ["in", list(emails)]}, pluck="name")), emails
        )

    def test_agents_are_emailed_when_assigned_or_mentioned(self):
        from frappe.desk.doctype.notification_settings import notification_settings

        if not hasattr(notification_settings, "is_email_notifications_enabled_for_type"):
            self.skipTest("this Frappe decides by the settings' checkboxes")
        frappe.clear_cache(doctype="Notification Settings")
        silent = {
            (email, kind)
            for email in sorted(self.src.agent_users)[:10]
            for kind in ("Assignment", "Mention")
            if not notification_settings.is_email_notifications_enabled_for_type(email, kind)
        }
        self.assertEqual(silent, set())


class TestCustomerStep(StepTestCase):
    INDEXED = ("User", "HD Customer", "Notification Settings")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        clean_customers(cls.src)
        # Recreate Helpdesk's own unique index when the site is missing it.
        if "customer_name|unique|customer_name" not in table_indexes("HD Customer"):
            frappe.db.sql_ddl("CREATE UNIQUE INDEX `customer_name` ON `tabHD Customer` (`customer_name`)")
        cls.indexes_before = {doctype: table_indexes(doctype) for doctype in cls.INDEXED}
        # Pages of 100 customers. The keyset pages over (id, email) must neither skip nor repeat a customer.
        cls.errors = cls.run_step(CustomerMigration, limit=100)

    def test_no_errors_logged(self):
        self.assertEqual(self.errors, 0)

    def test_every_end_user_with_an_email_is_a_user_enabled_unless_suspended(self):
        rows = {
            row.name: row
            for row in frappe.get_all("User", {"name": ["in", list(self.src.customer_users)]}, ["name", "enabled"])
        }
        self.assertEqual(set(rows), set(self.src.customer_users))
        wrong = {
            email
            for email, row in rows.items()
            if bool(row.enabled)
            != (bool(self.src.customer_users[email]["active"]) and not self.src.customer_users[email]["suspended"])
        }
        self.assertEqual(wrong, set())

    def test_end_users_are_website_users(self):
        types = frappe.get_all("User", {"name": ["in", list(self.src.customer_users)]}, pluck="user_type")
        self.assertEqual(set(types), {"Website User"})

    def test_helpdesk_finds_each_contacts_customer(self):
        """Helpdesk's own lookup, used for a new ticket's customer and for the customer page."""
        from helpdesk.utils import get_customers

        customers = dict(
            frappe.get_all(
                "HD Customer", {"email_id": ["in", list(self.src.customer_users)]}, ["email_id", "name"], as_list=True
            )
        )
        wrong = {
            email: get_customers(contact=email)
            for email in sorted(customers)[::50]
            if list(get_customers(contact=email)) != [customers[email]]
        }
        self.assertEqual(wrong, {})

    def test_end_users_have_helpdesks_customer_role(self):
        """Without it Helpdesk's portal refuses them their own tickets."""
        with_role = set(
            frappe.get_all(
                "Has Role",
                {"parenttype": "User", "role": "HD Customer", "parent": ["in", list(self.src.customer_users)]},
                pluck="parent",
            )
        )
        self.assertEqual(set(self.src.customer_users) - with_role, set())

    def test_one_customer_per_email_with_a_unique_name(self):
        """A name more than one customer shares, ignoring case and surrounding spaces, gets the email appended."""

        def key(name):
            return (name or "")[:140].strip().lower()

        shared = defaultdict(int)
        for user in self.src.customer_users.values():
            shared[key(user["name"])] += 1

        def expected(email):
            # Written as plain text: no markup and no surrounding whitespace, which Frappe trims from a name.
            name = plain((self.src.customer_users[email]["name"] or "")[:140])[:140]
            if shared[key(name)] < 2:
                return name
            suffix = f" ({email})"
            return f"{name[: 140 - len(suffix)]}{suffix}"

        rows = frappe.get_all(
            "HD Customer",
            {"email_id": ["in", list(self.src.customer_users)]},
            ["email_id", "customer_name", "name", "customer_type", "primary_contact"],
        )
        self.assertEqual(len(rows), len(self.src.customer_users))
        # Each is a customer of their own, with no primary contact, whom Helpdesk would make a customer manager.
        self.assertEqual({(row.customer_type, row.primary_contact) for row in rows}, {("Individual", None)})
        self.assertEqual({row.email_id for row in rows}, set(self.src.customer_users))
        wrong = {row.email_id for row in rows if norm(row.customer_name) != norm(expected(row.email_id))}
        self.assertEqual(wrong, set())
        self.assertTrue(
            any(holders >= 2 for holders in shared.values()), "the dummy export should contain shared names"
        )

    def test_each_customer_is_found_through_its_contact(self):
        """On stock Helpdesk each customer has a Contact named by and holding the email.

        The Contact is a member of its customer through HD Customer Member, which Helpdesk's customer page and
        new tickets read.
        """
        emails = list(self.src.customer_users)
        links = dict(
            frappe.db.sql(
                """SELECT contact_name, parent FROM `tabHD Customer Member`
                WHERE parenttype = 'HD Customer' AND contact_name IN %(emails)s""",
                {"emails": emails},
            )
        )
        customers = dict(
            frappe.get_all("HD Customer", {"email_id": ["in", emails]}, ["email_id", "name"], as_list=True)
        )
        self.assertEqual(links, customers)
        contacts = frappe.get_all("Contact", {"name": ["in", emails]}, ["name", "email_id", "user"])
        self.assertEqual({contact.name for contact in contacts}, set(emails))
        self.assertTrue(all(contact.email_id == contact.name == contact.user for contact in contacts))
        primary = frappe.db.sql(
            """SELECT count(*) FROM `tabContact Email` WHERE parenttype = 'Contact' AND is_primary = 1
            AND parent IN %(emails)s AND email_id = parent""",
            {"emails": emails},
        )[0][0]
        self.assertEqual(primary, len(emails))

    def test_indexes_dropped_for_the_load_are_restored(self):
        """Every dropped index is restored, including the unique index on HD Customer.customer_name."""
        for doctype in self.INDEXED:
            self.assertEqual(table_indexes(doctype), self.indexes_before[doctype], doctype)
        self.assertIn("customer_name|unique|customer_name", table_indexes("HD Customer"))

    def test_every_customer_has_notification_settings(self):
        emails = set(self.src.customer_users)
        self.assertEqual(
            set(frappe.get_all("Notification Settings", {"name": ["in", list(emails)]}, pluck="name")), emails
        )


class TestCustomerNamesAsTheIndexComparesThem(StepTestCase):
    """Names two customers would share are found by MariaDB's own comparison.

    That comparison takes more names as one than lower-casing does, because accents and every emoji compare equal.
    """

    def setUp(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.source.adapter import adapt, connect

        self.conn = connect(readonly=False, adapted=False)
        self.conn.cursor().execute(
            """CREATE TEMP TABLE t_users AS SELECT * FROM (VALUES
                (1, 'José Pérez', 'a@example.test'), (2, 'Jose Perez', 'b@example.test'),
                (3, '🔥 Team', 'c@example.test'), (4, '🧾 Team', 'd@example.test'),
                (5, 'Ann', 'e@example.test'), (6, 'Bob', 'f@example.test'),
                (7, 'Kim' || chr(9), 'g@example.test'), (8, '<b>Kim</b>', 'h@example.test')
            ) t(id, name, email)"""
        )
        self.conn.cursor().execute(
            "ALTER TABLE t_users ADD COLUMN role text DEFAULT 'end-user'; "
            "ALTER TABLE t_users ADD COLUMN updated_at timestamptz DEFAULT now()"
        )
        adapt(self.conn, {"tables": {"users": "t_users"}})

    def tearDown(self):
        self.conn.close()

    def test_names_that_collide_in_mariadb_are_found(self):
        migration = CustomerMigration()
        migration.postgres_conn.close()  # Its own connection, left open, would hold locks other tests wait on.
        migration.postgres_conn = self.conn
        shared = migration._duplicate_customer_names()
        self.assertTrue({"José Pérez", "Jose Perez", "🔥 Team", "🧾 Team"} <= shared)
        self.assertFalse({"Ann", "Bob"} & shared)
        # Names that differ only by whitespace or markup are one name once written.
        self.assertIn("Kim", shared)
        self.assertEqual(CustomerMigration.customer_name("Kim\t", "g@example.test", shared), "Kim (g@example.test)")
