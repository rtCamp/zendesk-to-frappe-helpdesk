import logging
import os
import re
import tomllib
from functools import wraps

import frappe
from frappe.commands import get_site, pass_context
from rich.logging import RichHandler

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets

# An email a User can be named by: no spaces, one "@", a dot in the domain. A user whose email is not one is
# left out and listed by the plan, never repaired by guess.
EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


def valid_email(value) -> bool:
    return isinstance(value, str) and re.fullmatch(EMAIL_PATTERN, value) is not None


def name_parts(name: str | None) -> tuple[str, str]:
    """A user's first name and the rest, from a Zendesk name that may be empty or only spaces."""
    words = (name or "").split()
    return (words[0] if words else ""), " ".join(words[1:])


def email_ok(column: str) -> str:
    """SQL condition: *column* holds an email valid_email() accepts."""
    return f"coalesce({column} ~ '{EMAIL_PATTERN}', false)"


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
    custom_logger: logging.Logger = logging.getLogger("frappe_zendesk_helpdesk_migrator")
    if ERROR_COUNTER not in custom_logger.handlers:
        custom_logger.addHandler(ERROR_COUNTER)
    return custom_logger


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
    """config.toml from the site, else the bench, else the app, with the Zendesk Migration Settings laid
    over it section by section; None when there is neither."""
    from frappe_zendesk_helpdesk_migrator.connector.settings import config

    paths = [
        os.path.join(frappe.get_site_path(), "config.toml"),
        os.path.join(frappe.utils.get_bench_path(), "config.toml"),
        frappe.get_app_source_path("frappe_zendesk_helpdesk_migrator", "config.toml"),
    ]
    found = next((path for path in paths if os.path.exists(path)), None)
    toml = {}
    if found:
        with open(found, "rb") as f:  # nosemgrep
            toml = tomllib.load(f)
    saved = config()
    if not (found or saved):
        return None
    return {**toml, **{section: {**(toml.get(section) or {}), **values} for section, values in saved.items()}}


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
