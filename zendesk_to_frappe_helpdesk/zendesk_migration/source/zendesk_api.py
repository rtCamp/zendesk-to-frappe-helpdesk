"""The Zendesk API, as a pull reads it: an admin's email and API token, one page at a time, within
Zendesk's rate limits.

Zendesk answers a request over its limit with 429 and the seconds to wait in Retry-After. A short wait is
slept here. A longer one raises RateLimited, so the job can end and the run resume when the wait is over,
instead of holding a worker. Pacing to Retry-After rather than to a fixed rate fits every Zendesk plan and
the High Volume add-on alike. Timeouts and 5xx answers are retried a few times, with a smaller page for an
export that timed out, as Zendesk advises. A request Zendesk refuses with any other 4xx is never retried.
"""

import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import requests

TIMEOUT = 120  # Seconds per request.
RETRIES = 3  # For timeouts and 5xx answers.
MAX_SLEEP = 60  # Longer rate-limit waits end the job (RateLimited).
MIN_PAGE = 100


class ZendeskError(Exception):
    pass


class Refused(ZendeskError):
    """Zendesk refused the request (4xx). Retrying will not help until a person fixes the cause."""

    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message)
        self.status = status  # The HTTP status Zendesk answered with, when it answered.


class RateLimited(ZendeskError):
    def __init__(self, seconds: int):
        super().__init__(f"Zendesk's rate limit: retry in {seconds} s")
        self.seconds = seconds


def account_url(value: str) -> str:
    """Return the account's base URL from a subdomain ("acme"), a host or a URL.

    The scheme is https unless the URL gives another."""
    value = (value or "").strip().rstrip("/")
    if not value:
        raise Refused("Set the Zendesk account URL, such as https://example.zendesk.com.")
    url = urlparse(value if "://" in value else f"https://{value}")
    host = url.hostname or ""
    if "." not in host:
        host = f"{host}.zendesk.com"
    return f"{url.scheme}://{host}" + (f":{url.port}" if url.port else "")


class Client:
    def __init__(
        self,
        url: str,
        email: str = "",
        token: str = "",
        session=None,
        sleep=None,
        on_wait=None,
        retries=RETRIES,
        timeout=TIMEOUT,
        max_sleep=MAX_SLEEP,
        bearer=None,
    ):
        """*bearer*, for an OAuth sign-in, is called for the access token: bearer(False) for the current one, and
        bearer(True) for a renewed one once Zendesk refuses it. Without it, the admin's email and API token sign in."""
        if not (bearer or (email and token)):
            raise Refused("Set the Zendesk admin email and API token, or sign in with Zendesk.")
        self.base = account_url(url)
        self.origin = urlparse(self.base)[:2]  # Scheme and host. The token is sent nowhere else.
        self.bearer = bearer
        self.auth = None if bearer else (f"{email}/token", token)
        self.session = session or requests.Session()
        self.sleep = sleep or time.sleep
        self.on_wait = on_wait or (lambda seconds: None)  # Called before each rate-limit sleep.
        self.retries = retries  # Tries after the first, for connection errors, timeouts and 5xx answers.
        self.timeout = timeout  # Seconds per request.
        self.max_sleep = max_sleep  # Longer rate-limit waits raise RateLimited instead of sleeping.
        self.headers = {}  # The last answer's headers, which carry Zendesk's rate-limit budget.

    def url(self, path: str) -> str:
        """Return the URL for an API path or a next-page URL Zendesk gave, only ever on the account's own host."""
        if "://" not in path:
            return f"{self.base}/api/v2/{path.lstrip('/')}"
        if urlparse(path)[:2] != self.origin:
            raise ZendeskError(f"Zendesk pointed to another host: {path}")
        return path

    def get(self, path: str, params: dict | None = None) -> dict:
        url, params = self.url(path), dict(params or {})
        failures, renewed = 0, False
        while True:
            try:
                headers = {"Authorization": f"Bearer {self.bearer(False)}"} if self.bearer else None
                response = self.session.get(url, params=params, auth=self.auth, headers=headers, timeout=self.timeout)
            except requests.RequestException as e:
                failures = self.retry(failures, f"{type(e).__name__}: {e}", params)
                continue
            if response.status_code == 429:
                seconds = int(float(response.headers.get("Retry-After") or 60))
                if seconds > self.max_sleep:
                    raise RateLimited(seconds)
                self.on_wait(seconds)
                self.sleep(seconds)
                continue
            if response.status_code == 401 and self.bearer and not renewed:
                self.bearer(True)  # An expired or revoked access token: renew it once, then ask again.
                renewed = True
                continue
            if response.status_code in (401, 403):
                check = "sign in with Zendesk again" if self.bearer else "check the email and API token"
                raise Refused(
                    f"Zendesk refused the sign-in (HTTP {response.status_code}): {check}.", response.status_code
                )
            if response.status_code >= 500:
                failures = self.retry(failures, f"HTTP {response.status_code}", params)
                continue
            if response.status_code != 200:
                raise Refused(
                    f"Zendesk answered HTTP {response.status_code} for {path}: {response.text[:300]}",
                    response.status_code,
                )
            self.headers = response.headers
            return response.json()

    def served_at(self) -> float | None:
        """When Zendesk answered the last request, by its own clock (the Date header), in Unix seconds."""
        try:
            return parsedate_to_datetime(self.headers["Date"]).timestamp()
        except (KeyError, TypeError, ValueError):
            return None

    def retry(self, failures: int, reason: str, params: dict) -> int:
        """Wait before another try, with a smaller page. Raises once the tries are used up.

        Incremental exports size their pages with per_page and cursor-paged lists with page[size]. A next-page
        URL from Zendesk carries its size in the URL itself, so only a first page can be made smaller.
        """
        if failures >= self.retries:
            tries = f" after {self.retries + 1} tries" if self.retries else ""
            raise ZendeskError(f"Zendesk did not answer{tries}: {reason}")
        for size_param in ("per_page", "page[size]"):
            if params.get(size_param, 0) > MIN_PAGE:
                params[size_param] = max(MIN_PAGE, params[size_param] // 2)
        self.sleep(5 * 2**failures)
        return failures + 1

    def count(self, what: str) -> int | None:
        """Return Zendesk's count of tickets or users, or None when it has none.

        The count is approximate on large accounts."""
        try:
            return int(self.get(f"{what}/count.json")["count"]["value"])
        except (ZendeskError, KeyError, TypeError, ValueError):
            return None
