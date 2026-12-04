"""Migration runs.

A plan becomes a Zendesk Migration Run, is approved, and runs in background jobs that record each step on the run
as they go. A run interrupted anywhere resumes (connector/jobs.py). The steps it finished are skipped, and the step
it was on starts again. The ticket step starts again from its last checkpoint.
"""

import frappe
from frappe import _
from frappe.utils import now, now_datetime, time_diff_in_seconds

from zendesk_to_frappe_helpdesk.connector import jobs, mapping
from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.source import staging
from zendesk_to_frappe_helpdesk.zendesk_migration.source.adapter import SOURCE_ERRORS

RUN = jobs.RUN
SAMPLE_TICKET_SUBJECT = "Welcome to Helpdesk"
# The made-up requester Helpdesk gives its sample ticket (helpdesk/setup/welcome_ticket.py). With the subject it tells
# the sample apart from a real ticket that happens to share the subject.
SAMPLE_TICKET_RAISED_BY = "john@example.com"
SAMPLE_TICKET = {"subject": SAMPLE_TICKET_SUBJECT, "raised_by": SAMPLE_TICKET_RAISED_BY}
# Plan step -> (the tables it reads, the doctype whose count measures what it wrote).
STEPS = {
    "fields": ("ticket_fields, users", "Custom Field"),
    "tag": ("tags", "Tag"),
    "agents": ("users, groups", "HD Agent"),
    "customers": ("users", "HD Customer"),
    "trigger_categories": ("trigger_categories", targets.TRIGGER_CATEGORY),
    "triggers": ("triggers", targets.TRIGGER),
    "automations": ("automations", targets.AUTOMATION),
    "macros": ("macros", targets.MACRO),
    "tickets": ("tickets, comments", "HD Ticket"),
    "attachments": ("comments", "File"),
    "views": ("views", "HD View"),
}


def latest(run_type: str):
    names = frappe.get_all(RUN, {"run_type": run_type}, pluck="name", order_by="creation desc", limit=1)
    return frappe.get_doc(RUN, names[0]) if names else None


# ---------------------------------------------------------------------------
# Plan and approve
# ---------------------------------------------------------------------------


def make_plan() -> dict:
    """Plan from the locked mapping as a new Planned run that holds the plan and the profile it was made with."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.plan import PlanError, build_plan
    from zendesk_to_frappe_helpdesk.zendesk_migration.profile import ProfileError

    doc = conf.settings()
    if not doc.mapping_locked:
        raise conf.ConnectorError(_("Lock the mapping first."))
    # A new plan would take the place of a paused run on the page, and leave it with no way to resume.
    if jobs.busy():
        raise conf.ConnectorError(_("A run or a reset is in progress: finish or resume it first."))
    if doc.source == conf.ZENDESK:
        from zendesk_to_frappe_helpdesk.connector.pull import data_pulled

        if not data_pulled():
            raise conf.ConnectorError(_("Pull the account's data first."))
    # Only the steps whose target doctype exists on this site. The rule steps need frappe_helpdesk_essentials.
    steps = [step for step, (_source, target) in STEPS.items() if frappe.db.table_exists(target)]
    try:
        profile = mapping.build_profile()
        use_profile(profile)
        if profile.get("attachments", "file_url"):  # The ticket step links the files, so nothing is copied.
            steps.remove("attachments")
        plan = build_plan({"rules_active": bool(doc.rules_active)}, steps)
    except (PlanError, ProfileError) as e:
        raise conf.ConnectorError(str(e)) from e
    except SOURCE_ERRORS as e:
        raise conf.ConnectorError(_("Reading the export failed: {0}").format(str(e).strip().splitlines()[0])) from e
    mapping.drop_plans()
    run = frappe.get_doc(
        {
            "doctype": RUN,
            "run_type": "Migration",
            "status": "Planned",
            "planned_on": now(),
            "plan": plan,
            "profile": profile.data,
        }
    )
    run.insert()
    return view(run)


def approve(name: str) -> dict:
    from zendesk_to_frappe_helpdesk.zendesk_migration.plan import approve as sign

    run = frappe.get_doc(RUN, name)
    plan = run.get_plan()
    if run.status != "Planned":
        raise conf.ConnectorError(_("Only a plan that has not run can be approved."))
    if plan["collisions"] and plan["options"]["on_collision"] == "stop":
        raise conf.ConnectorError(
            _("Ticket IDs the site already uses stop this plan: free them, or skip them in Options.")
        )
    run.plan = sign(plan, frappe.session.user)
    run.update({"status": "Approved", "approved_by": frappe.session.user, "approved_on": now()})
    run.save()
    return view(run)


def sample_tickets(run) -> list[str]:
    """Helpdesk's own sample tickets among the plan's collisions. They are the only collisions the page deletes."""
    pad = (frappe.get_meta("HD Ticket").autoname or "").count("#")
    ids = {
        name
        for collision in run.get_plan().get("collisions") or []
        for name in (str(collision), str(collision).zfill(pad))
    }
    if not ids:
        return []
    return frappe.get_all("HD Ticket", {"name": ["in", list(ids)], **SAMPLE_TICKET}, pluck="name")


def delete_sample_tickets(name: str) -> dict:
    from frappe.model.delete_doc import delete_dynamic_links

    for ticket in sample_tickets(frappe.get_doc(RUN, name)):
        frappe.delete_doc("HD Ticket", ticket, force=True, ignore_permissions=True)
        # Frappe unlinks a deleted ticket's emails in a job after the commit. Unlinking them now lets the plan
        # count them as they will be. Otherwise the run would find the site changed since the plan.
        delete_dynamic_links("HD Ticket", ticket)
    return make_plan()


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def start(name: str) -> dict:
    from zendesk_to_frappe_helpdesk.zendesk_migration.plan import PlanError, check_applicable

    jobs.claim()
    run = frappe.get_doc(RUN, name)
    if run.status != "Approved":
        raise conf.ConnectorError(_("Approve the plan first."))
    if jobs.busy():
        raise conf.ConnectorError(_("A run or a reset is already in progress."))
    plan = run.get_plan()
    use_profile(run.get_profile())
    try:
        check_applicable(plan)  # The job would refuse this plan, so refuse it now.
    except PlanError as e:
        raise conf.ConnectorError(str(e)) from e
    run.status = "Queued"
    run.steps = []
    for step in plan["steps"]:
        source, target = STEPS[step]
        counts = plan["doctypes"].get(target) or {}
        run.append(
            "steps",
            {
                "step": step,
                "source": source,
                "target": target,
                "planned": counts.get("create", 0),
                "skipped": counts.get("skip", 0),
            },
        )
    run.save()
    jobs.launch(run, _("Started by {0}.").format(frappe.session.user))
    return view(run)


def run_job(name: str, attempt: int) -> None:
    """One attempt of a migration. It runs the steps not finished yet, then the reconciliation."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.plan import apply
    from zendesk_to_frappe_helpdesk.zendesk_migration.reconcile import reconcile
    from zendesk_to_frappe_helpdesk.zendesk_migration.utils import ERROR_COUNTER

    lease = jobs.start_attempt(name, attempt)
    if not lease:
        return
    run = frappe.get_doc(RUN, name)
    plan = run.get_plan()
    rows = {row.step: row for row in run.steps}
    finished = {row.step for row in run.steps if row.status in ("Succeeded", "Partial")}
    resumed = any(row.status not in ("Pending", None, "") for row in run.steps)
    started = {}

    def on_step(step: str, event: str):
        row = rows[step]
        if event == "start":
            lease.check()  # A pause or a newer attempt takes effect between steps.
            # A step that an earlier attempt began counts its records from the site count in the plan, and its
            # time from its first start.
            again = row.status in ("Running", "Failed")
            count = (plan["site_counts"].get(row.target) or 0) if again else frappe.db.count(row.target)
            started[step] = (count, ERROR_COUNTER.count)
            row.update({"status": "Running", "started_on": row.started_on if again else now()})
        else:
            count, errors = started[step]
            failed = ERROR_COUNTER.count - errors
            row.update(
                {
                    "status": "Partial" if failed else "Succeeded",
                    "completed_on": now(),
                    "seconds": round(time_diff_in_seconds(now_datetime(), row.started_on), 1),
                    "ok": frappe.db.count(row.target) - count,
                    "failed": failed,
                }
            )
        row.db_update()
        lease.beat(progress=event == "end")

    try:
        use_profile(run.get_profile())
        result = apply(plan, on_step=on_step, resume=resumed, skip=finished, on_page=lambda: lease.beat(progress=True))
        lease.check()
        run.reconciliation = reconcile()
        clean = not result["errors"] and not result["differences"] and run.reconciliation.get("ok")
        run.errors = result["errors"]
        jobs.finish(run, "Succeeded" if clean else "Partial")
    except Exception as e:
        jobs.settle(name, attempt, e)


def view(run) -> dict | None:
    """The run as the page shows it.

    This adds the running step's rows so far, the timeline and how long ago the job last updated its heartbeat. It
    also says whether the run is stopped (nothing will restart it) and whether it can be resumed.
    """
    from zendesk_to_frappe_helpdesk.zendesk_migration.load_state import checkpoints
    from zendesk_to_frappe_helpdesk.zendesk_migration.plan import site_count

    if not run:
        return None
    out = run.as_dict(no_default_fields=False, convert_dates_to_str=True)
    plan = run.get_plan() or {}
    out.pop("profile", None)
    out["reconciliation"] = run.get_reconciliation()
    out["plan"] = {
        "doctypes": plan.get("doctypes") or {},
        "collisions": plan.get("collisions") or [],
        "left_out": {reason: items[:50] for reason, items in (plan.get("left_out") or {}).items()},
        "left_out_counts": {reason: len(items) for reason, items in (plan.get("left_out") or {}).items()},
        "options": plan.get("options") or {},
    }
    out["stopped"] = jobs.stopped(run)
    out["resumable"] = jobs.resumable(run)
    out["timeline"] = jobs.timeline(run.name)
    out["heartbeat_age"] = time_diff_in_seconds(now_datetime(), run.heartbeat) if run.heartbeat else None
    # Counted here, in the site's time zone the dates are in, not by the browser.
    out["elapsed"] = time_diff_in_seconds(run.completed_on or now_datetime(), run.started_on) if run.started_on else 0
    if run.run_type == "Pull and migrate":
        from zendesk_to_frappe_helpdesk.connector.live import details

        out["live"] = details(run)
    if run.run_type in ("Pull", "Pull and migrate") and run.staging_file and not run.file_deleted_on:
        out["file_size"] = staging.size_of(run.staging_file)  # Read from disk, because a file can pass 2 GB.
    out["sample_tickets"] = sample_tickets(run) if run.status == "Planned" else []
    # A running migration step shows what it wrote so far. A reset's steps keep their own counts.
    for step in out["steps"] if run.run_type == "Migration" else []:
        if step["status"] == "Running":
            step["ok"] = (
                sum(checkpoint["rows_done"] or 0 for checkpoint in checkpoints("tickets|"))
                if step["step"] == "tickets"
                else max(0, site_count(step["target"]) - (plan["site_counts"].get(step["target"]) or 0))
            )
    return out


# ---------------------------------------------------------------------------
# Going live and the report
# ---------------------------------------------------------------------------


def turn_on_rules() -> dict:
    if not targets.extended():
        raise conf.ConnectorError(_("Nothing to turn on: {0}.").format(targets.SKIP_REASON))
    if jobs.busy():  # The rules would act on tickets while a run is still writing them.
        raise conf.ConnectorError(_("A run or a reset is in progress: turn the rules on when it is over."))
    from zendesk_to_frappe_helpdesk.zendesk_migration.automation.migrate import (
        AutomationMigration,
        activate_automations,
    )
    from zendesk_to_frappe_helpdesk.zendesk_migration.triggers.migrate import TriggerMigration, activate_triggers

    return {
        "triggers": activate_triggers(TriggerMigration()),
        "automations": activate_automations(AutomationMigration()),
    }


def set_auto_customer() -> None:
    frappe.db.set_single_value("HD Settings", "auto_set_customer_from_contact", 1)


def report(name: str) -> str:
    """A run as Markdown: its steps and its reconciliation."""
    run = frappe.get_doc(RUN, name)
    lines = [
        f"# {run.name}: {frappe.local.site}",
        "",
        f"{run.status}. Started {run.started_on or '-'}, completed {run.completed_on or '-'}"
        f"{f', {run.seconds} s' if run.seconds else ''}; {run.errors or 0} errors logged.",
        "",
        "| Step | Target | Status | OK | Skipped | Failed | Seconds |",
        "|---|---|---|---|---|---|---|",
        *(
            f"| {step.step} | {step.target} | {step.status} | {step.ok or 0} | {step.skipped or 0} | {step.failed or 0} | {step.seconds or ''} |"
            for step in run.steps
        ),
    ]
    reconciliation = run.get_reconciliation()
    if reconciliation.get("error"):  # It could not run, as when tickets use values the mapping has no target for.
        lines += ["", f"Reconciliation: not run: {reconciliation['error']}"]
    elif reconciliation:
        missing = sum((reconciliation.get("missing") or {}).values())
        differ = len(((reconciliation.get("samples") or {}).get("tickets") or {}).get("mismatches") or [])
        lines += [
            "",
            f"Reconciliation: {'clean' if reconciliation.get('ok') else 'not clean'}; missing {missing}; sampled tickets differing {differ}.",
        ]
    for reason, items in (run.get_plan().get("left_out") or {}).items():
        lines.append(f"- Left out, {reason}: {len(items)}")
    if run.error:
        lines += ["", f"Error: {run.error}"]
    return "\n".join(lines) + "\n"
