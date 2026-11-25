"""The mapping holds every decision about the export's columns, fields and values, with one record per section.

Sections come from the export. Each row is suggested by one rule, which picks a column, field or record of the
same name, or the built-in value the migration would use anyway. A row the user changes is theirs and survives a
refresh. A required row with nothing to map to is Unresolved, and the mapping cannot be locked until no such row
is left.
"""

import json
import re

import frappe
from frappe import _
from psycopg2 import sql

from zendesk_to_frappe_helpdesk.connector import jobs
from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.zendesk_migration import custom_fields, targets
from zendesk_to_frappe_helpdesk.zendesk_migration.discover import Discovery
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import (
    ZENDESK_STATUS_CATEGORY,
    Profile,
    defaults,
    merge,
    profile_from_data,
    use_profile,
)
from zendesk_to_frappe_helpdesk.zendesk_migration.source.adapter import ENTITIES, connect, table_columns
from zendesk_to_frappe_helpdesk.zendesk_migration.user.constant import (
    AGENT,
    AGENT_MANAGER,
    CUSTOMER,
    NOT_MIGRATED,
)
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import clip, ticket_type_title

MAPPING = "Zendesk Migration Mapping"

# Section -> (label, kind, Helpdesk target) for the sections that are not an entity's columns.
FIXED_SECTIONS = {
    "custom_fields": ("Ticket custom fields", "Fields", "HD Ticket"),
    "view_columns": ("View columns", "Fields", "HD View"),
    "user_fields": ("User custom fields", "Fields", "HD Customer or Contact"),
    "placeholders": ("Placeholders", "Placeholders", "Rule templates"),
    "role": ("Role", "Values", "User"),
    "status": ("Status", "Values", "HD Ticket Status"),
    "priority": ("Priority", "Values", "HD Ticket Priority"),
    "zendesk_type": ("Zendesk ticket type", "Values", "HD Ticket Type"),
    "ticket_type": ("Ticket type", "Values", "HD Ticket Type"),
}
RULE_SECTIONS = ("placeholders",)
# A field row's value is "ticket_type", an existing field, NEW followed by a doctype, or SKIP. An existing field is
# "<fieldname>" on HD Ticket, or "<doctype>.<fieldname>" for a user field. NEW followed by a doctype creates a new
# field on that doctype. An empty value means the row is not decided yet.
NEW, SKIP = "new:", "skip"
USER_FIELD_DOCTYPES = ("HD Customer", "Contact")
# Labels for the choices whose name alone does not say what they do.
ROLE_CHOICES = {
    CUSTOMER: "Customer: portal access to their own tickets",
    AGENT: "Agent: works tickets in the desk",
    AGENT_MANAGER: "Agent Manager: an agent who can also manage Helpdesk",
    NOT_MIGRATED: "Not migrated: left out, listed in the plan",
}
CHOICE_LABELS = {**ROLE_CHOICES, SKIP: "No ticket type"}
# Field types that can hold a drop-down's values.
TEXT_FIELDS = ("Data", "Select", "Link", "Small Text")


def status_of(value: str, required: bool, mine: bool) -> str:
    if not value:
        return "Unresolved" if required else "Skipped"
    return "Mapped" if mine else "Auto"


def sections() -> dict:
    """Section -> (label, kind, target) for this site, in the order the page lists them."""
    columns = {entity: (conf.LABELS[entity], "Columns", ENTITIES[entity].table) for entity in conf.entities()}
    fixed = {
        section: spec for section, spec in FIXED_SECTIONS.items() if targets.extended() or section not in RULE_SECTIONS
    }
    return {**columns, **fixed}


# ---------------------------------------------------------------------------
# Suggestions, from the export
# ---------------------------------------------------------------------------


def draft_profile() -> Profile:
    """The default profile with the saved tables, columns and roles, which reading the export needs before a plan."""
    roles = {row.source: row.value for row in section_rows().get("role", []) if row.value}
    return profile_from_data(
        {"name": frappe.local.site, "source": source_mapping(), "values": {"role": roles}}, "the connector"
    )


# Tables read only to suggest the mapping, never by a migration step. They are left out of the profile when the
# export has no such table.
MAPPING_ONLY = {"user_field_definitions"}


def source_mapping() -> dict:
    saved = conf.mapped_tables()
    if conf.settings().source == conf.ZENDESK:
        # A pull writes every kind of data to its standard table, so the data reads from there even when the mapping
        # was decided from the fields pull alone, before those tables existed. A stream that was not pulled reads as
        # empty, as any missing table does.
        tables = {entity: ENTITIES[entity].table for entity in saved}
    else:
        tables = {entity: table for entity, table in saved.items() if table or entity not in MAPPING_ONLY}
    rows = section_rows()
    columns = {
        entity: {row.source: row.value or None for row in rows.get(entity, []) if row.value != row.source}
        for entity in tables
    }
    return {
        "tables": {entity: table for entity, table in tables.items() if table != ENTITIES[entity].table},
        "columns": {entity: renamed for entity, renamed in columns.items() if renamed},
    }


def refresh() -> list[dict]:
    """Suggest every section again from the export. Rows the user mapped keep their value."""
    conf.require_unlocked()
    tables = conf.mapped_tables()
    raw = connect(adapted=False)
    try:
        with raw.cursor() as cur:
            columns = {
                entity: table_columns(cur, tables[entity]) if tables.get(entity) else [] for entity in conf.entities()
            }
    finally:
        raw.close()
    # Columns come first. A column the user mapped stays only while its table still has it.
    for entity, present in columns.items():
        save_suggestions(entity, column_rows(entity, present), choices=present)
    # The other sections read the export through its mapped tables and columns.
    use_profile(draft_profile())
    conn = connect()
    try:
        discovery = Discovery(conn)
        inventory = {
            "ticket_fields": discovery.ticket_fields(),
            "users": discovery.users(),
            "rules": discovery.rules(),
        }
        inventory["tickets"] = discovery.tickets()
        inventory["priorities"] = dict(
            discovery.rows("SELECT coalesce(priority, ''), count(*) FROM {tickets} GROUP BY 1")
        )
        inventory["types"] = dict(discovery.rows("SELECT coalesce(type, ''), count(*) FROM {tickets} GROUP BY 1"))
        inventory["field_usage"] = discovery.field_usage(inventory["ticket_fields"])
    finally:
        conn.close()
    inventory["has_data"] = bool(inventory["tickets"].get("total"))
    if conf.settings().source == conf.ZENDESK:
        add_zendesk_values(inventory)
    for section, rows in field_sections(inventory).items():
        save_suggestions(section, rows)
    save_suggestions("ticket_type", ticket_type_rows(inventory))
    return summary()


# The values every Zendesk account has, whatever its tickets and users use.
ZENDESK_PRIORITIES = ("low", "normal", "high", "urgent")
ZENDESK_TYPES = ("question", "incident", "problem", "task")
ZENDESK_ROLES = ("end-user", "agent", "admin")


def add_zendesk_values(inventory: dict) -> None:
    """Add a Zendesk account's own statuses, priorities, types and roles to *inventory*.

    The mapping can then offer them before the account's tickets and users are pulled. Values the data uses keep
    their counts.
    """
    for key, values in (
        ("statuses", ZENDESK_STATUS_CATEGORY),
        ("priorities", ZENDESK_PRIORITIES),
        ("types", ZENDESK_TYPES),
    ):
        target = inventory["tickets"]["statuses"] if key == "statuses" else inventory[key]
        for value in values:
            target.setdefault(value, 0)
    for role in ZENDESK_ROLES:
        inventory["users"]["roles"].setdefault(role, 0)


def column_rows(entity: str, present: list[str]) -> list[dict]:
    """A row per field the migration reads, set to the column of the same name when *present* has one.

    An entity with no table has nothing to map, and the migration reads that kind of data as empty.
    """
    if not present:
        return []
    spec = ENTITIES[entity]
    return [
        {
            "source": field,
            "info": field_type,
            "required": field in spec.required,
            "value": field if field in present else "",
        }
        for field, field_type in spec.fields.items()
    ]


def existing_fields(doctype: str, zendesk_type: str | None = None) -> dict[str, str]:
    """The site's custom fields on *doctype* that fit a value of *zendesk_type*, as fieldname -> label.

    Only the site's own custom fields qualify. A Zendesk field never goes into a field of Helpdesk or
    frappe_helpdesk_essentials.
    """
    fits = custom_fields.compatible(zendesk_type)
    return {
        field.fieldname: f"{field.label or field.fieldname} ({field.fieldname}, {field.fieldtype})"
        for field in frappe.get_meta(doctype).fields
        if field.get("is_custom_field")
        and field.fieldtype in fits
        and not field.fieldname.startswith(targets.FIELD_PREFIX)
    }


def same_field(title: str, fields: dict) -> str:
    """The field named like *title*, or the zendesk_ field a run created for it, else ""."""
    name = frappe.scrub(title or "")
    return next((fieldname for fieldname in (name, f"zendesk_{name}") if fieldname in fields), "")


def row_choices(section: str, row) -> list[dict] | None:
    """What a field row can map to, when that depends on the row.

    The choices are the fields of a fitting type, a new field, or not migrated. Other sections get None.
    """
    if section == "custom_fields":
        zendesk_type = (row.info or "").split(",")[0]
        existing = existing_fields("HD Ticket", zendesk_type)
        ticket_type = [{"name": "ticket_type", "label": _("Ticket type")}] if zendesk_type == "tagger" else []
        fields = [{"name": fieldname, "label": label} for fieldname, label in existing.items()]
        new = [{"name": f"{NEW}HD Ticket", "label": _("Create a new field on {0}").format("HD Ticket")}]
    elif section == "user_fields":
        ticket_type = []
        fields = [
            {"name": f"{doctype}.{fieldname}", "label": f"{doctype}: {label}"}
            for doctype in USER_FIELD_DOCTYPES
            for fieldname, label in existing_fields(doctype).items()
        ]
        new = [
            {"name": f"{NEW}{doctype}", "label": _("Create a new field on {0}").format(doctype)}
            for doctype in USER_FIELD_DOCTYPES
        ]
    else:
        return None
    return [*ticket_type, *fields, *new, {"name": SKIP, "label": _("Not migrated: listed in the plan")}]


def same_name(label: str, choices) -> str:
    """The choice that equals *label* once scrubbed into a fieldname, else ""."""
    wanted = frappe.scrub(label or "")
    return wanted if wanted in choices else ""


def field_sections(inventory: dict) -> dict:
    fields = {field["id"]: field for field in inventory["ticket_fields"]}
    ticket_choices = set(target_choices("view_columns"))
    priorities = set(target_choices("priority"))
    types = set(target_choices("zendesk_type"))
    usage = inventory.get("field_usage") or {}
    definitions = inventory["users"].get("user_field_definitions") or {}
    out = {
        # Every custom field the account defines. A field that tickets use must be decided. It goes to an existing
        # field of a fitting type or to a new field, or it is not migrated. Only a field with the same name and a
        # fitting type is suggested.
        "custom_fields": [
            {
                "source": field["id"],
                "label": field["title"],
                "info": field["type"] if field["active"] else f"{field['type']}, inactive",
                "count": (usage.get(field["id"]) or {}).get("tickets", 0),
                # Before the data is pulled, no ticket uses a field yet, so every active field is decided up front.
                "required": bool((usage.get(field["id"]) or {}).get("tickets"))
                or (not inventory.get("has_data", True) and field["active"]),
                "sample": ", ".join(str(field["labels"].get(option) or option) for option in field["options"][:3]),
                "value": same_field(field["title"], existing_fields("HD Ticket", field["type"])),
            }
            for field in inventory["ticket_fields"]
            if custom_fields.is_custom(field)
        ],
        "view_columns": [
            {
                "source": field_id,
                "label": fields[field_id]["title"],
                "info": fields[field_id]["type"],
                "count": views,
                "value": same_name(fields[field_id]["title"], ticket_choices),
            }
            for field_id, views in sorted(inventory["rules"]["view_columns"].items())
            if field_id in fields
        ],
        # The account's user field definitions and the keys that users hold. Before the data is pulled, every
        # active definition is decided up front.
        "user_fields": [
            {
                "source": key,
                "label": (definitions.get(key) or {}).get("title") or "",
                "info": (definitions.get(key) or {}).get("type") or "",
                "count": users,
                "required": users > 0
                or (not inventory.get("has_data", True) and (definitions.get(key) or {}).get("active", False)),
                "value": next(
                    (
                        f"{doctype}.{fieldname}"
                        for doctype in USER_FIELD_DOCTYPES
                        if (fieldname := same_field(key, existing_fields(doctype)))
                    ),
                    "",
                ),
            }
            for key, users in sorted({**dict.fromkeys(definitions, 0), **inventory["users"]["user_fields"]}.items())
        ],
        # Zendesk's own roles have defaults. Any other role waits for a choice and is never Agent by default.
        "role": [
            {"source": role, "count": users, "required": True, "value": defaults().role_map.get(role, "")}
            for role, users in sorted(inventory["users"]["roles"].items(), key=lambda item: -item[1])
            if role
        ],
        "status": status_rows(inventory),
        # Zendesk's own ticket type gives the ticket type when no category field does. Zendesk's four types have
        # defaults. Any other value waits for a choice, and "No ticket type" is one of the choices.
        "zendesk_type": [
            {
                "source": value,
                "count": tickets,
                "required": True,
                "value": defaults().type_map.get(value) or (value if value in types else ""),
            }
            for value, tickets in sorted(inventory["types"].items(), key=lambda item: -item[1])
            if value
        ],
        "priority": [
            {
                "source": value,
                "count": tickets,
                "required": True,
                "value": defaults().priority_map.get(value) or (value if value in priorities else ""),
            }
            for value, tickets in sorted(inventory["priorities"].items())
            if value
        ],
    }
    if targets.extended():
        from zendesk_to_frappe_helpdesk.zendesk_migration.rule_translation import PLACEHOLDERS

        used = {
            **inventory["rules"]["placeholders"].get("automations", {}),
            **inventory["rules"]["placeholders"].get("triggers", {}),
        }
        out["placeholders"] = [
            {"source": placeholder, "count": uses, "value": ""}
            for placeholder, uses in sorted(used.items())
            if placeholder not in PLACEHOLDERS
        ]
    return out


def status_rows(inventory: dict) -> list[dict]:
    """Every status the tickets use, and the account's custom statuses by their category.

    Zendesk's own statuses get their Helpdesk status. Any other value waits for a choice.
    """
    used, choices = inventory["tickets"]["statuses"], set(target_choices("status"))
    rows = [
        {
            "source": value,
            "count": tickets,
            "required": True,
            "value": defaults().status_map[value][0]
            if value in ZENDESK_STATUS_CATEGORY
            else value
            if value in choices
            else "",
        }
        for value, tickets in sorted(used.items(), key=lambda item: -item[1])
        if value
    ]
    custom = inventory["tickets"]["custom_status_ids"]
    for field in inventory["ticket_fields"]:
        for status in field["custom_statuses"]:
            standard = defaults().status_map.get(status["category"])
            rows.append(
                {
                    "source": status["id"],
                    "label": status["label"],
                    "info": status["category"],
                    "count": custom.get(status["id"], 0),
                    "required": True,
                    "value": standard[0] if standard else "",
                }
            )
    return rows


def ticket_type_rows(inventory: dict | None = None) -> list[dict]:
    """The values of the drop-down mapped to the ticket type, each set to its option's label as a ticket type."""
    field = next((row.source for row in section_rows().get("custom_fields", []) if row.value == "ticket_type"), None)
    if not field:
        return []
    if inventory is None:
        use_profile(draft_profile())
        conn = connect()
        try:
            discovery = Discovery(conn)
            ticket_fields = discovery.ticket_fields()
            inventory = {"ticket_fields": ticket_fields, "field_usage": discovery.field_usage(ticket_fields)}
        finally:
            conn.close()
    definition = next(
        (candidate for candidate in inventory["ticket_fields"] if candidate["id"] == field),
        {"options": [], "labels": {}},
    )
    used = ((inventory.get("field_usage") or {}).get(field) or {}).get("values", {})
    values = dict.fromkeys([*definition["options"], *sorted(used)])
    labels = definition["labels"]
    return [
        {"source": value, "count": used.get(value, 0), "value": labels.get(value) or ticket_type_title(value)}
        for value in values
    ]


def save_suggestions(section: str, rows: list[dict], choices: list | None = None) -> None:
    """Save *rows* as the section's suggestions.

    A row the user mapped keeps their value while that value is empty or, when *choices* is given, one of them.
    """
    label, kind, target = sections()[section]
    doc = frappe.get_doc(MAPPING, section) if frappe.db.exists(MAPPING, section) else frappe.new_doc(MAPPING)
    mine = {
        saved.source: saved.value
        for saved in doc.get("rows") or []
        if saved.status == "Mapped" and (choices is None or not saved.value or saved.value in choices)
    }
    doc.update({"section": section, "label": label, "kind": kind, "target": target, "source": section})
    doc.rows = []
    for row in rows:
        value = mine.get(row["source"], row.get("value") or "")
        doc.append(
            "rows",
            {
                **row,
                **{key: clip(row[key]) for key in ("label", "info", "sample") if row.get(key)},
                "value": value,
                "status": status_of(value, row.get("required", False), row["source"] in mine),
            },
        )
    doc.save()


def add_values(found: dict[str, dict[str, int]]) -> int:
    """Add rows for values tickets use that a value section does not list yet, each waiting for a decision.

    *found* is section ("status", "priority" or "zendesk_type") -> value -> tickets. A pull and migrate run calls
    this for the values it parks tickets on, so a person who pauses the run and unlocks the mapping sees them.
    Rows already there keep their value. Returns how many rows were added."""
    added = 0
    for section, values in found.items():
        if not values or not frappe.db.exists(MAPPING, section):
            continue
        doc = frappe.get_doc(MAPPING, section)
        present = {row.source for row in doc.rows}
        new = {value: count for value, count in values.items() if value and value not in present}
        for value, count in sorted(new.items()):
            doc.append("rows", {"source": value, "count": count, "required": 1, "value": "", "status": "Unresolved"})
        if new:
            doc.save(ignore_permissions=True)
            added += len(new)
    return added


# ---------------------------------------------------------------------------
# Reading and editing
# ---------------------------------------------------------------------------


def section_rows() -> dict:
    """Section -> its saved rows."""
    return {
        doc.section: doc.rows
        for doc in (frappe.get_doc(MAPPING, name) for name in frappe.get_all(MAPPING, pluck="name"))
    }


def summary() -> list[dict]:
    """Each section with its row counts by status, in the page's order."""
    rows = section_rows()
    out = []
    for section, (label, kind, target) in sections().items():
        counts = {}
        for row in rows.get(section, []):
            counts[row.status] = counts.get(row.status, 0) + 1
        out.append({"section": section, "label": label, "kind": kind, "target": target, "counts": counts})
    return out


def target_choices(section: str) -> list:
    """What a row of *section* can map to."""
    if section == "view_columns":
        meta = frappe.get_meta("HD Ticket")
        return [
            "ticket_type",
            *sorted(
                field.fieldname
                for field in meta.fields
                if field.fieldtype in TEXT_FIELDS and field.fieldname != "ticket_type"
            ),
        ]
    if section == "role":
        return list(ROLE_CHOICES)
    if section == "status":
        return sorted(
            {
                *frappe.get_all("HD Ticket Status", pluck="name"),
                *(status for status, _category in defaults().status_map.values()),
            }
        )
    if section == "priority":
        return sorted(frappe.get_all("HD Ticket Priority", pluck="name"))
    if section == "zendesk_type":
        return [*sorted({*frappe.get_all("HD Ticket Type", pluck="name"), *defaults().type_map.values()}), SKIP]
    if section == "ticket_type":
        return sorted(frappe.get_all("HD Ticket Type", pluck="name"))
    if section == "placeholders":
        from zendesk_to_frappe_helpdesk.zendesk_migration.rule_translation import PLACEHOLDERS

        return sorted(set(PLACEHOLDERS.values()))
    return []


def column_choices(entity: str) -> list[dict]:
    """The columns of *entity*'s table in the export, each with a sample value from its first rows."""
    table = conf.mapped_tables().get(entity)
    if not table:
        return []
    conn = connect(adapted=False)
    try:
        with conn.cursor() as cur:
            columns = table_columns(cur, table)
            cur.execute(
                sql.SQL("SELECT row_to_json(t) FROM (SELECT * FROM {} LIMIT 20) t").format(sql.Identifier(table))
            )
            samples = {}
            for (row,) in cur.fetchall():
                for column, value in row.items():
                    if value not in (None, "", [], {}) and column not in samples:
                        samples[column] = value if isinstance(value, str) else json.dumps(value)
    finally:
        conn.close()
    return [{"name": column, "sample": str(samples.get(column, ""))[:80]} for column in columns]


def section(name: str) -> dict:
    label, kind, target = sections()[name]
    doc = frappe.get_doc(MAPPING, name) if frappe.db.exists(MAPPING, name) else None
    return {
        "section": name,
        "label": label,
        "kind": kind,
        "target": target,
        "table": conf.mapped_tables().get(name, ""),
        "rows": [
            {
                **{
                    key: row.get(key)
                    for key in ("source", "label", "info", "sample", "count", "required", "value", "status")
                },
                "choices": row_choices(name, row),
            }
            for row in (doc.rows if doc else [])
        ],
        "choices": column_choices(name)
        if kind == "Columns"
        else [{"name": choice, "label": CHOICE_LABELS.get(choice)} for choice in target_choices(name)],
    }


def save_section(name: str, values: dict) -> dict:
    """Set rows of section *name* from *values* (source -> value, "" for none). A changed row becomes the user's."""
    conf.require_unlocked()
    doc = frappe.get_doc(MAPPING, name)
    for row in doc.rows:
        if row.source in values and (values[row.source] or "") != (row.value or ""):
            # A field target becomes a column the run writes, so it must be one the page offered.
            choices = row_choices(name, row)
            if values[row.source] and choices is not None and values[row.source] not in {c["name"] for c in choices}:
                raise conf.ConnectorError(
                    _("{0} cannot map to {1}.").format(row.label or row.source, values[row.source])
                )
            row.value = values[row.source] or ""
            row.status = status_of(row.value, row.required, True)
    if name == "custom_fields" and sum(row.value == "ticket_type" for row in doc.rows) > 1:
        raise conf.ConnectorError(_("Only one drop-down field can become the ticket type."))
    doc.save()
    if name == "custom_fields":
        save_suggestions("ticket_type", ticket_type_rows())
    return section(name)


# ---------------------------------------------------------------------------
# Lock
# ---------------------------------------------------------------------------


def blockers() -> list[str]:
    """Why the mapping cannot be locked yet: missing tables, unresolved rows and sections not suggested yet."""
    out = [_("{0}: no table").format(table["label"]) for table in conf.tables() if table["status"] == "Not found"]
    rows = section_rows()
    for name, (label, _kind, _target) in sections().items():
        if name not in rows and name != "ticket_type":
            out.append(_("{0}: not suggested yet").format(label))
        unresolved = sum(row.status == "Unresolved" for row in rows.get(name, []))
        if unresolved:
            out.append(_("{0}: {1} unresolved").format(label, unresolved))
    return out


def lock() -> None:
    problems = blockers()
    if problems:
        raise conf.ConnectorError(_("The mapping cannot be locked yet: {0}").format("; ".join(problems)))
    doc = conf.settings()
    doc.update({"mapping_locked": 1, "mapping_locked_by": frappe.session.user, "mapping_locked_on": frappe.utils.now()})
    doc.save()


def drop_plans() -> None:
    """Delete the plans that have not run. They describe a mapping or a site that is about to change."""
    for name in frappe.get_all(jobs.RUN, {"status": ["in", ["Planned", "Approved"]]}, pluck="name"):
        frappe.delete_doc(jobs.RUN, name, force=True)


def unlock() -> None:
    """Unlock the mapping and drop the plans made from it that have not run.

    A running pull and migrate run keeps the mapping locked. Paused, it may be unlocked to add value maps for
    parked tickets; the run takes the new mapping only if nothing already mapped changed."""
    if frappe.db.exists(jobs.RUN, {"run_type": "Pull and migrate", "status": ["in", ["Queued", "Running"]]}):
        raise conf.ConnectorError(_("Pause the pull and migrate run first, to add value maps."))
    drop_plans()
    doc = conf.settings()
    doc.update({"mapping_locked": 0, "mapping_locked_by": None, "mapping_locked_on": None})
    doc.save()


# ---------------------------------------------------------------------------
# The profile the migration reads
# ---------------------------------------------------------------------------


def build_profile() -> Profile:
    """The settings and the mapping as a profile, laid over what the export itself says.

    The export supplies its hosts, its custom status categories, the AI intents and the attachment file names to
    repair.
    """
    from zendesk_to_frappe_helpdesk.zendesk_migration.discover import discover
    from zendesk_to_frappe_helpdesk.zendesk_migration.init_profile import build_suggestions, site_schema

    doc = conf.settings()
    rows = section_rows()

    def mapped(name: str) -> dict:
        return {row.source: row.value for row in rows.get(name, []) if row.value}

    use_profile(draft_profile())
    fields = field_targets(rows)
    decided = {
        "name": frappe.local.site,
        "source": source_mapping(),
        "ticket_fields": {"category": fields["category"], "fields": fields["HD Ticket"]},
        "create_fields": fields["create"],
        "views": {"custom_columns": mapped("view_columns")},
        "rules": {"requester_fields": fields["HD Customer"], "placeholders": mapped("placeholders")},
        "customers": {"fields": fields["HD Customer"], "duplicate_name_suffix": doc.duplicate_name_suffix or ""},
        "contacts": {"fields": fields["Contact"]},
        "values": {
            "role": mapped("role"),
            "status": mapped("status"),
            "priority": mapped("priority"),
            "ticket_type": mapped("ticket_type"),
            "type": {
                zendesk_type: None if value == SKIP else value for zendesk_type, value in mapped("zendesk_type").items()
            },
        },
        "ai": {"sub_intents": sub_intents(doc.sub_intents)},
        "attachments": {"file_url": doc.attachment_file_url or None},
        "users": {"unknown_assignee": doc.unknown_assignee or "unassigned"},
        "tickets": {"on_collision": doc.on_collision or "stop"},
    }
    use_profile(profile_from_data({"name": frappe.local.site, "source": decided["source"]}, "the connector"))
    found = build_suggestions(discover(), site_schema(), frappe.local.site).profile
    derived = {
        "zendesk": {"hosts": (found.get("zendesk") or {}).get("hosts", [])},
        "statuses": {"custom": (found.get("statuses") or {}).get("custom", {})},
        "ai": {"intents": (found.get("ai") or {}).get("intents", [])},
        "attachments": {"file_names": (found.get("attachments") or {}).get("file_names", {})},
    }
    return profile_from_data(merge(derived, decided), "the connector")


def field_targets(rows: dict) -> dict:
    """Where each ticket and user field goes, in the shape the profile uses.

    The result holds the category field, field -> fieldname for each doctype, and the fields to create. A created
    field is named zendesk_<title>, so its name stays the same from one run to the next.
    """
    out = {"category": None, "HD Ticket": {}, "HD Customer": {}, "Contact": {}, "create": []}
    conn = connect()
    try:
        with conn.cursor() as cur:
            labels = {field_id: definition["labels"] for field_id, definition in custom_fields.definitions(cur).items()}
            portal = custom_fields.portal_field_ids(cur)
    finally:
        conn.close()
    taken = set()

    def create(doctype: str, title: str, source: str, fieldtype: str, options: str | None = None, **extra) -> str:
        name = "zendesk_" + re.sub(r"[^a-z0-9_]", "", frappe.scrub(title or ""))[:50].strip("_")
        if name == "zendesk_" or (doctype, name) in taken:
            name = re.sub(r"[^a-z0-9_]", "", f"zendesk_{frappe.scrub(title or '')}_{source}")[:60]
        taken.add((doctype, name))
        out["create"].append(
            {"doctype": doctype, "fieldname": name, "label": title, "fieldtype": fieldtype, "options": options, **extra}
        )
        return name

    for row in rows.get("custom_fields", []):
        value, zendesk_type = row.value or "", (row.info or "").split(",")[0]
        if value == "ticket_type":
            out["category"] = row.source
        elif value.startswith(NEW):
            fieldtype = custom_fields.created_fieldtype(zendesk_type)
            # A blank first option, so a ticket raised in Helpdesk starts with no value rather than the first label.
            options = (
                "\n".join(["", *(label for label in labels.get(row.source, {}).values() if label)])
                if fieldtype == "Select"
                else None
            )
            out["HD Ticket"][row.source] = create(
                "HD Ticket", row.label, row.source, fieldtype, options, customer_visible=row.source in portal
            )
        elif value and value != SKIP:
            out["HD Ticket"][row.source] = value
    for row in rows.get("user_fields", []):
        value = row.value or ""
        if value.startswith(NEW):
            doctype = value.removeprefix(NEW)
            out[doctype][row.source] = create(
                doctype, frappe.unscrub(row.source), row.source, custom_fields.DEFAULT_FIELDTYPE
            )
        elif value and value != SKIP:
            doctype, fieldname = value.split(".", 1)
            out[doctype][row.source] = fieldname
    return out


def sub_intents(text: str | None) -> dict:
    """Parse "key: title" lines into a key -> title mapping."""
    pairs = (line.split(":", 1) for line in (text or "").splitlines() if ":" in line)
    return {key.strip(): title.strip() for key, title in pairs if key.strip()}
