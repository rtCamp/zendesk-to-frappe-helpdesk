"""Ticket and user custom fields: the Helpdesk field each goes to, how a value is written there, and the
fields a migration creates.

A ticket field goes to an HD Ticket field, set in the profile's ticket_fields.fields, or in
ticket_fields.category for the ticket type. A user field goes to an HD Customer or Contact field, set in
customers.fields or contacts.fields. The profile's create_fields are the fields the run creates before it
writes. A field mapped to nothing is not migrated, and the plan lists it with the tickets or users that
have a value.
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
    """True for a ticket field the Zendesk account defined. A field with a key is one the migration handles itself."""
    return field.get("type") not in SYSTEM_TYPES and not field.get("key")


def compatible(zendesk_type: str | None) -> tuple:
    return COMPATIBLE.get(zendesk_type, TEXT)


def created_fieldtype(zendesk_type: str | None) -> str:
    return CREATED_FIELDTYPES.get(zendesk_type, DEFAULT_FIELDTYPE)


def stored_text(value, length: int | None = None):
    """Text as a ticket's drop-down or short field keeps it: cleaned as the raw insert cleans text, then trimmed as
    a save trims a drop-down value. Anything but text is kept."""
    from .base import safe_text
    from .utils import NAME_LENGTH

    if not isinstance(value, str):
        return value
    return safe_text(value, length=length or NAME_LENGTH).strip()


def definition(field_type: str | None, options, key: str | None = None) -> dict:
    """What writing a field's values needs: its type, key, and each drop-down option's label by value.

    A label is kept as a ticket stores it, so the options of a field created for it hold the values tickets have.
    """
    labels = {
        option.get("value"): stored_text(option.get("name"))
        for option in options or []
        if isinstance(option, dict) and option.get("value")
    }
    return {"type": field_type, "key": key, "labels": labels}


def definitions(cursor, table: str = "zendesk_ticket_fields") -> dict[str, dict]:
    """Ticket field id -> definition(), for every field in the export."""
    cursor.execute(sql.SQL("SELECT id, type, key, custom_field_options FROM {}").format(sql.Identifier(table)))
    return {
        str(field_id): definition(field_type, options, key) for field_id, field_type, key, options in cursor.fetchall()
    }


def portal_field_ids(cursor, table: str = "zendesk_ticket_fields") -> set[str]:
    """Ids of the ticket fields Zendesk shows end users in its portal. A source without the flag shows none."""
    cursor.execute(sql.SQL("SELECT * FROM {} LIMIT 0").format(sql.Identifier(table)))
    if "visible_in_portal" not in {column[0] for column in cursor.description or ()}:
        return set()
    cursor.execute(sql.SQL("SELECT id, visible_in_portal FROM {}").format(sql.Identifier(table)))
    return {str(field_id) for field_id, visible in cursor.fetchall() if visible in (True, 1, "true", "1")}


def rule_fields(cursor, table: str = "zendesk_ticket_fields") -> dict[str, dict]:
    """Ticket field id -> what translating a rule needs of the field: its key, title, type and drop-down options.

    A drop-down condition compares the option's label, which is what a ticket's field holds, so the type and
    options are needed to turn the Zendesk value into it.
    """
    columns = ("id", "key", "title", "type", "custom_field_options")
    cursor.execute(
        sql.SQL("SELECT {} FROM {}").format(
            sql.SQL(", ").join(sql.Identifier(column) for column in columns), sql.Identifier(table)
        )
    )
    return {str(row[0]): dict(zip(columns, row, strict=True)) for row in cursor.fetchall()}


def ticket_value(field: dict | None, value):
    """A ticket field value as its Helpdesk field holds it, or None for no value.

    A drop-down value becomes its option's label, with several labels joined by ", ". A checkbox becomes 1
    or 0. Anything else is kept as it is.
    """
    if value in (None, "", []):
        return None
    field = field or {}
    labels = field.get("labels") or {}
    if isinstance(value, list):
        return ", ".join(str(labels.get(item, item)) for item in value)
    if field.get("type") == "checkbox":
        return 1 if value in (True, 1, "1", "true") else 0
    return labels.get(value, value)


def missing_options(df, values) -> list[str]:
    """The *values* a drop-down field *df* lacks, as the ticket stores them and Frappe compares them on save."""
    if not df or df.fieldtype != "Select":
        return []
    options = set((df.options or "").split("\n"))
    stored = {stored_text(str(value), df.length) for value in values if value not in (None, "")}
    return sorted(stored - options - {""})


def add_select_options(doctype: str, fieldname: str, values) -> list[str]:
    """Add to a drop-down field the *values* it lacks, so a record that holds one still saves. Returns those added.

    Zendesk keeps a ticket's value after the option is removed from its field, and Frappe refuses to save a
    record whose drop-down value is not an option.
    """
    df = frappe.get_meta(doctype).get_field(fieldname)
    new = missing_options(df, values)
    if not new:
        return []
    options = "\n".join([*(df.options or "").split("\n"), *new])
    custom = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": fieldname})
    overridden = frappe.db.exists(
        "Property Setter", {"doc_type": doctype, "field_name": fieldname, "property": "options"}
    )
    if custom and not overridden:
        frappe.db.set_value("Custom Field", custom, "options", options, update_modified=False)
    else:
        frappe.make_property_setter(
            {
                "doctype": doctype,
                "fieldname": fieldname,
                "property": "options",
                "value": options,
                "property_type": "Text",
            },
            validate_fields_for_doctype=False,
        )
    frappe.clear_cache(doctype=doctype)
    return new


def user_value(value):
    """A user field value as text, or None for no value. A list is joined by ", " and an object becomes JSON."""
    if value in (None, "", []):
        return None
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True)
    return str(value)


def fields_to_create(profile) -> list[dict]:
    """The profile's create_fields: {doctype, fieldname, label, fieldtype, options}."""
    return list(profile.get("create_fields", default=[]) or [])


def planned_fields(profile, doctype: str) -> set[str]:
    """The fieldnames the run creates on *doctype*: rules may use them before they exist."""
    return {field["fieldname"] for field in fields_to_create(profile) if field["doctype"] == doctype}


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


# Helpdesk's permission levels on HD Ticket: customers read level 7, and only agents read or write level 8.
CUSTOMER_LEVEL, AGENT_LEVEL = 7, 8


def ticket_permlevel(field: dict) -> dict:
    """A created ticket field's permission level: agents only, unless Zendesk showed the field to end users.

    Helpdesk returns every field a customer's role can read to the ticket's customer, whatever its ticket template
    shows, so level 0 would expose an agent's internal field."""
    if field["doctype"] != "HD Ticket":
        return {}
    return {"permlevel": CUSTOMER_LEVEL if field.get("customer_visible") else AGENT_LEVEL}


def create_fields(profile) -> int:
    """Create the profile's create_fields the site does not have yet, each after the doctype's last field.

    Returns how many were created. A field the site already has, for example from an earlier run, is left as it is.
    """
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
                **ticket_permlevel(field),
            },
        )
        created += 1
    frappe.db.commit()
    return created
