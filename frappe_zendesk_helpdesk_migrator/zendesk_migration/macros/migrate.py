import json
import re

import frappe
from frappe.utils import convert_utc_to_system_timezone, get_datetime
from rich.progress import Progress

from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import active_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import (
    ensure_ticket_type,
    team_names,
    valid_email,
)

from .. import custom_fields, targets
from ..base import ZendeskMigrationBase

MACRO = targets.MACRO_FIELDS
MACRO_ACTION = targets.MACRO_ACTION_FIELDS

# Zendesk action field -> macro action field.
ACTION_FIELD_MAP = {
    "status": "status",
    "priority": "priority",
    "subject": "subject",
    "group_id": "agent_group",
    "assignee_id": "_assignee",
    "type": "ticket_type",
    # Zendesk's "add tags" action is current_tags. Its "set tags" action replaces every tag.
    "current_tags": "_add_tags",
    "set_tags": "_set_tags",
    "remove_tags": "_remove_tags",
    "follower": "_add_follower",
}


class MacroActionSkipped(Exception):
    pass


def macro_name(zendesk_id) -> str:
    """Document name of a migrated macro, so a second run finds it instead of adding a copy."""
    return ZendeskMigrationBase.deterministic_name("macro", zendesk_id)


def migrated_macro_ids(ids) -> set[str]:
    """The Zendesk macro ids the site already has.

    A macro is found by its document name, or by the "[Zendesk ID: n]" marker in its description.
    """
    ids = {str(macro_id) for macro_id in ids}
    id_by_name = {macro_name(macro_id): macro_id for macro_id in ids}
    found = {
        id_by_name[name]
        for name in frappe.get_all(targets.MACRO, {"name": ["in", list(id_by_name) or [""]]}, pluck="name")
    }
    for description in frappe.get_all(
        targets.MACRO, {MACRO["description"]: ["like", "%[Zendesk ID: %"]}, pluck=MACRO["description"]
    ):
        found.update(
            macro_id for macro_id in re.findall(r"\[Zendesk ID: (\d+)\]", description or "") if macro_id in ids
        )
    return found


def value_map(field: str) -> dict | None:
    """Zendesk value -> Helpdesk value for a macro action field, or None when the value is kept."""
    if field == "status":
        return {zd_status: hd_status for zd_status, (hd_status, _) in active_profile().status_map.items()}
    if field == "priority":
        return active_profile().priority_map
    if field == "type":
        return active_profile().type_map
    return None


# Zendesk action fields that are skipped and reported.
SKIP_FIELDS = {
    "comment_value",
    "custom_status_id",
}

# Zendesk placeholder pattern -> Helpdesk Jinja variable.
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
    (r"\{\{\s*ticket\.title\s*\}\}", "{{ ticket.subject }}"),
    (r"\{\{\s*ticket\.id\s*\}\}", "{{ ticket.name }}"),
    (r"\{\{\s*ticket\.description\s*\}\}", "{{ ticket.description }}"),
    (r"\{\{\s*ticket\.status\s*\}\}", "{{ ticket.status }}"),
    (r"\{\{\s*current_user\.first_name\s*\}\}", "{{ current_user.first_name }}"),
    (r"\{\{\s*current_user\.name\s*\}\}", "{{ current_user.full_name }}"),
    (r"\{\{\s*current_user\.email\s*\}\}", "{{ current_user.email }}"),
    (r"\{\{\s*current_user\.phone\s*\}\}", "{{ current_user.phone }}"),
    (r"\{\{\s*satisfaction\.current_rating\s*\}\}", "{{ ticket.feedback_rating }}"),
    (r"\{\{\s*satisfaction\.current_comment\s*\}\}", "{{ ticket.feedback_extra }}"),
]

# Any placeholder, to find the ones JINJA_MAP does not cover.
UNMAPPED_JINJA_RE = re.compile(r"\{\{[^}]+\}\}")
# The variables JINJA_MAP writes. Any other placeholder is unmapped.
MAPPED_JINJA = {replacement for _pattern, replacement in JINJA_MAP}


def convert_jinja_variables(html):
    """Replace Zendesk placeholders with Helpdesk Jinja variables.

    Returns (html, replaced count, unmapped count, unmapped placeholders). An unmapped placeholder is
    wrapped in an HTML comment.
    """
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
        token = match.group(0)
        if token in MAPPED_JINJA:
            return token
        unmapped += 1
        unmapped_tokens.append(token)
        return f"<!-- UNMAPPED: {token} -->"

    html = UNMAPPED_JINJA_RE.sub(_mark_unmapped, html)

    return html, replaced, unmapped, unmapped_tokens


def _preview(value, limit=150):
    """A value as one short line of text, for diagnostics."""
    if value is None:
        return "None"
    text = str(value).replace("\n", " ").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."


def parse_restriction(restriction):
    """Return (available_for, restriction ids) of a Zendesk restriction. The ids are False for a global macro."""
    if restriction is None:
        return "Global", False
    restriction_type = restriction.get("type")
    restriction_id = str(restriction.get("id"))
    ids = [str(item) for item in restriction.get("ids", [])]
    ids = list(dict.fromkeys([*ids, restriction_id]))  # both id and ids, deduplicated, in order

    if restriction_type == "User":
        return "Personal", ids
    if restriction_type == "Group":
        return "Team", ids
    return "Global", False


class MacrosMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "zendesk_macros")
        kwargs.setdefault("group_collection_name", "zendesk_groups")
        kwargs.setdefault("user_collection_name", "zendesk_incremental_users")
        kwargs.setdefault("ticket_fields_collection_name", "zendesk_ticket_fields")
        super().__init__(targets.MACRO, **kwargs)
        self._prefetch_group_ids()
        self._prefetch_users()
        self._prefetch_ticket_field_keys()

    def _prefetch_ticket_field_keys(self):
        with self.postgres_conn.cursor() as cursor:
            self.ticket_fields = custom_fields.definitions(cursor, self.ticket_fields_collection_name)
        self.ticket_field_keys = {field_id: field["key"] for field_id, field in self.ticket_fields.items()}

    def _prefetch_group_ids(self):
        self._logger.info("Prefetching group IDs for macro team mapping...")
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id, name FROM {}").format(sql.Identifier(self.group_collection_name)))
            self.group_id_map = team_names(cursor.fetchall())

    def macro_action(self, field: str, value) -> tuple[str, str]:
        """Return (field, value) of the macro action row for one Zendesk macro action.

        The row follows helpdesk_extended's macro format (its README, data contract section 3). Raises
        MacroActionSkipped when the action has no equivalent.
        """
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
            # One row per field, with the tags comma-separated.
            return action_field, ",".join(tag for tag in text.split() if tag)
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
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.rule_translation import RuleTranslator, Untranslatable

        profile = active_profile()
        key = (self.ticket_field_keys or {}).get(field_id)
        triage_field = targets.TRIAGE_SOURCE_FIELDS.get(key)
        if triage_field:
            if not targets.extended():
                raise MacroActionSkipped(f"Skipped because AI triage needs helpdesk_extended: {targets.SKIP_REASON}.")
            if triage_field not in targets.TRIAGE_SETTABLE:
                raise MacroActionSkipped(f"Skipped because macros cannot set the triage {triage_field}.")
            try:
                mapped = RuleTranslator._triage_value(triage_field, value)
            except Untranslatable as e:
                raise MacroActionSkipped(f"Skipped because {e}.") from e
            return triage_field, mapped
        target = profile.ticket_field_target(field_id)
        if target == "ticket_type":
            return "ticket_type", profile.ticket_type(value)
        if target:
            return target, custom_fields.ticket_value(self.ticket_fields.get(field_id), value)
        raise MacroActionSkipped(f"Skipped because custom field {field_id} is not migrated.")

    def _prefetch_users(self):
        """Load every user's email once, so the migration makes no per-macro source queries."""
        self._logger.info("Prefetching user IDs for macro owner...")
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
        rows = self._pg_page("macros", select, start, limit, cursor_factory=RealDictCursor)

        for macro in rows:
            for field in ("actions", "restriction"):
                if isinstance(macro.get(field), str):
                    macro[field] = json.loads(macro[field])
            yield macro

    def transform_macro(self, macro):
        """Transform one Zendesk macro row into the macro and its action rows.

        Returns:
            parent: Dict for the macro
            actions: List[dict] for its action rows
            stats: Counters + diagnostics metadata
        """
        zendesk_id = macro["id"]
        title = (macro.get("title") or macro.get("raw_title") or "Untitled")[:140]
        enabled = macro.get("active", True)
        created_at = macro.get("created_at")
        updated_at = macro.get("updated_at")
        creation = convert_utc_to_system_timezone(get_datetime(created_at)) if created_at else None
        modified = convert_utc_to_system_timezone(get_datetime(updated_at)) if updated_at else None
        description = macro.get("description") or ""
        if description:
            description += "\n"
        description += f"[Zendesk ID: {zendesk_id}]"

        available_for, ids = parse_restriction(macro.get("restriction"))

        actions = []
        response_html = None
        response_type = "Communication"  # a public reply
        stats = {"mapped": 0, "skipped": 0}
        skipped_actions = []

        for action in macro.get("actions", []):
            field = action.get("field", "")
            value = action.get("value")

            # The HTML response wins over the plain-text one when both are present.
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
                else:
                    reason = "Skipped because custom_status_id is Zendesk-specific and has no mapping."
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

    def report_partial(self, stats: dict):
        """Log the actions and placeholders of a macro that Helpdesk cannot hold. The macro is imported without them."""
        for skipped in stats["skipped_actions"]:
            self._logger.warning(
                "Macro %s %r: action %s (%s) left out: %s",
                stats["macro_id"],
                stats["macro_title"],
                skipped["field"],
                skipped["value_preview"],
                skipped["reason"],
            )
        if stats["unmapped_jinja_tokens"]:
            self._logger.warning(
                "Macro %s %r: placeholders with no Helpdesk variable, kept as HTML comments: %s",
                stats["macro_id"],
                stats["macro_title"],
                ", ".join(stats["unmapped_jinja_tokens"]),
            )

    def migrate(self):
        """Main migration entry point."""
        if not targets.extended():
            self._logger.info("Macros skipped: %s.", targets.SKIP_REASON)
            return

        self._logger.info("Migrating macros from collection...")
        page_size = self.limit or 1000
        current_start = self.start
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(self.collection_name)))
            collection_total = cursor.fetchone()[0]
        total = max(0, collection_total - self.start)

        if self.dry_run:
            self._logger.info("Performing a dry run. No changes will be made to the database.")

        self._logger.info("Starting migration of macros. Count {0}".format(total))

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating macros...", total=total)
            while True:
                macro_batch = []
                action_batch = []
                team_batch = []
                macros = list(self.get_data(start=current_start, limit=page_size))
                if not macros:
                    break
                migrated = migrated_macro_ids(macro.get("id") for macro in macros)
                for macro in macros:
                    if str(macro.get("id")) in migrated:
                        continue
                    parent, actions, stats = self.transform_macro(macro)
                    self.report_partial(stats)

                    name = macro_name(macro.get("id"))
                    now = frappe.utils.now()
                    admin = frappe.session.user
                    restriction_ids = parent.pop("restriction_ids", [])

                    available_for = parent.get(MACRO["available_for"])
                    if available_for == "Personal":
                        # A personal macro belongs to the user its restriction names.
                        owner_id = restriction_ids[0]
                        parent["owner"] = self.user_id_map.get(owner_id) or admin
                    elif available_for == "Team":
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
