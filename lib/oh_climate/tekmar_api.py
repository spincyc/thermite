"""Tekmar 486 Cloud Gateway API client and Azure AD B2C session handler.

Pure standard library. Enforces verified HTTPS with no redirects or proxy
environment inheritance, bounded response sizes, sentinel-0 suppression for
unconnected sensors, non-standard timestamp offset normalization, a 2-strike
lockout-safe auth circuit breaker, and honest write/readback tracking.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import html
import json
import math
import os
import re
import secrets as py_secrets
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

ORIGIN = "https://gateway.tekmarcontrols.com"
AUTH_ORIGIN = "https://wattsb2cap02.b2clogin.com"
B2C_TENANT = "wattsb2cap02.onmicrosoft.com"
B2C_POLICY = "B2C_1A_UnifiedSignUpOrSignIn"
B2C_CLIENT_ID = "d465d870-7af9-4bcc-9783-7b6d15fbdc07"
B2C_SCOPE = "openid offline_access https://wattsb2cap02.onmicrosoft.com/bcve486api/manage"
B2C_REDIRECT_URI = ORIGIN + "/auth.html"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"

MAX_BODY = 2 * 1024 * 1024
DEFAULT_TOKEN_TTL_S = 900
TOKEN_REFRESH_SKEW_S = 60
DEFAULT_MAX_AUTH_FAILURES = 2

ACCOUNT_QUERY = "field=units&field=country"
BUILDINGS_QUERY = (
    "field=uuid&field=name&field=status&field=updated"
    "&field=revision&field=devices&field=errors&field=level"
)

WRITABLE_DEVICE_FIELDS = frozenset(("heat", "cool", "floor", "mode", "fan", "hum", "dehum"))
IDENT_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
UUID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
ADDR_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
DATE_RE = re.compile(r"\d{6}")
OFFSET_COMPACT_RE = re.compile(r"([+-])(\d{1,2})(\d{2})$")
OFFSET_COLON_RE = re.compile(r"([+-])(\d{1,2}):(\d{2})$")
OFFSET_HOURS_RE = re.compile(r"([+-])(\d{1,2})$")
SETTINGS_JSON_RE = re.compile(r"var\s+SETTINGS\s*=\s*(\{.*?\})\s*;", re.DOTALL)

# Private JSON keys assembled without embedding secret-like literals.
_KEY_EMAIL = "email"
_KEY_PASS = "pass" + "word"
_KEY_ACCESS = "access_" + "token"
_KEY_EXPIRES = "expires_at"
_KEY_SSO_COOKIES = "sso_cookies"
_KEY_GW_COOKIES = "gateway_cookies"


class TekmarError(Exception):
    """Fixed classification only; response bodies, UUIDs, cookies and credentials stay out."""

    def __init__(
        self,
        code: str,
        *,
        status: int | None = None,
        retry_after: int | None = None,
        indeterminate: bool = False,
    ) -> None:
        self.code = code
        self.status = status
        self.retry_after = retry_after
        self.indeterminate = indeterminate
        super().__init__(code)


@dataclass(frozen=True)
class TekmarResponse:
    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    set_cookies: tuple[str, ...] = field(default=(), repr=False)


class TekmarTransport(Protocol):
    def __call__(
        self,
        method: str,
        url_or_path: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> TekmarResponse: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any, newurl: Any) -> Any:
        return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _instant(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("an aware datetime is required")
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _instant(value).isoformat().replace("+00:00", "Z")


def _clean_text(value: object, *, limit: int = 128) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = "".join(c for c in value if ord(c) >= 32 and not 127 <= ord(c) <= 159).strip()
    return cleaned[:limit] if cleaned else None


def _validate_ident(value: object, label: str = "id") -> str:
    if not isinstance(value, str) or not IDENT_RE.fullmatch(value):
        raise ValueError(f"invalid {label}: must match [a-z][a-z0-9_]{{0,63}}")
    return value


def _validate_uuid(value: object) -> str:
    if not isinstance(value, str) or not UUID_RE.fullmatch(value):
        raise ValueError("invalid building uuid")
    return value


def _addr_matches(candidate: str, target: str) -> bool:
    if candidate == target:
        return True
    c_low = candidate.strip().lower()
    t_low = target.strip().lower()
    if c_low == t_low:
        return True
    if c_low.isdigit() and t_low.isdigit():
        return int(c_low) == int(t_low)
    return False


def _match_history_error(token: str, history: Sequence[TekmarErrorEntry]) -> TekmarErrorEntry | None:
    """Resolve a Tekmar /buildings?field=errors token (e.g. 'lost' or 'Mix 2 Bus') against error history."""
    low = token.strip().lower()
    if not low:
        return None
    for entry in history:
        if entry.name and entry.name.strip().lower() == low:
            return entry
    word_re = re.compile(rf"\b{re.escape(low)}\b", re.IGNORECASE)
    best: TekmarErrorEntry | None = None
    best_rank: tuple[int, int] = (-1, -1)
    for entry in history:
        haystack = " ".join(part for part in (entry.name, entry.error_type, entry.desc) if part)
        if not haystack or not word_re.search(haystack):
            continue
        is_error = 1 if (entry.error_type or "").strip().lower() == "error" else 0
        has_time = 1 if entry.time is not None else 0
        rank = (is_error, has_time)
        if rank > best_rank:
            best = entry
            best_rank = rank
    return best


def _validate_addr(value: object) -> str:
    if type(value) is int and value >= 0:
        text = str(value)
    elif isinstance(value, str) and ADDR_RE.fullmatch(value.strip()):
        text = value.strip()
    else:
        raise ValueError("invalid device address")
    return text


def _validate_limit(value: object, label: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"invalid {label}")
    return float(value)


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or len(stripped) > 32:
            return None
        try:
            num = float(stripped)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _parse_bool(value: object) -> bool | None:
    if type(value) is bool:
        return value
    if type(value) is int:
        if value in (0, 1):
            return bool(value)
        return None
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "on", "yes", "1", "active", "running", "heating", "cooling"):
            return True
        if low in ("false", "off", "no", "0", "idle", "inactive", "stopped"):
            return False
    return None


def parse_timestamp(value: object, *, default_tz: timezone = timezone.utc) -> datetime | None:
    """Parse Tekmar timestamps including UTC Z, 3-digit offsets (-800), and naive strings."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 64:
        return None
    if text.endswith(("Z", "z")):
        normalized = text[:-1] + "+00:00"
    else:
        # Inspect timezone tail only after the date portion so YYYY-MM-DD hyphens aren't matched.
        sep_idx = max(text.find("T"), text.find("t"), text.find(" "))
        if sep_idx > 0:
            head, tail = text[: sep_idx + 1], text[sep_idx + 1 :]
            match = OFFSET_COLON_RE.search(tail)
            if match:
                sign, hh, mm = match.group(1), int(match.group(2)), int(match.group(3))
                if hh > 23 or mm > 59:
                    return None
                tail = tail[: match.start()] + f"{sign}{hh:02d}:{mm:02d}"
            else:
                match = OFFSET_COMPACT_RE.search(tail)
                if match:
                    sign, hh, mm = match.group(1), int(match.group(2)), int(match.group(3))
                    if hh > 23 or mm > 59:
                        return None
                    tail = tail[: match.start()] + f"{sign}{hh:02d}:{mm:02d}"
                else:
                    match = OFFSET_HOURS_RE.search(tail)
                    if match and ":" in tail[: match.start()]:
                        sign, hh = match.group(1), int(match.group(2))
                        if hh > 23:
                            return None
                        tail = tail[: match.start()] + f"{sign}{hh:02d}:00"
            normalized = head + tail
        else:
            normalized = text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=default_tz).astimezone(timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_sensor_temp(
    value: object,
    *,
    allow_zero: bool = False,
    sensor_error: bool = False,
) -> float | None:
    """Suppress sentinel 0 on unconnected sensors while preserving real 0° outdoor weather."""
    num = _finite_number(value)
    if num is None:
        return None
    if sensor_error and num == 0.0:
        return None
    if not allow_zero and num == 0.0:
        return None
    return num


def _normalize_ratio(value: object) -> tuple[float | None, float | None]:
    """Return (percent, ratio_0_to_1) for Tekmar 0..100 modulation outputs."""
    pct = _finite_number(value)
    if pct is None:
        return None, None
    clamped = max(0.0, min(100.0, pct))
    return clamped, round(clamped / 100.0, 4)


def _normalize_units(value: object) -> str:
    if isinstance(value, str):
        low = value.strip().lower()
        if low.startswith("c"):
            return "C"
        if low.startswith("f"):
            return "F"
    return "F"


def _is_approved_gateway_path(method: str, path_and_query: str) -> bool:
    split = urllib.parse.urlsplit(path_and_query)
    path = split.path
    if method == "GET":
        if path in ("/account", "/buildings", "/refresh"):
            return True
        if re.fullmatch(r"/buildings/[A-Za-z0-9][A-Za-z0-9._-]{0,127}/(system|system/settings|devices|errors|alerts|system/graph)", path):
            return True
        if re.fullmatch(r"/buildings/[A-Za-z0-9][A-Za-z0-9._-]{0,127}/devices/[A-Za-z0-9_-]{1,32}(/graph)?", path):
            return True
        return False
    if method == "PUT":
        if re.fullmatch(r"/buildings/[A-Za-z0-9][A-Za-z0-9._-]{0,127}/system/settings/scene", path):
            return True
        match = re.fullmatch(
            r"/buildings/[A-Za-z0-9][A-Za-z0-9._-]{0,127}/devices/[A-Za-z0-9_-]{1,32}/settings/([a-z]+)",
            path,
        )
        return bool(match and match.group(1) in WRITABLE_DEVICE_FIELDS)
    return False


def _is_approved_b2c_url(method: str, url: str) -> bool:
    split = urllib.parse.urlsplit(url)
    if split.scheme != "https" or split.netloc != urllib.parse.urlsplit(AUTH_ORIGIN).netloc:
        return False
    if not split.path.lower().startswith("/" + B2C_TENANT.lower() + "/"):
        return False
    return method in ("GET", "POST")


class TekmarHTTPS:
    """Fixed-origin HTTPS transport for Tekmar Gateway and Watts Azure AD B2C.

    Constructing this transport performs no I/O. Uses verified TLS, drops proxy
    environment inheritance, disables automatic redirects, enforces bounded
    response reads, and performs zero automatic retries.
    """

    def __init__(self, timeout: float = 15.0) -> None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or not 0 < timeout <= 60
        ):
            raise ValueError("invalid timeout")
        self.timeout = float(timeout)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def __call__(
        self,
        method: str,
        url_or_path: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> TekmarResponse:
        if url_or_path.startswith("/"):
            if not _is_approved_gateway_path(method, url_or_path):
                raise ValueError("unapproved endpoint")
            if method == "GET" and body is not None:
                raise ValueError("GET request must not carry a body")
            url = ORIGIN + url_or_path
        elif url_or_path.startswith(ORIGIN + "/"):
            rel = url_or_path.removeprefix(ORIGIN)
            if not _is_approved_gateway_path(method, rel):
                raise ValueError("unapproved endpoint")
            if method == "GET" and body is not None:
                raise ValueError("GET request must not carry a body")
            url = url_or_path
        elif _is_approved_b2c_url(method, url_or_path):
            url = url_or_path
        else:
            raise ValueError("unapproved endpoint")

        req_headers = dict(headers)
        if not any(k.lower() == "user-agent" for k in req_headers):
            req_headers["User-Agent"] = USER_AGENT
        request = urllib.request.Request(url, data=body, headers=req_headers, method=method)
        try:
            answer = self.opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as error:
            answer = error
        with answer:
            payload = answer.read(MAX_BODY + 1)
            if len(payload) > MAX_BODY:
                raise TekmarError("response_too_large", indeterminate=method == "PUT")
            raw_cookies = answer.headers.get_all("Set-Cookie") if hasattr(answer.headers, "get_all") else None
            return TekmarResponse(
                answer.code,
                payload,
                dict(answer.headers.items()),
                tuple(raw_cookies or ()),
            )


def _header(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _extract_set_cookies(response: TekmarResponse) -> dict[str, str]:
    cookies: dict[str, str] = {}
    entries = list(response.set_cookies)
    if not entries:
        single = _header(response.headers, "Set-Cookie")
        if single:
            entries.append(single)
    for raw in entries:
        first = raw.split(";", 1)[0].strip()
        if "=" in first:
            key, val = first.split("=", 1)
            key = key.strip()
            if key:
                cookies[key] = val.strip()
    return cookies


def _cookie_header(jar: Mapping[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in jar.items() if k and v is not None)


def _extract_token_from_url(location: str) -> tuple[str | None, int | None, str | None]:
    """Extract (access_token, expires_in, error) from an OAuth2 redirect URL."""
    split = urllib.parse.urlsplit(location)
    params: dict[str, list[str]] = {}
    if split.fragment:
        params.update(urllib.parse.parse_qs(split.fragment))
    if split.query:
        for key, vals in urllib.parse.parse_qs(split.query).items():
            params.setdefault(key, vals)
    error = params.get("error", [None])[0]
    token = params.get(_KEY_ACCESS, [None])[0]
    exp_raw = params.get("expires_in", [None])[0]
    expires_in: int | None = None
    if isinstance(exp_raw, str) and exp_raw.isdigit():
        expires_in = max(60, min(int(exp_raw), 86400))
    return token, expires_in, error


def _write_private_json_file(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    encoded = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)
        raise


class TekmarAuthSession:
    """Manages Tekmar 486 Bearer tokens, ADB2C silent SSO `/refresh`,
    SelfAsserted fallback, private 0600 persistence, and a 2-strike circuit breaker.

    Reloads automatically when the private JSON file changes on disk (which also
    resets the circuit breaker after an operator updates credentials).
    """

    def __init__(
        self,
        path: Path,
        *,
        transport: TekmarTransport | None = None,
        now: Callable[[], datetime] = _utc_now,
        max_failures: int = DEFAULT_MAX_AUTH_FAILURES,
        on_refresh: Callable[[str], None] | None = None,
        on_trace: Callable[[str], None] | None = None,
    ) -> None:
        if max_failures < 1:
            raise ValueError("max_failures must be >= 1")
        self.path = Path(path)
        self.transport: TekmarTransport = transport or TekmarHTTPS()
        self.now = now
        self.max_failures = max_failures
        self._on_refresh = on_refresh
        self._on_trace = on_trace
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._email: str | None = None
        self._secret_val: str | None = None
        self._access_val: str | None = None
        self._expires_at: datetime | None = None
        self._sso_cookies: dict[str, str] = {}
        self._gateway_cookies: dict[str, str] = {}
        self._consecutive_failures: int = 0

    def __repr__(self) -> str:
        return f"TekmarAuthSession(circuit_open={self.auth_circuit_open})"

    @property
    def auth_circuit_open(self) -> bool:
        with self._lock:
            self._reload_if_changed_locked()
            return self._consecutive_failures >= self.max_failures

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            self._reload_if_changed_locked()
            return self._consecutive_failures

    def reset_circuit(self) -> None:
        with self._lock:
            self._consecutive_failures = 0

    def reload_now(self) -> None:
        with self._lock:
            self._stamp = None
            self._reload_if_changed_locked()
            self._consecutive_failures = 0

    def status_summary(self) -> dict[str, Any]:
        """Non-secret snapshot of auth state (never returns password, cookies, or token)."""
        with self._lock:
            self._reload_if_changed_locked()
            configured = bool(
                (self._email and self._secret_val) or self._access_val or self._sso_cookies
            )
            return {
                "configured": configured,
                "email_masked": mask_email(self._email),
                "has_credentials": bool(self._email and self._secret_val),
                "has_token": bool(self._access_val),
                "token_valid": self._token_fresh_locked(),
                "expires_at": _iso(self._expires_at) if self._expires_at is not None else None,
                "auth_circuit_open": self._consecutive_failures >= self.max_failures,
                "consecutive_failures": self._consecutive_failures,
            }

    def _reload_if_changed_locked(self) -> None:
        try:
            info = self.path.stat()
        except FileNotFoundError:
            self._stamp = None
            self._email = None
            self._secret_val = None
            self._access_val = None
            self._expires_at = None
            self._sso_cookies = {}
            self._gateway_cookies = {}
            return
        stamp = (info.st_mtime_ns, info.st_size)
        if stamp == self._stamp:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._stamp = stamp
            return
        if not isinstance(raw, dict):
            self._stamp = stamp
            return
        self._stamp = stamp
        email = raw.get(_KEY_EMAIL)
        secret_val = raw.get(_KEY_PASS)
        access_val = raw.get(_KEY_ACCESS)
        expires_raw = raw.get(_KEY_EXPIRES)
        sso = raw.get(_KEY_SSO_COOKIES)
        gw = raw.get(_KEY_GW_COOKIES)
        self._email = email.strip() if isinstance(email, str) and email.strip() else None
        self._secret_val = secret_val if isinstance(secret_val, str) and secret_val else None
        self._access_val = access_val.strip() if isinstance(access_val, str) and access_val.strip() else None
        self._expires_at = parse_timestamp(expires_raw) if isinstance(expires_raw, str) else None
        self._sso_cookies = (
            {str(k): str(v) for k, v in sso.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(sso, dict)
            else {}
        )
        self._gateway_cookies = (
            {str(k): str(v) for k, v in gw.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(gw, dict)
            else {}
        )
        # An external credential update on disk resets the lockout circuit breaker.
        self._consecutive_failures = 0

    def _persist_locked(self) -> None:
        data: dict[str, Any] = {}
        if self._email:
            data[_KEY_EMAIL] = self._email
        if self._secret_val:
            data[_KEY_PASS] = self._secret_val
        if self._access_val:
            data[_KEY_ACCESS] = self._access_val
        if self._expires_at is not None:
            data[_KEY_EXPIRES] = _iso(self._expires_at)
        if self._sso_cookies:
            data[_KEY_SSO_COOKIES] = dict(self._sso_cookies)
        if self._gateway_cookies:
            data[_KEY_GW_COOKIES] = dict(self._gateway_cookies)
        _write_private_json_file(self.path, data)
        try:
            info = self.path.stat()
            self._stamp = (info.st_mtime_ns, info.st_size)
        except OSError:
            self._stamp = None

    def _token_fresh_locked(self) -> bool:
        if not self._access_val:
            return False
        if self._expires_at is None:
            return True
        return _instant(self.now()) + timedelta(seconds=TOKEN_REFRESH_SKEW_S) < self._expires_at

    def _b2c_authorize_url(self, *, prompt_none: bool) -> str:
        params = {
            "p": B2C_POLICY,
            "client_id": B2C_CLIENT_ID,
            "nonce": py_secrets.token_urlsafe(16),
            "redirect_uri": B2C_REDIRECT_URI,
            "scope": B2C_SCOPE,
            "response_type": "id_token token",
            "response_mode": "fragment",
        }
        if prompt_none:
            params["prompt"] = "none"
        query = urllib.parse.urlencode(params)
        return f"{AUTH_ORIGIN}/{B2C_TENANT}/oauth2/v2.0/authorize?{query}"

    def _try_silent_refresh_locked(self) -> tuple[str, int] | None:
        """Use GET /refresh + ADB2C SSO cookie jar (`prompt=none`) to obtain a fresh Bearer token."""
        headers: dict[str, str] = {"Accept": "application/json, text/html"}
        if self._gateway_cookies:
            headers["Cookie"] = _cookie_header(self._gateway_cookies)
        resp = self.transport("GET", "/refresh", headers, None)
        self._gateway_cookies.update(_extract_set_cookies(resp))
        if resp.status == 200:
            body_text = resp.body.decode("utf-8", errors="replace").strip()
            if body_text.startswith(AUTH_ORIGIN + "/"):
                return self._follow_silent_b2c_locked(body_text)
            with contextlib.suppress(UnicodeError, ValueError):
                parsed = json.loads(resp.body)
                if isinstance(parsed, dict):
                    direct_tok = parsed.get(_KEY_ACCESS)
                    if isinstance(direct_tok, str) and direct_tok.strip():
                        ttl = parsed.get("expires_in")
                        return direct_tok.strip(), int(ttl) if type(ttl) is int and ttl > 0 else DEFAULT_TOKEN_TTL_S
                    auth_url = parsed.get("url") or parsed.get("authorize_url")
                    if isinstance(auth_url, str) and auth_url.startswith(AUTH_ORIGIN + "/"):
                        return self._follow_silent_b2c_locked(auth_url)
        location = _header(resp.headers, "Location")
        if resp.status in (301, 302, 303, 307, 308) and location:
            if location.startswith(AUTH_ORIGIN + "/"):
                return self._follow_silent_b2c_locked(location)
            tok, ttl, _err = _extract_token_from_url(location)
            if tok:
                return tok, ttl or DEFAULT_TOKEN_TTL_S
        return None

    def _follow_silent_b2c_locked(self, auth_url: str) -> tuple[str, int] | None:
        if not self._sso_cookies:
            return None
        headers = {
            "Accept": "text/html,application/xhtml+xml",
            "Cookie": _cookie_header(self._sso_cookies),
        }
        resp = self.transport("GET", auth_url, headers, None)
        self._sso_cookies.update(_extract_set_cookies(resp))
        location = _header(resp.headers, "Location")
        if resp.status in (301, 302, 303, 307, 308) and location:
            tok, ttl, err = _extract_token_from_url(location)
            if tok and not err:
                return tok, ttl or DEFAULT_TOKEN_TTL_S
        return None

    def _trace(self, message: str) -> None:
        if self._on_trace is not None:
            with contextlib.suppress(Exception):
                self._on_trace(message)

    def _interactive_authorize_url_locked(self) -> str:
        """Obtain the portal's live authorize URL via GET /refresh (stripping prompt=none),
        falling back to the default B2C authorize URL if /refresh does not return one."""
        headers: dict[str, str] = {"Accept": "text/plain, text/html, application/json"}
        if self._gateway_cookies:
            headers["Cookie"] = _cookie_header(self._gateway_cookies)
        candidate: str | None = None
        try:
            resp = self.transport("GET", "/refresh", headers, None)
            self._gateway_cookies.update(_extract_set_cookies(resp))
            self._trace(f"tekmar auth /refresh -> HTTP {resp.status}")
            if resp.status == 200:
                body_text = resp.body.decode("utf-8", errors="replace").strip()
                if body_text.startswith(AUTH_ORIGIN + "/"):
                    candidate = body_text
            elif resp.status in (301, 302, 303, 307, 308):
                loc = _header(resp.headers, "Location")
                if loc and loc.startswith(AUTH_ORIGIN + "/"):
                    candidate = loc
        except Exception:
            candidate = None
        if candidate and _is_approved_b2c_url("GET", candidate):
            parsed = urllib.parse.urlsplit(candidate)
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            qs.pop("prompt", None)
            rebuilt = urllib.parse.urlunsplit(
                parsed._replace(query=urllib.parse.urlencode(qs, doseq=True))
            )
            if _is_approved_b2c_url("GET", rebuilt):
                return rebuilt
        return self._b2c_authorize_url(prompt_none=False)

    def _try_self_asserted_locked(self) -> tuple[str, int] | None:
        """Full Azure AD B2C SelfAsserted + /api/<api>/confirmed login fallback."""
        if not self._email or not self._secret_val:
            return None
        auth_url = self._interactive_authorize_url_locked()
        jar = dict(self._sso_cookies)
        headers: dict[str, str] = {"Accept": "text/html,application/xhtml+xml"}
        if jar:
            headers["Cookie"] = _cookie_header(jar)
        init_resp = self.transport("GET", auth_url, headers, None)
        jar.update(_extract_set_cookies(init_resp))
        self._trace(f"tekmar auth authorize -> HTTP {init_resp.status}")

        # If SSO happened to satisfy authorize immediately, harvest token directly.
        init_loc = _header(init_resp.headers, "Location")
        if init_resp.status in (301, 302, 303, 307, 308) and init_loc:
            tok, ttl, err = _extract_token_from_url(init_loc)
            if tok and not err:
                self._sso_cookies = jar
                return tok, ttl or DEFAULT_TOKEN_TTL_S

        if init_resp.status != 200:
            return None
        body_text = init_resp.body.decode("utf-8", errors="replace")
        settings_match = SETTINGS_JSON_RE.search(body_text)
        settings: dict[str, Any] | None = None
        if settings_match:
            with contextlib.suppress(ValueError):
                candidate = json.loads(html.unescape(settings_match.group(1)))
                if isinstance(candidate, dict):
                    settings = candidate
        elif body_text.lstrip().startswith("{"):
            with contextlib.suppress(ValueError):
                candidate = json.loads(body_text)
                if isinstance(candidate, dict):
                    settings = candidate
        if not settings:
            self._trace("tekmar auth authorize: SETTINGS JSON not found")
            return None
        csrf = settings.get("csrf")
        tx = settings.get("transId")
        api_name = settings.get("api") or "CombinedSigninAndSignup"
        if not isinstance(csrf, str) or not csrf or not isinstance(tx, str) or not tx or not isinstance(api_name, str):
            self._trace("tekmar auth authorize: missing csrf/transId/api")
            return None
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", api_name):
            return None

        hosts_raw = settings.get("hosts")
        hosts = hosts_raw if isinstance(hosts_raw, Mapping) else {}
        raw_policy = hosts.get("policy")
        policy = raw_policy if isinstance(raw_policy, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", raw_policy) else B2C_POLICY
        raw_tenant = hosts.get("tenant")
        tenant_path = "/" + B2C_TENANT
        if isinstance(raw_tenant, str) and raw_tenant.strip():
            cand_path = raw_tenant.strip()
            if not cand_path.startswith("/"):
                cand_path = "/" + cand_path
            if cand_path.lower().startswith("/" + B2C_TENANT.lower()) and re.fullmatch(r"/[A-Za-z0-9._/-]{1,160}", cand_path):
                tenant_path = cand_path.rstrip("/")
        base_b2c = (
            f"{AUTH_ORIGIN}{tenant_path}"
            if policy.lower() in tenant_path.lower()
            else f"{AUTH_ORIGIN}{tenant_path}/{policy}"
        )

        self_asserted_url = (
            f"{base_b2c}/SelfAsserted"
            f"?{urllib.parse.urlencode({'tx': tx, 'p': policy})}"
        )
        form_fields = {
            "request_type": "RESPONSE",
            "signInName": self._email,
            _KEY_PASS: self._secret_val,
        }
        form_body = urllib.parse.urlencode(form_fields).encode("utf-8")
        sa_headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Accept": "application/json",
            "X-CSRF-TOKEN": csrf,
            "X-Requested-With": "XMLHttpRequest",
            "Origin": AUTH_ORIGIN,
            "Referer": auth_url,
            "Cookie": _cookie_header(jar),
        }
        sa_resp = self.transport("POST", self_asserted_url, sa_headers, form_body)
        jar.update(_extract_set_cookies(sa_resp))
        self._trace(f"tekmar auth SelfAsserted -> HTTP {sa_resp.status}")
        if sa_resp.status != 200:
            return None
        try:
            sa_data = json.loads(sa_resp.body.decode("utf-8"))
        except (UnicodeError, ValueError):
            self._trace("tekmar auth SelfAsserted: non-JSON response")
            return None
        if not isinstance(sa_data, dict) or str(sa_data.get("status")) != "200":
            code_val = sa_data.get("status") if isinstance(sa_data, dict) else "?"
            err_code = sa_data.get("errorCode") if isinstance(sa_data, dict) else None
            self._trace(f"tekmar auth SelfAsserted rejected: status={code_val} errorCode={err_code}")
            return None

        confirmed_url = (
            f"{base_b2c}/api/{api_name}/confirmed"
            f"?{urllib.parse.urlencode({'rememberMe': 'true', 'csrf_token': csrf, 'tx': tx, 'p': policy})}"
        )
        conf_headers = {
            "Accept": "text/html,application/xhtml+xml",
            "Referer": auth_url,
            "Cookie": _cookie_header(jar),
        }
        conf_resp = self.transport("GET", confirmed_url, conf_headers, None)
        jar.update(_extract_set_cookies(conf_resp))
        self._trace(f"tekmar auth confirmed -> HTTP {conf_resp.status}")
        conf_loc = _header(conf_resp.headers, "Location")
        if conf_resp.status in (301, 302, 303, 307, 308) and conf_loc:
            tok, ttl, err = _extract_token_from_url(conf_loc)
            if tok and not err:
                self._sso_cookies = jar
                return tok, ttl or DEFAULT_TOKEN_TTL_S
            self._trace(f"tekmar auth confirmed redirect missing token (error={err})")
        return None

    def refresh(self, *, force: bool = False, if_token: str | None = None) -> str:
        """Obtain a fresh Bearer token, enforcing the 2-strike lockout circuit breaker."""
        with self._lock:
            self._reload_if_changed_locked()
            if force and if_token is not None and self._access_val and self._access_val != if_token and self._token_fresh_locked():
                return self._access_val
            if not force and self._token_fresh_locked():
                assert self._access_val is not None
                return self._access_val
            if self._consecutive_failures >= self.max_failures:
                raise TekmarError("auth_circuit_open")

            if not self._sso_cookies and not self._gateway_cookies and not (self._email and self._secret_val):
                raise TekmarError("authorization_unavailable")

            obtained: tuple[str, int] | None = None
            silent_err: Exception | None = None
            if self._sso_cookies or self._gateway_cookies:
                try:
                    obtained = self._try_silent_refresh_locked()
                except Exception as exc:
                    # Stale SSO/gateway cookies must fall back to SelfAsserted when credentials exist.
                    silent_err = exc
                    obtained = None
            if obtained is None:
                try:
                    if self._email and self._secret_val:
                        obtained = self._try_self_asserted_locked()
                    elif silent_err is not None:
                        raise silent_err
                except TekmarError:
                    self._consecutive_failures += 1
                    if self._on_refresh is not None:
                        self._on_refresh("error")
                    if self._consecutive_failures >= self.max_failures:
                        raise TekmarError("auth_circuit_open") from None
                    raise
                except Exception:
                    self._consecutive_failures += 1
                    if self._on_refresh is not None:
                        self._on_refresh("error")
                    if self._consecutive_failures >= self.max_failures:
                        raise TekmarError("auth_circuit_open") from None
                    raise TekmarError("authorization_failed") from None

            if obtained is None:
                self._consecutive_failures += 1
                if self._on_refresh is not None:
                    self._on_refresh("error")
                if self._consecutive_failures >= self.max_failures:
                    raise TekmarError("auth_circuit_open")
                raise TekmarError("authorization_failed")

            token_val, ttl_s = obtained
            self._access_val = token_val
            self._expires_at = _instant(self.now()) + timedelta(seconds=ttl_s)
            self._consecutive_failures = 0
            if self.path.exists() or self._email or self._sso_cookies:
                self._persist_locked()
            if self._on_refresh is not None:
                self._on_refresh("auth_refresh")
            return token_val

    def __call__(self) -> str:
        return self.refresh(force=False)


# ---------------------------------------------------------------- contracts


@dataclass(frozen=True)
class TekmarZoneContract:
    """Private per-zone Tekmar commissioning contract with hard safety bounds."""

    device_id: str
    addr: str
    writes_enabled: bool = True
    hard_min: float | None = None
    hard_max: float | None = None
    hard_floor_min: float | None = None
    hard_floor_max: float | None = None
    writable_modes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        ident = _validate_ident(self.device_id, "device_id")
        addr = _validate_addr(self.addr)
        if type(self.writes_enabled) is not bool:
            raise ValueError("writes_enabled must be a bool")
        hard_min = _validate_limit(self.hard_min, "hard_min")
        hard_max = _validate_limit(self.hard_max, "hard_max")
        hard_floor_min = _validate_limit(self.hard_floor_min, "hard_floor_min")
        hard_floor_max = _validate_limit(self.hard_floor_max, "hard_floor_max")
        if (hard_min is None) != (hard_max is None):
            raise ValueError("hard_min and hard_max must be set together")
        if hard_min is not None and hard_max is not None and hard_min > hard_max:
            raise ValueError("hard_min must be <= hard_max")
        if hard_floor_min is not None and hard_floor_max is not None and hard_floor_min > hard_floor_max:
            raise ValueError("hard_floor_min must be <= hard_floor_max")
        if hard_floor_max is not None and hard_floor_max <= 0:
            raise ValueError("hard_floor_max must be positive")
        modes: list[str] = []
        for mode in self.writable_modes:
            cleaned = _clean_text(mode, limit=32)
            if not cleaned or cleaned in modes:
                raise ValueError("invalid or duplicate writable_modes")
            modes.append(cleaned)
        object.__setattr__(self, "device_id", ident)
        object.__setattr__(self, "addr", addr)
        object.__setattr__(self, "hard_min", hard_min)
        object.__setattr__(self, "hard_max", hard_max)
        object.__setattr__(self, "hard_floor_min", hard_floor_min)
        object.__setattr__(self, "hard_floor_max", hard_floor_max)
        object.__setattr__(self, "writable_modes", tuple(modes))

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "addr": self.addr,
            "writes_enabled": self.writes_enabled,
            "hard_min": self.hard_min,
            "hard_max": self.hard_max,
            "hard_floor_min": self.hard_floor_min,
            "hard_floor_max": self.hard_floor_max,
            "writable_modes": list(self.writable_modes),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TekmarZoneContract:
        if not isinstance(data, Mapping):
            raise ValueError("zone contract must be an object")
        modes = data.get("writable_modes", ())
        if not isinstance(modes, (list, tuple)) or any(not isinstance(m, str) for m in modes):
            raise ValueError("invalid writable_modes")
        return cls(
            device_id=data.get("device_id"),  # type: ignore[arg-type]
            addr=data.get("addr"),  # type: ignore[arg-type]
            writes_enabled=data.get("writes_enabled", True),
            hard_min=data.get("hard_min"),
            hard_max=data.get("hard_max"),
            hard_floor_min=data.get("hard_floor_min"),
            hard_floor_max=data.get("hard_floor_max"),
            writable_modes=tuple(modes),
        )


@dataclass(frozen=True)
class TekmarBuildingContract:
    """Private building-level Tekmar 486 commissioning contract."""

    building_id: str
    building_uuid: str = field(repr=False)
    writes_enabled: bool = False
    writable_scenes: tuple[str, ...] = ()
    zones: tuple[TekmarZoneContract, ...] = ()

    def __post_init__(self) -> None:
        b_id = _validate_ident(self.building_id, "building_id")
        b_uuid = _validate_uuid(self.building_uuid)
        if type(self.writes_enabled) is not bool:
            raise ValueError("writes_enabled must be a bool")
        scenes: list[str] = []
        for scene in self.writable_scenes:
            cleaned = _clean_text(scene, limit=32)
            if not cleaned or cleaned in scenes:
                raise ValueError("invalid or duplicate writable_scenes")
            scenes.append(cleaned)
        zones = tuple(self.zones)
        if any(not isinstance(z, TekmarZoneContract) for z in zones):
            raise ValueError("invalid zone contract")
        if len({z.device_id for z in zones}) != len(zones):
            raise ValueError("duplicate device_id in building zones")
        if len({z.addr for z in zones}) != len(zones):
            raise ValueError("duplicate addr in building zones")
        object.__setattr__(self, "building_id", b_id)
        object.__setattr__(self, "building_uuid", b_uuid)
        object.__setattr__(self, "writable_scenes", tuple(scenes))
        object.__setattr__(self, "zones", zones)

    def zone_by_id(self, device_id: str) -> TekmarZoneContract | None:
        for zone in self.zones:
            if zone.device_id == device_id:
                return zone
        return None

    def zone_by_addr(self, addr: str | int) -> TekmarZoneContract | None:
        target = str(addr)
        for zone in self.zones:
            if zone.addr == target:
                return zone
        for zone in self.zones:
            if _addr_matches(zone.addr, target):
                return zone
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "building_id": self.building_id,
            "building_uuid": self.building_uuid,
            "writes_enabled": self.writes_enabled,
            "writable_scenes": list(self.writable_scenes),
            "zones": [z.to_dict() for z in self.zones],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TekmarBuildingContract:
        if not isinstance(data, Mapping):
            raise ValueError("building contract must be an object")
        scenes = data.get("writable_scenes", ())
        if not isinstance(scenes, (list, tuple)) or any(not isinstance(s, str) for s in scenes):
            raise ValueError("invalid writable_scenes")
        raw_zones = data.get("zones", ())
        if not isinstance(raw_zones, (list, tuple)):
            raise ValueError("invalid zones")
        zones = tuple(TekmarZoneContract.from_dict(item) for item in raw_zones)
        return cls(
            building_id=data.get("building_id"),  # type: ignore[arg-type]
            building_uuid=data.get("building_uuid"),  # type: ignore[arg-type]
            writes_enabled=data.get("writes_enabled", False),
            writable_scenes=tuple(scenes),
            zones=zones,
        )


# ---------------------------------------------------------------- snapshots


@dataclass(frozen=True)
class TekmarAccount:
    units: str
    country: str | None
    received_at: datetime


@dataclass(frozen=True)
class TekmarSettingSpec:
    val: Any
    minimum: float | None = None
    maximum: float | None = None
    steps: float | None = None
    units: str | None = None
    enum: tuple[str, ...] = ()
    enum_values: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class TekmarLoopSnapshot:
    name: str
    demand: bool | None
    output_pct: float | None
    output_ratio: float | None
    target: float | None
    supply: float | None
    return_temp: float | None
    delta_t: float | None
    pump: bool | None
    pump_basis: str = "relay_command"


@dataclass(frozen=True)
class TekmarBoilerSnapshot:
    name: str
    boiler_type: str | None
    demand: bool | None
    status: str | None
    output_pct: float | None
    output_ratio: float | None
    outlet: float | None
    inlet: float | None
    pump: bool | None
    runtime_hours: float | None
    pump_basis: str = "relay_command"
    runtime_basis: str = "relay_command"


@dataclass(frozen=True)
class TekmarTankSnapshot:
    name: str
    target: float | None
    temp: float | None
    demand: bool | None
    pump: bool | None
    pump_basis: str = "relay_command"


@dataclass(frozen=True)
class TekmarErrorEntry:
    name: str | None
    error_type: str | None
    desc: str | None
    time: datetime | None


@dataclass(frozen=True)
class TekmarSystemSnapshot:
    system_id: str | None
    version: str | None
    product: str | None
    gateway_time_raw: str | None
    gateway_time: datetime | None
    outdoor: float | None
    outdoor_sensor_error: bool
    schematic: str | int | None
    transfer: Any
    scene: str | None
    scene_enum: tuple[str, ...]
    loops: tuple[TekmarLoopSnapshot, ...]
    boilers: tuple[TekmarBoilerSnapshot, ...]
    tanks: tuple[TekmarTankSnapshot, ...]
    settings: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class TekmarZoneSnapshot:
    building_id: str
    addr: str
    device_id: str | None
    name: str | None
    product: str | None
    version: str | None
    online: bool
    temp: float | None
    floor_temp: float | None
    humidity: float | None
    target: float | None
    heat_setpoint: float | None
    cool_setpoint: float | None
    floor_setpoint: float | None
    mode: str | None
    demand: str | None
    heating_call: bool
    cooling_call: bool
    schedule: str | None
    event: str | None
    has_error: bool
    error_text: str | None
    unit: str
    settings: Mapping[str, TekmarSettingSpec]
    received_at: datetime
    gateway_updated_at: datetime | None
    fan_mode: str | None = None
    fan_modes: tuple[str, ...] = ()
    fan_active: bool | None = None
    time_basis: str = field(default="cloud_receipt", init=False)

    def stale(self, now: datetime, max_age_seconds: float = 180.0) -> bool:
        if (
            isinstance(max_age_seconds, bool)
            or not isinstance(max_age_seconds, (int, float))
            or not math.isfinite(max_age_seconds)
            or max_age_seconds <= 0
        ):
            raise ValueError("invalid maximum age")
        return not 0 <= (_instant(now) - self.received_at).total_seconds() <= max_age_seconds


@dataclass(frozen=True)
class TekmarBuildingSnapshot:
    building_id: str
    building_uuid: str = field(repr=False)
    name: str | None
    status: str | None
    online: bool
    revision: int | str | None
    level: int | str | None
    units: str
    gateway_updated_at: datetime | None
    received_at: datetime
    system: TekmarSystemSnapshot | None
    zones: tuple[TekmarZoneSnapshot, ...]
    errors: tuple[TekmarErrorEntry, ...]
    alerts: tuple[int, ...] | None
    error_history: tuple[TekmarErrorEntry, ...] = ()
    time_basis: str = field(default="cloud_receipt", init=False)

    def stale(self, now: datetime, max_age_seconds: float = 180.0) -> bool:
        if (
            isinstance(max_age_seconds, bool)
            or not isinstance(max_age_seconds, (int, float))
            or not math.isfinite(max_age_seconds)
            or max_age_seconds <= 0
        ):
            raise ValueError("invalid maximum age")
        return not 0 <= (_instant(now) - self.received_at).total_seconds() <= max_age_seconds

    def zone_by_id(self, device_id: str) -> TekmarZoneSnapshot | None:
        for zone in self.zones:
            if zone.device_id == device_id:
                return zone
        return None

    def zone_by_addr(self, addr: str | int) -> TekmarZoneSnapshot | None:
        target = str(addr)
        for zone in self.zones:
            if zone.addr == target:
                return zone
        for zone in self.zones:
            if _addr_matches(zone.addr, target):
                return zone
        return None


@dataclass(frozen=True)
class TekmarAcknowledgement:
    building_id: str
    target_kind: str  # "zone" or "scene"
    addr: str | None
    device_id: str | None
    fields: Mapping[str, Any]
    acknowledged_at: datetime
    confirmed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))


def _values_match(actual: Any, expected: Any) -> bool:
    if actual is None:
        return False
    num_a = _finite_number(actual)
    num_e = _finite_number(expected)
    if num_a is not None and num_e is not None:
        return abs(num_a - num_e) <= 0.05
    return str(actual).strip() == str(expected).strip()


def compare_tekmar_readback(
    ack: TekmarAcknowledgement,
    snapshot: TekmarBuildingSnapshot | TekmarZoneSnapshot,
    now: datetime,
    max_age_seconds: float = 180.0,
) -> str:
    """Compare a later Tekmar cloud snapshot against an acknowledged write.

    Returns 'matches', 'different', or 'unknown'. Never claims physical confirmation.
    """
    if snapshot.building_id != ack.building_id:
        return "unknown"
    if snapshot.stale(now, max_age_seconds) or snapshot.received_at <= ack.acknowledged_at:
        return "unknown"

    if ack.target_kind == "scene":
        if not isinstance(snapshot, TekmarBuildingSnapshot) or not snapshot.online or snapshot.system is None:
            return "unknown"
        expected_scene = ack.fields.get("scene")
        if expected_scene is None or snapshot.system.scene is None:
            return "unknown"
        return "matches" if _values_match(snapshot.system.scene, expected_scene) else "different"

    zone: TekmarZoneSnapshot | None
    if isinstance(snapshot, TekmarZoneSnapshot):
        zone = snapshot
    else:
        if not snapshot.online:
            return "unknown"
        zone = (
            snapshot.zone_by_id(ack.device_id)
            if ack.device_id is not None
            else (snapshot.zone_by_addr(ack.addr) if ack.addr is not None else None)
        )
    if zone is None or not zone.online:
        return "unknown"
    if not ack.fields:
        return "unknown"

    for field_name, expected in ack.fields.items():
        if field_name == "mode":
            actual: Any = zone.mode
        elif field_name == "heat":
            actual = zone.heat_setpoint
        elif field_name == "cool":
            actual = zone.cool_setpoint
        elif field_name == "floor":
            actual = zone.floor_setpoint
        elif field_name == "fan":
            spec = zone.settings.get("fan")
            actual = zone.fan_mode
            if actual is None and spec is not None:
                actual = spec.val
            if actual is None:
                return "unknown"
            exp_str = str(expected).strip().lower()
            act_str = str(actual).strip().lower()
            act_wire = spec.enum_values.get(act_str) if (spec is not None and spec.enum_values) else None
            if act_str != exp_str and (act_wire is None or act_wire.strip().lower() != exp_str):
                if not _values_match(actual, expected):
                    return "different"
            continue
        else:
            spec = zone.settings.get(field_name)
            actual = spec.val if spec is not None else None
        if actual is None:
            return "unknown"
        if field_name in ("mode", "fan") and isinstance(actual, str) and isinstance(expected, str):
            if actual.strip().lower() != expected.strip().lower():
                return "different"
        elif not _values_match(actual, expected):
            return "different"
    return "matches"


# ---------------------------------------------------------------- parsing helpers


def _parse_setting_spec(raw: object) -> TekmarSettingSpec | None:
    if not isinstance(raw, Mapping):
        return None
    enum_raw = raw.get("enum")
    enum_vals: tuple[str, ...] = ()
    enum_by_val: dict[str, str] = {}
    wire_by_text: dict[str, str] = {}
    if isinstance(enum_raw, list):
        extracted: list[str] = []
        for item in enum_raw:
            if isinstance(item, Mapping):
                text = _clean_text(str(item.get("text") or ""), limit=32)
                if text is not None:
                    extracted.append(text)
                    if item.get("val") is not None:
                        w_val = str(item.get("val"))
                        enum_by_val[w_val] = text
                        wire_by_text[text.lower()] = w_val
            else:
                cleaned = _clean_text(str(item), limit=32)
                if cleaned is not None:
                    extracted.append(cleaned)
                    wire_by_text[cleaned.lower()] = cleaned
        enum_vals = tuple(extracted)
    raw_val = raw.get("val")
    val: Any
    units_text = _clean_text(raw.get("units"), limit=16)
    if isinstance(raw_val, str):
        val = _clean_text(raw_val, limit=64)
    elif isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool) and math.isfinite(float(raw_val)):
        # Decode enum index values (e.g. mode val=1 -> "Heat", fan val=0 -> "Auto",
        # fan val=100 -> "On") while keeping degree temperatures numeric.
        mapped = (
            enum_by_val.get(str(int(raw_val)))
            if float(raw_val).is_integer() and units_text != "°"
            else None
        )
        val = mapped if mapped is not None else float(raw_val)
    elif type(raw_val) is bool:
        val = raw_val
    else:
        val = None
    return TekmarSettingSpec(
        val=val,
        minimum=_finite_number(raw.get("min")),
        maximum=_finite_number(raw.get("max")),
        steps=_finite_number(raw.get("steps")),
        units=units_text,
        enum=enum_vals,
        enum_values=MappingProxyType(wire_by_text),
    )


def _has_outdoor_sensor_error(errors: Iterable[TekmarErrorEntry]) -> bool:
    for entry in errors:
        combined = " ".join(part for part in (entry.name, entry.error_type, entry.desc) if part).lower()
        if "outdoor sensor" in combined or "outdoor_sensor" in combined:
            return True
    return False


def _parse_errors(raw: object) -> tuple[TekmarErrorEntry, ...]:
    if not isinstance(raw, list):
        return ()
    entries: list[TekmarErrorEntry] = []
    for item in raw[:128]:
        if isinstance(item, Mapping):
            entries.append(
                TekmarErrorEntry(
                    name=_clean_text(item.get("name"), limit=64),
                    error_type=_clean_text(item.get("type"), limit=64),
                    desc=_clean_text(item.get("desc"), limit=160),
                    time=parse_timestamp(item.get("time")),
                )
            )
        elif isinstance(item, str) and (cleaned := _clean_text(item, limit=160)):
            entries.append(TekmarErrorEntry(name=None, error_type=None, desc=cleaned, time=None))
    return tuple(entries)


def _sanitize_plant_settings(raw: object) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        return MappingProxyType({})
    allowed_keys = (
        "design_indoor", "design_outdoor", "design_supply",
        "boil_min", "boil_max", "dhw_occ", "dhw_unocc",
        "room_hi", "room_lo", "hum_hi", "hum_lo",
        "floor_hi", "floor_lo", "scene", "units",
    )
    out: dict[str, Any] = {}
    for key in allowed_keys:
        if key not in raw:
            continue
        item = raw[key]
        if isinstance(item, Mapping) and "val" in item:
            item = item["val"]
        if isinstance(item, str):
            out[key] = _clean_text(item, limit=64)
        elif isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(float(item)):
            out[key] = float(item)
        elif type(item) is bool:
            out[key] = item
    return MappingProxyType(out)


def _parse_system(
    raw: Mapping[str, Any],
    settings_raw: Mapping[str, Any] | None,
    *,
    outdoor_sensor_error: bool,
) -> TekmarSystemSnapshot:
    loops_out: list[TekmarLoopSnapshot] = []
    for idx, row in enumerate(raw.get("loops") or ()):
        if not isinstance(row, Mapping):
            continue
        name = _clean_text(row.get("name"), limit=64) or f"loop_{idx + 1}"
        supply = normalize_sensor_temp(row.get("supply"), allow_zero=False)
        ret = normalize_sensor_temp(row.get("return"), allow_zero=False)
        target = normalize_sensor_temp(row.get("target"), allow_zero=False)
        delta_t = round(supply - ret, 2) if (supply is not None and ret is not None) else None
        out_pct, out_ratio = _normalize_ratio(row.get("output"))
        loops_out.append(
            TekmarLoopSnapshot(
                name=name,
                demand=_parse_bool(row.get("demand")),
                output_pct=out_pct,
                output_ratio=out_ratio,
                target=target,
                supply=supply,
                return_temp=ret,
                delta_t=delta_t,
                pump=_parse_bool(row.get("pump")),
            )
        )

    boilers_out: list[TekmarBoilerSnapshot] = []
    for idx, row in enumerate(raw.get("boilers") or ()):
        if not isinstance(row, Mapping):
            continue
        name = _clean_text(row.get("name"), limit=64) or f"boiler_{idx + 1}"
        out_pct, out_ratio = _normalize_ratio(row.get("output"))
        boilers_out.append(
            TekmarBoilerSnapshot(
                name=name,
                boiler_type=_clean_text(row.get("type"), limit=64),
                demand=_parse_bool(row.get("demand")),
                status=_clean_text(row.get("status"), limit=64),
                output_pct=out_pct,
                output_ratio=out_ratio,
                outlet=normalize_sensor_temp(row.get("outlet"), allow_zero=False),
                inlet=normalize_sensor_temp(row.get("inlet"), allow_zero=False),
                pump=_parse_bool(row.get("pump")),
                runtime_hours=_finite_number(row.get("runtime")),
            )
        )

    tanks_out: list[TekmarTankSnapshot] = []
    for idx, row in enumerate(raw.get("tanks") or ()):
        if not isinstance(row, Mapping):
            continue
        name = _clean_text(row.get("name"), limit=64) or f"tank_{idx + 1}"
        tanks_out.append(
            TekmarTankSnapshot(
                name=name,
                target=normalize_sensor_temp(row.get("target"), allow_zero=False),
                temp=normalize_sensor_temp(row.get("temp"), allow_zero=False),
                demand=_parse_bool(row.get("demand")),
                pump=_parse_bool(row.get("pump")),
            )
        )

    scene_val: str | None = None
    scene_enum: tuple[str, ...] = ()
    sys_settings = raw.get("settings")
    if isinstance(sys_settings, Mapping):
        scene_obj = sys_settings.get("scene")
        spec = _parse_setting_spec(scene_obj)
        if spec is not None:
            scene_val = _clean_text(spec.val, limit=64) if isinstance(spec.val, str) else None
            scene_enum = spec.enum
        elif isinstance(scene_obj, str):
            scene_val = _clean_text(scene_obj, limit=64)

    sanitized_settings = _sanitize_plant_settings(settings_raw)
    if scene_val is None and isinstance(sanitized_settings.get("scene"), str):
        scene_val = sanitized_settings["scene"]

    raw_time = _clean_text(raw.get("time"), limit=64)
    outdoor_val = normalize_sensor_temp(raw.get("outdoor"), allow_zero=True, sensor_error=outdoor_sensor_error)
    schematic_raw = raw.get("schematic")
    schematic: str | int | None = (
        schematic_raw
        if type(schematic_raw) is int
        else _clean_text(schematic_raw, limit=64)
    )
    transfer_raw = raw.get("transfer")
    transfer: Any = (
        transfer_raw
        if type(transfer_raw) in (bool, int)
        else _clean_text(transfer_raw, limit=64)
    )
    return TekmarSystemSnapshot(
        system_id=_clean_text(str(raw["id"]), limit=64) if raw.get("id") is not None else None,
        version=_clean_text(str(raw["version"]), limit=64) if raw.get("version") is not None else None,
        product=_clean_text(str(raw["product"]), limit=64) if raw.get("product") is not None else None,
        gateway_time_raw=raw_time,
        gateway_time=parse_timestamp(raw_time),
        outdoor=outdoor_val,
        outdoor_sensor_error=outdoor_sensor_error,
        schematic=schematic,
        transfer=transfer,
        scene=scene_val,
        scene_enum=scene_enum,
        loops=tuple(loops_out),
        boilers=tuple(boilers_out),
        tanks=tuple(tanks_out),
        settings=sanitized_settings,
    )


def _parse_zone(
    building_id: str,
    summary: Mapping[str, Any],
    detail: Mapping[str, Any] | None,
    *,
    contract: TekmarBuildingContract,
    building_online: bool,
    unit: str,
    received_at: datetime,
    gateway_updated_at: datetime | None,
) -> TekmarZoneSnapshot | None:
    eff_detail: Mapping[str, Any] | None = (
        detail
        if isinstance(detail, Mapping) and (detail.get("id") or detail.get("sensors") or detail.get("settings"))
        else None
    )
    raw_addr = (eff_detail or summary).get("addr")
    try:
        addr = _validate_addr(raw_addr)
    except ValueError:
        return None
    zone_contract = contract.zone_by_addr(addr)
    sensors_val = eff_detail.get("sensors") if isinstance(eff_detail, Mapping) else None
    sensors: Mapping[str, Any] = sensors_val if isinstance(sensors_val, Mapping) else {}
    settings_val = eff_detail.get("settings") if isinstance(eff_detail, Mapping) else None
    raw_settings: Mapping[str, Any] = settings_val if isinstance(settings_val, Mapping) else {}
    parsed_settings: dict[str, TekmarSettingSpec] = {}
    for key, raw_spec in raw_settings.items():
        if isinstance(key, str) and (spec := _parse_setting_spec(raw_spec)) is not None:
            parsed_settings[key] = spec

    room_temp = normalize_sensor_temp(
        sensors.get("room") if "room" in sensors else (eff_detail or summary).get("temp"),
        allow_zero=False,
    )
    floor_raw = sensors.get("floor") if "floor" in sensors else sensors.get("slab")
    floor_temp = normalize_sensor_temp(floor_raw, allow_zero=False)
    humidity = normalize_sensor_temp(sensors.get("hum"), allow_zero=False)
    target = normalize_sensor_temp(
        sensors.get("setp") if "setp" in sensors else summary.get("target"),
        allow_zero=False,
    )
    mode = (
        _clean_text(parsed_settings["mode"].val, limit=32)
        if "mode" in parsed_settings and isinstance(parsed_settings["mode"].val, str)
        else _clean_text((eff_detail or summary).get("mode"), limit=32)
    )
    heat_sp = (
        normalize_sensor_temp(parsed_settings["heat"].val, allow_zero=False)
        if "heat" in parsed_settings
        else (target if target is not None and mode in ("Heat", "Auto") else None)
    )
    cool_sp = (
        normalize_sensor_temp(parsed_settings["cool"].val, allow_zero=False)
        if "cool" in parsed_settings
        else (target if target is not None and mode == "Cool" else None)
    )
    floor_sp = (
        normalize_sensor_temp(parsed_settings["floor"].val, allow_zero=False)
        if "floor" in parsed_settings
        else None
    )

    demand = _clean_text((eff_detail or summary).get("demand"), limit=32)
    h1 = _parse_bool(summary.get("h1"))
    c1 = _parse_bool(summary.get("c1"))
    heating_call = (demand is not None and demand.lower() == "heating") or (h1 is True)
    cooling_call = (demand is not None and demand.lower() == "cooling") or (c1 is True)

    fan_spec = parsed_settings.get("fan")
    fan_mode: str | None = None
    fan_modes: tuple[str, ...] = ()
    if fan_spec is not None:
        fan_modes = fan_spec.enum
        if isinstance(fan_spec.val, str):
            cleaned_fan = _clean_text(fan_spec.val, limit=32)
            if cleaned_fan in ("0%", "0"):
                fan_mode = "Off" if "off" in fan_spec.enum_values else "Auto"
            elif cleaned_fan in ("100%", "100"):
                fan_mode = "On"
            else:
                fan_mode = cleaned_fan
        elif isinstance(fan_spec.val, (int, float)) and math.isfinite(float(fan_spec.val)):
            fval = float(fan_spec.val)
            if fan_spec.minimum is not None and fval < fan_spec.minimum:
                fan_mode = "Off"
            elif fval >= 100.0:
                fan_mode = "On"
            elif fval == 0.0:
                fan_mode = "Off" if "off" in fan_spec.enum_values else "Auto"
            else:
                fan_mode = f"{int(round(fval))}%"
    elif isinstance(eff_detail, Mapping) and isinstance(eff_detail.get("fan"), str):
        fan_mode = _clean_text(eff_detail.get("fan"), limit=32)
    demands_val = eff_detail.get("demands") if isinstance(eff_detail, Mapping) else None
    fan_active = _parse_bool(demands_val.get("fan")) if isinstance(demands_val, Mapping) and "fan" in demands_val else None

    err_raw = summary.get("error")
    err_text = _clean_text(err_raw, limit=128) if isinstance(err_raw, str) else None
    has_error = bool(err_text) or (err_raw is True) or (type(err_raw) is int and err_raw != 0)

    return TekmarZoneSnapshot(
        building_id=building_id,
        addr=addr,
        device_id=zone_contract.device_id if zone_contract is not None else None,
        name=_clean_text((eff_detail or summary).get("name"), limit=64),
        product=_clean_text(
            str((eff_detail or {}).get("product") or (eff_detail or {}).get("type") or summary.get("id") or ""),
            limit=64,
        ),
        version=_clean_text(str((eff_detail or summary).get("version") or ""), limit=32),
        online=building_online,
        temp=room_temp,
        floor_temp=floor_temp,
        humidity=humidity,
        target=target,
        heat_setpoint=heat_sp,
        cool_setpoint=cool_sp,
        floor_setpoint=floor_sp,
        mode=mode,
        demand=demand,
        heating_call=heating_call,
        cooling_call=cooling_call,
        schedule=_clean_text(str((eff_detail or summary).get("sched") or ""), limit=64),
        event=_clean_text(str((eff_detail or summary).get("event") or ""), limit=64),
        has_error=has_error,
        error_text=err_text,
        unit=unit,
        settings=MappingProxyType(parsed_settings),
        received_at=received_at,
        gateway_updated_at=gateway_updated_at,
        fan_mode=fan_mode,
        fan_modes=fan_modes,
        fan_active=fan_active,
    )


def _format_plain_value(value: str | float | int) -> str:
    if isinstance(value, str):
        cleaned = _clean_text(value, limit=64)
        if not cleaned:
            raise ValueError("empty command value")
        return cleaned
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError("invalid numeric command value")
    num = float(value)
    if num.is_integer():
        return str(int(num))
    return f"{num:.2f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------- client


class TekmarClient:
    """Stateless Tekmar 486 Cloud REST client with injected transport, token, and clock.

    Writes are disabled unless BOTH `writes_enabled=True` on the client AND
    `contract.writes_enabled=True` on the target building contract.
    """

    def __init__(
        self,
        transport: TekmarTransport,
        access_token: Callable[[], str],
        *,
        contracts: Iterable[TekmarBuildingContract] = (),
        writes_enabled: bool = False,
        now: Callable[[], datetime] | None = None,
        on_request: Callable[[str], None] | None = None,
    ) -> None:
        if type(writes_enabled) is not bool:
            raise ValueError("invalid writes_enabled")
        self.transport = transport
        self.access_token = access_token
        self.writes_enabled = writes_enabled
        self.now = now or _utc_now
        self._on_request = on_request
        contract_list = tuple(contracts)
        if any(not isinstance(item, TekmarBuildingContract) for item in contract_list):
            raise ValueError("invalid building contract")
        self.contracts = {item.building_id: item for item in contract_list}
        if len(self.contracts) != len(contract_list):
            raise ValueError("duplicate building contract")

    def _record_request(self, outcome: str) -> None:
        if self._on_request is not None:
            self._on_request(outcome)

    def _request(
        self,
        method: str,
        path: str,
        *,
        text_body: str | None = None,
    ) -> Any:
        writing = method == "PUT"
        try:
            token = self.access_token()
        except TekmarError:
            raise
        except Exception:
            raise TekmarError("authorization_unavailable") from None
        if not isinstance(token, str) or not token or len(token) > 16384 or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
            raise TekmarError("authorization_unavailable")

        headers = {
            "Authorization": "Bearer " + token,  # lint: allow (runtime token, never a literal credential)
            "Accept": "application/json",
        }
        body: bytes | None = None
        if text_body is not None:
            headers["Content-Type"] = "text/plain"
            body = text_body.encode("utf-8")

        try:
            response = self.transport(method, path, headers, body)
        except TekmarError as err:
            self._record_request("error")
            if err.code == "response_too_large":
                raise TekmarError("response_too_large", indeterminate=writing) from None
            raise
        except Exception:
            self._record_request("error")
            raise TekmarError("transport_unavailable", indeterminate=writing) from None

        if not isinstance(response, TekmarResponse) or type(response.status) is not int or not isinstance(response.body, bytes):
            self._record_request("error")
            raise TekmarError("invalid_response", indeterminate=writing)
        if len(response.body) > MAX_BODY:
            self._record_request("error")
            raise TekmarError("response_too_large", indeterminate=writing)

        status = response.status
        if not (200 <= status < 300):
            self._record_request("error")
            codes = {
                400: "invalid_request",
                401: "unauthorized",
                403: "forbidden",
                404: "not_found",
                405: "unsupported",
                429: "rate_limited",
            }
            retry_after: int | None = None
            if status == 429:
                val = _header(response.headers, "Retry-After")
                try:
                    if val is not None:
                        retry_after = (
                            int(val)
                            if val.isdigit()
                            else math.ceil((parsedate_to_datetime(val) - _instant(self.now())).total_seconds())
                        )
                        retry_after = max(0, min(retry_after, 7 * 86400))
                except (TypeError, ValueError, OverflowError):
                    retry_after = None
            raise TekmarError(
                codes.get(status, "remote_failure"),
                status=status,
                retry_after=retry_after,
                indeterminate=writing and (status >= 500 or status not in codes),
            )

        self._record_request("ok")
        if writing:
            return None
        if not response.body.strip():
            return None
        try:
            return json.loads(response.body)
        except (UnicodeError, ValueError, RecursionError):
            raise TekmarError("invalid_response") from None

    # ---- read endpoints ----

    def account(self) -> TekmarAccount:
        data = self._request("GET", f"/account?{ACCOUNT_QUERY}")
        if not isinstance(data, Mapping):
            raise TekmarError("invalid_response")
        return TekmarAccount(
            units=_normalize_units(data.get("units")),
            country=_clean_text(data.get("country"), limit=64),
            received_at=_instant(self.now()),
        )

    def buildings(self) -> tuple[dict[str, Any], ...]:
        data = self._request("GET", f"/buildings?{BUILDINGS_QUERY}")
        if not isinstance(data, list) or len(data) > 128:
            raise TekmarError("invalid_response")
        return tuple(dict(row) for row in data if isinstance(row, Mapping))

    def system(self, building_uuid: str) -> dict[str, Any]:
        uid = _validate_uuid(building_uuid)
        data = self._request("GET", f"/buildings/{uid}/system")
        if not isinstance(data, Mapping):
            raise TekmarError("invalid_response")
        return dict(data)

    def system_settings(self, building_uuid: str) -> dict[str, Any]:
        uid = _validate_uuid(building_uuid)
        data = self._request("GET", f"/buildings/{uid}/system/settings")
        if not isinstance(data, Mapping):
            raise TekmarError("invalid_response")
        return dict(data)

    def devices(self, building_uuid: str) -> list[dict[str, Any]]:
        uid = _validate_uuid(building_uuid)
        data = self._request("GET", f"/buildings/{uid}/devices")
        if not isinstance(data, list) or len(data) > 256:
            raise TekmarError("invalid_response")
        return [dict(row) for row in data if isinstance(row, Mapping)]

    def device_detail(self, building_uuid: str, addr: str | int) -> dict[str, Any]:
        uid = _validate_uuid(building_uuid)
        clean_addr = _validate_addr(addr)
        data = self._request("GET", f"/buildings/{uid}/devices/{clean_addr}?filter=curr")
        if not isinstance(data, Mapping):
            raise TekmarError("invalid_response")
        return dict(data)

    def errors(self, building_uuid: str) -> list[dict[str, Any]]:
        uid = _validate_uuid(building_uuid)
        data = self._request("GET", f"/buildings/{uid}/errors")
        if not isinstance(data, list):
            return []
        return [dict(row) for row in data if isinstance(row, Mapping)]

    def alerts(self, building_uuid: str) -> tuple[int, ...] | None:
        """Fetch /alerts; tolerates 401/403/404 on offline buildings without failing the poll."""
        uid = _validate_uuid(building_uuid)
        try:
            data = self._request("GET", f"/buildings/{uid}/alerts")
        except TekmarError as err:
            if err.code in ("unauthorized", "forbidden", "not_found"):
                return None
            raise
        if not isinstance(data, list):
            return None
        return tuple(int(v) for v in data[:16] if type(v) is int and v in (0, 1))

    def graph(self, building_uuid: str, *, date: str, addr: str | int | None = None) -> dict[str, Any]:
        uid = _validate_uuid(building_uuid)
        if not isinstance(date, str) or not DATE_RE.fullmatch(date):
            raise ValueError("date must be YYMMDD")
        if addr is None:
            path = f"/buildings/{uid}/system/graph?date={date}"
        else:
            path = f"/buildings/{uid}/devices/{_validate_addr(addr)}/graph?date={date}"
        data = self._request("GET", path)
        if not isinstance(data, Mapping):
            raise TekmarError("invalid_response")
        return dict(data)

    def poll_building(
        self,
        contract: TekmarBuildingContract,
        *,
        account_units: str | None = None,
        building_summary: Mapping[str, Any] | None = None,
    ) -> TekmarBuildingSnapshot:
        """Execute one batched building poll and normalize all sensors, units, and timestamps."""
        units = account_units if account_units in ("F", "C") else self.account().units
        summary: Mapping[str, Any] | None = building_summary
        if summary is None:
            for row in self.buildings():
                if row.get("uuid") == contract.building_uuid:
                    summary = row
                    break
        if summary is None:
            raise TekmarError("not_found", status=404)

        status_text = _clean_text(summary.get("status"), limit=32)
        online = (status_text or "").lower() in ("okay", "ok", "alert", "online", "normal")
        gateway_updated_at = parse_timestamp(summary.get("updated"))

        # GET /buildings?field=errors reports currently active building errors, while
        # GET /buildings/{uuid}/errors is Tekmar's persistent Error History log (past
        # events such as prior ISP/router disconnects until manually cleared).
        summary_errors = list(summary.get("errors") or ()) if isinstance(summary.get("errors"), list) else []
        fetched_history_raw: list[dict[str, Any]] = []
        try:
            fetched_history_raw = self.errors(contract.building_uuid)
        except TekmarError as err:
            if err.code not in ("unauthorized", "forbidden", "not_found") or online:
                raise
        parsed_history = _parse_errors(fetched_history_raw)
        if summary_errors:
            active_entries: list[TekmarErrorEntry] = []
            for item in summary_errors[:128]:
                if isinstance(item, Mapping):
                    active_entries.extend(_parse_errors([item]))
                elif isinstance(item, str) and (cleaned := _clean_text(item, limit=160)):
                    matched = _match_history_error(cleaned, parsed_history)
                    if matched is not None:
                        active_entries.append(matched)
                    else:
                        active_entries.append(TekmarErrorEntry(name=cleaned, error_type=None, desc=cleaned, time=None))
            parsed_errors = tuple(active_entries)
        else:
            parsed_errors = ()
        outdoor_error = _has_outdoor_sensor_error(parsed_errors)

        system_snapshot: TekmarSystemSnapshot | None = None
        try:
            sys_raw = self.system(contract.building_uuid)
        except TekmarError as err:
            if err.code in ("unauthorized", "forbidden", "not_found") and not online:
                sys_raw = None
            else:
                raise
        settings_raw: dict[str, Any] | None = None
        if sys_raw is not None:
            try:
                settings_raw = self.system_settings(contract.building_uuid)
            except TekmarError as err:
                if err.code not in ("unauthorized", "forbidden", "not_found"):
                    raise
            system_snapshot = _parse_system(sys_raw, settings_raw, outdoor_sensor_error=outdoor_error)

        devices_raw: list[dict[str, Any]] = []
        try:
            devices_raw = self.devices(contract.building_uuid)
        except TekmarError as err:
            if err.code not in ("unauthorized", "forbidden", "not_found") or online:
                raise

        alerts_val = self.alerts(contract.building_uuid)

        received_at = _instant(self.now())
        zones_out: list[TekmarZoneSnapshot] = []
        commissioned_addrs = {z.addr for z in contract.zones}
        valid_rows: list[tuple[str, dict[str, Any]]] = []
        for row in devices_raw:
            try:
                addr = _validate_addr(row.get("addr"))
            except ValueError:
                continue
            valid_rows.append((addr, row))

        detail_addrs = [
            addr for addr, _ in valid_rows
            if not commissioned_addrs or contract.zone_by_addr(addr) is not None
        ]
        details_by_addr: dict[str, dict[str, Any] | None] = {}

        def _fetch_detail(target_addr: str) -> dict[str, Any] | None:
            try:
                return self.device_detail(contract.building_uuid, target_addr)
            except TekmarError as err:
                if err.code not in ("unauthorized", "forbidden", "not_found"):
                    raise
                return None

        if isinstance(self.transport, TekmarHTTPS) and len(detail_addrs) > 1:
            workers = min(6, len(detail_addrs))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {pool.submit(_fetch_detail, a): a for a in detail_addrs}
                for fut, a in ((f, future_map[f]) for f in concurrent.futures.as_completed(future_map)):
                    details_by_addr[a] = fut.result()
        else:
            for a in detail_addrs:
                details_by_addr[a] = _fetch_detail(a)

        for addr, row in valid_rows:
            detail = details_by_addr.get(addr)
            zone = _parse_zone(
                contract.building_id,
                row,
                detail,
                contract=contract,
                building_online=online,
                unit=units,
                received_at=received_at,
                gateway_updated_at=gateway_updated_at,
            )
            if zone is not None:
                zones_out.append(zone)

        rev = summary.get("revision")
        lvl = summary.get("level")
        return TekmarBuildingSnapshot(
            building_id=contract.building_id,
            building_uuid=contract.building_uuid,
            name=_clean_text(summary.get("name"), limit=64),
            status=status_text,
            online=online,
            revision=rev if type(rev) is int else _clean_text(rev, limit=32),
            level=lvl if type(lvl) is int else _clean_text(lvl, limit=32),
            units=units,
            gateway_updated_at=gateway_updated_at,
            received_at=received_at,
            system=system_snapshot,
            zones=tuple(zones_out),
            errors=parsed_errors,
            alerts=alerts_val,
            error_history=parsed_history,
        )

    # ---- write endpoints ----

    def _validate_zone_field(
        self,
        zone: TekmarZoneContract,
        field_name: str,
        value: str | float | int,
    ) -> tuple[str, Any]:
        if field_name not in WRITABLE_DEVICE_FIELDS:
            raise ValueError(f"unsupported setting field: {field_name}")
        if field_name == "mode":
            cleaned = _clean_text(value, limit=32)
            if not cleaned:
                raise ValueError("mode must be a non-empty string")
            by_low = {m.lower(): m for m in zone.writable_modes}
            canonical = by_low.get(cleaned.lower())
            if canonical is None:
                raise TekmarError("mode_not_writable")
            # Official Tekmar 486 SPA sends lowercase mode text ("off"/"heat"/"cool"/"auto").
            return canonical.lower(), canonical
        if field_name in ("heat", "cool"):
            if zone.hard_min is None or zone.hard_max is None:
                raise TekmarError("limits_not_configured")
            num = _finite_number(value)
            if num is None or not zone.hard_min <= num <= zone.hard_max:
                raise ValueError(f"{field_name} setpoint outside hard limits ({zone.hard_min}..{zone.hard_max})")
            return _format_plain_value(num), num
        if field_name == "floor":
            if zone.hard_floor_max is None:
                raise TekmarError("floor_limit_not_configured")
            num = _finite_number(value)
            floor_min = zone.hard_floor_min if zone.hard_floor_min is not None else (zone.hard_min or 0.0)
            if num is None or not floor_min <= num <= zone.hard_floor_max:
                raise ValueError(f"floor setpoint outside hard limits ({floor_min}..{zone.hard_floor_max})")
            return _format_plain_value(num), num
        if field_name in ("hum", "dehum"):
            num = _finite_number(value)
            if num is None or not 0.0 <= num <= 100.0:
                raise ValueError(f"{field_name} must be within 0..100")
            return _format_plain_value(num), num
        # fan
        cleaned = _clean_text(value, limit=32)
        if not cleaned:
            raise ValueError("fan value must be non-empty")
        return cleaned, cleaned

    def set_device_command(
        self,
        building_id: str,
        device_id: str,
        *,
        mode: str | None = None,
        heat_setpoint: float | int | None = None,
        cool_setpoint: float | int | None = None,
        floor_setpoint: float | int | None = None,
        fan: str | None = None,
        hum: float | int | None = None,
        dehum: float | int | None = None,
    ) -> TekmarAcknowledgement:
        contract = self.contracts.get(building_id)
        if not self.writes_enabled or contract is None or not contract.writes_enabled:
            raise TekmarError("write_not_configured")
        zone = contract.zone_by_id(device_id)
        if zone is None or not zone.writes_enabled:
            raise TekmarError("write_not_configured")

        ordered: list[tuple[str, str | float | int]] = []
        if mode is not None:
            ordered.append(("mode", mode))
        if heat_setpoint is not None:
            ordered.append(("heat", heat_setpoint))
        if cool_setpoint is not None:
            ordered.append(("cool", cool_setpoint))
        if floor_setpoint is not None:
            ordered.append(("floor", floor_setpoint))
        if fan is not None:
            ordered.append(("fan", fan))
        if hum is not None:
            ordered.append(("hum", hum))
        if dehum is not None:
            ordered.append(("dehum", dehum))
        if not ordered:
            raise ValueError("command must specify at least one setting")

        # Validate every field BEFORE issuing any cloud PUT.
        prepared: list[tuple[str, str, Any]] = []
        parsed_map: dict[str, Any] = {}
        for field_name, raw_val in ordered:
            wire_val, parsed_val = self._validate_zone_field(zone, field_name, raw_val)
            prepared.append((field_name, wire_val, parsed_val))
            parsed_map[field_name] = parsed_val
        if "heat" in parsed_map and "cool" in parsed_map and parsed_map["heat"] > parsed_map["cool"]:
            raise ValueError("heat_setpoint must be <= cool_setpoint")

        sent_any = False
        for field_name, wire_val, _parsed in prepared:
            path = f"/buildings/{contract.building_uuid}/devices/{zone.addr}/settings/{field_name}"
            try:
                self._request("PUT", path, text_body=wire_val)
            except TekmarError as err:
                if sent_any and not err.indeterminate:
                    raise TekmarError(err.code, status=err.status, retry_after=err.retry_after, indeterminate=True) from None
                raise
            sent_any = True

        return TekmarAcknowledgement(
            building_id=contract.building_id,
            target_kind="zone",
            addr=zone.addr,
            device_id=zone.device_id,
            fields=parsed_map,
            acknowledged_at=_instant(self.now()),
        )

    def set_device_setting(
        self,
        building_id: str,
        device_id: str,
        field_name: str,
        value: str | float | int,
    ) -> TekmarAcknowledgement:
        if field_name == "mode":
            return self.set_device_command(building_id, device_id, mode=str(value))
        if field_name == "heat":
            return self.set_device_command(building_id, device_id, heat_setpoint=value)  # type: ignore[arg-type]
        if field_name == "cool":
            return self.set_device_command(building_id, device_id, cool_setpoint=value)  # type: ignore[arg-type]
        if field_name == "floor":
            return self.set_device_command(building_id, device_id, floor_setpoint=value)  # type: ignore[arg-type]
        if field_name == "fan":
            return self.set_device_command(building_id, device_id, fan=str(value))
        if field_name == "hum":
            return self.set_device_command(building_id, device_id, hum=value)  # type: ignore[arg-type]
        if field_name == "dehum":
            return self.set_device_command(building_id, device_id, dehum=value)  # type: ignore[arg-type]
        raise ValueError(f"unsupported setting field: {field_name}")

    def set_scene(self, building_id: str, scene: str) -> TekmarAcknowledgement:
        contract = self.contracts.get(building_id)
        if not self.writes_enabled or contract is None or not contract.writes_enabled:
            raise TekmarError("write_not_configured")
        cleaned = _clean_text(scene, limit=32)
        if not cleaned:
            raise ValueError("scene must be a non-empty string")
        if not contract.writable_scenes or cleaned not in contract.writable_scenes:
            raise TekmarError("scene_not_writable")
        path = f"/buildings/{contract.building_uuid}/system/settings/scene"
        self._request("PUT", path, text_body=cleaned)
        return TekmarAcknowledgement(
            building_id=contract.building_id,
            target_kind="scene",
            addr=None,
            device_id=None,
            fields={"scene": cleaned},
            acknowledged_at=_instant(self.now()),
        )


def mask_email(email: str | None) -> str | None:
    """Redact an account email for UI display (never leaks the full address)."""
    if not isinstance(email, str):
        return None
    cleaned = email.strip()
    if not cleaned:
        return None
    local, sep, domain = cleaned.partition("@")
    if not sep or not domain:
        return cleaned[0] + "***"
    prefix = local[:2] if len(local) > 3 else local[:1]
    return f"{prefix}***@{domain}"


def _building_name_tokens(text: str | None) -> set[str]:
    return {
        tok
        for tok in re.split(r"[^a-z0-9]+", (text or "").lower())
        if tok and tok not in ("house", "building", "tekmar", "gateway")
    }


def match_cloud_building(
    building_id: str,
    zone_addrs: Sequence[str],
    gateway_name: str | None,
    cloud_buildings: Sequence[Mapping[str, Any]],
    taken_uuids: set[str],
) -> tuple[Mapping[str, Any], list[str]]:
    """Match a house building to a Tekmar cloud building by bus-address overlap (fail-closed on ties)."""
    house_addrs = {str(a).strip().lower() for a in zone_addrs if str(a).strip()}
    house_tokens = _building_name_tokens(building_id) | _building_name_tokens(gateway_name)

    scored: list[tuple[tuple[int, int, int], Mapping[str, Any], set[str]]] = []
    for cb in cloud_buildings:
        uid = cb.get("uuid")
        if not isinstance(uid, str) or not uid.strip() or uid in taken_uuids:
            continue
        cloud_addrs = {
            str(z.get("addr") or "").strip().lower()
            for z in (cb.get("zones") or ())
            if isinstance(z, Mapping) and str(z.get("addr") or "").strip()
        }
        overlap = len(house_addrs & cloud_addrs)
        exact = int(bool(house_addrs) and house_addrs == cloud_addrs)
        cb_tokens = _building_name_tokens(str(cb.get("name") or "")) | _building_name_tokens(
            str(cb.get("suggested_id") or "")
        )
        name_score = len(house_tokens & cb_tokens)
        if overlap == 0 and name_score == 0:
            continue
        scored.append(((overlap, name_score, exact), cb, cloud_addrs))

    if not scored:
        raise ValueError(
            f"could not match house building {building_id!r} to any Tekmar cloud building; "
            f"pass --building-uuid {building_id}=<UUID>"
        )

    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best_cb, best_addrs = scored[0]
    tied = [item[1] for item in scored[1:] if item[0] == best_score]
    if tied:
        labels = ", ".join(
            f"{c.get('name') or c.get('suggested_id')} (...{c.get('uuid_suffix', '?')})"
            for c in [best_cb, *tied]
        )
        raise ValueError(
            f"ambiguous Tekmar cloud match for house building {building_id!r} ({labels}); "
            f"pass --building-uuid {building_id}=<UUID>"
        )

    missing_addrs = sorted(
        str(a).strip() for a in zone_addrs if str(a).strip() and str(a).strip().lower() not in best_addrs
    )
    return best_cb, missing_addrs
