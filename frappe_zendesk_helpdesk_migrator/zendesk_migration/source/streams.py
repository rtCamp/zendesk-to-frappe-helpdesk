"""What a pull reads from Zendesk: one stream per kind of data the migration reads.

Each stream writes the table and columns the source adapter reads (ENTITIES), so a pulled file reads like
an Airbyte export. Zendesk pages in three ways, and a stream's `paging` names its way:

- "cursor": the cursor-based incremental exports (tickets, users). The saved `after_cursor` continues them,
  on the next page or on the next pull.
- "time": the time-based ticket events export, whose comment events become the comments. The saved
  `end_time` continues it; records of the page's last second can come again, and the seal drops repeats.
- "links": cursor pagination (`page[size]`, `links.next`). With a `since` field the stream asks only for
  records from the newest one it has (`start_time`); without one it is read whole on every pull and its
  table starts again.

pages() yields each page's rows with the state that continues after it, so a pull saves the state with
the rows and resumes from it after any interruption.
"""

import datetime
from collections.abc import Iterator
from dataclasses import dataclass, field

from .adapter import ENTITIES

# Adapter type -> the DuckDB type a pulled column takes.
TYPES = {"bigint": "BIGINT", "boolean": "BOOLEAN", "jsonb": "JSON", "text": "VARCHAR", "timestamptz": "TIMESTAMPTZ"}


@dataclass(frozen=True)
class Stream:
    entity: str  # an ENTITIES key: the table and columns
    path: str  # under /api/v2/
    paging: str  # "cursor", "time" or "links"
    key: str  # the response's list of records
    per_page: int = 100
    params: dict = field(default_factory=dict)
    since: str | None = None  # "links" streams: the record field start_time filters on
    optional: bool = False  # left out unless asked for: costly, and only some steps read it
    counted: bool = False  # Zendesk counts it (<entity>/count.json), for progress

    @property
    def table(self) -> str:
        return ENTITIES[self.entity].table

    @property
    def whole(self) -> bool:
        """Read whole on every pull: a list Zendesk cannot filter by time."""
        return self.paging == "links" and not self.since

    @property
    def columns(self) -> dict[str, str]:
        return {name: TYPES[kind] for name, kind in ENTITIES[self.entity].fields.items()}

    def rows(self, data: dict) -> list[dict]:
        records = list(data.get(self.key) or [])
        return comment_rows(records) if self.entity == "comments" else records


# In the order a pull reads them: the small lists first, so the mapping can start early.
STREAMS = (
    Stream("groups", "groups", "links", "groups"),
    Stream("group_memberships", "group_memberships", "links", "group_memberships"),
    Stream("ticket_fields", "ticket_fields", "links", "ticket_fields"),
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
    Stream("notifications", "email_notifications", "links", "email_notifications", optional=True),
)


def by_entity(entity: str) -> Stream:
    return next(s for s in STREAMS if s.entity == entity)


def comment_rows(events: list[dict]) -> list[dict]:
    """The comments among ticket events: each comment event, with its ticket and time."""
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
    """A Zendesk time (ISO 8601, or seconds) as Unix seconds."""
    if value in (None, ""):
        return None
    if isinstance(value, int | float):
        return int(value)
    return int(datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())


def through(rows: list[dict]) -> str | None:
    """How far a page reached, as the page shows it: the newest update or creation time among its rows."""
    times = [r.get("updated_at") or r.get("created_at") or r.get("time") for r in rows]
    times = [epoch(t) for t in times if t]
    return datetime.datetime.fromtimestamp(max(times), datetime.UTC).isoformat() if times else None


def pages(client, stream: Stream, state: dict) -> Iterator[tuple[list[dict], dict, bool]]:
    """(rows, state after them, whether the stream is done) per page, from *state* ({} to start)."""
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
        while True:
            data = client.get(stream.path, {"start_time": start, "per_page": stream.per_page, **stream.params})
            done = bool(data.get("end_of_stream", True))
            # The next page starts at the page's last second (Zendesk returns all of a second's records
            # together, so repeats are possible and the seal drops them); a page that did not get past
            # its first second moves on by one, or it would come back for ever.
            end = int(data.get("end_time") or start)
            following = end if end > start else start + 1
            yield stream.rows(data), {"start_time": end if done else following}, done
            if done:
                return
            start = following

    elif stream.paging == "links":
        since = state.get("since")
        url = state.get("next")
        params = None
        if not url:
            url = stream.path
            params = {"page[size]": stream.per_page, **stream.params}
            if stream.since:  # Zendesk requires it on these: 0 asks for everything
                params["start_time"] = since or 0
        while True:
            data = client.get(url, params)
            rows = stream.rows(data)
            if stream.since:
                seen = [epoch(r.get(stream.since)) for r in rows]
                since = max([s for s in seen if s is not None] + ([since] if since else []), default=None)
            more = bool((data.get("meta") or {}).get("has_more"))
            url = (data.get("links") or {}).get("next") if more else None
            done = not url
            yield rows, {"next": url, "since": since}, done
            if done:
                return
            params = None
    else:
        raise ValueError(f"unknown paging {stream.paging!r}")
