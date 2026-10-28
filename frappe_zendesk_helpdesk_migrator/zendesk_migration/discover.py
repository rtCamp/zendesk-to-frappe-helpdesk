"""Inventory of a Zendesk export in Postgres: what it holds, counted with SQL aggregates.

`discover` reads row counts, how tickets spread over statuses and channels, which custom fields and
triage values tickets use, the account's ticket fields, custom statuses and brands, attachments whose
file name lost its extension, and what the business rules refer to. `init` builds a client profile
from it. Every ticket-sized table is read by a single aggregate query, so a 1.5 million-ticket export
takes one pass per table.
"""

import json
import re
import time
from collections import Counter
from datetime import date, datetime

import frappe

from frappe_zendesk_helpdesk_migrator.zendesk_migration.source import duck
from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import STANDARD_TABLES
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import get_logger, read_config

DROPDOWN_TYPES = ("tagger", "multiselect")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
# A file name ends in an extension: a dot and 1 to 5 letters or digits.
EXTENSION_RE = r"\.[A-Za-z0-9]{1,5}$"


def connect_source():
    """A read-only connection to the export, under the active profile's source mapping."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import connect

    config = read_config() or {}
    if (config.get("env") or {}).get("db_type", "postgres") != "postgres":
        raise ValueError('discover reads a Postgres export: set db_type = "postgres" under [env] in config.toml')
    return connect()


class Discovery:
    def __init__(self, conn, tables: dict | None = None):
        self.conn = conn
        self.tables = {**STANDARD_TABLES, **(tables or {})}
        self.present = self._present_tables()
        self.timings: dict[str, float] = {}

    # Helpers -----------------------------------------------------------------

    def _present_tables(self) -> set[str]:
        """Return the entities whose table this session can read, as a table or a view from source/adapter.py."""
        with self.conn.cursor() as cur:
            if duck.is_duck(cur):
                names = duck.visible_tables(cur, list(self.tables.values()))
            else:
                cur.execute(
                    "SELECT name FROM unnest(%s) AS name WHERE to_regclass(quote_ident(name)) IS NOT NULL",
                    [list(self.tables.values())],
                )
                names = {row[0] for row in cur.fetchall()}
        return {key for key, table in self.tables.items() if table in names}

    def rows(self, query: str, params=None) -> list[tuple]:
        """Run *query* with {table} names filled in from the table map."""
        from psycopg2 import sql

        composed = sql.SQL(query).format(**{key: sql.Identifier(table) for key, table in self.tables.items()})
        with self.conn.cursor() as cur:
            cur.execute(composed, params)
            return cur.fetchall()

    def timed(self, name, fn):
        started = time.monotonic()
        try:
            return fn()
        finally:
            self.timings[name] = round(time.monotonic() - started, 3)

    # Sections ----------------------------------------------------------------

    def table_counts(self) -> dict:
        out = {}
        for key in self.tables:
            if key not in self.present:
                out[key] = None
                continue
            out[key] = self.rows(f"SELECT count(*) FROM {{{key}}}")[0][0]
        return out

    def tickets(self) -> dict:
        rows = self.rows(
            """SELECT GROUPING(status, custom_status_id, via->>'channel'), status, custom_status_id,
                via->>'channel', count(*), min(id), max(id), min(created_at), max(created_at)
            FROM {tickets}
            GROUP BY GROUPING SETS ((status), (custom_status_id), (via->>'channel'), ())"""
        )
        out = {"statuses": {}, "custom_status_ids": {}, "channels": {}}
        # GROUPING() sets a bit for each column the row's grouping set leaves out. 3 is status only,
        # 5 is custom_status_id only, 6 is channel only, and 7 is the total.
        sections = {3: ("statuses", 1), 5: ("custom_status_ids", 2), 6: ("channels", 3)}
        for row in rows:
            grouping, count = row[0], row[4]
            if grouping == 7:
                out.update(total=count, id_range=[row[5], row[6]], created_range=[row[7], row[8]])
            else:
                section, column = sections[grouping]
                out[section][str(row[column]) if row[column] is not None else ""] = count
        return out

    def ticket_fields(self) -> list[dict]:
        rows = self.rows(
            """SELECT id, type, key, title, active, custom_field_options, custom_statuses
            FROM {ticket_fields} ORDER BY position NULLS LAST, id"""
        )
        return [
            {
                "id": str(field_id),
                "type": field_type,
                "key": key,
                "title": title,
                "active": bool(active),
                "options": [option.get("value") for option in options or [] if option.get("value") is not None],
                "labels": {
                    option.get("value"): option.get("name")
                    for option in options or []
                    if option.get("value") is not None
                },
                "custom_statuses": [
                    {
                        "id": str(status.get("id")),
                        "category": status.get("status_category"),
                        "label": status.get("agent_label"),
                        "active": status.get("active", True),
                    }
                    for status in custom_statuses or []
                ],
            }
            for field_id, field_type, key, title, active, options, custom_statuses in rows
        ]

    def field_usage(self, fields: list[dict]) -> dict:
        """Count, per custom field, the tickets that set it, and per drop-down value, the tickets that use it."""
        dropdowns = [ticket_field["id"] for ticket_field in fields if ticket_field["type"] in DROPDOWN_TYPES]
        rows = self.rows(
            """SELECT f.value->>'id', CASE WHEN f.value->>'id' = ANY(%s) THEN f.value->>'value' END, count(*)
            FROM {tickets}, jsonb_array_elements(coalesce(custom_fields, '[]'::jsonb)) AS f(value)
            WHERE f.value->>'value' IS NOT NULL AND f.value->>'value' <> ''
            GROUP BY 1, 2""",
            (dropdowns,),
        )
        out: dict[str, dict] = {}
        for field_id, value, count in rows:
            entry = out.setdefault(field_id, {"tickets": 0, "values": {}})
            entry["tickets"] += count
            if value is not None:
                entry["values"][value] = count
        return out

    def users(self) -> dict:
        roles = dict(self.rows("SELECT coalesce(role, ''), count(DISTINCT id) FROM {users} GROUP BY 1"))
        fields = dict(
            self.rows(
                """SELECT k.key, count(*) FROM {users}, jsonb_object_keys(
                    CASE WHEN jsonb_typeof(user_fields) = 'object' THEN user_fields ELSE '{{}}'::jsonb END) AS k(key)
                GROUP BY k.key"""
            )
        )
        definitions = (
            {
                key: {"title": title, "type": kind, "active": active is not False}
                for key, title, kind, active in self.rows(
                    "SELECT key, title, type, active FROM {user_field_definitions} WHERE key IS NOT NULL ORDER BY position, id"
                )
            }
            if "user_field_definitions" in self.present
            else {}
        )
        return {"roles": roles, "user_fields": fields, "user_field_definitions": definitions}

    def attachments(self) -> dict:
        """Count attachments by content type, and list those whose file name has no extension."""
        rows = self.rows(
            """SELECT a.value->>'content_type', count(*), sum(coalesce((a.value->>'size')::bigint, 0)),
                array_agg(json_build_array(a.value->>'id', a.value->>'file_name')) FILTER (
                    WHERE coalesce(a.value->>'file_name', '') !~ %s)
            FROM {comments}, jsonb_array_elements(attachments) AS a(value)
            WHERE jsonb_typeof(attachments) = 'array' AND attachments <> '[]'::jsonb
            GROUP BY 1""",
            (EXTENSION_RE,),
        )
        content_types, missing_extension, total, size = {}, [], 0, 0
        for content_type, count, type_size, without_extension in rows:
            content_types[content_type or ""] = count
            total += count
            size += type_size or 0
            for attachment_id, file_name in without_extension or []:
                missing_extension.append({"id": attachment_id, "file_name": file_name, "content_type": content_type})
        missing_extension.sort(key=lambda attachment: int(attachment["id"]))
        return {
            "total": total,
            "bytes": int(size),
            "content_types": content_types,
            "without_extension": missing_extension,
        }

    def brands(self) -> list[dict]:
        if "brands" not in self.present:
            return []
        rows = self.rows(
            """SELECT id, name, subdomain, host_mapping, active, "default", is_deleted
            FROM {brands} ORDER BY "default" DESC NULLS LAST, id"""
        )
        return [
            {
                "id": str(brand_id),
                "name": name,
                "subdomain": subdomain,
                "host_mapping": host_mapping,
                "active": bool(active),
                "default": bool(default),
                "deleted": bool(deleted),
            }
            for brand_id, name, subdomain, host_mapping, active, default, deleted in rows
        ]

    def rules(self) -> dict:
        """Count what triggers, automations, macros and views refer to.

        That is condition fields, requester fields, placeholders, custom status ids and view columns."""
        condition_fields = Counter()
        placeholders = {"triggers": Counter(), "automations": Counter(), "macros": Counter()}
        status_ids, view_columns = Counter(), Counter()

        def parsed(value):
            # A client's export may keep the rules' JSON as text, as the rule steps also allow.
            return json.loads(value) if isinstance(value, str) else value

        def conditions_of(value):
            value = parsed(value) or {}
            return [*(value.get("all") or []), *(value.get("any") or [])]

        for key in ("triggers", "automations", "views"):
            if key not in self.present:
                continue
            for (conditions,) in self.rows(f"SELECT conditions FROM {{{key}}}"):
                for condition in conditions_of(conditions):
                    condition_fields[condition.get("field")] += 1
                    if condition.get("field") == "custom_status_id":
                        status_ids[str(condition.get("value"))] += 1
        for key in ("triggers", "automations", "macros"):
            if key not in self.present:
                continue
            for (actions,) in self.rows(f"SELECT actions FROM {{{key}}}"):
                for action in parsed(actions) or []:
                    if action.get("field") == "custom_status_id":
                        status_ids[str(action.get("value"))] += 1
                    if (action.get("field") or "").startswith("requester.custom_fields."):
                        condition_fields[action["field"]] += 1
                    found = PLACEHOLDER_RE.findall(json.dumps(action.get("value")))
                    placeholders[key].update(placeholder for placeholder in found if placeholder.strip())
        if "views" in self.present:
            for (execution,) in self.rows("SELECT execution FROM {views}"):
                for column in (parsed(execution) or {}).get("columns") or []:
                    view_columns[str(column.get("id"))] += 1
        return {
            "condition_fields": dict(condition_fields),
            "placeholders": {key: dict(counter) for key, counter in placeholders.items()},
            "custom_status_ids": dict(status_ids),
            "view_columns": dict(view_columns),
        }

    # All ---------------------------------------------------------------------

    def run(self) -> dict:
        missing = [key for key in ("tickets", "users", "comments", "ticket_fields") if key not in self.present]
        if missing:
            raise ValueError(f"The export has no {', '.join(self.tables[k] for k in missing)} table")
        inventory = {"tables": self.timed("tables", self.table_counts)}
        inventory["tickets"] = self.timed("tickets", self.tickets)
        inventory["ticket_fields"] = self.timed("ticket_fields", self.ticket_fields)
        inventory["field_usage"] = self.timed("field_usage", lambda: self.field_usage(inventory["ticket_fields"]))
        inventory["users"] = self.timed("users", self.users)
        inventory["attachments"] = self.timed("attachments", self.attachments)
        inventory["brands"] = self.timed("brands", self.brands)
        inventory["rules"] = self.timed("rules", self.rules)
        inventory["seconds"] = dict(self.timings)
        return inventory


def _json_default(value):
    if isinstance(value, datetime | date):
        return value.isoformat()
    return str(value)


def discover(tables: dict | None = None) -> dict:
    conn = connect_source()
    try:
        return Discovery(conn, tables).run()
    finally:
        conn.close()


def write_inventory(inventory: dict, path: str | None = None) -> str:
    path = path or frappe.get_site_path("zendesk_inventory.json")
    with open(path, "w") as f:  # nosemgrep
        json.dump(inventory, f, indent=1, default=_json_default)
        f.write("\n")
    return path


def summary(inventory: dict) -> str:
    tickets, attachments = inventory["tickets"], inventory["attachments"]
    lines = [
        "Tables: " + ", ".join(f"{table} {count}" for table, count in inventory["tables"].items() if count is not None),
        "Missing tables: "
        + (", ".join(table for table, count in inventory["tables"].items() if count is None) or "none"),
        f"Tickets: {tickets.get('total', 0)}, ids {tickets.get('id_range')}; statuses {tickets['statuses']}",
        f"Channels: {tickets['channels']}",
        f"Users: {inventory['users']['roles']}; user fields {sorted(inventory['users']['user_fields'])}",
        f"Attachments: {attachments['total']} ({attachments['bytes'] / 1e9:.2f} GB), "
        f"{len(attachments['without_extension'])} without a file extension",
        "Brands: "
        + (", ".join(brand["subdomain"] or brand["name"] for brand in inventory["brands"]) or "none in the export"),
        "Seconds: " + ", ".join(f"{section} {seconds}" for section, seconds in inventory["seconds"].items()),
    ]
    get_logger().info("Inventory:\n  " + "\n  ".join(lines))
    return "\n".join(lines)
