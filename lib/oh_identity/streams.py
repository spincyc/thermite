"""Client event streams: admission, the snapshot-first view stream and
bounded authorization revalidation. hub.py holds the one upstream."""

import asyncio
import os
import threading
import time
import weakref

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.sessions.models import Session
from django.db import close_old_connections, connection
from django.http import StreamingHttpResponse
from django.utils import timezone

from .addresses import peer_bucket
from .auth import auth_revocation_version, not_allowed, principal, problem_response, require_admin
from .guest import listener as guest_listener
from .hub import hub_for, notify
from .models import PersonalToken, User
from .runtime import get_adapter
from .services import Problem
from .topics import VIEWS, WITHOUT_TEXT, views as view_topics

#: Seconds a client stream may stay quiet before the gateway sends a
#: heartbeat. It is a data frame, {"type":"heartbeat"}, not an SSE comment:
#: an EventSource hides comments, and the clients' watchdogs
#: (web/remote/access.js STREAM_HEARTBEAT_MS) reopen a stream that shows no
#: frame for three heartbeats.
HEARTBEAT = 5
HEARTBEAT_FRAME = b'data: {"type":"heartbeat"}\n\n'
# Minimum seconds between SQLite rechecks on cross-process DB changes.
# In-process revocations bump auth_revocation_version() and revalidate immediately.
REVALIDATE = 1.0
# Calm fallback interval (seconds) to re-verify against SQLite even when neither
# the in-process revocation counter nor the SQLite file stamp changed (e.g. for
# natural token/session expiry).
REVALIDATE_DB = 30.0
clock = time.monotonic
# Streams are unauthenticated for Guests. A page holds one, a terminal remote
# one more while it pairs, and a stream lingers up to one heartbeat after its
# client goes; so a browser with a few visible pages and a terminal fits. A
# stream costs a queue in the gateway, not an upstream connection, but holds
# one of the gateway's 100 in-flight requests (oh_access/service.py
# MAX_REQUESTS); the total leaves over half of them for ordinary requests.
# Over plain HTTP (the Guest listener) a browser allows six connections per
# origin across its tabs, so one stream per page leaves room for requests.
# The cap counts a peer's streams on any HTTP version and is above that six:
# a peer that holds six over HTTP/1.1 is admitted, and the critical alert
# ThermiteRemoteStarved says so (oh_metrics/alerts.py HTTP1_CONNECTIONS). A
# cap below it would refuse the sixth stream and the alert could never fire:
# oh_identity/tests/test_stream_limits.py holds the two together.
PEER_STREAMS = 8
TOTAL_STREAMS = 48
ERROR = b'data: {"type":"unavailable","error":"runtime_unavailable"}\n\n'


class Slots:
    """Concurrent stream admission per peer bucket and in total."""

    def __init__(self, per_peer=PEER_STREAMS, total=TOTAL_STREAMS):
        self.per_peer, self.total = per_peer, total
        self._guard = threading.Lock()
        self._peers = {}

    def acquire(self, peer):
        with self._guard:
            if sum(self._peers.values()) >= self.total:
                return None, "total"
            if self._peers.get(peer, 0) >= self.per_peer:
                return None, "peer"
            self._peers[peer] = self._peers.get(peer, 0) + 1
        released = False

        def release():
            nonlocal released
            with self._guard:
                if released:
                    return
                released = True
                self._peers[peer] -= 1
                if not self._peers[peer]:
                    del self._peers[peer]
        return release, None

    def count(self):
        with self._guard:
            return sum(self._peers.values())

    def counts(self, peer):
        """(this peer's streams, all streams), for the stream trail."""
        with self._guard:
            return self._peers.get(peer, 0), sum(self._peers.values())


slots = Slots()


class EventStream(StreamingHttpResponse):
    """Releases its admission slot however the response ends."""

    def __init__(self, content, release, **options):
        super().__init__(content, **options)
        self._release = release

    def close(self):
        try:
            super().close()
        finally:
            self._release()


def valid(snapshot):
    from .security import get_state, guests_see_text
    state = get_state()
    if snapshot.get("guest"):
        # A Guest's view was chosen for whether it sees free text; when an
        # Admin changes that, the stream ends and reopens under the new rule.
        return snapshot.get("guest_text", True) == guests_see_text(state)
    if not User.objects.filter(pk=snapshot["user"], is_active=True, auth_revision=snapshot["revision"]).exists():
        return False
    if snapshot.get("token"):
        return PersonalToken.objects.filter(pk=snapshot["token"], revoked=False, expires_at__gt=timezone.now(), auth_revision=snapshot["revision"]).exists()
    return Session.objects.filter(session_key=snapshot.get("session"), expire_date__gt=timezone.now()).exists()


def _db_stamp():
    """Lock-free SQLite change stamp from the WAL index (-shm) and DB/WAL file
    metadata. Changes on any committed write (including CLI/worker processes
    and direct ORM updates) without opening a SQLite connection."""
    name = settings.DATABASES.get("default", {}).get("NAME")
    if not name or str(name) == ":memory:":
        return None
    base = str(name)
    parts: list[object] = []
    try:
        with open(base + "-shm", "rb") as handle:
            parts.append(handle.read(48))
    except OSError:
        parts.append(None)
    for path in (base, base + "-wal"):
        try:
            info = os.stat(path)
            parts.append((info.st_ino, info.st_mtime_ns, info.st_size))
        except OSError:
            parts.append(None)
    return tuple(parts)


_VALID_GUARD = threading.Lock()
# Coalesce identical credential rechecks triggered across concurrent streams by
# unrelated SQLite WAL writes (e.g. policy worker heartbeat) within REVALIDATE.
_VALID_CACHE: dict[tuple, tuple[float, bool]] = {}
_VALID_STAMP: tuple | None = None


def _snapshot_key(snapshot):
    if snapshot.get("guest"):
        return ("guest", bool(snapshot.get("guest_text", True)))
    return ("user", snapshot.get("user"), snapshot.get("revision"), snapshot.get("token"), snapshot.get("session"))


def _check_valid(snapshot, auth_ver=None, db_stamp=None):
    cacheable = REVALIDATE > 0 and db_stamp is not None and auth_ver is not None
    now = clock() if cacheable else 0.0
    key = (_snapshot_key(snapshot), auth_ver, db_stamp) if cacheable else None
    if cacheable:
        global _VALID_STAMP
        with _VALID_GUARD:
            if _VALID_STAMP != (auth_ver, db_stamp):
                _VALID_CACHE.clear()
                _VALID_STAMP = (auth_ver, db_stamp)
            cached = _VALID_CACHE.get(key)
            if cached is not None and now - cached[0] < REVALIDATE:
                return cached[1]
    try:
        outcome = valid(snapshot)
    finally:
        if not connection.in_atomic_block:
            close_old_connections()
    if cacheable:
        with _VALID_GUARD:
            if _VALID_STAMP == (auth_ver, db_stamp):
                if len(_VALID_CACHE) >= 256:
                    _VALID_CACHE.clear()
                _VALID_CACHE[key] = (now, outcome)
    return outcome


def opened(meta):
    """A client stream has started. meta: its view; origin, "guest" for the
    plain-HTTP Guest listener, else "https"; principal, "guest", "session" or
    "token"; the request's HTTP version; and the peer's keyed digest, never
    its address."""
    notify("stream_open", meta)


def closed(meta, seconds, reason):
    """A client stream has ended after `seconds`; reason is "client" (it went
    away or the gateway stopped), "revoked" (its credential ended) or "error"."""
    notify("stream_close", {**meta, "seconds": round(seconds, 3), "reason": reason})


async def stream(adapter, view, snapshot, release=None, meta=None, hub=None):
    """One client stream of a view: the hub's snapshot, then the view's events,
    with a heartbeat frame after each HEARTBEAT seconds without one. Ends when
    the credential is revoked. hub returns the view's hub on the running loop
    (the adapter's EventHub unless given)."""
    meta = meta or {"view": view}
    subscriber = None
    started, reason = clock(), "client"
    try:
        last_auth_ver = auth_revocation_version()
        last_db_stamp = _db_stamp()
        if not await sync_to_async(_check_valid)(snapshot, last_auth_ver, last_db_stamp):
            reason = "revoked"
            return
        subscriber = (hub() if hub else hub_for(adapter)).join(view, meta)
        opened(meta)
        checked = last_db_check = clock()
        while True:
            data = await subscriber.next(HEARTBEAT)
            now = clock()
            auth_ver = auth_revocation_version()
            db_stamp = _db_stamp()
            auth_changed = auth_ver != last_auth_ver
            db_changed = db_stamp is not None and db_stamp != last_db_stamp
            # In-process revocations revalidate immediately on the next frame/heartbeat.
            # Cross-process DB changes revalidate at most every REVALIDATE (or on heartbeat);
            # otherwise re-verify calmly every REVALIDATE_DB seconds without 1 Hz ORM polling.
            periodic = (data is None or now - checked >= REVALIDATE) and (
                REVALIDATE <= 0 or db_changed or now - last_db_check >= REVALIDATE_DB
            )
            if auth_changed or periodic:
                if not await sync_to_async(_check_valid)(snapshot, auth_ver, db_stamp):
                    reason = "revoked"
                    return
                last_auth_ver = auth_revocation_version()
                last_db_stamp = _db_stamp()
                checked = last_db_check = clock()
            yield HEARTBEAT_FRAME if data is None else data
    except asyncio.CancelledError:
        raise
    except Exception:
        # No exception details, credentials, raw body or upstream URL in output.
        reason = "error"
        yield ERROR
    finally:
        if subscriber:
            subscriber.hub.leave(subscriber)
            closed(meta, clock() - started, reason)
        if release:
            release()


def _authorize_events(request, view):
    try:
        user = principal(request)
        if view == "pair":
            # Pairing is an Admin's page, as its device list is (views.pairing_items).
            require_admin(user)
        adapter = get_adapter()
        return user, adapter
    finally:
        if not connection.in_atomic_block:
            close_old_connections()


async def events(request, view):
    if request.method != "GET":
        return not_allowed("GET")
    try:
        if view not in VIEWS or request.GET:
            raise Problem("not_found", 404)
        user, adapter = await sync_to_async(_authorize_events)(request, view)
        return respond(request, user, adapter, view, lambda joined: len(view_topics(adapter.contract)[joined]))
    except Problem as exc:
        return problem_response(exc)


def respond(request, user, adapter, view, topics, hub=None):
    """The event stream response of one view: admitted per peer and in
    total, with the credential snapshot it is revalidated against and its
    trail. topics(joined) is how many topics the joined view (the view, or
    its WITHOUT_TEXT variant for a Guest who may not see free text)
    carries; hub, stream()'s."""
    token = getattr(request, "identity_token", None)
    from .security import guests_see_text
    snapshot = {"user": user.pk, "revision": user.auth_revision, "token": str(token.pk) if token else None,
                "session": request.session.session_key if not token else None,
                "guest": getattr(user, "is_guest", False)}
    if snapshot["guest"]:
        snapshot["guest_text"] = guests_see_text(request.identity_state)
    joined = view if snapshot.get("guest_text", True) else view + WITHOUT_TEXT
    scope = getattr(request, "scope", None)
    # Lifecycle fields for observers (metrics); the journal lines are
    # trail.stream_opened's. A Guest-listener request carries no
    # credential: its principal is a Guest.
    meta = {"view": view, "origin": "guest" if guest_listener(request) else "https",
            "principal": "guest" if snapshot["guest"] else "token" if token else "session",
            "http_version": scope.get("http_version") if isinstance(scope, dict) else None,
            "peer": user._identity_context.get("peer")}
    bucket = peer_bucket(request.META.get("REMOTE_ADDR"))
    release, refused = slots.acquire(bucket)
    if release is None:
        notify("stream_refused", {**meta, "limit": refused})
        raise Problem("too_many_streams", 429, retry_after=HEARTBEAT)
    # One journal line when the stream opens and one when it ends, with
    # its duration, the number of topics its view carries and the peer's
    # and gateway's stream counts. The wrapped release runs once however
    # the response ends.
    from .trail import stream_opened
    release = stream_opened(release, request, user, topics=topics(joined), counts=lambda: slots.counts(bucket))
    content = stream(adapter, joined, snapshot, release, meta, hub)
    # A generator that never starts never runs its finally block.
    weakref.finalize(content, release)
    response = EventStream(content, release, content_type="text/event-stream")
    response["Cache-Control"] = "no-store"
    response["X-Accel-Buffering"] = "no"
    return response
