"""A Zendesk API served from the dummy export, for the pull's tests.

It serves the endpoints a pull reads, paged the way Zendesk pages them, behind the admin email and API
token. Tests can make it answer with rate limits or server errors.

- Lists use cursor pagination with `page[size]`, `links.next` and `meta.has_more`, and take `start_time`
  where Zendesk does.
- Tickets and users use the cursor-based incremental exports (`after_cursor`, `end_of_stream`).
- Email notifications are listed one ticket at a time (`filter[ticket_id]`), as Zendesk requires, paged with
  `after_url`. Without the filter, or for a ticket it does not have, it answers 400.
- Comments use the time-based ticket events export, one event per comment.
  As in Zendesk, a page reaches past `per_page` to keep the records of one second together.
"""

import base64
import datetime
import decimal
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

EMAIL, TOKEN = "admin@example.test", "test-token"

# Path under /api/v2/ -> (dummy export table, response key, field that start_time filters on).
LISTS = {
    "groups": ("zendesk_groups", "groups", None),
    "group_memberships": ("zendesk_group_memberships", "group_memberships", None),
    "ticket_fields": ("zendesk_ticket_fields", "ticket_fields", None),
    "user_fields": ("zendesk_user_fields", "user_fields", None),
    "tags": ("zendesk_tags", "tags", None),
    "brands": ("zendesk_brands", "brands", None),
    "views": ("zendesk_views", "views", None),
    "trigger_categories": ("zendesk_trigger_categories", "trigger_categories", None),
    "triggers": ("zendesk_triggers", "triggers", None),
    "automations": ("zendesk_automations", "automations", None),
    "macros": ("zendesk_macros", "macros", None),
    "satisfaction_ratings": ("zendesk_ticket_scores", "satisfaction_ratings", "updated_at"),
    "incremental/ticket_metric_events": ("zendesk_ticket_metric_events", "ticket_metric_events", "time"),
    "email_notifications": ("zendesk_email_notifications", "email_notifications", None),
}
CURSOR_EXPORTS = {
    "incremental/tickets/cursor.json": ("zendesk_incremental_tickets", "tickets"),
    "incremental/users/cursor.json": ("zendesk_incremental_users", "users"),
}


def plain(value):
    """A database value as the API's JSON holds it."""
    if isinstance(value, datetime.datetime):
        # isoformat keeps the export's own sub-second precision.
        return value.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value


def seconds(value) -> int:
    """A timestamp as Unix seconds. An empty value is 0."""
    if value in (None, ""):
        return 0
    if isinstance(value, datetime.datetime):
        return int(value.timestamp())
    return int(datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())


class FakeZendesk:
    """The dummy export's rows (read once), served on 127.0.0.1 until stop()."""

    def __init__(self, source):
        self.tables = {}
        list_tables = {table for table, *_ in LISTS.values()}
        export_tables = {table for table, _ in CURSOR_EXPORTS.values()}
        for table in (list_tables | export_tables | {"zendesk_ticket_comments"}) - {"zendesk_user_fields"}:
            rows = source.rows(f"SELECT * FROM {table} ORDER BY ctid")
            self.tables[table] = [
                {column: plain(value) for column, value in row.items() if not column.startswith("_")} for row in rows
            ]
        # The export has no user field definitions. They are built from the keys users hold, in the shape
        # Zendesk lists them.
        keys = sorted(
            {key for user in self.tables["zendesk_incremental_users"] for key in (user.get("user_fields") or {})}
        )
        self.tables["zendesk_user_fields"] = [
            {
                "id": 900 + position,
                "key": key,
                "type": "text",
                "title": key.replace("_", " ").title(),
                "active": True,
                "position": position,
            }
            for position, key in enumerate(keys)
        ]
        self.limited = 0  # How many of the next requests get 429.
        self.retry_after = 1
        self.broken = 0  # How many of the next requests get 500.
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.handle(self)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()

    def handle(self, request):
        url = urlparse(request.path)
        path = url.path.removeprefix("/api/v2/")
        query = {name: values[-1] for name, values in parse_qs(url.query).items()}
        self.requests.append(path)
        expected = "Basic " + base64.b64encode(f"{EMAIL}/token:{TOKEN}".encode()).decode()
        if request.headers.get("Authorization") != expected:
            return self.reply(request, 401, {"error": "Couldn't authenticate you"})
        if self.broken:
            self.broken -= 1
            return self.reply(request, 500, {"error": "InternalError"})
        if self.limited:
            self.limited -= 1
            return self.reply(request, 429, {"error": "TooManyRequests"}, {"Retry-After": str(self.retry_after)})
        if path in ("tickets/count.json", "users/count.json"):
            table = CURSOR_EXPORTS[f"incremental/{path.split('/')[0]}/cursor.json"][0]
            return self.reply(request, 200, {"count": {"value": len({row["id"] for row in self.tables[table]})}})
        if path == "email_notifications":
            return self.notifications_page(request, query)
        if path in LISTS:
            return self.reply(request, 200, self.list_page(path, query))
        if path in CURSOR_EXPORTS:
            return self.reply(request, 200, self.cursor_page(path, query))
        if path == "incremental/ticket_events.json":
            return self.reply(request, 200, self.events_page(query))
        if path.startswith("tickets/") and path.endswith("/comments.json"):
            return self.comments_page(request, path, query)
        return self.reply(request, 404, {"error": "InvalidEndpoint"})

    def reply(self, request, status: int, body: dict, headers: dict | None = None):
        payload = json.dumps(body).encode()
        request.send_response(status)
        request.send_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            request.send_header(key, value)
        request.end_headers()
        request.wfile.write(payload)

    def list_page(self, path: str, query: dict) -> dict:
        table, key, since = LISTS[path]
        rows = self.tables[table]
        if since:
            # Zendesk's time-based exports list records in time order; the dummy export holds them by ticket.
            rows = sorted(rows, key=lambda row: seconds(row.get(since)))
        if since and query.get("start_time"):
            rows = [row for row in rows if seconds(row.get(since)) >= int(query["start_time"])]
        size = int(query.get("page[size]", 100))
        start = int(query.get("page[after]", 0))
        page, has_more = rows[start : start + size], start + size < len(rows)
        params = {"page[size]": size, "page[after]": start + size}
        return {
            key: page,
            "meta": {"has_more": has_more, "after_cursor": str(start + size) if has_more else None},
            "links": {"next": f"{self.url}/api/v2/{path}?{urlencode(params)}" if has_more else None},
        }

    def notifications_page(self, request, query: dict):
        if "filter[ticket_id]" not in query:
            return self.reply(
                request, 400, {"error": "ParameterMissing", "description": "Parameter filter is required"}
            )
        ticket = int(query["filter[ticket_id]"])
        if ticket not in {row["id"] for row in self.tables["zendesk_incremental_tickets"]}:
            return self.reply(request, 400, {"error": "BadRequest", "description": f"Bad request; {ticket}"})
        rows = [row for row in self.tables["zendesk_email_notifications"] if row["ticket_id"] == ticket]
        size = int(query.get("page[size]", 100))
        start = int(query.get("page[after]", 0))
        page, more = rows[start : start + size], start + size < len(rows)
        params = {"page[size]": size, "page[after]": start + size, "filter[ticket_id]": ticket}
        after = f"{self.url}/api/v2/email_notifications?{urlencode(params)}" if more else None
        return self.reply(request, 200, {"email_notifications": page, "after_url": after, "before_url": None})

    def comments_page(self, request, path: str, query: dict):
        """A ticket's comments (tickets/{id}/comments.json), as Zendesk lists them."""
        ticket = int(path.split("/")[1])
        if ticket not in {row["id"] for row in self.tables["zendesk_incremental_tickets"]}:
            return self.reply(request, 404, {"error": "RecordNotFound"})
        rows = [row for row in self.tables["zendesk_ticket_comments"] if row["ticket_id"] == ticket]
        rows = [{key: value for key, value in row.items() if key != "ticket_id"} for row in rows]
        size = int(query.get("page[size]", 100))
        start = int(query.get("page[after]", 0))
        page, more = rows[start : start + size], start + size < len(rows)
        params = {"page[size]": size, "page[after]": start + size}
        following = f"{self.url}/api/v2/{path}?{urlencode(params)}" if more else None
        return self.reply(request, 200, {"comments": page, "meta": {"has_more": more}, "links": {"next": following}})

    def cursor_page(self, path: str, query: dict) -> dict:
        table, key = CURSOR_EXPORTS[path]
        rows = self.tables[table]
        start = int(query.get("cursor") or 0)
        size = int(query.get("per_page", 1000))
        page = rows[start : start + size]
        end = start + len(page)
        return {key: page, "after_cursor": str(end), "end_of_stream": end >= len(rows), "count": len(page)}

    def events_page(self, query: dict) -> dict:
        comments = sorted(
            self.tables["zendesk_ticket_comments"], key=lambda comment: (seconds(comment["created_at"]), comment["id"])
        )
        start = int(query.get("start_time") or 0)
        size = int(query.get("per_page", 1000))
        remaining = [comment for comment in comments if seconds(comment["created_at"]) >= start]
        page = remaining[:size]
        if page:
            # The page also takes the rest of its last second.
            last = seconds(page[-1]["created_at"])
            page += [comment for comment in remaining[size:] if seconds(comment["created_at"]) == last]
        end = seconds(page[-1]["created_at"]) if page else start
        events = [
            {
                "id": comment["id"] + 1,
                "ticket_id": comment["ticket_id"],
                "timestamp": seconds(comment["created_at"]),
                "created_at": comment["created_at"],
                "event_type": "Audit",
                "child_events": [
                    {**{key: value for key, value in comment.items() if key != "ticket_id"}, "event_type": "Comment"}
                ],
            }
            for comment in page
        ]
        return {
            "ticket_events": events,
            "end_time": end,
            "end_of_stream": len(page) >= len(remaining),
            "count": len(page),
        }
