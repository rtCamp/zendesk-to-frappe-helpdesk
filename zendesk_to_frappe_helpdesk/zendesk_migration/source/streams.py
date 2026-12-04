"""What a pull reads from Zendesk: one stream per kind of data the migration reads.

Each stream writes the table and columns the source adapter reads (ENTITIES), so a pulled file reads like
an Airbyte export. Zendesk pages in three ways, and a stream's `paging` names which one it uses.

- "cursor": the cursor-based incremental exports (tickets, users). Zendesk's `after_cursor`, saved as
  `cursor`, continues them, on the next page or on the next pull.
- "time": the time-based ticket events export, whose comment events become the comments. The saved
  `start_time` continues it. Records of the page's last second can come again, and the seal drops repeats.
  Zendesk files each event under the time it happened, which a ticket imported into Zendesk (the ticket import
  API) gives in the past. A later pull starts after that time and never sees such comments, so once the export
  has caught up, the comments stream reads, one ticket at a time, the comments of every pulled ticket that lacks
  its first comment, the description made with the ticket. The saved `checked` is the last ticket so looked at,
  by its place in the pull file, so each ticket is looked at once, and `looking` says the lookups were under way,
  so a pull that resumes carries on with them rather than reading the export again.
- "links": cursor pagination (`page[size]`, `links.next`). With a `since` field the stream asks only for
  records from the newest one it has (`start_time`). Without one it is read whole on every pull, and its
  table starts again.
- "tickets": one request per ticket (`filter[ticket_id]`), for the tickets the pull file already holds, because
  Zendesk lists these records only for one ticket at a time. The saved `since` and `ticket` are the last ticket
  read, by update time and id, so the next pull reads only the tickets updated after it.

pages() yields each page's rows with the state that continues after it, so a pull saves the state with
the rows and resumes from it after any interruption.
"""

import datetime
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from .adapter import ENTITIES
from .zendesk_api import Refused

# Adapter type -> the DuckDB type a pulled column takes.
TYPES = {"bigint": "BIGINT", "boolean": "BOOLEAN", "jsonb": "JSON", "text": "VARCHAR", "timestamptz": "TIMESTAMPTZ"}


@dataclass(frozen=True)
class Stream:
    entity: str  # An ENTITIES key, which gives the table and columns.
    path: str  # Relative to /api/v2/.
    paging: str  # "cursor", "time", "links" or "tickets".
    key: str  # The response key that holds the list of records.
    per_page: int = 100
    params: dict = field(default_factory=dict)
    since: str | None = None  # For "links" streams, the record field that start_time filters on.
    optional: bool = False  # Left out unless asked for, because it is costly and only some steps read it.
    counted: bool = False  # Zendesk counts it (<entity>/count.json), which progress reporting uses.

    @property
    def table(self) -> str:
        return ENTITIES[self.entity].table

    @property
    def whole(self) -> bool:
        """Whether the stream is read whole on every pull, because Zendesk cannot filter the list by time."""
        return self.paging == "links" and not self.since

    @property
    def columns(self) -> dict[str, str]:
        return {name: TYPES[kind] for name, kind in ENTITIES[self.entity].fields.items()}

    def rows(self, data: dict) -> list[dict]:
        records = list(data.get(self.key) or [])
        return comment_rows(records) if self.entity == "comments" else records


# In the order a pull reads them. The small lists come first, so the mapping can start early.
STREAMS = (
    Stream("groups", "groups", "links", "groups"),
    Stream("group_memberships", "group_memberships", "links", "group_memberships"),
    Stream("ticket_fields", "ticket_fields", "links", "ticket_fields"),
    Stream("user_field_definitions", "user_fields", "links", "user_fields"),
    Stream("tags", "tags", "links", "tags"),
    Stream("brands", "brands", "links", "brands"),
    Stream("views", "views", "links", "views"),
    Stream("trigger_categories", "trigger_categories", "links", "trigger_categories"),
    Stream("triggers", "triggers", "links", "triggers"),
    Stream("automations", "automations", "links", "automations"),
    Stream("macros", "macros", "links", "macros"),
    Stream("users", "incremental/users/cursor.json", "cursor", "users", per_page=1000, counted=True),
    Stream("tickets", "incremental/tickets/cursor.json", "cursor", "tickets", per_page=1000, counted=True),
    Stream(
        "comments",
        "incremental/ticket_events.json",
        "time",
        "ticket_events",
        per_page=1000,
        params={"include": "comment_events"},
    ),
    Stream("scores", "satisfaction_ratings", "links", "satisfaction_ratings", since="updated_at"),
    Stream("metrics", "incremental/ticket_metric_events", "links", "ticket_metric_events", since="time", optional=True),
    Stream("notifications", "email_notifications", "tickets", "email_notifications", optional=True),
)


# What a fields pull reads: the account's settings, fields and rules, all small. The mapping is decided from
# them before the data, such as users, tickets and comments, is pulled.
FIELDS = {
    "groups",
    "group_memberships",
    "ticket_fields",
    "user_field_definitions",
    "tags",
    "brands",
    "views",
    "trigger_categories",
    "triggers",
    "automations",
    "macros",
}


def by_entity(entity: str) -> Stream:
    return next(stream for stream in STREAMS if stream.entity == entity)


def comment_rows(events: list[dict]) -> list[dict]:
    """Return the comment events among *events*, each with its ticket and time."""
    rows = []
    for event in events:
        for child in event.get("child_events") or []:
            if child.get("event_type") == "Comment":
                rows.append(
                    {
                        **child,
                        "ticket_id": event.get("ticket_id"),
                        "created_at": child.get("created_at") or event.get("created_at"),
                        "via": child.get("via") if isinstance(child.get("via"), dict) else None,
                    }
                )
    return rows


def epoch(value) -> int | None:
    """Convert a Zendesk time, in ISO 8601 or seconds, to Unix seconds."""
    if value in (None, ""):
        return None
    if isinstance(value, int | float):
        return int(value)
    return int(datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())


def through(rows: list[dict]) -> str | None:
    """Return how far a page reached: the newest update or creation time among its rows."""
    times = [row.get("updated_at") or row.get("created_at") or row.get("time") for row in rows]
    times = [epoch(value) for value in times if value]
    return datetime.datetime.fromtimestamp(max(times), datetime.UTC).isoformat() if times else None


TICKETS_PER_PAGE = 50  # Tickets a "tickets" stream reads between two saves of its place.


def pages(
    client,
    stream: Stream,
    state: dict,
    tickets: Callable[[int, int, int], list] | None = None,
    uncommented: Callable[[int, int | None, int], tuple[list, int]] | None = None,
) -> Iterator[tuple[list[dict], dict, bool]]:
    """Yield (rows, state after them, whether the stream is done) per page, starting from *state*.

    An empty *state* starts from the beginning. A "tickets" stream needs *tickets*(since, ticket, limit): the
    pulled tickets after that one, as (update time in Unix seconds, id) pairs, in that order. With
    *uncommented*(after, upto, limit), the comments stream then reads the comments of the pulled tickets that lack
    their first comment (see uncommented_tickets in staging)."""
    if stream.paging == "cursor":
        params = {"per_page": stream.per_page, **stream.params}
        if state.get("cursor"):
            params["cursor"] = state["cursor"]
        else:
            params["start_time"] = 0
        while True:
            data = client.get(stream.path, params)
            state = {"cursor": data.get("after_cursor") or state.get("cursor")}
            done = bool(data.get("end_of_stream", True)) or not state["cursor"]
            yield stream.rows(data), state, done
            if done:
                return
            params = {"per_page": stream.per_page, **stream.params, "cursor": state["cursor"]}

    elif stream.paging == "time":
        start = int(state.get("start_time") or 0)
        backfill = uncommented is not None and stream.entity == "comments"
        checked = int(state.get("checked") or 0)
        if backfill and state.get("looking"):
            yield from backfill_comments(client, uncommented, start, checked)
            return
        while True:
            data = client.get(stream.path, {"start_time": start, "per_page": stream.per_page, **stream.params})
            done = bool(data.get("end_of_stream", True))
            # The next page starts at the page's last second. Zendesk returns all of a second's records
            # together, so repeats are possible, and the seal drops them. A page that did not get past its
            # first second moves on by one, or the same page would come back forever.
            end = int(data.get("end_time") or start)
            following = end if end > start else start + 1
            start = end if done else following
            if not backfill:
                yield stream.rows(data), {"start_time": start}, done
            else:
                looking = {"looking": True} if done else {}
                yield stream.rows(data), {"start_time": start, "checked": checked, **looking}, False
            if done:
                break
        if backfill:
            yield from backfill_comments(client, uncommented, start, checked)

    elif stream.paging == "links":
        since = state.get("since")
        url = state.get("next")
        params = None
        if not url:
            url = stream.path
            params = {"page[size]": stream.per_page, **stream.params}
            if stream.since:  # Zendesk requires start_time on these streams. 0 asks for everything.
                params["start_time"] = since or 0
        while True:
            data = client.get(url, params)
            rows = stream.rows(data)
            if stream.since:
                seen = [epoch(row.get(stream.since)) for row in rows]
                since = max([value for value in seen if value is not None] + ([since] if since else []), default=None)
            more = bool((data.get("meta") or {}).get("has_more"))
            url = (data.get("links") or {}).get("next") if more else None
            done = not url
            yield rows, {"next": url, "since": since}, done
            if done:
                return
            params = None
    elif stream.paging == "tickets":
        position = (int(state.get("since") or 0), int(state.get("ticket") or 0))
        while True:
            batch = tickets(*position, TICKETS_PER_PAGE)
            if batch:
                position = tuple(batch[-1])
            rows = [row for _updated, ticket in batch for row in ticket_records(client, stream, ticket)]
            done = len(batch) < TICKETS_PER_PAGE
            yield rows, {"since": position[0], "ticket": position[1]}, done
            if done:
                return
    else:
        raise ValueError(f"unknown paging {stream.paging!r}")


def backfill_comments(client, uncommented, start: int, checked: int) -> Iterator[tuple[list[dict], dict, bool]]:
    """The comments of the pulled tickets whose first comment is not in the pull file, as an imported ticket's may
    not be. Only the tickets pulled when this began are looked at; later ones wait for the next pass."""
    upto = None
    while True:
        batch, top = uncommented(checked, upto, TICKETS_PER_PAGE)
        upto = top if upto is None else upto
        rows = [row for _seq, ticket in batch for row in ticket_comments(client, ticket)]
        done = len(batch) < TICKETS_PER_PAGE
        checked = upto if done else batch[-1][0]
        yield rows, {"start_time": start, "checked": checked, **({} if done else {"looking": True})}, done
        if done:
            return


def ticket_comments(client, ticket: int) -> list[dict]:
    """Every comment of one ticket, as the comments stream stores them. None for a ticket Zendesk no longer has."""
    url, params, rows = f"tickets/{int(ticket)}/comments.json", {"page[size]": 100}, []
    while url:
        try:
            data = client.get(url, params)
        except Refused as e:
            if e.status in (400, 404):
                return rows
            raise
        for comment in data.get("comments") or []:
            via = comment.get("via")
            rows.append({**comment, "ticket_id": int(ticket), "via": via if isinstance(via, dict) else None})
        more = bool((data.get("meta") or {}).get("has_more"))
        url, params = ((data.get("links") or {}).get("next") if more else None), None
    return rows


def ticket_records(client, stream: Stream, ticket: int) -> list[dict]:
    """The records of *stream* for one ticket, every page of them.

    Zendesk answers 400 or 404 for a ticket it no longer has, such as one deleted since it was pulled."""
    url, params, rows = stream.path, {"page[size]": stream.per_page, "filter[ticket_id]": ticket}, []
    while url:
        try:
            data = client.get(url, params)
        except Refused as e:
            if e.status in (400, 404):
                return rows
            raise
        rows += stream.rows(data)
        more = bool((data.get("meta") or {}).get("has_more"))
        url, params = data.get("after_url") or ((data.get("links") or {}).get("next") if more else None), None
    return rows
