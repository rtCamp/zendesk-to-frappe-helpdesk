import click

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import guard_destructive, init_site_context

from .migrate import MacrosMigration


@click.group("macros", help="Commands for macros migration.")
@init_site_context
def macros(ctx):
    """Commands for macros migration."""
    pass


@macros.command("run")
@click.option("--start", default=0, type=int, help="Number of documents to skip")
@click.option("--limit", default=1000, type=int, help="Maximum number of documents to migrate")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option("--collection-name", default="zendesk_macros", help="Source table name for macros")
@click.option("--group-collection-name", default="zendesk_groups", help="Source table name for groups")
@click.option("--user-collection-name", default="zendesk_incremental_users", help="Source table name for users")
@init_site_context
def run(
    ctx,
    start: int,
    limit: int,
    dry_run: bool,
    collection_name: str,
    group_collection_name: str,
    user_collection_name: str,
):
    """Migrate Zendesk macros (with helpdesk_extended)."""
    migration = MacrosMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
        group_collection_name=group_collection_name,
        user_collection_name=user_collection_name,
    )
    migration.run()


@macros.command("clean")
@click.confirmation_option(
    prompt="Are you sure you want to delete all migrated macros data?",
    help="Confirm before removing macros and macro actions data",
)
@init_site_context
def clean(ctx):
    """Remove all migrated Zendesk macros and their actions."""
    guard_destructive()
    if not targets.extended():
        click.echo(f"Nothing to clean: {targets.SKIP_REASON}.")
        return
    import frappe

    frappe.db.truncate(targets.MACRO_ACTION)
    frappe.db.truncate(targets.MACRO)
    frappe.db.truncate(targets.MACRO_TEAM)
    frappe.db.commit()  # nosemgrep
