"""Session/PAT boundary. Bearer credentials are never accepted from a URL."""

import hashlib
import hmac
import math
import threading
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.contrib.auth import authenticate, login
from django.contrib.sessions.models import Session
from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.db import transaction
from django.utils import timezone

from oh_access import metrics

from .addresses import peer_bucket
from .models import LoginThrottle, PersonalToken, RoomPolicy, User
from .security import get_state, permissions
from .services import Problem, audit, is_admin, peer_digest

# Password attempts. A (username, peer) pair locks hard after a few failures;
# a username across all peers is slowed exponentially but never locked, so
# another peer cannot lock an administrator out; a peer is bounded across
# usernames. Only failures count. Peers are IPv4 addresses or IPv6 /64s.
WINDOW = timedelta(minutes=5)
PAIR_LIMIT = 5
PEER_LIMIT = 30
USER_FREE = 10
USER_MAX_DELAY = 60
# Argon2 is deliberately expensive; bound concurrent verifications.
HASHING = threading.BoundedSemaphore(2)
HASH_WAIT = 10

_revocation_lock = threading.Lock()
_revocation_version = 0


def auth_revocation_version() -> int:
    """Process-local counter incremented whenever credentials or guest visibility change."""
    return _revocation_version


def bump_auth_revocation() -> int:
    """Signal open SSE streams in this process to revalidate credentials immediately."""
    global _revocation_version
    with _revocation_lock:
        _revocation_version += 1
        return _revocation_version


class Guest:
    """The anonymous principal: in memory only, never a stored account.

    cameras is the guest_cameras setting it was admitted under, for the one
    request it is the principal of.
    """
    pk = 0
    username = "Guest"
    admin = False
    is_active = True
    is_guest = True
    auth_revision = 0

    def __init__(self, cameras, peer=""):
        self.cameras = cameras
        self._identity_context = {"guest": True, "peer": peer}


#: Every problem code the gateway answers with (tests hold every Problem and
#: failure() to it). thermite_gateway_problems_total counts each by code;
#: anything outside it counts as other.
PROBLEMS = frozenset({
    "already_initialized", "appliance_forbidden", "appliance_limit_clamped", "appliance_not_configured",
    "appliance_unavailable", "authorization_changed", "body_too_large", "climate_forbidden", "climate_limit_clamped",
    "climate_not_configured", "climate_unavailable", "credential_expired",
    "csrf_failed", "device_locked", "forbidden", "history_unavailable", "invalid_active", "invalid_admin", "invalid_command",
    "invalid_contract", "invalid_event", "invalid_host", "invalid_json", "invalid_lock", "invalid_login", "invalid_origin",
    "invalid_pairing_command", "invalid_password", "invalid_policy", "invalid_preset", "invalid_schedule", "invalid_sdp",
    "invalid_security",
    "invalid_setup_code", "invalid_setup_lifetime", "invalid_telemetry", "invalid_token", "invalid_token_channel",
    "invalid_topics", "invalid_user", "json_required", "last_admin", "liebherr_auth_failed", "liebherr_auth_required",
    "liebherr_sync_conflict", "login_required", "login_throttled",
    "invalid_query", "invalid_ref", "media_unavailable", "method_not_allowed", "missing_field", "mixed_authentication",
    "music_failed", "music_not_configured", "music_unavailable", "music_unclaimed", "not_found",
    "policy_unavailable", "power_forbidden", "power_not_configured", "power_unavailable",
    "revision_conflict", "room_locked", "room_state_changed", "room_state_unavailable",
    "runtime_busy", "runtime_not_configured", "runtime_unavailable", "secure_connection_required",
    "security_unavailable", "session_expired", "session_required", "tekmar_auth_failed", "tekmar_auth_required",
    "tekmar_sync_conflict", "telemetry_throttled", "tidal_not_started",
    "too_many_streams", "tuya_auth_failed", "tuya_commission_failed",
    "unknown_action", "unknown_appliance", "unknown_building", "unknown_event", "unknown_field",
    "unknown_power_device", "unknown_preset", "unknown_room", "unknown_speaker", "unknown_zone", "zone_locked", "other"})
for _code in PROBLEMS:
    metrics.PROBLEMS.labels(_code)


def failure(code, status=403, *, retry_after=None, allow=None, detail=None):
    # "error" is the stable member every client reads; detail adds only fixed
    # codes/paths chosen by the server.
    metrics.problem(code if code in PROBLEMS else "other")
    response = JsonResponse({"error": code, **(detail or {})}, status=status)
    response["Cache-Control"] = "no-store"
    if retry_after is not None:
        response["Retry-After"] = str(max(1, math.ceil(retry_after)))
    if allow:
        response["Allow"] = ", ".join(allow)
    return response


def problem_response(exc):
    return failure(exc.code, exc.status, retry_after=exc.retry_after, allow=exc.allow, detail=exc.detail)


def not_allowed(*methods):
    return failure("method_not_allowed", 405, allow=methods)


def csrf_failure(request, reason=""):
    return failure("csrf_failed")


def bearer(request):
    header = request.headers.get("Authorization", "")
    if not header:
        return None
    scheme, _, raw = header.partition(" ")
    if scheme.lower() != "bearer" or not raw or len(header) > 256 or any(c.isspace() for c in raw):
        raise Problem("invalid_token", 401)
    token = PersonalToken.objects.select_related("user").filter(digest=hashlib.sha256(raw.encode()).hexdigest()).first()
    if not token or token.revoked or token.expires_at <= timezone.now() or not token.user.is_active or token.auth_revision != token.user.auth_revision:
        raise Problem("invalid_token", 401)
    return token


class IdentityCSRF(CsrfViewMiddleware):
    def process_view(self, request, callback, callback_args, callback_kwargs):
        from .guest import listener
        if listener(request):
            # No cookie or credential reaches here; GuestListener required the
            # listener's own Origin and a JSON body instead.
            return None
        if getattr(callback, "token_login", False):
            if request.method != "POST":
                return None  # The view answers 405 with its Allow header.
            if request.content_type != "application/json" or request.headers.get("Origin") or request.COOKIES:
                return failure("invalid_token_channel")
            return None
        if request.headers.get("Authorization"):
            # No ambient cookies or browser origins on the TUI token channel.
            if request.COOKIES.get(settings.SESSION_COOKIE_NAME) or request.headers.get("Origin"):
                return failure("mixed_authentication")
            try:
                request.identity_token = bearer(request)
            except Problem as exc:
                if getattr(callback, "idempotent_logout", False):
                    # Signing out an already invalid terminal credential succeeds
                    # without effect; there is no session or token to end.
                    request.identity_token = None
                    return None
                return problem_response(exc)
            return None
        try:
            return super().process_view(request, callback, callback_args, callback_kwargs)
        except RequestDataTooBig:
            return failure("body_too_large", 413)


def principal(request):
    """The request's principal: its token's or session's account, else the
    Guest. A credential that no longer holds is refused, never a Guest."""
    # The settings as this request was admitted; what a Guest sees reuses the read.
    state = request.identity_state = get_state()
    peer = peer_digest(request)
    token = getattr(request, "identity_token", None)
    if token:
        # bearer() has just checked the token, account and revision.
        token.user._identity_context = {"token": token.pk, "peer": peer}
        return token.user
    if not request.user.is_authenticated:
        if request.headers.get("Authorization") or request.COOKIES.get(settings.SESSION_COOKIE_NAME):
            raise Problem("session_expired", 401)
        return Guest(state.guest_cameras, peer)
    user = User.objects.filter(pk=request.user.pk, is_active=True).first()
    if not user or request.session.get("identity_revision") != user.auth_revision:
        # Like a deleted session, the rejection happens once: the flushed
        # session's cookie is cleared, and the next request is a Guest.
        request.session.flush()
        bump_auth_revocation()
        raise Problem("session_expired", 401)
    user._identity_context = {"session": request.session.session_key, "peer": peer}
    return user


def revalidate(user):
    """Recheck a queued HTTP credential after lock/DB waits, just before
    effects. A Guest has none to lose: what it may command is each room's
    lock, read under that room's lock."""
    context = getattr(user, "_identity_context", None)
    if context is None:
        return  # Explicit trusted-local service calls have no HTTP credential.
    if context.get("guest"):
        return
    if not User.objects.filter(pk=user.pk, is_active=True, auth_revision=user.auth_revision).exists():
        raise Problem("authorization_changed", 401)
    if context.get("token"):
        valid = PersonalToken.objects.filter(pk=context["token"], user_id=user.pk, revoked=False,
                                             auth_revision=user.auth_revision, expires_at__gt=timezone.now()).exists()
    else:
        valid = Session.objects.filter(session_key=context.get("session"), expire_date__gt=timezone.now()).exists()
    if not valid:
        raise Problem("credential_expired", 401)


def require_account(user):
    """Account-only features: a Guest must sign in."""
    if getattr(user, "is_guest", False):
        raise Problem("login_required", 401)


def require_admin(user):
    require_account(user)
    if not is_admin(user):
        raise Problem("forbidden", 403)


def api(permission=None, methods=("GET",), *, account=False, admin=False, item_methods=None):
    """account: a signed-in Member or Admin; admin: an Admin. A missing
    permission asks a Guest to sign in and refuses an account.
    item_methods, when given, are the methods of the routed item (ident) form."""
    def decorate(view):
        @wraps(view)
        def call(request, *args, **kwargs):
            try:
                allowed = item_methods if item_methods is not None and kwargs.get("ident") is not None else methods
                if request.method not in allowed:
                    raise Problem("method_not_allowed", 405, allow=allowed)
                user = principal(request)
                if admin:
                    require_admin(user)
                elif account:
                    require_account(user)
                if permission and permission not in permissions(user):
                    raise Problem("login_required", 401) if getattr(user, "is_guest", False) else Problem("forbidden", 403)
                request.identity_user = user
                response = view(request, *args, **kwargs)
                # Only a view that chose its own caching (music art) keeps it.
                if "Cache-Control" not in response:
                    response["Cache-Control"] = "no-store"
                return response
            except RequestDataTooBig:
                return failure("body_too_large", 413)
            except (User.DoesNotExist, PersonalToken.DoesNotExist, RoomPolicy.DoesNotExist):
                return failure("not_found", 404)
            except Problem as exc:
                return problem_response(exc)
        return call
    return decorate


def _bucket(*parts):
    return hmac.new(settings.SECRET_KEY.encode(), "\0".join(parts).encode(), hashlib.sha256).hexdigest()


def _wait(keys, now):
    """Seconds before this attempt may run; 0 when it may run now."""
    rows = {row.key: row for row in LoginThrottle.objects.filter(key__in=keys.values(), until__gt=now)}
    pair, peer, user = rows.get(keys["pair"]), rows.get(keys["peer"]), rows.get(keys["user"])
    wait = timedelta(0)
    for row, limit in ((pair, PAIR_LIMIT), (peer, PEER_LIMIT)):
        if row and row.attempts >= limit:
            wait = max(wait, row.until - now)
    if user and user.attempts > USER_FREE:
        # until is the last failure plus WINDOW; delay doubles per failure.
        delay = timedelta(seconds=min(USER_MAX_DELAY, 2 ** min(user.attempts - USER_FREE - 1, 16)))
        wait = max(wait, user.until - WINDOW + delay - now)
    return wait.total_seconds() if wait > timedelta(0) else 0


def _failed(keys, now, account):
    """Count one failure; only existing accounts get a username bucket, so the
    table is bounded by peers rather than by attacker-chosen names."""
    with transaction.atomic():
        for kind, key in keys.items():
            if kind == "user" and not account:
                continue
            row, created = LoginThrottle.objects.get_or_create(key=key, defaults={"attempts": 1, "until": now + WINDOW})
            if not created:
                row.attempts = row.attempts + 1 if row.until > now else 1
                row.until = now + WINDOW
                row.save(update_fields=["attempts", "until"])


def login_user(request, data, create_session=True):
    username, secret = data.get("username"), data.get("password")
    if not isinstance(username, str) or not isinstance(secret, str) or len(username) > 150 or len(secret) > 1024:
        raise Problem("invalid_login", 400)
    peer = peer_bucket(request.META.get("REMOTE_ADDR"))
    name = username.casefold()
    # Forwarded headers are ignored; the direct peer is the only address.
    keys = {"pair": _bucket("pair", name, peer), "user": _bucket("user", name), "peer": _bucket("peer", peer)}
    now = timezone.now()
    with transaction.atomic():
        LoginThrottle.objects.filter(until__lte=now).delete()
        wait = _wait(keys, now)
    if wait:
        raise Problem("login_throttled", 429, retry_after=wait)
    if not HASHING.acquire(timeout=HASH_WAIT):
        raise Problem("login_throttled", 429, retry_after=1)
    try:
        # Recheck after the queue: failures recorded meanwhile apply here.
        wait = _wait(keys, timezone.now())
        if wait:
            raise Problem("login_throttled", 429, retry_after=wait)
        user = authenticate(request, username=username, password=secret)
        account = None
        if user is None:
            account = (User.objects.filter(username=username).values_list("pk", flat=True).first()
                       or User.objects.filter(username__iexact=username).order_by("pk").values_list("pk", flat=True).first())
            _failed(keys, timezone.now(), account is not None)
    finally:
        HASHING.release()
    if user is None:
        # The account tried, by ID, when it exists; never the attempted name,
        # which may be a mistyped password.
        audit(None, "login", account or "", outcome="denied", request=request)
        raise Problem("invalid_login", 401)
    if create_session:
        # Password verification runs outside the write transaction. The account
        # must still be as it was verified before a session is minted.
        with transaction.atomic():
            if not User.objects.filter(pk=user.pk, is_active=True, auth_revision=user.auth_revision).exists():
                raise Problem("authorization_changed", 401)
            login(request, user)
            request.session["identity_revision"] = user.auth_revision
    # Success never counts. It ends only this pair's lock; account-wide and
    # peer-wide limits decay on their own so a valid login cannot reset them.
    LoginThrottle.objects.filter(key=keys["pair"]).delete()
    audit(user, "login", request=request, kind="password")
    return user
