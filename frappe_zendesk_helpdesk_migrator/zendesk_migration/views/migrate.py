"""Server-side Zendesk Views → HD View migration.

Reads the `zendesk_views` table (Postgres) via
`ZendeskMigrationBase` and writes HD View rows for `HD Ticket`.
"""

import json as _json

import frappe
from rich.progress import Progress

from frappe_zendesk_helpdesk_migrator.zendesk_migration import custom_fields, targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import active_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import RATING_MAP
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import sanitize_group_name, valid_email

from ..base import ZendeskMigrationBase

DOCTYPE = "HD View"
DT = "HD Ticket"


VIEW_CONDITION_FIELD_MAP = {
    "status": "status",
    "custom_status_id": "status",
    "priority": "priority",
    "type": "ticket_type",
    "group_id": "agent_group",
    # Helpdesk's assignment: the `_assign` JSON list on the ticket.
    "assignee_id": "_assign",
    "current_tags": "_user_tags",
    "updated_at": "modified",
    "satisfaction_score": "feedback_rating",
    "description_includes_word": "description",
}
# Hours-since-status conditions (e.g. SOLVED < 24). Only helpdesk_extended keeps status timestamps.
STATUS_AGE_CONDITION_FIELDS = {"NEW", "OPEN", "PENDING", "HOLD", "SOLVED", "CLOSED"}
# Conditions no HD Ticket filter expresses; a view using one goes to manual review.
NO_FILTER_CONDITION_FIELDS = {"due_at", "organization_id", "support_type"}
# Conditions every Helpdesk ticket meets (it has no AI agents), so leaving them out changes nothing.
ALWAYS_TRUE_CONDITIONS = {("support_type", "is", "human"), ("support_type", "is_not", "ai_agent")}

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
SKIP_COLUMN_IDS = {"custom_status_id", "due_date", "solved"}

VIEW_SORT_MAP = {
    "updated": "modified",
    "created": "creation",
    "assignee": "_assign",
    "ticket_id": "name",
    "updated_requester": "last_customer_response",
    "nice_id": "name",
}
SKIP_SORT = {"solved"}

OPERATOR_TRANSLATION = {
    "is": "=",
    "is_not": "!=",
    "less_than": "<",
    "greater_than": ">",
    "includes": "in",
    "not_includes": "not in",
}

# Maps Zendesk numeric hour values on `updated_at` to the closest Frappe
# timespan string. Tuple is (less_than_timespan, greater_than_timespan).
# Best-effort mapping for Zendesk numeric hour filters on `updated_at` to the
# closest Frappe `timespan` strings. Tuple is
# (less_than_timespan, greater_than_timespan).
_HOURS_TIMESPAN_MAP: dict[int, tuple[str, str]] = {
    24: ("today", "yesterday"),
    48: ("last week", "last week"),
    168: ("last week", "last month"),
    720: ("last month", "last 6 months"),
    4320: ("last 6 months", "last year"),
    8760: ("last year", "last year"),
}


# HD Ticket's own `default_list_data` widths/types — migrated views render
# with the same column sizing as the stock ticket list page.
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
    targets.SATISFACTION_OFFERED: {"type": "Data", "width": "10rem"},  # helpdesk_extended
}

# Filter-value validation: HD Ticket fieldname → (doctype / special marker).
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
    pass


class Untranslatable(Exception):
    """A condition that no HD filter can express without changing which tickets the view shows."""


def _as_list(v):
    return list(v) if isinstance(v, list) else [v]


class ViewsMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "zendesk_views")
        kwargs.setdefault("group_collection_name", "zendesk_groups")
        kwargs.setdefault("user_collection_name", "zendesk_incremental_users")
        kwargs.setdefault("ticket_fields_collection_name", "zendesk_ticket_fields")
        kwargs.setdefault("group_id_map", {})
        kwargs.setdefault("user_id_map", {})
        kwargs.setdefault("left_out_items", [])
        super().__init__("HD View", **kwargs)
        self.unmapped_group_ids: set[str] = set()
        self._hd_status_order: list[tuple[int, str]] = []
        self._prefetch_group_ids()
        self._prefetch_users()
        self._prefetch_ticket_field_keys()

    # ------------------------------------------------------------------
    # Prefetch / data iteration
    # ------------------------------------------------------------------

    def _prefetch_ticket_field_keys(self):
        with self.postgres_conn.cursor() as cursor:
            self.ticket_fields = custom_fields.definitions(cursor, self.ticket_fields_collection_name)
        self.ticket_field_keys = {fid: f["key"] for fid, f in self.ticket_fields.items()}

    def _prefetch_group_ids(self):
        self._logger.info("Prefetching group IDs for view team mapping...")
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id, name FROM {}").format(sql.Identifier(self.group_collection_name)))
            self.group_id_map = {str(row[0]): sanitize_group_name(row[1]) for row in cursor.fetchall()}

    def _prefetch_users(self):
        self._logger.info("Prefetching user IDs for view assignee mapping...")
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id, email FROM {}").format(sql.Identifier(self.user_collection_name)))
            self.user_id_map = {str(row[0]): row[1] if valid_email(row[1]) else None for row in cursor.fetchall()}

    def get_data(self, start: int | None = None, limit: int | None = None):
        _start = start if start is not None else self.start
        _limit = limit if limit is not None else self.limit

        yield from self._get_data_postgres(_start, _limit)

    def _get_data_postgres(self, start: int, limit: int | None):
        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor

        select = sql.SQL("SELECT * FROM {}").format(sql.Identifier(self.collection_name))
        rows = self._pg_page("views", select, start, limit, cursor_factory=RealDictCursor)

        for view in rows:
            for field in ("conditions", "execution", "restriction"):
                if isinstance(view.get(field), str):
                    view[field] = _json.loads(view[field])
            yield view

    # ------------------------------------------------------------------
    # HD Ticket Status ordering (live from DB)
    # ------------------------------------------------------------------

    def _load_hd_status_order(self):
        if self._hd_status_order:
            return self._hd_status_order
        rows = frappe.get_all(
            "HD Ticket Status",
            filters={"enabled": 1},
            fields=["name", "order"],
        )
        self._hd_status_order = sorted(
            ((int(r.get("order") or 0), r["name"]) for r in rows),
            key=lambda t: t[0],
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

    def _expand_status_range(self, raw_op, zd_value):
        return active_profile().status_range(raw_op, zd_value)

    # ------------------------------------------------------------------
    # Condition → filter translation
    # ------------------------------------------------------------------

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
        if zd_field == "current_tags":
            if isinstance(value, str):
                return ",".join(value.split())
            return value
        if zd_field == "description_includes_word":
            return f"%{value}%"
        if zd_field == "satisfaction_score":
            return RATING_MAP[value]
        return value

    def _translate_group_filter_value(self, value):
        """Map a Zendesk group_id condition value to an HD Team name.

        Returns the HD Team name string, "" for an explicit empty/unset
        value, "current_groups" for Zendesk's dynamic placeholder, or
        None when the ID cannot be resolved (triggers a skip + warning).
        """
        if value in (None, ""):
            return ""
        if str(value) == "current_groups":
            return "current_groups"
        zid = str(value)
        team_name = self.group_id_map.get(zid)
        if not team_name:
            self.unmapped_group_ids.add(zid)
            return None
        return team_name

    def translate_condition(self, c):
        """(filter, list of filters or None when always true, warning). A condition no filter can express
        raises Untranslatable:
        dropping it would widen the view, so the view goes to manual review instead."""
        field = c.get("field")
        if (field, c.get("operator"), c.get("value")) in ALWAYS_TRUE_CONDITIONS:
            return None, None
        if field in STATUS_AGE_CONDITION_FIELDS:
            return self._status_age(field, c.get("operator"), c.get("value"))
        if field == "group_id" and str(c.get("value")) == "current_groups":
            raise Untranslatable("group_id is current_groups: HD views have no 'my teams' filter")
        if field == "satisfaction_score" and c.get("value") not in RATING_MAP:
            raise Untranslatable(f"satisfaction_score {c.get('value')!r}: only good and bad have a rating")
        if field in NO_FILTER_CONDITION_FIELDS:
            raise Untranslatable(f"{field}: no Helpdesk filter")
        if field.startswith("custom_fields_"):
            return self._custom_field_filter(field.removeprefix("custom_fields_"), c.get("operator"), c.get("value"))
        if field == "current_tags":
            return self._tags_filter(c.get("operator"), c.get("value"))
        target = VIEW_CONDITION_FIELD_MAP.get(field)
        if not target:
            raise Untranslatable(f"{field}: no Helpdesk filter")
        raw_op = c.get("operator")
        op = OPERATOR_TRANSLATION.get(raw_op)
        if op is None:
            raise Untranslatable(f"operator {raw_op!r} on {field}")

        # updated_at with a numeric value means "hours since last update";
        # map both directions to the nearest timespan bucket as best effort.
        if field == "updated_at" and raw_op in ("less_than", "greater_than"):
            try:
                hours = int(c.get("value"))
            except (TypeError, ValueError):
                hours = None
            if hours is not None:
                timespan, warning = self._timespan(hours, raw_op, "updated_at")
                return (target, "timespan", timespan), warning

        # Status < / > — expand into an explicit HD-status `in` list using the
        # canonical Zendesk ordering. HD View's flat dict can't express < / >.
        if field in ("status", "custom_status_id") and raw_op in (
            "less_than",
            "greater_than",
            "less_than_equal",
            "greater_than_equal",
        ):
            expanded = self._expand_status_range(raw_op, c.get("value"))
            if not expanded:
                raise Untranslatable(f"status {raw_op} {c.get('value')!r}: no matching statuses")
            return (target, "in", expanded), None

        if field == "priority" and raw_op in ("less_than", "greater_than"):
            # A list in Zendesk's order: "<" on the priority link would compare the names as text.
            from frappe_zendesk_helpdesk_migrator.zendesk_migration.rule_translation import PRIORITY_ORDER

            value = c.get("value")
            if value not in PRIORITY_ORDER:
                raise Untranslatable(f"priority {raw_op} {value!r}")
            i = PRIORITY_ORDER.index(value)
            chosen = PRIORITY_ORDER[:i] if raw_op == "less_than" else PRIORITY_ORDER[i + 1 :]
            if not chosen:
                raise Untranslatable(f"priority {raw_op} {value!r}: no priority matches")
            return (target, "in", [active_profile().priority_map[p] for p in chosen]), None

        val = self.translate_value(field, c.get("value"))
        if field == "group_id" and val is None:
            raise Untranslatable(f"group_id {c.get('value')!r} is not in the export")
        if field == "description_includes_word":
            if raw_op == "includes":
                op = "like"
            elif raw_op == "not_includes":
                op = "not like"
        return (target, op, val), None

    def _tags_filter(self, raw_op, value):
        """`_user_tags` holds the tags as text, so a tag matches by substring; one filter per field means
        one tag per view."""
        tags = [t for t in str(value or "").split() if t]
        if raw_op not in ("includes", "not_includes") or len(tags) != 1:
            raise Untranslatable(f"tags {raw_op} {value!r}: a view filters on one tag at a time")
        return ("_user_tags", "like" if raw_op == "includes" else "not like", f"%{tags[0]}%"), None

    def _timespan(self, hours, raw_op, label):
        entry = _HOURS_TIMESPAN_MAP.get(hours)
        warning = None
        if entry is None:
            nearest = min(_HOURS_TIMESPAN_MAP, key=lambda k: abs(k - hours))
            entry = _HOURS_TIMESPAN_MAP[nearest]
            warning = f"{label} {raw_op} {hours}h approximated as nearest timespan bucket ({nearest}h)"
        return (entry[0] if raw_op == "less_than" else entry[1]), warning

    def _status_age(self, field, raw_op, value):
        """Hours since a status: helpdesk_extended keeps when the status last changed and when the ticket
        was solved; stock Helpdesk keeps neither."""
        if not targets.extended():
            raise Untranslatable(f"{field} {raw_op} {value}h: HD keeps no status timestamps")
        try:
            hours = int(value)
        except (TypeError, ValueError):
            raise Untranslatable(f"{field} {raw_op} {value!r}") from None
        if raw_op not in ("less_than", "greater_than"):
            raise Untranslatable(f"{field} {raw_op} {value}h: only less or greater than")
        timespan, warning = self._timespan(hours, raw_op, f"hours since {field.lower()}")
        if field == "SOLVED":
            return (targets.SOLVED_ON, "timespan", timespan), warning
        status = active_profile().status_map.get(field.lower(), (None,))[0]
        if not status:
            raise Untranslatable(f"{field}: no Helpdesk status")
        return [("status", "=", status), (targets.STATUS_CHANGED_ON, "timespan", timespan)], warning

    def _custom_field_filter(self, field_id, raw_op, value):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.rule_translation import RuleTranslator
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.rule_translation import (
            Untranslatable as RuleUntranslatable,
        )

        op = OPERATOR_TRANSLATION.get(raw_op)
        if op not in ("=", "!="):
            raise Untranslatable(f"custom field {field_id} {raw_op}")
        key = self.ticket_field_keys.get(field_id)
        triage_field = targets.TRIAGE_SOURCE_FIELDS.get(key)
        if triage_field:
            if not targets.extended():
                raise Untranslatable(f"AI triage filter: {targets.SKIP_REASON}")
            try:
                mapped = RuleTranslator._triage_value(triage_field, value)
            except RuleUntranslatable as e:
                raise Untranslatable(str(e)) from e
            return (f"_triage__{triage_field}", op, mapped), None
        profile = active_profile()
        target = profile.ticket_field_target(field_id)
        if target == "ticket_type":
            return ("ticket_type", op, profile.ticket_type(value)), None
        if target:
            return (target, op, custom_fields.ticket_value(self.ticket_fields.get(field_id), value)), None
        raise Untranslatable(f"custom field {field_id}: not migrated")

    # ------------------------------------------------------------------
    # Merge / serialize
    # ------------------------------------------------------------------

    def merge_all(self, conds):
        """AND-merge same-field conditions."""
        out = {}
        for field, op, val in conds:
            if field not in out:
                out[field] = (op, val)
                continue
            prev_op, prev_val = out[field]
            pos = {"=", "in"}
            neg = {"!=", "not in"}
            if prev_op in pos and op in pos:
                prev_vals = _as_list(prev_val)
                new_vals = _as_list(val)
                intersect = [v for v in prev_vals if v in new_vals]
                if not intersect:
                    raise FilterConflict(f"{field}: AND of {prev_op}{prev_vals} and {op}{new_vals} is empty")
                out[field] = ("in", intersect) if len(intersect) > 1 else ("=", intersect[0])
            elif prev_op in neg and op in neg:
                prev_vals = _as_list(prev_val)
                new_vals = _as_list(val)
                union = list(dict.fromkeys(prev_vals + new_vals))
                out[field] = ("not in", union) if len(union) > 1 else ("!=", union[0])
            else:
                raise FilterConflict(f"{field}: cannot AND-merge {prev_op} and {op}")
        return out

    def merge_any(self, conds):
        """OR across `any[]` must collapse to one field in the flat dict."""
        if not conds:
            return {}
        fields = {f for f, _, _ in conds}
        if len(fields) != 1:
            raise FilterConflict(f"heterogeneous any[] across fields {fields}")
        field = next(iter(fields))
        ops = {op for _, op, _ in conds}
        pos = {"=", "in"}
        neg = {"!=", "not in"}
        if ops <= pos:
            union = []
            for _, _, val in conds:
                for v in _as_list(val):
                    if v not in union:
                        union.append(v)
            return {field: ("in", union) if len(union) > 1 else ("=", union[0])}
        if ops <= neg:
            intersect = None
            for _, _, val in conds:
                vals = _as_list(val)
                intersect = vals if intersect is None else [v for v in intersect if v in vals]
            if not intersect:
                raise FilterConflict(f"any[] negative intersection empty on {field}")
            return {field: ("not in", intersect) if len(intersect) > 1 else ("!=", intersect[0])}
        raise FilterConflict(f"any[] mixes positive and negative operators on {field}: {ops}")

    def _coerce_assign_entry(self, op, val):
        """An `_assign` filter: the JSON list holds the user, so a user matches by `like`."""
        vals = _as_list(val)
        negate = op in {"!=", "not in"}
        real = [v for v in vals if v not in ("", None)]
        if not real:
            return "is", ("set" if negate else "not set")
        if len(real) == 1:
            return ("not like" if negate else "like"), f"%{real[0]}%"
        return ("not in" if negate else "in"), ",".join(real)

    def serialize_filters(self, merged):
        out = {}
        for field, (op, val) in merged.items():
            if field == "_assign":
                coerced = self._coerce_assign_entry(op, val)
                if coerced is None:
                    continue
                op, val = coerced
            out[field] = val if op == "=" else [op, val]
        return out

    def build_filters(self, view):
        """Return (filters, reasons); filters is None when the view needs manual review."""
        try:
            return self._build_filters(view)
        except Untranslatable as e:
            return None, [str(e)]

    def _build_filters(self, view):
        reasons = []
        conds = view.get("conditions") or {}
        all_parsed = []

        for c in conds.get("all") or []:
            parsed, warning = self.translate_condition(c)
            if warning:
                reasons.append(f"all: {warning}")
            if parsed is not None:
                all_parsed.extend(parsed if isinstance(parsed, list) else [parsed])

        any_block = conds.get("any") or []
        any_parsed = []
        for c in any_block:
            parsed, warning = self.translate_condition(c)
            if warning:
                reasons.append(f"any: {warning}")
            if parsed is None or isinstance(parsed, list):
                # An always-true branch makes the whole any-block true; two filters cannot share a branch.
                raise Untranslatable(f"{c.get('field')} in an any-block has no single filter")
            any_parsed.append(parsed)

        if len(any_parsed) == 1:
            all_parsed.append(any_parsed[0])
        elif len(any_parsed) > 1:
            # One filter slot per field: "user OR unassigned", or ORs across fields, have no filter.
            if any(f == "_assign" and v in ("", None) for (f, _op, v) in any_parsed):
                raise Untranslatable("any-block: assignee OR unassigned has no Helpdesk filter")
            try:
                merged_any = self.merge_any(any_parsed)
            except FilterConflict as e:
                raise Untranslatable(f"any-block: {e}") from e
            for field, (op, val) in merged_any.items():
                all_parsed.append((field, op, val))

        try:
            all_merged = self.merge_all(all_parsed)
        except FilterConflict as e:
            return None, [*reasons, f"all[] conflict: {e}"]

        return self.serialize_filters(all_merged), reasons

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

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
                op, val = entry
                if isinstance(val, list):
                    values = val
                elif isinstance(val, str) and op in ("in", "not in"):
                    values = [v.strip() for v in val.split(",") if v.strip()]
                else:
                    values = [val]
            else:
                values = [entry]
            for v in values:
                issue = self._validate_single_value(field, v)
                if issue:
                    issues.append(issue)
        return issues

    # ------------------------------------------------------------------
    # Columns / rows / order / access
    # ------------------------------------------------------------------

    def _map_column(self, item):
        zid = str(item.get("id"))
        if zid in SKIP_COLUMN_IDS:
            return None
        fn = VIEW_COLUMN_MAP.get(zid) or active_profile().view_custom_columns.get(zid)
        if not fn:
            return None
        defaults = HD_TICKET_COLUMN_DEFAULTS.get(fn, {"type": "Data", "width": "10rem"})
        return {"key": fn, "label": item.get("title") or fn, **defaults}

    def _status_column(self):
        defaults = HD_TICKET_COLUMN_DEFAULTS.get("status", {"type": "Select", "width": "8rem"})
        return {"key": "status", "label": "Status", **defaults}

    def build_columns_and_rows(self, view):
        exec_ = view.get("execution") or {}
        columns = [c for c in (self._map_column(i) for i in exec_.get("columns") or []) if c]

        # Every migrated view gets a Status column as the 3rd entry by
        # default (falls back to append when fewer than 2 columns exist).
        if not any(c.get("key") == "status" for c in columns):
            columns.insert(min(2, len(columns)), self._status_column())

        # `rows` is a flat list of fieldname strings — passed straight to
        # frappe.get_list(fields=...). Dicts get parsed as child-table specs.
        seen = set()
        rows = []
        for item in exec_.get("fields") or []:
            mapped = self._map_column(item)
            if mapped and mapped["key"] not in seen:
                seen.add(mapped["key"])
                rows.append(mapped["key"])
        if "status" not in seen:
            rows.append("status")
        return columns, rows

    def build_order_by(self, view):
        exec_ = view.get("execution") or {}
        zkey = exec_.get("sort_by")
        if not zkey or zkey in SKIP_SORT:
            return ""
        fieldname = VIEW_SORT_MAP.get(zkey)
        if not fieldname:
            return ""
        order = (exec_.get("sort_order") or "asc").lower()
        if order not in {"asc", "desc"}:
            order = "asc"
        return f"{fieldname} {order}"

    def _build_access(self, view, warnings):
        """Who sees the view. Team restrictions need helpdesk_extended; without it the view is
        imported private and the restriction reported."""
        restriction = view.get("restriction")
        extended = targets.extended()
        none = {targets.VIEW_TEAM_RESTRICTED: 0, targets.VIEW_TEAMS: []} if extended else {}
        if restriction is None:
            return {"public": 1, **none}

        if restriction.get("type") == "Group":
            ids = restriction.get("ids") or ([restriction.get("id")] if restriction.get("id") else [])
            rows = []
            dropped = []
            for gid in ids:
                zid = str(gid)
                team = self.group_id_map.get(zid)
                if team:
                    rows.append({targets.VIEW_TEAM_FIELD: team})
                else:
                    dropped.append(zid)
                    self.unmapped_group_ids.add(zid)
            if dropped:
                warnings.append(f"restriction: {len(dropped)} group id(s) not in map, dropped: {dropped}")
            if not extended:
                teams = ", ".join(r[targets.VIEW_TEAM_FIELD] for r in rows)
                self.left_out(f"view {view.get('id')}: team restriction ({teams}): {targets.SKIP_REASON}")
                return {"public": 0}
            return {"public": 0, targets.VIEW_TEAM_RESTRICTED: 1, targets.VIEW_TEAMS: rows}

        # A personal view ("User") stays private to its owner.
        owner = {}
        if restriction.get("type") == "User":
            email = self.user_id_map.get(str(restriction.get("id")))
            if not email or not frappe.db.exists("User", email):
                raise Untranslatable(f"personal view of user {restriction.get('id')}, who is not on the site")
            owner = {"user": email}
        return {"public": 0, **owner, **none}

    def _disabled(self, view) -> dict:
        """A view inactive in Zendesk is disabled with helpdesk_extended; without it, it is reported."""
        inactive = not view.get("active", True)
        if targets.extended():
            return {targets.VIEW_DISABLED: int(inactive)}
        if inactive:
            self.left_out(f"view {view.get('id')}: disabled in Zendesk, imported enabled: {targets.SKIP_REASON}")
        return {}

    def left_out(self, item: str):
        """Something the target cannot hold: logged once, and listed by `plan`."""
        if item not in self.left_out_items:
            self.left_out_items.append(item)
            self._logger.warning("Left out: %s", item)

    # ------------------------------------------------------------------
    # Per-view migrate
    # ------------------------------------------------------------------

    def migrate_view(self, view):
        label = view.get("title") or view.get("raw_title") or f"Zendesk View {view.get('id')}"
        if not self.dry_run and frappe.db.exists(DOCTYPE, str(view.get("id"))):
            # Already migrated: inserting it again would skip the view but add its team rows twice.
            return {"status": "exists", "label": label, "name": str(view.get("id"))}
        filters, reasons = self.build_filters(view)
        if filters is None:
            return {"status": "manual_review", "label": label, "id": view.get("id"), "reasons": reasons}

        validation_issues = self.validate_filters(filters)
        warnings = reasons + [f"invalid filter value: {i}" for i in validation_issues]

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
            "filters": _json.dumps(filters),
            "columns": _json.dumps(columns),
            "rows": _json.dumps(rows),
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

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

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
        self._logger.info(f"Starting views migration: {total} view(s) (dry_run={self.dry_run})")

        self.unmapped_group_ids.clear()
        self._hd_status_order = []  # refresh at start of each run

        manual = []
        warned = []

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating views...", total=total)
            for view in views:
                try:
                    result = self.migrate_view(view)
                except Exception as e:
                    self._logger.error("[HD View] Failed to migrate view '%s': %s", view.get("id"), e)
                    self.error_csv.add_row([view.get("id"), str(e), _json.dumps(view, default=str)])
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
        for r in manual:
            self._logger.info(
                "  [manual] (%s) %s: %s",
                r.get("id"),
                r["label"],
                "; ".join(r.get("reasons") or []),
            )
        for r in warned:
            self._logger.info("  [warn] %s: %s", r["label"], "; ".join(r.get("warnings") or []))
        if self.unmapped_group_ids:
            self._logger.warning(
                "%d group id(s) not found in groups collection — affected conditions were skipped: %s",
                len(self.unmapped_group_ids),
                sorted(self.unmapped_group_ids),
            )
