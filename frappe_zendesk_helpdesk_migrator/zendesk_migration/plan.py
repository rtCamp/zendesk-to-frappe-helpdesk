"""Plan and apply: what a migration would write, worked out before anything is written.

`plan` compares the export with the site and counts, per doctype, the records the migration would
create and the ones it would skip because they are already there, and lists every collision and every
source record it leaves out. It writes nothing. `approve` signs a plan file; `apply` runs only an
approved plan, and only while the export and the site still hold what the plan was made from, then
checks that it wrote exactly what the plan said.
"""

import getpass
import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

import frappe

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.discover import DEFAULT_TABLES, connect_source
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import active_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import (
    ERROR_COUNTER,
    get_logger,
    sanitize_group_name,
    valid_email,
)

PLAN_VERSION = 1
TICKET_PAGE = 5000
TICKET_SIDE = ("HD Ticket", "Communication", "HD Ticket Comment")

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
    "HD Ticket Comment": "",
    "File": "attached_to_doctype IN ('HD Ticket', 'Communication', 'HD Ticket Comment')",
}
EXTENDED_COUNTED = (targets.TRIGGER_CATEGORY, targets.TRIGGER, targets.AUTOMATION, targets.MACRO)


def counted() -> dict[str, str]:
    """The doctypes this site's plan counts: stock Helpdesk's, and helpdesk_extended's rules when installed."""
    return {**STOCK_COUNTED, **({d: "" for d in EXTENDED_COUNTED} if targets.extended() else {})}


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
    """The site's rows of *doctype* as the plan counts them (Files and Communications of tickets only)."""
    condition = counted().get(doctype)
    where = f" WHERE {condition}" if condition else ""
    return frappe.db.sql(f"SELECT count(*) FROM `tab{doctype}`{where}")[0][0]  # nosemgrep


def site_counts() -> dict[str, int]:
    return {doctype: site_count(doctype) for doctype in counted()}


def existing(doctype: str, names, field: str = "name") -> set:
    """Which of *names* the site already has in *field* of *doctype*, asked 1,000 at a time."""
    names, found = list(names), set()
    for i in range(0, len(names), 1000):
        found.update(str(v) for v in frappe.get_all(doctype, {field: ["in", names[i : i + 1000]]}, pluck=field))
    return found


@dataclass
class Planner:
    conn: object
    options: dict = field(default_factory=dict)
    tables: dict = field(default_factory=lambda: dict(DEFAULT_TABLES))

    def __post_init__(self):
        self.create: Counter = Counter()
        self.skip: Counter = Counter()
        self.collisions: list[int] = []
        self.left_out: dict[str, list] = {}
        self.seen: dict[str, set] = {}  # names an earlier step counted: each record is counted once

    def rows(self, query, params=None):
        from psycopg2 import sql

        composed = sql.SQL(query).format(**{k: sql.Identifier(v) for k, v in self.tables.items()})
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

    def leave_out(self, reason: str, items):
        items = sorted(items)
        if items:
            self.left_out.setdefault(reason, []).extend(items)

    # Steps -------------------------------------------------------------------

    def plan_fields(self):
        """The custom fields the run creates, and the fields whose values are not migrated."""
        from frappe_zendesk_helpdesk_migrator.zendesk_migration import custom_fields

        profile = active_profile()
        names = {f"{f['doctype']}-{f['fieldname']}" for f in custom_fields.fields_to_create(profile)}
        self.count("Custom Field", names, existing("Custom Field", names))

        mapped = {profile.category_field, *profile.ticket_field_targets}
        fields = {
            str(fid): title
            for fid, ftype, key, title in self.rows("SELECT id, type, key, title FROM {ticket_fields}")
            if custom_fields.is_custom({"type": ftype, "key": key})
        }
        used = self.rows(
            """SELECT f.value->>'id', count(*)
            FROM {tickets}, jsonb_array_elements(coalesce(custom_fields, '[]'::jsonb)) AS f(value)
            WHERE f.value->>'value' IS NOT NULL AND f.value->>'value' NOT IN ('', '[]') GROUP BY 1 ORDER BY 1"""
        )
        self.leave_out(
            "ticket fields not migrated",
            [f"{fields[fid]} ({fid}): {n} tickets" for fid, n in used if fid in fields and fid not in mapped],
        )
        user_mapped = {*profile.customer_fields, *profile.contact_fields}
        users = self.rows(
            """SELECT e.k, count(*) FROM {users}, jsonb_each(
                CASE WHEN jsonb_typeof(user_fields) = 'object' THEN user_fields ELSE '{{}}'::jsonb END) AS e(k, v)
            WHERE e.v NOT IN ('null'::jsonb, '""'::jsonb, '[]'::jsonb) GROUP BY 1 ORDER BY 1"""
        )
        self.leave_out("user fields not migrated", [f"{k}: {n} users" for k, n in users if k not in user_mapped])

    def plan_attachments(self):
        """Nothing to count: the tickets' plan counts their Files, linked or copied."""

    def plan_tag(self):
        names = {r[0] for r in self.rows("SELECT DISTINCT name FROM {tags} WHERE name IS NOT NULL")}
        self.count("Tag", names, existing("Tag", names))

    def plan_agents(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.constant import AGENT_KINDS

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

        groups = {gid: sanitize_group_name(name or "") for gid, name in self.rows("SELECT id, name FROM {groups}")}
        teams = set(groups.values())
        self.count("HD Team", teams, existing("HD Team", teams))
        with_rule = {t for t in teams if frappe.db.get_value("HD Team", t, "assignment_rule")}
        self.count("Assignment Rule", teams, with_rule)

        agent_ids = {uid: email for uid, email in rows if valid_email(email)}
        pairs = {
            (groups[gid], agent_ids[uid])
            for uid, gid in self.rows("SELECT user_id, group_id FROM {group_memberships}")
            if uid in agent_ids and gid in groups
        }
        present = {tuple(r) for r in frappe.db.sql("SELECT parent, user FROM `tabHD Team Member`")}  # nosemgrep
        self.count("HD Team Member", pairs, present)

    def plan_customers(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.constant import CUSTOMER, NOT_MIGRATED
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.customer_migrate import (
            customer_emails,
            latest_end_user,
            latest_row,
        )

        profile = active_profile()
        rows = self.rows("SELECT u.email FROM {users} u WHERE " + latest_end_user().replace("{table}", "{users}"))
        emails = {r[0] for r in rows}
        current = latest_row("u").replace("{table}", "{users}")
        customers = self.rows(
            f"SELECT u.id, u.email FROM {{users}} u WHERE {profile.role_in((CUSTOMER,), 'u.role')} AND {current}"
        )
        self.leave_out("end users without an email", [uid for uid, email in customers if not email])
        self.leave_out_invalid_emails(customers)
        self.leave_out(
            "users whose role is not migrated",
            [
                r[0]
                for r in self.rows(
                    f"SELECT u.id FROM {{users}} u WHERE {profile.role_in((NOT_MIGRATED,), 'u.role')} AND {current}"
                )
            ],
        )
        with_customer = customer_emails()
        self.count("User", emails, existing("User", emails))
        self.count("HD Customer", emails, with_customer)
        # A Contact named by the email, made with the customer unless one is already there.
        self.count("Contact", emails - with_customer, existing("Contact", emails - with_customer))

    def leave_out_invalid_emails(self, rows):
        """Users whose email is no address a User can be named by (stray spaces, no "@"): left out, with the
        email as the export has it, to be fixed there."""
        self.leave_out(
            "users with an invalid email",
            [f"{uid}: {email!r}" for uid, email in rows if email and not valid_email(email)],
        )

    def _by_id(self, doctype: str, table: str):
        ids = {str(r[0]) for r in self.rows(f"SELECT id FROM {{{table}}}")}
        self.count(doctype, ids, existing(doctype, ids))
        return ids

    def _extended_only(self, feature: str) -> bool:
        """False, and the feature listed as skipped, when helpdesk_extended is not installed."""
        if targets.extended():
            return True
        self.leave_out("skipped without helpdesk_extended", [f"{feature}: {targets.SKIP_REASON}"])
        return False

    def plan_trigger_categories(self):
        if self._extended_only("trigger categories"):
            self._by_id(targets.TRIGGER_CATEGORY, "trigger_categories")

    def _rules(self, migration, doctype: str, label: str):
        """The rules Helpdesk can hold as they are; the others are listed as left out."""
        ids = migration.translatable_ids()
        self.count(doctype, ids, existing(doctype, ids))
        self.leave_out(f"{label} left out (no exact Helpdesk equivalent)", migration.left_out_items)

    def plan_triggers(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.triggers.migrate import TriggerMigration

        if self._extended_only("triggers"):
            self._rules(TriggerMigration(dry_run=True), targets.TRIGGER, "triggers")

    def plan_automations(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.automation.migrate import AutomationMigration

        if self._extended_only("automations"):
            self._rules(AutomationMigration(dry_run=True), targets.AUTOMATION, "automations")

    def plan_macros(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.macros.migrate import migrated_macro_ids

        if not self._extended_only("macros"):
            return
        ids = {str(r[0]) for r in self.rows("SELECT id FROM {macros}")}
        self.count(targets.MACRO, ids, migrated_macro_ids(ids))

    def plan_views(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.views.migrate import ViewsMigration

        views = ViewsMigration(dry_run=True)
        manual = {}
        ids = set()
        restricted, inactive = [], []
        for view in views.iter_views():
            reason = views.manual_review_reason(view)
            if reason:
                manual[str(view["id"])] = reason
                continue
            ids.add(str(view["id"]))
            if (view.get("restriction") or {}).get("type") == "Group":
                restricted.append(str(view["id"]))
            if not view.get("active", True):
                inactive.append(str(view["id"]))
        if not targets.extended():
            self.leave_out(f"views imported without their team restriction ({targets.SKIP_REASON})", restricted)
            self.leave_out(f"views imported enabled though disabled in Zendesk ({targets.SKIP_REASON})", inactive)
        self.count("HD View", ids, existing("HD View", ids))
        self.leave_out("views for manual review", [f"{vid}: {reason}" for vid, reason in manual.items()])

    @staticmethod
    def site_ticket_creations(ids) -> dict:
        """Ticket id -> creation, for the ids the site already uses. Stock Helpdesk names tickets by a
        naming series (text), a site may use an integer id: asked as text, read back as integers."""
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import site_ticket_creations

        return site_ticket_creations(ids)

    def plan_tickets(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import local_datetime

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
            local = self.site_ticket_creations([r[0] for r in page])
            new = []
            for tid, created in page:
                if tid not in local:
                    new.append(tid)
                elif local[tid] == local_datetime(created):
                    self.skip["HD Ticket"] += 1
                else:
                    self.collisions.append(tid)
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
            planned["HD Ticket Comment"] += internal
            planned["File"] += (int(files_public) + int(files_internal)) * (2 if file_copies else 1)
            # The ticket step creates the tags its tickets carry that the site lacks.
            tags.update(
                r[0]
                for r in self.rows(
                    """SELECT DISTINCT t.value FROM {tickets}, jsonb_array_elements_text(
                        CASE WHEN jsonb_typeof(tags) = 'array' THEN tags ELSE '[]'::jsonb END) AS t(value)
                    WHERE id = ANY(%s) AND t.value <> ''""",
                    (new,),
                )
            )
        if self.collisions and self.options.get("on_collision") != "skip":
            # The ticket step stops before writing anything.
            self.leave_out("tickets: the step stops on collisions (on_collision=stop)", ["all"])
            return
        self.create.update(planned)
        self.count("Tag", tags, existing("Tag", tags))

    def run(self, steps=STEPS) -> dict:
        from frappe_zendesk_helpdesk_migrator.zendesk_migration import custom_fields

        missing = custom_fields.missing_fields(active_profile())
        if missing:
            raise PlanError(missing)
        if "agents" in steps or "customers" in steps:
            from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.customer_migrate import unmapped_roles

            with self.conn.cursor() as cur:
                unmapped = unmapped_roles(cur, self.tables["users"], active_profile())
            if unmapped:
                raise PlanError(unmapped)
        if "tickets" in steps:
            from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import unmapped_values

            with self.conn.cursor() as cur:
                unmapped = unmapped_values(cur, self.tables["tickets"], active_profile())
            if unmapped:
                raise PlanError(unmapped)
        for step in steps:
            getattr(self, f"plan_{step}")()
        if not targets.extended() and "tickets" in steps:
            self.leave_out(
                "skipped without helpdesk_extended",
                [
                    f"intents, sub-intents, sentiments and ticket triage rows: {targets.SKIP_REASON}",
                    f"extended ticket timestamps: {targets.SKIP_REASON}",
                ],
            )
        if self.collisions:
            self.leave_out("tickets whose id the site uses for another ticket", self.collisions)
        doctypes = sorted(set(self.create) | set(self.skip))
        return {
            "doctypes": {d: {"create": self.create[d], "skip": self.skip[d]} for d in doctypes},
            "collisions": sorted(self.collisions),
            "left_out": self.left_out,
        }


# ---------------------------------------------------------------------------
# The plan file
# ---------------------------------------------------------------------------


def source_counts(conn, tables=None) -> dict:
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.discover import Discovery

    return Discovery(conn, tables).table_counts()


def body_hash(plan: dict) -> str:
    body = {k: v for k, v in plan.items() if k != "approval"}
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
    """Refuse a plan that is not approved, was edited after approval, or no longer fits the export,
    the site or the profile. *site* False leaves out the site's counts, which a resumed run has changed."""
    approval = plan.get("approval")
    if not approval:
        raise PlanError("The plan is not approved: review it, then run `zendesk-helpdesk-migrator approve <plan>`.")
    if approval.get("hash") != body_hash(plan):
        raise PlanError("The plan changed after it was approved: make and approve a new plan.")
    if plan.get("version") != PLAN_VERSION:
        raise PlanError(f"The plan has version {plan.get('version')}; this migrator applies version {PLAN_VERSION}.")
    if plan.get("site") != frappe.local.site:
        raise PlanError(f"The plan was made for {plan.get('site')}, not {frappe.local.site}.")
    profile = active_profile()
    if plan["profile"]["hash"] != profile_hash(profile):
        raise PlanError(f"The profile changed since the plan was made ({plan['profile']['path']}): plan again.")
    stale = {d: (n, now) for d, n in plan["site_counts"].items() if site and (now := site_counts().get(d)) != n}
    conn = connect_source()
    try:
        sources = source_counts(conn)
    finally:
        conn.close()
    stale.update({f"source {t}": (n, sources.get(t)) for t, n in plan["source_counts"].items() if sources.get(t) != n})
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


def run_steps(plan: dict, on_step=None, skip=(), on_page=None) -> int:
    """The migration steps of the plan, in the README's order, but those in *skip*. Returns the number of
    errors logged. *on_step(step, "start" | "end")*, when given, is told as each step starts and ends, and
    *on_page()* after each page of tickets is committed."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.attachments import AttachmentMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.automation.migrate import AutomationMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.custom_fields import create_fields
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.macros.migrate import MacrosMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.tag.migrate import TagMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import TicketMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.trigger_category.migrate import TriggerCategoryMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.triggers.migrate import TriggerMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.agent_migrate import AgentMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.customer_migrate import CustomerMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.views.migrate import ViewsMigration

    options = plan["options"]
    steps = {
        "fields": lambda: create_fields(active_profile()),
        "tag": lambda: TagMigration().run(),
        "agents": lambda: AgentMigration().run(),
        "customers": lambda: CustomerMigration().run(),
        "trigger_categories": lambda: TriggerCategoryMigration().run(),
        "triggers": lambda: TriggerMigration(keep_active=options["rules_active"]).run(),
        "automations": lambda: AutomationMigration(keep_active=options["rules_active"]).run(),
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
        frappe.db.commit()
        if on_step:
            on_step(step, "end")
    return ERROR_COUNTER.count - before


def apply(plan: dict, on_step=None, resume: bool = False, skip=(), on_page=None) -> dict:
    """Run an approved plan and compare what it wrote with what it planned. *resume* continues a run that
    was interrupted, skipping the steps in *skip*: the comparison counts from the plan's own site counts."""
    check_applicable(plan, site=not resume)
    before = plan["site_counts"] if resume else site_counts()
    errors = run_steps(plan, on_step, skip, on_page)
    after = site_counts()
    written = {d: after[d] - before[d] for d in after}
    planned = {d: c["create"] for d, c in plan["doctypes"].items()}
    differences = {
        d: {"planned": planned.get(d, 0), "written": written.get(d, 0)}
        for d in sorted(set(planned) | {d for d, n in written.items() if n})
        if planned.get(d, 0) != written.get(d, 0)
    }
    return {
        "applied_at": datetime.now().isoformat(timespec="seconds"),
        "plan_hash": plan["approval"]["hash"],
        "errors": errors,
        "written": written,
        "differences": differences,
    }


def apply_plan(path: str, sample: int = 25, on_step=None) -> dict:
    """Apply an approved plan file and reconcile; write the result beside it and return it."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.reconcile import reconcile

    result = apply(read_plan(path), on_step=on_step)
    result["reconciliation"] = reconcile(sample)
    write_plan(result, path.removesuffix(".json") + ".result.json")
    for doctype, d in result["differences"].items():
        get_logger().error("%s: planned %s, written %s", doctype, d["planned"], d["written"])
    return result
