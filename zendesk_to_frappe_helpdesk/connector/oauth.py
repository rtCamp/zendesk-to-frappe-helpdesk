"""Sign in to a Zendesk account with OAuth, as Zendesk's API tokens are being retired.

A System Manager creates an OAuth client in Zendesk's Admin Center (Apps and integrations > APIs > OAuth clients),
saves its identifier on the Connect step (and its secret, for a Confidential client), and signs in with Zendesk.
Every sign-in uses PKCE, so a Public client needs no secret. The app asks for the read scope only,
so the token can read the account and change nothing in it.

Zendesk's access tokens expire (30 minutes by default, 48 hours at most, as asked here) and each refresh replaces
both tokens. The tokens are kept, encrypted, in a file in the site's private folder rather than on the Settings: a
refresh can happen in the middle of a run, and writing the database there would commit the run's batch with it. A
file lock makes one process refresh at a time; the others read what it wrote.
"""

import base64
import hashlib
import json
import os
import secrets
import time
from urllib.parse import urlencode

import frappe
import requests
from frappe import _
from frappe.utils.password import decrypt, encrypt, get_decrypted_password

from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.zendesk_migration.source.zendesk_api import Refused, account_url

OAUTH = "OAuth"
SCOPE = "read"
TOKEN_LIFETIME = 172800  # Seconds: the longest access token Zendesk issues, so long pulls refresh rarely.
REFRESH_MARGIN = 600  # Seconds: refresh a token this close to expiry before using it.
STATE_LIFETIME = 600  # Seconds a sign-in may take between leaving for Zendesk and coming back.
TIMEOUT = 30
CALLBACK = "/api/method/zendesk_to_frappe_helpdesk.api.zendesk_oauth_callback"
STATE_KEY = "zendesk_migration_oauth_state:"


class OAuthError(conf.ConnectorError):
    pass


def enabled() -> bool:
    return (conf.zendesk_account().get("auth") or "") == OAUTH


def redirect_url(origin: str) -> str:
    """The URL to list under Redirect URLs on the Zendesk OAuth client, for a page served at *origin*."""
    return origin.rstrip("/") + CALLBACK


# ---------------------------------------------------------------------------
# The stored tokens
# ---------------------------------------------------------------------------


def token_path() -> str:
    return os.path.abspath(frappe.get_site_path("private", "zendesk_migration_oauth.json"))


def stored() -> dict:
    """The stored sign-in: {access_token, refresh_token, expires_at, user, account}, or {} when there is none."""
    try:
        with open(token_path()) as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        return {}
    try:
        for key in ("access_token", "refresh_token"):
            if data.get(key):
                data[key] = decrypt(data[key])
    except frappe.ValidationError:
        # Encrypted with another encryption key, as after a restore or a site move. The tokens cannot be used, so
        # drop them and let the admin sign in again, instead of failing every page that asks about the sign-in.
        frappe.clear_last_message()
        frappe.log_error(
            title="Zendesk sign-in could not be read",
            message=f"{token_path()} was encrypted with another encryption key, so it was removed. "
            "Sign in with Zendesk again on the Connect step.",
            defer_insert=True,  # A run may be checking the sign-in in the middle of its batch.
        )
        forget()
        return {}
    return data


def store(data: dict) -> None:
    out = dict(data)
    for key in ("access_token", "refresh_token"):
        if out.get(key):
            out[key] = encrypt(out[key])
    path = token_path()
    temporary = f"{path}.{os.getpid()}"
    with open(temporary, "w") as f:
        json.dump(out, f)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)  # Readers see the old file or the new one, never half of one.


def forget() -> None:
    """Drop the stored sign-in, as when the account or the OAuth client changes."""
    try:
        os.remove(token_path())
    except FileNotFoundError:
        pass


def status() -> dict:
    """What the page shows about the sign-in. No token leaves the server."""
    data = stored()
    account = conf.zendesk_account()
    current = bool(data.get("access_token")) and data.get("account") == account_url_or_blank(account.get("url"))
    return {"signed_in": current, "user": data.get("user") if current else ""}


def account_url_or_blank(url) -> str:
    try:
        return account_url(url)
    except Refused:
        return ""


# ---------------------------------------------------------------------------
# Signing in
# ---------------------------------------------------------------------------


def client_credentials() -> tuple[str, str]:
    """The OAuth client's identifier and secret. A Public client has no secret: PKCE alone proves the sign-in."""
    doc = conf.settings()
    secret = get_decrypted_password(conf.SETTINGS, conf.SETTINGS, "zendesk_oauth_client_secret", raise_exception=False)
    if not doc.zendesk_oauth_client_id:
        raise OAuthError(_("Save the OAuth client's identifier first."))
    return doc.zendesk_oauth_client_id, secret or ""


def with_secret(body: dict, secret: str) -> dict:
    return {**body, "client_secret": secret} if secret else body


def start(origin: str) -> str:
    """The Zendesk URL that asks the signed-in admin to let this site read the account.

    *origin* is where the page is served, so Zendesk sends the admin back to this same site.
    """
    if not origin.startswith(("https://", "http://")):
        raise OAuthError(_("The page's address could not be read."))
    base = account_url(conf.zendesk_account().get("url"))
    client_id, _secret = client_credentials()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    frappe.cache.set_value(
        STATE_KEY + state,
        {"user": frappe.session.user, "redirect_uri": redirect_url(origin), "verifier": verifier, "account": base},
        expires_in_sec=STATE_LIFETIME,
    )
    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_url(origin),
        "scope": SCOPE,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{base}/oauth/authorizations/new?{urlencode(query)}"


def finish(code: str | None, state: str | None, error: str | None = None, description: str | None = None) -> str:
    """Take Zendesk's answer to a sign-in, store the tokens and return who signed in. Raises OAuthError."""
    pending = frappe.cache.get_value(STATE_KEY + (state or "")) if state else None
    if not pending or pending.get("user") != frappe.session.user:
        raise OAuthError(_("This sign-in was not started from this page, or took too long. Sign in again."))
    frappe.cache.delete_value(STATE_KEY + state)
    if error:
        raise OAuthError(_("Zendesk did not allow the sign-in: {0}").format(description or error))
    if not code:
        raise OAuthError(_("Zendesk sent no authorization code. Sign in again."))
    client_id, secret = client_credentials()
    tokens = request_tokens(
        pending["account"],
        with_secret(
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": pending["redirect_uri"],
                "code_verifier": pending["verifier"],
                "scope": SCOPE,
            },
            secret,
        ),
    )
    user = who(pending["account"], tokens["access_token"])
    store({**tokens, "account": pending["account"], "user": user})
    return user


def request_tokens(base: str, body: dict) -> dict:
    """POST *body* to Zendesk's token endpoint: {access_token, refresh_token, expires_at}."""
    try:
        response = requests.post(f"{base}/oauth/tokens", json={**body, "expires_in": TOKEN_LIFETIME}, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise OAuthError(_("Zendesk could not be reached: {0}").format(e)) from e
    try:
        answer = response.json()
    except ValueError:
        answer = {}
    if response.status_code not in (200, 201) or not answer.get("access_token"):
        reason = answer.get("error_description") or answer.get("error") or f"HTTP {response.status_code}"
        raise OAuthError(_("Zendesk refused the sign-in: {0}").format(reason))
    lifetime = int(answer.get("expires_in") or TOKEN_LIFETIME)
    return {
        "access_token": answer["access_token"],
        "refresh_token": answer.get("refresh_token") or "",
        "expires_at": time.time() + lifetime,
    }


def who(base: str, access_token: str) -> str:
    """The signed-in user, as "Name (email)", once checked to be an admin of the account."""
    try:
        response = requests.get(
            f"{base}/api/v2/users/me.json", headers={"Authorization": f"Bearer {access_token}"}, timeout=TIMEOUT
        )
        me = response.json().get("user") or {}
    except (requests.RequestException, ValueError) as e:
        raise OAuthError(_("Zendesk could not say who signed in: {0}").format(e)) from e
    if me.get("role") != "admin":
        raise OAuthError(_("Sign in to Zendesk as an admin: the migration reads the account's settings and rules."))
    return f"{me.get('name') or ''} ({me.get('email') or ''})".strip()


# ---------------------------------------------------------------------------
# Using the tokens
# ---------------------------------------------------------------------------


def access_token(force: bool = False) -> str:
    """A current access token. Refreshes it when it is about to expire, or when *force*, after Zendesk refused it."""
    data = stored()
    if not data.get("access_token"):
        raise Refused(_("Sign in with Zendesk on the Connect step first."))
    if data.get("account") != account_url_or_blank(conf.zendesk_account().get("url")):
        raise Refused(_("The Zendesk sign-in is for another account. Sign in with Zendesk again on the Connect step."))
    if fresh(data) and not force:
        return data["access_token"]
    from frappe.utils.synchronization import filelock

    seen = data.get("access_token")
    with filelock("zendesk_migration_oauth", timeout=60):
        data = stored()  # Another process may have refreshed while this one waited.
        if fresh(data) and (not force or data.get("access_token") != seen):
            return data["access_token"]
        if not data.get("refresh_token"):
            raise Refused(_("The Zendesk sign-in has expired. Sign in with Zendesk again on the Connect step."))
        client_id, secret = client_credentials()
        try:
            tokens = request_tokens(
                data["account"],
                with_secret(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": data["refresh_token"],
                        "client_id": client_id,
                        "scope": SCOPE,
                    },
                    secret,
                ),
            )
        except OAuthError as e:
            raise Refused(
                _(
                    "The Zendesk sign-in could not be renewed ({0}). Sign in with Zendesk again on the Connect step."
                ).format(e)
            ) from e
        store({**data, **tokens})
        return tokens["access_token"]


def fresh(data: dict) -> bool:
    return bool(data.get("access_token")) and float(data.get("expires_at") or 0) - REFRESH_MARGIN > time.time()
