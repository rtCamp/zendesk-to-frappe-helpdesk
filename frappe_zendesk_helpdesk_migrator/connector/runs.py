"""Runs: a plan becomes a Zendesk Migration Run, is approved, and runs in a background job that records
each step on the run as it goes."""

import time

import frappe
from frappe import _
from frappe.utils import now, now_datetime, time_diff_in_seconds
from frappe.utils.background_jobs import is_job_enqueued

from frappe_zendesk_helpdesk_migrator.connector import mapping
from frappe_zendesk_helpdesk_migrator.connector import settings as conf
from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import use_profile

RUN = "Zendesk Migration Run"
JOB = "zendesk-migration"  # one job at a time: a run or a reset
LIVE = ("Queued", "Running")
SAMPLE_TICKET_SUBJECT = "Welcome to Helpdesk"
# The steps of a plan: what each reads and the doctype whose count measures what it wrote.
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


def latest(run_type: str = "Migration"):
    name = frappe.get_all(RUN, {"run_type": run_type}, pluck="name", order_by="creation desc", limit=1)
    return frappe.get_doc(RUN, name[0]) if name else None


def busy() -> bool:
    """A run or a reset is queued or running in a live job."""
    return is_job_enqueued(JOB)


# ---------------------------------------------------------------------------
# Plan and approve
# ---------------------------------------------------------------------------


def make_plan() -> dict:
    """Plan from the locked mapping: a new run, Planned, holding the plan and the profile it was made with."""
    import psycopg2

    from frappe_zendesk_helpdesk_migrator.zendesk_migration.plan import PlanError, build_plan
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import ProfileError

    doc = conf.settings()
    if not doc.mapping_locked:
        raise conf.ConnectorError(_("Lock the mapping first."))
    # Only the steps whose records this site can hold: the rules' only with helpdesk_extended.
    steps = [step for step, (_source, target) in STEPS.items() if frappe.db.table_exists(target)]
    try:
        profile = mapping.build_profile()
        use_profile(profile)
        plan = build_plan({"rules_active": bool(doc.rules_active)}, steps)
    except (PlanError, ProfileError) as e:
        raise conf.ConnectorError(str(e)) from e
    except psycopg2.Error as e:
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
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.plan import approve as sign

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
    """Helpdesk's own sample tickets among the plan's collisions: the only collisions the page deletes."""
    pad = (frappe.get_meta("HD Ticket").autoname or "").count("#")
    ids = {n for i in run.get_plan().get("collisions") or [] for n in (str(i), str(i).zfill(pad))}
    if not ids:
        return []
    return frappe.get_all("HD Ticket", {"name": ["in", list(ids)], "subject": SAMPLE_TICKET_SUBJECT}, pluck="name")


def delete_sample_tickets(name: str) -> dict:
    for ticket in sample_tickets(frappe.get_doc(RUN, name)):
        frappe.delete_doc("HD Ticket", ticket, force=True, ignore_permissions=True)
    return make_plan()


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def start(name: str) -> dict:
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.plan import PlanError, check_applicable

    run = frappe.get_doc(RUN, name)
    if run.status != "Approved":
        raise conf.ConnectorError(_("Approve the plan first."))
    if busy():
        raise conf.ConnectorError(_("A run or a reset is already in progress."))
    plan = run.get_plan()
    use_profile(run.get_profile())
    try:
        check_applicable(plan)  # the job would refuse it: say so now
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
    enqueue("frappe_zendesk_helpdesk_migrator.connector.runs.run_job", name=run.name)
    return view(run)


def enqueue(method: str, **kwargs):
    # Commit first: the job reads the run this request wrote, and the reply can then see the job queued.
    frappe.db.commit()
    frappe.enqueue(method, queue="long", timeout=12 * 3600, job_id=JOB, deduplicate=True, **kwargs)


def run_job(name: str) -> None:
    """The background job: apply the approved plan step by step, recording each step, then reconcile."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.plan import apply
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.reconcile import reconcile
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import ERROR_COUNTER

    run = frappe.get_doc(RUN, name)
    run.update({"status": "Running", "started_on": now()})
    run.save(ignore_permissions=True)
    frappe.db.commit()
    rows = {row.step: row for row in run.steps}
    started = {}

    def on_step(step: str, event: str):
        row = rows[step]
        if event == "start":
            started[step] = (time.monotonic(), frappe.db.count(row.target), ERROR_COUNTER.count)
            row.update({"status": "Running", "started_on": now()})
        else:
            began, count, errors = started[step]
            failed = ERROR_COUNTER.count - errors
            row.update(
                {
                    "status": "Partial" if failed else "Succeeded",
                    "completed_on": now(),
                    "seconds": round(time.monotonic() - began, 1),
                    "ok": frappe.db.count(row.target) - count,
                    "failed": failed,
                }
            )
        row.db_update()
        frappe.db.commit()

    try:
        use_profile(run.get_profile())
        result = apply(run.get_plan(), on_step=on_step)
        run.reconciliation = reconcile(25)
        clean = not result["errors"] and not result["differences"] and run.reconciliation.get("ok")
        run.update({"status": "Succeeded" if clean else "Partial", "errors": result["errors"]})
    except Exception as e:
        frappe.db.rollback()
        run.reload()
        run.update({"status": "Failed", "error": f"{type(e).__name__}: {e}"})
        for row in run.steps:
            if row.status == "Running":
                row.status = "Failed"
        raise
    finally:
        run.update({"completed_on": now(), "seconds": round(time_diff_in_seconds(now_datetime(), run.started_on), 1)})
        run.save(ignore_permissions=True)
        frappe.db.commit()


def view(run) -> dict:
    """The run as the page shows it. A live run's running step gets its rows so far; a run whose job is gone
    is shown as stopped (`stopped`), so the page can offer a new one."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.load_state import checkpoints
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.plan import site_count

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
        "created_at": plan.get("created_at"),
    }
    out["stopped"] = run.status in LIVE and not busy()
    out["sample_tickets"] = sample_tickets(run) if run.status == "Planned" else []
    # A running migration step counts what it wrote so far; a reset's steps keep their own counts.
    for step in out["steps"] if run.run_type == "Migration" else []:
        if step["status"] == "Running":
            step["ok"] = (
                sum(c["rows_done"] or 0 for c in checkpoints("tickets|"))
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
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.automation.migrate import (
        AutomationMigration,
        activate_automations,
    )
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.triggers.migrate import TriggerMigration, activate_triggers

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
            f"| {s.step} | {s.target} | {s.status} | {s.ok or 0} | {s.skipped or 0} | {s.failed or 0} | {s.seconds or ''} |"
            for s in run.steps
        ),
    ]
    rec = run.get_reconciliation()
    if rec:
        missing = sum((rec.get("missing") or {}).values())
        differ = len(((rec.get("samples") or {}).get("tickets") or {}).get("mismatches") or [])
        lines += [
            "",
            f"Reconciliation: {'clean' if rec.get('ok') else 'not clean'}; missing {missing}; sampled tickets differing {differ}.",
        ]
    for reason, items in (run.get_plan().get("left_out") or {}).items():
        lines.append(f"- Left out, {reason}: {len(items)}")
    if run.error:
        lines += ["", f"Error: {run.error}"]
    return "\n".join(lines) + "\n"
