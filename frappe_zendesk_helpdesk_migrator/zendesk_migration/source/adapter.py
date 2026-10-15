"""The client's tables and columns, under the names the migrator reads.

The migrator's queries use Zendesk's own names: the tables Airbyte's Zendesk connector writes and
Zendesk's API field names. An export with other names is mapped in the profile's `source`:

    source:
      tables: {tickets: zd_tickets}          # entity -> the client's table; "" when the export has none
      columns: {tickets: {subject: title}}   # entity -> {Zendesk field: the client's column, or null}

On each connection, every entity whose table or columns differ gets a temporary view under the
standard name, which the session finds before any table of that name. So the steps' queries stay as
they are, and an export that already uses the standard names gets no view at all. A field the table
lacks reads as NULL, and an entity with no table reads as empty.
"""

from dataclasses import dataclass

from psycopg2 import sql


@dataclass(frozen=True)
class Entity:
    table: str  # the standard table name
    fields: dict  # Zendesk field -> Postgres type, for every field a step reads
    required: tuple = ()  # fields the migration cannot do without
    needed: bool = False  # the migration cannot run without the table


ENTITIES = {
    "tickets": Entity(
        "zendesk_incremental_tickets",
        {
            "id": "bigint",
            "subject": "text",
            "description": "text",
            "status": "text",
            "custom_status_id": "bigint",
            "priority": "text",
            "type": "text",
            "requester_id": "bigint",
            "submitter_id": "bigint",
            "assignee_id": "bigint",
            "group_id": "bigint",
            "organization_id": "bigint",
            "tags": "jsonb",
            "custom_fields": "jsonb",
            "fields": "jsonb",
            "follower_ids": "jsonb",
            "via": "jsonb",
            "satisfaction_rating": "jsonb",
            "recipient": "text",
            "is_public": "boolean",
            "due_at": "timestamptz",
            "created_at": "timestamptz",
            "updated_at": "timestamptz",
            "url": "text",
        },
        required=("id", "status", "requester_id", "created_at", "updated_at"),
        needed=True,
    ),
    "comments": Entity(
        "zendesk_ticket_comments",
        {
            "id": "bigint",
            "ticket_id": "bigint",
            "author_id": "bigint",
            "type": "text",
            "body": "text",
            "html_body": "text",
            "plain_body": "text",
            "public": "boolean",
            "attachments": "jsonb",
            "uploads": "jsonb",
            "via": "jsonb",
            "metadata": "jsonb",
            "audit_id": "bigint",
            "created_at": "timestamptz",
        },
        required=("id", "ticket_id", "created_at"),
        needed=True,
    ),
    "users": Entity(
        "zendesk_incremental_users",
        {
            "id": "bigint",
            "name": "text",
            "email": "text",
            "role": "text",
            "active": "boolean",
            "suspended": "boolean",
            "organization_id": "bigint",
            "tags": "jsonb",
            "user_fields": "jsonb",
            "details": "text",
            "notes": "text",
            "time_zone": "text",
            "iana_time_zone": "text",
            "last_login_at": "timestamptz",
            "created_at": "timestamptz",
            "updated_at": "timestamptz",
            "url": "text",
        },
        required=("id", "email", "role", "updated_at"),  # a user without an email is left out
        needed=True,
    ),
    "groups": Entity(
        "zendesk_groups",
        {
            "id": "bigint",
            "name": "text",
            "description": "text",
            "default": "boolean",
            "deleted": "boolean",
            "is_public": "boolean",
            "created_at": "timestamptz",
            "updated_at": "timestamptz",
            "url": "text",
        },
        required=("id", "name"),
        needed=True,
    ),
    "group_memberships": Entity(
        "zendesk_group_memberships",
        {
            "id": "bigint",
            "user_id": "bigint",
            "group_id": "bigint",
            "default": "boolean",
            "created_at": "timestamptz",
            "updated_at": "timestamptz",
            "url": "text",
        },
        required=("user_id", "group_id"),
        needed=True,
    ),
    "ticket_fields": Entity(
        "zendesk_ticket_fields",
        {
            "id": "bigint",
            "key": "text",
            "type": "text",
            "title": "text",
            "raw_title": "text",
            "description": "text",
            "tag": "text",
            "active": "boolean",
            "required": "boolean",
            "position": "bigint",
            "custom_field_options": "jsonb",
            "custom_statuses": "jsonb",
            "created_at": "timestamptz",
            "updated_at": "timestamptz",
            "url": "text",
        },
        required=("id", "type"),
        needed=True,
    ),
    "tags": Entity("zendesk_tags", {"name": "text", "count": "bigint"}, required=("name",)),
    "views": Entity(
        "zendesk_views",
        {
            "id": "bigint",
            "title": "text",
            "description": "text",
            "active": "boolean",
            "default": "boolean",
            "position": "bigint",
            "conditions": "jsonb",
            "execution": "jsonb",
            "restriction": "jsonb",
            "created_at": "timestamptz",
            "updated_at": "timestamptz",
            "url": "text",
        },
        required=("id", "title"),
    ),
    "trigger_categories": Entity(
        "zendesk_trigger_categories",
        {"id": "text", "name": "text", "position": "bigint", "created_at": "timestamptz", "updated_at": "timestamptz"},
        required=("id", "name"),
    ),
    "triggers": Entity(
        "zendesk_triggers",
        {
            "id": "bigint",
            "title": "text",
            "raw_title": "text",
            "description": "text",
            "active": "boolean",
            "default": "boolean",
            "position": "bigint",
            "category_id": "text",
            "conditions": "jsonb",
            "actions": "jsonb",
            "created_at": "text",
            "updated_at": "text",
            "url": "text",
        },
        required=("id", "title", "conditions", "actions"),
    ),
    "automations": Entity(
        "zendesk_automations",
        {
            "id": "bigint",
            "title": "text",
            "raw_title": "text",
            "active": "boolean",
            "default": "boolean",
            "position": "bigint",
            "conditions": "jsonb",
            "actions": "jsonb",
            "created_at": "text",
            "updated_at": "text",
        },
        required=("id", "title", "conditions", "actions"),
    ),
    "macros": Entity(
        "zendesk_macros",
        {
            "id": "bigint",
            "title": "text",
            "raw_title": "text",
            "description": "text",
            "active": "boolean",
            "default": "boolean",
            "position": "bigint",
            "actions": "jsonb",
            "restriction": "jsonb",
            "created_at": "timestamptz",
            "updated_at": "timestamptz",
            "url": "text",
        },
        required=("id", "title", "actions"),
    ),
    "brands": Entity(
        "zendesk_brands",
        {
            "id": "bigint",
            "name": "text",
            "subdomain": "text",
            "host_mapping": "text",
            "active": "boolean",
            "default": "boolean",
            "is_deleted": "boolean",
            "created_at": "timestamptz",
            "updated_at": "timestamptz",
            "url": "text",
        },
    ),
    "metrics": Entity(
        "zendesk_ticket_metric_events",
        {
            "id": "bigint",
            "ticket_id": "bigint",
            "metric": "text",
            "type": "text",
            "time": "text",
            "sla": "jsonb",
            "group_sla": "jsonb",
            "status": "jsonb",
            "deleted": "boolean",
        },
        required=("ticket_id",),
    ),
    "scores": Entity(
        "zendesk_ticket_scores",
        {
            "id": "bigint",
            "ticket_id": "bigint",
            "requester_id": "bigint",
            "assignee_id": "bigint",
            "group_id": "bigint",
            "score": "text",
            "reason": "text",
            "comment": "text",
            "created_at": "timestamptz",
            "updated_at": "timestamptz",
            "url": "text",
        },
        required=("ticket_id",),
    ),
    "notifications": Entity(
        "zendesk_email_notifications",
        {
            "ticket_id": "bigint",
            "comment_id": "bigint",
            "email_id": "text",
            "message_id": "text",
            "recipients": "jsonb",
            "created_at": "timestamptz",
            "updated_at": "timestamptz",
            "url": "text",
        },
        required=("ticket_id",),
    ),
}

STANDARD_TABLES = {key: entity.table for key, entity in ENTITIES.items()}


def table_of(entity: str, mapping: dict) -> str:
    """The client's table for *entity*: the mapped one, else the standard name."""
    return (mapping.get("tables") or {}).get(entity, ENTITIES[entity].table)


def column_of(entity: str, field: str, mapping: dict) -> str | None:
    """The client's column for *field*: the mapped one (None when mapped to nothing), else the field."""
    columns = (mapping.get("columns") or {}).get(entity) or {}
    return columns[field] if field in columns else field


def table_columns(cur, table: str) -> list[str]:
    """The columns of *table* as this session sees it, in order; [] when there is no such table."""
    cur.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(%s) AND attnum > 0 AND NOT attisdropped "
        "ORDER BY attnum",
        [sql.Identifier(table).as_string(cur)],
    )
    return [r[0] for r in cur.fetchall()]


def view_query(entity: str, mapping: dict, present: list[str]) -> sql.Composed | None:
    """The view that shows the client's table under *entity*'s standard name, or None when the client's
    table already is it. *present* is the client's table's columns."""
    spec = ENTITIES[entity]
    table = table_of(entity, mapping)
    renamed = {f: column_of(entity, f, mapping) for f in spec.fields if column_of(entity, f, mapping) != f}
    if table == spec.table and not renamed and set(spec.fields) <= set(present):
        return None
    if not present:  # no table, or none by that name: the entity reads as empty
        nothing = sql.SQL(", ").join(
            sql.SQL("NULL::{} AS {}").format(sql.SQL(t), sql.Identifier(f))
            for f, t in {**spec.fields, "ctid": "tid"}.items()
        )
        return sql.SQL("CREATE TEMP VIEW {} AS SELECT {} WHERE false").format(sql.Identifier(spec.table), nothing)
    # The client's columns pass through unless a field takes their name; mapped fields come from their
    # column, and fields the table lacks read as NULL of their type. The row's ctid passes through too:
    # steps order duplicate rows by it, and a view has none of its own.
    taken = set(renamed) | {f for f in spec.fields if f not in present}
    kept = [sql.Identifier(c) for c in [*present, "ctid"] if c not in taken]
    added = [
        sql.SQL("{} AS {}").format(sql.Identifier(col), sql.Identifier(f))
        if col
        else sql.SQL("NULL::{} AS {}").format(sql.SQL(spec.fields[f]), sql.Identifier(f))
        for f, col in renamed.items()
    ] + [
        sql.SQL("NULL::{} AS {}").format(sql.SQL(t), sql.Identifier(f))
        for f, t in spec.fields.items()
        if f not in present and f not in renamed
    ]
    return sql.SQL("CREATE TEMP VIEW {} AS SELECT {} FROM {}").format(
        sql.Identifier(spec.table), sql.SQL(", ").join(kept + added), sql.Identifier(table)
    )


def connect(readonly: bool = True, adapted: bool = True):
    """A connection to the export, from [postgres] in the config, in its `schema` when one is set.
    *adapted* adds the views for the active profile's `source`; *readonly* makes the session read only
    and autocommitting (the steps' connections stay transactional, for their server-side cursors)."""
    import psycopg2

    from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import active_profile
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import read_config

    pg = (read_config() or {}).get("postgres") or {}
    conn = psycopg2.connect(
        host=pg.get("host"),
        port=pg.get("port", 5432),
        dbname=pg.get("database"),
        user=pg.get("username"),
        password=pg.get("password"),
        connect_timeout=10,
        options=f"-c search_path={pg['schema']}" if pg.get("schema") else None,
    )
    if adapted:
        adapt(conn, active_profile().source)
        conn.commit()  # temporary views outlive the transaction, for the whole session
    if readonly:
        conn.set_session(readonly=True, autocommit=True)
    return conn


def adapt(conn, mapping: dict) -> int:
    """Create this session's views for *mapping* (the profile's `source`); returns how many."""
    made = 0
    with conn.cursor() as cur:
        for entity in ENTITIES:
            table = table_of(entity, mapping)
            query = view_query(entity, mapping, table_columns(cur, table) if table else [])
            if query is not None:
                cur.execute(query)
                made += 1
    return made
