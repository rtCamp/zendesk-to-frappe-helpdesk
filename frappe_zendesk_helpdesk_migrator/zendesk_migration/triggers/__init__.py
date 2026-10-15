import click

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.trigger_category import trigger_category
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import guard_destructive, init_site_context

from .migrate import TriggerMigration


@click.group("trigger", help="Commands for trigger migration.")
@init_site_context
def trigger(ctx):
    """Commands for trigger migration."""
    pass


@trigger.command("run")
@click.option("--start", default=0, type=int, help="Number of documents to skip")
@click.option("--limit", default=1000, type=int, help="Maximum number of documents to migrate")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option("--collection-name", default="zendesk_triggers", help="Source table name for triggers")
@click.option("--group-collection-name", default="zendesk_groups", help="Source table name for groups")
@click.option("--user-collection-name", default="zendesk_incremental_users", help="Source table name for users")
@click.option(
    "--ticket-fields-collection-name", default="zendesk_ticket_fields", help="Source table name for ticket fields"
)
@click.option(
    "--keep-active",
    is_flag=True,
    help="Keep each trigger enabled as it is in Zendesk. Default: every migrated trigger starts disabled",
)
@click.option("--with-intent", is_flag=True, default=False, help="Whether to migrate intent data along with triggers")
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
    """Migrates Zendesk trigger categories to Frappe Trigger Category doctype."""

    migration = TriggerMigration(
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


@trigger.command("activate", help="Turn on the migrated triggers that are active in Zendesk.")
@init_site_context
def activate(ctx):
    if not targets.extended():
        click.echo(f"Nothing to turn on: {targets.SKIP_REASON}.")
        return
    from .migrate import activate_triggers

    names = activate_triggers(TriggerMigration())
    click.echo(f"Turned on {len(names)} trigger(s): {', '.join(names)}")


@trigger.command("clean", help="Clean up trigger-related data.")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Confirm before removing trigger's data",
)
@init_site_context
def clean(ctx):
    guard_destructive()
    if not targets.extended():
        click.echo(f"Nothing to clean: {targets.SKIP_REASON}.")
        return
    import frappe

    frappe.db.truncate(targets.TRIGGER)
    frappe.db.truncate(targets.TRIGGER_ACTION)
    frappe.db.commit()  # nosemgrep
