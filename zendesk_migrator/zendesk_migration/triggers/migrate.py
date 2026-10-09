import frappe
from frappe import db, json, parse_json, session
from frappe.utils import convert_utc_to_system_timezone, get_datetime
from frappe.utils.caching import redis_cache
from rich.progress import Progress

from zendesk_migrator.zendesk_migration.ticket.constant import (
    INTENT_CONFIDENCE_MAP,
    LANGUAGE_CONFIDENCE_MAP,
    PRIORITY_MAP,
    SENTIMENT_CONFIDENCE_MAP,
)
from zendesk_migrator.zendesk_migration.utils import (
    OPERATOR_MAP,
    TICKET_FIELD_MAP,
    sanitize_group_name,
    ticket_type_title,
)

from .. import targets
from ..base import ZendeskMigrationBase
from ..intent import IntentMigration
from ..profile import active_profile
from ..rule_translation import TRIGGER, RuleMigrationMixin

RULE = targets.RULE_FIELDS
ACTION = targets.ACTION_FIELDS


class TriggerMigration(RuleMigrationMixin, ZendeskMigrationBase):
    rule_context = TRIGGER
    action_doctype = targets.TRIGGER_ACTION

    def __init__(self, **kwargs):
        self._hash_pool_size = 50000
        kwargs.setdefault("collection_name", "zendesk_triggers")
        kwargs.setdefault("group_collection_name", "zendesk_groups")
        kwargs.setdefault("user_collection_name", "zendesk_incremental_users")
        kwargs.setdefault("ticket_fields_collection_name", "zendesk_ticket_fields")
        kwargs.setdefault("with_intent", False)
        # Migrated rules start disabled, so none fires on live tickets until someone turns it on
        # (`trigger activate` turns on the ones active in Zendesk); keep_active keeps Zendesk's state.
        kwargs.setdefault("keep_active", False)
        kwargs.setdefault("left_out_items", [])
        kwargs.setdefault("group_id_map", {})
        kwargs.setdefault("ticket_field_id_map", {})
        super().__init__(targets.TRIGGER, **kwargs)
        self._prefetch_group_ids()
        self._prefetch_ticket_field_ids()

    def get_data(self, start: int | None = None, limit: int | None = None):
        _start = start if start is not None else self.start
        _limit = limit if limit is not None else self.limit

        yield from self._get_data_postgres(_start, _limit)

    def _get_data_postgres(self, start: int, limit: int | None):
        import json as _json

        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor

        select = sql.SQL("SELECT * FROM {}").format(sql.Identifier(self.collection_name))
        rows = self._pg_page("triggers", select, start, limit, cursor_factory=RealDictCursor)

        for trigger in rows:
            for field in ("conditions", "actions"):
                if isinstance(trigger.get(field), str):
                    trigger[field] = _json.loads(trigger[field])
            yield {
                **trigger,
                "id": trigger.get("id"),
                "creation": trigger.get("created_at"),
                "modified": trigger.get("updated_at"),
            }

    def migrate(self):
        if not targets.extended():
            self._logger.info("Triggers skipped: %s.", targets.SKIP_REASON)
            return
        if self.with_intent:
            intent = IntentMigration()
            intent.run()

        # Get count for progress bar
        from psycopg2 import sql as _sql

        with self.postgres_conn.cursor() as _cur:
            _cur.execute(_sql.SQL("SELECT COUNT(*) FROM {}").format(_sql.Identifier(self.collection_name)))
            total_triggers = _cur.fetchone()[0]
        page_size = self.limit or 1000
        current_start = self.start
        # Adjust total count for progress bar based on start and limit
        if self.start:
            total_triggers = max(0, total_triggers - self.start)
        if self.limit and self.limit < total_triggers:
            total_triggers = self.limit

        if self.dry_run:
            self._logger.info("Performing a dry run. No changes will be made to the database.")

        self._logger.info("Starting migration of triggers. Count {0}".format(total_triggers))

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating triggers...", total=total_triggers)

            while True:
                batch = []
                action_batch = []
                data = self.get_data(start=current_start, limit=page_size)

                seen = 0
                for doc in data:
                    seen += 1
                    translated = self.translate_rule(doc)
                    if translated is None:
                        continue
                    meet_all, meet_any, actions = translated
                    frappe_doc = {
                        "doctype": self.doctype,
                        RULE["trigger_name"]: doc.get("title"),
                        "name": doc.get("id"),
                        "creation": convert_utc_to_system_timezone(get_datetime(_v))
                        if (_v := doc.get("creation"))
                        else None,
                        "modified": convert_utc_to_system_timezone(get_datetime(_v))
                        if (_v := doc.get("modified"))
                        else None,
                        "modified_by": session.user,
                        "owner": session.user,
                        "docstatus": 0,
                        RULE["description"]: doc.get("description"),
                        RULE["disabled"]: not (self.keep_active and doc.get("active")),
                        RULE["category"]: str(doc.get("category_id")),
                        RULE["order"]: doc.get("position"),
                        RULE["meet_all"]: json.dumps(meet_all),
                        RULE["meet_any"]: json.dumps(meet_any),
                    }
                    batch.append(frappe_doc)
                    action_batch.extend(self.action_rows(doc.get("id"), actions))

                if not seen:
                    break

                self.bulk_insert(batch)
                self.bulk_insert(action_batch, doctype=targets.TRIGGER_ACTION)
                db.commit()  # nosemgrep
                progress.update(task, advance=len(batch))
                current_start += page_size

    def _prefetch_group_ids(self):
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id, name FROM {}").format(sql.Identifier(self.group_collection_name)))
            self.group_id_map = {str(row[0]): sanitize_group_name(row[1]) for row in cursor.fetchall()}

    def _prefetch_ticket_field_ids(self):
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(
                sql.SQL("SELECT id, key, title FROM {}").format(sql.Identifier(self.ticket_fields_collection_name))
            )
            columns = [desc[0] for desc in cursor.description]
            self.ticket_field_id_map = {str(row[0]): dict(zip(columns, row, strict=False)) for row in cursor.fetchall()}

    @redis_cache
    def get_assignee_name(self, assignee_id: str):
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(
                sql.SQL("SELECT email FROM {} WHERE id = %s").format(sql.Identifier(self.user_collection_name)),
                [assignee_id],
            )
            row = cursor.fetchone()
            if not row:
                self._logger.warning(f"No user found in postgres for assignee_id: {assignee_id}")
                return ""
            return db.get_value("User", {"email": row[0]}, "name") or ""


def activate_triggers(conn_owner: "ZendeskMigrationBase") -> list[str]:
    """Turn on the migrated triggers that are active in Zendesk; return their names."""
    from psycopg2 import sql

    with conn_owner.postgres_conn.cursor() as cursor:
        cursor.execute(sql.SQL("SELECT id FROM {} WHERE active").format(sql.Identifier(conn_owner.collection_name)))
        active = [str(row[0]) for row in cursor.fetchall()]
    names = frappe.get_all(targets.TRIGGER, {"name": ["in", active or [""]], RULE["disabled"]: 1}, pluck="name")
    if names:
        frappe.db.sql(  # nosemgrep
            f"UPDATE `tab{targets.TRIGGER}` SET `{RULE['disabled']}` = 0 WHERE name IN %(names)s",
            {"names": tuple(names)},
        )
        frappe.db.commit()  # nosemgrep
    return names
