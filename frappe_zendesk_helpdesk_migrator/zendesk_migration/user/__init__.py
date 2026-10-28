import click

from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import guard_destructive, init_site_context

from .agent_migrate import AgentMigration
from .customer_migrate import CustomerMigration


@click.group("user", help="Commands for user migration.")
@init_site_context
def user(ctx):
    """Commands for user migration."""


@user.command("migrate-customers", help="Migrate customers from Zendesk to Frappe HD.")
@click.option("--start", default=0, type=int, help="Number of documents to skip")
@click.option("--limit", default=1000, type=int, help="Maximum number of documents to migrate")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option("--collection-name", default="zendesk_incremental_users", help="Source table name for users")
@click.option("--migrate-unsubscribe", is_flag=True, help="Also import Email Unsubscribe records")
@init_site_context
def run(ctx, start: int, limit: int, dry_run: bool, collection_name: str, migrate_unsubscribe: bool):
    """Migrates Zendesk end users to HD Customers, Contacts and website Users."""

    migration = CustomerMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
        migrate_unsubscribe=migrate_unsubscribe,
    )
    migration.run()


@user.command("clean-customers", help="Clean up user-related data.")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Confirm before removing user's data",
)
@init_site_context
def clean(ctx):
    guard_destructive()
    import frappe

    frappe.db.truncate("HD Customer")
    frappe.db.truncate("Contact")
    # The child rows of the emptied tables go too. The customer step takes an email whose Contact is a
    # customer's member as having its customer, so a member row left behind would stop the next run.
    frappe.db.truncate("HD Customer Member")
    for child in ("Contact Email", "Contact Phone", "Dynamic Link"):
        frappe.db.delete(child, {"parenttype": "Contact"})
    frappe.db.delete("User", {"user_type": ["not in", ["System User"]], "name": ["not in", ["Administrator", "Guest"]]})

    frappe.db.commit()  # nosemgrep


@user.command("migrate-agents", help="Migrate agents from Zendesk to Frappe HD.")
@click.option("--start", default=0, type=int, help="Number of documents to skip")
@click.option("--limit", default=1000, type=int, help="Maximum number of documents to migrate")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option("--collection-name", default="zendesk_incremental_users", help="Source table name for users")
@click.option("--group-name", default="zendesk_groups", help="Source table name for group names")
@click.option(
    "--group-membership-name", default="zendesk_group_memberships", help="Source table name for group memberships"
)
@init_site_context
def migrate_agents(
    ctx, start: int, limit: int, dry_run: bool, collection_name: str, group_name: str, group_membership_name: str
):
    """Migrates Zendesk agents to Frappe HD."""

    migration = AgentMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
        group_name=group_name,
        group_membership_name=group_membership_name,
    )
    migration.run()


@user.command("clean-agents", help="Clean up agent-related data.")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Confirm before removing agent's data",
)
@init_site_context
def clean_agents(ctx):
    guard_destructive()
    import frappe

    frappe.db.truncate("HD Agent")
    frappe.db.truncate("HD Team")
    frappe.db.truncate("HD Team Member")
    frappe.db.delete("User", {"name": ["not in", ["Administrator", "Guest"]]})
    frappe.db.delete("Notification Settings", {"name": ["not in", ["Administrator", "Guest"]]})
    frappe.db.commit()  # nosemgrep
