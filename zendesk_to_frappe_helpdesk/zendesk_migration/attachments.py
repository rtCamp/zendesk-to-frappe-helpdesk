"""Copy ticket attachments into the site's own storage.

When the profile sets no attachments.file_url, which is the default, the ticket step writes no attachment
Files. This step then downloads each attachment of a migrated comment from Zendesk and saves it as a File
document, so whatever storage the site uses holds it: its disk, an S3 or Azure app, or Frappe Cloud's. When
the profile sets attachments.file_url, the Files link to copies the team placed there, and this step has
nothing to do.

A File is named by its attachment id, as the linked ones are, so a re-run downloads only what is missing.
A failed download is logged as an error that names the attachment and its ticket. The Zendesk API
credentials, when configured, are sent only to the account's own hosts.
"""

import mimetypes
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import frappe
from psycopg2 import sql

from .base import NOTE, ZendeskMigrationBase
from .profile import active_profile

PAGE = 200  # Comments with attachments per page
WORKERS = 8  # Downloads at a time
TIMEOUT = 60  # Seconds per download


class AttachmentMigration(ZendeskMigrationBase):
    access_token = None  # With an OAuth sign-in: the token the worker threads send, fetched between chunks.

    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "zendesk_ticket_comments")
        # Each attachment gets one File on its comment. True also adds a copy on the ticket, for Desk's sidebar.
        kwargs.setdefault("ticket_file_copies", False)
        kwargs.setdefault("workers", WORKERS)
        # Called after each committed page: a pull and migrate run beats its heartbeat and pulls meanwhile.
        kwargs.setdefault("on_page", None)
        super().__init__("File", **kwargs)
        self.profile = active_profile()

    def migrate(self):
        if self.profile.get("attachments", "file_url"):
            self._logger.info("Attachments link to attachments.file_url: nothing to copy.")
            return
        copied = failed = 0
        after = None
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            while comments := self.page(after):
                after = comments[-1][0]
                items = self.missing(comments)
                # At most one download per worker is held in memory at a time, however many a page has.
                for start in range(0, len(items), self.workers):
                    chunk = items[start : start + self.workers]
                    self.access_token = self.current_token()
                    for item, result in zip(chunk, pool.map(self.download, chunk), strict=True):
                        if isinstance(result, Exception):
                            failed += 1
                            self.fail(item, result)
                        elif not self.dry_run:
                            copied += self.save(item, result)
                frappe.db.commit()
                if self.on_page:
                    self.on_page()
        self._logger.info("Attachments: %s copied into the site's storage, %s failed.", copied, failed)

    def page(self, after) -> list[tuple]:
        """The next comments that have attachments, by id, as (id, ticket_id, public, attachments) rows."""
        query = sql.SQL(
            """SELECT DISTINCT ON (id) id, ticket_id, public, attachments FROM {}
            WHERE (%s IS NULL OR id > %s) AND jsonb_typeof(attachments) = 'array' AND attachments <> '[]'::jsonb
            ORDER BY id LIMIT %s"""
        ).format(sql.Identifier(self.collection_name))
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(query, (after, after, PAGE))
            return cursor.fetchall()

    def missing(self, comments) -> list[dict]:
        """The attachments of migrated comments that the site has no File for yet.

        A comment whose public flag is NULL was loaded as an internal note, as the ticket step does. Each
        item names the ticket its comment is on, which `ticket run-missing` names differently from Zendesk.
        """
        items = []
        for comment_id, ticket_id, public, attachments in comments:
            doctype = "Communication" if public else NOTE
            for attachment in attachments:
                key = attachment.get("id")
                items.append(
                    {
                        "key": key,
                        "ticket": str(ticket_id),
                        "doctype": doctype,
                        "docname": str(comment_id),
                        "name": self.deterministic_name("file", key, doctype),
                        "file_name": self.profile.attachment_file_names.get(key)
                        or attachment.get("file_name")
                        or str(key),
                        "url": attachment.get("content_url"),
                    }
                )
        tickets = {
            (doctype, row.name): row.reference_name
            for doctype in ("Communication", NOTE)
            for row in frappe.get_all(
                doctype,
                {"name": ["in", [item["docname"] for item in items if item["doctype"] == doctype] or [""]]},
                ["name", "reference_name"],
            )
        }
        present = set(frappe.get_all("File", {"name": ["in", [item["name"] for item in items] or [""]]}, pluck="name"))
        missing = []
        for item in items:
            key = (item["doctype"], item["docname"])
            if key in tickets and item["name"] not in present:
                missing.append({**item, "ticket": str(tickets[key] or item["ticket"])})
        return missing

    def download(self, item: dict) -> bytes | Exception:
        """The attachment's bytes, or the reason there are none.

        Runs in a worker thread, so it must not touch the database.
        """
        import requests

        if not item["url"]:
            return ValueError("the export has no content_url for it")
        try:
            with requests.get(item["url"], auth=self.auth_for(item["url"]), timeout=TIMEOUT) as response:
                if response.status_code != 200:
                    return ValueError(f"Zendesk answered HTTP {response.status_code}")
                return response.content
        except requests.RequestException as error:
            return error

    def current_token(self) -> str | None:
        """The OAuth access token, renewed when it is about to expire, or None without an OAuth sign-in.

        Runs in the main thread: renewing it may wait on another process."""
        if (self.config.get("zendesk") or {}).get("auth") != "OAuth":
            return None
        from zendesk_to_frappe_helpdesk.connector import oauth

        return oauth.access_token()

    def auth_for(self, url: str):
        """The Zendesk API credentials for an https URL on the account's own hosts, when configured.

        Returns None for any other host, and for plain http, which would send them in the clear.
        """
        zendesk = self.config.get("zendesk") or {}
        if not (self.access_token or (zendesk.get("email") and zendesk.get("token"))):
            return None
        parsed = urlparse(url)
        if parsed.scheme != "https":
            return None
        host = parsed.hostname or ""
        if host.endswith(".zendesk.com") or host in self.profile.get("zendesk", "hosts", default=[]):
            if self.access_token:
                return bearer(self.access_token)
            return (f"{zendesk['email']}/token", zendesk["token"])
        return None

    def save(self, item: dict, content: bytes) -> int:
        """Save one attachment as a File on its comment through Frappe, so the site's storage takes it.

        With ticket_file_copies, a public reply's file is listed on its ticket too. Returns the number of Files saved.
        """
        frappe.db.savepoint("attachment")
        try:
            file = frappe.get_doc(
                {
                    "doctype": "File",
                    "file_name": item["file_name"],
                    "attached_to_doctype": item["doctype"],
                    "attached_to_name": item["docname"],
                    "is_private": 1,
                    "content": content,
                }
            ).insert(ignore_permissions=True, set_name=item["name"])
            if self.ticket_file_copies and item["doctype"] != NOTE:
                # An internal note's file gets no copy: the ticket's customer could read it there.
                # The copy points at the same stored file and is written as a row like the comment's, as linked
                # Files are. An insert would rename it, because its name is already taken in the folder.
                copy = frappe.get_doc(
                    {
                        **{
                            field: file.get(field)
                            for field in ("file_name", "file_url", "file_size", "content_hash", "folder")
                        },
                        "doctype": "File",
                        "file_type": mimetypes.guess_type(item["file_name"])[0],
                        "attached_to_doctype": "HD Ticket",
                        "attached_to_name": item["ticket"],
                        "is_private": 1,
                        "owner": file.owner,
                        "creation": file.creation,
                        "modified": file.modified,
                        "modified_by": file.modified_by,
                    }
                )
                copy.name = self.deterministic_name("file", item["key"], "HD Ticket")
                copy.db_insert()
        except Exception as error:
            frappe.db.rollback(save_point="attachment")
            self.fail(item, error)
            return 0
        return 2 if self.ticket_file_copies and item["doctype"] != NOTE else 1

    def fail(self, item: dict, reason: Exception):
        self._logger.error(
            "Attachment %s (%s) of ticket %s not copied: %s", item["key"], item["file_name"], item["ticket"], reason
        )
        self.error_csv.add_row([item["key"], str(reason), item["url"]])


def bearer(token: str):
    """A requests auth that sends *token* as an OAuth bearer token."""

    def sign(request):
        request.headers["Authorization"] = f"Bearer {token}"
        return request

    return sign
