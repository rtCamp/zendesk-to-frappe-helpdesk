"""The connector page's API, for System Managers: each method one action of connector/."""

import frappe

from frappe_zendesk_helpdesk_migrator.connector import mapping, reset, runs
from frappe_zendesk_helpdesk_migrator.connector import settings as conf
from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets


def has_app_permission() -> bool:
    """Whether the app switcher shows the migration page: to System Managers, as only they can open it."""
    return "System Manager" in frappe.get_roles()


def _guard():
    frappe.only_for("System Manager")


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_state() -> dict:
    """Everything the page shows on load."""
    _guard()
    doc = conf.settings()
    return {
        "site": {
            "name": frappe.local.site,
            "apps": [
                {"name": a, "version": getattr(frappe.get_module(a), "__version__", "")}
                for a in frappe.get_installed_apps()
            ],
            "extended": targets.extended(),
        },
        "settings": conf.read(),
        "tables": conf.tables(),
        "sections": mapping.summary(),
        "lock": {"locked": bool(doc.mapping_locked), "by": doc.mapping_locked_by, "on": doc.mapping_locked_on},
        "blockers": mapping.blockers(),
        "run": runs.view(runs.latest("Migration")),
        "reset": runs.view(runs.latest("Reset")),
    }


@frappe.whitelist(methods=["POST"])
def save_settings(values: dict | str) -> dict:
    """Save the connection, storage, API and run options; an empty secret keeps the stored one."""
    _guard()
    return conf.save(frappe.parse_json(values))


@frappe.whitelist(methods=["POST"])
def test_connection() -> dict:
    """Connect to the export: its server, schema and number of tables, or the error."""
    _guard()
    return conf.test_connection()


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_source_tables() -> list[str]:
    """The tables and views in the export's schema."""
    _guard()
    return conf.source_tables()


@frappe.whitelist(methods=["POST"])
def detect_tables() -> list[dict]:
    """Set each kind of data to its table under the standard name where the export has one."""
    _guard()
    return conf.detect_tables()


@frappe.whitelist(methods=["POST"])
def save_tables(tables: dict | str) -> list[dict]:
    """Save entity -> table ("" for none), with row counts and statuses."""
    _guard()
    return conf.set_tables(frappe.parse_json(tables))


@frappe.whitelist(methods=["POST"])
def refresh_mapping() -> list[dict]:
    """Suggest every mapping section again from the export; rows the user mapped are kept."""
    _guard()
    return mapping.refresh()


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_section(name: str) -> dict:
    """A mapping section's rows and what they can map to."""
    _guard()
    return mapping.section(name)


@frappe.whitelist(methods=["POST"])
def save_section(name: str, values: dict | str) -> dict:
    """Set rows of a section: source -> value ("" for none)."""
    _guard()
    return mapping.save_section(name, frappe.parse_json(values))


@frappe.whitelist(methods=["POST"])
def lock_mapping() -> None:
    """Lock the mapping; refused while a table is missing or a row unresolved."""
    _guard()
    mapping.lock()


@frappe.whitelist(methods=["POST"])
def unlock_mapping() -> None:
    """Unlock the mapping; plans that have not run are dropped."""
    _guard()
    mapping.unlock()


@frappe.whitelist(methods=["POST"])
def make_plan() -> dict:
    """Plan from the locked mapping."""
    _guard()
    return runs.make_plan()


@frappe.whitelist(methods=["POST"])
def approve_plan(name: str) -> dict:
    """Approve a plan."""
    _guard()
    return runs.approve(name)


@frappe.whitelist(methods=["POST"])
def delete_sample_tickets(name: str) -> dict:
    """Delete Helpdesk's sample tickets the plan collides with, and plan again."""
    _guard()
    return runs.delete_sample_tickets(name)


@frappe.whitelist(methods=["POST"])
def start_run(name: str) -> dict:
    """Run an approved plan in a background job."""
    _guard()
    return runs.start(name)


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_run(name: str) -> dict:
    """A run or a reset as the page shows it."""
    _guard()
    return runs.view(frappe.get_doc(runs.RUN, name))


@frappe.whitelist(methods=["POST"])
def start_reset(confirm: str) -> dict:
    """Delete what the migration wrote; *confirm* is the site's name."""
    _guard()
    return reset.start(confirm)


@frappe.whitelist(methods=["POST"])
def turn_on_rules() -> dict:
    """Activate the migrated triggers and automations."""
    _guard()
    return runs.turn_on_rules()


@frappe.whitelist(methods=["POST"])
def set_auto_customer() -> None:
    """Have new tickets take the customer of their contact."""
    _guard()
    runs.set_auto_customer()


@frappe.whitelist(methods=["GET"])
def download_report(name: str) -> None:
    """A run's report as Markdown."""
    _guard()
    frappe.response.filename = f"{name}.md"
    frappe.response.filecontent = runs.report(name)
    frappe.response.type = "download"
