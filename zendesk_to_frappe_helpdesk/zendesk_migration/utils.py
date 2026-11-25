import logging
import os
import re
import tomllib
from functools import wraps

import frappe
from frappe.commands import get_site, pass_context
from rich.logging import RichHandler

# An email a User can be named by: one Frappe accepts (frappe.utils.EMAIL_MATCH_PATTERN, ASCII only), whole. A User,
# a Contact and a ticket's requester hold one, and a save refuses any other, so an address Zendesk allows but Frappe
# does not counts as none. A user whose email does not match is left out and listed by the plan, never repaired by
# guess.
EMAIL_PATTERN = (
    r"^[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+(\.[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@([a-zA-Z0-9]([a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z0-9]([a-zA-Z0-9-]*[a-zA-Z0-9])?$"
)
# The same pattern inside a SQL string literal, its characters spelt as regex escapes where SQL would read them: "%"
# as a query parameter, "'" as the string's end, and braces as psycopg2's sql.SQL().format placeholders.
SQL_EMAIL_PATTERN = "".join(
    {"%": r"\x25", "'": r"\x27", "{": r"\x7b", "}": r"\x7d"}.get(character, character) for character in EMAIL_PATTERN
)
EMAIL_LENGTH = 140  # a User is named by its email, and Frappe's names hold 140 characters


def valid_email(value) -> bool:
    return isinstance(value, str) and len(value) <= EMAIL_LENGTH and re.fullmatch(EMAIL_PATTERN, value) is not None


def name_parts(name: str | None) -> tuple[str, str]:
    """A user's first name and the rest, from a Zendesk name that may be empty or only spaces."""
    words = (name or "").split()
    return (words[0] if words else ""), " ".join(words[1:])


def email_ok(column: str) -> str:
    """SQL condition: *column* holds an email valid_email() accepts."""
    return f"coalesce({column} ~ '{SQL_EMAIL_PATTERN}' AND length({column}) <= {EMAIL_LENGTH}, false)"


def init_site_context(function):
    """Run the decorated click command connected to the --site site, then destroy the site context."""

    @pass_context
    @wraps(function)
    def wrap_function(context, *args, **kwargs):
        # Without a site the command stops: pass_context turns the missing site into a usage error.
        site = get_site(context)
        try:
            frappe.init(site=site)
            frappe.connect()
            return function(context, *args, **kwargs)
        finally:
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


def get_logger() -> logging.Logger:
    """The app's logger: Rich output, and the error counter that sets the command's exit code."""
    logging.basicConfig(
        level="INFO",
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(rich_tracebacks=False, markup=False)],
    )
    custom_logger: logging.Logger = logging.getLogger("zendesk_to_frappe_helpdesk")
    if ERROR_COUNTER not in custom_logger.handlers:
        custom_logger.addHandler(ERROR_COUNTER)
    return custom_logger


NAME_LENGTH = 140  # characters in a Frappe document name or Data field
MARKUP = str.maketrans("", "", "<>")
TAG = re.compile(r"<[^<>]*>")


def plain(text: str) -> str:
    """*text* without markup, for a document name or a value a Link holds: tags go, then any stray angle bracket.

    Desk shows names and link titles as HTML, so a name from Zendesk must carry no markup. Frappe trims a name and
    a link value, so one with surrounding whitespace would never match: that goes too. A name is matched exactly
    wherever it is used, so every step, the plan and the reconciliation clean it with this one function.
    """
    return TAG.sub("", text).translate(MARKUP).strip()


def clip(text, length: int = NAME_LENGTH) -> str:
    """Display text cut to a Data field's length: an export's titles and samples can be longer."""
    text = str(text)
    return text if len(text) <= length else text[: length - 1] + "\u2026"


def team_names(groups) -> dict[str, str]:
    """Zendesk group id -> the name of its HD Team, from the export's (id, name) rows of groups.

    A name loses the quotes Frappe refuses and any angle brackets, keeps one line and 140 characters, and is
    never blank. MariaDB compares names ignoring case and accents, and treats all emoji as equal. A group whose name compares
    equal to an earlier group's gets " (2)", " (3)" and so on, so two groups never become one team. Groups
    are numbered in id order, so every step and every run names them alike.
    """
    teams, taken = {}, set()
    groups = sorted(((str(group_id), name) for group_id, name in groups), key=lambda group: (len(group[0]), group[0]))
    cleaned = {
        group_id: " ".join(plain(str(name or "")).replace("'", "").replace('"', "").split())[:NAME_LENGTH]
        for group_id, name in groups
    }
    keys = collation_keys([*cleaned.values()])
    for group_id, _name in groups:
        name = cleaned[group_id] or f"Group {group_id}"
        candidate, number = name, 1
        while (keys.get(candidate) or collation_keys([candidate])[candidate]) in taken:
            number += 1
            candidate = f"{name[: NAME_LENGTH - len(f' ({number})')]} ({number})"
        taken.add(keys.get(candidate) or collation_keys([candidate])[candidate])
        teams[group_id] = candidate
    return teams


def collation_keys(names) -> dict[str, bytes]:
    """Each name -> its weight as the site's names compare (utf8mb4_unicode_ci): equal weights, equal names."""
    names = list(dict.fromkeys(names))
    keys = {}
    for offset in range(0, len(names), 1000):
        chunk = names[offset : offset + 1000]
        rows = frappe.db.sql(
            "SELECT " + ", ".join(["WEIGHT_STRING(CAST(%s AS CHAR) COLLATE utf8mb4_unicode_ci)"] * len(chunk)), chunk
        )
        keys.update(zip(chunk, rows[0], strict=True))
    return keys


def ticket_type_title(value: str) -> str:
    """HD Ticket Type / Subtype name for a Zendesk dropdown value: "payout_delay" -> "Payout Delay"."""
    return value.replace("_", " ").strip().title() if isinstance(value, str) else value


def ticket_tags(tags) -> list[str]:
    """A ticket's tags as Helpdesk can hold them: each cut to a Tag's name length, empty ones and repeats left out.

    Zendesk allows longer tags than a Tag's name holds, and a tag names its Tag, so it loses any markup.
    Reset, rules and macros clean them the same way, so each names the Tag a ticket carries."""
    return [tag for tag in dict.fromkeys(plain(str(tag))[:NAME_LENGTH] for tag in tags or [] if tag) if tag]


NO_SUBJECT = "(no subject)"


def ticket_subject(subject, description) -> str:
    """A ticket's subject as Helpdesk needs one, which a ticket cannot be saved without: Zendesk's own, or else the
    first line of the ticket's description, cut to a subject's length."""
    from frappe.utils import strip_html_tags

    if subject and str(subject).strip():
        return str(subject)[:NAME_LENGTH]
    lines = (line.strip() for line in strip_html_tags(str(description or "")).splitlines())
    return (next((line for line in lines if line), "") or NO_SUBJECT)[:NAME_LENGTH]


def placeholder_email(user_id) -> str:
    """The address of a Zendesk user who has none: Frappe accepts it as an email, and nothing can reach it."""
    return f"zendesk-user-{user_id if user_id is not None else 'unknown'}@example.invalid"


def requester_email(email, requester_id) -> str:
    """A ticket's raised_by: its requester's email, or a placeholder when Zendesk gives none Frappe accepts.

    raised_by must be a valid email for the ticket to be saved, and Helpdesk fills an empty one with whoever saves
    the ticket next, so it is never left empty."""
    return email if valid_email(email) else placeholder_email(requester_id)


def helpdesk_tag_fields() -> dict:
    """The fields Helpdesk sets on a Tag it creates, so its tag picker lists the tag, for those the site has."""
    meta = frappe.get_meta("Tag")
    return {field: value for field, value in (("app", "helpdesk"), ("color", "Gray")) if meta.has_field(field)}


def insert_tags(tags) -> None:
    """Create a Tag, named by the tag itself, for each of *tags* the site does not have, as Helpdesk creates one."""
    extra = helpdesk_tag_fields()
    frappe.db.bulk_insert(
        "Tag",
        fields=["name", *extra],
        values=[[tag, *extra.values()] for tag in sorted(tags)],
        ignore_duplicates=True,
    )


def ensure_ticket_type(title: str, dry_run: bool = False) -> str:
    """Create the HD Ticket Type a rule or macro sets or compares with, so its link resolves."""
    if title and not dry_run and not frappe.db.exists("HD Ticket Type", title):
        frappe.get_doc({"doctype": "HD Ticket Type", "__newname": title}).insert(ignore_permissions=True)
    return title


def read_config() -> dict | None:
    """config.toml from the site, else the bench, else the app, with the Zendesk Migration Settings laid
    over it section by section. None when there is neither."""
    from zendesk_to_frappe_helpdesk.connector.settings import config

    paths = [
        os.path.join(frappe.get_site_path(), "config.toml"),
        os.path.join(frappe.utils.get_bench_path(), "config.toml"),
        frappe.get_app_source_path("zendesk_to_frappe_helpdesk", "config.toml"),
    ]
    found = next((path for path in paths if os.path.exists(path)), None)
    toml = {}
    if found:
        with open(found, "rb") as config_file:  # nosemgrep
            toml = tomllib.load(config_file)
    saved = config()
    if not (found or saved):
        return None
    return {**toml, **{section: {**(toml.get(section) or {}), **values} for section, values in saved.items()}}


def guard_destructive():
    """Stop a command that deletes migrated data unless the site is listed under clean_sites in [migration]
    of config.toml, so it cannot run on a live site by mistake."""
    import click

    site = frappe.local.site
    allowed = ((read_config() or {}).get("migration") or {}).get("clean_sites") or []
    if isinstance(allowed, str):  # one site written without the list's brackets, matched whole
        allowed = [allowed]
    if site not in allowed:
        raise click.UsageError(
            f"{site} is not in clean_sites under [migration] in config.toml; clean commands delete data "
            "and run only on the sites listed there."
        )
