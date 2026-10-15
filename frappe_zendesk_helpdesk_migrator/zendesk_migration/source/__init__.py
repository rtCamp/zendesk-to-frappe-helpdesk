import click

from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import init_site_context

from .indexes import SourceIndexMigration


@click.group("source", help="Commands that prepare the Zendesk export.")
@init_site_context
def source(ctx):
    """Commands that prepare the Zendesk export."""
    pass


@source.command("index", help="Create the indexes the migration needs on the Postgres export. Run before migrating.")
@click.option("--dry-run", is_flag=True, help="Print the statements without running them")
@init_site_context
def index(ctx, dry_run: bool):
    SourceIndexMigration(dry_run=dry_run).run()
