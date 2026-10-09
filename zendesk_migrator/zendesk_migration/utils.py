import logging
import os
import tomllib
from functools import wraps

import frappe
from frappe.commands import get_site, pass_context
from rich.logging import RichHandler

from zendesk_migrator.zendesk_migration import targets


def init_site_context(function):
    """
    This function is a decorator that initializes and connects to a Frappe site,
    executes the decorated function, and then commits any changes and destroys the site instance.

    Parameters:
    function (function): The function to be decorated.

    Returns:
    wrap_function (function): The decorated function.
    """

    @pass_context
    @wraps(function)
    def wrap_function(context, *args, **kwargs):
        if not hasattr(context, "obj"):
            context.obj = {}
        try:
            site = get_site(context)

            frappe.init(site=site)
            frappe.connect()
            # optimize_mariadb_for_migration()

        except Exception:
            print("Please specify --site sitename")

        function(context, *args, **kwargs)

        frappe.destroy()

    return wrap_function


class ErrorCounter(logging.Handler):
    """Counts records logged at ERROR or above, so a command can exit non-zero when it logged errors."""

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.count = 0

    def emit(self, record):
        self.count += 1


ERROR_COUNTER = ErrorCounter()


def get_logger(force=False) -> logging.Logger:
    """Get or create the Zendesk migration logger."""
    log_level = "INFO"
    logging.basicConfig(
        level=log_level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(rich_tracebacks=False, markup=False)],
    )
    custom_logger: logging.Logger = logging.getLogger("zendesk_migrator")
    if ERROR_COUNTER not in custom_logger.handlers:
        custom_logger.addHandler(ERROR_COUNTER)
    return custom_logger


OPERATOR_MAP = {
    # TODO: Need to handle ticket creat/updated is condition
    "is": "==",
    "changed": "changed",
    "is_not": "!=",
    "not_changed": "not_changed",
    "not_value_previous": "not_changed_from",
    "not_includes": "not in",
    "value": "changed_to",
    "includes": "in",
    "less_than": "<",
    "greater_than": ">",
    "not_present": "not set",
    "not_includes_string": "not like",
    "value_previous": "changed_from",
    "present": "set",
}


TICKET_FIELD_MAP = {
    "update_type": "_ticket_event",
    "assignee_id": "_assignee",
    "current_tags": "_tags",
    "status": "status",
    "priority": "priority",
    "type": "ticket_type",
    "group_id": "agent_group",
    "organization_id": "customer",
}


AUTOMATION_FIELD_MAP = {
    "current_tags": "_tags",
    "status": "status",
    "priority": "priority",
    "type": "ticket_type",
    "group_id": "agent_group",
    "organization_id": "customer",
    "OPEN": "_hours_since_status_Open",
    "PENDING": "_hours_since_status_Pending",
    "HOLD": "_hours_since_status_Hold",
    "CLOSED": "_hours_since_status_Closed",
    "RESOLVED": "_hours_since_status_Resolved",
    "SOLVED": "_hours_since_status_Solved",
    "satisfaction_score": targets.SATISFACTION_OFFERED,  # helpdesk_extended
}


def sanitize_group_name(name: str) -> str:
    """Strip characters that Frappe does not support in document names (apostrophes, quotes)."""
    return name.replace("'", "").replace('"', "")


def ticket_type_title(value: str) -> str:
    """HD Ticket Type / Subtype name for a Zendesk dropdown value: "payout_delay" -> "Payout Delay"."""
    return value.replace("_", " ").strip().title() if isinstance(value, str) else value


def ensure_ticket_type(title: str, dry_run: bool = False) -> str:
    """Create the HD Ticket Type a rule or macro sets or compares with, so its link resolves."""
    if title and not dry_run and not frappe.db.exists("HD Ticket Type", title):
        frappe.get_doc({"doctype": "HD Ticket Type", "__newname": title}).insert(ignore_permissions=True)
    return title


def read_config() -> dict | None:
    """config.toml from the site, else the bench, else the app; None when there is none."""
    paths = [
        os.path.join(frappe.get_site_path(), "config.toml"),
        os.path.join(frappe.utils.get_bench_path(), "config.toml"),
        frappe.get_app_source_path("zendesk_migrator", "config.toml"),
    ]
    for path in paths:
        if os.path.exists(path):
            with open(path, "rb") as f:  # nosemgrep
                return tomllib.load(f)
    return None


def guard_destructive():
    """Commands that delete migrated data run only on sites listed under clean_sites in [migration]
    of config.toml, so they cannot run on a live site by mistake."""
    import click

    site = frappe.local.site
    allowed = ((read_config() or {}).get("migration") or {}).get("clean_sites") or []
    if site not in allowed:
        raise click.UsageError(
            f"{site} is not in clean_sites under [migration] in config.toml; clean commands delete data "
            "and run only on the sites listed there."
        )
