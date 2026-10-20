"""Reset: delete what a migration of the connected export wrote, so the site can be migrated again.

Records are found by the export's ids and emails, so nothing else on the site is touched; the
signed-in user and every System Manager are kept, and so are teams the site had before. The settings,
the mapping and the run history stay. A reset is a Zendesk Migration Run of type Reset, whose steps
count what each doctype lost.
"""

import frappe
from frappe import _
from frappe.utils import now

from frappe_zendesk_helpdesk_migrator.connector import jobs, mapping
from frappe_zendesk_helpdesk_migrator.connector import settings as conf
from frappe_zendesk_helpdesk_migrator.connector.runs import RUN, view
from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.discover import connect_source
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import active_profile, use_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import STANDARD_TABLES
from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.constant import AGENT_KINDS, CUSTOMER

BATCH = 1000


def start(confirm: str) -> dict:
    """Queue a reset. *confirm* must be the site's name, as typed in the page's dialog."""
    if confirm.strip() != frappe.local.site:
        raise conf.ConnectorError(_("Type the site's name, {0}, to reset it.").format(frappe.local.site))
    jobs.claim()
    if jobs.busy():
        raise conf.ConnectorError(_("A run or a reset is already in progress."))
    mapping.drop_plans()  # what they counted is about to change
    run = frappe.get_doc({"doctype": RUN, "run_type": "Reset", "status": "Queued"}).insert()
    jobs.launch(run, _("Started by {0}.").format(frappe.session.user))
    return view(run)


def reset_job(name: str, attempt: int) -> None:
    """One attempt of a reset; a resumed reset starts again, finding only what is left to delete, and adds to
    what it counted. A pause takes effect at the next batch it deletes."""
    lease = jobs.start_attempt(name, attempt)
    if not lease:
        return
    run = frappe.get_doc(RUN, name)
    rows = {row.target: row for row in run.steps}

    def counted(doctype: str, n: int):
        if not n:
            return
        frappe.db.commit()  # the batch just deleted: before the check, which reads afresh
        lease.check()
        row = rows.get(doctype)
        if not row:
            row = rows[doctype] = run.append("steps", {"step": "delete", "target": doctype, "status": "Running"})
            row.name = jobs.unique_name("step")
            row.db_insert()
        row.ok = (row.ok or 0) + n
        row.db_update()
        lease.beat(progress=True)

    try:
        kept = reset_site(counted)
        for row in run.steps:
            row.status = "Succeeded"
        jobs.finish(run, "Succeeded", f"Kept: {', '.join(kept)}" if kept else None)
    except Exception as e:
        jobs.settle(name, attempt, e)


def reset_site(note=lambda doctype, n: None) -> list[str]:
    """Delete what a migration of the connected export wrote, and only that. Returns the users kept."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.load_state import TABLE, ensure_table
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import sanitize_group_name

    use_profile(mapping.draft_profile())
    conn = connect_source()
    try:
        with conn.cursor() as cur:

            def column(query, *params):
                cur.execute(query, params)
                return [r[0] for r in cur.fetchall()]

            t = STANDARD_TABLES  # the mapped tables are under these names in this session
            profile = active_profile()
            agents = set(
                column(
                    f"SELECT DISTINCT email FROM {t['users']} WHERE {profile.role_in(AGENT_KINDS)} AND email IS NOT NULL"
                )
            )
            customers = set(
                column(
                    f"SELECT DISTINCT email FROM {t['users']} WHERE {profile.role_in((CUSTOMER,))} AND email IS NOT NULL"
                )
            )
            cur.execute(f"SELECT name, created_at FROM {t['groups']}")
            groups = {sanitize_group_name(n or ""): created for n, created in cur.fetchall()}
            tags = column(f"SELECT DISTINCT name FROM {t['tags']} WHERE name IS NOT NULL")
            views = [str(i) for i in column(f"SELECT id FROM {t['views']}")]
            rules = {
                key: [str(i) for i in column(f"SELECT id FROM {t[key]}")]
                for key in ("triggers", "automations", "trigger_categories", "macros")
            }
            last = 0
            while True:
                ids = column(f"SELECT id FROM {t['tickets']} WHERE id > %s GROUP BY id ORDER BY id LIMIT {BATCH}", last)
                if not ids:
                    break
                delete_tickets([str(i) for i in ids], note)
                last = ids[-1]
    finally:
        conn.close()

    delete_in("HD View", "name", views, note)
    if targets.extended():
        delete_in(targets.VIEW_TEAM, "parent", views, note)
        for key, doctype, child in (
            ("triggers", targets.TRIGGER, targets.TRIGGER_ACTION),
            ("automations", targets.AUTOMATION, targets.AUTOMATION_ACTION),
        ):
            delete_in(child, "parent", rules[key], note)
            delete_in(doctype, "name", rules[key], note)
        delete_in(targets.TRIGGER_CATEGORY, "name", rules["trigger_categories"], note)
        delete_macros(rules["macros"], note)

    keep = {frappe.session.user, "Administrator", "Guest"}
    keep |= set(frappe.get_all("Has Role", {"role": "System Manager", "parenttype": "User"}, pluck="parent"))
    kept = sorted((agents | customers) & keep)
    delete_people(sorted(customers - keep), note, customer=True)
    delete_people(sorted(agents - keep), note, customer=False)
    delete_teams(migrated_teams(groups), note)
    frappe.db.sql(  # nosemgrep
        "DELETE FROM `tabTag` WHERE name IN %(tags)s AND name NOT IN (SELECT tag FROM `tabTag Link`)",
        {"tags": tuple(tags) or ("",)},
    )
    ensure_table()
    frappe.db.sql(f"DELETE FROM `{TABLE}` WHERE job LIKE 'tickets|%%'")  # nosemgrep
    frappe.db.commit()
    return kept


def delete_in(doctype: str, field: str, values, note=lambda doctype, n: None) -> None:
    values = list(values)
    for i in range(0, len(values), BATCH):
        chunk = values[i : i + BATCH]
        frappe.db.sql(  # nosemgrep
            f"DELETE FROM `tab{doctype}` WHERE `{field}` IN %(values)s", {"values": tuple(chunk)}
        )
        note(doctype, frappe.db._cursor.rowcount)
    frappe.db.commit()


def delete_tickets(ids: list[str], note) -> None:
    """A page of tickets and every row that hangs off them."""
    comms = frappe.get_all(
        "Communication", {"reference_doctype": "HD Ticket", "reference_name": ["in", ids]}, pluck="name"
    )
    notes = frappe.get_all("HD Ticket Comment", {"reference_ticket": ["in", ids]}, pluck="name")
    for doctype, names in (("HD Ticket", ids), ("Communication", comms), ("HD Ticket Comment", notes)):
        if names:
            on_them = {"attached_to_doctype": doctype, "attached_to_name": ["in", names]}
            # A copied attachment holds content (a hash): deleted as a document, so its storage drops the file.
            for name in frappe.get_all("File", {**on_them, "content_hash": ["is", "set"]}, pluck="name"):
                frappe.delete_doc("File", name, force=True, ignore_permissions=True)
            frappe.db.delete("File", on_them)
            # Frappe's own timeline notes on them ("Attachment", "Attachment Removed", ...) go with them.
            frappe.db.delete("Comment", {"reference_doctype": doctype, "reference_name": ["in", names]})
    if comms:
        frappe.db.delete("Communication Link", {"parenttype": "Communication", "parent": ["in", comms]})
    delete_in("Communication", "name", comms, note)
    delete_in("HD Ticket Comment", "name", notes, note)
    frappe.db.delete("Tag Link", {"document_type": "HD Ticket", "document_name": ["in", ids]})
    frappe.db.delete("Document Follow", {"ref_doctype": "HD Ticket", "ref_docname": ["in", ids]})
    frappe.db.delete("ToDo", {"reference_type": "HD Ticket", "reference_name": ["in", ids]})
    if targets.extended():
        delete_in(targets.TRIAGE, "ticket", ids, note)
    delete_in("HD Ticket", "name", ids, note)


def delete_people(emails: list[str], note, customer: bool) -> None:
    if customer:
        names = frappe.get_all("HD Customer", {"email_id": ["in", emails]}, pluck="name") if emails else []
        delete_in("HD Customer Member", "contact_name", emails, note)
        delete_in("HD Customer Member", "parent", names, note)
        delete_in("HD Customer", "name", names, note)
        for child in ("Contact Email", "Dynamic Link"):
            delete_in(child, "parent", emails)
        delete_in("Contact", "name", emails, note)
    else:
        delete_in("HD Agent", "user", emails, note)
        delete_in("HD Team Member", "user", emails, note)
        delete_in("Assignment Rule User", "user", emails)
    delete_in("Has Role", "parent", emails)
    delete_in("Notification Settings", "name", emails)
    delete_in("User", "name", emails, note)


def migrated_teams(groups: dict) -> list[str]:
    """The teams the migration created: it gives each its Zendesk group's creation time, so a team the
    site had before (Helpdesk's own Billing, say) is never one of them."""
    from frappe.utils import get_datetime

    from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import local_datetime

    out = []
    for team in frappe.get_all("HD Team", {"name": ["in", list(groups) or [""]]}, ["name", "creation"]):
        created = groups.get(team.name)
        if (
            created
            and team.creation
            and abs((get_datetime(team.creation) - local_datetime(created)).total_seconds()) < 1
        ):
            out.append(team.name)
    return sorted(out)


def delete_teams(teams: list[str], note) -> None:
    """The migrated teams no one is left in, with their rotation rules."""
    occupied = set(frappe.get_all("HD Team Member", {"parent": ["in", teams or [""]]}, pluck="parent"))
    empty = [t for t in teams if t not in occupied and frappe.db.exists("HD Team", t)]
    rules = [r for r in frappe.get_all("HD Team", {"name": ["in", empty or [""]]}, pluck="assignment_rule") if r]
    for child in ("Assignment Rule Day", "Assignment Rule User"):
        delete_in(child, "parent", rules)
    delete_in("Assignment Rule", "name", rules, note)
    delete_in("HD Team", "name", empty, note)


def delete_macros(ids: list[str], note) -> None:
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.macros.migrate import macro_name

    description = targets.MACRO_FIELDS["description"]
    names = set(frappe.get_all(targets.MACRO, {"name": ["in", [macro_name(i) for i in ids] or [""]]}, pluck="name"))
    wanted = set(ids)
    for row in frappe.get_all(targets.MACRO, {description: ["like", "%[Zendesk ID: %"]}, ["name", description]):
        if any(f"[Zendesk ID: {i}]" in (row[description] or "") for i in wanted):
            names.add(row.name)
    for child in (targets.MACRO_ACTION, targets.MACRO_TEAM):
        delete_in(child, "parent", names)
    delete_in(targets.MACRO, "name", names, note)
