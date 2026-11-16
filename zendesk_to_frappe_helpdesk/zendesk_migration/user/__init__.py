import click

from zendesk_to_frappe_helpdesk.zendesk_migration.utils import guard_destructive, init_site_context

from .agent_migrate import AgentMigration
from .customer_migrate import CustomerMigration


@click.group("user")
@init_site_context
def user(ctx):
    """Commands for user migration."""


@user.command("migrate-customers", help="Migrate customers from Zendesk to Frappe HD.")
@click.option("--start", default=0, type=int, help="Source rows to skip")
@click.option("--limit", default=1000, type=int, help="Page size: source rows read per query")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option("--collection-name", default="zendesk_incremental_users", help="Source table name for users")
@init_site_context
def run(ctx, start: int, limit: int, dry_run: bool, collection_name: str):
    """Migrate Zendesk end users to HD Customers, Contacts and website Users."""

    migration = CustomerMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
    )
    migration.run()


@user.command("clean-customers", help="Delete every HD Customer and Contact, and every user who is not a System User.")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Delete without asking",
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
@click.option("--start", default=0, type=int, help="Source rows to skip")
@click.option("--limit", default=1000, type=int, help="Page size: source rows read per query")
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
    """Migrate Zendesk agents to Frappe HD."""

    migration = AgentMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        collection_name=collection_name,
        group_name=group_name,
        group_membership_name=group_membership_name,
    )
    migration.run()


@user.command(
    "clean-agents",
    help="Delete every HD Agent, HD Team and team member, and every user except Administrator and Guest.",
)
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Delete without asking",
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
