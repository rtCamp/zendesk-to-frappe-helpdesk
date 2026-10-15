import click

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import guard_destructive, init_site_context

from .migrate import TriggerCategoryMigration


@click.group("trigger-category", help="Commands for trigger category migration.")
@init_site_context
def trigger_category(ctx):
    """Commands for trigger category migration."""
    pass


@trigger_category.command("run")
@click.option("--start", default=0, type=int, help="Number of documents to skip")
@click.option("--limit", default=1000, type=int, help="Maximum number of documents to migrate")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option(
    "--collection-name", default="zendesk_trigger_categories", help="Source table name for trigger categories"
)
@init_site_context
def run(ctx, start: int, limit: int, dry_run: bool, collection_name: str):
    """Migrates Zendesk trigger categories to Frappe Trigger Category doctype."""

    migration = TriggerCategoryMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
    )
    migration.run()


@trigger_category.command("clean", help="Clean up trigger category-related data.")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Confirm before removing trigger category's data",
)
@init_site_context
def clean(ctx):
    guard_destructive()
    if not targets.extended():
        click.echo(f"Nothing to clean: {targets.SKIP_REASON}.")
        return
    import frappe

    frappe.db.truncate(targets.TRIGGER_CATEGORY)
    frappe.db.commit()  # nosemgrep
