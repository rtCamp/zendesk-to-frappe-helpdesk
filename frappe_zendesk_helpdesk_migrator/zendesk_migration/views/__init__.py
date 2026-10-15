import click

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import guard_destructive, init_site_context

from .migrate import ViewsMigration


@click.group("views", help="Commands for views migration.")
@init_site_context
def views(ctx):
    """Commands for views migration."""
    pass


@views.command("run")
@click.option("--start", default=0, type=int, help="Number of documents to skip")
@click.option("--limit", default=1000, type=int, help="Maximum number of documents to migrate")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option("--collection-name", default="zendesk_views", help="Source table name for views")
@click.option("--group-collection-name", default="zendesk_groups", help="Source table name for groups")
@click.option(
    "--user-collection-name",
    default="zendesk_incremental_users",
    help="Source table name for users",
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
):
    """Migrate Zendesk views to HD View."""
    migration = ViewsMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
        group_collection_name=group_collection_name,
        user_collection_name=user_collection_name,
    )
    migration.run()


@views.command("clean", help="Clean up migrated HD Views (scoped to HD Ticket).")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Confirm before removing migrated HD View data",
)
@init_site_context
def clean(ctx):
    guard_destructive()
    import frappe

    frappe.db.delete("HD View", {"dt": "HD Ticket"})
    if targets.extended():
        frappe.db.delete(targets.VIEW_TEAM)
    frappe.db.commit()  # nosemgrep
