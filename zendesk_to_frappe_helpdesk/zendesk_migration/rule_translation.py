"""Zendesk trigger and automation rules in frappe_helpdesk_essentials's rule format.

The format is the app's data contract (frappe_helpdesk_essentials README, "Rules, macros and views: the data
contract"). A condition leaf is `[category, field, operator, value]`. An action row is
`{category, sub_category, value, subject, message}`.

A Zendesk condition or action that has no exact equivalent raises Untranslatable. Dropping a condition
would widen what the rule matches, so the caller leaves the whole rule out and reports why, instead of
importing something that behaves differently.
"""

import ast
import json
import re
from collections.abc import Callable

from zendesk_to_frappe_helpdesk.zendesk_migration import custom_fields, targets
from zendesk_to_frappe_helpdesk.zendesk_migration.intent import SENTIMENT_MAP
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.constant import (
    INTENT_CONFIDENCE_MAP,
    LANGUAGE_CONFIDENCE_MAP,
    LANGUAGE_MAP,
    SENTIMENT_CONFIDENCE_MAP,
)
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import RATING_MAP
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import ensure_ticket_type, ticket_tags

TRIGGER, AUTOMATION = "trigger", "automation"

# Zendesk operator -> contract operator. The change operators exist in triggers only.
OPERATORS = {
    "is": "==",
    "is_not": "!=",
    "less_than": "<",
    "greater_than": ">",
    "less_than_equal": "<=",
    "greater_than_equal": ">=",
    "includes": "in",
    "not_includes": "not in",
    "includes_string": "like",
    "not_includes_string": "not like",
}
CHANGE_OPERATORS = {
    "changed": "changed",
    "not_changed": "not_changed",
    "value": "changed_to",
    "value_previous": "changed_from",
    "not_value": "not_changed_to",
    "not_value_previous": "not_changed_from",
}
PRESENCE = {"present": "set", "not_present": "not set"}
# Zendesk priorities from lowest to highest, for "priority less than / greater than".
PRIORITY_ORDER = ["low", "normal", "high", "urgent"]
# Zendesk placeholders -> the contract's Jinja variables (ticket, customer, requester, current_user).
PLACEHOLDERS = {
    "ticket.id": "ticket.name",
    "ticket.title": "ticket.subject",
    "ticket.description": "ticket.description",
    "ticket.comments_formatted": "ticket.description",
    "ticket.status": "ticket.status",
    "ticket.priority": "ticket.priority",
    "ticket.group.name": "ticket.agent_group",
    "ticket.requester.name": "requester.full_name",
    "ticket.requester.first_name": "requester.first_name",
    "ticket.requester.last_name": "requester.last_name",
    "ticket.requester.email": "requester.email",
    "current_user.name": "current_user.full_name",
    "current_user.first_name": "current_user.first_name",
    "current_user.email": "current_user.email",
}
# Zendesk's hours-since conditions on a timestamp -> the app's automation keys. Zendesk's NEW counts the hours since
# the ticket was created, whatever its status, unlike OPEN, PENDING and the other status names.
HOURS_SINCE = {
    "NEW": "_hours_since_created",
    "updated_at": "_hours_since_update",
    "requester_updated_at": "_hours_since_requester_update",
    "assignee_updated_at": "_hours_since_assignee_update",
}
PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
NOTIFY_RECIPIENTS = {
    "requester_id": "Requester",
    "requester_and_ccs": "Requester CC",
    "assignee_id": "Assigned Agent",
    "current_user": "Current User",
    "all_agents": "All Agents",
}


class Untranslatable(Exception):
    """A Zendesk condition or action with no exact Helpdesk equivalent."""


# Marker for a condition every Helpdesk ticket meets. Such a condition is left out of the rule.
ALWAYS_TRUE = object()


def operator_for(raw: str, context: str) -> str:
    if raw in OPERATORS:
        return OPERATORS[raw]
    if raw in CHANGE_OPERATORS:
        if context != TRIGGER:
            raise Untranslatable(f"operator {raw!r} exists only in triggers")
        return CHANGE_OPERATORS[raw]
    raise Untranslatable(f"operator {raw!r}")


def leaf(category, field, operator, value) -> list:
    """One condition of a rule. A condition lacking its category, field or operator never matches, except one on the
    current user, which has no field."""
    if not (category and operator and (field or category == "Current User")):
        raise Untranslatable("a condition with no Helpdesk field or operator")
    return [category, field, operator, value]


def _is_leaf(item) -> bool:
    return isinstance(item, list) and len(item) == 4 and isinstance(item[0], str)


def any_of(*leaves) -> list:
    """A nested group whose items are joined with "or"."""
    group = []
    for item in leaves:
        if group:
            group.append("or")
        group.append(item)
    return group


class RuleTranslator:
    """Translates one site's Zendesk rules. *user_email* maps a Zendesk user id to a site user (or "")."""

    def __init__(
        self,
        context: str,
        profile,
        group_id_map: dict,
        ticket_field_id_map: dict,
        user_email: Callable[[str], str],
        ticket_columns: set[str],
        create_ticket_type: Callable[[str], object] | None = None,
    ):
        self.context = context
        self.profile = profile
        self.group_id_map = group_id_map
        self.ticket_field_id_map = ticket_field_id_map
        self.user_email = user_email
        self.ticket_columns = ticket_columns
        self.create_ticket_type = create_ticket_type or (lambda title: title)

    # Conditions ---------------------------------------------------------------

    def conditions(self, conditions: list[dict] | None) -> list:
        """The leaves of one Zendesk "all" condition list. Raises Untranslatable.

        A condition that is always true in Helpdesk (ALWAYS_TRUE) is left out, which does not change what an
        "all" list matches.
        """
        leaves = (self.condition(condition) for condition in conditions or [])
        return [item for item in leaves if item is not ALWAYS_TRUE]

    def any_conditions(self, conditions: list[dict] | None) -> list:
        """The leaves of one Zendesk "any" condition list. Raises Untranslatable.

        One always-true condition makes the whole "any" list true, so the list then needs no leaves: an empty
        meet_any places no limit on the rule, as an always-true "any" list does in Zendesk.
        """
        leaves = [self.condition(condition) for condition in conditions or []]
        return [] if any(item is ALWAYS_TRUE for item in leaves) else leaves

    def rule(self, conditions: dict | None) -> tuple[list, list]:
        """(meet_all, meet_any) of a Zendesk rule's conditions. Raises Untranslatable."""
        conditions = conditions or {}
        meet_all, meet_any = self.conditions(conditions.get("all")), self.any_conditions(conditions.get("any"))
        if not meet_all and not meet_any:
            raise Untranslatable("no condition left: Helpdesk never runs a rule without conditions")
        if self.context == AUTOMATION:
            meet_all, meet_any = self._flat(meet_all, meet_any)
        return meet_all, meet_any

    @staticmethod
    def _flat(meet_all, meet_any):
        """Flatten an automation's conditions.

        Automations take flat lists, because a nested group would pass unchecked. An OR group joins meet_any
        when it is the only OR in the rule. An OR group inside meet_any is already part of that OR.
        """
        groups = [item for item in meet_all if not _is_leaf(item)]
        any_leaves = []
        for item in meet_any:
            any_leaves.extend([item] if _is_leaf(item) else [part for part in item if part != "or"])
        if groups:
            if len(groups) > 1 or meet_any:
                raise Untranslatable("several OR groups: Helpdesk automations take one")
            meet_all = [item for item in meet_all if _is_leaf(item)]
            any_leaves = [part for part in groups[0] if part != "or"]
        if not all(_is_leaf(item) for item in any_leaves):
            raise Untranslatable("nested OR groups: Helpdesk automations take flat conditions")
        return meet_all, any_leaves

    def condition(self, zendesk_condition: dict) -> list:
        field = zendesk_condition.get("field") or ""
        raw, value = zendesk_condition.get("operator"), zendesk_condition.get("value")
        if self.profile.skips_condition(field):
            raise Untranslatable(f"condition on {field} (rules.skip_conditions)")
        if field in HOURS_SINCE:
            return self._hours_since(field, raw, value, HOURS_SINCE[field])
        handler = getattr(self, f"_c_{field}", None)
        if handler:
            return handler(raw, value)
        if field.upper() == field and field.lower() in self.profile.status_map:
            return self._hours_since_status(field, raw, value)
        if field.startswith("custom_fields_"):
            return self._custom_field(field.removeprefix("custom_fields_"), raw, value)
        if field.startswith("requester.custom_fields."):
            return self._requester_field(field.removeprefix("requester.custom_fields."), raw, value)
        raise Untranslatable(f"condition on {field!r}")

    def _ticket(self, field, raw, value, map_value: Callable = lambda v: v):
        if raw in PRESENCE:
            return leaf("Ticket", field, "is", PRESENCE[raw])
        operator = operator_for(raw, self.context)
        if operator in ("changed", "not_changed"):
            return leaf("Ticket", field, operator, "")
        if value in (None, "") and operator in ("==", "!="):
            return leaf("Ticket", field, "is", "not set" if operator == "==" else "set")
        mapped = map_value(value)
        if mapped in (None, ""):
            raise Untranslatable(f"{field} value {value!r}")
        return leaf("Ticket", field, operator, mapped)

    def _c_update_type(self, raw, value):
        if self.context != TRIGGER:
            raise Untranslatable("update_type outside a trigger")
        events = {"Create": "created", "Change": "updated"}
        # Zendesk stores this condition without an operator, or with "is".
        if value not in events or raw not in (None, "", "is", "is_not"):
            raise Untranslatable(f"update_type {raw} {value!r}")
        if raw == "is_not":
            value = "Change" if value == "Create" else "Create"
        return leaf("Ticket", "_ticket_event", "is", events[value])

    def _status(self, value):
        return self.profile.status_map.get(str(value), (None, None))[0]

    def _c_status(self, raw, value):
        if raw in ("less_than", "greater_than", "less_than_equal", "greater_than_equal"):
            # As a list: Helpdesk compares statuses by its own order, which differs from Zendesk's.
            statuses = self.profile.status_range(raw, value)
            if not statuses:
                raise Untranslatable(f"status {raw} {value!r}: no status matches")
            return leaf("Ticket", "status", "in", ",".join(statuses))
        return self._ticket("status", raw, value, self._status)

    def _c_custom_status_id(self, raw, value):
        return self._c_status(raw, value)

    def _c_priority(self, raw, value):
        if raw in ("less_than", "greater_than", "less_than_equal", "greater_than_equal"):
            if value not in PRIORITY_ORDER:
                raise Untranslatable(f"priority value {value!r}")
            position = PRIORITY_ORDER.index(value)
            chosen = {
                "less_than": PRIORITY_ORDER[:position],
                "less_than_equal": PRIORITY_ORDER[: position + 1],
                "greater_than": PRIORITY_ORDER[position + 1 :],
                "greater_than_equal": PRIORITY_ORDER[position:],
            }[raw]
            if not chosen:
                raise Untranslatable(f"priority {raw} {value}: no priority matches")
            priorities = [self.profile.priority_map.get(priority) for priority in chosen]
            if not all(priorities):
                raise Untranslatable(f"priority {raw} {value}: a priority it covers is not mapped")
            return leaf("Ticket", "priority", "in", ",".join(priorities))
        return self._ticket("priority", raw, value, self.profile.priority_map.get)

    def _ticket_type(self, value):
        ticket_type = self.profile.type_map.get(value)
        return self.create_ticket_type(ticket_type) if ticket_type else None

    def _c_type(self, raw, value):
        return self._ticket("ticket_type", raw, value, self._ticket_type)

    def _c_group_id(self, raw, value):
        if str(value) == "current_groups":
            raise Untranslatable("group is the current user's groups")
        return self._ticket("agent_group", raw, value, lambda v: self.group_id_map.get(str(v)))

    def _c_organization_id(self, raw, value):
        if raw in PRESENCE or (value in (None, "") and raw in ("is", "is_not")):
            return self._ticket("customer", raw, value)
        raise Untranslatable("condition on a specific organization")

    def _c_assignee_id(self, raw, value):
        if raw in PRESENCE or (value in (None, "") and raw in ("is", "is_not")):
            return self._ticket("_assignee", raw, value)
        operator = operator_for(raw, self.context)
        if operator in ("changed", "not_changed"):
            return leaf("Ticket", "_assignee", operator, "")
        sentinels = {"requester_id": "(requester)"}
        if self.context == TRIGGER:
            sentinels.update({"current_user": "(current-user)", "agent": "(agent)", "end_user": "(end-user)"})
        if value in sentinels:
            return leaf("Ticket", "_assignee", operator, sentinels[value])
        if value in ("current_user", "agent", "end_user"):
            raise Untranslatable(f"assignee is {value} in an automation")
        if value in (None, ""):
            raise Untranslatable(f"assignee {raw} unassigned")
        user = self.user(value)
        if not user:
            raise Untranslatable(f"assignee {value} is not in the users export")
        return leaf("Ticket", "_assignee", operator, user)

    def user(self, value) -> str:
        """The site user of a Zendesk user id, or "".

        A value that is not an id, such as a typo or a placeholder, names no one and is never looked up.
        """
        return self.user_email(str(value)) if str(value).isdigit() else ""

    def _c_requester_id(self, raw, value):
        if value in ("requester_id", "current_user", "assignee_id"):
            raise Untranslatable(f"requester compared with {value}")
        user = self.user(value)
        if not user:
            raise Untranslatable(f"requester {value!r} is not in the users export")
        return self._ticket("raised_by", raw, user)

    def _c_current_tags(self, raw, value):
        if raw not in ("includes", "not_includes"):
            raise Untranslatable(f"tags {raw}")
        tags = ticket_tags(str(value or "").split())
        if not tags:
            raise Untranslatable("tag condition without tags")
        return leaf("Ticket", "_tags", OPERATORS[raw], ",".join(tags))

    def _c_role(self, raw, value):
        if self.context != TRIGGER:
            raise Untranslatable("role outside a trigger")
        roles = {"agent": "(agent)", "end_user": "(end-user)", "end-user": "(end-user)"}
        if value not in roles or raw not in ("is", "is_not"):
            raise Untranslatable(f"role {raw} {value!r}")
        return leaf("Current User", "", OPERATORS[raw], roles[value])

    def _c_comment_is_public(self, raw, value):
        if self.context != TRIGGER or raw != "is":
            raise Untranslatable("comment privacy outside a trigger")
        public = leaf("Ticket", "_communication", "is", "added")
        internal = leaf("Ticket", "_comment", "is", "added")
        if value in (True, "true", "public"):
            return public
        if value in (False, "false", "private"):
            return internal
        if value == "not_relevant":
            return any_of(public, internal)
        raise Untranslatable(f"comment_is_public {value!r}")

    def _c_ticket_is_public(self, raw, value):
        # Helpdesk has no private tickets, so "is public" always holds and "is private" never does.
        if (raw, value) in (("is", "public"), ("is_not", "private")):
            return ALWAYS_TRUE
        raise Untranslatable("ticket is private: Helpdesk tickets are all public")

    def _words(self, field, raw, value):
        """Zendesk's word conditions.

        "includes" matches any of the words and "not_includes" none of them. "is" and "is_not" match the
        whole text as one string.
        """
        words = [word for word in str(value or "").split() if word]
        if not words:
            raise Untranslatable(f"{field} without words")
        if raw in ("is", "is_not"):
            return leaf("Ticket", field, "like" if raw == "is" else "not like", " ".join(words))
        if raw in ("includes", "includes_string"):
            return (
                any_of(*(leaf("Ticket", field, "like", word) for word in words))
                if len(words) > 1
                else (leaf("Ticket", field, "like", words[0]))
            )
        if raw in ("not_includes", "not_includes_string"):
            if len(words) > 1:
                raise Untranslatable(f"{field} excludes several words")
            return leaf("Ticket", field, "not like", words[0])
        raise Untranslatable(f"{field} {raw}")

    def _c_subject_includes_word(self, raw, value):
        return self._words("subject", raw, value)

    def _c_comment_includes_word(self, raw, value):
        if self.context != TRIGGER:
            raise Untranslatable("comment text outside a trigger")
        if raw not in ("includes", "is", "includes_string"):
            raise Untranslatable(f"comment text {raw}")
        email = self._words("_communication_text", raw, value)
        comment = self._words("_comment_text", raw, value)
        return any_of(email, comment)

    def _c_satisfaction_score(self, raw, value):
        if raw not in ("is", "is_not"):
            raise Untranslatable(f"satisfaction {raw}")
        operator = OPERATORS[raw]
        if value in ("offered", "unoffered"):
            if not targets.extended():
                raise Untranslatable(f"satisfaction {value}: {targets.SKIP_REASON}")
            offered = "Yes" if value == "offered" else "No"
            return leaf("Ticket", targets.SATISFACTION_OFFERED, operator, offered)
        rating = RATING_MAP.get(str(value).removesuffix("_with_comment").removesuffix("_without_comment"))
        if rating is None:
            raise Untranslatable(f"satisfaction {value!r}")
        return leaf("Ticket", "feedback_rating", operator, rating)

    def _hours_since(self, field, raw, value, key):
        """An automation's "hours since" condition on the app's *key*. Business hours have no equivalent."""
        if self.context != AUTOMATION:
            raise Untranslatable(f"hours since {field} outside an automation")
        if raw not in ("is", "less_than", "greater_than"):
            raise Untranslatable(f"hours since {field} {raw}")
        return leaf("Ticket", key, OPERATORS[raw], str(value))

    def _hours_since_status(self, field, raw, value):
        status = self._status(field.lower())
        if not status:
            raise Untranslatable(f"hours since {field}: no Helpdesk status")
        return self._hours_since(field, raw, value, "_hours_since_status_" + re.sub(r"[^A-Za-z0-9_]", "_", status))

    def _custom_field(self, field_id, raw, value):
        field = self.ticket_field_id_map.get(field_id) or {}
        triage_field = targets.TRIAGE_SOURCE_FIELDS.get(field.get("key"))
        if triage_field:
            return self._triage(triage_field, raw, value)
        target = self.profile.ticket_field_target(field_id)
        if target == "ticket_type":
            return self._ticket(
                "ticket_type", raw, value, lambda v: self.create_ticket_type(self.profile.ticket_type(v))
            )
        if not target:
            raise Untranslatable(f"custom field {field_id} ({field.get('title') or 'unknown'}): not migrated")
        if target not in self.ticket_columns:
            raise Untranslatable(f"custom field {field_id}: HD Ticket has no field {target}")
        known = custom_fields.definition(field.get("type"), field.get("custom_field_options"), field.get("key"))
        return self._ticket(target, raw, value, lambda v: custom_fields.ticket_value(known, v))

    @staticmethod
    def _triage_value(field, value):
        """A Zendesk triage value as the ticket's triage field holds it.

        Sentiment and language are record names, confidences are numbers, and intents are their keys.
        """
        fields = targets.TRIAGE_FIELDS
        maps = {
            fields["sentiment"]: lambda v: SENTIMENT_MAP.get(v, (None,))[0],
            fields["language"]: LANGUAGE_MAP.get,
            fields["confidence_sentiment"]: SENTIMENT_CONFIDENCE_MAP.get,
            fields["confidence_intent"]: INTENT_CONFIDENCE_MAP.get,
            fields["confidence_language"]: LANGUAGE_CONFIDENCE_MAP.get,
        }
        mapped = maps.get(field, lambda v: v)(value)
        if mapped in (None, ""):
            raise Untranslatable(f"AI triage {field} value {value!r}")
        return mapped

    def _triage(self, field, raw, value):
        if not targets.extended():
            raise Untranslatable(f"AI triage condition: {targets.SKIP_REASON}")
        if raw in PRESENCE:
            return leaf("Ticket", field, "is", PRESENCE[raw])
        return leaf("Ticket", field, operator_for(raw, self.context), self._triage_value(field, value))

    def _requester_field(self, key, raw, value):
        field = self.profile.requester_fields.get(key)
        if not field:
            raise Untranslatable(f"requester field {key}: no customer field in rules.requester_fields")
        if raw in PRESENCE:
            return leaf("Requester", field, "is", PRESENCE[raw])
        operator = operator_for(raw, self.context)
        if operator in CHANGE_OPERATORS.values():
            raise Untranslatable(f"requester field {key} {raw}")
        return leaf("Requester", field, operator, value)

    # Actions ------------------------------------------------------------------

    def placeholders(self, text: str | None) -> str:
        """Replace the Zendesk placeholders in *text* with the contract's Jinja variables. Others are kept."""
        mapping = {**PLACEHOLDERS, **self.profile.placeholders}

        def swap(match):
            name = match.group(1)
            return "{{ " + mapping[name] + " }}" if name in mapping else match.group(0)

        return PLACEHOLDER_RE.sub(swap, text or "").replace("\n", "<br>")

    def actions(self, actions: list[dict] | None) -> list[dict]:
        """Action rows `{category, sub_category, value, subject, message}`. Raises Untranslatable."""
        return [self.action(action) for action in actions or []]

    def action(self, zendesk_action: dict) -> dict:
        field, value = zendesk_action.get("field") or "", zendesk_action.get("value")
        row = {"category": "Ticket", "sub_category": "", "value": "", "subject": "", "message": ""}
        if field in ("status", "custom_status_id"):
            status = self._status(value)
            if not status:
                raise Untranslatable(f"status action {value!r}")
            return {**row, "sub_category": "status", "value": status}
        if field == "priority":
            priority = self.profile.priority_map.get(value)
            if not priority:
                raise Untranslatable(f"priority action {value!r}")
            return {**row, "sub_category": "priority", "value": priority}
        if field == "type":
            ticket_type = self._ticket_type(value)
            if not ticket_type:
                raise Untranslatable(f"type action {value!r}")
            return {**row, "sub_category": "ticket_type", "value": ticket_type}
        if field == "group_id":
            group = self.group_id_map.get(str(value)) if value not in (None, "") else ""
            if value not in (None, "") and not group:
                raise Untranslatable(f"group {value} is not in the export")
            return {**row, "sub_category": "agent_group", "value": group}
        if field == "assignee_id":
            return {**row, "sub_category": "_assignee", "value": self._assignee_action(value)}
        if field in ("current_tags", "set_tags", "remove_tags"):
            tags = ticket_tags(str(value or "").split())
            if field == "set_tags":
                if not targets.rules_set_tags():
                    raise Untranslatable(
                        f"set tags: this site's {targets.TITLE} rules can add and remove tags only; update the app"
                    )
                if not tags and not targets.set_tags_to_none():
                    raise Untranslatable("set tags to none: it removes every tag, which a Helpdesk rule cannot do")
                return {**row, "sub_category": targets.RULE_SET_TAGS, "value": ",".join(tags)}
            if not tags:
                raise Untranslatable("tag action without tags")
            return {
                **row,
                "sub_category": "_remove_tags" if field == "remove_tags" else "_add_tags",
                "value": ",".join(tags),
            }
        if field in ("comment_value__internal_note", "reply_internal", "comment_value_html"):
            return {**row, "sub_category": "_add_comment", "message": self.placeholders(_text(value))}
        if field == "reply_public":
            return {**row, "sub_category": "_autoreply", "message": self.placeholders(_text(value))}
        if field in ("notification_user", "notification_group"):
            return self._notify(field, value, row)
        if field == "satisfaction_score":
            if not targets.extended():
                raise Untranslatable(f"satisfaction action: {targets.SKIP_REASON}")
            if value not in ("offered", "unoffered"):
                raise Untranslatable(f"satisfaction action {value!r}")
            return {**row, "sub_category": targets.SATISFACTION_OFFERED, "value": "1" if value == "offered" else "0"}
        if field.startswith("requester.custom_fields."):
            key = field.removeprefix("requester.custom_fields.")
            customer_field = self.profile.requester_fields.get(key)
            if not customer_field:
                raise Untranslatable(f"requester field {key}: no customer field in rules.requester_fields")
            return {**row, "category": "Requester", "sub_category": customer_field, "value": value}
        raise Untranslatable(f"action {field!r}")

    def _assignee_action(self, value) -> str:
        if value in (None, ""):
            return "-"
        if value == "requester_id":
            return "(requester)"
        if value == "current_user":
            if self.context != TRIGGER:
                raise Untranslatable("assign to the current user in an automation")
            return "(current_user)"
        user = self.user(value)
        if not user:
            raise Untranslatable(f"assignee {value} is not in the users export")
        return user

    def _notify(self, field, value, row) -> dict:
        value = _parse_list(value)
        if not isinstance(value, list) or len(value) < 3:
            raise Untranslatable(f"{field} without recipient, subject and body")
        to, subject, body = value[0], value[1], value[2]
        if field == "notification_group":
            team = "_assigned_team" if to == "group_id" else self.group_id_map.get(str(to))
            if not team:
                raise Untranslatable(f"notify group {to!r}")
            sub_category, recipient = "team_email", team
        else:
            recipient = NOTIFY_RECIPIENTS.get(to) or self.user(to)
            if not recipient:
                raise Untranslatable(f"notify user {to!r}")
            sub_category = "user_email"
        return {
            **row,
            "category": "Notify By",
            "sub_category": sub_category,
            "value": recipient,
            "subject": self.placeholders(subject).replace("<br>", " "),
            "message": self.placeholders(body),
        }


def _parse_list(value):
    """Parse a list that Zendesk stores as JSON or Python literal text. Other values are returned as they are."""
    if isinstance(value, str):
        for parse in (json.loads, ast.literal_eval):
            try:
                return parse(value)
            except (ValueError, SyntaxError, TypeError):
                continue
    return value


def _text(value) -> str:
    """The text of a comment action: a plain string, or the last item of ["channel:...", text]."""
    if isinstance(value, list | tuple):
        return str(value[-1]) if value else ""
    return str(value or "")


class RuleMigrationMixin:
    """What the trigger and automation steps share: translate a rule or leave it out, and its action rows."""

    rule_context: str
    action_doctype: str

    def translate_rule(self, doc: dict):
        """(meet_all, meet_any, actions) of a Zendesk rule, or None when it is left out and reported."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.profile import active_profile

        ticket_types = set()
        translator = RuleTranslator(
            self.rule_context,
            active_profile(),
            self.group_id_map,
            self.ticket_field_id_map,
            self.get_assignee_name,
            self.ticket_columns,
            create_ticket_type=lambda title: ticket_types.add(title) or title,
        )
        try:
            meet_all, meet_any = translator.rule(doc.get("conditions"))
            actions = translator.actions(doc.get("actions"))
            if not actions:
                raise Untranslatable("no action")
        except Untranslatable as e:
            self.left_out(f"{self.rule_context} {doc.get('id')} {doc.get('title')!r}: {e}")
            return None
        for title in sorted(ticket_types):
            self.create_ticket_type(title)
        return meet_all, meet_any, actions

    def translatable_ids(self, page: int = 1000) -> set[str]:
        """Ids of the rules this step would write. The others land in left_out_items. Nothing is written."""
        ids, start = set(), 0
        while True:
            rows = list(self.get_data(start=start, limit=page))
            ids |= {str(doc.get("id")) for doc in rows if self.translate_rule(doc) is not None}
            if len(rows) < page:
                return ids
            start += page

    def action_rows(self, rule_name, actions: list[dict]) -> list[dict]:
        fields = targets.ACTION_FIELDS
        return [
            {
                "doctype": self.action_doctype,
                # Named after the rule and position, so a second run adds no copies.
                "name": self.deterministic_name(f"{self.rule_context}-action", rule_name, idx),
                "parent": str(rule_name),
                "parentfield": targets.RULE_FIELDS["actions"],
                "parenttype": self.doctype,
                "idx": idx,
                **{fields[key]: value for key, value in action.items()},
            }
            for idx, action in enumerate(actions, start=1)
        ]

    def create_ticket_type(self, title: str):
        return ensure_ticket_type(title, self.dry_run)

    def get_assignee_name(self, assignee_id: str) -> str:
        """The site user of a Zendesk user id, or "".

        The user's latest row in the export gives the email. A user that an earlier step of the same plan
        creates (planned_users) counts as on the site, so a plan lists the same rules as its apply writes.
        Answers are kept on this object only, so a later run looks the site up again.
        """
        names = self.__dict__.setdefault("_assignee_names", {})
        if assignee_id not in names:
            names[assignee_id] = self._site_user(assignee_id)
        return names[assignee_id]

    def _site_user(self, assignee_id: str) -> str:
        import frappe
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(
                sql.SQL(
                    "SELECT email FROM {} WHERE id = %s ORDER BY updated_at DESC NULLS LAST, ctid DESC LIMIT 1"
                ).format(sql.Identifier(self.user_collection_name)),
                [assignee_id],
            )
            row = cursor.fetchone()
        if not row:
            self._logger.warning("No user in the export for assignee_id %s", assignee_id)
            return ""
        user = frappe.db.get_value("User", {"email": row[0]}, "name")
        if not user and row[0] in getattr(self, "planned_users", ()):
            user = row[0]
        return user or ""

    @property
    def ticket_columns(self) -> set[str]:
        import frappe

        from zendesk_to_frappe_helpdesk.zendesk_migration.profile import active_profile

        if not hasattr(self, "_ticket_columns"):
            # Include the fields the run creates, because a rule may use one before it exists.
            planned = custom_fields.planned_fields(active_profile(), "HD Ticket")
            self._ticket_columns = set(frappe.db.get_table_columns("HD Ticket")) | planned
        return self._ticket_columns
