"""The mapping: every decision about the export's columns, fields and values, one record per section.

Sections come from the export. Each row is suggested by one rule: a column, field or record of the
same name, or the built-in value the migration would use anyway; a row the user changes is theirs and
survives a refresh. A required row with nothing to map to is Unresolved, and the mapping cannot be
locked until none is left.
"""

import json
import re

import frappe
from frappe import _
from psycopg2 import sql

from frappe_zendesk_helpdesk_migrator.connector import settings as conf
from frappe_zendesk_helpdesk_migrator.zendesk_migration import custom_fields
from frappe_zendesk_helpdesk_migrator.zendesk_migration.discover import Discovery
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import (
    ZENDESK_STATUS_CATEGORY,
    Profile,
    defaults,
    merge,
    profile_from_data,
    use_profile,
)
from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import ENTITIES, connect, table_columns
from frappe_zendesk_helpdesk_migrator.zendesk_migration.user.constant import (
    AGENT,
    AGENT_MANAGER,
    CUSTOMER,
    NOT_MIGRATED,
)
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import ticket_type_title

MAPPING = "Zendesk Migration Mapping"

# section -> (label, kind, the Helpdesk side) for the sections that are not an entity's columns.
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
# A field row's value: "ticket_type", an existing field ("<fieldname>" on HD Ticket, "<doctype>.<fieldname>"
# for a user field), NEW + a doctype to create one there, or SKIP. Empty is not decided yet.
NEW, SKIP = "new:", "skip"
USER_FIELD_DOCTYPES = ("HD Customer", "Contact")
# Choices whose name alone does not say what they do.
ROLE_CHOICES = {
    CUSTOMER: "Customer: portal access to their own tickets",
    AGENT: "Agent: works tickets in the desk",
    AGENT_MANAGER: "Agent Manager: an agent who can also manage Helpdesk",
    NOT_MIGRATED: "Not migrated: left out, listed in the plan",
}
CHOICE_LABELS = {**ROLE_CHOICES, SKIP: "No ticket type"}
# Fields of these types can take a drop-down's values.
TEXT_FIELDS = ("Data", "Select", "Link", "Small Text")


def status_of(value: str, required: bool, mine: bool) -> str:
    if not value:
        return "Unresolved" if required else "Skipped"
    return "Mapped" if mine else "Auto"


def sections() -> dict:
    """section -> (label, kind, target) for this site, in the order the page lists them."""
    columns = {e: (conf.LABELS[e], "Columns", ENTITIES[e].table) for e in conf.entities()}
    fixed = {s: v for s, v in FIXED_SECTIONS.items() if conf.targets.extended() or s not in RULE_SECTIONS}
    return {**columns, **fixed}


# ---------------------------------------------------------------------------
# Suggestions, from the export
# ---------------------------------------------------------------------------


def draft_profile() -> Profile:
    """The defaults with the saved tables and columns: what reading the export needs before a plan."""
    roles = {r.source: r.value for r in section_rows().get("role", []) if r.value}
    return profile_from_data(
        {"name": frappe.local.site, "source": source_mapping(), "values": {"role": roles}}, "the connector"
    )


def source_mapping() -> dict:
    tables = conf.mapped_tables()
    rows = section_rows()
    columns = {
        entity: {r.source: r.value or None for r in rows.get(entity, []) if r.value != r.source} for entity in tables
    }
    return {
        "tables": {e: t for e, t in tables.items() if t != ENTITIES[e].table},
        "columns": {e: c for e, c in columns.items() if c},
    }


def refresh() -> dict:
    """Suggest every section again from the export; rows the user mapped keep their value."""
    conf.require_unlocked()
    tables = conf.mapped_tables()
    raw = connect(adapted=False)
    try:
        with raw.cursor() as cur:
            columns = {e: table_columns(cur, tables[e]) if tables.get(e) else [] for e in conf.entities()}
    finally:
        raw.close()
    # Columns first: a column mapped before stays only while its table has it.
    for entity, present in columns.items():
        save_suggestions(entity, column_rows(entity, present), choices=present)
    # The other sections read the export through its mapped tables and columns.
    use_profile(draft_profile())
    conn = connect()
    try:
        discovery = Discovery(conn)
        inv = {"ticket_fields": discovery.ticket_fields(), "users": discovery.users(), "rules": discovery.rules()}
        inv["tickets"] = discovery.tickets()
        inv["priorities"] = dict(discovery.rows("SELECT coalesce(priority, ''), count(*) FROM {tickets} GROUP BY 1"))
        inv["types"] = dict(discovery.rows("SELECT coalesce(type, ''), count(*) FROM {tickets} GROUP BY 1"))
        inv["field_usage"] = discovery.field_usage(inv["ticket_fields"])
    finally:
        conn.close()
    for section, rows in field_sections(inv).items():
        if section in sections():
            save_suggestions(section, rows)
    suggested_values = ticket_type_rows(inv)
    save_suggestions("ticket_type", suggested_values)
    return summary()


def column_rows(entity: str, present: list[str]) -> list[dict]:
    """A row per field the migration reads, on the column of the same name when the table (with the columns
    *present*) has one. No table, nothing to map: the kind of data reads as empty."""
    if not present:
        return []
    spec = ENTITIES[entity]
    return [
        {"source": f, "info": t, "required": f in spec.required, "value": f if f in present else ""}
        for f, t in spec.fields.items()
    ]


def existing_fields(doctype: str, zendesk_type: str | None = None) -> dict[str, str]:
    """The site's custom fields on *doctype* a value of *zendesk_type* fits: fieldname -> its label. Only
    a client's custom fields: a Zendesk field never goes into one of Helpdesk's or helpdesk_extended's own."""
    fits = custom_fields.compatible(zendesk_type)
    return {
        f.fieldname: f"{f.label or f.fieldname} ({f.fieldname}, {f.fieldtype})"
        for f in frappe.get_meta(doctype).fields
        if f.get("is_custom_field") and f.fieldtype in fits and not f.fieldname.startswith(conf.targets.FIELD_PREFIX)
    }


def same_field(title: str, fields: dict) -> str:
    """The field named like *title*, or the one an earlier run created for it, else ""."""
    name = frappe.scrub(title or "")
    return next((f for f in (name, f"zendesk_{name}") if f in fields), "")


def row_choices(section: str, row) -> list[dict] | None:
    """What a field row can map to, when it depends on the row: fields of a fitting type, a new field, or
    not migrated."""
    if section == "custom_fields":
        existing = existing_fields("HD Ticket", (row.info or "").split(",")[0])
        ticket_type = [{"name": "ticket_type", "label": "Ticket type"}] if row.info.startswith("tagger") else []
        targets = [{"name": f, "label": label} for f, label in existing.items()]
        new = [{"name": f"{NEW}HD Ticket", "label": "Create a new field on HD Ticket"}]
    elif section == "user_fields":
        ticket_type = []
        targets = [
            {"name": f"{dt}.{f}", "label": f"{dt}: {label}"}
            for dt in USER_FIELD_DOCTYPES
            for f, label in existing_fields(dt).items()
        ]
        new = [{"name": f"{NEW}{dt}", "label": f"Create a new field on {dt}"} for dt in USER_FIELD_DOCTYPES]
    else:
        return None
    return [*ticket_type, *targets, *new, {"name": SKIP, "label": "Not migrated: listed in the plan"}]


def same_name(label: str, choices) -> str:
    """The one choice named like *label* (a fieldname or its words), else ""."""
    wanted = frappe.scrub(label or "")
    return wanted if wanted in choices else ""


def field_sections(inv: dict) -> dict:
    fields = {f["id"]: f for f in inv["ticket_fields"]}
    ticket_choices = set(target_choices("view_columns"))
    priorities = set(target_choices("priority"))
    types = set(target_choices("zendesk_type"))
    usage = inv.get("field_usage") or {}
    out = {
        # Every field a client defined. One that tickets use must be decided: an existing field of a fitting
        # type, a new field, or not migrated. Only a field of the same name and a fitting type is suggested.
        "custom_fields": [
            {
                "source": f["id"],
                "label": f["title"],
                "info": f["type"] if f["active"] else f"{f['type']}, inactive",
                "count": (usage.get(f["id"]) or {}).get("tickets", 0),
                "required": bool((usage.get(f["id"]) or {}).get("tickets")),
                "sample": ", ".join(str(f["labels"].get(o) or o) for o in f["options"][:3]),
                "value": same_field(f["title"], existing_fields("HD Ticket", f["type"])),
            }
            for f in inv["ticket_fields"]
            if custom_fields.is_custom(f)
        ],
        "view_columns": [
            {
                "source": fid,
                "label": fields[fid]["title"],
                "info": fields[fid]["type"],
                "count": views,
                "value": same_name(fields[fid]["title"], ticket_choices),
            }
            for fid, views in sorted(inv["rules"]["view_columns"].items())
            if fid in fields
        ],
        "user_fields": [
            {
                "source": key,
                "count": users,
                "required": users > 0,
                "value": next(
                    (f"{dt}.{f}" for dt in USER_FIELD_DOCTYPES if (f := same_field(key, existing_fields(dt)))), ""
                ),
            }
            for key, users in sorted(inv["users"]["user_fields"].items())
        ],
        # Zendesk's own roles are known; any other waits for a choice (never Agent by default).
        "role": [
            {"source": r, "count": n, "required": True, "value": defaults().role_map.get(r, "")}
            for r, n in sorted(inv["users"]["roles"].items(), key=lambda kv: -kv[1])
            if r
        ],
        "status": status_rows(inv),
        # Zendesk's own type, the ticket type when no category field gives one: its four are known, any
        # other value waits for a choice ("No ticket type" is one).
        "zendesk_type": [
            {
                "source": t,
                "count": n,
                "required": True,
                "value": defaults().type_map.get(t) or (t if t in types else ""),
            }
            for t, n in sorted(inv["types"].items(), key=lambda kv: -kv[1])
            if t
        ],
        "priority": [
            {
                "source": p,
                "count": n,
                "required": True,
                "value": defaults().priority_map.get(p) or (p if p in priorities else ""),
            }
            for p, n in sorted(inv["priorities"].items())
            if p
        ],
    }
    if conf.targets.extended():
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.rule_translation import PLACEHOLDERS

        used = {
            **inv["rules"]["placeholders"].get("automations", {}),
            **inv["rules"]["placeholders"].get("triggers", {}),
        }
        out["placeholders"] = [
            {"source": p, "count": n, "value": ""} for p, n in sorted(used.items()) if p not in PLACEHOLDERS
        ]
    return out


def status_rows(inv: dict) -> list[dict]:
    """Every status the tickets use (Zendesk's own get their Helpdesk status; any other value waits for
    one), and the account's custom statuses by their category."""
    used, choices = inv["tickets"]["statuses"], set(target_choices("status"))
    rows = [
        {
            "source": s,
            "count": n,
            "required": True,
            "value": defaults().status_map[s][0] if s in ZENDESK_STATUS_CATEGORY else s if s in choices else "",
        }
        for s, n in sorted(used.items(), key=lambda kv: -kv[1])
        if s
    ]
    custom = inv["tickets"]["custom_status_ids"]
    for f in inv["ticket_fields"]:
        for status in f["custom_statuses"]:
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


def ticket_type_rows(inv: dict | None = None) -> list[dict]:
    """The values of the drop-down mapped to the ticket type, each to its option's label as a ticket type."""
    field = next((r.source for r in section_rows().get("custom_fields", []) if r.value == "ticket_type"), None)
    if not field:
        return []
    if inv is None:
        use_profile(draft_profile())
        conn = connect()
        try:
            discovery = Discovery(conn)
            ticket_fields = discovery.ticket_fields()
            inv = {"ticket_fields": ticket_fields, "field_usage": discovery.field_usage(ticket_fields)}
        finally:
            conn.close()
    definition = next((f for f in inv["ticket_fields"] if f["id"] == field), {"options": [], "labels": {}})
    used = ((inv.get("field_usage") or {}).get(field) or {}).get("values", {})
    values = dict.fromkeys([*definition["options"], *sorted(used)])
    labels = definition["labels"]
    return [{"source": v, "count": used.get(v, 0), "value": labels.get(v) or ticket_type_title(v)} for v in values]


def save_suggestions(section: str, rows: list[dict], choices: list | None = None) -> None:
    """Save *rows* as the section's suggestions; a row the user mapped keeps their value, while it is one
    of *choices* (when given)."""
    label, kind, target = sections()[section]
    doc = frappe.get_doc(MAPPING, section) if frappe.db.exists(MAPPING, section) else frappe.new_doc(MAPPING)
    mine = {
        r.source: r.value
        for r in doc.get("rows") or []
        if r.status == "Mapped" and (choices is None or not r.value or r.value in choices)
    }
    doc.update({"section": section, "label": label, "kind": kind, "target": target, "source": section})
    doc.rows = []
    for row in rows:
        value = mine.get(row["source"], row.get("value") or "")
        doc.append(
            "rows",
            {
                **row,
                "value": value,
                "status": status_of(value, row.get("required", False), row["source"] in mine),
            },
        )
    doc.save()


# ---------------------------------------------------------------------------
# Reading and editing
# ---------------------------------------------------------------------------


def section_rows() -> dict:
    """section -> its rows, as saved."""
    return {
        doc.section: doc.rows for doc in (frappe.get_doc(MAPPING, n) for n in frappe.get_all(MAPPING, pluck="name"))
    }


def summary() -> list[dict]:
    """Each section with its row counts by status, in the page's order."""
    rows = section_rows()
    out = []
    for section, (label, kind, target) in sections().items():
        counts = {}
        for r in rows.get(section, []):
            counts[r.status] = counts.get(r.status, 0) + 1
        out.append({"section": section, "label": label, "kind": kind, "target": target, "counts": counts})
    return out


def target_choices(section: str) -> list:
    """What a row of *section* can map to."""
    if section == "view_columns":
        meta = frappe.get_meta("HD Ticket")
        return [
            "ticket_type",
            *sorted(f.fieldname for f in meta.fields if f.fieldtype in TEXT_FIELDS and f.fieldname != "ticket_type"),
        ]
    if section == "role":
        return list(ROLE_CHOICES)
    if section == "status":
        return sorted(
            {*frappe.get_all("HD Ticket Status", pluck="name"), *(n for n, _c in defaults().status_map.values())}
        )
    if section == "priority":
        return sorted(frappe.get_all("HD Ticket Priority", pluck="name"))
    if section == "zendesk_type":
        return [*sorted({*frappe.get_all("HD Ticket Type", pluck="name"), *defaults().type_map.values()}), SKIP]
    if section == "ticket_type":
        return sorted(frappe.get_all("HD Ticket Type", pluck="name"))
    if section == "placeholders":
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.rule_translation import PLACEHOLDERS

        return sorted(set(PLACEHOLDERS.values()))
    return []


def column_choices(entity: str) -> list[dict]:
    """The export's columns of *entity*'s table, each with a value from its first rows."""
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
    return [{"name": c, "sample": str(samples.get(c, ""))[:80]} for c in columns]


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
                **{k: r.get(k) for k in ("source", "label", "info", "sample", "count", "required", "value", "status")},
                "choices": row_choices(name, r),
            }
            for r in (doc.rows if doc else [])
        ],
        "choices": column_choices(name)
        if kind == "Columns"
        else [{"name": c, "label": CHOICE_LABELS.get(c)} for c in target_choices(name)],
    }


def save_section(name: str, values: dict) -> dict:
    """Set rows of *name* (source -> value, "" for none). A changed row becomes the user's."""
    conf.require_unlocked()
    doc = frappe.get_doc(MAPPING, name)
    for row in doc.rows:
        if row.source in values and (values[row.source] or "") != (row.value or ""):
            row.value = values[row.source] or ""
            row.status = status_of(row.value, row.required, True)
    if name == "custom_fields" and sum(r.value == "ticket_type" for r in doc.rows) > 1:
        raise conf.ConnectorError(_("Only one drop-down field can become the ticket type."))
    doc.save()
    if name == "custom_fields":
        save_suggestions("ticket_type", ticket_type_rows())
    return section(name)


# ---------------------------------------------------------------------------
# Lock
# ---------------------------------------------------------------------------


def blockers() -> list[str]:
    """Why the mapping cannot be locked: missing tables, unresolved rows, sections not suggested yet."""
    out = [f"{t['label']}: no table" for t in conf.tables() if t["status"] == "Not found"]
    rows = section_rows()
    for name, (label, _kind, _target) in sections().items():
        if name not in rows and name != "ticket_type":
            out.append(f"{label}: not suggested yet")
        unresolved = sum(r.status == "Unresolved" for r in rows.get(name, []))
        if unresolved:
            out.append(f"{label}: {unresolved} unresolved")
    return out


def lock() -> None:
    problems = blockers()
    if problems:
        raise conf.ConnectorError(_("The mapping cannot be locked yet: {0}").format("; ".join(problems)))
    doc = conf.settings()
    doc.update({"mapping_locked": 1, "mapping_locked_by": frappe.session.user, "mapping_locked_on": frappe.utils.now()})
    doc.save()


def drop_plans() -> None:
    """Delete the plans that have not run: they describe a mapping or a site that is about to change."""
    for name in frappe.get_all("Zendesk Migration Run", {"status": ["in", ["Planned", "Approved"]]}, pluck="name"):
        frappe.delete_doc("Zendesk Migration Run", name, force=True)


def unlock() -> None:
    """Unlock, and drop plans made from the locked mapping that have not run."""
    drop_plans()
    doc = conf.settings()
    doc.update({"mapping_locked": 0, "mapping_locked_by": None, "mapping_locked_on": None})
    doc.save()


# ---------------------------------------------------------------------------
# The profile the migration reads
# ---------------------------------------------------------------------------


def build_profile() -> Profile:
    """Settings and mapping as a profile, over what the export itself says (its hosts, custom status
    categories, AI intents, and attachment file names to repair)."""
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.discover import discover
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.init_profile import build_suggestions, site_schema

    doc = conf.settings()
    rows = section_rows()

    def mapped(name: str) -> dict:
        return {r.source: r.value for r in rows.get(name, []) if r.value}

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
            "type": {t: None if v == SKIP else v for t, v in mapped("zendesk_type").items()},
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
    """Where each ticket and user field goes, as the profile has it: the category field, field -> fieldname per
    doctype, and the fields to create (named zendesk_<title>, stable from one run to the next)."""
    out = {"category": None, "HD Ticket": {}, "HD Customer": {}, "Contact": {}, "create": []}
    conn = connect()
    try:
        with conn.cursor() as cur:
            labels = {fid: f["labels"] for fid, f in custom_fields.definitions(cur).items()}
    finally:
        conn.close()
    taken = set()

    def create(doctype: str, title: str, source: str, fieldtype: str, options: str | None = None) -> str:
        name = "zendesk_" + re.sub(r"[^a-z0-9_]", "", frappe.scrub(title or ""))[:50].strip("_")
        if name == "zendesk_" or (doctype, name) in taken:
            name = re.sub(r"[^a-z0-9_]", "", f"zendesk_{frappe.scrub(title or '')}_{source}")[:60]
        taken.add((doctype, name))
        out["create"].append(
            {"doctype": doctype, "fieldname": name, "label": title, "fieldtype": fieldtype, "options": options}
        )
        return name

    for row in rows.get("custom_fields", []):
        value, ztype = row.value or "", (row.info or "").split(",")[0]
        if value == "ticket_type":
            out["category"] = row.source
        elif value.startswith(NEW):
            fieldtype = custom_fields.created_fieldtype(ztype)
            options = "\n".join(v for v in labels.get(row.source, {}).values() if v) if fieldtype == "Select" else None
            out["HD Ticket"][row.source] = create("HD Ticket", row.label, row.source, fieldtype, options)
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
            doctype, _, fieldname = value.partition(".")
            out[doctype][row.source] = fieldname
    return out


def sub_intents(text: str | None) -> dict:
    """ "key: title" lines as a mapping."""
    pairs = (line.split(":", 1) for line in (text or "").splitlines() if ":" in line)
    return {key.strip(): title.strip() for key, title in pairs if key.strip()}
