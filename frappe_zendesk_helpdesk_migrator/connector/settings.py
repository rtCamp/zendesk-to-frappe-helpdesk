"""Zendesk Migration Settings: the source (a PostgreSQL export, or the Zendesk account a pull reads), its
connection, the Zendesk API, run options and tables."""

import os

import frappe
from frappe import _
from frappe.utils.password import get_decrypted_password
from psycopg2 import sql

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.source import duck
from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import ENTITIES, connect

SETTINGS = "Zendesk Migration Settings"
POSTGRES, ZENDESK = "PostgreSQL export", "Zendesk account"

# config.toml section -> {its key: the Settings field}. The migration reads these as it reads config.toml.
CONFIG = {
    "postgres": {
        "host": "host",
        "port": "port",
        "database": "database",
        "schema": "schema",
        "username": "username",
        "password": "password",
    },
    "zendesk": {"url": "zendesk_url", "email": "zendesk_email", "token": "zendesk_token"},
}
SECRETS = ("password", "zendesk_token")
EDITABLE = [field for fields in CONFIG.values() for field in fields.values()] + [
    "source",
    "pull_metric_events",
    "pull_email_notifications",
    "on_collision",
    "unknown_assignee",
    "duplicate_name_suffix",
    "attachment_file_url",
    "rules_active",
    "sub_intents",
]

LABELS = {
    "tickets": "Tickets",
    "comments": "Ticket comments",
    "users": "Users",
    "groups": "Groups",
    "group_memberships": "Group memberships",
    "ticket_fields": "Ticket fields",
    "tags": "Tags",
    "views": "Views",
    "trigger_categories": "Trigger categories",
    "triggers": "Triggers",
    "automations": "Automations",
    "macros": "Macros",
    "brands": "Brands",
    "metrics": "Ticket metric events",
    "scores": "Satisfaction scores",
    "notifications": "Email notifications",
}
RULE_ENTITIES = ("trigger_categories", "triggers", "automations", "macros")


class ConnectorError(frappe.ValidationError):
    pass


def settings():
    return frappe.get_single(SETTINGS)


def config() -> dict:
    """The config sections the Settings fill in (utils.read_config lays them over config.toml's). With the
    Zendesk account as the source, the export is the pulled data ([staging]); with a PostgreSQL export,
    nothing until a host is saved."""
    values = frappe.db.get_singles_dict(SETTINGS, cast=True)
    pulled = values.get("source") == ZENDESK
    if not (pulled or values.get("host")):
        return {}
    for field in SECRETS:
        values[field] = get_decrypted_password(SETTINGS, SETTINGS, field, raise_exception=False)
    out = {
        section: {key: values[field] for key, field in fields.items() if values.get(field) not in (None, "")}
        for section, fields in CONFIG.items()
    }
    if pulled:
        return {"zendesk": out["zendesk"], "staging": {"file": values.get("staging_file") or ""}}
    return {**out, "env": {"db_type": "postgres"}}


def zendesk_account() -> dict:
    """The Zendesk account's URL, admin email and API token, as the migration reads them."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import read_config

    return (read_config() or {}).get("zendesk") or {}


def read() -> dict:
    """The settings in effect: the connection as the migration reads it (these Settings over config.toml),
    and the run options. Secrets never leave the server; `<secret>_set` says whether one is there."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import read_config

    effective = read_config() or {}
    doc = settings()
    out = {field: doc.get(field) for field in EDITABLE}
    for section, fields in CONFIG.items():
        for key, field in fields.items():
            out[field] = (effective.get(section) or {}).get(key, out[field])
    for field in SECRETS:
        out[f"{field}_set"] = bool(out.pop(field))
    out["staging_file"] = doc.staging_file
    return out


def save(values: dict) -> dict:
    """Save the editable settings. An empty secret keeps the stored one."""
    doc = settings()
    for field in EDITABLE:
        if field in values and not (field in SECRETS and not values[field]):
            doc.set(field, values[field])
    doc.save()
    return read()


def require_unlocked():
    if settings().mapping_locked:
        raise ConnectorError(_("Unlock the mapping to change it."))


# ---------------------------------------------------------------------------
# The connection
# ---------------------------------------------------------------------------


def test_connection() -> dict:
    """Connect to the export as it is (no mapping) and say what it is; with the Zendesk account as the
    source, sign in to it and count what a pull would read."""
    if settings().source == ZENDESK:
        return test_zendesk()
    try:
        conn = connect(adapted=False)
    except Exception as e:
        return {"ok": False, "error": str(e).strip()}
    try:
        with conn.cursor() as cur:
            if duck.is_duck(cur):
                cur.execute("SELECT version()")
                server, schema, readonly = f"DuckDB {cur.fetchone()[0]}", os.path.basename(conn.path), "on"
            else:
                cur.execute(
                    "SELECT current_setting('server_version'), current_schema(), current_setting('transaction_read_only')"
                )
                version, schema, readonly = cur.fetchone()
                server = f"PostgreSQL {version.split()[0]}"
    finally:
        conn.close()
    return {
        "ok": True,
        "server": server,
        "schema": schema,
        "readonly": readonly == "on",
        "tables": len(source_tables()),
    }


def test_zendesk() -> dict:
    from frappe_zendesk_helpdesk_migrator.connector.pull import client
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.zendesk_api import ZendeskError

    try:
        api = client()
        # Read here, not with api.count(), which takes a refused sign-in for "no count".
        tickets = api.get("tickets/count.json")["count"]["value"]
    except (ZendeskError, KeyError, TypeError) as e:
        return {"ok": False, "error": str(e).strip()}
    return {"ok": True, "server": api.base, "tickets": tickets, "users": api.count("users")}


def source_tables() -> list[str]:
    """The tables and views in the export's schema."""
    conn = connect(adapted=False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() ORDER BY 1"
            )
            return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Tables: which table holds each kind of Zendesk data
# ---------------------------------------------------------------------------


def entities() -> list[str]:
    """The kinds of Zendesk data this site takes: the rules' only with helpdesk_extended."""
    return [e for e in ENTITIES if targets.extended() or e not in RULE_ENTITIES]


def table_status(entity: str, table: str, present: set) -> str:
    if table and table in present:
        return "Detected" if table == ENTITIES[entity].table else "Selected"
    return "Not found" if (table or ENTITIES[entity].needed) else "Not mapped"


def set_tables(chosen: dict) -> list[dict]:
    """Save *chosen* (entity -> table, "" for none) with each table's row count and status."""
    require_unlocked()
    present = set(source_tables())
    doc = settings()
    doc.tables = []
    conn = connect(adapted=False)
    try:
        with conn.cursor() as cur:
            for entity in entities():
                table = chosen.get(entity) or ""
                rows = None
                if table in present:
                    cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
                    rows = cur.fetchone()[0]
                doc.append(
                    "tables",
                    {
                        "entity": entity,
                        "source_table": table,
                        "row_count": rows,
                        "status": table_status(entity, table, present),
                    },
                )
    finally:
        conn.close()
    doc.save()
    return tables()


def detect_tables() -> list[dict]:
    """Each kind of data in the table chosen for it, or else the one under the standard name, while the
    export has that table; otherwise none."""
    present = set(source_tables())
    chosen = {row.entity: row.source_table for row in settings().tables}
    candidates = {e: (chosen.get(e), ENTITIES[e].table) for e in entities()}
    return set_tables({e: next((t for t in tables if t in present), "") for e, tables in candidates.items()})


def tables() -> list[dict]:
    return [
        {
            "entity": row.entity,
            "label": LABELS[row.entity],
            "table": row.source_table or "",
            "standard": ENTITIES[row.entity].table,
            "rows": row.row_count,
            "status": row.status,
            "needed": ENTITIES[row.entity].needed,
            "rules": row.entity in RULE_ENTITIES,
        }
        for row in settings().tables
    ]


def mapped_tables() -> dict:
    """entity -> the export's table ("" for none), as saved."""
    return {row.entity: row.source_table or "" for row in settings().tables}
