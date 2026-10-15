"""Fingerprint of everything a full migration of the dummy export writes: row counts and column hashes.

A full migration with the `dummy` test profile (fixtures/dummy.yaml) must keep writing what it wrote
when the baseline was recorded. There is one baseline per target: stock Helpdesk
(fixtures/dummy_baseline_stock.json) and, once helpdesk_extended exists, Helpdesk with it
(fixtures/dummy_baseline_extended.json). `record()` runs the whole migration twice on a clean site and
stores the fingerprint; a column that differs between those two runs (a timestamp of the run, say) is
listed as volatile there and left out of the comparison.

Random document names are made deterministic while the migration runs, so link columns that hold
them (a ticket's customer, a rule's parent) are compared too.

    bench --site zdtest-stock.localhost execute frappe_zendesk_helpdesk_migrator.tests.fingerprint.record --kwargs "{'force': True}"
"""

import hashlib
import itertools
import json
import os
from contextlib import contextmanager
from unittest.mock import patch

import frappe

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets

from .utils import DUMMY_PROFILE, ERROR_COUNTER, Source, clean_agents, clean_customers, clean_tickets, delete_in

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")

# Helpdesk creates these on a fresh site; the migration only adds to them.
FRESH_STATUSES = {"Open", "Replied", "Resolved", "Closed", "Paused"}
FRESH_TICKET_TYPES = {"Unspecified", "Question", "Bug", "Incident"}

TICKET_SIDE = ("HD Ticket", "Communication", "HD Ticket Comment")

# Columns Helpdesk changes at run time, not the migration: the round robin's last pick on a team rule
# moves whenever any ticket is created on the site.
RUNTIME_COLUMNS = {"Assignment Rule": ("last_user", "modified")}

# Doctypes whose rows came out in a different order in each process: only their columns are compared.
UNORDERED: dict[str, str] = {}

# helpdesk_extended's doctypes the migration writes, each parent with its child tables.
EXTENDED_TABLES = (
    (targets.TRIGGER, (targets.TRIGGER_ACTION,)),
    (targets.AUTOMATION, (targets.AUTOMATION_ACTION,)),
    (targets.MACRO, (targets.MACRO_ACTION, targets.MACRO_TEAM)),
    (targets.TRIGGER_CATEGORY, ()),
    (targets.INTENT, ()),
    (targets.SUB_INTENT, ()),
    (targets.SENTIMENT, ()),
    (targets.TRIAGE, ()),
)


def baseline_path() -> str:
    return os.path.join(FIXTURES, f"dummy_baseline_{'extended' if targets.extended() else 'stock'}.json")


def doctype_filters(src: Source) -> dict[str, str]:
    """Doctype -> SQL condition selecting the rows the migration writes (empty: the whole table)."""
    emails = sorted({*src.agent_users, *src.customer_users})
    in_emails = "({})".format(", ".join(frappe.db.escape(e) for e in emails))
    ticket_side = "({})".format(", ".join(frappe.db.escape(d) for d in TICKET_SIDE))
    teams = sorted(set(src.groups.values()))
    in_teams = "({})".format(", ".join(frappe.db.escape(t) for t in teams))
    tags = [r["name"] for r in src.rows("SELECT DISTINCT name FROM {tags} WHERE name IS NOT NULL")]
    in_tags = "({})".format(", ".join(frappe.db.escape(t) for t in sorted(tags)) or "''")
    in_rules = "({})".format(", ".join(frappe.db.escape(f"{t} - Support Rotation") for t in teams))
    filters = {
        "User": f"name IN {in_emails}",
        "Has Role": f"parent IN {in_emails}",
        "Notification Settings": f"name IN {in_emails}",
        "Contact": f"name IN {in_emails}",
        "Contact Email": f"parenttype = 'Contact' AND parent IN {in_emails}",
        "HD Customer Member": f"contact_name IN {in_emails}",
        # The export's agents and teams; a site may have others (Helpdesk's own "Support Rotation" rule
        # changes with whatever else runs on the site).
        "HD Agent": f"name IN {in_emails}",
        "HD Team": f"name IN {in_teams}",
        "HD Team Member": f"parent IN {in_teams} AND user IN {in_emails}",
        "Assignment Rule": f"name IN {in_rules}",
        "Assignment Rule Day": f"parent IN {in_rules}",
        "Assignment Rule User": f"parent IN {in_rules} AND user IN {in_emails}",
        "HD Customer": f"email_id IN {in_emails}",
        "Tag": f"name IN {in_tags}",
        "HD View": "",
        "HD Ticket Status": "",
        "HD Ticket Type": "",
        "HD Ticket": "",
        "HD Ticket Comment": "",
        "Communication": "reference_doctype = 'HD Ticket'",
        "File": f"attached_to_doctype IN {ticket_side}",
        "Tag Link": "document_type = 'HD Ticket'",
        "Document Follow": "ref_doctype = 'HD Ticket'",
        "ToDo": "reference_type = 'HD Ticket'",
    }
    if targets.extended():
        filters[targets.VIEW_TEAM] = ""
        for parent, children in EXTENDED_TABLES:
            filters.update({doctype: "" for doctype in (parent, *children)})
    return filters


def clean_all(src: Source):
    """Remove everything the migration writes, keeping what a fresh Helpdesk site has (scratch sites only)."""
    clean_tickets()
    clean_agents(src)
    clean_customers(src)
    delete_in("Tag", "name", [r["name"] for r in src.rows("SELECT DISTINCT name FROM {tags} WHERE name IS NOT NULL")])
    frappe.db.delete("HD View", {"dt": "HD Ticket"})
    if targets.extended():
        frappe.db.sql(f"DELETE FROM `tab{targets.VIEW_TEAM}`")  # nosemgrep
        for parent, children in EXTENDED_TABLES:
            for doctype in (*children, parent):
                frappe.db.sql(f"DELETE FROM `tab{doctype}`")  # nosemgrep
    frappe.db.delete("HD Ticket Status", {"name": ["not in", list(FRESH_STATUSES)]})
    frappe.db.delete("HD Ticket Type", {"name": ["not in", list(FRESH_TICKET_TYPES)]})
    # HD Team Member takes names from a sequence: restart it after the rows that are left.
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
    """Every step, in the order the README gives; returns the number of errors logged."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.automation.migrate import AutomationMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.macros.migrate import MacrosMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.tag.migrate import TagMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import TicketMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.trigger_category.migrate import TriggerCategoryMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.triggers.migrate import TriggerMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.agent_migrate import AgentMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.customer_migrate import CustomerMigration
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.views.migrate import ViewsMigration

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
    if value is None:
        return "\x00"
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def fingerprint(src: Source, exclude: dict[str, list[str]] | None = None) -> dict:
    """{doctype: {"rows": n, "row_hash": h, "columns": {column: h}}} over the rows the migration writes.

    The row hash covers every column not excluded, so it notices a value moving between rows; the
    column hashes say which column changed.
    """
    exclude = exclude or {}
    exclude = {d: (*exclude.get(d, ()), *RUNTIME_COLUMNS.get(d, ())) for d in {*exclude, *RUNTIME_COLUMNS}}
    out = {}
    for doctype, condition in doctype_filters(src).items():
        where = f" WHERE {condition}" if condition else ""
        rows = frappe.db.sql(f"SELECT * FROM `tab{doctype}`{where}", as_dict=True)  # nosemgrep
        columns = sorted(c for c in (rows[0] if rows else {}) if c not in exclude.get(doctype, ()))
        column_hashes = {
            c: hashlib.sha1("\n".join(sorted(_canonical(r[c]) for r in rows)).encode()).hexdigest() for c in columns
        }
        row_lines = sorted("\x1f".join(_canonical(r[c]) for c in columns) for r in rows)
        out[doctype] = {
            "rows": len(rows),
            "row_hash": hashlib.sha1("\n".join(row_lines).encode()).hexdigest(),
            "columns": column_hashes,
        }
    return out


def migrate_and_fingerprint(src: Source, exclude=None, **ticket_kwargs) -> tuple[int, dict]:
    clean_all(src)
    from .test_step_tickets import reset_ticket_sequence

    reset_ticket_sequence()
    errors = run_full_migration(**ticket_kwargs)
    return errors, fingerprint(src, exclude)


def differences(expected: dict, actual: dict, unordered=()) -> dict:
    """Doctype -> what differs: row counts, and the columns whose hashes differ (or the row hash alone).

    For an *unordered* doctype a row hash alone is no difference: its rows come out in a different
    order in each process, so only each column's values (compared as a multiset) must match.
    """
    out = {}
    for doctype in sorted(set(expected) | set(actual)):
        want, got = expected.get(doctype), actual.get(doctype)
        if want is None or got is None:
            out[doctype] = "missing from " + ("the baseline" if want is None else "this run")
            continue
        if want == got:
            continue
        diff = {}
        if want["rows"] != got["rows"]:
            diff["rows"] = (want["rows"], got["rows"])
        columns = sorted(
            c for c in set(want["columns"]) | set(got["columns"]) if want["columns"].get(c) != got["columns"].get(c)
        )
        if columns:
            diff["columns"] = columns
        if not diff:
            if doctype in unordered:
                continue
            diff["row_hash"] = "values moved between rows"
        out[doctype] = diff
    return out


def record(force=False):
    """Run the full migration twice with the dummy profile and store this target's fingerprint, minus
    columns that differ between the runs. The stored baseline is the reference the code is held to:
    replace it (force=True) only for a change meant to alter what the migration writes."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import use_profile

    path = baseline_path()
    if os.path.exists(path) and not force:
        raise SystemExit(f"{path} exists; pass force=True to replace it")
    use_profile(DUMMY_PROFILE)
    src = Source()
    errors_1, first = migrate_and_fingerprint(src)
    errors_2, second = migrate_and_fingerprint(src)
    volatile = {
        doctype: sorted(
            c for c in second[doctype]["columns"] if first[doctype]["columns"].get(c) != second[doctype]["columns"][c]
        )
        for doctype in second
    }
    volatile = {doctype: columns for doctype, columns in volatile.items() if columns}
    stable = fingerprint(src, volatile)
    with open(path, "w") as f:
        record = {"errors": errors_2, "volatile": volatile, "unordered": UNORDERED, "doctypes": stable}
        json.dump(record, f, indent=1, sort_keys=True)
        f.write("\n")
    print(f"errors: {errors_1}, {errors_2}")
    print("volatile columns:", json.dumps(volatile, indent=1))
    print({doctype: v["rows"] for doctype, v in stable.items()})
