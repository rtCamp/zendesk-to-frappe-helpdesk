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


@source.command(
    "stage",
    help="Copy the PostgreSQL export, as it is, into a sealed DuckDB file in the site's private folder.",
)
@click.option("--name", default="postgres", show_default=True, help="Label of the file: export-<name>.duckdb")
@init_site_context
def stage(ctx, name: str):
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import read_config

    from . import staging
    from .adapter import connect_postgres

    target = staging.path_of(staging.sealed_name(name))
    conn = connect_postgres((read_config() or {}).get("postgres") or {})
    try:
        counts = staging.copy_from_postgres(conn, target)
    finally:
        conn.close()
    click.echo(f"{target}: {len(counts)} tables, {sum(counts.values())} rows")
