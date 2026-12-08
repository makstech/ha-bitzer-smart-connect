"""Headless OIDC login for Bitzer Smart Connect.

Signs in as the mobile app's client against the Keycloak realm (authorization code + PKCE, renewed
by refresh token); yields its
bearer access token plus the www app's cookie session (silent authorization_code flow).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import html as html_lib
import json
import logging
import re
import secrets
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import aiohttp

from ..const import (
    HTTP_TIMEOUT,
    LOGIN_BASE,
    OIDC_AUTHORIZE_URL,
    OIDC_CLIENT_ID,
    OIDC_REDIRECT_URI,
    OIDC_SCOPE,
    OIDC_TOKEN_URL,
    WWW_BASE,
)
from .models import Token

_LOGGER = logging.getLogger(__name__)

_REDIRECT_CODES = (301, 302, 303, 307, 308)
_TOKEN_RE = re.compile(
    r'name=["\']__RequestVerificationToken["\'][^>]*value=["\']([^"\']+)["\']'
)


class BitzerAuthError(Exception):
    """Base error for the auth layer."""


class CannotConnect(BitzerAuthError):
    """Unable to reach the service."""


class InvalidAuth(BitzerAuthError):
    """Credentials were rejected."""


class BitzerAuth:
    """Owns the credentialed session and hands out valid access tokens."""

    def __init__(self, username: str, password: str) -> None:
        self._username = username
        self._password = password
        self._session = aiohttp.ClientSession(
            cookie_jar=aiohttp.CookieJar(),
            timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT),
            headers={"User-Agent": "ha-bitzer-smart-connect"},
        )
        self._token: Token | None = None
        self._refresh_token: str | None = None
        self._lock = asyncio.Lock()  # one renewal at a time: a refresh token is single-use
        self._www_ready = False

    @property
    def session(self) -> aiohttp.ClientSession:
        return self._session

    async def async_close(self) -> None:
        await self._session.close()

    # -- public -----------------------------------------------------------------

    async def async_login(self) -> Token:
        """Log in with the credentials and store a fresh access token."""
        async with self._lock:
            return await self._login()

    async def async_access_token(self) -> str:
        """Return a valid Bearer token, renewing it if needed."""
        async with self._lock:
            expired = self._token is None or not self._token.is_valid(datetime.now(timezone.utc))
            if expired and not await self._refresh():
                await self._login()
        assert self._token is not None
        return self._token.access_token

    def invalidate_token(self) -> None:
        """Drop a token the API rejected, so the next request renews it."""
        self._token = None

    async def async_bearer_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {await self.async_access_token()}"}

    @property
    def user_id(self) -> str | None:
        """The OIDC subject (used for boundary lookups), from the id/access token claims."""
        if self._token is None:
            return None
        claims = _jwt_claims(self._token.id_token) or _jwt_claims(self._token.access_token)
        # Keycloak's ``sub`` is its own UUID; a mapped platform user id, when present, wins.
        return claims.get("userid") or claims.get("user_id") or claims.get("sub")

    async def async_ensure_www_session(self) -> None:
        """Establish the ``www`` MVC cookie session (needed for Configurations/Save)."""
        await self.async_access_token()  # ensures IdP session cookie exists
        if self._www_ready:
            return
        await self._establish_www_session()
        self._www_ready = True

    async def async_csrf_token(self, device_id: int) -> str:
        """Fetch a fresh antiforgery token from the config page (www session must exist)."""
        await self.async_ensure_www_session()
        html = await self._text(
            "GET", f"{WWW_BASE}/Configurations?deviceId={device_id}"
        )
        m = _TOKEN_RE.search(html)
        if not m:
            # session may have lapsed; re-establish once and retry
            self._www_ready = False
            await self.async_ensure_www_session()
            html = await self._text("GET", f"{WWW_BASE}/Configurations?deviceId={device_id}")
            m = _TOKEN_RE.search(html)
        if not m:
            raise CannotConnect("could not obtain antiforgery token")
        return m.group(1)

    def invalidate_www_session(self) -> None:
        self._www_ready = False

    # -- login ------------------------------------------------------------------

    async def _login(self) -> Token:
        """Authorization code + PKCE, submitting the credentials when the IdP asks for them."""
        self._www_ready = False  # a fresh token means the www session must be re-established
        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(16)
        q = urllib.parse.urlencode(
            {
                "client_id": OIDC_CLIENT_ID,
                "redirect_uri": OIDC_REDIRECT_URI,
                "response_type": "code",
                "scope": OIDC_SCOPE,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        url = f"{OIDC_AUTHORIZE_URL}?{q}"
        submitted = False
        for _ in range(12):
            if url.startswith(OIDC_REDIRECT_URI):
                granted = await self._token_grant(
                    {
                        "grant_type": "authorization_code",
                        "code": _code_from_redirect(url, state),
                        "redirect_uri": OIDC_REDIRECT_URI,
                        "code_verifier": verifier,
                    }
                )
                if not granted:
                    raise CannotConnect("authorization code rejected")
                return self._token
            status, headers, body = await self._raw("GET", url)
            form = _login_form(url, body) if status == 200 and not submitted else None
            if form is not None:
                loc, _ = await self._submit_credentials(url, form)
                submitted = True
            else:
                loc = headers.get("Location", "")
            if not loc:
                raise CannotConnect(
                    f"unexpected authorize response {status} at {urllib.parse.urlsplit(url).path}"
                )
            url = _abs(url, loc)
        raise CannotConnect("authorize did not resolve to a code")

    async def _submit_credentials(
        self, page_url: str, form: _Form, *, allow_form_post: bool = False
    ) -> tuple[str, str]:
        """POST the IdP's login form; returns ``(redirect, page)`` that continues the flow.

        ``page`` is set (and ``redirect`` empty) only when ``allow_form_post`` and the IdP answered
        with a response_mode=form_post page for the www app (Keycloak does this right after login).

        Works for both the Keycloak form (username/password/rememberMe, posted to a separate
        login-actions URL) and the legacy IdentityServer form (Username/Password/RememberLogin
        plus antiforgery and time-zone fields, posted back to the page itself).
        """
        data = form.fields()
        data[form.username_field or "username"] = self._username
        data[form.password_field] = self._password
        if "rememberMe" in form.checkboxes:
            data["rememberMe"] = "on"
        if "RememberLogin" in form.checkboxes or "RememberLogin" in data:
            data["RememberLogin"] = "true"
        if "ClientTimezoneOffsetMinutes" in data or "ClientTimeZoneOffset" in data:
            off_min, off_enc = _tz_fields()
            data["ClientTimezoneOffsetMinutes"] = off_min
            data["ClientTimeZoneOffset"] = off_enc

        status, headers, body = await self._raw(
            "POST",
            form.action,
            data=data,
            headers={"Origin": LOGIN_BASE, "Referer": page_url},
        )
        if status in _REDIRECT_CODES:
            return headers.get("Location", ""), ""
        if status == 200 and allow_form_post and _signin_form(form.action, body) is not None:
            return "", body
        if status == 200 and _login_form(form.action, body) is not None:
            # the IdP re-rendered its login form: the credentials were not accepted
            raise InvalidAuth("credentials rejected")
        low = body.lower()
        if "invalid" in low and "password" in low:
            raise InvalidAuth("credentials rejected")
        title = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
        _LOGGER.warning(
            "Bitzer login stopped at an unexpected page (HTTP %s, %r); sign in once at "
            "%s in a browser to complete any pending account step",
            status,
            html_lib.unescape(title.group(1).strip()) if title else "",
            WWW_BASE,
        )
        raise CannotConnect(f"login POST returned {status}")

    async def _refresh(self) -> bool:
        """Renew the token with the refresh token; False once the IdP no longer accepts it."""
        if self._refresh_token is None:
            return False
        if await self._token_grant({"grant_type": "refresh_token", "refresh_token": self._refresh_token}):
            return True
        self._refresh_token = None
        return False

    async def _token_grant(self, grant: dict[str, str]) -> bool:
        """Exchange a grant for tokens and store them; False when the IdP rejects the grant."""
        status, _, body = await self._raw(
            "POST", OIDC_TOKEN_URL, data={**grant, "client_id": OIDC_CLIENT_ID}
        )
        if status in (400, 401):
            return False
        if status != 200:
            raise CannotConnect(f"token endpoint returned {status}")
        try:
            data = json.loads(body)
            self._token = Token(
                access_token=data["access_token"],
                id_token=data.get("id_token", ""),
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=int(data.get("expires_in", 3600))),
            )
        except (ValueError, KeyError, TypeError) as err:
            raise CannotConnect("invalid token response") from err
        self._refresh_token = data.get("refresh_token") or self._refresh_token
        return True

    # -- www code flow ----------------------------------------------------------

    async def _establish_www_session(self) -> None:
        """Sign the www app in like a browser: its OIDC redirect, the IdP, then form_post back."""
        cur = f"{WWW_BASE}/Configurations?deviceId=0"
        resubmitted = False
        page: str | None = None  # a page already in hand (from the login POST) instead of a GET
        for _ in range(12):
            if page is None:
                status, headers, body = await self._raw("GET", cur)
                loc = headers.get("Location", "")
                if status in _REDIRECT_CODES and loc:
                    cur = _abs(cur, loc)
                    continue
            else:
                status, body, page = 200, page, None
            form = _login_form(cur, body) if status == 200 and not resubmitted else None
            if form is not None:
                # a refresh-token grant renews the bearer but not the IdP's SSO cookie
                loc, page = await self._submit_credentials(cur, form, allow_form_post=True)
                resubmitted = True
                cur = _abs(form.action, loc) if loc else form.action
                if loc:
                    page = None
                continue
            signin = _signin_form(cur, body) if status == 200 else None
            if signin is not None:
                action, data = signin
                status, headers, _ = await self._raw("POST", action, data=data)
                loc = headers.get("Location", "")
                if loc:
                    cur = _abs(action, loc)
                    continue
            return

    # -- low-level --------------------------------------------------------------

    async def _raw(
        self,
        method: str,
        url: str,
        *,
        data: dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, "aiohttp.typedefs.LooseHeaders", str]:
        try:
            async with self._session.request(
                method, url, data=data, headers=headers, allow_redirects=False
            ) as resp:
                text = await resp.text()
                return resp.status, resp.headers, text
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnect(str(err)) from err

    async def _text(self, method: str, url: str, **kw) -> str:
        _, _, text = await self._raw(method, url, **kw)
        return text


# -- module helpers -------------------------------------------------------------


def _abs(current: str, loc: str) -> str:
    return loc if loc.startswith("http") else urllib.parse.urljoin(current, loc)


@dataclass
class _Form:
    """One <form> on a page: where it posts and what it carries."""

    action: str
    inputs: dict[str, str] = field(default_factory=dict)  # name -> value, excluding checkboxes
    types: dict[str, str] = field(default_factory=dict)  # name -> input type
    checkboxes: set[str] = field(default_factory=set)
    password_field: str | None = None

    def fields(self) -> dict[str, str]:
        return dict(self.inputs)

    @property
    def username_field(self) -> str | None:
        """The account field: by its usual names first, else the first visible text input."""
        for name in self.types:
            if name.lower() in ("username", "email") and name != self.password_field:
                return name
        for name, kind in self.types.items():
            if (
                kind in ("", "text", "email")
                and name != self.password_field
                and not name.startswith("__")  # framework fields such as __RequestVerificationToken
                and not self.inputs.get(name)  # the account field is rendered empty
            ):
                return name
        # legacy IdentityServer page as seen by the tests: only Password is declared
        return "Username" if self.password_field == "Password" else None


class _FormParser(HTMLParser):
    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._page_url = page_url
        self.forms: list[_Form] = []
        self._cur: _Form | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "form":
            self._cur = _Form(action=_abs(self._page_url, a.get("action") or self._page_url))
            self.forms.append(self._cur)
        elif tag == "input" and self._cur is not None and a.get("name"):
            name, kind = a["name"], a.get("type", "").lower()
            self._cur.types[name] = kind
            if kind == "checkbox":
                self._cur.checkboxes.add(name)
                return
            self._cur.inputs[name] = a.get("value", "")
            if kind == "password" or (not self._cur.password_field and name.lower() == "password"):
                self._cur.password_field = name

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._cur = None


def _login_form(page_url: str, html: str) -> _Form | None:
    """The IdP's login form on this page, if any.

    Only a page served by the IdP, whose form also posts back to the IdP, counts: the credentials
    must never be sent anywhere else. Covers Keycloak (``/realms/.../login-actions/authenticate``)
    and the legacy IdentityServer page (``/Account/Login``).
    """
    if not page_url.startswith(f"{LOGIN_BASE}/") or not html:
        return None
    parser = _FormParser(page_url)
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed markup is simply "no login form"
        return None
    for form in parser.forms:
        if form.password_field and form.action.startswith(f"{LOGIN_BASE}/"):
            return form
    return None


def _signin_form(page_url: str, html: str) -> tuple[str, dict[str, str]] | None:
    """The IdP's form_post hand-off to the www app: only ever posted to www's /signin-oidc."""
    for m in re.finditer(r'<form\b[^>]*action=["\']([^"\']+)["\'][^>]*>(.*?)</form>', html or "", re.S | re.I):
        action = _abs(page_url, html_lib.unescape(m.group(1)))
        if action.startswith(f"{WWW_BASE}/signin-oidc"):
            return action, _form_inputs(m.group(2))
    return None


def _form_inputs(form_html: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for tag in re.findall(r"<input\b[^>]*>", form_html):
        nm = re.search(r'name=["\']([^"\']*)["\']', tag)
        vl = re.search(r'value=["\']([^"\']*)["\']', tag)
        if nm:
            out[nm.group(1)] = html_lib.unescape(vl.group(1)) if vl else ""
    return out


def _pkce_pair() -> tuple[str, str]:
    """A PKCE code verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _code_from_redirect(url: str, state: str) -> str:
    params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    if params.get("state") != state or "code" not in params:
        raise CannotConnect("authorization was not granted")
    return params["code"]


def _tz_fields() -> tuple[str, str]:
    """Reproduce the login page's JS: offset minutes + encodeURIComponent('+HH:MM')."""
    off = datetime.now().astimezone().utcoffset() or timedelta(0)
    utc_min = int(off.total_seconds() // 60)
    sign = "+" if utc_min >= 0 else "-"
    off_str = f"{sign}{abs(utc_min) // 60:02d}:{abs(utc_min) % 60:02d}"
    return str(-utc_min), urllib.parse.quote(off_str, safe="")


def _jwt_claims(token: str) -> dict:
    if not token or token.count(".") < 2:
        return {}
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, binascii.Error, json.JSONDecodeError):
        return {}
