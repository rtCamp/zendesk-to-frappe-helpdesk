"""Attachments copied into the site's own storage.

With no attachments.file_url in the profile (the default), the ticket step writes no attachment Files: this
step downloads each attachment of a migrated comment from Zendesk and saves it as a File document, so
whatever storage the site uses holds it (its disk, an S3 or Azure app, Frappe Cloud's). A profile with
attachments.file_url links to files the team placed there itself, and this step has nothing to do.

A File is named by its attachment id, as the linked ones are, so a re-run downloads only what is missing.
A download that fails is an error naming the attachment and its ticket, never a silent gap. The Zendesk
API sign-in, when configured, is sent only to the account's own hosts.
"""

import mimetypes
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import frappe
from psycopg2 import sql

from .base import ZendeskMigrationBase
from .profile import active_profile

PAGE = 200  # comments with attachments per page
WORKERS = 8  # downloads at a time
TIMEOUT = 60  # seconds per download


class AttachmentMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "zendesk_ticket_comments")
        # One File per attachment, on its comment; True adds a copy on the ticket (Desk's sidebar list).
        kwargs.setdefault("ticket_file_copies", False)
        kwargs.setdefault("workers", WORKERS)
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
                for item, result in zip(items, pool.map(self.download, items), strict=True):
                    if isinstance(result, Exception):
                        failed += 1
                        self.fail(item, result)
                    elif not self.dry_run:
                        copied += self.save(item, result)
                frappe.db.commit()
        self._logger.info("Attachments: %s copied into the site's storage, %s failed.", copied, failed)

    def page(self, after) -> list[tuple]:
        """The next comments that have attachments, by id: (id, ticket_id, public, attachments)."""
        query = sql.SQL(
            """SELECT DISTINCT ON (id) id, ticket_id, public, attachments FROM {}
            WHERE (%s IS NULL OR id > %s) AND jsonb_typeof(attachments) = 'array' AND attachments <> '[]'::jsonb
            ORDER BY id LIMIT %s"""
        ).format(sql.Identifier(self.collection_name))
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(query, (after, after, PAGE))
            return cursor.fetchall()

    def missing(self, comments) -> list[dict]:
        """The attachments of migrated comments that the site has no File for yet."""
        items = []
        for comment_id, ticket_id, public, attachments in comments:
            doctype = "HD Ticket Comment" if public is False else "Communication"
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
        migrated = {
            (doctype, name)
            for doctype in ("Communication", "HD Ticket Comment")
            for name in frappe.get_all(
                doctype,
                {"name": ["in", [i["docname"] for i in items if i["doctype"] == doctype] or [""]]},
                pluck="name",
            )
        }
        present = set(frappe.get_all("File", {"name": ["in", [i["name"] for i in items] or [""]]}, pluck="name"))
        return [i for i in items if (i["doctype"], i["docname"]) in migrated and i["name"] not in present]

    def download(self, item: dict) -> bytes | Exception:
        """The attachment's bytes, or the reason there are none. Runs in a worker thread: no database."""
        import requests

        if not item["url"]:
            return ValueError("the export has no content_url for it")
        try:
            with requests.get(item["url"], auth=self.auth_for(item["url"]), timeout=TIMEOUT) as response:
                if response.status_code != 200:
                    return ValueError(f"Zendesk answered HTTP {response.status_code}")
                return response.content
        except requests.RequestException as e:
            return e

    def auth_for(self, url: str):
        """The Zendesk API sign-in for the account's own hosts, when configured; never for another host."""
        zendesk = self.config.get("zendesk") or {}
        if not (zendesk.get("email") and zendesk.get("token")):
            return None
        host = urlparse(url).hostname or ""
        if host.endswith(".zendesk.com") or host in self.profile.get("zendesk", "hosts", default=[]):
            return (f"{zendesk['email']}/token", zendesk["token"])
        return None

    def save(self, item: dict, content: bytes) -> int:
        """Save one attachment as a File on its comment (and on its ticket with ticket_file_copies), through
        Frappe, so the site's storage takes it. Returns the Files saved."""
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
            if self.ticket_file_copies:
                # The same stored file, listed on the ticket too: a row like the comment's, as linked Files are
                # written (an insert would rename it, its name being taken in the folder).
                copy = frappe.get_doc(
                    {
                        **{f: file.get(f) for f in ("file_name", "file_url", "file_size", "content_hash", "folder")},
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
        except Exception as e:
            frappe.db.rollback(save_point="attachment")
            self.fail(item, e)
            return 0
        return 2 if self.ticket_file_copies else 1

    def fail(self, item: dict, reason: Exception):
        self._logger.error(
            "Attachment %s (%s) of ticket %s not copied: %s", item["key"], item["file_name"], item["ticket"], reason
        )
        self.error_csv.add_row([item["key"], str(reason), item["url"]])
