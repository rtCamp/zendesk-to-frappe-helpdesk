"""Reconciliation checks whether the site holds what the export holds.

For every table the plan counts, the report lists the records still missing, which a plan would create
now, and the ones left out on purpose. Then a fixed sample of tickets and customers is compared field by
field with the export. For a ticket that is its subject, status, priority, creation and requester, and how
many public replies, internal notes and attachments it has.
"""

from datetime import datetime

import frappe

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.base import NOTE, NOTE_FILTERS, safe_text
from zendesk_to_frappe_helpdesk.zendesk_migration.discover import connect_source
from zendesk_to_frappe_helpdesk.zendesk_migration.plan import STEPS, Planner
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import active_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.user.constant import CUSTOMER
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import (
    NAME_LENGTH,
    email_ok,
    requester_email,
    ticket_subject,
    valid_email,
)


def sample_tickets(planner: Planner, size: int) -> dict:
    """Compare *size* tickets spread over the export with the site.

    The sample is ordered by a hash of the id, so every run checks the same tickets. A ticket that
    `ticket run-missing` inserted is found under its Frappe name, from the default id map file, and its
    internal comment that names the source ticket is not counted as a note.
    """
    from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import local_datetime
    from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate_frappe_style import load_id_map

    rows = planner.rows(
        """SELECT t.id, t.subject, t.description, t.status, t.priority, t.created_at, u.email, u.found, t.requester_id,
            (SELECT count(*) FROM {comments} c WHERE c.ticket_id = t.id AND c.public),
            (SELECT count(*) FROM {comments} c WHERE c.ticket_id = t.id AND NOT coalesce(c.public, false)),
            (SELECT coalesce(sum(jsonb_array_length(c.attachments)), 0) FROM {comments} c
                WHERE c.ticket_id = t.id AND jsonb_typeof(c.attachments) = 'array')
        FROM {tickets} t
        LEFT JOIN LATERAL (SELECT email, true AS found FROM {users} WHERE id = t.requester_id
            ORDER BY updated_at DESC NULLS LAST LIMIT 1) u ON true
        ORDER BY md5(t.id::text) LIMIT %s""",
        (size,),
    )
    status_map = active_profile().status_map
    renamed = load_id_map()
    mismatches = []
    for (
        ticket_id,
        subject,
        description,
        status,
        priority,
        created,
        email,
        found,
        requester_id,
        public,
        internal,
        attachments,
    ) in rows:
        name = renamed.get(str(ticket_id), str(ticket_id))
        ticket = frappe.db.get_value(
            "HD Ticket", name, ["subject", "status", "priority", "creation", "raised_by"], as_dict=True
        )
        if not ticket:
            mismatches.append({"ticket": ticket_id, "problem": "missing"})
            continue
        communications = frappe.get_all(
            "Communication", {"reference_doctype": "HD Ticket", "reference_name": name}, pluck="name"
        )
        notes = frappe.get_all(NOTE, {**NOTE_FILTERS, "reference_name": name}, pluck="name")
        source_notes = 1 if str(ticket_id) in renamed else 0
        files = frappe.db.count(
            "File",
            {"attached_to_doctype": "Communication", "attached_to_name": ["in", communications or [""]]},
        ) + frappe.db.count("File", {"attached_to_doctype": NOTE, "attached_to_name": ["in", notes or [""]]})
        expected = {
            # As the insert stores it.
            "subject": safe_text(ticket_subject(subject, description), length=NAME_LENGTH),
            "status": status_map.get(status or "", ("Open", "Open"))[0],
            "priority": active_profile().priority_map.get(priority or ""),
            "creation": local_datetime(created),
            # The same rule as the ticket step. A user whose email cannot name a User has none, and an id missing
            # from the users export maps to the unknown author. Without a valid email it is a placeholder.
            "requester": requester_email(
                email
                if valid_email(email)
                else None
                if found or requester_id is None
                else active_profile().unknown_author,
                requester_id,
            ),
            "public replies": public,
            "internal notes": internal,
            "attachments": int(attachments),
        }
        actual = {
            "subject": ticket.subject or "",
            "status": ticket.status,
            "priority": ticket.priority,
            "creation": ticket.creation,
            "requester": ticket.raised_by,
            "public replies": len(communications),
            "internal notes": len(notes) - source_notes,
            "attachments": files,
        }
        differ = {field: (expected[field], actual[field]) for field in expected if expected[field] != actual[field]}
        if differ:
            mismatches.append(
                {
                    "ticket": ticket_id,
                    "differs": {field: [str(want), str(got)] for field, (want, got) in differ.items()},
                }
            )
    return {"checked": len(rows), "mismatches": mismatches}


def sample_customers(planner: Planner, size: int) -> dict:
    """Check that *size* end-user emails, the same ones on every run, each have a User and an HD Customer."""
    emails = [
        row[0]
        for row in planner.rows(
            f"""SELECT DISTINCT ON (md5(email)) email FROM {{users}}
            WHERE {active_profile().role_in((CUSTOMER,))} AND {email_ok("email")} ORDER BY md5(email) LIMIT %s""",
            (size,),
        )
    ]
    from zendesk_to_frappe_helpdesk.zendesk_migration.user.customer_migrate import customer_emails

    with_customer = customer_emails()
    mismatches = []
    for email in emails:
        problems = []
        if not frappe.db.exists("User", email):
            problems.append("no user")
        if email not in with_customer:
            problems.append("no customer")
        if problems:
            mismatches.append({"email": email, "problems": problems})
    return {"checked": len(emails), "mismatches": mismatches}


def reconcile(sample: int = 25) -> dict:
    """Compare the site with the export and return the report."""
    conn = connect_source()
    try:
        planner = Planner(conn, {"on_collision": "skip"})
        planned = planner.run(STEPS)
        tickets = sample_tickets(planner, sample)
        customers = sample_customers(planner, sample)
    finally:
        conn.close()
    missing = {doctype: counts["create"] for doctype, counts in planned["doctypes"].items() if counts["create"]}
    report = {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "site": frappe.local.site,
        "profile": active_profile().name,
        "present": {doctype: counts["skip"] for doctype, counts in planned["doctypes"].items()},
        "missing": missing,
        "collisions": planned["collisions"],
        "left_out": {reason: len(items) for reason, items in planned["left_out"].items()},
        "skipped_features": targets.skipped_features(),
        "samples": {"tickets": tickets, "customers": customers},
    }
    report["ok"] = not missing and not tickets["mismatches"] and not customers["mismatches"]
    return report


def summary(report: dict) -> str:
    """The report as text for the terminal."""
    lines = [f"{'Doctype':28} {'present':>9} {'missing':>9}"]
    for doctype, present in report["present"].items():
        lines.append(f"{doctype:28} {present:>9} {report['missing'].get(doctype, 0):>9}")
    for reason, count in report["left_out"].items():
        lines.append(f"Left out, {reason}: {count}")
    for feature in report["skipped_features"]:
        lines.append(f"Skipped: {feature}")
    for kind, result in report["samples"].items():
        lines.append(f"Sampled {kind}: {result['checked']} checked, {len(result['mismatches'])} differ")
    lines.append("OK" if report["ok"] else "NOT OK: see the report file")
    return "\n".join(lines)
