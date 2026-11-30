"""Zendesk Migration Settings hold the source, its connection, the Zendesk API, the run options and the tables.

The source is a PostgreSQL export, or the Zendesk account that a pull reads.
"""

import os
import re

import frappe
from frappe import _
from frappe.utils.password import get_decrypted_password
from psycopg2 import sql

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.source import duck, streams
from zendesk_to_frappe_helpdesk.zendesk_migration.source.adapter import ENTITIES, connect

SETTINGS = "Zendesk Migration Settings"
POSTGRES, ZENDESK = "PostgreSQL export", "Zendesk account"

# config.toml section -> {key in that section: Settings field}. The migration reads these as it reads config.toml.
CONFIG = {
    "postgres": {
        "host": "host",
        "port": "port",
        "database": "database",
        "schema": "schema",
        "username": "username",
        "password": "password",
    },
    "zendesk": {"url": "zendesk_url", "email": "zendesk_email", "token": "zendesk_token", "auth": "zendesk_auth"},
}
SECRETS = ("password", "zendesk_token", "zendesk_oauth_client_secret")
# A change to any of these makes a stored Zendesk sign-in belong to another account or OAuth client.
SIGN_IN = ("zendesk_url", "zendesk_auth", "zendesk_oauth_client_id", "zendesk_oauth_client_secret")
EDITABLE = [field for fields in CONFIG.values() for field in fields.values()] + [
    "zendesk_oauth_client_id",
    "zendesk_oauth_client_secret",
    "source",
    "pull_metric_events",
    "pull_email_notifications",
    "migration_mode",
    "batch_size",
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
    "user_field_definitions": "User field definitions",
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
# Tickets per batch of a pull and migrate run: the default and the range a person may set.
DEFAULT_BATCH, MIN_BATCH, MAX_BATCH = 1000, 25, 2000


class ConnectorError(frappe.ValidationError):
    pass


def settings():
    return frappe.get_single(SETTINGS)


def config() -> dict:
    """The config sections that the Settings fill in. utils.read_config lays them over config.toml's sections.

    With the Zendesk account as the source, the export is the pulled data ([staging]). With a PostgreSQL export,
    the result is empty until a host is saved.
    """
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
    return out


def zendesk_account() -> dict:
    """The Zendesk account's URL, admin email and API token, as the migration reads them."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.utils import read_config

    return (read_config() or {}).get("zendesk") or {}


def read() -> dict:
    """The settings in effect: the connection as the migration reads it, and the run options.

    The connection is these Settings laid over config.toml. Secrets never leave the server, and `<secret>_set`
    says whether one is stored.
    """
    from zendesk_to_frappe_helpdesk.zendesk_migration.utils import read_config

    effective = read_config() or {}
    doc = settings()
    out = {field: doc.get(field) for field in EDITABLE}
    for section, fields in CONFIG.items():
        for key, field in fields.items():
            out[field] = (effective.get(section) or {}).get(key, out[field])
    for field in SECRETS:
        out[f"{field}_set"] = bool(out.pop(field))
    out["staging_file"] = doc.staging_file
    from zendesk_to_frappe_helpdesk.connector import oauth

    out["zendesk_oauth"] = oauth.status()
    out["batch_limits"] = {"default": DEFAULT_BATCH, "min": MIN_BATCH, "max": MAX_BATCH}
    return out


def save(values: dict) -> dict:
    """Save the editable settings. An empty secret keeps the stored one."""
    doc = settings()
    # A run in progress, paused too, reads the source and mode it started with, and the page follows it by them.
    switched = [
        field for field in ("source", "migration_mode") if field in values and values[field] != getattr(doc, field)
    ]
    if switched:
        from zendesk_to_frappe_helpdesk.connector import jobs

        if jobs.busy():
            raise ConnectorError(_("A run or a reset is in progress: finish it before changing the source or mode."))
    before = {field: getattr(doc, field, None) for field in SIGN_IN}
    for field in EDITABLE:
        if field in values and not (field in SECRETS and not values[field]):
            doc.set(field, values[field])
    if any(getattr(doc, field, None) != before[field] for field in SIGN_IN):
        from zendesk_to_frappe_helpdesk.connector import oauth

        oauth.forget()
    # The schema goes into the connection's options, where a space would add options of its own.
    if doc.schema and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", doc.schema):
        raise ConnectorError(_("The schema must be a plain name: letters, digits and underscores."))
    if doc.batch_size and not (str(doc.batch_size).isdigit() and MIN_BATCH <= int(doc.batch_size) <= MAX_BATCH):
        raise ConnectorError(_("Tickets per batch must be between {0} and {1}.").format(MIN_BATCH, MAX_BATCH))
    doc.save()
    return read()


def require_unlocked():
    if settings().mapping_locked:
        raise ConnectorError(_("Unlock the mapping to change it."))


# ---------------------------------------------------------------------------
# The connection
# ---------------------------------------------------------------------------


def test_connection() -> dict:
    """Connect to the export as it is, without the mapping, and describe it.

    With the Zendesk account as the source, sign in to the account and count what a pull would read instead.
    """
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


TEST_TIMEOUT = 15  # Seconds the connection test waits for Zendesk.


def test_zendesk() -> dict:
    from zendesk_to_frappe_helpdesk.connector.pull import client
    from zendesk_to_frappe_helpdesk.zendesk_migration.source.zendesk_api import ZendeskError

    try:
        # One short try: the page waits on this answer, and a pull keeps its own retries.
        api = client(retries=0, timeout=TEST_TIMEOUT)
        # Read the count directly, because api.count() treats a refused sign-in as "no count".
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
            return [row[0] for row in cur.fetchall()]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Tables: which table holds each kind of Zendesk data
# ---------------------------------------------------------------------------


def entities() -> list[str]:
    """The kinds of Zendesk data this site takes. The rule entities need frappe_helpdesk_essentials."""
    return [entity for entity in ENTITIES if targets.extended() or entity not in RULE_ENTITIES]


def table_status(entity: str, table: str, present: set) -> str:
    if table and table in present:
        return "Detected" if table == ENTITIES[entity].table else "Selected"
    if settings().source == ZENDESK and entity not in streams.FIELDS:
        return "To be pulled"  # The data pull brings this table once the mapping is locked.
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
                row_count = None
                if table in present:
                    cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table)))
                    row_count = cur.fetchone()[0]
                doc.append(
                    "tables",
                    {
                        "entity": entity,
                        "source_table": table,
                        "row_count": row_count,
                        "status": table_status(entity, table, present),
                    },
                )
    finally:
        conn.close()
    doc.save()
    return tables()


def detect_tables() -> list[dict]:
    """Set each kind of data to the table chosen for it, else to the table with the standard name.

    A table counts only while the export has it. A kind of data with neither table gets none.
    """
    present = set(source_tables())
    chosen = {row.entity: row.source_table for row in settings().tables}
    candidates = {entity: (chosen.get(entity), ENTITIES[entity].table) for entity in entities()}
    return set_tables(
        {entity: next((table for table in options if table in present), "") for entity, options in candidates.items()}
    )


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
        }
        for row in settings().tables
    ]


def mapped_tables() -> dict:
    """Entity -> the export's table ("" for none), as saved."""
    return {row.entity: row.source_table or "" for row in settings().tables}
