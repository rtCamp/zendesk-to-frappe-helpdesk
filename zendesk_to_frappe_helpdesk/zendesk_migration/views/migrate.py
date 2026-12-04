"""Migrate Zendesk views to HD View documents for HD Ticket.

Reads the export's views table through ZendeskMigrationBase.
"""

import json

import frappe
from rich.progress import Progress

from zendesk_to_frappe_helpdesk.zendesk_migration import custom_fields, targets
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import active_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import RATING_MAP
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import clip, valid_email

from ..base import ZendeskMigrationBase

DOCTYPE = "HD View"
DT = "HD Ticket"


VIEW_CONDITION_FIELD_MAP = {
    "status": "status",
    "custom_status_id": "status",
    "priority": "priority",
    "type": "ticket_type",
    "group_id": "agent_group",
    # Helpdesk keeps a ticket's assignees in its `_assign` JSON list.
    "assignee_id": "_assign",
    "updated_at": "modified",
    "satisfaction_score": "feedback_rating",
    "description_includes_word": "description",
}
# Hours-since-status conditions, such as SOLVED < 24. Only frappe_helpdesk_essentials keeps status timestamps.
STATUS_AGE_CONDITION_FIELDS = {"NEW", "OPEN", "PENDING", "HOLD", "SOLVED", "CLOSED"}
# Conditions no HD Ticket filter expresses. A view using one goes to manual review.
NO_FILTER_CONDITION_FIELDS = {"due_at", "organization_id", "support_type"}
# Conditions every Helpdesk ticket meets, because Helpdesk has no AI agents. Leaving them out changes nothing.
# Older accounts name the support types; newer ones send "0" for Agent and "1" for AI agent, as in every default view.
ALWAYS_TRUE_CONDITIONS = {
    ("support_type", "is", "human"),
    ("support_type", "is_not", "ai_agent"),
    ("support_type", "is", "0"),
    ("support_type", "is_not", "1"),
}

VIEW_COLUMN_MAP = {
    "subject": "subject",
    "requester": "contact",
    "created": "creation",
    "updated": "modified",
    "assignee": "_assign",
    "ticket_id": "name",
    "status": "status",
    "priority": "priority",
    "type": "ticket_type",
    "group": "agent_group",
    "requester_updated_at": "last_customer_response",
    "satisfaction_score": "feedback_rating",
}

VIEW_SORT_MAP = {
    "updated": "modified",
    "created": "creation",
    "assignee": "_assign",
    "ticket_id": "name",
    "updated_requester": "last_customer_response",
    "nice_id": "name",
}

OPERATOR_TRANSLATION = {
    "is": "=",
    "is_not": "!=",
    "less_than": "<",
    "greater_than": ">",
    "includes": "in",
    "not_includes": "not in",
}
POSITIVE_OPERATORS = {"=", "in"}
NEGATIVE_OPERATORS = {"!=", "not in"}
# Zendesk "present" and "not present": the field has a value, or has none.
PRESENCE_OPERATORS = {"present": "set", "not_present": "not set"}

# Zendesk "less than N hours" -> the Frappe timespan closest to the last N hours. A Frappe timespan is a range
# of whole days: "today" starts at midnight, "last 7 days" seven days before today, and "last week" is the
# calendar week before this one. So only "today" and the "last N days" spans reach up to now, and none is
# exactly N hours. "Greater than N hours" has no timespan at all, because every timespan is a closed range.
_HOURS_TIMESPAN_MAP: dict[int, str] = {
    24: "today",
    168: "last 7 days",
    336: "last 14 days",
    720: "last 30 days",
    2160: "last 90 days",
}


# Column types and widths from HD Ticket's `default_list_data`, so migrated views size their columns like
# the stock ticket list.
HD_TICKET_COLUMN_DEFAULTS = {
    "name": {"type": "Int", "width": "5rem"},
    "subject": {"type": "Data", "width": "25rem"},
    "status": {"type": "Select", "width": "8rem"},
    "response_by": {"type": "Datetime", "width": "8rem"},
    "resolution_by": {"type": "Datetime", "width": "8rem"},
    "_assign": {"type": "MultipleAvatar", "width": "8rem"},
    "customer": {"type": "Link", "width": "8rem", "options": "HD Customer"},
    "priority": {"type": "Link", "width": "10rem", "options": "HD Ticket Priority"},
    "ticket_type": {"type": "Link", "width": "11rem", "options": "HD Ticket Type"},
    "agent_group": {"type": "Link", "width": "10rem", "options": "HD Team"},
    "contact": {"type": "Link", "width": "8rem", "options": "Contact"},
    "feedback_rating": {"type": "Rating", "width": "10rem"},
    "creation": {"type": "Datetime", "width": "8rem"},
    "modified": {"type": "Datetime", "width": "8rem"},
    "last_customer_response": {"type": "Datetime", "width": "8rem"},
    targets.SATISFACTION_OFFERED: {"type": "Data", "width": "10rem"},  # frappe_helpdesk_essentials
}

# HD Ticket fieldname -> the doctype a filter value must exist in, or a marker for a special check.
FILTER_VALUE_VALIDATORS = {
    "status": "__status__",
    "agent_group": "HD Team",
    "ticket_type": "HD Ticket Type",
    "priority": "HD Ticket Priority",
    "customer": "HD Customer",
    "contact": "Contact",
    "_assign": "__user__",
}
_ASSIGN_LITERALS = {"", "@me", "@agent", "%@me%", "%@agent%"}


class FilterConflict(Exception):
    """Conditions on one field that a single filter cannot combine."""


class Untranslatable(Exception):
    """A condition that no HD filter can express without changing which tickets the view shows."""


def _as_list(value):
    return list(value) if isinstance(value, list) else [value]


class ViewsMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "zendesk_views")
        kwargs.setdefault("group_collection_name", "zendesk_groups")
        kwargs.setdefault("user_collection_name", "zendesk_incremental_users")
        kwargs.setdefault("ticket_fields_collection_name", "zendesk_ticket_fields")
        kwargs.setdefault("left_out_items", [])
        # Emails of the users an earlier step of the same plan creates, which count as on the site.
        kwargs.setdefault("planned_users", set())
        super().__init__(DOCTYPE, **kwargs)
        self.unmapped_group_ids: set[str] = set()
        self._hd_status_order: list[tuple[int, str]] = []
        self._prefetch_group_ids()
        self._prefetch_users()
        self._prefetch_ticket_field_keys()

    def _prefetch_ticket_field_keys(self):
        with self.postgres_conn.cursor() as cursor:
            self.ticket_fields = custom_fields.definitions(cursor, self.ticket_fields_collection_name)
        self.ticket_field_keys = {field_id: field["key"] for field_id, field in self.ticket_fields.items()}

    def _prefetch_users(self):
        self._logger.info("Prefetching user IDs for view assignee mapping...")
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            # The export may hold several rows of a user. The latest one gives the email.
            cursor.execute(
                sql.SQL(
                    "SELECT DISTINCT ON (id) id, email FROM {} ORDER BY id, updated_at DESC NULLS LAST, ctid DESC"
                ).format(sql.Identifier(self.user_collection_name))
            )
            self.user_id_map = {str(row[0]): row[1] if valid_email(row[1]) else None for row in cursor.fetchall()}

    def get_data(self, start: int | None = None, limit: int | None = None):
        yield from self._get_data_postgres(
            self.start if start is None else start, self.limit if limit is None else limit
        )

    def _get_data_postgres(self, start: int, limit: int | None):
        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor

        select = sql.SQL("SELECT * FROM {}").format(sql.Identifier(self.collection_name))
        rows = self._pg_page("views", select, start, limit, cursor_factory=RealDictCursor)

        for view in rows:
            for field in ("conditions", "execution", "restriction"):
                if isinstance(view.get(field), str):
                    view[field] = json.loads(view[field])
            yield view

    def _load_hd_status_order(self):
        if self._hd_status_order:
            return self._hd_status_order
        rows = frappe.get_all(
            "HD Ticket Status",
            filters={"enabled": 1},
            fields=["name", "order"],
        )
        self._hd_status_order = sorted(
            ((int(row.get("order") or 0), row["name"]) for row in rows),
            key=lambda entry: entry[0],
        )
        return self._hd_status_order

    def _resolve_hd_status(self, zd_value):
        """Match a Zendesk status name to its HD Ticket Status row, case-insensitively."""
        if not zd_value:
            return None
        target = str(zd_value).lower()
        for _order, name in self._load_hd_status_order():
            if name.lower() == target:
                return name
        return None

    def translate_value(self, zd_field, value):
        if zd_field in ("status", "custom_status_id"):
            status = str(value).lower() if value else ""
            return active_profile().status_map.get(status, (None,))[0] or self._resolve_hd_status(value) or value
        if zd_field == "priority":
            return active_profile().priority_map.get(value, value)
        if zd_field == "type":
            return active_profile().type_map.get(value, value)
        if zd_field == "assignee_id":
            if value == "current_user":
                return "@me"
            if value in (None, ""):
                return ""
            return self.user_id_map.get(str(value), str(value))
        if zd_field == "group_id":
            return self._translate_group_filter_value(value)
        if zd_field == "description_includes_word":
            return f"%{value}%"
        if zd_field == "satisfaction_score":
            return RATING_MAP[value]
        return value

    def _translate_group_filter_value(self, value):
        """Map a Zendesk group_id condition value to an HD Team name.

        Returns "" for an empty value, and None when the group is not in the export, recording its id in
        unmapped_group_ids. Zendesk's "current_groups" never reaches here: no view filter can express it.
        """
        if value in (None, ""):
            return ""
        group_id = str(value)
        team_name = self.group_id_map.get(group_id)
        if not team_name:
            self.unmapped_group_ids.add(group_id)
            return None
        return team_name

    def translate_condition(self, condition):
        """Return (filter, warning) for one Zendesk condition.

        The filter is a (field, operator, value) tuple, a list of them, or None when the condition is always
        true. A condition no filter can express raises Untranslatable, because dropping it would widen the
        view. The view then goes to manual review.
        """
        field = condition.get("field")
        raw_op = condition.get("operator")
        value = condition.get("value")
        if isinstance(value, list | dict):
            raise Untranslatable(f"{field}: a value of several items")
        if (field, raw_op, str(value)) in ALWAYS_TRUE_CONDITIONS:
            return None, None
        if field in STATUS_AGE_CONDITION_FIELDS:
            return self._status_age(field, raw_op, value)
        if field == "group_id" and str(value) == "current_groups":
            raise Untranslatable("group_id is current_groups: HD views have no 'my teams' filter")
        if field == "satisfaction_score" and value not in RATING_MAP:
            raise Untranslatable(f"satisfaction_score {value!r}: only good and bad have a rating")
        if field in NO_FILTER_CONDITION_FIELDS:
            raise Untranslatable(f"{field}: no Helpdesk filter")
        if raw_op in PRESENCE_OPERATORS:
            return self._presence_filter(field, raw_op), None
        if field.startswith("custom_fields_"):
            return self._custom_field_filter(field.removeprefix("custom_fields_"), raw_op, value)
        if field == "current_tags":
            return self._tags_filter(raw_op, value)
        target = VIEW_CONDITION_FIELD_MAP.get(field)
        if not target:
            raise Untranslatable(f"{field}: no Helpdesk filter")
        op = OPERATOR_TRANSLATION.get(raw_op)
        if op is None:
            raise Untranslatable(f"operator {raw_op!r} on {field}")

        # A numeric updated_at value counts hours since the last update.
        if field == "updated_at" and raw_op in ("less_than", "greater_than"):
            try:
                hours = int(value)
            except (TypeError, ValueError):
                hours = None
            if hours is not None:
                timespan, warning = self._timespan(hours, raw_op, "updated_at")
                return (target, "timespan", timespan), warning

        # An HD View filter cannot compare statuses with < or >, so a status range becomes an `in` list of
        # the statuses in Zendesk's order.
        if field in ("status", "custom_status_id") and raw_op in ("less_than", "greater_than"):
            expanded = active_profile().status_range(raw_op, value)
            if not expanded:
                raise Untranslatable(f"status {raw_op} {value!r}: no matching statuses")
            return (target, "in", expanded), None

        if field == "priority" and raw_op in ("less_than", "greater_than"):
            # A list in Zendesk's order, because "<" on the priority link would compare the names as text.
            from zendesk_to_frappe_helpdesk.zendesk_migration.rule_translation import PRIORITY_ORDER

            if value not in PRIORITY_ORDER:
                raise Untranslatable(f"priority {raw_op} {value!r}")
            position = PRIORITY_ORDER.index(value)
            chosen = PRIORITY_ORDER[:position] if raw_op == "less_than" else PRIORITY_ORDER[position + 1 :]
            if not chosen:
                raise Untranslatable(f"priority {raw_op} {value!r}: no priority matches")
            priorities = [active_profile().priority_map.get(priority) for priority in chosen]
            if not all(priorities):
                raise Untranslatable(f"priority {raw_op} {value!r}: a priority it covers is not mapped")
            return (target, "in", priorities), None

        mapped_value = self.translate_value(field, value)
        if field == "group_id" and mapped_value is None:
            raise Untranslatable(f"group_id {value!r} is not in the export")
        if field == "description_includes_word":
            if raw_op == "includes":
                op = "like"
            elif raw_op == "not_includes":
                op = "not like"
        if op in ("in", "not in") and not isinstance(mapped_value, list):
            # An "in" filter needs a list of values. With a single value its query would fail.
            raise Untranslatable(f"{field} {raw_op} {value!r}: not a list of values")
        return (target, op, mapped_value), None

    def _tags_filter(self, raw_op, value):
        """`_user_tags` holds the tags as text, so a tag matches by substring.

        A view has one filter per field, so it can filter on one tag only.
        """
        tags = [tag for tag in str(value or "").split() if tag]
        if raw_op not in ("includes", "not_includes") or len(tags) != 1:
            raise Untranslatable(f"tags {raw_op} {value!r}: a view filters on one tag at a time")
        return ("_user_tags", "like" if raw_op == "includes" else "not like", f"%{tags[0]}%"), None

    def _timespan(self, hours, raw_op, label):
        """(timespan, warning) for "less than *hours*". Raises Untranslatable for "greater than"."""
        from frappe.utils import get_timespan_date_range

        if raw_op != "less_than":
            raise Untranslatable(f"{label} {raw_op} {hours}h: no Helpdesk filter reaches back without limit")
        # Older Frappe versions lack the "last N days" timespans and return no range for them.
        known = {
            bucket_hours: timespan
            for bucket_hours, timespan in _HOURS_TIMESPAN_MAP.items()
            if get_timespan_date_range(timespan)
        }
        nearest = min(known, key=lambda bucket_hours: abs(bucket_hours - hours))
        timespan = known[nearest]
        return timespan, f"{label} {raw_op} {hours}h approximated as timespan {timespan!r}"

    def _status_age(self, field, raw_op, value):
        """Filter for the hours since a status.

        frappe_helpdesk_essentials records when the status last changed and when the ticket was solved. Stock
        Helpdesk records neither. Zendesk's NEW counts the hours since the ticket was created, whatever its status,
        so it needs no status timestamp.
        """
        if field != "NEW" and not targets.extended():
            raise Untranslatable(f"{field} {raw_op} {value}h: HD keeps no status timestamps")
        try:
            hours = int(value)
        except (TypeError, ValueError):
            raise Untranslatable(f"{field} {raw_op} {value!r}") from None
        if raw_op not in ("less_than", "greater_than"):
            raise Untranslatable(f"{field} {raw_op} {value}h: only less or greater than")
        if field == "NEW":
            timespan, warning = self._timespan(hours, raw_op, "hours since created")
            return ("creation", "timespan", timespan), warning
        timespan, warning = self._timespan(hours, raw_op, f"hours since {field.lower()}")
        if field == "SOLVED":
            return (targets.SOLVED_ON, "timespan", timespan), warning
        status = active_profile().status_map.get(field.lower(), (None,))[0]
        if not status:
            raise Untranslatable(f"{field}: no Helpdesk status")
        return [("status", "=", status), (targets.STATUS_CHANGED_ON, "timespan", timespan)], warning

    def _presence_filter(self, field, raw_op):
        """A filter for "*field* is present" or "not present", on the Helpdesk field it was migrated to."""
        if field.startswith("custom_fields_"):
            target = self._custom_field_target(field.removeprefix("custom_fields_"))
        elif field == "current_tags":
            target = "_user_tags"
        else:
            target = VIEW_CONDITION_FIELD_MAP.get(field)
            if not target:
                raise Untranslatable(f"{field} {raw_op}: no Helpdesk filter")
        if target == "_assign":
            # The `_assign` filter is built from its users: none means "unassigned".
            return ("_assign", "!=" if raw_op == "present" else "=", "")
        return (target, "is", PRESENCE_OPERATORS[raw_op])

    def _custom_field_target(self, field_id):
        """The HD Ticket field a Zendesk custom field was migrated to. Raises Untranslatable when it was not."""
        triage_field = targets.TRIAGE_SOURCE_FIELDS.get(self.ticket_field_keys.get(field_id))
        if triage_field:
            if not targets.extended():
                raise Untranslatable(f"AI triage filter: {targets.SKIP_REASON}")
            return triage_field
        target = active_profile().ticket_field_target(field_id)
        if not target:
            raise Untranslatable(f"custom field {field_id}: not migrated")
        return target

    def _custom_field_filter(self, field_id, raw_op, value):
        from zendesk_to_frappe_helpdesk.zendesk_migration.rule_translation import RuleTranslator
        from zendesk_to_frappe_helpdesk.zendesk_migration.rule_translation import (
            Untranslatable as RuleUntranslatable,
        )

        op = OPERATOR_TRANSLATION.get(raw_op)
        if op not in ("=", "!="):
            raise Untranslatable(f"custom field {field_id} {raw_op}")
        target = self._custom_field_target(field_id)
        if target in targets.TRIAGE_SOURCE_FIELDS.values():
            try:
                mapped = RuleTranslator._triage_value(target, value)
            except RuleUntranslatable as e:
                raise Untranslatable(str(e)) from e
            return (target, op, mapped), None
        if target == "ticket_type":
            return ("ticket_type", op, active_profile().ticket_type(value)), None
        return (target, op, custom_fields.ticket_value(self.ticket_fields.get(field_id), value)), None

    def merge_all(self, conds):
        """AND-merge the conditions on each field into one filter per field."""
        merged = {}
        for field, op, value in conds:
            if field not in merged:
                merged[field] = (op, value)
                continue
            prev_op, prev_value = merged[field]
            if (prev_op, prev_value) == (op, value):
                continue
            if "is" in (prev_op, op):
                # "Is set" adds nothing to a filter on a value, and anything else has no single filter.
                presence, other = (
                    ((prev_op, prev_value), (op, value)) if prev_op == "is" else ((op, value), (prev_op, prev_value))
                )
                if presence[1] == "set" and other[0] in POSITIVE_OPERATORS and "" not in _as_list(other[1]):
                    merged[field] = other
                    continue
                raise FilterConflict(f"{field}: cannot AND-merge {prev_op} {prev_value} and {op} {value}")
            if prev_op in POSITIVE_OPERATORS and op in POSITIVE_OPERATORS:
                prev_values = _as_list(prev_value)
                new_values = _as_list(value)
                intersect = [item for item in prev_values if item in new_values]
                if not intersect:
                    raise FilterConflict(f"{field}: AND of {prev_op}{prev_values} and {op}{new_values} is empty")
                merged[field] = ("in", intersect) if len(intersect) > 1 else ("=", intersect[0])
            elif prev_op in NEGATIVE_OPERATORS and op in NEGATIVE_OPERATORS:
                prev_values = _as_list(prev_value)
                new_values = _as_list(value)
                union = list(dict.fromkeys(prev_values + new_values))
                merged[field] = ("not in", union) if len(union) > 1 else ("!=", union[0])
            else:
                raise FilterConflict(f"{field}: cannot AND-merge {prev_op} and {op}")
        return merged

    def merge_any(self, conds):
        """OR-merge the conditions of an any-block. The flat filter dict can hold an OR within one field only."""
        if not conds:
            return {}
        fields = {field for field, _, _ in conds}
        if len(fields) != 1:
            raise FilterConflict(f"heterogeneous any[] across fields {fields}")
        field = next(iter(fields))
        ops = {op for _, op, _ in conds}
        if ops <= POSITIVE_OPERATORS:
            union = []
            for _, _, value in conds:
                for item in _as_list(value):
                    if item not in union:
                        union.append(item)
            return {field: ("in", union) if len(union) > 1 else ("=", union[0])}
        if ops <= NEGATIVE_OPERATORS:
            intersect = None
            for _, _, value in conds:
                values = _as_list(value)
                intersect = values if intersect is None else [item for item in intersect if item in values]
            if not intersect:
                raise FilterConflict(f"any[] negative intersection empty on {field}")
            return {field: ("not in", intersect) if len(intersect) > 1 else ("!=", intersect[0])}
        raise FilterConflict(f"any[] mixes positive and negative operators on {field}: {ops}")

    def _coerce_assign_entry(self, op, value):
        """Operator and value of an `_assign` filter.

        The field holds a JSON list of users, so a user matches by `like`. build_filters sends a condition on
        several users to manual review, so *value* names one user at most.
        """
        negate = op in NEGATIVE_OPERATORS
        assignees = [item for item in _as_list(value) if item not in ("", None)]
        if not assignees:
            return "is", ("set" if negate else "not set")
        return ("not like" if negate else "like"), f"%{assignees[0]}%"

    def serialize_filters(self, merged):
        filters = {}
        for field, (op, value) in merged.items():
            if field == "_assign":
                op, value = self._coerce_assign_entry(op, value)
            filters[field] = value if op == "=" else [op, value]
        return filters

    def build_filters(self, view):
        """Return (filters, reasons). filters is None when the view needs manual review."""
        try:
            return self._build_filters(view)
        except Untranslatable as e:
            return None, [str(e)]

    def _build_filters(self, view):
        reasons = []
        conditions = view.get("conditions") or {}
        all_parsed = []

        for condition in conditions.get("all") or []:
            parsed, warning = self.translate_condition(condition)
            if warning:
                reasons.append(f"all: {warning}")
            if parsed is not None:
                all_parsed.extend(parsed if isinstance(parsed, list) else [parsed])

        any_parsed = []
        for condition in conditions.get("any") or []:
            parsed, warning = self.translate_condition(condition)
            if warning:
                reasons.append(f"any: {warning}")
            if parsed is None or isinstance(parsed, list):
                # An always-true branch would make the whole any-block true. A branch of two filters cannot
                # be one term of the OR.
                raise Untranslatable(f"{condition.get('field')} in an any-block has no single filter")
            any_parsed.append(parsed)

        if len(any_parsed) == 1:
            all_parsed.append(any_parsed[0])
        elif len(any_parsed) > 1:
            # A view has one filter per field, so "user OR unassigned" and ORs across fields have no filter.
            if any(field == "_assign" and value in ("", None) for (field, _op, value) in any_parsed):
                raise Untranslatable("any-block: assignee OR unassigned has no Helpdesk filter")
            try:
                merged_any = self.merge_any(any_parsed)
            except FilterConflict as e:
                raise Untranslatable(f"any-block: {e}") from e
            for field, (op, value) in merged_any.items():
                all_parsed.append((field, op, value))

        try:
            all_merged = self.merge_all(all_parsed)
        except FilterConflict as e:
            return None, [*reasons, f"all[] conflict: {e}"]
        assign = all_merged.get("_assign")
        if assign and len([user for user in _as_list(assign[1]) if user not in ("", None)]) > 1:
            # `_assign` holds a JSON list, matched with `like`, and a view has one filter per field: "assignee is A
            # or B" and "assignee is neither A nor B" have no filter.
            return None, [*reasons, "assignee: a condition on several assignees has no Helpdesk filter"]

        return self.serialize_filters(all_merged), reasons

    def _validate_single_value(self, field, value):
        validator = FILTER_VALUE_VALIDATORS.get(field)
        if validator is None or value in (None, ""):
            return None
        if validator == "__status__":
            exists = frappe.db.exists("HD Ticket Status", {"name": value})
            return None if exists else f"status {value!r} not found in HD Ticket Status"
        if validator == "__user__":
            if value in _ASSIGN_LITERALS:
                return None
            exists = frappe.db.exists("User", value)
            return None if exists else f"user {value!r} not found"
        exists = frappe.db.exists(validator, value)
        return None if exists else f"{validator} {value!r} not found"

    def validate_filters(self, filters):
        issues = []
        for field, entry in filters.items():
            if isinstance(entry, list) and len(entry) == 2:
                op, filter_value = entry
                if op == "is":
                    continue  # "is set" or "is not set" names no value.
                if isinstance(filter_value, list):
                    values = filter_value
                elif isinstance(filter_value, str) and op in ("in", "not in"):
                    values = [item.strip() for item in filter_value.split(",") if item.strip()]
                else:
                    values = [filter_value]
            else:
                values = [entry]
            if field == "_assign" and isinstance(entry, list) and entry[0] in ("like", "not like"):
                # An assignee filter matches the user inside the `_assign` list, as %user%.
                values = [str(value).strip("%") for value in values]
            for value in values:
                issue = self._validate_single_value(field, value)
                if issue:
                    issues.append(issue)
        return issues

    def _map_column(self, item):
        column_id = str(item.get("id"))
        fieldname = VIEW_COLUMN_MAP.get(column_id) or active_profile().view_custom_columns.get(column_id)
        if not fieldname:
            return None
        defaults = HD_TICKET_COLUMN_DEFAULTS.get(fieldname, {"type": "Data", "width": "10rem"})
        return {"key": fieldname, "label": item.get("title") or fieldname, **defaults}

    def _status_column(self):
        return {"key": "status", "label": "Status", **HD_TICKET_COLUMN_DEFAULTS["status"]}

    def build_columns_and_rows(self, view):
        execution = view.get("execution") or {}
        columns = [column for column in (self._map_column(item) for item in execution.get("columns") or []) if column]

        # Every migrated view gets a Status column in third place, or last when it has fewer than two columns.
        if not any(column.get("key") == "status" for column in columns):
            columns.insert(min(2, len(columns)), self._status_column())

        # `rows` is a flat list of fieldnames that Helpdesk passes to frappe.get_list(fields=...). A dict
        # there would be read as a child-table spec.
        seen = set()
        rows = []
        for item in execution.get("fields") or []:
            mapped = self._map_column(item)
            if mapped and mapped["key"] not in seen:
                seen.add(mapped["key"])
                rows.append(mapped["key"])
        if "status" not in seen:
            rows.append("status")
        return columns, rows

    def build_order_by(self, view):
        execution = view.get("execution") or {}
        sort_key = execution.get("sort_by")
        fieldname = VIEW_SORT_MAP.get(sort_key)
        if not fieldname:
            return ""
        order = (execution.get("sort_order") or "asc").lower()
        if order not in {"asc", "desc"}:
            order = "asc"
        return f"{fieldname} {order}"

    def _build_access(self, view, warnings):
        """Who can see the view.

        Team restrictions need frappe_helpdesk_essentials. Without it, the view is imported private and the
        restriction is reported.
        """
        restriction = view.get("restriction")
        extended = targets.extended()
        no_team_restriction = {targets.VIEW_TEAM_RESTRICTED: 0, targets.VIEW_TEAMS: []} if extended else {}
        if restriction is None:
            return {"public": 1, **no_team_restriction}

        if restriction.get("type") == "Group":
            ids = restriction.get("ids") or ([restriction.get("id")] if restriction.get("id") else [])
            team_rows = []
            dropped = []
            for group_id in map(str, ids):
                team = self.group_id_map.get(group_id)
                if team:
                    team_rows.append({targets.VIEW_TEAM_FIELD: team})
                else:
                    dropped.append(group_id)
                    self.unmapped_group_ids.add(group_id)
            if dropped:
                warnings.append(f"restriction: {len(dropped)} group id(s) not in map, dropped: {dropped}")
            if not extended:
                teams = ", ".join(row[targets.VIEW_TEAM_FIELD] for row in team_rows)
                self.left_out(f"view {view.get('id')}: team restriction ({teams}): {targets.SKIP_REASON}")
                return {"public": 0}
            return {"public": 0, targets.VIEW_TEAM_RESTRICTED: 1, targets.VIEW_TEAMS: team_rows}

        # A personal view ("User" restriction) stays private to its owner.
        owner = {}
        if restriction.get("type") == "User":
            email = self.user_id_map.get(str(restriction.get("id")))
            if not email or not (email in getattr(self, "planned_users", ()) or frappe.db.exists("User", email)):
                raise Untranslatable(f"personal view of user {restriction.get('id')}, who is not on the site")
            owner = {"user": email}
        return {"public": 0, **owner, **no_team_restriction}

    def _disabled(self, view) -> dict:
        """Disable a view that is inactive in Zendesk.

        Without frappe_helpdesk_essentials, the view is imported enabled and reported.
        """
        inactive = not view.get("active", True)
        if targets.extended():
            return {targets.VIEW_DISABLED: int(inactive)}
        if inactive:
            self.left_out(f"view {view.get('id')}: disabled in Zendesk, imported enabled: {targets.SKIP_REASON}")
        return {}

    def migrate_view(self, view):
        label = clip(view.get("title") or view.get("raw_title") or f"Zendesk View {view.get('id')}")
        if not self.dry_run and frappe.db.exists(DOCTYPE, str(view.get("id"))):
            # Inserting a migrated view again would skip the view but add its team rows twice.
            return {"status": "exists", "label": label, "name": str(view.get("id"))}
        filters, reasons = self.build_filters(view)
        if filters is None:
            return {"status": "manual_review", "label": label, "id": view.get("id"), "reasons": reasons}

        validation_issues = self.validate_filters(filters)
        warnings = reasons + [f"invalid filter value: {issue}" for issue in validation_issues]

        try:
            access = self._build_access(view, warnings)
        except Untranslatable as e:
            return {"status": "manual_review", "label": label, "id": view.get("id"), "reasons": [str(e)]}
        columns, rows = self.build_columns_and_rows(view)
        payload = {
            "doctype": DOCTYPE,
            "name": str(view.get("id")),
            "label": label,
            "dt": DT,
            "type": "list",
            "route_name": "TicketsAgent",
            "filters": json.dumps(filters),
            "columns": json.dumps(columns),
            "rows": json.dumps(rows),
            "order_by": self.build_order_by(view),
            **self._disabled(view),
            **access,
        }

        if self.dry_run:
            return {"status": "dry_run", "label": label, "payload": payload, "warnings": warnings}

        doc = frappe.get_doc(payload)
        doc.flags.name_set = True
        doc.insert(ignore_permissions=True, ignore_if_duplicate=True)
        return {"status": "migrated", "label": label, "name": doc.name, "payload": payload, "warnings": warnings}

    def iter_views(self):
        start = self.start
        while True:
            page = list(self.get_data(start=start, limit=self.limit))
            yield from page
            if not self.limit or len(page) < self.limit:
                break
            start += self.limit

    def manual_review_reason(self, view) -> str | None:
        """Why the view is left for manual review, or None when it is migrated."""
        filters, reasons = self.build_filters(view)
        if filters is None:
            return "; ".join(reasons)
        try:
            self._build_access(view, [])
        except Untranslatable as e:
            return str(e)
        return None

    def migrate(self):
        views = list(self.iter_views())
        total = len(views)
        self._logger.info("Starting views migration: %s views%s", total, " (dry run)" if self.dry_run else "")

        self.unmapped_group_ids.clear()
        self._hd_status_order = []  # reload the site's statuses on each run

        manual = []
        warned = []

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating views...", total=total)
            for view in views:
                try:
                    result = self.migrate_view(view)
                except Exception as e:
                    self._logger.error("[HD View] Failed to migrate view '%s': %s", view.get("id"), e)
                    self.error_csv.add_row([view.get("id"), str(e), json.dumps(view, default=str)])
                    progress.update(task, advance=1)
                    continue

                if result["status"] == "manual_review":
                    manual.append(result)
                elif result.get("warnings"):
                    warned.append(result)
                progress.update(task, advance=1)

        if not self.dry_run:
            frappe.db.commit()  # nosemgrep

        self._logger.info(
            "Views migration complete: total=%d manual_review=%d (not created) warned=%d",
            total,
            len(manual),
            len(warned),
        )
        for result in manual:
            self._logger.info(
                "  [manual] (%s) %s: %s",
                result.get("id"),
                result["label"],
                "; ".join(result.get("reasons") or []),
            )
        for result in warned:
            self._logger.info("  [warn] %s: %s", result["label"], "; ".join(result.get("warnings") or []))
        if self.unmapped_group_ids:
            self._logger.warning(
                "%d group id(s) not found in the groups: views with such a condition went to manual review, and such a restriction group was dropped: %s",
                len(self.unmapped_group_ids),
                sorted(self.unmapped_group_ids),
            )
