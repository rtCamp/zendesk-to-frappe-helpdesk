import click
import frappe

from .automation import automation
from .macros import macros
from .profile import ProfileError, active_profile, load_profile, use_profile
from .source import source
from .tag import tag
from .ticket import ticket
from .trigger_category import trigger_category
from .triggers import trigger
from .user import user
from .utils import ERROR_COUNTER, get_logger, init_site_context
from .views import views


@click.group("migrate-zendesk")
@click.option(
    "--profile",
    "profile_ref",
    default=None,
    help="Client profile: a path to a YAML file (from `init`), or a name from the app's profiles/ folder. "
    "Default: `profile` under [migration] in config.toml, else the defaults alone",
)
@init_site_context
def migrate_zendesk(context, profile_ref):
    """Base group command for Zendesk to Frappe migration."""
    frappe.init(site=context.sites[0])
    frappe.connect()
    try:
        profile = use_profile(profile_ref)
    except ProfileError as e:
        raise click.UsageError(str(e))
    get_logger().info("Client profile: %s (%s)", profile.name, profile.path)


@migrate_zendesk.command("discover", help="Write an inventory of the Zendesk export, counted with SQL aggregates.")
@click.option(
    "--output", default=None, help="Inventory file (JSON). Default: zendesk_inventory.json in the site folder"
)
@click.option("--table", "tables", multiple=True, help="Source table override, as name=table (tickets=my_tickets)")
@init_site_context
def discover_command(ctx, output, tables):
    from .discover import discover, summary, write_inventory

    inventory = discover(parse_tables(tables))
    summary(inventory)
    click.echo(f"Inventory written to {write_inventory(inventory, output)}")


@migrate_zendesk.command(
    "init", help="Build a client profile from the export and the site, and list what it cannot decide."
)
@click.option("--name", required=True, help="Profile name, such as the client's")
@click.option("--output", default=None, help="Profile file to write. Default: <name>.yaml in the site folder")
@click.option("--inventory", "inventory_path", default=None, help="Inventory from `discover`; default: run it now")
@click.option("--answers", "answers_path", default=None, help="YAML file of answers: question key -> value")
@click.option("--non-interactive", is_flag=True, help="Ask nothing: open questions keep their defaults")
@click.option("--table", "tables", multiple=True, help="Source table override, as name=table (tickets=my_tickets)")
@init_site_context
def init_command(ctx, name, output, inventory_path, answers_path, non_interactive, tables):
    import json

    import yaml

    from .discover import discover
    from .init_profile import apply_answers, build_suggestions, render, site_schema

    if inventory_path:
        with open(inventory_path) as f:
            inventory = json.load(f)
    else:
        inventory = discover(parse_tables(tables))
    suggestions = build_suggestions(inventory, site_schema(), name)
    answers = {}
    if answers_path:
        with open(answers_path) as f:
            answers = yaml.safe_load(f) or {}
    if not non_interactive:
        for question in suggestions.questions:
            if question.key in answers:
                continue
            click.echo(f"\n{question.key}: {question.ask}")
            if question.details:
                click.echo(f"  found: {question.details}")
            default = (
                ""
                if question.suggestion is None
                else yaml.safe_dump(question.suggestion, default_flow_style=True).strip()
            )
            reply = click.prompt("  answer as YAML (empty: leave open)", default=default, show_default=bool(default))
            if reply.strip():
                answers[question.key] = yaml.safe_load(reply)
    open_questions = apply_answers(suggestions, answers)
    path = output or frappe.get_site_path(f"{name}.yaml")
    with open(path, "w") as f:
        f.write(render(suggestions, open_questions))
    load_profile(path)  # checks it against the schema
    click.echo(f"Profile written to {path}; {len(open_questions)} open question(s).")
    for question in open_questions:
        click.echo(f"  {question.key}: {question.ask}")


@migrate_zendesk.command(
    "plan",
    help="Count what a migration would create and skip, and list collisions and left-out records. Writes nothing.",
)
@click.option("--output", default=None, help="Plan file. Default: zendesk_plan.json in the site folder")
@click.option("--steps", default=None, help="Comma-separated steps; default: all, in order")
@click.option("--on-collision", type=click.Choice(["stop", "skip"]), default=None, help="Default: the profile's")
@click.option(
    "--unknown-assignee",
    type=click.Choice(["unassigned", "administrator"]),
    default=None,
    help="Default: the profile's",
)
@click.option("--ticket-file-copies", is_flag=True, help="Also attach each attachment to its ticket")
@click.option("--keep-rules-active", is_flag=True, help="Keep triggers and automations enabled as in Zendesk")
@init_site_context
def plan_command(ctx, output, steps, on_collision, unknown_assignee, ticket_file_copies, keep_rules_active):
    from .plan import STEPS, build_plan, summary, write_plan

    chosen = tuple(s.strip() for s in steps.split(",")) if steps else STEPS
    unknown = set(chosen) - set(STEPS)
    if unknown:
        raise click.BadParameter(f"unknown step(s) {sorted(unknown)}; steps are {', '.join(STEPS)}")
    options = {"ticket_file_copies": ticket_file_copies, "rules_active": keep_rules_active}
    if on_collision:
        options["on_collision"] = on_collision
    if unknown_assignee:
        options["unknown_assignee"] = unknown_assignee
    plan = build_plan(options, tuple(s for s in STEPS if s in chosen))
    path = write_plan(plan, output or frappe.get_site_path("zendesk_plan.json"))
    click.echo(summary(plan))
    click.echo(f"Plan written to {path}. Review it, then `migrate-zendesk approve {path}`.")


@migrate_zendesk.command("approve", help="Approve a plan file, so `apply` will run it.")
@click.argument("plan_path")
@init_site_context
def approve_command(ctx, plan_path):
    from .plan import approve, read_plan, summary, write_plan

    plan = approve(read_plan(plan_path))
    write_plan(plan, plan_path)
    click.echo(summary(plan))
    click.echo(f"Approved by {plan['approval']['by']} at {plan['approval']['at']}.")


@migrate_zendesk.command("apply", help="Run an approved plan, then check it wrote what it planned.")
@click.argument("plan_path")
@click.option("--sample", default=25, show_default=True, help="Tickets and customers to check in the reconciliation")
@init_site_context
def apply_command(ctx, plan_path, sample):
    from .plan import PlanError, apply, read_plan, write_plan
    from .reconcile import reconcile
    from .reconcile import summary as reconcile_summary

    try:
        result = apply(read_plan(plan_path))
    except PlanError as e:
        raise click.ClickException(str(e))
    result["reconciliation"] = reconcile(sample)
    path = write_plan(result, plan_path.removesuffix(".json") + ".result.json")
    for doctype, d in result["differences"].items():
        get_logger().error("%s: planned %s, written %s", doctype, d["planned"], d["written"])
    click.echo(reconcile_summary(result["reconciliation"]))
    click.echo(f"Result written to {path}.")


@migrate_zendesk.command(
    "reconcile", help="Compare the site with the export: missing records and sampled field checks."
)
@click.option("--sample", default=25, show_default=True, help="Tickets and customers to check field by field")
@click.option("--output", default=None, help="Report file. Default: zendesk_reconciliation.json in the site folder")
@init_site_context
def reconcile_command(ctx, sample, output):
    from .plan import write_plan
    from .reconcile import reconcile, summary

    report = reconcile(sample)
    path = write_plan(report, output or frappe.get_site_path("zendesk_reconciliation.json"))
    click.echo(summary(report))
    click.echo(f"Report written to {path}.")
    if not report["ok"]:
        get_logger().error("The site does not hold everything the export holds; see %s", path)


def parse_tables(pairs) -> dict:
    tables = {}
    for pair in pairs:
        key, _, table = pair.partition("=")
        if not table:
            raise click.BadParameter(f"{pair!r}: expected name=table")
        tables[key.strip()] = table.strip()
    return tables


@migrate_zendesk.command("profile", help="Check the client profile and print it as the migration reads it.")
@init_site_context
def show_profile(ctx):
    click.echo(f"# {active_profile().path}")
    click.echo(active_profile().summary())


@migrate_zendesk.result_callback()
def exit_on_logged_errors(*args, **kwargs):
    """Exit non-zero when the command logged errors, even though it ran to the end."""
    if ERROR_COUNTER.count:
        click.echo(
            f"{ERROR_COUNTER.count} error(s) were logged; see the log above and the migration_errors_*.csv files.",
            err=True,
        )
        raise SystemExit(1)


migrate_zendesk.add_command(macros)
migrate_zendesk.add_command(tag)
migrate_zendesk.add_command(trigger_category)
migrate_zendesk.add_command(ticket)
migrate_zendesk.add_command(user)
migrate_zendesk.add_command(trigger)
migrate_zendesk.add_command(automation)
migrate_zendesk.add_command(views)
migrate_zendesk.add_command(source)
