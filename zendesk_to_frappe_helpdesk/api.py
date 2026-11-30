"""The connector page's API for System Managers. Each method is one action of connector/."""

import functools
from urllib.parse import urlencode

import frappe
import frappe.utils.scheduler

from zendesk_to_frappe_helpdesk.connector import jobs, live, mapping, oauth, pull, reset, runs
from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.zendesk_migration import targets


def has_app_permission() -> bool:
    """Whether the app switcher shows the migration page. Only System Managers see it, as only they can open it."""
    return "System Manager" in frappe.get_roles()


def _guard():
    frappe.only_for("System Manager")


def surfaced(fn):
    """Show a refusal, such as a ConnectorError, on the page as its message.

    Raised on its own, a ValidationError would only tell the page that the server failed.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except frappe.ValidationError as e:
            if not frappe.local.message_log:
                frappe.msgprint(str(e), title=frappe._("Not done"), indicator="red")
            raise

    return wrapper


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
@surfaced
def get_state() -> dict:
    """Everything the page shows on load."""
    _guard()
    doc = conf.settings()
    return {
        "site": {
            "name": frappe.local.site,
            "apps": [
                {"name": app, "version": getattr(frappe.get_module(app), "__version__", "")}
                for app in frappe.get_installed_apps()
            ],
            "essentials": targets.extended(),
        },
        "settings": conf.read(),
        "tables": conf.tables(),
        "sections": mapping.summary(),
        "lock": {"locked": bool(doc.mapping_locked), "by": doc.mapping_locked_by, "on": doc.mapping_locked_on},
        "blockers": mapping.blockers(),
        "run": runs.view(runs.latest("Migration")),
        "reset": runs.view(runs.latest("Reset")),
        "pull": runs.view(runs.latest("Pull")),
        "live": runs.view(runs.latest("Pull and migrate")),
        "data_pulled": doc.source == conf.ZENDESK and pull.data_pulled(),
        "labels": conf.LABELS,
        "scheduler_off": frappe.utils.scheduler.is_scheduler_inactive(),
    }


@frappe.whitelist(methods=["POST"])
@surfaced
def save_settings(values: dict | str) -> dict:
    """Save the connection, storage, API and run options. An empty secret keeps the stored one."""
    _guard()
    return conf.save(frappe.parse_json(values))


@frappe.whitelist(methods=["POST"])
@surfaced
def zendesk_oauth_start(origin: str) -> dict:
    """The Zendesk URL where an admin lets this site read the account. *origin* is the page's own address."""
    _guard()
    return {"url": oauth.start(origin)}


@frappe.whitelist(methods=["GET"])
def zendesk_oauth_callback(code=None, state=None, error=None, error_description=None):
    """Where Zendesk sends the admin back after the sign-in. Stores the tokens and returns to the Connect step."""
    _guard()
    try:
        oauth.finish(code, state, error, error_description)
        query = {"zendesk_oauth": "signed_in"}
    except oauth.OAuthError as e:
        query = {"zendesk_oauth_error": str(e)}
    frappe.local.response["type"] = "redirect"
    frappe.local.response["location"] = "/zendesk_migration?" + urlencode(query)


@frappe.whitelist(methods=["POST"])
@surfaced
def test_connection() -> dict:
    """Connect to the export: its server, schema and number of tables, or the error."""
    _guard()
    return conf.test_connection()


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
@surfaced
def get_source_tables() -> list[str]:
    """The tables and views in the export's schema."""
    _guard()
    return conf.source_tables()


@frappe.whitelist(methods=["POST"])
@surfaced
def detect_tables() -> list[dict]:
    """Set each kind of data to its table under the standard name where the export has one."""
    _guard()
    return conf.detect_tables()


@frappe.whitelist(methods=["POST"])
@surfaced
def save_tables(tables: dict | str) -> list[dict]:
    """Save entity -> table ("" for none), with row counts and statuses."""
    _guard()
    return conf.set_tables(frappe.parse_json(tables))


@frappe.whitelist(methods=["POST"])
@surfaced
def refresh_mapping() -> list[dict]:
    """Suggest every mapping section again from the export. Rows the user mapped are kept."""
    _guard()
    return mapping.refresh()


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
@surfaced
def get_section(name: str) -> dict:
    """A mapping section's rows and what they can map to."""
    _guard()
    return mapping.section(name)


@frappe.whitelist(methods=["POST"])
@surfaced
def save_section(name: str, values: dict | str) -> dict:
    """Set rows of a section from *values* (source -> value, "" for none)."""
    _guard()
    return mapping.save_section(name, frappe.parse_json(values))


@frappe.whitelist(methods=["POST"])
@surfaced
def lock_mapping() -> None:
    """Lock the mapping. This is refused while a table is missing or a row is unresolved."""
    _guard()
    mapping.lock()


@frappe.whitelist(methods=["POST"])
@surfaced
def unlock_mapping() -> None:
    """Unlock the mapping and drop the plans that have not run."""
    _guard()
    mapping.unlock()


@frappe.whitelist(methods=["POST"])
@surfaced
def make_plan() -> dict:
    """Plan from the locked mapping."""
    _guard()
    return runs.make_plan()


@frappe.whitelist(methods=["POST"])
@surfaced
def approve_plan(name: str) -> dict:
    """Approve a plan."""
    _guard()
    return runs.approve(name)


@frappe.whitelist(methods=["POST"])
@surfaced
def delete_sample_tickets(name: str) -> dict:
    """Delete Helpdesk's sample tickets the plan collides with, and plan again."""
    _guard()
    return runs.delete_sample_tickets(name)


@frappe.whitelist(methods=["POST"])
@surfaced
def start_run(name: str) -> dict:
    """Run an approved plan in a background job."""
    _guard()
    return runs.start(name)


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
@surfaced
def get_run(name: str) -> dict:
    """A run or a reset as the page shows it."""
    _guard()
    return runs.view(frappe.get_doc(runs.RUN, name))


@frappe.whitelist(methods=["POST"])
@surfaced
def start_reset(confirm: str) -> dict:
    """Delete what the migration wrote. *confirm* must be the site's name."""
    _guard()
    return reset.start(confirm)


@frappe.whitelist(methods=["POST"])
@surfaced
def turn_on_rules() -> dict:
    """Activate the migrated triggers and automations."""
    _guard()
    return runs.turn_on_rules()


@frappe.whitelist(methods=["POST"])
@surfaced
def set_auto_customer() -> None:
    """Have new tickets take the customer of their contact."""
    _guard()
    runs.set_auto_customer()


@frappe.whitelist(methods=["GET"])
@surfaced
def download_report(name: str) -> None:
    """A run's report as Markdown."""
    _guard()
    frappe.response.filename = f"{name}.md"
    frappe.response.filecontent = runs.report(name)
    frappe.response.type = "download"


@frappe.whitelist(methods=["POST"])
@surfaced
def start_pull(scope: str = pull.DATA) -> dict:
    """Pull the Zendesk account into the site.

    The fields come first ("fields"). Once the mapping is locked, the data follows ("data"). Each stream starts
    where the last pull that read it left off.
    """
    _guard()
    return pull.start(scope)


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
@surfaced
def get_live_preflight() -> dict:
    """What stops a pull and migrate run from starting, what to know first, and what it will do."""
    _guard()
    return live.preflight()


@frappe.whitelist(methods=["POST"])
@surfaced
def delete_live_sample_tickets() -> dict:
    """Delete Helpdesk's sample tickets, whose IDs Zendesk tickets may use, and check again before the start."""
    _guard()
    return live.delete_sample_tickets()


@frappe.whitelist(methods=["POST"])
@surfaced
def start_live() -> dict:
    """Pull the Zendesk account and migrate it together, from the locked mapping."""
    _guard()
    return live.start()


@frappe.whitelist(methods=["POST"])
@surfaced
def retry_failed(name: str) -> dict:
    """Give a pull and migrate run's failed tickets another try."""
    _guard()
    return live.retry_failed(name)


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
@surfaced
def get_storage() -> dict:
    """What pulling the account's data roughly needs on this site's disk, and what the disk has."""
    _guard()
    return pull.storage()


@frappe.whitelist(methods=["POST"])
@surfaced
def pause_run(name: str) -> dict:
    """Pause a run. A pull pauses after its page, a migration after its step and a reset after its batch."""
    _guard()
    jobs.pause(name)
    return runs.view(frappe.get_doc(runs.RUN, name))


@frappe.whitelist(methods=["POST"])
@surfaced
def resume_run(name: str) -> dict:
    """Resume a paused run, one that needs attention or failed, or one whose job stopped."""
    _guard()
    jobs.resume(name)
    return runs.view(frappe.get_doc(runs.RUN, name))


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
@surfaced
def get_files() -> list[dict]:
    """The pulled files and the pull file on the site, with their sizes and which is active."""
    _guard()
    return pull.files()


@frappe.whitelist(methods=["POST"])
@surfaced
def delete_files(names: list | str) -> list[dict]:
    """Delete the files *names*, which are pulled files or the pull file. Either all are deleted or none."""
    _guard()
    pull.delete_files(frappe.parse_json(names))
    return pull.files()
