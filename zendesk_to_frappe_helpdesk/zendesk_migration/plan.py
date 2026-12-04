"""Plan and apply: what a migration would write, worked out before anything is written.

`plan` compares the export with the site and counts, per doctype, the records the migration would
create and the ones it would skip because they are already there, and lists every collision and every
source record it leaves out. It writes nothing. `approve` signs a plan file. `apply` runs only an
approved plan, and only while the export and the site still hold what the plan was made from. It then
checks that it wrote exactly what the plan said.
"""

import getpass
import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

import frappe

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.base import NOTE
from zendesk_to_frappe_helpdesk.zendesk_migration.discover import connect_source
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import active_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.source.adapter import STANDARD_TABLES
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import (
    ERROR_COUNTER,
    NAME_LENGTH,
    collation_keys,
    get_logger,
    plain,
    team_names,
    valid_email,
)

PLAN_VERSION = 1
TICKET_PAGE = 5000

# Every doctype a plan counts, with the condition that selects the rows the migration writes, so a
# count of the table before and after apply measures what apply wrote.
STOCK_COUNTED = {
    "Custom Field": "dt IN ('HD Ticket', 'HD Customer', 'Contact')",
    "Tag": "",
    "User": "",
    "HD Agent": "",
    "HD Team": "",
    "HD Team Member": "",
    "Assignment Rule": "",
    "HD Customer": "",
    "Contact": "",
    "HD View": "",
    "HD Ticket": "",
    "Communication": "reference_doctype = 'HD Ticket'",
    # Helpdesk's internal notes. Frappe's own timeline Comments on tickets have other types.
    NOTE: "reference_doctype = 'HD Ticket' AND comment_type = 'Comment'",
    "File": f"attached_to_doctype IN ('HD Ticket', 'Communication', '{NOTE}')",
}
EXTENDED_COUNTED = (targets.TRIGGER_CATEGORY, targets.TRIGGER, targets.AUTOMATION, targets.MACRO)


def counted() -> dict[str, str]:
    """The doctypes this site's plan counts: stock Helpdesk's, and frappe_helpdesk_essentials's rules when installed."""
    return {**STOCK_COUNTED, **({doctype: "" for doctype in EXTENDED_COUNTED} if targets.extended() else {})}


STEPS = (
    "fields",
    "tag",
    "agents",
    "customers",
    "trigger_categories",
    "triggers",
    "automations",
    "macros",
    "tickets",
    "attachments",
    "views",
)


class PlanError(Exception):
    pass


def site_count(doctype: str) -> int:
    """Count the site's rows of *doctype* as the plan counts them, with Files and Communications of tickets only."""
    condition = counted().get(doctype)
    where = f" WHERE {condition}" if condition else ""
    return frappe.db.sql(f"SELECT count(*) FROM `tab{doctype}`{where}")[0][0]  # nosemgrep


def site_counts() -> dict[str, int]:
    return {doctype: site_count(doctype) for doctype in counted()}


def existing(doctype: str, names, field: str = "name") -> set:
    """Return the *names* that *doctype* already holds in *field*.

    Names match as MariaDB's collation compares them, ignoring case, accents and some emoji differences, so
    asking for "BILLING" finds "Billing". Names are queried 1,000 at a time."""
    names, found = [str(name) for name in names], set()
    for start in range(0, len(names), 1000):
        found.update(
            str(value) for value in frappe.get_all(doctype, {field: ["in", names[start : start + 1000]]}, pluck=field)
        )
    if not found:
        return set()
    keys = collation_keys([*names, *found])
    stored = {keys[name] for name in found}
    return {name for name in names if keys[name] in stored}


@dataclass
class Planner:
    conn: object
    options: dict = field(default_factory=dict)
    tables: dict = field(default_factory=lambda: dict(STANDARD_TABLES))

    def __post_init__(self):
        self.create: Counter = Counter()
        self.skip: Counter = Counter()
        self.collisions: list[int] = []
        self.left_out: dict[str, list] = {}
        self.seen: dict[str, set] = {}  # Names an earlier step counted, so each record is counted once.

    def rows(self, query, params=None):
        from psycopg2 import sql

        composed = sql.SQL(query).format(**{key: sql.Identifier(table) for key, table in self.tables.items()})
        with self.conn.cursor() as cur:
            cur.execute(composed, params)
            return cur.fetchall()

    def count(self, doctype: str, wanted, present):
        seen = self.seen.setdefault(doctype, set())
        wanted = set(wanted) - seen
        new = wanted - present
        self.create[doctype] += len(new)
        self.skip[doctype] += len(wanted) - len(new)
        seen |= wanted

    def count_tags(self, names):
        """Count tags as the site stores them, so the count matches what the steps write.

        Names lose their markup and are cut to 140 characters, and names that MariaDB's collation treats as equal
        count once."""
        names = {plain(str(name))[:NAME_LENGTH] for name in names if name} - {""}
        keys = collation_keys(names)
        self.count("Tag", {keys[name] for name in names}, {keys[name] for name in existing("Tag", names)})

    def leave_out(self, reason: str, items):
        items = sorted(items)
        if items:
            self.left_out.setdefault(reason, []).extend(items)

    # Steps -------------------------------------------------------------------

    def plan_fields(self):
        """The custom fields the run creates, and the fields whose values are not migrated."""
        from zendesk_to_frappe_helpdesk.zendesk_migration import custom_fields

        profile = active_profile()
        names = {
            f"{new_field['doctype']}-{new_field['fieldname']}" for new_field in custom_fields.fields_to_create(profile)
        }
        self.count("Custom Field", names, existing("Custom Field", names))

        mapped = {profile.category_field, *profile.ticket_field_targets}
        fields = {
            str(field_id): title
            for field_id, field_type, key, title in self.rows("SELECT id, type, key, title FROM {ticket_fields}")
            if custom_fields.is_custom({"type": field_type, "key": key})
        }
        used = self.rows(
            """SELECT f.value->>'id', count(*)
            FROM {tickets}, jsonb_array_elements(coalesce(custom_fields, '[]'::jsonb)) AS f(value)
            WHERE f.value->>'value' IS NOT NULL AND f.value->>'value' NOT IN ('', '[]') GROUP BY 1 ORDER BY 1"""
        )
        self.leave_out(
            "ticket fields not migrated",
            [
                f"{fields[field_id]} ({field_id}): {tickets} tickets"
                for field_id, tickets in used
                if field_id in fields and field_id not in mapped
            ],
        )
        user_mapped = {*profile.customer_fields, *profile.contact_fields}
        users = self.rows(
            """SELECT e.k, count(*) FROM {users}, jsonb_each(
                CASE WHEN jsonb_typeof(user_fields) = 'object' THEN user_fields ELSE '{{}}'::jsonb END) AS e(k, v)
            WHERE e.v NOT IN ('null'::jsonb, '""'::jsonb, '[]'::jsonb) GROUP BY 1 ORDER BY 1"""
        )
        self.leave_out(
            "user fields not migrated", [f"{key}: {count} users" for key, count in users if key not in user_mapped]
        )

    def plan_attachments(self):
        """Count nothing. The tickets' plan already counts their Files, linked or copied."""

    def plan_tag(self):
        names = {row[0] for row in self.rows("SELECT DISTINCT name FROM {tags} WHERE name IS NOT NULL")}
        self.count_tags(names)

    def plan_agents(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.user.constant import AGENT_KINDS

        rows = self.rows(
            """SELECT id, email FROM (SELECT DISTINCT ON (id) id, email, role FROM {users}
            ORDER BY id, updated_at DESC NULLS LAST, ctid DESC) agents WHERE """
            + active_profile().role_in(AGENT_KINDS)
        )
        emails = {email for _, email in rows if valid_email(email)}
        self.leave_out("agents without an email", [uid for uid, email in rows if not email])
        self.leave_out_invalid_emails(rows)
        self.count("User", emails, existing("User", emails))
        self.count("HD Agent", emails, existing("HD Agent", emails))

        groups = team_names(self.rows("SELECT id, name FROM {groups}"))
        teams = set(groups.values())
        self.count("HD Team", teams, existing("HD Team", teams))
        with_rule = {team for team in teams if frappe.db.get_value("HD Team", team, "assignment_rule")}
        self.count("Assignment Rule", teams, with_rule)

        agent_ids = {uid: email for uid, email in rows if valid_email(email)}
        pairs = {
            (groups[str(group_id)], agent_ids[uid])
            for uid, group_id in self.rows("SELECT user_id, group_id FROM {group_memberships}")
            if uid in agent_ids and str(group_id) in groups
        }
        present = {tuple(row) for row in frappe.db.sql("SELECT parent, user FROM `tabHD Team Member`")}  # nosemgrep
        self.count("HD Team Member", pairs, present)

    def plan_customers(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.user.constant import CUSTOMER, NOT_MIGRATED
        from zendesk_to_frappe_helpdesk.zendesk_migration.user.customer_migrate import (
            customer_emails,
            latest_end_user,
            latest_row,
        )

        profile = active_profile()
        rows = self.rows("SELECT u.email FROM {users} u WHERE " + latest_end_user().replace("{table}", "{users}"))
        emails = {row[0] for row in rows}
        current = latest_row("u").replace("{table}", "{users}")
        customers = self.rows(
            f"SELECT u.id, u.email FROM {{users}} u WHERE {profile.role_in((CUSTOMER,), 'u.role')} AND {current}"
        )
        self.leave_out("end users without an email", [uid for uid, email in customers if not email])
        self.leave_out_invalid_emails(customers)
        self.leave_out(
            "users whose role is not migrated",
            [
                row[0]
                for row in self.rows(
                    f"SELECT u.id FROM {{users}} u WHERE {profile.role_in((NOT_MIGRATED,), 'u.role')} AND {current}"
                )
            ],
        )
        with_customer = customer_emails()
        self.count("User", emails, existing("User", emails))
        self.count("HD Customer", emails, with_customer)
        # The customer step creates a Contact named by the email, unless one is already there.
        self.count("Contact", emails - with_customer, existing("Contact", emails - with_customer))

    def leave_out_invalid_emails(self, rows):
        """Leave out users whose email cannot name a User, such as one with stray spaces or no "@".

        The email is listed as the export has it, so it can be fixed there."""
        self.leave_out(
            "users with an invalid email",
            [f"{uid}: {email!r}" for uid, email in rows if email and not valid_email(email)],
        )

    def _by_id(self, doctype: str, table: str):
        ids = {str(row[0]) for row in self.rows(f"SELECT id FROM {{{table}}}")}
        self.count(doctype, ids, existing(doctype, ids))

    def _extended_only(self, feature: str) -> bool:
        """Return whether frappe_helpdesk_essentials is installed. Without it, list *feature* as skipped."""
        if targets.extended():
            return True
        self.leave_out(f"skipped without {targets.TITLE}", [f"{feature}: {targets.SKIP_REASON}"])
        return False

    def plan_trigger_categories(self):
        if self._extended_only("trigger categories"):
            self._by_id(targets.TRIGGER_CATEGORY, "trigger_categories")

    def planned_users(self) -> set[str]:
        """Emails of the Users the agents and customers steps of this plan create or find."""
        return {email for email in self.seen.get("User", set()) if valid_email(email)}

    def _rules(self, migration_class, doctype: str, label: str):
        """Count the rules Helpdesk can hold as they are, and list the others as left out."""
        migration = migration_class(dry_run=True, planned_users=self.planned_users())
        try:
            ids = migration.translatable_ids()
        finally:
            migration.postgres_conn.close()
        self.count(doctype, ids, existing(doctype, ids))
        self.leave_out(f"{label} left out (no exact Helpdesk equivalent)", migration.left_out_items)

    def plan_triggers(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.triggers.migrate import TriggerMigration

        if self._extended_only("triggers"):
            self._rules(TriggerMigration, targets.TRIGGER, "triggers")

    def plan_automations(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.automation.migrate import AutomationMigration

        if self._extended_only("automations"):
            self._rules(AutomationMigration, targets.AUTOMATION, "automations")

    def plan_macros(self):
        """Count the macros Helpdesk accepts, and list the others as left out."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import MacrosMigration, migrated_macro_ids

        if not self._extended_only("macros"):
            return
        migration = MacrosMigration(dry_run=True, planned_users=self.planned_users())
        try:
            ids = migration.migratable_ids()
        finally:
            migration.postgres_conn.close()
        self.count(targets.MACRO, ids, migrated_macro_ids(ids))
        self.leave_out("macros left out (Helpdesk would refuse them)", migration.left_out_items)

    def plan_views(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.views.migrate import ViewsMigration

        migration = ViewsMigration(dry_run=True, planned_users=self.planned_users())
        manual = {}
        ids = set()
        restricted, inactive = [], []
        try:
            for view in migration.iter_views():
                reason = migration.manual_review_reason(view)
                if reason:
                    manual[str(view["id"])] = reason
                    continue
                ids.add(str(view["id"]))
                if (view.get("restriction") or {}).get("type") == "Group":
                    restricted.append(str(view["id"]))
                if not view.get("active", True):
                    inactive.append(str(view["id"]))
        finally:
            migration.postgres_conn.close()
        if not targets.extended():
            self.leave_out(f"views imported without their team restriction ({targets.SKIP_REASON})", restricted)
            self.leave_out(f"views imported enabled though disabled in Zendesk ({targets.SKIP_REASON})", inactive)
        self.count("HD View", ids, existing("HD View", ids))
        self.leave_out("views for manual review", [f"{view_id}: {reason}" for view_id, reason in manual.items()])

    @staticmethod
    def site_ticket_creations(ids) -> dict:
        """Map each of *ids* the site already uses to that ticket's creation time.

        Stock Helpdesk names tickets by a text naming series, while a site may use integer ids. The ids are
        queried as text and read back as integers."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import site_ticket_creations

        return site_ticket_creations(ids)

    def plan_tickets(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import local_datetime

        file_copies = self.options.get("ticket_file_copies", False)
        planned, tags = Counter(), set()
        last = None
        while True:
            page = self.rows(
                "SELECT id, created_at FROM {tickets} WHERE (%s IS NULL OR id > %s) ORDER BY id LIMIT %s",
                (last, last, TICKET_PAGE),
            )
            if not page:
                break
            last = page[-1][0]
            on_site = self.site_ticket_creations([row[0] for row in page])
            new = []
            for ticket_id, created in page:
                if ticket_id not in on_site:
                    new.append(ticket_id)
                elif on_site[ticket_id] == local_datetime(created):
                    self.skip["HD Ticket"] += 1
                else:
                    self.collisions.append(ticket_id)
            planned["HD Ticket"] += len(new)
            if not new:
                continue
            ((public, internal, files_public, files_internal),) = self.rows(
                """SELECT count(*) FILTER (WHERE public),
                    count(*) FILTER (WHERE NOT coalesce(public, false)),
                    coalesce(sum(jsonb_array_length(attachments)) FILTER (
                        WHERE public AND jsonb_typeof(attachments) = 'array'), 0),
                    coalesce(sum(jsonb_array_length(attachments)) FILTER (
                        WHERE NOT coalesce(public, false) AND jsonb_typeof(attachments) = 'array'), 0)
                FROM {comments} WHERE ticket_id = ANY(%s)""",
                (new,),
            )
            planned["Communication"] += public
            planned[NOTE] += internal
            # A public reply's file may get a copy on its ticket; an internal note's never does.
            planned["File"] += int(files_public) * (2 if file_copies else 1) + int(files_internal)
            # The ticket step creates the tags its tickets carry that the site lacks.
            tags.update(
                row[0]
                for row in self.rows(
                    """SELECT DISTINCT t.value FROM {tickets}, jsonb_array_elements_text(
                        CASE WHEN jsonb_typeof(tags) = 'array' THEN tags ELSE '[]'::jsonb END) AS t(value)
                    WHERE id = ANY(%s) AND t.value <> ''""",
                    (new,),
                )
            )
        if self.collisions and self.options.get("on_collision") != "skip":
            # The ticket step stops before it writes anything.
            self.leave_out("tickets: the step stops on collisions (on_collision=stop)", ["all"])
            return
        self.create.update(planned)
        self.count_tags(tags)

    def run(self, steps=STEPS) -> dict:
        from zendesk_to_frappe_helpdesk.zendesk_migration import custom_fields

        missing = custom_fields.missing_fields(active_profile())
        if missing:
            raise PlanError(missing)
        if "agents" in steps or "customers" in steps:
            from zendesk_to_frappe_helpdesk.zendesk_migration.user.customer_migrate import unmapped_roles

            with self.conn.cursor() as cur:
                unmapped = unmapped_roles(cur, self.tables["users"], active_profile())
            if unmapped:
                raise PlanError(unmapped)
        if "tickets" in steps:
            from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import unmapped_values

            with self.conn.cursor() as cur:
                unmapped = unmapped_values(cur, self.tables["tickets"], active_profile())
            if unmapped:
                raise PlanError(unmapped)
        auto_triage = targets.auto_triage_problem() if "tickets" in steps else ""
        if auto_triage:
            raise PlanError(auto_triage)
        for step in steps:
            getattr(self, f"plan_{step}")()
        if not targets.extended() and "tickets" in steps:
            self.leave_out(
                f"skipped without {targets.TITLE}",
                [
                    f"intents, sub-intents, sentiments and the tickets' AI triage fields: {targets.SKIP_REASON}",
                    f"extended ticket timestamps: {targets.SKIP_REASON}",
                ],
            )
        if self.collisions:
            self.leave_out("tickets whose id the site uses for another ticket", self.collisions)
        doctypes = sorted(set(self.create) | set(self.skip))
        return {
            "doctypes": {doctype: {"create": self.create[doctype], "skip": self.skip[doctype]} for doctype in doctypes},
            "collisions": sorted(self.collisions),
            "left_out": self.left_out,
        }


# ---------------------------------------------------------------------------
# The plan file
# ---------------------------------------------------------------------------


def source_counts(conn) -> dict:
    from zendesk_to_frappe_helpdesk.zendesk_migration.discover import Discovery

    return Discovery(conn).table_counts()


def body_hash(plan: dict) -> str:
    body = {key: value for key, value in plan.items() if key != "approval"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def build_plan(options: dict | None = None, steps=STEPS) -> dict:
    profile = active_profile()
    options = {
        "on_collision": profile.on_collision,
        "unknown_assignee": profile.unknown_assignee,
        "ticket_file_copies": False,
        "rules_active": False,
        **(options or {}),
    }
    conn = connect_source()
    try:
        planned = Planner(conn, options).run(steps)
        sources = source_counts(conn)
    finally:
        conn.close()
    return {
        "version": PLAN_VERSION,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "site": frappe.local.site,
        "profile": {"name": profile.name, "path": profile.path, "hash": profile_hash(profile)},
        "steps": list(steps),
        "options": options,
        "source_counts": sources,
        "site_counts": site_counts(),
        **planned,
    }


def profile_hash(profile) -> str:
    return hashlib.sha256(json.dumps(profile.data, sort_keys=True).encode()).hexdigest()


def approve(plan: dict, approver: str | None = None) -> dict:
    plan = dict(plan)
    plan["approval"] = {
        "by": approver or getpass.getuser(),
        "at": datetime.now().isoformat(timespec="seconds"),
        "hash": body_hash(plan),
    }
    return plan


def check_applicable(plan: dict, site: bool = True) -> None:
    """Raise PlanError for a plan that is not approved, was edited after approval, or no longer fits the
    export, the site or the profile.

    With *site* False the site's counts are not compared, because a resumed run has already changed them."""
    approval = plan.get("approval")
    if not approval:
        raise PlanError("The plan is not approved: review it, then run `zendesk-to-frappe-helpdesk approve <plan>`.")
    if approval.get("hash") != body_hash(plan):
        raise PlanError("The plan changed after it was approved: make and approve a new plan.")
    if plan.get("version") != PLAN_VERSION:
        raise PlanError(f"The plan has version {plan.get('version')}; this migrator applies version {PLAN_VERSION}.")
    if plan.get("site") != frappe.local.site:
        raise PlanError(f"The plan was made for {plan.get('site')}, not {frappe.local.site}.")
    profile = active_profile()
    if plan["profile"]["hash"] != profile_hash(profile):
        raise PlanError(f"The profile changed since the plan was made ({plan['profile']['path']}): plan again.")
    current = site_counts() if site else {}
    stale = {
        doctype: (planned, current.get(doctype))
        for doctype, planned in plan["site_counts"].items()
        if site and current.get(doctype) != planned
    }
    conn = connect_source()
    try:
        sources = source_counts(conn)
    finally:
        conn.close()
    stale.update(
        {
            f"source {table}": (planned, sources.get(table))
            for table, planned in plan["source_counts"].items()
            if sources.get(table) != planned
        }
    )
    if stale:
        raise PlanError(f"The site or the export changed since the plan was made, plan again: {stale}")


def write_plan(plan: dict, path: str) -> str:
    with open(path, "w") as f:  # nosemgrep
        json.dump(plan, f, indent=1, sort_keys=False, default=str)
        f.write("\n")
    return path


def read_plan(path: str) -> dict:
    with open(path) as f:
        return json.load(f)


def summary(plan: dict) -> str:
    lines = [f"{'Doctype':28} {'create':>9} {'skip':>9}"]
    for doctype, counts in plan["doctypes"].items():
        lines.append(f"{doctype:28} {counts['create']:>9} {counts['skip']:>9}")
    if plan["collisions"]:
        lines.append(
            f"Collisions: {len(plan['collisions'])} ticket id(s) the site uses for another ticket "
            f"(on_collision={plan['options']['on_collision']}): {plan['collisions'][:20]}"
        )
    for reason, items in plan["left_out"].items():
        lines.append(f"Left out, {reason}: {len(items)}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def run_steps(plan: dict, on_step=None, skip=(), on_page=None, activate=True) -> int:
    """Run the plan's steps in order, except those in *skip*, and return the number of errors logged.

    *on_step(step, "start" | "end")*, when given, is called as each step starts and ends. *on_page()* is
    called after each page of tickets is committed.

    Triggers and automations are always written disabled, so none can act on tickets while the run is still
    writing them: the triggers miss the bulk inserts, but the hourly automations would not. When the plan keeps
    rules active, the ones active in Zendesk are turned on after the last step, unless *activate* is False (a
    pull and migrate run turns them on when it finishes)."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.attachments import AttachmentMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.automation.migrate import AutomationMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.custom_fields import create_fields
    from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import MacrosMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.tag.migrate import TagMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import TicketMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.trigger_category.migrate import TriggerCategoryMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.triggers.migrate import TriggerMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.user.agent_migrate import AgentMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.user.customer_migrate import CustomerMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.views.migrate import ViewsMigration

    options = plan["options"]
    steps = {
        "fields": lambda: create_fields(active_profile()),
        "tag": lambda: TagMigration().run(),
        "agents": lambda: AgentMigration().run(),
        "customers": lambda: CustomerMigration().run(),
        "trigger_categories": lambda: TriggerCategoryMigration().run(),
        "triggers": lambda: TriggerMigration(keep_active=False).run(),
        "automations": lambda: AutomationMigration(keep_active=False).run(),
        "macros": lambda: MacrosMigration().run(),
        "tickets": lambda: TicketMigration(
            on_collision=options["on_collision"],
            unknown_assignee=options["unknown_assignee"],
            ticket_file_copies=options["ticket_file_copies"],
            save_files_from_url=False,
            on_page=on_page,
        ).run(),
        "attachments": lambda: AttachmentMigration(ticket_file_copies=options["ticket_file_copies"]).run(),
        "views": lambda: ViewsMigration().run(),
    }
    before = ERROR_COUNTER.count
    for step in plan["steps"]:
        if step in skip:
            continue
        get_logger().info("Applying step: %s", step)
        if on_step:
            on_step(step, "start")
        steps[step]()
        frappe.db.commit()  # nosemgrep
        if on_step:
            on_step(step, "end")
    if activate and options.get("rules_active"):
        activate_rules(plan["steps"])
    return ERROR_COUNTER.count - before


def activate_rules(steps) -> dict:
    """Turn on the migrated triggers and automations that are active in Zendesk, for the rule steps in *steps*."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.automation.migrate import (
        AutomationMigration,
        activate_automations,
    )
    from zendesk_to_frappe_helpdesk.zendesk_migration.triggers.migrate import TriggerMigration, activate_triggers

    out = {}
    if "triggers" in steps:
        out["triggers"] = activate_triggers(TriggerMigration())
    if "automations" in steps:
        out["automations"] = activate_automations(AutomationMigration())
    frappe.db.commit()  # nosemgrep
    return out


def apply(plan: dict, on_step=None, resume: bool = False, skip=(), on_page=None) -> dict:
    """Run an approved plan and compare what it wrote with what it planned.

    *resume* continues an interrupted run and skips the steps in *skip*. The comparison then counts from the
    plan's own site counts."""
    check_applicable(plan, site=not resume)
    before = plan["site_counts"] if resume else site_counts()
    errors = run_steps(plan, on_step, skip, on_page)
    after = site_counts()
    written = {doctype: after[doctype] - before[doctype] for doctype in after}
    planned = {doctype: counts["create"] for doctype, counts in plan["doctypes"].items()}
    differences = {
        doctype: {"planned": planned.get(doctype, 0), "written": written.get(doctype, 0)}
        for doctype in sorted(set(planned) | {doctype for doctype, count in written.items() if count})
        if planned.get(doctype, 0) != written.get(doctype, 0)
    }
    return {
        "applied_at": datetime.now().isoformat(timespec="seconds"),
        "plan_hash": plan["approval"]["hash"],
        "errors": errors,
        "written": written,
        "differences": differences,
    }


def apply_plan(path: str, sample: int = 25) -> dict:
    """Apply an approved plan file and reconcile, then write the result beside it and return it."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.reconcile import reconcile

    result = apply(read_plan(path))
    result["reconciliation"] = reconcile(sample)
    write_plan(result, path.removesuffix(".json") + ".result.json")
    for doctype, difference in result["differences"].items():
        get_logger().error("%s: planned %s, written %s", doctype, difference["planned"], difference["written"])
    return result
