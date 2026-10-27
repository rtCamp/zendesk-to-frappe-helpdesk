"""Work after a bulk ticket load, which inserts rows without running document hooks."""

import frappe

from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import get_logger

METHOD = "frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.post_load.run_post_load"


def run_post_load():
    """Refresh what Helpdesk caches about tickets.

    Helpdesk's get_attachments caches each document's attachment list for an hour, so a conversation
    viewed before its File rows were loaded would keep showing none. Ticket search needs nothing, because
    it reads MariaDB, whose full-text indexes update on insert.
    """
    logger = get_logger()
    try:
        from helpdesk.helpdesk.doctype.hd_ticket.api import get_attachments

        get_attachments.clear_cache()
        logger.info("Cleared Helpdesk's attachment cache.")
    except (ImportError, AttributeError):
        logger.info("Helpdesk has no attachment cache to clear.")


def enqueue_post_load(now: bool = False):
    """Run the post-load work as a background job, or now."""
    if now:
        run_post_load()
        return
    frappe.enqueue(
        METHOD, queue="long", job_id="zendesk-helpdesk-migrator-post-load", deduplicate=True, enqueue_after_commit=True
    )
    get_logger().info("Queued the post-load job (attachment cache).")
