import re
from collections import Counter, defaultdict

import frappe
from frappe.utils import convert_utc_to_system_timezone, get_datetime
from rich.progress import Progress

from zendesk_migrator.zendesk_migration.profile import active_profile
from zendesk_migrator.zendesk_migration.ticket.constant import PRIORITY_MAP, TICKET_TYPE_MAP
from zendesk_migrator.zendesk_migration.utils import ensure_ticket_type, sanitize_group_name, ticket_type_title

from .. import targets
from ..base import ZendeskMigrationBase

MACRO = targets.MACRO_FIELDS
MACRO_ACTION = targets.MACRO_ACTION_FIELDS

# Zendesk action field → macro action field
ACTION_FIELD_MAP = {
    "status": "status",
    "priority": "priority",
    "subject": "subject",
    "group_id": "agent_group",
    "assignee_id": "_assignee",
    "type": "ticket_type",
    # Zendesk's "add tags" is current_tags; "set tags" replaces every tag.
    "current_tags": "_add_tags",
    "set_tags": "_set_tags",
    "remove_tags": "_remove_tags",
    "follower": "_add_follower",
}

# Zendesk value → Helpdesk value mappings; statuses come from the profile (value_map)
VALUE_MAP = {
    "priority": {zd_priority: hd_priority for zd_priority, hd_priority in PRIORITY_MAP.items()},
    # Keyed by the Zendesk field, as macro_action looks it up.
    "type": {zd_type: hd_type for zd_type, hd_type in TICKET_TYPE_MAP.items()},
}


class MacroActionSkipped(Exception):
    pass


# Triage fields a macro may set (helpdesk_extended README: the confidences are read-only).
TRIAGE_MACRO_FIELDS = {"intent", "sub_intent", "sentiment", "language", "priority", "summary"}


def macro_name(zendesk_id) -> str:
    """Document name of a migrated macro, so a second run finds it instead of adding a copy."""
    return ZendeskMigrationBase.deterministic_name("macro", zendesk_id)


def migrated_macro_ids(ids) -> set[str]:
    """Which Zendesk macro ids the site already has: by name, or by the "[Zendesk ID: n]" that macros
    migrated before they had stable names carry in their description."""
    ids = {str(i) for i in ids}
    names = {macro_name(i): i for i in ids}
    found = {names[n] for n in frappe.get_all(targets.MACRO, {"name": ["in", list(names) or [""]]}, pluck="name")}
    for description in frappe.get_all(
        targets.MACRO, {MACRO["description"]: ["like", "%[Zendesk ID: %"]}, pluck=MACRO["description"]
    ):
        found.update(i for i in re.findall(r"\[Zendesk ID: (\d+)\]", description or "") if i in ids)
    return found


def value_map(field: str) -> dict | None:
    """Zendesk value -> Helpdesk value for a macro action field, or None when the value is kept."""
    if field == "status":
        return {zd_status: hd_status for zd_status, (hd_status, _) in active_profile().status_map.items()}
    return VALUE_MAP.get(field)


# Fields to skip (logged but not mapped)
SKIP_FIELDS = {
    "comment_value",
    "comment_value_html",
    "custom_status_id",
}

# Jinja variable replacements: zendesk pattern → frappe replacement
JINJA_MAP = [
    (r"\{\{\s*ticket\.requester\.first_name\s*\}\}", "{{ requester.first_name }}"),
    (r"\{\{\s*ticket\.requester\.last_name\s*\}\}", "{{ requester.last_name }}"),
    (r"\{\{\s*ticket\.requester\.name\s*\}\}", "{{ requester.full_name }}"),
    (r"\{\{\s*ticket\.requester\.email\s*\}\}", "{{ requester.email }}"),
    (r"\{\{\s*ticket\.requester\.phone\s*\}\}", "{{ requester.phone }}"),
    (r"\{\{\s*ticket\.requester\.language\s*\}\}", "{{ requester.language }}"),
    (r"\{\{\s*ticket\.assignee\.first_name\s*\}\}", "{{ current_user.first_name }}"),
    (r"\{\{\s*ticket\.organization\.name\s*\}\}", "{{ customer.customer_name }}"),
    (r"\{\{\s*ticket\.organization\.details\s*\}\}", "{{ customer.domain }}"),
    (r"\{\{\s*ticket\.group\.name\s*\}\}", "{{ ticket.agent_group }}"),
    (r"\{\{\s*ticket\.subject\s*\}\}", "{{ ticket.subject }}"),
    (r"\{\{\s*ticket\.status\s*\}\}", "{{ ticket.status }}"),
    (r"\{\{\s*current_user\.first_name\s*\}\}", "{{ current_user.first_name }}"),
    (r"\{\{\s*current_user\.name\s*\}\}", "{{ current_user.full_name }}"),
    (r"\{\{\s*current_user\.email\s*\}\}", "{{ current_user.email }}"),
    (r"\{\{\s*current_user\.phone\s*\}\}", "{{ current_user.phone }}"),
    (r"\{\{\s*satisfaction\.current_rating\s*\}\}", "{{ ticket.feedback_rating }}"),
    (r"\{\{\s*satisfaction\.current_comment\s*\}\}", "{{ ticket.feedback_extra }}"),
]

# Catch-all for unmapped Zendesk Jinja variables
UNMAPPED_JINJA_RE = re.compile(r"\{\{[^}]+\}\}")


def convert_jinja_variables(html):
    """Replace Zendesk Jinja variables with Frappe equivalents."""
    if not html:
        return html, 0, 0, []

    replaced = 0
    unmapped = 0
    unmapped_tokens = []

    for pattern, replacement in JINJA_MAP:
        html, count = re.subn(pattern, replacement, html)
        replaced += count

    def _mark_unmapped(match):
        nonlocal unmapped
        # Skip if it's already a mapped Frappe variable (spacing: "{{ var }}")
        val = match.group(0)
        if val.startswith("{{ ") and val.endswith(" }}"):
            return val
        unmapped += 1
        unmapped_tokens.append(val)
        return f"<!-- UNMAPPED: {val} -->"

    html = UNMAPPED_JINJA_RE.sub(_mark_unmapped, html)

    return html, replaced, unmapped, unmapped_tokens


def _preview(value, limit=150):
    """Compact value for human-readable diagnostics."""
    if value is None:
        return "None"
    text = str(value).replace("\n", " ").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."


def parse_restriction(restriction):
    """Convert a Zendesk restriction to the macro's available_for value."""
    if restriction is None:
        return "Global", False
    rtype = restriction.get("type")
    id = str(restriction.get("id"))
    ids = restriction.get("ids", [])
    ids = [str(i) for i in ids]
    ids = list(dict.fromkeys([*ids, id]))  # Combine and deduplicate, keeping the order

    if rtype == "User":
        return "Personal", ids
    if rtype == "Group":
        return "Team", ids
    return "Global", False


PARENT_FIELDS = [
    "name",
    "creation",
    "modified",
    "modified_by",
    "owner",
    "docstatus",
    *(MACRO[k] for k in ("title", "description", "available_for", "has_response", "response_type", "response")),
]
CHILD_FIELDS = [
    "name",
    "creation",
    "modified",
    "modified_by",
    "owner",
    "docstatus",
    "parent",
    "parentfield",
    "parenttype",
    "idx",
    *MACRO_ACTION.values(),
]


class MacrosMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "zendesk_macros")
        kwargs.setdefault("group_collection_name", "zendesk_groups")
        kwargs.setdefault("group_id_map", {})
        kwargs.setdefault("user_id_map", {})
        kwargs.setdefault("user_collection_name", "zendesk_incremental_users")
        kwargs.setdefault("ticket_fields_collection_name", "zendesk_ticket_fields")
        self._hash_pool_size = 50000  # Pre-generate a pool of hashes to use for record names, to avoid expensive generation during migration
        super().__init__(targets.MACRO, **kwargs)
        self._prefetch_group_ids()
        self._prefetch_users()
        self._prefetch_ticket_field_keys()

    def _prefetch_ticket_field_keys(self):
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id, key FROM {}").format(sql.Identifier(self.ticket_fields_collection_name)))
            self.ticket_field_keys = {str(row[0]): row[1] for row in cursor.fetchall()}

    def _prefetch_group_ids(self):
        self._logger.info("Prefetching group IDs for macro team mapping...")
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id, name FROM {}").format(sql.Identifier(self.group_collection_name)))
            self.group_id_map = {str(row[0]): sanitize_group_name(row[1]) for row in cursor.fetchall()}

    def macro_action(self, field: str, value) -> tuple[str, str]:
        """(field, value) of the macro action row for one Zendesk macro action, in the format of
        helpdesk_extended's macros (README, data contract section 3); raises MacroActionSkipped."""
        action_field, action_value = self._macro_action(field, value)
        if action_field == "ticket_type":
            ensure_ticket_type(action_value, self.dry_run)
        return action_field, action_value

    def _macro_action(self, field: str, value) -> tuple[str, str]:
        if field.startswith("custom_fields_"):
            return self._custom_field_action(field.removeprefix("custom_fields_"), value)
        action_field = ACTION_FIELD_MAP.get(field)
        if not action_field:
            raise MacroActionSkipped("Skipped because field is not mapped in ACTION_FIELD_MAP.")
        text = str(value) if value is not None else ""
        if field in ("current_tags", "set_tags", "remove_tags"):
            # One row per field, the tags comma-separated.
            return action_field, ",".join(t for t in text.split() if t)
        if field == "group_id":
            group = self.group_id_map.get(text)
            if not group:
                raise MacroActionSkipped(f"Skipped because group {text} is not in the export.")
            return action_field, group
        if field == "assignee_id":
            if text == "current_user":
                return action_field, "@me"  # whoever applies the macro
            return action_field, self._macro_user(text)
        if field == "follower":
            if text == "current_user":
                raise MacroActionSkipped("Skipped because a follower cannot be whoever applies the macro.")
            return action_field, self._macro_user(text)
        values = value_map(field)
        if values is not None:
            if text not in values:
                raise MacroActionSkipped(f"Skipped because {field} {text!r} has no Helpdesk value.")
            return action_field, values[text]
        return action_field, text

    def _macro_user(self, user_id: str) -> str:
        email = self.user_id_map.get(user_id)
        if not email or not frappe.db.exists("User", email):
            raise MacroActionSkipped(f"Skipped because user {user_id} is not on the site.")
        return email

    def _custom_field_action(self, field_id: str, value) -> tuple[str, str]:
        from zendesk_migrator.zendesk_migration.rule_translation import RuleTranslator, Untranslatable

        profile = active_profile()
        key = (self.ticket_field_keys or {}).get(field_id)
        triage_field = targets.TRIAGE_SOURCE_FIELDS.get(key)
        if triage_field:
            if not targets.extended():
                raise MacroActionSkipped(f"Skipped because AI triage needs helpdesk_extended: {targets.SKIP_REASON}.")
            if triage_field not in TRIAGE_MACRO_FIELDS:
                raise MacroActionSkipped(f"Skipped because macros cannot set the triage {triage_field}.")
            try:
                mapped = RuleTranslator._triage_value(triage_field, value)
            except Untranslatable as e:
                raise MacroActionSkipped(f"Skipped because {e}.") from e
            return f"_triage__{triage_field}", mapped
        target = profile.category_target(field_id)
        if target == "ticket_type":
            return "ticket_type", ticket_type_title(value)
        if target == "subcategory" and profile.subcategory_fields.get(field_id):
            return profile.subcategory_fields[field_id], ticket_type_title(value)
        raise MacroActionSkipped(f"Skipped because custom field {field_id} has no Helpdesk field.")

    def _prefetch_users(self):
        """Prefetch users to minimize source database calls during migration."""
        self._logger.info("Prefetching user IDs for macro owner...")
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id, email FROM {}").format(sql.Identifier(self.user_collection_name)))
            self.user_id_map = {str(row[0]): row[1] for row in cursor.fetchall()}

    def get_data(self, start: int | None = None, limit: int | None = None):
        _start = start if start is not None else self.start
        _limit = limit if limit is not None else self.limit

        yield from self._get_data_postgres(_start, _limit)

    def _get_data_postgres(self, start: int, limit: int | None):
        import json as _json

        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor

        select = sql.SQL("SELECT * FROM {}").format(sql.Identifier(self.collection_name))
        rows = self._pg_page("macros", select, start, limit, cursor_factory=RealDictCursor)

        for macro in rows:
            for field in ("actions", "restriction"):
                if isinstance(macro.get(field), str):
                    macro[field] = _json.loads(macro[field])
            yield macro

    def transform_macro(self, macro):
        """Transform one Zendesk macro JSON row into the macro and its action rows.

        Returns:
            parent: Dict for the macro
            actions: List[dict] for its action rows
            stats: Counters + diagnostics metadata
        """
        zendesk_id = macro["id"]
        title = (macro.get("title") or macro.get("raw_title") or "Untitled")[:140]
        enabled = macro.get("active", True)
        creation = convert_utc_to_system_timezone(get_datetime(_v)) if (_v := macro.get("created_at")) else None
        modified = convert_utc_to_system_timezone(get_datetime(_v)) if (_v := macro.get("updated_at")) else None
        description = macro.get("description") or ""
        if description:
            description += "\n"
        description += f"[Zendesk ID: {zendesk_id}]"

        available_for, ids = parse_restriction(macro.get("restriction"))

        actions = []
        response_html = None
        response_type = "Communication"  # default: public
        stats = {"mapped": 0, "skipped": 0}
        skipped_actions = []

        for action in macro.get("actions", []):
            field = action.get("field", "")
            value = action.get("value")

            # Prefer HTML response over plain text when both are present
            if field == "comment_value_html":
                response_html = value
                stats["mapped"] += 1
                continue
            if field == "comment_value" and not response_html:
                response_html = value
                stats["mapped"] += 1
                continue
            if field == "comment_mode_is_public":
                response_type = "Communication" if value in (True, "true") else "Comment"
                stats["mapped"] += 1
                continue

            if field in SKIP_FIELDS:
                stats["skipped"] += 1
                if field == "comment_value":
                    reason = "Skipped because comment_value_html is already present and takes precedence."
                elif field == "custom_status_id":
                    reason = "Skipped because custom_status_id is Zendesk-specific and has no mapping."
                else:
                    reason = "Skipped by SKIP_FIELDS migration rule."
                skipped_actions.append({"field": field, "value_preview": _preview(value), "reason": reason})
                continue

            try:
                row = self.macro_action(field, value)
            except MacroActionSkipped as e:
                stats["skipped"] += 1
                skipped_actions.append({"field": field, "value_preview": _preview(value), "reason": str(e)})
                continue
            actions.append({MACRO_ACTION["field"]: row[0], MACRO_ACTION["value"]: row[1]})
            stats["mapped"] += 1

        jinja_replaced = 0
        jinja_unmapped = 0
        unmapped_jinja_tokens = []
        has_response = 0
        if response_html:
            has_response = 1
            response_html, jinja_replaced, jinja_unmapped, unmapped_jinja_tokens = convert_jinja_variables(
                response_html
            )

        parent = {
            MACRO["title"]: title,
            MACRO["description"]: description,
            MACRO["available_for"]: available_for,
            MACRO["has_response"]: has_response,
            MACRO["response_type"]: response_type if has_response else "Communication",
            MACRO["response"]: response_html or "",
            "restriction_ids": ids,
            MACRO["enabled"]: enabled,
            "creation": creation,
            "modified": modified,
        }

        return (
            parent,
            actions,
            {
                "active": macro.get("active", True),
                "mapped": stats["mapped"],
                "skipped": stats["skipped"],
                "jinja_replaced": jinja_replaced,
                "jinja_unmapped": jinja_unmapped,
                "available_for": available_for,
                "macro_id": zendesk_id,
                "macro_title": title,
                "skipped_actions": skipped_actions,
                "unmapped_jinja_tokens": unmapped_jinja_tokens,
            },
        )

    def migrate(self):
        if not targets.extended():
            self._logger.info("Macros skipped: %s.", targets.SKIP_REASON)
            return
        """Main migration entry point."""

        self._logger.info("Migrating macros from collection...")
        page_size = self.limit or 1000
        current_start = self.start
        from psycopg2 import sql as _sql

        with self.postgres_conn.cursor() as _cur:
            _cur.execute(_sql.SQL("SELECT COUNT(*) FROM {}").format(_sql.Identifier(self.collection_name)))
            collection_total = _cur.fetchone()[0]
        total = max(0, collection_total - self.start)

        if self.dry_run:
            self._logger.info("Performing a dry run. No changes will be made to the database.")

        self._logger.info("Starting migration of macros. Count {0}".format(total))

        skipped_by_field = Counter()
        skipped_reason_by_field = defaultdict(Counter)
        skipped_details = []
        unmapped_jinja_tokens_counter = Counter()
        unmapped_jinja_examples = defaultdict(list)

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating macros...", total=total)
            while True:
                macro_batch = []
                action_batch = []
                team_batch = []
                macros = list(self.get_data(start=current_start, limit=page_size))
                if not macros:
                    break
                migrated = migrated_macro_ids(m.get("id") for m in macros)
                for macro in macros:
                    if str(macro.get("id")) in migrated:
                        continue
                    parent, actions, stats = self.transform_macro(macro)

                    name = macro_name(macro.get("id"))
                    now = frappe.utils.now()
                    admin = frappe.session.user
                    restriction_ids = parent.pop("restriction_ids", [])

                    rtype = parent.get(MACRO["available_for"])
                    if rtype == "Personal":
                        # Personal macros are restricted by owner, so we set the restriction ID to the owner's user ID
                        owner = restriction_ids[0]
                        parent["owner"] = self.user_id_map.get(owner, admin)
                    elif rtype == "Team":
                        for group_id in restriction_ids:
                            group_name = self.group_id_map.get(group_id)
                            if group_name:
                                team_batch.append(
                                    {
                                        "name": self.deterministic_name("macro-team", name, group_name),
                                        "modified_by": admin,
                                        "owner": admin,
                                        "docstatus": 0,
                                        "doctype": targets.MACRO_TEAM,
                                        "parent": name,
                                        targets.MACRO_TEAM_FIELD: group_name,
                                        "parenttype": targets.MACRO,
                                        "parentfield": MACRO["teams"],
                                        "creation": parent.get("creation", now),
                                        "modified": parent.get("modified", now),
                                    }
                                )

                    macro_batch.append(
                        {
                            "name": name,
                            "creation": parent.get("creation", now),
                            "modified": parent.get("modified", now),
                            "modified_by": admin,
                            "owner": admin,
                            "docstatus": 0,
                            **parent,
                        }
                    )

                    for idx, action in enumerate(actions, start=1):
                        action_batch.append(
                            {
                                "name": self.deterministic_name("macro-action", name, idx),
                                "creation": parent.get("creation", now),
                                "modified": parent.get("modified", now),
                                "modified_by": admin,
                                "owner": admin,
                                "docstatus": 0,
                                "parent": name,
                                "parentfield": MACRO["actions"],
                                "parenttype": targets.MACRO,
                                "idx": idx,
                                **action,
                            }
                        )

                    for skipped in stats["skipped_actions"]:
                        skipped_by_field[skipped["field"]] += 1
                        skipped_reason_by_field[skipped["field"]][skipped["reason"]] += 1
                        skipped_details.append(
                            {
                                "macro_id": stats["macro_id"],
                                "macro_title": stats["macro_title"],
                                "field": skipped["field"],
                                "value_preview": skipped["value_preview"],
                                "reason": skipped["reason"],
                            }
                        )
                    for token in stats["unmapped_jinja_tokens"]:
                        unmapped_jinja_tokens_counter[token] += 1
                        example = f"{stats['macro_id']}::{stats['macro_title']}"
                        if example not in unmapped_jinja_examples[token]:
                            unmapped_jinja_examples[token].append(example)

                if macro_batch:
                    self.bulk_insert(macro_batch)

                if action_batch:
                    self.bulk_insert(action_batch, doctype=targets.MACRO_ACTION)

                if team_batch:
                    self.bulk_insert(team_batch, doctype=targets.MACRO_TEAM)

                if not self.dry_run:
                    frappe.db.commit()  # nosemgrep
                progress.update(task, advance=len(macros))
                current_start += page_size

        self._logger.info("Migration completed")
