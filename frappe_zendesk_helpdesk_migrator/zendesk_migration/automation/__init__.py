import click

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import guard_destructive, init_site_context

from .migrate import AutomationMigration


@click.group("automation", help="Commands for automation migration.")
@init_site_context
def automation(ctx):
    """Commands for automation migration."""
    pass


@automation.command("run")
@click.option("--start", default=0, type=int, help="Number of documents to skip")
@click.option("--limit", default=1000, type=int, help="Maximum number of documents to migrate")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option("--collection-name", default="zendesk_automations", help="Source table name for automations")
@click.option("--group-collection-name", default="zendesk_groups", help="Source table name for groups")
@click.option("--user-collection-name", default="zendesk_incremental_users", help="Source table name for users")
@click.option(
    "--ticket-fields-collection-name", default="zendesk_ticket_fields", help="Source table name for ticket fields"
)
@click.option(
    "--with-intent", is_flag=True, default=False, help="Whether to migrate intent data along with automations"
)
@click.option(
    "--keep-active",
    is_flag=True,
    help="Keep each automation enabled as it is in Zendesk. Default: every migrated automation starts disabled",
)
@init_site_context
def run(
    ctx,
    start: int,
    limit: int,
    dry_run: bool,
    collection_name: str,
    group_collection_name: str,
    user_collection_name: str,
    ticket_fields_collection_name: str,
    with_intent: bool,
    keep_active: bool,
):
    """Migrates Zendesk automations (with helpdesk_extended)."""

    migration = AutomationMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
        group_collection_name=group_collection_name,
        user_collection_name=user_collection_name,
        ticket_fields_collection_name=ticket_fields_collection_name,
        with_intent=with_intent,
        keep_active=keep_active,
    )
    migration.run()


@automation.command("activate", help="Turn on the migrated automations that are active in Zendesk.")
@init_site_context
def activate(ctx):
    if not targets.extended():
        click.echo(f"Nothing to turn on: {targets.SKIP_REASON}.")
        return
    from .migrate import activate_automations

    names = activate_automations(AutomationMigration())
    click.echo(f"Turned on {len(names)} automation(s): {', '.join(names)}")


@automation.command("clean", help="Clean up automation-related data.")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Confirm before removing automation's data",
)
@init_site_context
def clean(ctx):
    guard_destructive()
    if not targets.extended():
        click.echo(f"Nothing to clean: {targets.SKIP_REASON}.")
        return
    import frappe

    frappe.db.truncate(targets.AUTOMATION)
    frappe.db.truncate(targets.AUTOMATION_ACTION)
    frappe.db.commit()  # nosemgrep
