import click

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import guard_destructive, init_site_context

from .migrate import ViewsMigration


@click.group("views")
@init_site_context
def views(ctx):
    """Commands for views migration."""


@views.command("run")
@click.option("--start", default=0, type=int, help="Source rows to skip")
@click.option("--limit", default=1000, type=int, help="Page size: source rows read per query")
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


@views.command(
    "clean",
    help="Delete every HD Ticket view but Helpdesk's standard ones, migrated or not, and with Frappe Helpdesk Essentials "
    "the views' team restrictions.",
)
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Delete without asking",
)
@init_site_context
def clean(ctx):
    guard_destructive()
    import frappe

    frappe.db.delete("HD View", {"dt": "HD Ticket", "is_standard": 0})  # Helpdesk's own views stay
    if targets.extended():
        # The restrictions of the views deleted above: Helpdesk's standard views keep theirs.
        frappe.db.sql(  # nosemgrep
            f"DELETE FROM `tab{targets.VIEW_TEAM}` WHERE parent NOT IN (SELECT name FROM `tabHD View`)"
        )
    frappe.db.commit()  # nosemgrep
