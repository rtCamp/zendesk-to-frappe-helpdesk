"""helpdesk_extended's rule contract (its README, sections 1 and 2), written down independently of the
migrator's translation code: every condition and action the migration writes must follow it."""

import re

import frappe

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets

OPERATORS = {"==", "!=", "like", "not like", "in", "not in", "is", "<", ">", "<=", ">=", "between"}
CHANGE_OPERATORS = {"changed", "not_changed", "changed_from", "changed_to", "not_changed_from", "not_changed_to"}
HOURS = {"==", "<", ">", "<=", ">="}
HOURS_KEYS = {"_hours_since_created", "_hours_since_update", "_hours_since_requester_update"}
HOURS_KEYS |= {"_hours_since_assignee_update"}

# Virtual Ticket keys: context -> operators.
VIRTUAL = {
    "_ticket_event": {"trigger": {"is"}},
    "_assignee": {"trigger": {"is", "==", "!="} | CHANGE_OPERATORS, "automation": {"is", "==", "!="}},
    "_tags": {"trigger": {"in", "not in"}, "automation": {"in", "not in"}},
    "_comment": {"trigger": {"is"}, "automation": {"is"}},
    "_communication": {"trigger": {"is"}, "automation": {"is"}},
    "_comment_text": {"trigger": {"like", "not like"}},
    "_communication_text": {"trigger": {"like", "not like"}},
}
EVENT_VALUES = {
    "_ticket_event": {"trigger": {"created", "updated"}},
    "_comment": {"trigger": {"added", "set", "not set"}, "automation": {"set", "not set"}},
    "_communication": {
        "trigger": {"added", "received", "sent", "set", "not set"},
        "automation": {"set", "not set"},
    },
}
ASSIGNEE_SENTINELS = {
    "trigger": {"(requester)", "(current-user)", "(agent)", "(end-user)"},
    "automation": {"(requester)"},
}
CURRENT_USER_VALUES = {"(agent)", "(end-user)"}

ACTION_SPECIALS = {"_add_tags", "_remove_tags", "_assignee", "_add_comment", "_autoreply"}
ACTION_FORBIDDEN = {"customer", "_assign", targets.SOLVED_ON, targets.DIRECT_CLOSED_ON, targets.STATUS_CHANGED_ON}
ACTION_FORBIDDEN |= {"hdx_created_pass_pending"}
NOTIFY_USER_VALUES = {"Requester", "Requester CC", "Requester CCs", "Assigned Agent", "Current User", "All Agents"}
ASSIGNEE_ACTION_SENTINELS = {
    "trigger": {"(current_user)", "(requester)", "-", ""},
    "automation": {"(requester)", "-", ""},
}


def _is_leaf(item):
    return isinstance(item, list) and len(item) == 4 and isinstance(item[0], str)


def condition_problems(tree, context: str) -> list[str]:
    """Problems with one meet_all or meet_any list. Automations take flat lists only."""
    problems = []
    for item in tree or []:
        if item in ("and", "or"):
            continue
        if _is_leaf(item):
            problems += [f"{item}: {p}" for p in leaf_problems(item, context)]
        elif isinstance(item, list) and context == "trigger":
            problems += condition_problems(item, context)
        else:
            problems.append(f"{item!r}: not a leaf{'' if context == 'trigger' else ' (automations are flat)'}")
    return problems


def leaf_problems(leaf, context: str) -> list[str]:
    category, field, operator, value = leaf
    if operator not in OPERATORS | CHANGE_OPERATORS:
        return [f"operator {operator!r}"]
    if operator in CHANGE_OPERATORS and context != "trigger":
        return ["change operator outside a trigger"]
    if operator == "is" and field not in EVENT_VALUES and value not in ("set", "not set"):
        return [f"`is` takes set / not set, not {value!r}"]
    if category == "Current User":
        return [] if context == "trigger" and value in CURRENT_USER_VALUES else [f"current user {value!r}"]
    if category == "Requester":
        return [] if frappe.get_meta("HD Customer").has_field(field) else [f"customer field {field}"]
    if category == "AI Triage":
        return [] if frappe.get_meta(targets.TRIAGE).has_field(field) else [f"triage field {field}"]
    if category != "Ticket":
        return [f"category {category!r}"]

    if field in VIRTUAL:
        allowed = VIRTUAL[field].get(context)
        if not allowed or operator not in allowed:
            return [f"{field} {operator} in a {context}"]
        values = EVENT_VALUES.get(field, {}).get(context)
        if values is not None and value not in values:
            return [f"{field} value {value!r}"]
        if field == "_assignee" and isinstance(value, str) and value.startswith("("):
            if value not in ASSIGNEE_SENTINELS[context]:
                return [f"assignee sentinel {value!r} in a {context}"]
        return []
    if field in HOURS_KEYS or field.startswith("_hours_since_status_"):
        if context != "automation" or operator not in HOURS:
            return [f"{field} {operator} in a {context}"]
        if field.startswith("_hours_since_status_"):
            status = field.removeprefix("_hours_since_status_")
            known = {re.sub(r"[^A-Za-z0-9_]", "_", s) for s in frappe.get_all("HD Ticket Status", pluck="name")}
            if status not in known:
                return [f"no status {status}"]
        return []
    if field.startswith("_"):
        return [f"virtual key {field}"]
    df = frappe.get_meta("HD Ticket").get_field(field)
    if not df:
        return [f"no HD Ticket field {field}"]
    if df.fieldtype == "Check" and operator == "==" and value not in ("Yes", "No"):
        return [f"Check field {field} compared with {value!r}"]
    return []


def action_problems(row: dict, context: str) -> list[str]:
    category, sub, value = row["category"], row["sub_category"], row["value"]
    if category == "Notify By":
        if sub == "user_email":
            ok = value in NOTIFY_USER_VALUES or (value and "@" in value)
        elif sub == "team_email":
            ok = value == "_assigned_team" or frappe.db.exists("HD Team", value)
        else:
            ok = False
        return [] if ok else [f"notify {sub} {value!r}"]
    if category == "Requester":
        return [] if frappe.get_meta("HD Customer").has_field(sub) else [f"customer field {sub}"]
    if category != "Ticket":
        return [f"category {category!r}"]
    if sub == "_assignee":
        if value in ASSIGNEE_ACTION_SENTINELS[context] or frappe.db.exists("User", value):
            return []
        return [f"assignee {value!r} in a {context}"]
    if sub in ACTION_SPECIALS:
        return []
    if sub in ACTION_FORBIDDEN:
        return [f"actions may not set {sub}"]
    df = frappe.get_meta("HD Ticket").get_field(sub)
    if not df:
        return [f"no HD Ticket field {sub}"]
    if df.fieldtype == "Link" and value and not frappe.db.exists(df.options, value):
        return [f"{sub}: no {df.options} {value!r}"]
    if df.fieldtype == "Check" and str(value) not in ("0", "1"):
        return [f"Check field {sub} set to {value!r}"]
    return []


def rule_problems(doctype: str, context: str, names) -> dict[str, list[str]]:
    """Contract problems of the rules *names* of *doctype*, by rule name."""
    fields = targets.ACTION_FIELDS
    rule = targets.RULE_FIELDS
    problems = {}
    for name in names:
        doc = frappe.get_doc(doctype, name)
        found = []
        for key in ("meet_all", "meet_any"):
            tree = frappe.parse_json(doc.get(rule[key]) or "[]")
            found += condition_problems(tree, context)
        for action in doc.get(rule["actions"]):
            row = {k: action.get(fields[k]) for k in ("category", "sub_category", "value")}
            found += action_problems(row, context)
        if found:
            problems[name] = found
    return problems
