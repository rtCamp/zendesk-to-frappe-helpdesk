"""Fingerprint of everything a full migration of the dummy export writes: row counts and column hashes.

A full migration with the `dummy` test profile (fixtures/dummy.yaml) must keep writing what it wrote
when the baseline was recorded. There is one baseline per target. Stock Helpdesk uses
fixtures/dummy_baseline_stock.json, and Helpdesk with frappe_helpdesk_essentials uses
fixtures/dummy_baseline_extended.json.

`record()` runs the whole migration twice on a clean site and stores the fingerprint. A column that
differs between those two runs, such as a timestamp of the run, is listed as volatile and left out of
the comparison.

Random document names are made deterministic while the migration runs. Link columns that hold them,
such as a ticket's customer or a rule's parent, are therefore compared too.

    bench --site zdtest-stock.localhost execute zendesk_to_frappe_helpdesk.tests.fingerprint.record --kwargs "{'force': True}"
"""

import hashlib
import itertools
import json
import os
from contextlib import contextmanager
from unittest.mock import patch

import frappe

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.base import NOTE
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import ERROR_COUNTER

from .utils import DUMMY_PROFILE, Source, clean_agents, clean_customers, clean_tickets, delete_in

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")

# Helpdesk creates these on a fresh site. The migration only adds to them.
FRESH_STATUSES = {"Open", "Replied", "Resolved", "Closed", "Paused"}
FRESH_TICKET_TYPES = {"Unspecified", "Question", "Bug", "Incident"}

TICKET_SIDE = ("HD Ticket", "Communication", NOTE)

# Teams Helpdesk creates, each with its rule, when a site is installed. The migration keeps a team that already
# exists and only adds its members and rule users, so the team's and rule's own rows, with the install's timestamps
# and random child names, are left out of the comparison.
HELPDESK_TEAMS = ("Billing", "Product Experts")

# Columns that Helpdesk changes at run time, not the migration. The round robin's last pick on a team
# rule moves whenever any ticket is created on the site.
RUNTIME_COLUMNS = {"Assignment Rule": ("last_user", "modified")}

# frappe_helpdesk_essentials's doctypes the migration writes, each parent with its child tables.
EXTENDED_TABLES = (
    (targets.TRIGGER, (targets.TRIGGER_ACTION,)),
    (targets.AUTOMATION, (targets.AUTOMATION_ACTION,)),
    (targets.MACRO, (targets.MACRO_ACTION, targets.MACRO_TEAM)),
    (targets.TRIGGER_CATEGORY, ()),
    (targets.INTENT, ()),
    (targets.SUB_INTENT, ()),
    (targets.SENTIMENT, ()),
)


def baseline_path() -> str:
    return os.path.join(FIXTURES, f"dummy_baseline_{'extended' if targets.extended() else 'stock'}.json")


def doctype_filters(src: Source) -> dict[str, str]:
    """Doctype -> SQL condition selecting the rows the migration writes.

    An empty condition selects the whole table.
    """
    emails = sorted({*src.agent_users, *src.customer_users})
    in_emails = "({})".format(", ".join(frappe.db.escape(email) for email in emails))
    ticket_side = "({})".format(", ".join(frappe.db.escape(doctype) for doctype in TICKET_SIDE))
    teams = sorted(set(src.groups.values()))
    in_teams = "({})".format(", ".join(frappe.db.escape(team) for team in teams))
    own_teams = [team for team in teams if team not in HELPDESK_TEAMS]
    in_own_teams = "({})".format(", ".join(frappe.db.escape(team) for team in own_teams))
    tags = [row["name"] for row in src.rows("SELECT DISTINCT name FROM {tags} WHERE name IS NOT NULL")]
    in_tags = "({})".format(", ".join(frappe.db.escape(tag) for tag in sorted(tags)) or "''")
    in_rules = "({})".format(", ".join(frappe.db.escape(f"{team} - Support Rotation") for team in teams))
    in_own_rules = "({})".format(", ".join(frappe.db.escape(f"{team} - Support Rotation") for team in own_teams))
    filters = {
        "User": f"name IN {in_emails}",
        "Has Role": f"parent IN {in_emails}",
        "Notification Settings": f"name IN {in_emails}",
        "Contact": f"name IN {in_emails}",
        "Contact Email": f"parenttype = 'Contact' AND parent IN {in_emails}",
        "HD Customer Member": f"contact_name IN {in_emails}",
        # Only the export's agents and teams. A site may have others, and Helpdesk's own
        # "Support Rotation" rule changes with whatever else runs on the site.
        "HD Agent": f"name IN {in_emails}",
        "HD Team": f"name IN {in_own_teams}",
        "HD Team Member": f"parent IN {in_teams} AND user IN {in_emails}",
        "Assignment Rule": f"name IN {in_own_rules}",
        "Assignment Rule Day": f"parent IN {in_own_rules}",
        "Assignment Rule User": f"parent IN {in_rules} AND user IN {in_emails}",
        "HD Customer": f"email_id IN {in_emails}",
        "Tag": f"name IN {in_tags}",
        "HD View": "",
        "HD Ticket Status": "",
        "HD Ticket Type": "",
        "HD Ticket": "",
        NOTE: "reference_doctype = 'HD Ticket' AND comment_type = 'Comment'",
        "Communication": "reference_doctype = 'HD Ticket'",
        "File": f"attached_to_doctype IN {ticket_side}",
        "Tag Link": "document_type = 'HD Ticket'",
        "Document Follow": "ref_doctype = 'HD Ticket'",
        "ToDo": "reference_type = 'HD Ticket'",
    }
    if frappe.db.table_exists("Notification Type Preference"):  # Frappe 16.60 and later
        filters["Notification Type Preference"] = f"parent IN {in_emails}"
    if targets.extended():
        filters[targets.VIEW_TEAM] = ""
        for parent, children in EXTENDED_TABLES:
            filters.update({doctype: "" for doctype in (parent, *children)})
    return filters


def clean_all(src: Source):
    """Remove everything the migration writes, keeping what a fresh Helpdesk site has. Only for scratch sites."""
    clean_tickets()
    clean_agents(src)
    clean_customers(src)
    tags = [row["name"] for row in src.rows("SELECT DISTINCT name FROM {tags} WHERE name IS NOT NULL")]
    delete_in("Tag", "name", tags)
    frappe.db.delete("HD View", {"dt": "HD Ticket"})
    if targets.extended():
        frappe.db.sql(f"DELETE FROM `tab{targets.VIEW_TEAM}`")  # nosemgrep
        for parent, children in EXTENDED_TABLES:
            for doctype in (*children, parent):
                frappe.db.sql(f"DELETE FROM `tab{doctype}`")  # nosemgrep
    frappe.db.delete("HD Ticket Status", {"name": ["not in", list(FRESH_STATUSES)]})
    frappe.db.delete("HD Ticket Type", {"name": ["not in", list(FRESH_TICKET_TYPES)]})
    # HD Team Member takes its names from a sequence. Restart it after the rows that are left.
    (last,) = frappe.db.sql("SELECT coalesce(max(name), 0) FROM `tabHD Team Member`")[0]
    frappe.db.sql_ddl(f"ALTER SEQUENCE `hd_team_member_id_seq` RESTART WITH {int(last) + 1}")
    frappe.db.commit()


@contextmanager
def deterministic_names():
    """Hash names from a counter instead of the clock and randomness, for one migration run."""
    counter = itertools.count(1)
    with (
        patch("frappe.model.naming._get_timestamp_prefix", lambda: "fp"),
        patch("frappe.model.naming._generate_random_string", lambda length=10: f"{next(counter):0{length}x}"),
        patch("frappe.generate_hash", lambda txt=None, length=56: f"fp{next(counter):0{length - 2}x}"),
    ):
        yield


def run_full_migration(**ticket_kwargs) -> int:
    """Run every step in the order the README gives and return the number of errors logged."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.automation.migrate import AutomationMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import MacrosMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.tag.migrate import TagMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import TicketMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.trigger_category.migrate import TriggerCategoryMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.triggers.migrate import TriggerMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.user.agent_migrate import AgentMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.user.customer_migrate import CustomerMigration
    from zendesk_to_frappe_helpdesk.zendesk_migration.views.migrate import ViewsMigration

    before = ERROR_COUNTER.count
    with deterministic_names():
        for step in (
            TagMigration,
            AgentMigration,
            CustomerMigration,
            TriggerCategoryMigration,
            TriggerMigration,
            AutomationMigration,
            MacrosMigration,
        ):
            step().run()
            frappe.db.commit()
        TicketMigration(save_files_from_url=False, post_load=False, **ticket_kwargs).run()
        frappe.db.commit()
        ViewsMigration().run()
        frappe.db.commit()
    return ERROR_COUNTER.count - before


def _canonical(value) -> str:
    """A column value as text for hashing. NULL gets a marker so it differs from an empty string."""
    if value is None:
        return "\x00"
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def fingerprint(src: Source, exclude: dict[str, list[str]] | None = None) -> dict:
    """{doctype: {"rows": n, "row_hash": h, "columns": {column: h}}} over the rows the migration writes.

    The row hash covers every column not excluded, so it notices a value moving between rows. The
    column hashes say which column changed.
    """
    exclude = exclude or {}
    exclude = {
        doctype: (*exclude.get(doctype, ()), *RUNTIME_COLUMNS.get(doctype, ()))
        for doctype in {*exclude, *RUNTIME_COLUMNS}
    }
    result = {}
    for doctype, condition in doctype_filters(src).items():
        where = f" WHERE {condition}" if condition else ""
        rows = frappe.db.sql(f"SELECT * FROM `tab{doctype}`{where}", as_dict=True)  # nosemgrep
        columns = sorted(column for column in (rows[0] if rows else {}) if column not in exclude.get(doctype, ()))
        column_hashes = {
            column: hashlib.sha1("\n".join(sorted(_canonical(row[column]) for row in rows)).encode()).hexdigest()
            for column in columns
        }
        row_lines = sorted("\x1f".join(_canonical(row[column]) for column in columns) for row in rows)
        result[doctype] = {
            "rows": len(rows),
            "row_hash": hashlib.sha1("\n".join(row_lines).encode()).hexdigest(),
            "columns": column_hashes,
        }
    return result


def migrate_and_fingerprint(src: Source, exclude=None, **ticket_kwargs) -> tuple[int, dict]:
    """Clean the site, run the full migration and return its error count and fingerprint."""
    clean_all(src)
    from .test_step_tickets import reset_ticket_sequence

    reset_ticket_sequence()
    errors = run_full_migration(**ticket_kwargs)
    return errors, fingerprint(src, exclude)


def differences(expected: dict, actual: dict) -> dict:
    """Doctype -> what differs: the row count, the columns whose hashes differ, or else the row hash."""
    result = {}
    for doctype in sorted(set(expected) | set(actual)):
        want, got = expected.get(doctype), actual.get(doctype)
        if want is None or got is None:
            result[doctype] = "missing from " + ("the baseline" if want is None else "this run")
            continue
        if want == got:
            continue
        diff = {}
        if want["rows"] != got["rows"]:
            diff["rows"] = (want["rows"], got["rows"])
        columns = sorted(
            column
            for column in set(want["columns"]) | set(got["columns"])
            if want["columns"].get(column) != got["columns"].get(column)
        )
        if columns:
            diff["columns"] = columns
        if not diff:
            diff["row_hash"] = "values moved between rows"
        result[doctype] = diff
    return result


def record(force=False):
    """Run the full migration twice with the dummy profile and store this target's fingerprint.

    Columns that differ between the two runs are stored as volatile and left out. The stored baseline is
    the reference the code is held to, so replace it (force=True) only for a change meant to alter what
    the migration writes.
    """
    from zendesk_to_frappe_helpdesk.zendesk_migration.profile import use_profile

    path = baseline_path()
    if os.path.exists(path) and not force:
        raise SystemExit(f"{path} exists; pass force=True to replace it")
    use_profile(DUMMY_PROFILE)
    src = Source()
    errors_1, first = migrate_and_fingerprint(src)
    errors_2, second = migrate_and_fingerprint(src)
    volatile = {
        doctype: sorted(
            column
            for column in second[doctype]["columns"]
            if first[doctype]["columns"].get(column) != second[doctype]["columns"][column]
        )
        for doctype in second
    }
    volatile = {doctype: columns for doctype, columns in volatile.items() if columns}
    stable = fingerprint(src, volatile)
    with open(path, "w") as baseline_file:
        baseline = {"errors": errors_2, "volatile": volatile, "doctypes": stable}
        json.dump(baseline, baseline_file, indent=1, sort_keys=True)
        baseline_file.write("\n")
    print(f"errors: {errors_1}, {errors_2}")
    print("volatile columns:", json.dumps(volatile, indent=1))
    print({doctype: entry["rows"] for doctype, entry in stable.items()})
