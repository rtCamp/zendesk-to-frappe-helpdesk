"""A Zendesk API served from the dummy export, for the pull's tests: the endpoints a pull reads, paged the
way Zendesk pages them, behind the admin email and API token, with rate limits on request.

- Lists: cursor pagination, `page[size]`, `links.next` and `meta.has_more`; `start_time` where Zendesk
  takes one.
- Tickets and users: the cursor-based incremental exports (`after_cursor`, `end_of_stream`).
- Comments: the time-based ticket events export with `include=comment_events`, one event per comment; a
  page reaches past `per_page` to keep records of one second together, as Zendesk's does.
"""

import base64
import datetime
import decimal
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

EMAIL, TOKEN = "admin@example.test", "test-token"

# Path under /api/v2/ -> (the dummy export's table, the response's key, the field start_time filters on).
LISTS = {
    "groups": ("zendesk_groups", "groups", None),
    "group_memberships": ("zendesk_group_memberships", "group_memberships", None),
    "ticket_fields": ("zendesk_ticket_fields", "ticket_fields", None),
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
    if isinstance(value, datetime.datetime):
        return value.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")  # the export's precision
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value


def seconds(value) -> int:
    if value in (None, ""):
        return 0
    if isinstance(value, datetime.datetime):
        return int(value.timestamp())
    return int(datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())


class FakeZendesk:
    """The dummy export's rows (read once), served on 127.0.0.1 until stop()."""

    def __init__(self, source, port: int = 0, host: str = "127.0.0.1"):
        self.tables = {}
        for table in (
            {t for t, *_ in LISTS.values()} | {t for t, _ in CURSOR_EXPORTS.values()} | {"zendesk_ticket_comments"}
        ):
            rows = source.rows(f"SELECT * FROM {table} ORDER BY ctid")
            self.tables[table] = [{k: plain(v) for k, v in row.items() if not k.startswith("_")} for row in rows]
        self.limited = 0  # the next requests that get 429
        self.retry_after = 1
        self.broken = 0  # the next requests that get 500
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.handle(self)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.url = f"http://{host}:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()

    # ---------------------------------------------------------------------

    def handle(self, request):
        url = urlparse(request.path)
        path = url.path.removeprefix("/api/v2/")
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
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
            return self.reply(request, 200, {"count": {"value": len({r["id"] for r in self.tables[table]})}})
        if path in LISTS:
            return self.reply(request, 200, self.list_page(path, query))
        if path in CURSOR_EXPORTS:
            return self.reply(request, 200, self.cursor_page(path, query))
        if path == "incremental/ticket_events.json":
            return self.reply(request, 200, self.events_page(query))
        return self.reply(request, 404, {"error": "InvalidEndpoint"})

    def reply(self, request, status: int, body: dict, headers: dict | None = None):
        data = json.dumps(body).encode()
        request.send_response(status)
        request.send_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            request.send_header(key, value)
        request.end_headers()
        request.wfile.write(data)

    def list_page(self, path: str, query: dict) -> dict:
        table, key, since = LISTS[path]
        rows = self.tables[table]
        if since and query.get("start_time"):
            rows = [r for r in rows if seconds(r.get(since)) >= int(query["start_time"])]
        size = int(query.get("page[size]", 100))
        start = int(query.get("page[after]", 0))
        page, more = rows[start : start + size], start + size < len(rows)
        params = {"page[size]": size, "page[after]": start + size}
        return {
            key: page,
            "meta": {"has_more": more, "after_cursor": str(start + size) if more else None},
            "links": {"next": f"{self.url}/api/v2/{path}?{urlencode(params)}" if more else None},
        }

    def cursor_page(self, path: str, query: dict) -> dict:
        table, key = CURSOR_EXPORTS[path]
        rows = self.tables[table]
        start = int(query.get("cursor") or 0)
        size = int(query.get("per_page", 1000))
        page = rows[start : start + size]
        end = start + len(page)
        return {key: page, "after_cursor": str(end), "end_of_stream": end >= len(rows), "count": len(page)}

    def events_page(self, query: dict) -> dict:
        comments = sorted(self.tables["zendesk_ticket_comments"], key=lambda c: (seconds(c["created_at"]), c["id"]))
        start = int(query.get("start_time") or 0)
        size = int(query.get("per_page", 1000))
        rest = [c for c in comments if seconds(c["created_at"]) >= start]
        page = rest[:size]
        if page:  # the rest of the last second too
            last = seconds(page[-1]["created_at"])
            page += [c for c in rest[size:] if seconds(c["created_at"]) == last]
        end = seconds(page[-1]["created_at"]) if page else start
        events = [
            {
                "id": c["id"] + 1,
                "ticket_id": c["ticket_id"],
                "timestamp": seconds(c["created_at"]),
                "created_at": c["created_at"],
                "event_type": "Audit",
                "child_events": [{**{k: v for k, v in c.items() if k != "ticket_id"}, "event_type": "Comment"}],
            }
            for c in page
        ]
        return {"ticket_events": events, "end_time": end, "end_of_stream": len(page) >= len(rest), "count": len(page)}
