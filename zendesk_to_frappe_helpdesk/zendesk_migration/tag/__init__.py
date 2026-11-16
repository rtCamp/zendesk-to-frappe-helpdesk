import click

from zendesk_to_frappe_helpdesk.zendesk_migration.utils import guard_destructive, init_site_context

from .migrate import TagMigration


@click.group("tag")
@init_site_context
def tag(ctx):
    """Commands for tag migration."""


@tag.command("run")
@click.option("--start", default=0, type=int, help="Source rows to skip")
@click.option("--limit", default=1000, type=int, help="Page size: source rows read per query")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option("--collection-name", default="zendesk_tags", help="Source table name for tags")
@init_site_context
def run(ctx, start: int, limit: int, dry_run: bool, collection_name: str):
    """Migrate Zendesk tags to Frappe Tag doctype."""

    migration = TagMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
    )
    migration.run()


@tag.command("clean", help="Delete every Tag.")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Delete without asking",
)
@init_site_context
def clean(ctx):
    guard_destructive()
    import frappe

    frappe.db.truncate("Tag")
    frappe.db.commit()  # nosemgrep
