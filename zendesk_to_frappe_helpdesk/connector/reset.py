"""Reset deletes what a migration of the connected export wrote, so the site can be migrated again.

Records are found by the export's ids and emails, so nothing else on the site is touched. The signed-in user,
every System Manager and the teams the site had before are kept. The settings, the mapping and the run history
stay. A reset is a Zendesk Migration Run of type Reset, and its steps count what each doctype lost.
"""

import frappe
from frappe import _

from zendesk_to_frappe_helpdesk.connector import jobs, mapping
from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.connector.runs import RUN, view
from zendesk_to_frappe_helpdesk.zendesk_migration import ledger, targets
from zendesk_to_frappe_helpdesk.zendesk_migration.discover import connect_source
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import active_profile, use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.source.adapter import STANDARD_TABLES
from zendesk_to_frappe_helpdesk.zendesk_migration.user.constant import AGENT_KINDS, CUSTOMER

BATCH = 1000


def start(confirm: str) -> dict:
    """Queue a reset. *confirm* must be the site's name, as typed in the page's dialog."""
    if confirm.strip() != frappe.local.site:
        raise conf.ConnectorError(_("Type the site's name, {0}, to reset it.").format(frappe.local.site))
    jobs.claim()
    if jobs.busy():
        raise conf.ConnectorError(_("A run or a reset is already in progress."))
    mapping.drop_plans()  # What the plans counted is about to change.
    run = frappe.get_doc({"doctype": RUN, "run_type": "Reset", "status": "Queued"}).insert()
    jobs.launch(run, _("Started by {0}.").format(frappe.session.user))
    return view(run)


def reset_job(name: str, attempt: int) -> None:
    """One attempt of a reset.

    A resumed reset starts again, finds only what is left to delete, and adds to what it counted. A pause takes
    effect at the next batch it deletes.
    """
    lease = jobs.start_attempt(name, attempt)
    if not lease:
        return
    run = frappe.get_doc(RUN, name)
    rows = {row.target: row for row in run.steps}

    def counted(doctype: str, deleted: int):
        if not deleted:
            return
        # Commit the batch just deleted before the check, which rolls back to read afresh.
        frappe.db.commit()
        lease.check()
        row = rows.get(doctype)
        if not row:
            row = rows[doctype] = run.append("steps", {"step": "delete", "target": doctype, "status": "Running"})
            row.name = jobs.unique_name("step")
            row.db_insert()
        row.ok = (row.ok or 0) + deleted
        row.db_update()
        lease.beat(progress=True)

    try:
        kept = reset_site(counted)
        for row in run.steps:
            row.status = "Succeeded"
        if kept:
            jobs.note(name, _("Kept: {0}.").format(", ".join(kept)))
        jobs.finish(run, "Succeeded")
    except Exception as e:
        jobs.settle(name, attempt, e)


def reset_site(note) -> list[str]:
    """Delete what a migration of the connected export wrote, and only that. Return the users kept.

    *note* is called with each doctype and the number of its rows deleted.
    """
    from zendesk_to_frappe_helpdesk.zendesk_migration.load_state import TABLE, ensure_table
    from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import ticket_tags
    from zendesk_to_frappe_helpdesk.zendesk_migration.utils import team_names

    use_profile(mapping.draft_profile())
    copy = pulled_everything()
    frappe.flags.zendesk_source_file = copy
    try:
        conn = connect_source()
    finally:
        frappe.flags.zendesk_source_file = None
    try:
        with conn.cursor() as cur:

            def column(query, *params):
                cur.execute(query, params)
                return [row[0] for row in cur.fetchall()]

            tables = STANDARD_TABLES  # In this session the mapped tables are reachable under their standard names.
            profile = active_profile()
            agents = set(
                column(
                    f"SELECT DISTINCT email FROM {tables['users']} WHERE {profile.role_in(AGENT_KINDS)} AND email IS NOT NULL"
                )
            )
            customers = set(
                column(
                    f"SELECT DISTINCT email FROM {tables['users']} WHERE {profile.role_in((CUSTOMER,))} AND email IS NOT NULL"
                )
            )
            cur.execute(f"SELECT id, name, created_at FROM {tables['groups']}")
            rows = cur.fetchall()
            names = team_names((group_id, name) for group_id, name, _created in rows)
            groups = {names[str(group_id)]: created for group_id, _name, created in rows}
            # The account's tags, plus the tags only its tickets carry. Zendesk lists only the 20,000 most used tags.
            tags = column(f"SELECT DISTINCT name FROM {tables['tags']} WHERE name IS NOT NULL")
            tags += column(
                f"""SELECT DISTINCT t.value FROM {tables["tickets"]}, jsonb_array_elements_text(
                    CASE WHEN jsonb_typeof(tags) = 'array' THEN tags ELSE '[]'::jsonb END) AS t(value)
                WHERE t.value <> ''"""
            )
            tags = sorted(set(ticket_tags(tags)))  # Cleaned and cut as the steps named them.
            views = [str(view_id) for view_id in column(f"SELECT id FROM {tables['views']}")]
            rules = {
                key: [str(rule_id) for rule_id in column(f"SELECT id FROM {tables[key]}")]
                for key in ("triggers", "automations", "trigger_categories", "macros")
            }
            last = 0
            while True:
                ids = column(
                    f"SELECT id FROM {tables['tickets']} WHERE id > %s GROUP BY id ORDER BY id LIMIT {BATCH}", last
                )
                if not ids:
                    break
                delete_tickets([str(ticket_id) for ticket_id in ids], note)
                last = ids[-1]
    finally:
        conn.close()
        if copy:
            from zendesk_to_frappe_helpdesk.zendesk_migration.source import staging

            staging.remove(copy)
    # Every ticket a pull and migrate run wrote, whatever the files hold now.
    migrated = [str(ticket_id) for ticket_id in ledger.ids_migrated()]
    for start in range(0, len(migrated), BATCH):
        delete_tickets(migrated[start : start + BATCH], note)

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
    frappe.db.sql(f"DELETE FROM `{TABLE}` WHERE job LIKE 'tickets|%%' OR job LIKE 'live|%%'")  # nosemgrep
    ledger.clear()
    frappe.db.commit()
    from zendesk_to_frappe_helpdesk.connector.live import remove_slices

    remove_slices()  # The round files a failed run left behind.
    return kept


def pulled_everything() -> str | None:
    """For a Zendesk account, a sealed copy of the pull file to read, removed after the reset.

    The pull file holds everything ever pulled, while the active file can be the fields pull alone, when a pull and
    migrate run stopped before it sealed. The copy keeps the latest copy of each record, as a sealed file does, so
    lists read once per pass count each record once; users keep every copy. None reads the active file."""
    import os

    from zendesk_to_frappe_helpdesk.connector import pull
    from zendesk_to_frappe_helpdesk.zendesk_migration.source import staging

    if conf.settings().source != conf.ZENDESK or not os.path.exists(pull.pull_path()):
        return None
    target = staging.path_of("reset-source.duckdb")
    # Every copy of each user stays: a user whose email changed during a pull and migrate run can have been
    # migrated under either email.
    staging.seal(pull.pull_path(), target, keep_all=(STANDARD_TABLES["users"],))
    return target


def delete_in(doctype: str, field: str, values, note=lambda doctype, count: None) -> None:
    values = list(values)
    for start in range(0, len(values), BATCH):
        chunk = values[start : start + BATCH]
        frappe.db.sql(  # nosemgrep
            f"DELETE FROM `tab{doctype}` WHERE `{field}` IN %(values)s", {"values": tuple(chunk)}
        )
        note(doctype, frappe.db._cursor.rowcount)
    frappe.db.commit()


def delete_tickets(ids: list[str], note) -> None:
    """Delete a page of tickets and every row that hangs off them."""
    communications = frappe.get_all(
        "Communication", {"reference_doctype": "HD Ticket", "reference_name": ["in", ids]}, pluck="name"
    )
    notes = frappe.get_all("HD Ticket Comment", {"reference_ticket": ["in", ids]}, pluck="name")
    for doctype, names in (("HD Ticket", ids), ("Communication", communications), ("HD Ticket Comment", notes)):
        if names:
            on_them = {"attached_to_doctype": doctype, "attached_to_name": ["in", names]}
            # A copied attachment has a content hash. Frappe's own call removes the file from storage once no other
            # File shares it, and runs any app's storage hook. frappe.delete_doc is not used because it queues a job
            # per document, and thousands of attachments would fill the queue and fail the reset.
            for name in frappe.get_all("File", {**on_them, "content_hash": ["is", "set"]}, pluck="name"):
                file = frappe.get_doc("File", name)
                frappe.db.delete("File", name)
                file._delete_file_on_disk()
            frappe.db.delete("File", on_them)
            # Frappe's own timeline notes on these records, such as "Attachment" and "Attachment Removed", go too.
            frappe.db.delete("Comment", {"reference_doctype": doctype, "reference_name": ["in", names]})
    if communications:
        frappe.db.delete("Communication Link", {"parenttype": "Communication", "parent": ["in", communications]})
    delete_in("Communication", "name", communications, note)
    delete_in("HD Ticket Comment", "name", notes, note)
    frappe.db.delete("Tag Link", {"document_type": "HD Ticket", "document_name": ["in", ids]})
    frappe.db.delete("Document Follow", {"ref_doctype": "HD Ticket", "ref_docname": ["in", ids]})
    frappe.db.delete("ToDo", {"reference_type": "HD Ticket", "reference_name": ["in", ids]})
    if targets.extended():
        delete_in(targets.TRIAGE_LOG, targets.TRIAGE_LOG_TICKET, ids, note)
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
    """The teams the migration created.

    The migration gives each team its Zendesk group's creation time, so a team the site had before, such as
    Helpdesk's own Billing, is never one of them.
    """
    from frappe.utils import get_datetime

    from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import local_datetime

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
    """Delete the migrated teams that no one is left in, with their rotation rules."""
    occupied = set(frappe.get_all("HD Team Member", {"parent": ["in", teams or [""]]}, pluck="parent"))
    empty = [team for team in teams if team not in occupied and frappe.db.exists("HD Team", team)]
    rules = [
        rule for rule in frappe.get_all("HD Team", {"name": ["in", empty or [""]]}, pluck="assignment_rule") if rule
    ]
    for child in ("Assignment Rule Day", "Assignment Rule User"):
        delete_in(child, "parent", rules)
    delete_in("Assignment Rule", "name", rules, note)
    delete_in("HD Team", "name", empty, note)


def delete_macros(ids: list[str], note) -> None:
    from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import macro_name

    description = targets.MACRO_FIELDS["description"]
    names = set(
        frappe.get_all(
            targets.MACRO, {"name": ["in", [macro_name(macro_id) for macro_id in ids] or [""]]}, pluck="name"
        )
    )
    wanted = set(ids)
    for row in frappe.get_all(targets.MACRO, {description: ["like", "%[Zendesk ID: %"]}, ["name", description]):
        if any(f"[Zendesk ID: {macro_id}]" in (row[description] or "") for macro_id in wanted):
            names.add(row.name)
    for child in (targets.MACRO_ACTION, targets.MACRO_TEAM):
        delete_in(child, "parent", names)
    delete_in(targets.MACRO, "name", names, note)
