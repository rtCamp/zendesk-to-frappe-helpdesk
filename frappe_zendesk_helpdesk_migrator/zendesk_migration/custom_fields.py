"""Ticket and user custom fields: the Helpdesk field each goes to, how a value is written there, and the
fields a migration creates.

A ticket field goes to an HD Ticket field (profile ticket_fields.fields, or ticket_fields.category for the
ticket type), a user field to an HD Customer or Contact field (customers.fields, contacts.fields). The
profile's create_fields are the fields the run creates before it writes. A field mapped to nothing is not
migrated, and the plan lists it with the tickets or users that have a value.
"""

import json

import frappe
from psycopg2 import sql

# Zendesk's own ticket fields: the migration reads them from the tickets' own columns.
SYSTEM_TYPES = ("subject", "description", "status", "custom_status", "tickettype", "priority", "group", "assignee")

# Zendesk ticket field type -> the fieldtype of a field created for it. User fields have no type in an
# export, so theirs are Small Text, as are text, textarea, multi-select, regexp and lookup fields.
CREATED_FIELDTYPES = {"integer": "Int", "decimal": "Float", "date": "Date", "checkbox": "Check", "tagger": "Select"}
DEFAULT_FIELDTYPE = "Small Text"

# Zendesk ticket field type -> the fieldtypes of an existing field its values fit.
TEXT = ("Data", "Small Text", "Text", "Long Text")
LONG_TEXT = ("Small Text", "Text", "Long Text")
COMPATIBLE = {
    "integer": ("Int", "Float", *TEXT),
    "decimal": ("Float", "Currency", *TEXT),
    "date": ("Date", *TEXT),
    "checkbox": ("Check",),
    "tagger": ("Select", *TEXT),
    "textarea": LONG_TEXT,
    "multiselect": LONG_TEXT,
}


def is_custom(field: dict) -> bool:
    """A ticket field a client defined (a field with a key is one the migration handles itself)."""
    return field.get("type") not in SYSTEM_TYPES and not field.get("key")


def compatible(zendesk_type: str | None) -> tuple:
    return COMPATIBLE.get(zendesk_type, TEXT)


def created_fieldtype(zendesk_type: str | None) -> str:
    return CREATED_FIELDTYPES.get(zendesk_type, DEFAULT_FIELDTYPE)


def definition(ftype: str | None, options, key: str | None = None) -> dict:
    """What writing a field's values needs: its type, key, and each drop-down option's label by value."""
    labels = {o.get("value"): o.get("name") for o in options or [] if isinstance(o, dict) and o.get("value")}
    return {"type": ftype, "key": key, "labels": labels}


def definitions(cursor, table: str = "zendesk_ticket_fields") -> dict[str, dict]:
    """Ticket field id -> definition(), for every field in the export."""
    cursor.execute(sql.SQL("SELECT id, type, key, custom_field_options FROM {}").format(sql.Identifier(table)))
    return {str(fid): definition(ftype, options, key) for fid, ftype, key, options in cursor.fetchall()}


def ticket_value(field: dict | None, value):
    """A ticket field value as its Helpdesk field holds it: a drop-down option's label (several, joined by
    ", "), a checkbox as 1 or 0, anything else as it is. None for no value."""
    if value in (None, "", []):
        return None
    field = field or {}
    labels = field.get("labels") or {}
    if isinstance(value, list):
        return ", ".join(str(labels.get(v, v)) for v in value)
    if field.get("type") == "checkbox":
        return 1 if value in (True, 1, "1", "true") else 0
    return labels.get(value, value)


def user_value(value):
    """A user field value as text: a list joined by ", ", an object as JSON. None for no value."""
    if value in (None, "", []):
        return None
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True)
    return str(value)


def fields_to_create(profile) -> list[dict]:
    """The profile's create_fields: {doctype, fieldname, label, fieldtype, options}."""
    return list(profile.get("create_fields", default=[]) or [])


def planned_fields(profile, doctype: str) -> set[str]:
    """The fieldnames the run creates on *doctype*: rules may use them before they exist."""
    return {f["fieldname"] for f in fields_to_create(profile) if f["doctype"] == doctype}


def missing_fields(profile) -> str:
    """The fields the profile writes to that the site neither has nor creates, as a message ("" when none)."""
    wanted = {
        "HD Ticket": profile.ticket_field_targets.values(),
        "HD Customer": profile.customer_fields.values(),
        "Contact": profile.contact_fields.values(),
    }
    missing = [
        f"{doctype}.{fieldname}"
        for doctype, fieldnames in wanted.items()
        for fieldname in sorted(set(fieldnames))
        if not frappe.get_meta(doctype).has_field(fieldname) and fieldname not in planned_fields(profile, doctype)
    ]
    return (
        f"The profile writes to fields the site does not have: {', '.join(missing)}. Add them, or list them in create_fields."
        if missing
        else ""
    )


def create_fields(profile) -> int:
    """Create the profile's create_fields the site does not have yet, each after the doctype's last field.
    Returns how many were created; one the site already has (from an earlier run) is left as it is."""
    from frappe.custom.doctype.custom_field.custom_field import create_custom_field

    created = 0
    for field in fields_to_create(profile):
        meta = frappe.get_meta(field["doctype"])
        if meta.has_field(field["fieldname"]):
            continue
        create_custom_field(
            field["doctype"],
            {
                "fieldname": field["fieldname"],
                "label": field["label"],
                "fieldtype": field["fieldtype"],
                "options": field.get("options") or None,
                "insert_after": meta.fields[-1].fieldname if meta.fields else None,
            },
        )
        created += 1
    frappe.db.commit()
    return created
