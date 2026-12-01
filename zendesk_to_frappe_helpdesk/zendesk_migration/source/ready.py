"""Which pulled tickets a pull and migrate run can migrate now, and the slice file a round of them moves from.

The pull file holds records in the order they arrived, every copy Zendesk sent. A ticket is ready when its copy,
taken at its `updated_at`, has everything it needs in the file:

- every comment it had then: the comments stream has reached past that time (every new comment updates its
  ticket, so no comment of that copy can come later), as have the ratings, metric events and notifications when
  they are pulled (the run passes that time as *complete_before*). A ticket imported into Zendesk has its
  comments filed in the past, where the export may already have been, so a ticket without its first comment
  waits until the comments stream has looked it up on its own (the run passes how far as *checked*);
- its requester, submitter and assignee among the pulled users;
- a Helpdesk value for its status, priority and type.

A ticket that is complete but lacks a user or a value is parked with the reason. A deleted ticket is left out,
as a migration leaves it out. Tickets the ledger has decided are cached in the pull file (DONE), so a round never
looks at them again; the cache can lag the ledger after a crash, and the batch checks the ledger again before
writing.

A round's tickets are copied into a slice: a small DuckDB file with the same tables as a sealed file, holding the
latest copy of each of those tickets, their comments up to each ticket's `updated_at`, their ratings, metric
events and notifications, and the tables the ticket step looks things up in (users, groups, fields). Repeats are
dropped and every table is sorted by ticket_id, else id, as the seal does. The ticket step then reads the slice
as it reads any pulled file, and finds each batch's comments at once.
"""

import csv
import os
import uuid

import duckdb

from . import staging, streams
from .staging import quote

DONE = "_live_done"
ROUND = "_live_round"
# The tables the ticket step looks things up in, copied whole into every slice.
REFERENCE_ENTITIES = ("users", "groups", "group_memberships", "ticket_fields", "user_field_definitions", "brands")
# A ticket's own records, copied for the round's tickets only.
TICKET_ENTITIES = ("scores", "metrics", "notifications")
USER_COLUMNS = ("requester_id", "submitter_id", "assignee_id")
# Tickets whose own records a slice sorts into place at a time. A comment can be megabytes, so a round sorts in parts.
SLICE_PART = 2500


def table(entity: str) -> str:
    return streams.by_entity(entity).table


def literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def columns(db, name: str, catalog: str | None = None) -> list[str]:
    query = "SELECT column_name FROM duckdb_columns() WHERE table_name = ? AND schema_name = 'main'"
    params = [name]
    if catalog:
        query += " AND database_name = ?"
        params.append(catalog)
    return [row[0] for row in db.execute(query + " ORDER BY column_index", params).fetchall()]


def latest_copies(db, name: str) -> str:
    """SQL for the latest copy of each record in *name*, as the seal keeps it."""
    present = columns(db, name, catalog=database(db))
    key = next(([column] for column in ("id", "name") if column in present), [c for c in present if c != "_seq"])
    order = "updated_at DESC NULLS LAST, _seq DESC" if "updated_at" in present else "_seq DESC"
    partition = ", ".join(quote(column) for column in key)
    return f"SELECT * FROM main.{quote(name)} QUALIFY row_number() OVER (PARTITION BY {partition} ORDER BY {order}) = 1"


def database(db) -> str:
    return db.execute("SELECT current_database()").fetchone()[0]


def _insert_ids(db, target: str, ids):
    """Append *ids* to *target*, a table of one BIGINT column, through a CSV file DuckDB reads in one go."""
    path = os.path.join(staging.folder(), f"ids-{os.getpid()}-{uuid.uuid4().hex[:8]}.csv")
    try:
        with open(path, "w", newline="") as handle:  # nosemgrep
            writer = csv.writer(handle)
            for zendesk_id in ids:
                writer.writerow([int(zendesk_id)])
        db.execute(
            f"INSERT INTO {target} SELECT * FROM read_csv({literal(path)}, columns = {{'id': 'BIGINT'}}, header = false)"
        )
    finally:
        if os.path.exists(path):
            os.remove(path)


def load_done(db, chunks):
    """Rebuild the cache of decided tickets from the ledger's chunks of (id, outcome)."""
    db.execute(f"CREATE OR REPLACE TABLE {DONE} (id BIGINT)")
    for chunk in chunks:
        add_done(db, [zendesk_id for zendesk_id, _outcome in chunk])


def add_done(db, ids):
    ids = list(ids)
    if ids:
        db.execute(f"CREATE TABLE IF NOT EXISTS {DONE} (id BIGINT)")
        _insert_ids(db, DONE, ids)


def has_tickets(db) -> bool:
    return bool(columns(db, table("tickets")))


def classify(db, complete_before, profile, limit: int, relax_users: bool = False, checked: int | None = None) -> dict:
    """Sort the undecided tickets into ready, parked, left out and waiting.

    *complete_before* is the time (UTC) up to which every stream a ticket needs is complete. Returns
    {"ready": [ids, at most *limit*, oldest id first], "ready_total": n, "parked": [(id, reason)],
    "left_out": [(id, reason)], "waiting": n, "unmapped": {section: {value: tickets}}}. With *relax_users*, a
    missing user does not park a ticket: the finish uses it for users that never came, and the ticket is migrated
    as a migration would migrate it.
    """
    if not has_tickets(db):
        return {"ready": [], "ready_total": 0, "parked": [], "left_out": [], "waiting": 0, "unmapped": {}}
    tickets = table("tickets")
    users = table("users")
    have_users = bool(columns(db, users))
    status_map, priority_map, type_map = profile.status_map, profile.priority_map, profile.type_map
    present = set(columns(db, tickets))
    user_checks = [column for column in USER_COLUMNS if column in present] if have_users and not relax_users else []
    user_known = (
        " AND ".join(
            f"({column} IS NULL OR {column} IN (SELECT id FROM main.{quote(users)}))" for column in user_checks
        )
        or "true"
    )
    comments = table("comments")
    if checked is None:
        looked_up = "true"
    elif columns(db, comments):
        looked_up = f"(t._seq <= {int(checked)} OR {staging.first_comment(f'main.{quote(comments)}', 't')})"
    else:
        looked_up = f"t._seq <= {int(checked)}"
    missing_user = (
        " || ".join(
            f"CASE WHEN {column} IS NOT NULL AND {column} NOT IN (SELECT id FROM main.{quote(users)}) "
            + f"THEN '{column[:-3]} ' || {column}::VARCHAR || ' ' ELSE '' END"
            for column in user_checks
        )
        or "''"
    )
    db.execute(f"CREATE TABLE IF NOT EXISTS {DONE} (id BIGINT)")
    db.execute(
        f"""CREATE OR REPLACE TEMP TABLE _live_candidates AS
        SELECT id, updated_at, coalesce(status::VARCHAR, '') AS status, coalesce(priority::VARCHAR, '') AS priority,
            coalesce("type"::VARCHAR, '') AS kind, {missing_user} AS missing_users, {user_known} AS users_known,
            {looked_up} AS looked_up
        FROM ({latest_copies(db, tickets)}) t
        WHERE id NOT IN (SELECT id FROM {DONE})"""
    )
    statuses = list(status_map) or [""]
    priorities = [value for value in priority_map if value] or [""]
    kinds = [value for value in type_map if value] or [""]

    def placeholders(values):
        return ", ".join("?" for _ in values)

    rows = db.execute(
        f"""SELECT id, updated_at, status, priority, kind, missing_users, users_known,
            status = 'deleted' AS deleted,
            updated_at < ? AND looked_up AS complete,
            status NOT IN ({placeholders(statuses)}) AS bad_status,
            (priority <> '' AND priority NOT IN ({placeholders(priorities)})) AS bad_priority,
            (kind <> '' AND kind NOT IN ({placeholders(kinds)})) AS bad_kind
        FROM _live_candidates ORDER BY id""",
        [complete_before, *statuses, *priorities, *kinds],
    ).fetchall()
    ready, parked, left_out, waiting = [], [], [], 0
    unmapped = {"status": {}, "priority": {}, "zendesk_type": {}}
    for (
        zendesk_id,
        _updated,
        status,
        priority,
        kind,
        missing_users,
        users_known,
        deleted,
        complete,
        bad_status,
        bad_priority,
        bad_kind,
    ) in rows:
        if deleted:
            left_out.append((zendesk_id, "Deleted in Zendesk"))
        elif not complete:
            waiting += 1
        elif bad_status or bad_priority or bad_kind:
            values = [
                f"{column} {value or '(empty)'}"
                for column, value, bad in (("status", status, bad_status), ("priority", priority, bad_priority))
                if bad
            ] + ([f"type {kind}"] if bad_kind else [])
            for section, value, bad in (
                ("status", status, bad_status),
                ("priority", priority, bad_priority),
                ("zendesk_type", kind, bad_kind),
            ):
                if bad:
                    unmapped[section][value] = unmapped[section].get(value, 0) + 1
            parked.append((zendesk_id, f"No Helpdesk value for {', '.join(values)}"))
        elif not users_known:
            parked.append((zendesk_id, f"Not pulled yet: {missing_users.strip()}"))
        else:
            ready.append(zendesk_id)
    return {
        "ready": ready[:limit],
        "ready_total": len(ready),
        "parked": parked,
        "left_out": left_out,
        "waiting": waiting,
        "unmapped": unmapped,
    }


def newer_copies(db, after_seq: int) -> tuple[list[tuple], int]:
    """(id, updated_at) of decided tickets that Zendesk sent again after pull position *after_seq*, and the
    position now reached."""
    if not has_tickets(db):
        return [], after_seq
    tickets = table("tickets")
    top = db.execute(f"SELECT coalesce(max(_seq), 0) FROM main.{quote(tickets)}").fetchone()[0]
    db.execute(f"CREATE TABLE IF NOT EXISTS {DONE} (id BIGINT)")
    rows = db.execute(
        f"""SELECT id, max(updated_at) FROM main.{quote(tickets)}
        WHERE _seq > ? AND id IN (SELECT id FROM {DONE}) GROUP BY id""",
        [after_seq],
    ).fetchall()
    return rows, top


def build_slice(db, path: str, ids: list[int], on_part=None) -> dict[str, int]:
    """Write the slice file *path* for the tickets *ids* and return each table's row count.

    The pull file keeps records in the order they arrived, so a round's comments lie all over it. Each of a
    ticket's own tables is read once, into a staging table in the slice, and then sorted into place SLICE_PART
    tickets at a time: a round can carry gigabytes of comments, more than one sort may hold, and the pull file can
    be too big to read more than once a round. *on_part* is called after each part, so a long copy can report
    that it is alive. The round's tickets (id and updated_at of the latest copy) stay in the temporary table
    _live_round_tickets afterwards, so the run can read their update times."""
    staging.remove(path)
    tickets = table("tickets")
    ids = sorted({int(zendesk_id) for zendesk_id in ids})
    db.execute(f"CREATE OR REPLACE TEMP TABLE {ROUND} (id BIGINT)")
    _insert_ids(db, f"temp.main.{ROUND}", ids)
    db.execute(
        f"""CREATE OR REPLACE TEMP TABLE _live_round_tickets AS
        SELECT id, updated_at FROM main.{quote(tickets)} WHERE id IN (SELECT id FROM temp.main.{ROUND})
        QUALIFY row_number() OVER (PARTITION BY id ORDER BY updated_at DESC NULLS LAST, _seq DESC) = 1"""
    )
    in_round = f"IN (SELECT id FROM temp.main.{ROUND})"
    # Table -> (the round's records in it, every copy, and the column that holds their ticket's id).
    sources = {tickets: (f"SELECT * FROM main.{quote(tickets)} WHERE id {in_round}", "id")}
    comments = table("comments")
    if columns(db, comments):
        sources[comments] = (
            f"""SELECT c.* FROM main.{quote(comments)} c JOIN _live_round_tickets t ON c.ticket_id = t.id
            WHERE c.created_at IS NULL OR c.created_at <= t.updated_at""",
            "ticket_id",
        )
    for entity in TICKET_ENTITIES:
        name = table(entity)
        if columns(db, name):
            sources[name] = (f"SELECT * FROM main.{quote(name)} WHERE ticket_id {in_round}", "ticket_id")
    counts = {}
    db.execute(f"ATTACH {literal(path)} AS slice")
    try:
        for name, (source, ticket_column) in sources.items():
            stage = f"slice.main.{quote('_stage_' + name)}"
            db.execute(f"CREATE TABLE {stage} AS {source}")
            create_empty(db, name)
            copy_parts(db, name, stage, ticket_column, ids, on_part)
            db.execute(f"DROP TABLE {stage}")
            counts[name] = db.execute(f"SELECT count(*) FROM slice.main.{quote(name)}").fetchone()[0]
        for entity in REFERENCE_ENTITIES:
            name = table(entity)
            if columns(db, name):
                counts[name] = copy_latest(db, f"main.{quote(name)}", name)
    finally:
        db.execute("DETACH slice")
    return counts


def create_empty(db, name: str):
    db.execute(
        f"CREATE TABLE slice.main.{quote(name)} AS SELECT * EXCLUDE (_seq), _seq AS ctid FROM main.{quote(name)} LIMIT 0"
    )


def copy_parts(db, name: str, stage: str, ticket_column: str, ids: list[int], on_part=None):
    """Append the records in *stage* to slice.main.*name*, SLICE_PART of the tickets *ids* (sorted) at a time.

    Parts go in id order, so the table ends up sorted. A part that does not fit in memory is halved and tried
    again; a failed insert leaves nothing behind. A single ticket that does not fit raises."""
    pending = [ids[start : start + SLICE_PART] for start in range(0, len(ids), SLICE_PART)]
    while pending:
        part = pending.pop(0)
        try:
            append_latest(db, f"(SELECT * FROM {stage} WHERE {ticket_column} BETWEEN {part[0]} AND {part[-1]})", name)
        except duckdb.OutOfMemoryException:
            if len(part) == 1:
                raise
            half = len(part) // 2
            pending[:0] = [part[:half], part[half:]]
            continue
        if on_part:
            on_part()


def copy_latest(db, source: str, name: str) -> int:
    """Create slice.main.*name* from *source*, which has the columns of the pull file's table *name*: one copy of
    each record (the latest, as the seal keeps it), `_seq` kept as `ctid`, sorted by ticket_id, else id."""
    create_empty(db, name)
    append_latest(db, source, name)
    return db.execute(f"SELECT count(*) FROM slice.main.{quote(name)}").fetchone()[0]


def append_latest(db, source: str, name: str):
    """Append to slice.main.*name* the latest copy of each record in *source*, sorted as copy_latest sorts."""
    present = columns(db, name, catalog=database(db))
    key = next(([column] for column in ("id", "name") if column in present), [c for c in present if c != "_seq"])
    order = "updated_at DESC NULLS LAST, _seq DESC" if "updated_at" in present else "_seq DESC"
    partition = ", ".join(quote(column) for column in key)
    sort = ", ".join([*(quote(column) for column in staging.sort_keys(present) if column != "_seq"), "ctid"])
    db.execute(
        f"""INSERT INTO slice.main.{quote(name)}
        SELECT * EXCLUDE (_seq), _seq AS ctid FROM {source}
        QUALIFY row_number() OVER (PARTITION BY {partition} ORDER BY {order}) = 1
        ORDER BY {sort}"""
    )
