import click

from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import guard_destructive, init_site_context

from .migrate import TagMigration


@click.group("tag", help="Commands for tag migration.")
@init_site_context
def tag(ctx):
    """Commands for tag migration."""
    pass


@tag.command("run")
@click.option("--start", default=0, type=int, help="Number of documents to skip")
@click.option("--limit", default=1000, type=int, help="Maximum number of documents to migrate")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option("--collection-name", default="zendesk_tags", help="Source table name for tags")
@init_site_context
def run(ctx, start: int, limit: int, dry_run: bool, collection_name: str):
    """Migrates Zendesk tags to Frappe Tag doctype."""

    migration = TagMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
    )
    migration.run()


@tag.command("clean", help="Clean up tag-related data.")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Confirm before removing tag's data",
)
@init_site_context
def clean(ctx):
    guard_destructive()
    import frappe

    frappe.db.truncate("Tag")
    frappe.db.commit()  # nosemgrep
