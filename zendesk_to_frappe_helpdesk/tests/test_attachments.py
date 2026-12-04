"""Copying attachments into the site's own storage (zendesk_migration/attachments.py).

A local HTTP server stands in for Zendesk.
"""

import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import frappe

from zendesk_to_frappe_helpdesk.connector import reset
from zendesk_to_frappe_helpdesk.zendesk_migration.attachments import AttachmentMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import profile_from_data, use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.source.adapter import adapt, connect
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import ERROR_COUNTER

from .utils import DUMMY_PROFILE, StepTestCase

TICKET = "910000"
PNG = b"\x89PNG\r\n\x1a\n zendesk attachment"


class AttachmentHandler(BaseHTTPRequestHandler):
    """Serves the PNG bytes for paths under /ok and 404 for every other path."""

    def do_GET(self):
        if self.path.startswith("/ok"):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(PNG)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


class TestAttachmentCopy(StepTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), AttachmentHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        super().tearDownClass()

    def setUp(self):
        # Two migrated comments, a public message and an internal note, and one whose ticket was left out.
        frappe.get_doc(
            {
                "doctype": "Communication",
                "name": "910001",
                "subject": "t",
                "reference_doctype": "HD Ticket",
                "reference_name": TICKET,
            }
        ).db_insert()
        frappe.get_doc(
            {
                "doctype": "Comment",
                "name": "910002",
                "comment_type": "Comment",
                "reference_doctype": "HD Ticket",
                "reference_name": TICKET,
            }
        ).db_insert()
        self.conn = connect(readonly=False, adapted=False)
        self.conn.cursor().execute(
            f"""CREATE TEMP TABLE t_comments AS SELECT * FROM (VALUES
                (910001, {TICKET}, true, '[{{"id": 8001, "file_name": "proof.png", "content_url": "{self.base}/ok"}}]'::jsonb),
                (910002, {TICKET}, false, '[{{"id": 8002, "file_name": "gone.pdf", "content_url": "{self.base}/missing"}}]'::jsonb),
                (910003, 999, true, '[{{"id": 8003, "file_name": "left-out.png", "content_url": "{self.base}/ok"}}]'::jsonb)
            ) t(id, ticket_id, public, attachments)"""
        )
        adapt(self.conn, {"tables": {"comments": "t_comments"}})
        use_profile(profile_from_data({"name": "t"}, "test"))  # Without attachments.file_url, files are copied.

    def tearDown(self):
        reset.delete_tickets([TICKET], lambda doctype, n: None)
        frappe.db.commit()
        self.conn.close()
        use_profile(DUMMY_PROFILE)

    def migration(self, **kwargs) -> AttachmentMigration:
        migration = AttachmentMigration(**kwargs)
        migration.postgres_conn = self.conn
        return migration

    def files(self) -> list:
        return frappe.get_all(
            "File",
            {"attached_to_name": ["in", ["910001", "910002", "910003", TICKET]]},
            ["name", "attached_to_doctype", "file_url", "file_name"],
            order_by="attached_to_doctype",
        )

    def test_files_land_in_the_sites_storage_and_a_failed_download_is_an_error(self):
        errors_before = ERROR_COUNTER.count
        self.migration(ticket_file_copies=True).run()
        files = self.files()
        # The message's attachment is stored, with a copy on the ticket. The note's download fails with 404,
        # and the left-out comment gets no file.
        self.assertEqual(
            [(file.attached_to_doctype, file.file_name) for file in files],
            [("Communication", "proof.png"), ("HD Ticket", "proof.png")],
        )
        self.assertEqual(files[0].file_url, files[1].file_url)
        with open(frappe.get_site_path(files[0].file_url.lstrip("/")), "rb") as stored:
            self.assertEqual(stored.read(), PNG)
        self.assertEqual(ERROR_COUNTER.count - errors_before, 1)

        # A re-run copies nothing it already has, and the missing file fails again.
        self.migration(ticket_file_copies=True).run()
        self.assertEqual(len(self.files()), 2)
        self.assertEqual(ERROR_COUNTER.count - errors_before, 2)

        # A reset deletes the copied file from storage, not only its record. It queues no job per file,
        # because thousands of them would fill the queue and fail the reset.
        path = frappe.get_site_path(files[0].file_url.lstrip("/"))
        with patch("frappe.enqueue") as enqueue:
            reset.delete_tickets([TICKET], lambda doctype, n: None)
        enqueue.assert_not_called()
        self.assertEqual(self.files(), [])
        self.assertFalse(os.path.exists(path))

    def test_files_placed_by_hand_are_not_copied(self):
        use_profile(profile_from_data({"name": "t", "attachments": {"file_url": "/files/{id}/{file_name}"}}, "t"))
        self.migration().run()
        self.assertEqual(self.files(), [])

    def test_the_zendesk_sign_in_goes_only_to_the_accounts_hosts(self):
        migration = self.migration()
        migration.config = {"zendesk": {"email": "agent@example.test", "token": "test-token"}}
        self.assertEqual(
            migration.auth_for("https://example.zendesk.com/attachments/token/x/?name=a.png"),
            ("agent@example.test/token", "test-token"),
        )
        self.assertIsNone(migration.auth_for(f"{self.base}/ok"))
