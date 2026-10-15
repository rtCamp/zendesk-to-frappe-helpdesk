"""Shared helpers for the migrator's tests.

Step tests run one migration step against the dummy Zendesk export in Postgres (container
zendesk-dummy-pg, see the site's config.toml) and assert the site's data. The migrator commits as it
goes, so step tests clean the tables they check before running instead of relying on rollback.
"""

import datetime
import os
import tomllib
import unittest
from collections import defaultdict
from decimal import Decimal
from functools import cached_property

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import convert_utc_to_system_timezone, get_datetime

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import use_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import ERROR_COUNTER, sanitize_group_name

# Default source table names, as the migrator's commands use them.
SOURCE = {
    "tickets": "zendesk_incremental_tickets",
    "comments": "zendesk_ticket_comments",
    "scores": "zendesk_ticket_scores",
    "metrics": "zendesk_ticket_metric_events",
    "notifications": "zendesk_email_notifications",
    "ticket_fields": "zendesk_ticket_fields",
    "users": "zendesk_incremental_users",
    "groups": "zendesk_groups",
    "memberships": "zendesk_group_memberships",
    "tags": "zendesk_tags",
    "trigger_categories": "zendesk_trigger_categories",
    "triggers": "zendesk_triggers",
    "automations": "zendesk_automations",
    "macros": "zendesk_macros",
    "views": "zendesk_views",
}

# The test profile, built by `init` from the dummy export (see fixtures/dummy_answers.yaml).
DUMMY_PROFILE = os.path.join(os.path.dirname(__file__), "fixtures", "dummy.yaml")
EXTENDED_SKIP_MESSAGE = "install helpdesk_extended on zdtest-hdx.localhost first"
SKIP_MESSAGE = "start zendesk-dummy-pg first: the dummy Zendesk Postgres is not reachable ({})"


def local(value):
    """A Zendesk UTC timestamp as the naive site-local datetime the migrator stores."""
    if not value:
        return None
    return convert_utc_to_system_timezone(get_datetime(value)).replace(tzinfo=None)


def norm(value):
    """Normalise a value so source-derived and database values compare equal."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=None).isoformat(sep=" ")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        seconds = int(value.total_seconds())
        return f"{seconds // 3600:02}:{seconds % 3600 // 60:02}:{seconds % 60:02}.{value.microseconds:06}"
    if isinstance(value, datetime.time):
        return f"{value.hour:02}:{value.minute:02}:{value.second:02}.{value.microsecond:06}"
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Decimal | float):
        return round(float(value), 6)
    return value


def mismatches(expected_by_id: dict, actual_by_id: dict) -> dict:
    """Fields that differ, per id: {id: {field: (expected, actual)}}. Empty when everything matches."""
    out = {}
    for key in sorted(expected_by_id):
        actual = actual_by_id.get(key)
        for field, value in expected_by_id[key].items():
            got = None if actual is None else norm(actual.get(field))
            if norm(value) != got:
                out.setdefault(key, {})[field] = (norm(value), got)
    return out


class Source:
    """Read access to the dummy Zendesk export, with the reference data the expectations need."""

    def __init__(self):
        import psycopg2

        with open(frappe.get_site_path("config.toml"), "rb") as f:
            pg = tomllib.load(f)["postgres"]
        self.conn = psycopg2.connect(
            host=pg["host"],
            port=pg.get("port", 5432),
            dbname=pg["database"],
            user=pg["username"],
            password=pg["password"],
            connect_timeout=3,
        )
        self.conn.set_session(readonly=True, autocommit=True)

    def rows(self, query, params=None):
        from psycopg2.extras import RealDictCursor

        with self.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(query.format(**SOURCE), params)
            return cur.fetchall()

    def value(self, query, params=None):
        with self.conn.cursor() as cur:
            cur.execute(query.format(**SOURCE), params)
            value = cur.fetchone()[0]
        return int(value) if isinstance(value, Decimal) else value

    @cached_property
    def users(self):
        """Zendesk user id -> (email, role, active, suspended, name); the latest row wins."""
        rows = self.rows("SELECT id, email, role, active, suspended, name FROM {users} ORDER BY id, updated_at")
        return {r["id"]: (r["email"], r["role"], r["active"], r["suspended"], r["name"]) for r in rows}

    def user_email(self, user_id):
        """Requester, submitter or comment author: ids missing from the export become Administrator."""
        if not user_id:
            return None
        return self.users[user_id][0] if user_id in self.users else "Administrator"

    def agent_user(self, user_id):
        """Assignee or follower under --unknown-assignee unassigned: ids missing from the export are left out."""
        if not user_id or user_id not in self.users:
            return None
        return self.users[user_id][0]

    @cached_property
    def agent_ids(self):
        return {uid for uid, u in self.users.items() if u[1] and u[1] != "end-user"}

    @cached_property
    def agent_users(self):
        """Agents and admins with an email: email -> role."""
        return {u[0]: u[1] for u in self.users.values() if u[1] != "end-user" and u[0]}

    @cached_property
    def customer_users(self):
        """End users per email: each user as their last updated row says, then the highest id per email
        (an address a user no longer has is no one's): email -> row."""
        rows = self.rows(
            """SELECT DISTINCT ON (email) id, email, name, active, suspended FROM (
                SELECT DISTINCT ON (id) * FROM {users} ORDER BY id, updated_at DESC NULLS LAST, ctid DESC
            ) current WHERE role = 'end-user' AND email IS NOT NULL ORDER BY email, id DESC"""
        )
        return {r["email"]: r for r in rows}

    @cached_property
    def groups(self):
        return {r["id"]: sanitize_group_name(r["name"]) for r in self.rows("SELECT id, name FROM {groups}")}

    @cached_property
    def field_keys(self):
        return {str(r["id"]): r["key"] for r in self.rows("SELECT id, key FROM {ticket_fields}")}

    def custom_field_values(self, ticket):
        values = {}
        for field in ticket["custom_fields"] or []:
            key = self.field_keys.get(str(field.get("id")))
            if key:
                values[key] = field.get("value")
        return values


def source_or_skip() -> Source:
    try:
        return Source()
    except Exception as e:
        raise unittest.SkipTest(SKIP_MESSAGE.format(e)) from e


def extended_or_skip():
    """Skip a test of helpdesk_extended's features on a site without the app."""
    targets.reset()
    if not targets.extended():
        raise unittest.SkipTest(EXTENDED_SKIP_MESSAGE)


class StepTestCase(IntegrationTestCase):
    """Base for tests that run migration steps against the dummy export, with the dummy profile."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        targets.reset()
        use_profile(DUMMY_PROFILE)
        cls.src = source_or_skip()

    @staticmethod
    def run_step(migration_class, **kwargs) -> int:
        """Run one migration; return how many errors it logged (a command exits 1 when this is not 0)."""
        before = ERROR_COUNTER.count
        migration_class(**kwargs).run()
        frappe.db.commit()
        return ERROR_COUNTER.count - before


def count(doctype, filters=None) -> int:
    return frappe.db.count(doctype, filters or {})


def table_indexes(doctype) -> set[str]:
    """Indexes of a table as "name|unique|columns" strings."""
    keys = defaultdict(list)
    unique = {}
    for row in frappe.db.sql(f"SHOW INDEX FROM `tab{doctype}`", as_dict=True):  # nosemgrep
        keys[row.Key_name].append((row.Seq_in_index, row.Column_name))
        unique[row.Key_name] = not row.Non_unique
    return {
        f"{name}|{'unique' if unique[name] else 'index'}|{','.join(c for _, c in sorted(cols))}"
        for name, cols in keys.items()
    }


# ---------------------------------------------------------------------------
# Cleanup: remove what a step creates, so each test starts from the same state
# ---------------------------------------------------------------------------


def delete_in(doctype, field, values):
    values = list(values)
    for i in range(0, len(values), 1000):
        frappe.db.delete(doctype, {field: ["in", values[i : i + 1000]]})


def clean_tickets():
    """Delete every ticket and the rows that hang off tickets (scratch sites only)."""
    for doctype in ("HD Ticket", "HD Ticket Comment", *((targets.TRIAGE,) if targets.extended() else ())):
        frappe.db.sql(f"DELETE FROM `tab{doctype}`")  # nosemgrep
    frappe.db.delete("Communication", {"reference_doctype": "HD Ticket"})
    frappe.db.delete("File", {"attached_to_doctype": ["in", ["HD Ticket", "HD Ticket Comment", "Communication"]]})
    frappe.db.delete("Tag Link", {"document_type": "HD Ticket"})
    frappe.db.delete("Document Follow", {"ref_doctype": "HD Ticket"})
    frappe.db.delete("ToDo", {"reference_type": "HD Ticket"})
    id_map = frappe.get_site_path("zendesk_ticket_id_map.jsonl")
    if os.path.exists(id_map):
        os.remove(id_map)
    frappe.db.commit()


def clean_agents(src: Source, keep_teams=("Billing",)):
    """Delete migrated agents, their roles and settings, and the teams and rules the agent step creates.

    Teams in *keep_teams* exist on a fresh Helpdesk site; only their migrated members are removed.
    """
    emails = list(src.agent_users)
    delete_in("Has Role", "parent", emails)
    delete_in("HD Agent", "user", emails)
    delete_in("Notification Settings", "name", emails)
    delete_in("HD Team Member", "user", emails)
    delete_in("Assignment Rule User", "user", emails)
    delete_in("User", "name", emails)
    teams = [t for t in set(src.groups.values()) if t not in keep_teams]
    rules = [f"{t} - Support Rotation" for t in teams]
    delete_in("Assignment Rule Day", "parent", rules)
    delete_in("Assignment Rule User", "parent", rules)
    delete_in("Assignment Rule", "name", rules)
    delete_in("HD Team Member", "parent", teams)
    delete_in("HD Team", "name", teams)
    frappe.db.commit()


def clean_customers(src: Source):
    """Delete migrated end users and their customers, contacts and settings: every end-user address in the
    export, also ones a user no longer has, so an earlier run's leftovers go too."""
    rows = src.rows("SELECT DISTINCT email FROM {users} WHERE role = 'end-user' AND email IS NOT NULL")
    emails = sorted({r["email"] for r in rows} | set(src.customer_users))
    customers = frappe.get_all("HD Customer", {"email_id": ["in", emails]}, pluck="name") if emails else []
    delete_in("HD Customer Member", "contact_name", emails)
    delete_in("HD Customer Member", "parent", customers)
    delete_in("HD Customer", "email_id", emails)
    for child in ("Contact Email", "Dynamic Link"):
        for i in range(0, len(emails), 1000):
            frappe.db.delete(child, {"parenttype": "Contact", "parent": ["in", emails[i : i + 1000]]})
    delete_in("Contact", "name", emails)
    delete_in("Notification Settings", "name", emails)
    delete_in("Has Role", "parent", emails)
    delete_in("User", "name", emails)
    frappe.db.commit()


def ensure_people(src: Source):
    """Agents, teams and customers in place, for steps that look them up."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.agent_migrate import AgentMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.customer_migrate import CustomerMigration

    if count("HD Agent", {"user": ["in", list(src.agent_users)]}) < len(src.agent_users):
        AgentMigration().run()
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.customer_migrate import customer_emails

    if len(customer_emails() & set(src.customer_users)) < len(src.customer_users):
        CustomerMigration().run()
    frappe.db.commit()
