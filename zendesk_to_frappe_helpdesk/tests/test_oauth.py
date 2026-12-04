"""Signing in to Zendesk with OAuth: the sign-in, the stored tokens, their renewal and their use.

No test talks to Zendesk: its answers are stubbed, and the tokens go to a temporary file.
"""

import json
import os
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from cryptography.fernet import Fernet
from frappe.tests import UnitTestCase

from zendesk_to_frappe_helpdesk.connector import oauth, pull
from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.zendesk_migration.attachments import AttachmentMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.source import zendesk_api

from .test_connector import FakeSettings

BASE = "https://example.zendesk.com"
ORIGIN = "https://support.acme.test"


class Answer:
    def __init__(self, status: int, body: dict):
        self.status_code, self.body, self.headers, self.text = status, body, {}, json.dumps(body)

    def json(self):
        return self.body


class OAuthCase(UnitTestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = os.path.join(self.folder, "oauth.json")
        self.account = {"url": BASE, "auth": oauth.OAUTH}
        self.patches = [
            patch.object(oauth, "token_path", lambda: self.path),
            patch.object(conf, "zendesk_account", lambda: self.account),
            patch.object(oauth, "client_credentials", lambda: ("migration", "client-secret")),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        for name in os.listdir(self.folder):
            os.remove(os.path.join(self.folder, name))
        os.rmdir(self.folder)


class TestSignIn(OAuthCase):
    def test_start_asks_for_read_access_with_state_and_pkce(self):
        url = urlparse(oauth.start(ORIGIN))
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", f"{BASE}/oauth/authorizations/new")
        self.assertEqual(query["scope"], "read")
        self.assertEqual(query["redirect_uri"], ORIGIN + oauth.CALLBACK)
        self.assertEqual(query["code_challenge_method"], "S256")
        self.assertEqual(query["client_id"], "migration")
        pending = frappe.cache.get_value(oauth.STATE_KEY + query["state"])
        self.assertEqual(pending["user"], frappe.session.user)

    def test_finish_stores_the_tokens_encrypted_and_names_the_admin(self):
        state = parse_qs(urlparse(oauth.start(ORIGIN)).query)["state"][0]
        posted = []

        def post(url, json=None, timeout=None):
            posted.append((url, json))
            return Answer(201, {"access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 172800})

        def get(url, headers=None, timeout=None):
            self.assertEqual(headers["Authorization"], "Bearer access-1")
            return Answer(200, {"user": {"name": "Acme Admin", "email": "admin@acme.test", "role": "admin"}})

        with patch.object(oauth.requests, "post", post), patch.object(oauth.requests, "get", get):
            user = oauth.finish("the-code", state)
        self.assertEqual(user, "Acme Admin (admin@acme.test)")
        url, body = posted[0]
        self.assertEqual(url, f"{BASE}/oauth/tokens")
        self.assertEqual((body["grant_type"], body["code"], body["scope"]), ("authorization_code", "the-code", "read"))
        self.assertIn("code_verifier", body)
        self.assertEqual(body["client_secret"], "client-secret")
        with open(self.path) as f:
            raw = f.read()
        self.assertNotIn("access-1", raw)  # Encrypted at rest.
        self.assertEqual(oauth.stored()["access_token"], "access-1")
        self.assertEqual(oauth.status(), {"signed_in": True, "user": "Acme Admin (admin@acme.test)"})
        self.assertIsNone(frappe.cache.get_value(oauth.STATE_KEY + state))  # A state works once.

    def test_a_public_client_signs_in_without_a_secret(self):
        state = parse_qs(urlparse(oauth.start(ORIGIN)).query)["state"][0]
        posted = []

        def post(url, json=None, timeout=None):
            posted.append(json)
            return Answer(201, {"access_token": "a", "refresh_token": "r", "expires_in": 172800})

        with (
            patch.object(oauth, "client_credentials", lambda: ("migration", "")),
            patch.object(oauth.requests, "post", post),
            patch.object(oauth.requests, "get", lambda *a, **k: Answer(200, {"user": {"role": "admin"}})),
        ):
            oauth.finish("code", state)
        self.assertNotIn("client_secret", posted[0])
        self.assertIn("code_verifier", posted[0])

    def test_finish_refuses_an_unknown_state_and_a_denied_sign_in(self):
        with self.assertRaises(oauth.OAuthError):
            oauth.finish("code", "made-up")
        state = parse_qs(urlparse(oauth.start(ORIGIN)).query)["state"][0]
        with self.assertRaisesRegex(oauth.OAuthError, "did not allow"):
            oauth.finish(None, state, "access_denied", "The end-user denied the request")

    def test_finish_refuses_someone_who_is_not_an_admin(self):
        state = parse_qs(urlparse(oauth.start(ORIGIN)).query)["state"][0]
        with (
            patch.object(oauth.requests, "post", lambda *a, **k: Answer(201, {"access_token": "a", "expires_in": 60})),
            patch.object(oauth.requests, "get", lambda *a, **k: Answer(200, {"user": {"role": "agent"}})),
            self.assertRaisesRegex(oauth.OAuthError, "as an admin"),
        ):
            oauth.finish("code", state)
        self.assertEqual(oauth.stored(), {})


class TestTokens(OAuthCase):
    def store(self, expires_in: float, access="access-1", refresh="refresh-1"):
        oauth.store(
            {"access_token": access, "refresh_token": refresh, "expires_at": time.time() + expires_in, "account": BASE}
        )

    def test_a_fresh_token_is_used_as_it_is(self):
        self.store(3600)
        with patch.object(oauth.requests, "post", side_effect=AssertionError("no refresh")):
            self.assertEqual(oauth.access_token(), "access-1")

    def test_a_token_about_to_expire_is_renewed_and_both_tokens_rotate(self):
        self.store(60)
        posted = []

        def post(url, json=None, timeout=None):
            posted.append(json)
            return Answer(200, {"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 172800})

        with patch.object(oauth.requests, "post", post):
            self.assertEqual(oauth.access_token(), "access-2")
        self.assertEqual((posted[0]["grant_type"], posted[0]["refresh_token"]), ("refresh_token", "refresh-1"))
        self.assertEqual(oauth.stored()["refresh_token"], "refresh-2")

    def test_a_refused_renewal_asks_for_a_new_sign_in(self):
        self.store(60)
        with (
            patch.object(oauth.requests, "post", lambda *a, **k: Answer(400, {"error": "invalid_grant"})),
            self.assertRaisesRegex(zendesk_api.Refused, "Sign in with Zendesk again"),
        ):
            oauth.access_token()

    def test_tokens_from_another_encryption_key_are_dropped_not_raised(self):
        other_key = Fernet.generate_key().decode()
        with open(self.path, "w") as f:
            json.dump(
                {
                    "access_token": oauth.encrypt("access-1", other_key),
                    "refresh_token": oauth.encrypt("refresh-1", other_key),
                    "expires_at": time.time() + 3600,
                    "account": BASE,
                },
                f,
            )
        with patch.object(frappe, "log_error") as logged:
            self.assertEqual(oauth.status(), {"signed_in": False, "user": ""})
        logged.assert_called_once()
        self.assertFalse(os.path.exists(self.path))
        self.assertNotIn("Encryption key is invalid", str(frappe.local.message_log))
        with self.assertRaisesRegex(zendesk_api.Refused, "Sign in with Zendesk"):
            oauth.access_token()

    def test_no_sign_in_or_another_account_is_refused(self):
        with self.assertRaisesRegex(zendesk_api.Refused, "Sign in with Zendesk"):
            oauth.access_token()
        self.store(3600)
        self.account = {"url": "https://other.zendesk.com", "auth": oauth.OAUTH}
        with self.assertRaisesRegex(zendesk_api.Refused, "another account"):
            oauth.access_token()
        self.assertFalse(oauth.status()["signed_in"])

    def test_pull_client_signs_in_with_the_bearer_token(self):
        self.store(3600)
        sent = []

        def get(url, params=None, auth=None, headers=None, timeout=None):
            sent.append((auth, headers))
            return Answer(200, {"count": {"value": 3}})

        api = pull.client()
        api.session = SimpleNamespace(get=get)
        self.assertEqual(api.get("tickets/count.json")["count"]["value"], 3)
        self.assertEqual(sent, [(None, {"Authorization": "Bearer access-1"})])


class TestBearerClient(UnitTestCase):
    def test_a_refused_token_is_renewed_once_then_reported(self):
        tokens = iter(["old", "new", "new", "new"])
        renewals, sent = [], []

        def bearer(force):
            if force:
                renewals.append(True)
            return next(tokens)

        answers = iter([Answer(401, {"error": "invalid_token"}), Answer(200, {"ok": 1})])

        def get(url, params=None, auth=None, headers=None, timeout=None):
            sent.append(headers["Authorization"])
            return next(answers)

        api = zendesk_api.Client(BASE, bearer=bearer, session=SimpleNamespace(get=get), sleep=lambda s: None)
        self.assertEqual(api.get("users/me.json"), {"ok": 1})
        self.assertEqual((renewals, sent), ([True], ["Bearer old", "Bearer new"]))

        api.session = SimpleNamespace(get=lambda *a, **k: Answer(401, {"error": "invalid_token"}))
        tokens = iter(["x", "y", "z"])
        with self.assertRaisesRegex(zendesk_api.Refused, "sign in with Zendesk again"):
            api.get("users/me.json")

    def test_neither_token_nor_sign_in_is_refused(self):
        with self.assertRaisesRegex(zendesk_api.Refused, "sign in with Zendesk"):
            zendesk_api.Client(BASE)


class TestAttachmentsAndSettings(OAuthCase):
    def test_attachment_downloads_send_the_bearer_token_to_zendesk_hosts_only(self):
        step = AttachmentMigration.__new__(AttachmentMigration)
        step.config = {"zendesk": {"auth": oauth.OAUTH}}
        step.profile = SimpleNamespace(get=lambda *a, default=None: default)
        step.access_token = "access-1"
        sign = step.auth_for("https://example.zendesk.com/attachments/token/abc")
        request = sign(SimpleNamespace(headers={}))
        self.assertEqual(request.headers["Authorization"], "Bearer access-1")
        self.assertIsNone(step.auth_for("https://files.example.test/abc"))
        self.assertIsNone(step.auth_for("http://example.zendesk.com/abc"))

    def test_changing_the_account_or_client_forgets_the_sign_in(self):
        oauth.store({"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 3600, "account": BASE})
        doc = FakeSettings(zendesk_url=BASE, zendesk_auth=oauth.OAUTH, zendesk_oauth_client_id="migration")
        with patch.object(conf, "settings", return_value=doc), patch.object(conf, "read", return_value={}):
            conf.save({"zendesk_oauth_client_id": "migration"})
            self.assertTrue(os.path.exists(self.path))
            conf.save({"zendesk_oauth_client_id": "another-client"})
        self.assertFalse(os.path.exists(self.path))
