"""Reconciliation: does the site hold what the export holds?

For every table the plan counts, the records still missing (what a plan would create now) and the ones
left out on purpose. Then a fixed sample of tickets and customers is compared field by field with the
export: a ticket's subject, status, priority, creation and requester, and how many public replies,
internal notes and attachments it has.
"""

from datetime import datetime

import frappe

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.discover import connect_source
from frappe_zendesk_helpdesk_migrator.zendesk_migration.plan import STEPS, Planner
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import active_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.constant import CUSTOMER
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import email_ok


def sample_tickets(planner: Planner, size: int) -> dict:
    """*size* tickets spread over the export, the same ones on every run (ordered by a hash of the id)."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import local_datetime

    rows = planner.rows(
        """SELECT t.id, t.subject, t.status, t.priority, t.created_at, u.email,
            (SELECT count(*) FROM {comments} c WHERE c.ticket_id = t.id AND c.public),
            (SELECT count(*) FROM {comments} c WHERE c.ticket_id = t.id AND NOT coalesce(c.public, false)),
            (SELECT coalesce(sum(jsonb_array_length(c.attachments)), 0) FROM {comments} c
                WHERE c.ticket_id = t.id AND jsonb_typeof(c.attachments) = 'array')
        FROM {tickets} t
        LEFT JOIN LATERAL (SELECT email FROM {users} WHERE id = t.requester_id
            ORDER BY updated_at DESC NULLS LAST LIMIT 1) u ON true
        ORDER BY md5(t.id::text) LIMIT %s""",
        (size,),
    )
    status_map = active_profile().status_map
    mismatches = []
    for tid, subject, status, priority, created, email, public, internal, attachments in rows:
        ticket = frappe.db.get_value(
            "HD Ticket", tid, ["subject", "status", "priority", "creation", "raised_by"], as_dict=True
        )
        if not ticket:
            mismatches.append({"ticket": tid, "problem": "missing"})
            continue
        comms = frappe.get_all(
            "Communication", {"reference_doctype": "HD Ticket", "reference_name": str(tid)}, pluck="name"
        )
        notes = frappe.get_all("HD Ticket Comment", {"reference_ticket": str(tid)}, pluck="name")
        files = frappe.db.count(
            "File",
            {"attached_to_doctype": "Communication", "attached_to_name": ["in", comms or [""]]},
        ) + frappe.db.count(
            "File", {"attached_to_doctype": "HD Ticket Comment", "attached_to_name": ["in", notes or [""]]}
        )
        expected = {
            "subject": (subject or "")[:140],
            "status": status_map.get(status or "", ("Open", "Open"))[0],
            "priority": active_profile().priority_map.get(priority or ""),
            "creation": local_datetime(created),
            "requester": email or "Administrator",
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
            "public replies": len(comms),
            "internal notes": len(notes),
            "attachments": files,
        }
        differ = {k: (expected[k], actual[k]) for k in expected if expected[k] != actual[k]}
        if differ:
            mismatches.append({"ticket": tid, "differs": {k: [str(a), str(b)] for k, (a, b) in differ.items()}})
    return {"checked": len(rows), "mismatches": mismatches}


def sample_customers(planner: Planner, size: int) -> dict:
    emails = [
        r[0]
        for r in planner.rows(
            f"""SELECT DISTINCT ON (md5(email)) email FROM {{users}}
            WHERE {active_profile().role_in((CUSTOMER,))} AND {email_ok("email")} ORDER BY md5(email) LIMIT %s""",
            (size,),
        )
    ]
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.customer_migrate import customer_emails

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


def reconcile(sample: int = 25, steps=STEPS) -> dict:
    conn = connect_source()
    try:
        planner = Planner(conn, {"on_collision": "skip"})
        planned = planner.run(steps)
        tickets = sample_tickets(planner, sample)
        customers = sample_customers(planner, sample)
    finally:
        conn.close()
    missing = {d: c["create"] for d, c in planned["doctypes"].items() if c["create"]}
    report = {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "site": frappe.local.site,
        "profile": active_profile().name,
        "present": {d: c["skip"] for d, c in planned["doctypes"].items()},
        "missing": missing,
        "collisions": planned["collisions"],
        "left_out": {reason: len(items) for reason, items in planned["left_out"].items()},
        "skipped_features": targets.skipped_features(),
        "samples": {"tickets": tickets, "customers": customers},
    }
    report["ok"] = not missing and not tickets["mismatches"] and not customers["mismatches"]
    return report


def summary(report: dict) -> str:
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
