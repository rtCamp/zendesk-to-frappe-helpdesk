import click

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.base import NOTE
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import guard_destructive, init_site_context

from .migrate import TicketMigration
from .migrate_frappe_style import TicketFrappeStyleMigration


@click.group("ticket")
@init_site_context
def ticket(ctx):
    """Commands for ticket migration."""


@ticket.command("run")
@click.option("--start", default=0, type=int, help="Source rows to skip")
@click.option("--limit", default=1000, type=int, help="Number of tickets read and committed per page")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just run the process")
@click.option(
    "--status", default=None, help="Only migrate ticket with specific status from Zendesk to Frappe HD Ticket doctype"
)
@click.option("--collection-name", default="zendesk_incremental_tickets", help="Source table name for tickets")
@click.option(
    "--ticket-fields-collection-name", default="zendesk_ticket_fields", help="Source table name for ticket fields"
)
@click.option(
    "--ticket-score-collection-name",
    default="zendesk_ticket_scores",
    help="Source table name for ticket scores",
)
@click.option(
    "--ticket-comment-collection-name",
    default="zendesk_ticket_comments",
    help="Source table name for ticket comments",
)
@click.option(
    "--ticket-matrix-collection-name",
    default="zendesk_ticket_metric_events",
    help="Source table name for ticket metric events",
)
@click.option("--group-collection-name", default="zendesk_groups", help="Source table name for groups")
@click.option("--user-collection-name", default="zendesk_incremental_users", help="Source table name for users")
@click.option(
    "--only-tags", is_flag=True, default=False, help="Only migrate tags from Zendesk to Frappe HD Ticket doctype"
)
@click.option(
    "--only-follower",
    is_flag=True,
    default=False,
    help="Only migrate followers from Zendesk to Frappe HD Ticket doctype",
)
@click.option(
    "--only-files",
    is_flag=True,
    default=False,
    help="Only add files to already-migrated Communications: inline images with --save-files-from-url, "
    "attachments with --from-attachment. Without either it does nothing",
)
@click.option(
    "--save-files-from-url/--no-save-files-from-url",
    default=False,
    show_default=True,
    help="Download inline images from Zendesk during the load. Off by default: the load makes no network "
    "calls; download them afterwards with `ticket run --only-files --save-files-from-url`",
)
@click.option(
    "--updated-at-from",
    default=None,
    help="Only migrate tickets updated at or after this datetime (e.g. '2024-01-01' or '2024-01-01 00:00:00')",
)
@click.option(
    "--updated-at-to",
    default=None,
    help="Only migrate tickets updated before this datetime (e.g. '2025-01-01' or '2024-12-31 23:59:59')",
)
@click.option(
    "--ticket-notification-collection-name",
    default="zendesk_email_notifications",
    help="Source table name for notifications",
)
@click.option(
    "--only-missing",
    is_flag=True,
    default=False,
    help="Only migrate tickets that do not exist in Frappe HD Ticket doctype",
)
@click.option(
    "--only-missing-communications",
    is_flag=True,
    default=False,
    help="Only migrate communications/comments missing from already-migrated tickets",
)
@click.option(
    "--from-attachment",
    is_flag=True,
    default=False,
    help="Only migrate attachments for already-migrated Communications",
)
@click.option(
    "--on-collision",
    type=click.Choice(["stop", "skip"]),
    default=None,
    help="A Zendesk ticket id the site already uses for another ticket: stop before writing anything, or skip it. "
    "Default: the profile's tickets.on_collision (stop)",
)
@click.option(
    "--unknown-assignee",
    type=click.Choice(["unassigned", "administrator"]),
    default=None,
    help="Assignees and followers missing from the users export: leave them out, or give them to Administrator. "
    "Default: the profile's users.unknown_assignee (unassigned)",
)
@click.option(
    "--workers", default=1, show_default=True, help="Load tickets as this many background jobs over id ranges"
)
@click.option("--inline", is_flag=True, help="With --workers, run the ranges one after another in this process")
@click.option("--restart", is_flag=True, help="Ignore the checkpoint of an unfinished run and start over")
@click.option(
    "--drop-indexes/--keep-indexes",
    default=None,
    help="Drop the secondary indexes of HD Ticket, Communication and File for the load and rebuild them after "
    "(for the initial bulk load; `ticket restore-indexes` recovers them if the run is killed). "
    "Default: drop them with --workers above 1, keep them otherwise",
)
@click.option(
    "--ticket-file-copies",
    is_flag=True,
    help="Also attach each attachment to its ticket (Desk's sidebar); the agent UI reads only the comment's copy",
)
@click.option("--id-from", type=int, default=None, help="Only tickets with this Zendesk id or higher")
@click.option("--id-to", type=int, default=None, help="Only tickets with this Zendesk id or lower")
@click.option(
    "--post-load/--no-post-load",
    default=True,
    show_default=True,
    help="Queue the post-load job (attachment cache) when the load ends",
)
@init_site_context
def run(
    ctx,
    start: int,
    limit: int,
    dry_run: bool,
    status: str | None,
    collection_name: str,
    ticket_fields_collection_name: str,
    ticket_score_collection_name: str,
    ticket_comment_collection_name: str,
    ticket_matrix_collection_name: str,
    group_collection_name: str,
    user_collection_name: str,
    only_tags: bool,
    only_follower: bool,
    only_files: bool,
    save_files_from_url: bool,
    updated_at_from: str | None,
    updated_at_to: str | None,
    ticket_notification_collection_name: str,
    only_missing: bool,
    only_missing_communications: bool,
    from_attachment: bool,
    on_collision: str,
    unknown_assignee: str,
    workers: int,
    inline: bool,
    restart: bool,
    drop_indexes: bool | None,
    ticket_file_copies: bool,
    id_from: int | None,
    id_to: int | None,
    post_load: bool,
):
    """Migrate Zendesk tickets to Frappe HD Ticket doctype."""

    migration = TicketMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        status=status,
        collection_name=collection_name,
        ticket_fields_collection_name=ticket_fields_collection_name,
        ticket_comment_collection_name=ticket_comment_collection_name,
        group_collection_name=group_collection_name,
        user_collection_name=user_collection_name,
        only_tags=only_tags,
        ticket_score_collection_name=ticket_score_collection_name,
        only_follower=only_follower,
        only_files=only_files,
        save_files_from_url=save_files_from_url,
        ticket_matrix_collection_name=ticket_matrix_collection_name,
        updated_at_from=updated_at_from,
        updated_at_to=updated_at_to,
        ticket_notification_collection_name=ticket_notification_collection_name,
        only_missing=only_missing,
        only_missing_communications=only_missing_communications,
        from_attachment=from_attachment,
        on_collision=on_collision,
        unknown_assignee=unknown_assignee,
        workers=workers,
        inline=inline,
        restart=restart,
        drop_indexes=drop_indexes,
        ticket_file_copies=ticket_file_copies,
        id_from=id_from,
        id_to=id_to,
        post_load=post_load,
    )
    migration.run()


@ticket.command("run-missing", help="Migrate tickets with Frappe-assigned IDs (avoids production ID conflicts).")
@click.option("--start", default=0, type=int, help="Source rows to skip")
@click.option("--limit", default=1000, type=int, help="Page size: source rows read per query")
@click.option("--dry-run", is_flag=True, help="Do not insert or delete data, just log what would happen")
@click.option("--status", default=None, help="Only migrate tickets with this Zendesk status")
@click.option("--collection-name", default="zendesk_incremental_tickets", help="Source table name for tickets")
@click.option(
    "--ticket-fields-collection-name", default="zendesk_ticket_fields", help="Source table name for ticket fields"
)
@click.option(
    "--ticket-score-collection-name",
    default="zendesk_ticket_scores",
    help="Source table name for ticket scores",
)
@click.option(
    "--ticket-comment-collection-name",
    default="zendesk_ticket_comments",
    help="Source table name for ticket comments",
)
@click.option(
    "--ticket-matrix-collection-name",
    default="zendesk_ticket_metric_events",
    help="Source table name for ticket metric events",
)
@click.option("--group-collection-name", default="zendesk_groups", help="Source table name for groups")
@click.option("--user-collection-name", default="zendesk_incremental_users", help="Source table name for users")
@click.option(
    "--ticket-notification-collection-name",
    default="zendesk_email_notifications",
    help="Source table name for email notifications",
)
@click.option(
    "--updated-at-from",
    default=None,
    help="Only migrate tickets updated at or after this datetime (e.g. '2024-01-01')",
)
@click.option(
    "--updated-at-to",
    default=None,
    help="Only migrate tickets updated before this datetime (e.g. '2024-12-31')",
)
@click.option(
    "--save-files-from-url/--no-save-files-from-url",
    default=False,
    show_default=True,
    help="Download inline images from Zendesk during the load. Off by default: the load makes no network "
    "calls; download them afterwards with `ticket run --only-files --save-files-from-url`",
)
@click.option(
    "--id-map-filename",
    default="zendesk_ticket_id_map.jsonl",
    help="Filename (under site root) for the Zendesk→Frappe ID mapping log",
)
@click.option(
    "--unknown-assignee",
    type=click.Choice(["unassigned", "administrator"]),
    default=None,
    help="Assignees and followers missing from the users export: leave them out, or give them to Administrator. "
    "Default: the profile's users.unknown_assignee (unassigned)",
)
@init_site_context
def run_frappe_style(
    ctx,
    start: int,
    limit: int,
    dry_run: bool,
    status: str | None,
    collection_name: str,
    ticket_fields_collection_name: str,
    ticket_score_collection_name: str,
    ticket_comment_collection_name: str,
    ticket_matrix_collection_name: str,
    group_collection_name: str,
    user_collection_name: str,
    ticket_notification_collection_name: str,
    updated_at_from: str | None,
    updated_at_to: str | None,
    save_files_from_url: bool,
    id_map_filename: str,
    unknown_assignee: str,
):
    """Migrate Zendesk tickets using Frappe-assigned IDs to avoid conflicts with production tickets."""
    migration = TicketFrappeStyleMigration(
        start=start,
        limit=limit,
        dry_run=dry_run,
        status=status,
        collection_name=collection_name,
        ticket_fields_collection_name=ticket_fields_collection_name,
        ticket_comment_collection_name=ticket_comment_collection_name,
        ticket_matrix_collection_name=ticket_matrix_collection_name,
        ticket_score_collection_name=ticket_score_collection_name,
        group_collection_name=group_collection_name,
        user_collection_name=user_collection_name,
        ticket_notification_collection_name=ticket_notification_collection_name,
        updated_at_from=updated_at_from,
        updated_at_to=updated_at_to,
        save_files_from_url=save_files_from_url,
        id_map_filename=id_map_filename,
        unknown_assignee=unknown_assignee,
    )
    migration.run()


@ticket.command("restore-indexes", help="Rebuild indexes that a killed ticket or customer load left dropped.")
@init_site_context
def restore_indexes(ctx):
    from ..load_state import IndexGuard, pending_index_doctypes
    from ..utils import get_logger
    from .migrate import TicketMigration

    doctypes = pending_index_doctypes()
    if not doctypes:
        get_logger().info("No dropped indexes are pending.")
        return
    migration = object.__new__(TicketMigration)
    migration._logger = get_logger()
    IndexGuard(migration, doctypes).restore()
    get_logger().info("Restored the indexes of %s.", ", ".join(doctypes))


@ticket.command("post-load", help="Refresh the cache a bulk ticket load leaves stale (attachments).")
@click.option("--now", is_flag=True, help="Run in this process instead of as a background job")
@init_site_context
def post_load(ctx, now: bool):
    from .post_load import enqueue_post_load

    enqueue_post_load(now=now)


@ticket.command("clean", help="Delete every ticket, with its communications, comments and their rows.")
@click.confirmation_option(
    prompt="Are you sure you want to delete?",
    help="Delete without asking",
)
@init_site_context
def clean(ctx):
    guard_destructive()
    clean_ticket_data()


def clean_ticket_data():
    """Delete every ticket and every row that belongs to one."""
    import frappe

    frappe.db.truncate("HD Ticket")
    if targets.extended():
        frappe.db.truncate(targets.TRIAGE_LOG)
    frappe.db.truncate("Communication")
    # Comment is Frappe's shared table: only the comments on tickets go, internal notes and timeline entries alike.
    frappe.db.sql(  # nosemgrep
        """DELETE FROM `tabFile` WHERE attached_to_doctype = %s
        AND attached_to_name IN (SELECT name FROM `tabComment` WHERE reference_doctype = 'HD Ticket')""",
        NOTE,
    )
    if frappe.db.table_exists("HD Comment Reaction"):
        frappe.db.sql(  # nosemgrep
            """DELETE FROM `tabHD Comment Reaction`
            WHERE parent IN (SELECT name FROM `tabComment` WHERE reference_doctype = 'HD Ticket')"""
        )
    # Frappe's own "Attachment" log Comments on the notes, then the notes and the tickets' other Comments.
    frappe.db.sql(  # nosemgrep
        """DELETE c FROM `tabComment` c JOIN `tabComment` n ON n.name = c.reference_name
        WHERE c.reference_doctype = %s AND n.reference_doctype = 'HD Ticket'""",
        NOTE,
    )
    frappe.db.delete(NOTE, {"reference_doctype": "HD Ticket"})
    frappe.db.delete(NOTE, {"reference_doctype": "Communication"})  # Every Communication is gone.
    frappe.db.delete("File", {"attached_to_doctype": ["in", ["HD Ticket", "Communication"]]})
    # Rows in shared tables that point at tickets
    frappe.db.delete("Tag Link", {"document_type": "HD Ticket"})
    frappe.db.delete("Document Follow", {"ref_doctype": "HD Ticket"})
    frappe.db.delete("ToDo", {"reference_type": "HD Ticket"})
    # The load's checkpoints and the record of what pull and migrate runs wrote, or the next run would resume past
    # tickets that are gone.
    from zendesk_to_frappe_helpdesk.zendesk_migration import ledger
    from zendesk_to_frappe_helpdesk.zendesk_migration.load_state import TABLE, ensure_table

    ensure_table()
    frappe.db.sql(f"DELETE FROM `{TABLE}` WHERE job LIKE 'tickets|%%' OR job LIKE 'live|%%'")  # nosemgrep
    ledger.clear()
    frappe.db.commit()  # nosemgrep


@ticket.command("attachments")
@click.option("--workers", default=8, type=int, help="Attachments downloaded at a time")
@click.option("--ticket-file-copies", is_flag=True, help="Also attach each file to its ticket (Desk's sidebar list)")
@click.option("--dry-run", is_flag=True, help="Download, but save nothing")
@init_site_context
def attachments(ctx, workers: int, ticket_file_copies: bool, dry_run: bool):
    """Copy each attachment of the migrated tickets into this site's storage (run after `ticket run`).

    Only with attachments.file_url empty; a re-run downloads only what is missing."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.attachments import AttachmentMigration

    AttachmentMigration(workers=workers, ticket_file_copies=ticket_file_copies, dry_run=dry_run).run()
