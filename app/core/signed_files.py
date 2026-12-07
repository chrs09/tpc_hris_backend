"""Signed links for uploaded files (local storage, /uploads).

Files are stored and saved in the database with their plain link:
    https://api.../uploads/employees/106/contract.pdf

Every JSON response is rewritten on its way out (sign_json_links, called by
the middleware in app/main.py) so the app gets a signed link instead:
    https://api.../uploads/s/1765090800/9f3a7c.../employees/106/contract.pdf

- 1765090800 is when the link stops working, 60-70 minutes from now.
  Expiry is rounded up to the next 10 minutes, so the same file keeps the
  same link for 10 minutes and browsers / phones can cache the image.
- 9f3a7c... is an HMAC of the path and the expiry with the server's
  SECRET_KEY: changing the path or the time breaks it.
- The signature sits in the path, not a ?query, so links still end in
  .pdf / .jpg (the apps check that to choose how to show a file).

SignedStaticFiles serves /uploads and refuses unsigned or expired links,
except folders in PUBLIC_PREFIXES (attendance kiosk selfies, left public
for now).
"""

import hashlib
import hmac
import re
import time

from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles

from app.core.config import settings

LINK_SECONDS = 3600
ROUND_SECONDS = 600

# Left public for now (attendance kiosk selfies, work proof, missed time
# out references): /uploads/attendance/...
PUBLIC_PREFIXES = ("attendance/",)

SIGNED_PREFIX = "s/"

# A link to /uploads/<path>, with or without scheme + host, not already
# signed. Stops at the end of the JSON string.
_LINK_RE = re.compile(rb'((?:https?://[^"\s/]+)?/uploads/)(?!s/)([^"\s?#\\]+)')


def _secret() -> bytes:
    return (settings.SECRET_KEY or "").encode("utf-8")


def _signature(path: str, expires: int) -> str:
    message = f"{path}:{expires}".encode("utf-8")
    return hmac.new(_secret(), message, hashlib.sha256).hexdigest()[:32]


def _expires(now: float | None = None) -> int:
    now = int(now if now is not None else time.time())
    return (now // ROUND_SECONDS + 1) * ROUND_SECONDS + LINK_SECONDS


def is_public(path: str) -> bool:
    return path.startswith(PUBLIC_PREFIXES)


def signed_path(path: str, now: float | None = None) -> str:
    """'employees/106/a.pdf' -> 's/<expires>/<sig>/employees/106/a.pdf'."""
    path = path.lstrip("/")
    if is_public(path) or path.startswith(SIGNED_PREFIX):
        return path
    expires = _expires(now)
    return f"{SIGNED_PREFIX}{expires}/{_signature(path, expires)}/{path}"


def sign_json_links(body: bytes, now: float | None = None) -> bytes:
    """Sign every /uploads link inside a JSON response body."""
    if b"/uploads/" not in body:
        return body

    def replace(match):
        path = match.group(2).decode("utf-8", "replace")
        return match.group(1) + signed_path(path, now).encode("utf-8")

    return _LINK_RE.sub(replace, body)


def unsigned_path(path: str) -> str:
    """'s/<expires>/<sig>/employees/1/a.jpg' -> 'employees/1/a.jpg' (for
    code that turns a link back into a file on disk)."""
    if path.startswith(SIGNED_PREFIX):
        parts = path.split("/", 3)
        if len(parts) == 4:
            return parts[3]
    return path


def check(path: str, now: float | None = None, ignore_expiry: bool = False) -> tuple[str | None, str | None]:
    """Returns (file path, None) when the link may be served, else
    (None, reason). ignore_expiry: a link this server signed, even if
    expired (re-signing it for a logged-in user)."""
    if is_public(path):
        return path, None
    if not path.startswith(SIGNED_PREFIX):
        return None, "This file link isn't signed. Open the file again from the app."
    parts = path.split("/", 3)
    if len(parts) != 4 or not parts[1].isdigit():
        return None, "This file link isn't valid."
    _, expires_text, sig, rest = parts
    expires = int(expires_text)
    if not hmac.compare_digest(sig, _signature(rest, expires)):
        return None, "This file link isn't valid."
    if not ignore_expiry and expires < int(now if now is not None else time.time()):
        return None, "This file link has expired. Open the file again from the app."
    return rest, None


def refresh_link(url: str) -> str | None:
    """A fresh link for one this server signed earlier (any age); None
    when it isn't one."""
    marker = "/uploads/"
    head, found, path = (url or "").partition(marker)
    if not found:
        return None
    path = path.split("?", 1)[0].split("#", 1)[0]
    real, _ = check(path, ignore_expiry=True)
    if real is None:
        return None
    return f"{head}{marker}{signed_path(real)}"


class SignedStaticFiles(StaticFiles):
    """StaticFiles that serves only signed, unexpired links (and the
    public folders). Path checks (no ../) still come from StaticFiles."""

    async def get_response(self, path: str, scope):
        path = path.replace("\\", "/")
        real, reason = check(path)
        if real is None:
            return PlainTextResponse(reason, status_code=403)
        return await super().get_response(real, scope)
