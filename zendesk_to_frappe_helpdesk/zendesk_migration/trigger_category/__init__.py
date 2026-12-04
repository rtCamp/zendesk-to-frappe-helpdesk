import click

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import guard_destructive, init_site_context

from .migrate import TriggerCategoryMigration


@click.group("trigger-category")
@init_site_context
def trigger_category(ctx):
    """Commands for trigger category migration."""


@trigger_category.command("run")
@click.option("--start", default=0, type=int, help="Source rows to skip")
@click.option("--limit", default=1000, type=int, help="Page size: source rows read per query")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option(
    "--collection-name", default="zendesk_trigger_categories", help="Source table name for trigger categories"
)
@init_site_context
def run(ctx, start: int, limit: int, dry_run: bool, collection_name: str):
    """Migrate Zendesk trigger categories (needs Frappe Helpdesk Essentials)."""

    migration = TriggerCategoryMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
    )
    migration.run()


@trigger_category.command("clean", help="Delete every trigger category.")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Delete without asking",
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
