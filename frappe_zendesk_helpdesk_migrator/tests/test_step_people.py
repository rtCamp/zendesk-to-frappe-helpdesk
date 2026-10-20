"""Step tests: tags, agents and teams, customers, against the dummy Zendesk export."""

from collections import defaultdict

import frappe

from frappe_zendesk_helpdesk_migrator.zendesk_migration.tag.migrate import TagMigration
from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.agent_migrate import AgentMigration
from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.customer_migrate import CustomerMigration

from .utils import StepTestCase, clean_agents, clean_customers, count, delete_in, norm, table_indexes

PRE_EXISTING_TEAM = "Billing"  # a fresh Helpdesk site has this team, with its own assignment rule


class TestTagStep(StepTestCase):
    def setUp(self):
        self.names = [r["name"] for r in self.src.rows("SELECT DISTINCT name FROM {tags} WHERE name IS NOT NULL")]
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
        # Pages that end on an agent without an email, while more pages follow: the step must keep paging.
        agents = cls.src.rows(
            "SELECT email FROM (SELECT DISTINCT ON (id) * FROM {users} WHERE role != 'end-user' "
            "ORDER BY id, updated_at DESC NULLS LAST, ctid DESC) a ORDER BY id"
        )
        cls.page_size = next(i for i, agent in enumerate(agents, start=1) if not agent["email"])
        assert cls.page_size < len(agents), "the dummy export needs an agent without an email before the last page"
        cls.errors = cls.run_step(AgentMigration, limit=cls.page_size)

    @staticmethod
    def ensure_team_rule(team):
        """The team as on a fresh site: it exists and has an assignment rule with no migrated members."""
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
        active = {u[0]: u[2] and not u[3] for u in self.src.users.values() if u[0] in self.src.agent_users}
        rows = {
            r.name: r for r in frappe.get_all("User", {"name": ["in", list(active)]}, ["name", "user_type", "enabled"])
        }
        self.assertEqual(set(rows), set(active))
        self.assertEqual({e for e, r in rows.items() if r.user_type != "System User"}, set())
        self.assertEqual({e for e, r in rows.items() if bool(r.enabled) != bool(active[e])}, set())
        agents = dict(frappe.get_all("HD Agent", {"name": ["in", list(active)]}, ["name", "is_active"], as_list=True))
        self.assertEqual({e for e in active if bool(agents.get(e)) != bool(active[e])}, set())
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
        self.assertEqual({(r.parent, r.role) for r in rows}, expected)

    def test_every_group_is_a_team(self):
        teams = set(self.src.groups.values())
        self.assertEqual(set(frappe.get_all("HD Team", {"name": ["in", list(teams)]}, pluck="name")), teams)

    def test_memberships_of_agents_are_team_members(self):
        expected = set()
        for r in self.src.rows("SELECT user_id, group_id FROM {memberships}"):
            email = self.src.users.get(r["user_id"], (None,))[0]
            if email in self.src.agent_users and r["group_id"] in self.src.groups:
                expected.add((self.src.groups[r["group_id"]], email))
        rows = frappe.get_all(
            "HD Team Member", {"parenttype": "HD Team", "user": ["in", list(self.src.agent_users)]}, ["parent", "user"]
        )
        self.assertEqual({(r.parent, r.user) for r in rows}, expected)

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

    def test_pre_existing_team_rule_keeps_its_name_and_gets_members(self):
        """N3: the team's own rule is kept and the migrated members join its rotation."""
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


class TestCustomerStep(StepTestCase):
    INDEXED = ("User", "HD Customer", "Notification Settings")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        clean_customers(cls.src)
        # Helpdesk's own unique index; a site migrated before the plan item 13 fix may have lost it.
        if "customer_name|unique|customer_name" not in table_indexes("HD Customer"):
            frappe.db.sql_ddl("CREATE UNIQUE INDEX `customer_name` ON `tabHD Customer` (`customer_name`)")
        cls.indexes_before = {doctype: table_indexes(doctype) for doctype in cls.INDEXED}
        # Pages of 100: the keyset pages over (id, email) must neither skip nor repeat a customer.
        cls.errors = cls.run_step(CustomerMigration, limit=100)

    def test_no_errors_logged(self):
        self.assertEqual(self.errors, 0)

    def test_every_end_user_with_an_email_is_a_user_enabled_unless_suspended(self):
        rows = {
            r.name: r
            for r in frappe.get_all("User", {"name": ["in", list(self.src.customer_users)]}, ["name", "enabled"])
        }
        self.assertEqual(set(rows), set(self.src.customer_users))
        wrong = {
            email
            for email, r in rows.items()
            if bool(r.enabled)
            != (bool(self.src.customer_users[email]["active"]) and not self.src.customer_users[email]["suspended"])
        }
        self.assertEqual(wrong, set())

    def test_end_users_are_website_users(self):
        """N1."""
        types = frappe.get_all("User", {"name": ["in", list(self.src.customer_users)]}, pluck="user_type")
        self.assertEqual(set(types), {"Website User"})

    def test_helpdesk_finds_each_contacts_customer(self):
        """As Helpdesk asks it, for a new ticket's customer and the customer page."""
        from helpdesk.utils import get_customers

        customers = dict(
            frappe.get_all(
                "HD Customer", {"email_id": ["in", list(self.src.customer_users)]}, ["email_id", "name"], as_list=True
            )
        )
        wrong = {
            e: get_customers(contact=e)
            for e in sorted(customers)[::50]
            if list(get_customers(contact=e)) != [customers[e]]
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
        """Plan item 13: shared names (case- and space-insensitive) get the email appended."""

        def key(name):
            return (name or "")[:140].strip().lower()

        shared = defaultdict(int)
        for user in self.src.customer_users.values():
            shared[key(user["name"])] += 1

        def expected(email):
            name = (self.src.customer_users[email]["name"] or "")[:140]
            if shared[key(name)] < 2:
                return name
            suffix = f" ({email})"
            return f"{name[: 140 - len(suffix)]}{suffix}".strip()

        rows = frappe.get_all(
            "HD Customer",
            {"email_id": ["in", list(self.src.customer_users)]},
            ["email_id", "customer_name", "name", "primary_contact"],
        )
        self.assertEqual(len(rows), len(self.src.customer_users))
        self.assertEqual({r.email_id for r in rows}, set(self.src.customer_users))
        wrong = {r.email_id for r in rows if norm(r.customer_name) != norm(expected(r.email_id))}
        self.assertEqual(wrong, set())
        self.assertTrue(any(n >= 2 for n in shared.values()), "the dummy export should contain shared names")

    def test_each_customer_is_found_through_its_contact(self):
        """Stock Helpdesk: a Contact named by the email, with the email, a member of its customer (Helpdesk's
        HD Customer Member, which its customer page and new tickets read)."""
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
        self.assertEqual({c.name for c in contacts}, set(emails))
        self.assertTrue(all(c.email_id == c.name == c.user for c in contacts))
        primary = frappe.db.sql(
            """SELECT count(*) FROM `tabContact Email` WHERE parenttype = 'Contact' AND is_primary = 1
            AND parent IN %(emails)s AND email_id = parent""",
            {"emails": emails},
        )[0][0]
        self.assertEqual(primary, len(emails))

    def test_indexes_dropped_for_the_load_are_restored(self):
        """Plan item 13: including the unique index on HD Customer.customer_name."""
        for doctype in self.INDEXED:
            self.assertEqual(table_indexes(doctype), self.indexes_before[doctype], doctype)
        self.assertIn("customer_name|unique|customer_name", table_indexes("HD Customer"))

    def test_every_customer_has_notification_settings(self):
        emails = set(self.src.customer_users)
        self.assertEqual(
            set(frappe.get_all("Notification Settings", {"name": ["in", list(emails)]}, pluck="name")), emails
        )


class TestCustomerNamesAsTheIndexComparesThem(StepTestCase):
    """Names two customers would share are found by MariaDB's own comparison, which takes more names as one
    than lower-casing: accents and every emoji compare equal there (a random account merged 11 people)."""

    def setUp(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import adapt, connect

        self.conn = connect(readonly=False, adapted=False)
        self.conn.cursor().execute(
            """CREATE TEMP TABLE t_users AS SELECT * FROM (VALUES
                (1, 'José Pérez', 'a@example.test'), (2, 'Jose Perez', 'b@example.test'),
                (3, '🔥 Team', 'c@example.test'), (4, '🧾 Team', 'd@example.test'),
                (5, 'Ann', 'e@example.test'), (6, 'Bob', 'f@example.test')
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
        migration.postgres_conn.close()  # its own, left open, would hold locks other tests wait on
        migration.postgres_conn = self.conn
        shared = migration._duplicate_customer_names()
        self.assertTrue({"José Pérez", "Jose Perez", "🔥 Team", "🧾 Team"} <= shared)
        self.assertFalse({"Ann", "Bob"} & shared)
