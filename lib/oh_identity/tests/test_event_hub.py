"""The gateway's one upstream subscription, its cache and the client streams
it serves. A fake upstream feeds native events; no socket or JVM is used."""

import asyncio
import json
import threading
from unittest.mock import patch

from asgiref.sync import async_to_sync, sync_to_async
from django.test import Client, TransactionTestCase, override_settings

from oh_identity import hub as hubs
from oh_identity import streams, topics
from oh_identity.models import PersonalToken, SecurityState
from oh_identity.runtime import RuntimeAdapter, RuntimeContract, install_adapter
from oh_identity.services import bootstrap, issue_token
from oh_identity.tests.test_core import PASSPHRASE

WILDCARDS = ["openhab/items/*/stateupdated", "openhab/items/*/statechanged", "openhab/items/*/command"]
#: A pairing code the runtime holds, which no client frame may carry.
CODE = "1234"
#: A quiet stream's heartbeat: a data frame, which an EventSource delivers
#: (a comment it would hide), so a client can tell a quiet stream from a dead one.
HEARTBEAT = {"type": "heartbeat"}


#: The build of the pages a gateway serves (oh_features.remote.build_id).
BUILD = "0123456789abcdef"


def contract(**more):
    return RuntimeContract({
        "den": {"source_item": "loc_den_source", "sources": ["player"]},
        "desk": {"source_item": "loc_desk_source", "sources": ["player"]}},
        states={"loc_den_source": {"kind": "enum", "values": ["player", "off"]},
                "amp_volume": {"kind": "number", "max": 98, "commands": True},
                "amp_problem": {"kind": "enum", "values": ["unreachable", "refused"]},
                "matrix_label": {"kind": "text", "max_length": 192, "pattern": "[^\\x00-\\x1f\\x7f-\\x9f]{1,192}",
                                 "free_text": True},
                "tv_pairing": {"kind": "enum", "commands": True},
                "tv_pairing_status": {"kind": "pairing_status"},
                "tv_pairing_result": {"kind": "pairing_result"},
                "amp_token": {"kind": "enum", "values": ["x"]}},
        views={"remote": {"stateupdated": ["loc_den_source", "loc_desk_source"],
                          "statechanged": ["loc_den_source", "amp_volume", "amp_problem", "matrix_label",
                                           "tv_pairing_status", "tv_pairing", "amp_token", "unknown_item"],
                          "command": ["amp_volume", "loc_den_source", "tv_pairing", "tv_pairing_status"]},
               "home": {"statechanged": ["loc_den_source", "loc_desk_source"]},
               "pair": {"stateupdated": ["tv_pairing_status", "tv_pairing_result"]}}, **more)


def event(item, value, verb="stateupdated", old=None, **extra):
    payload = {"type": "String", "value": value, **extra}
    if old is not None:
        payload["oldValue"] = old
    return {"topic": f"openhab/items/{item}/{verb}", "type": topics.TYPES[verb], "payload": json.dumps(payload)}


def decode(data):
    return json.loads(data.decode()[len("data: "):]) if data.startswith(b"data: ") else data


class Connection:
    def __init__(self, filters):
        self.filters, self.queue, self.closed = list(filters), asyncio.Queue(), False


class Upstream:
    """A native runtime whose subscribe() is one upstream connection fed by
    the test, and whose states() is the one bulk read of every Item."""

    def __init__(self, values=None):
        self.values = dict(values or {"loc_den_source": "player", "loc_desk_source": "off", "amp_volume": "40",
                                      "amp_problem": "UNDEF", "matrix_label": "Example title", "amp_token": "x",
                                      "tv_pairing": CODE, "tv_pairing_status": "paired",
                                      "tv_pairing_result": json.dumps({"state": "paired", "pin": CODE})})
        self.connections, self.reads, self.commands = [], [], []
        self.hold = None  # A threading.Event a read waits for.

    def command(self, item, value):
        self.commands.append((item, value))

    def read(self, item):
        return self.values[item]

    def states(self, names):
        self.reads.append(sorted(names))
        values = dict(self.values)
        if self.hold:
            self.hold.wait(2)
        return {name: values[name] for name in names if name in values}

    async def subscribe(self, filters, *, project, opened=None):
        connection = Connection(filters)
        self.connections.append(connection)
        try:
            if opened:
                opened()
            while True:
                value = await connection.queue.get()
                if isinstance(value, BaseException):
                    raise value
                projected = project(value)
                if projected is not None:
                    yield projected
        finally:
            connection.closed = True

    def send(self, value, connection=-1):
        self.connections[connection].queue.put_nowait(value)


async def frame(frames, timeout=1):
    return decode(await asyncio.wait_for(anext(frames), timeout))


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


@override_settings(ALLOWED_HOSTS=["testserver"])
class EventHub(TransactionTestCase):
    def setUp(self):
        SecurityState.objects.update_or_create(pk=1)
        self.guest = {"guest": True}

    def check(self, body, **more):
        async def run():
            upstream = Upstream()
            adapter = RuntimeAdapter(contract(**more), upstream)
            await body(upstream, adapter)
        async_to_sync(run)()

    def test_views_keep_only_public_topics_and_one_state_verb_per_item(self):
        views = topics.views(contract())
        self.assertEqual(views["remote"], {
            "openhab/items/loc_den_source/stateupdated", "openhab/items/loc_desk_source/stateupdated",
            "openhab/items/amp_volume/statechanged", "openhab/items/amp_problem/statechanged",
            "openhab/items/matrix_label/statechanged", "openhab/items/tv_pairing_status/statechanged",
            "openhab/items/amp_volume/command"})
        self.assertEqual(views["home"], {"openhab/items/loc_den_source/statechanged", "openhab/items/loc_desk_source/statechanged"})
        self.assertEqual(views["pair"], {"openhab/items/tv_pairing_status/stateupdated", "openhab/items/tv_pairing_result/stateupdated"})
        self.assertFalse(any("token" in topic or "/tv_pairing/" in topic for view in views.values() for topic in view))
        # A contract compiled without views still has all three.
        derived = topics.views(RuntimeContract({"den": {"source_item": "loc_den_source", "sources": ["player"]}},
                                               states={"tv_pairing_status": {"kind": "pairing_status"}}))
        self.assertEqual(derived["home"], {"openhab/items/loc_den_source/statechanged"})
        self.assertIn("openhab/items/loc_den_source/stateupdated", derived["remote"])
        self.assertEqual(derived["pair"], {"openhab/items/tv_pairing_status/stateupdated"})
        self.assertEqual(hubs.upstream_filters(frozenset().union(*views.values())), WILDCARDS)

    def test_one_upstream_serves_every_stream_and_each_view_its_topics(self):
        async def body(upstream, adapter):
            opened = {view: [streams.stream(adapter, view, self.guest) for _ in range(count)]
                      for view, count in (("remote", 3), ("home", 2), ("pair", 1))}
            first = {view: [await frame(each) for each in frames] for view, frames in opened.items()}
            self.assertEqual(len(upstream.connections), 1)
            self.assertEqual(upstream.connections[0].filters, WILDCARDS)
            self.assertEqual(len(upstream.reads), 1)
            # Snapshot first: the view's Items, projected.
            remote = first["remote"][0]
            self.assertEqual((remote["type"], remote["view"]), ("snapshot", "remote"))
            self.assertEqual(remote["states"]["loc_den_source"], "player")
            self.assertEqual(remote["states"]["amp_volume"], "40")
            self.assertEqual(remote["states"]["matrix_label"], "Example title")
            self.assertEqual(set(remote["states"]), {"loc_den_source", "loc_desk_source", "amp_volume", "amp_problem",
                                                     "matrix_label", "tv_pairing_status"})
            self.assertEqual(first["home"][0]["states"], {"loc_den_source": "player", "loc_desk_source": "off"})
            self.assertEqual(first["pair"][0]["states"]["tv_pairing_result"], json.dumps({"state": "paired"}, separators=(",", ":")))
            self.assertTrue(all(each == first[view][0] for view in first for each in first[view]))
            hub = hubs.hub_for(adapter)
            self.assertEqual(hub.status()["streams"], {"remote": 3, "home": 2, "pair": 1})

            upstream.send(event("loc_den_source", "off"))
            upstream.send(event("loc_den_source", "off", "statechanged", old="player"))
            upstream.send(event("tv_pairing_status", "code_shown"))
            upstream.send(event("tv_pairing_status", "code_shown", "statechanged", old="paired"))
            for each in opened["remote"]:
                self.assertEqual([(await frame(each))["topic"] for _ in range(2)],
                                 ["openhab/items/loc_den_source/stateupdated", "openhab/items/tv_pairing_status/statechanged"])
            for each in opened["home"]:
                self.assertEqual((await frame(each))["topic"], "openhab/items/loc_den_source/statechanged")
            self.assertEqual((await frame(opened["pair"][0]))["topic"], "openhab/items/tv_pairing_status/stateupdated")
            with patch("oh_identity.streams.HEARTBEAT", .02):
                for frames in opened.values():
                    for each in frames:
                        self.assertEqual(await frame(each), HEARTBEAT)
                        await each.aclose()
            self.assertEqual(hub.status()["streams"], {"remote": 0, "home": 0, "pair": 0})
            self.assertEqual(len(upstream.connections), 1)
        self.check(body)

    def test_every_snapshot_names_the_build_of_the_pages_the_gateway_serves(self):
        """A page compares it with its own and reloads when they differ
        (web/remote/access.js), so each view's snapshot carries it, a
        resync's as well; a contract without one says nothing."""
        async def body(upstream, adapter):
            for view in ("remote", "remote" + topics.WITHOUT_TEXT, "home", "pair"):
                frames = streams.stream(adapter, view, self.guest)
                self.assertEqual((await frame(frames))["build"], BUILD, view)
                await frames.aclose()
            hub = hubs.hub_for(adapter)
            upstream.send(event("amp_volume", "41", "statechanged", old="40"))
            await settle()
            self.assertEqual(decode(hub.snapshot("remote"))["build"], BUILD)
        self.check(body, build=BUILD)

        async def without(upstream, adapter):
            frames = streams.stream(adapter, "remote", self.guest)
            self.assertNotIn("build", await frame(frames))
            await frames.aclose()
        self.check(without)
        for wrong in ("", "0123", "0123456789ABCDEF", "0123456789abcdef0", 1):
            with self.assertRaises(ValueError, msg=wrong):
                contract(build=wrong)

    def test_a_guest_sees_free_text_unless_an_admin_turned_it_off(self):
        """Free text (a title) reaches every view that names it; the view's
        WITHOUT_TEXT variant, a Guest's once an Admin turned that off, has
        neither its value in the snapshot nor its events."""
        async def body(upstream, adapter):
            seen = streams.stream(adapter, "remote", self.guest)
            unseen = streams.stream(adapter, "remote" + topics.WITHOUT_TEXT, self.guest)
            self.assertEqual((await frame(seen))["states"]["matrix_label"], "Example title")
            snapshot = await frame(unseen)
            self.assertEqual(snapshot["view"], "remote")
            self.assertNotIn("matrix_label", snapshot["states"])
            self.assertIn("amp_volume", snapshot["states"])
            upstream.send(event("matrix_label", "Other title", "statechanged", old="Example title"))
            upstream.send(event("amp_volume", "41", "statechanged", old="40"))
            self.assertEqual(json.loads((await frame(seen))["payload"]),
                             {"type": "String", "value": "Other title", "oldValue": "Example title"})
            self.assertEqual((await frame(unseen))["topic"], "openhab/items/amp_volume/statechanged")
            await seen.aclose()
            await unseen.aclose()
        self.check(body)

    def test_a_guest_stream_ends_when_an_admin_changes_what_guests_see(self):
        snapshot = {**self.guest, "guest_text": True}
        self.assertTrue(streams.valid(snapshot))
        self.assertTrue(streams.valid(self.guest), "a snapshot from before the setting sees text")
        SecurityState.objects.filter(pk=1).update(guest_text=False)
        self.assertFalse(streams.valid(snapshot))
        self.assertFalse(streams.valid(self.guest))
        self.assertTrue(streams.valid({**snapshot, "guest_text": False}))

    def test_pairing_commands_and_private_items_never_reach_a_client(self):
        async def body(upstream, adapter):
            frames = streams.stream(adapter, "remote", self.guest)
            snapshot = await frame(frames)
            self.assertNotIn("amp_token", snapshot["states"])
            hub = hubs.hub_for(adapter)
            sentinel = "synthetic-private-sentinel"
            for private in (event("tv_pairing", "4321", "command"), event("tv_pairing", "4321", "statechanged", old="1"),
                            event("amp_token", "x", "statechanged", old=sentinel), event("unlisted_secret", sentinel),
                            {"topic": "openhab/items/amp_volume/command", "type": "ItemStateEvent", "payload": "{}"},
                            {"topic": "openhab/items/amp_volume/command", "payload": object()}):
                self.assertIsNone(hub.projection(private))
                upstream.send(private)
            upstream.send(event("amp_volume", "47", "command", cookie=sentinel))
            upstream.send(event("amp_volume", "470", "statechanged", old="40"))
            command = await frame(frames)
            self.assertEqual(command["topic"], "openhab/items/amp_volume/command")
            self.assertEqual(json.loads(command["payload"]), {"type": "String", "value": "47"})
            self.assertEqual(json.loads((await frame(frames))["payload"]), {"type": "String", "value": "UNDEF", "oldValue": "40"})
            self.assertNotIn("tv_pairing", hub.values)
            self.assertNotIn("amp_token", hub.values)
            await frames.aclose()
        self.check(body)

    @patch("oh_identity.streams.REVALIDATE", 0)
    def test_revalidation_still_ends_a_revoked_stream(self):
        admin = bootstrap("owner", PASSPHRASE)
        token, _ = issue_token(admin, "stream")
        snapshot = {"user": admin.pk, "revision": admin.auth_revision, "token": str(token.pk)}

        async def body(upstream, adapter):
            frames = streams.stream(adapter, "remote", snapshot)
            self.assertEqual((await frame(frames))["type"], "snapshot")
            upstream.send(event("loc_den_source", "off"))
            self.assertEqual(json.loads((await frame(frames))["payload"])["value"], "off")
            await sync_to_async(PersonalToken.objects.filter(pk=token.pk).update)(revoked=True)
            upstream.send(event("loc_den_source", "player"))
            with self.assertRaises(StopAsyncIteration):
                await frame(frames)
            self.assertEqual(hubs.hub_for(adapter).status()["streams"]["remote"], 0)
            # A quiet stream is fenced at its next heartbeat.
            await sync_to_async(PersonalToken.objects.filter(pk=token.pk).update)(revoked=False)
            frames = streams.stream(adapter, "remote", snapshot)
            await frame(frames)
            await sync_to_async(PersonalToken.objects.filter(pk=token.pk).update)(revoked=True)
            with patch("oh_identity.streams.HEARTBEAT", .02), self.assertRaises(StopAsyncIteration):
                await frame(frames)
        self.check(body)

    def test_a_client_that_stops_reading_is_resynced_within_a_bounded_queue(self):
        async def body(upstream, adapter):
            with patch("oh_identity.hub.QUEUE", 4):
                frames = streams.stream(adapter, "remote", self.guest)
                await frame(frames)
                hub = hubs.hub_for(adapter)
                subscriber = next(iter(hub.subscribers["remote"]))
                most = 0
                for index in range(50):
                    upstream.send(event("amp_volume", str(index), "statechanged", old=str(index - 1)))
                    await settle()
                    most = max(most, len(subscriber.frames))
                self.assertLessEqual(most, 4)
                self.assertGreater(hub.counters["overflows"], 0)
                received = [await frame(frames) for _ in range(len(subscriber.frames))]
                snapshots = [each for each in received if each.get("type") == "snapshot"]
                self.assertEqual(len(snapshots), 1)
                values = [snapshots[0]["states"]["amp_volume"]] + [json.loads(each["payload"])["value"]
                                                                    for each in received[received.index(snapshots[0]) + 1:]]
                self.assertEqual(values[-1], "49")
                await frames.aclose()
        self.check(body)

    def test_upstream_reconnects_and_resyncs_with_newer_events_winning(self):
        async def body(upstream, adapter):
            with patch("oh_identity.hub.BACKOFF", (0,)):
                frames = streams.stream(adapter, "remote", self.guest)
                self.assertEqual((await frame(frames))["states"]["loc_den_source"], "player")
                hub = hubs.hub_for(adapter)
                upstream.values.update(loc_den_source="off", amp_volume="30")
                upstream.hold = threading.Event()
                upstream.send(ConnectionError("synthetic upstream loss"))
                self.assertEqual(await frame(frames), {"type": "unavailable"})
                self.assertEqual(hub.status()["upstream"], "connecting")
                for _ in range(100):
                    if len(upstream.connections) == 2 and len(upstream.reads) == 2:
                        break
                    await asyncio.sleep(.01)
                self.assertTrue(upstream.connections[0].closed)
                # The read began before this event; the event is newer.
                upstream.send(event("amp_volume", "35", "statechanged", old="30"))
                await settle()
                upstream.hold.set()
                snapshot = await frame(frames)
                self.assertEqual(snapshot["type"], "snapshot")
                self.assertEqual((snapshot["states"]["loc_den_source"], snapshot["states"]["amp_volume"]), ("off", "35"))
                self.assertEqual((hub.counters["upstream_connects"], hub.counters["upstream_failures"], hub.counters["resyncs"]), (2, 1, 2))
                upstream.send(event("loc_den_source", "player"))
                self.assertEqual(json.loads((await frame(frames))["payload"])["value"], "player")
                await frames.aclose()
        self.check(body)

    def test_upstream_closes_after_the_last_stream_lingers_and_observers_see_lifecycle(self):
        seen = []

        async def body(upstream, adapter):
            with patch("oh_identity.hub.LINGER", .05), patch.object(hubs, "observers", [lambda kind, fields: seen.append((kind, fields))]):
                meta = {"view": "home", "origin": "https", "principal": "guest", "http_version": "2", "peer": "digest"}
                frames = streams.stream(adapter, "home", self.guest, meta=meta)
                await frame(frames)
                hub = hubs.hub_for(adapter)
                self.assertEqual(hub.status()["upstream"], "serving")
                await frames.aclose()
                for _ in range(100):
                    if hub.status()["upstream"] == "closed" and not hub._closing:
                        break
                    await asyncio.sleep(.01)
                self.assertTrue(upstream.connections[0].closed)
                self.assertEqual(hub.status()["upstream"], "closed")
                frames = streams.stream(adapter, "home", self.guest)
                self.assertEqual((await frame(frames))["type"], "snapshot")
                self.assertEqual((len(upstream.connections), len(upstream.reads)), (2, 2))
                await frames.aclose()
        self.check(body)
        kinds = [kind for kind, _ in seen]
        self.assertEqual(kinds[:4], ["stream_open", "upstream_open", "resync", "stream_close"])
        self.assertEqual(seen[0][1], {"view": "home", "origin": "https", "principal": "guest", "http_version": "2", "peer": "digest"})
        self.assertEqual(seen[3][1]["reason"], "client")
        self.assertNotIn("player", json.dumps(seen))

    def test_join_during_idle_close_cleanup_starts_a_fresh_upstream(self):
        async def run():
            close_entered = asyncio.Event()
            release_close = asyncio.Event()

            class SlowCloseUpstream(Upstream):
                async def subscribe(self, filters, *, project, opened=None):
                    connection = Connection(filters)
                    first = not self.connections
                    self.connections.append(connection)
                    try:
                        if opened:
                            opened()
                        while True:
                            value = await connection.queue.get()
                            if isinstance(value, BaseException):
                                raise value
                            projected = project(value)
                            if projected is not None:
                                yield projected
                    finally:
                        if first:
                            close_entered.set()
                            await release_close.wait()
                        connection.closed = True

            upstream = SlowCloseUpstream()
            adapter = RuntimeAdapter(contract(), upstream)
            hub = hubs.EventHub(adapter, linger=0.01)
            s1 = hub.join("remote")
            snap1 = decode(await asyncio.wait_for(s1.next(2), 2))
            self.assertEqual((snap1["type"], snap1["states"]["loc_den_source"]), ("snapshot", "player"))
            first_task = hub.task
            hub.leave(s1)
            await asyncio.wait_for(close_entered.wait(), 2)
            self.assertFalse(first_task.done())
            self.assertIsNone(hub.task)
            self.assertIn(first_task, hub._closing)
            # Idle teardown with no subscribers reports closed so it never fires ThermiteGatewayFeedDown.
            self.assertEqual(hub.status()["upstream"], "closed")

            # A new subscriber joins while the cancelled task is still unwinding cleanup.
            upstream.values["loc_den_source"] = "off"
            s2 = hub.join("remote")
            second_task = hub.task
            self.assertIsNotNone(second_task)
            self.assertIsNot(second_task, first_task)
            self.assertEqual(hub.status()["upstream"], "connecting")
            snap2 = decode(await asyncio.wait_for(s2.next(2), 2))
            self.assertEqual((snap2["type"], snap2["states"]["loc_den_source"]), ("snapshot", "off"))

            # Finish unwinding the retiring task: it must not clobber the active task or subscriber.
            release_close.set()
            await asyncio.wait_for(asyncio.gather(first_task, return_exceptions=True), 2)
            self.assertTrue(upstream.connections[0].closed)
            self.assertIs(hub.task, second_task)
            self.assertTrue(hub.ready)
            self.assertEqual(hub.values["loc_den_source"], "off")
            self.assertEqual(list(s2.frames), [])
            upstream.send(event("loc_den_source", "player"), connection=1)
            updated = decode(await asyncio.wait_for(s2.next(2), 2))
            self.assertEqual(json.loads(updated["payload"])["value"], "player")

            hub.leave(s2)
            for _ in range(100):
                if hub.status()["upstream"] == "closed" and not hub._closing:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(upstream.connections[1].closed)
            self.assertEqual(hub.status()["upstream"], "closed")
        async_to_sync(run)()

    def test_music_hub_join_during_idle_close_cleanup_starts_a_fresh_upstream(self):
        from oh_identity import music_hub

        class FakeMusic:
            state = "/fictional/music"
            spec = {"port": 13627, "speakers": {"den": {}}, "libraries": []}

            def match(self, player):
                return "den" if player.get("player_id") == "p1" else None

            def ids(self, players):
                return {ident: player["player_id"] for ident, player in players.items()}

            def speaker(self, ident, players, ids, queues, see_text):
                return {"id": ident, "volume": players[ident]["volume_level"]}

            def overview(self, players, queues, sources, see_text=True):
                ids = self.ids(players)
                return {"available": True, "speakers": [self.speaker("den", players, ids, queues, see_text)]}

        async def scenario(close_error):
            close_entered = asyncio.Event()
            release_close = asyncio.Event()
            sockets = []

            class FakeSocket:
                def __init__(self, volume, slow_close):
                    self.volume, self.slow_close = volume, slow_close
                    self.queue = asyncio.Queue()
                    self.next_id, self.closed = 0, False

                async def command(self, name):
                    self.next_id += 1
                    mid = str(self.next_id)
                    result = [{"player_id": "p1", "volume_level": self.volume}] if name == "players/all" else []
                    self.queue.put_nowait({"message_id": mid, "result": result})
                    return mid

                async def receive(self):
                    return await self.queue.get()

                async def close(self):
                    if self.slow_close:
                        close_entered.set()
                        await release_close.wait()
                    self.closed = True
                    if self.slow_close and close_error is not None:
                        raise close_error

            async def open_socket(port, token, **options):
                sock = FakeSocket(40 if not sockets else 55, slow_close=not sockets)
                sockets.append(sock)
                return sock

            with patch.object(music_hub.provision, "read_claim", return_value={"token": "<token>"}), \
                    patch.object(music_hub.provision, "problem", return_value=None), \
                    patch.object(music_hub.Socket, "open", side_effect=open_socket):
                hub = music_hub.MusicHub(FakeMusic(), linger=0.01, backoff=(0.01,))
                s1 = hub.join(music_hub.VIEW)
                snap1 = decode(await asyncio.wait_for(s1.next(2), 2))
                self.assertEqual((snap1["type"], snap1["music"]["speakers"][0]["volume"]), ("snapshot", 40))
                first_task = hub.task
                hub.leave(s1)
                await asyncio.wait_for(close_entered.wait(), 2)
                self.assertFalse(first_task.done())
                self.assertIsNone(hub.task)
                self.assertIn(first_task, hub._closing)
                self.assertEqual(hub.status()["upstream"], "closed")

                s2 = hub.join(music_hub.VIEW)
                second_task = hub.task
                self.assertIsNotNone(second_task)
                self.assertIsNot(second_task, first_task)
                self.assertEqual(hub.status()["upstream"], "connecting")
                snap2 = decode(await asyncio.wait_for(s2.next(2), 2))
                self.assertEqual((snap2["type"], snap2["music"]["speakers"][0]["volume"]), ("snapshot", 55))

                release_close.set()
                await asyncio.wait_for(asyncio.gather(first_task, return_exceptions=True), 2)
                self.assertTrue(sockets[0].closed)
                self.assertIs(hub.task, second_task)
                self.assertTrue(hub.ready)
                self.assertFalse(hub.down)
                self.assertEqual(hub.counters["upstream_failures"], 0)
                self.assertEqual(list(s2.frames), [])
                sockets[1].queue.put_nowait({
                    "event": "player_updated",
                    "object_id": "p1",
                    "data": {"player_id": "p1", "volume_level": 62},
                })
                changed = decode(await asyncio.wait_for(s2.next(2), 2))
                self.assertEqual((changed["type"], changed["speaker"]["volume"]), ("speaker", 62))

                hub.leave(s2)
                for _ in range(100):
                    if hub.status()["upstream"] == "closed" and not hub._closing:
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(sockets[1].closed)
                self.assertEqual(hub.status()["upstream"], "closed")

        for error in (None, OSError("synthetic close failure")):
            with self.subTest(close_error=type(error).__name__ if error else None):
                async_to_sync(scenario)(error)


@override_settings(ALLOWED_HOSTS=["testserver"])
class EventEndpoints(TransactionTestCase):
    def setUp(self):
        SecurityState.objects.update_or_create(pk=1)
        install_adapter(RuntimeAdapter(contract(), Upstream()))
        self.admin = bootstrap("owner", PASSPHRASE)
        _, self.token = issue_token(self.admin, "stream")

    def get(self, path, **extra):
        response = Client(REMOTE_ADDR="192.0.2.20").get(path, secure=True, **extra)
        self.addCleanup(response.close)
        return response

    def test_one_endpoint_per_view_and_pairing_needs_an_admin(self):
        for view in ("remote", "home"):
            response = self.get("/api/v1/events/" + view)
            self.assertEqual((response.status_code, response["Content-Type"], response["Cache-Control"]),
                             (200, "text/event-stream", "no-store"))
        self.assertEqual(self.get("/api/v1/events/pair").status_code, 401)
        member = __import__("oh_identity.models", fromlist=["User"]).User.objects.create_user("member", password=PASSPHRASE)
        _, raw = issue_token(member, "member")
        self.assertEqual(self.get("/api/v1/events/pair", HTTP_AUTHORIZATION="Bearer " + raw).status_code, 403)
        self.assertEqual(self.get("/api/v1/events/pair", HTTP_AUTHORIZATION="Bearer " + self.token).status_code, 200)
        for path in ("/api/v1/events/remote?topics=openhab/items/loc_den_source/stateupdated", "/api/v1/events/other",
                     "/rest/events?topics=openhab/items/loc_den_source/stateupdated"):
            self.assertEqual(self.get(path).status_code, 404, path)
        refused = Client().post("/api/v1/events/remote", secure=True)
        self.assertEqual((refused.status_code, refused["Allow"]), (405, "GET"))

    def test_guests_see_free_text_until_an_admin_turns_it_off(self):
        admin = {"HTTP_AUTHORIZATION": "Bearer " + self.token}
        member = __import__("oh_identity.models", fromlist=["User"]).User.objects.create_user("member", password=PASSPHRASE)
        _, raw = issue_token(member, "member")

        def put(value, **extra):
            return Client(REMOTE_ADDR="192.0.2.20").put("/api/v1/security/guests", json.dumps({"guest_text": value}),
                                                        content_type="application/json", secure=True, **extra)

        def joined(**extra):
            views = []

            def fake(adapter, view, snapshot, release=None, meta=None, hub=None):
                views.append(view)
                return (b"" for _ in ())
            with patch("oh_identity.streams.stream", fake):
                self.assertEqual(self.get("/api/v1/events/remote", **extra).status_code, 200)
            return views

        self.assertIs(self.get("/api/v1/security").json()["guest_text"], True)
        self.assertEqual(self.get("/rest/items/matrix_label/state").content, b"Example title")
        self.assertEqual(joined(), ["remote"])
        self.assertEqual(put(False).status_code, 401)
        self.assertEqual(put(False, HTTP_AUTHORIZATION="Bearer " + raw).status_code, 403)
        self.assertEqual(put("no", **admin).json()["error"], "invalid_security")
        self.assertIs(put(False, **admin).json()["guest_text"], False)
        self.assertEqual(self.get("/rest/items/matrix_label/state").status_code, 404)
        self.assertEqual(self.get("/rest/items/amp_volume/state").content, b"40")
        self.assertEqual(self.get("/rest/items/matrix_label/state", **admin).content, b"Example title")
        self.assertEqual(joined(), ["remote" + topics.WITHOUT_TEXT])
        self.assertEqual(joined(**admin), ["remote"])
        from oh_identity.models import Audit
        self.assertEqual(list(Audit.objects.filter(action__startswith="security.guest_text").values_list("action", flat=True)),
                         ["security.guest_text_off"])
        self.assertIs(put(True, **admin).json()["guest_text"], True)
        self.assertEqual(joined(), ["remote"])

    def test_streams_are_admitted_per_peer_and_in_total(self):
        path = "/api/v1/events/remote"
        with patch("oh_identity.streams.slots", streams.Slots(per_peer=2, total=3)) as slots:
            first = [Client(REMOTE_ADDR="192.0.2.20").get(path, secure=True) for _ in range(2)]
            self.assertEqual([response.status_code for response in first], [200, 200])
            refused = Client(REMOTE_ADDR="192.0.2.20").get(path, secure=True)
            self.assertEqual((refused.status_code, refused.json()["error"]), (429, "too_many_streams"))
            self.assertIn("Retry-After", refused)
            other = Client(REMOTE_ADDR="2001:db8::1").get(path, secure=True)
            self.assertEqual(other.status_code, 200)
            self.assertEqual(Client(REMOTE_ADDR="2001:db8:1::1").get(path, secure=True).status_code, 429)
            for response in (*first, other):
                response.close()
            self.assertEqual(slots.count(), 0)
            release, refused_reason = slots.acquire("peer")
            self.assertIsNone(refused_reason)
            release()
            release()
            self.assertEqual(slots.count(), 0)

    def test_events_view_is_async_and_instant_revocation_on_logout_and_user_update(self):
        from oh_identity.services import save_user

        self.assertTrue(asyncio.iscoroutinefunction(streams.events))
        from oh_identity import music_api
        self.assertTrue(asyncio.iscoroutinefunction(music_api.events))
        # Token stream revoked immediately via POST /api/v1/logout without REVALIDATE=0.
        _, raw_token = issue_token(self.admin, "instant-logout")
        token_obj = PersonalToken.objects.get(name="instant-logout")
        snapshot = {"user": self.admin.pk, "revision": self.admin.auth_revision, "token": str(token_obj.pk)}

        async def check_logout_and_user_update():
            upstream = Upstream()
            adapter = RuntimeAdapter(contract(), upstream)
            frames = streams.stream(adapter, "remote", snapshot)
            self.assertEqual((await frame(frames))["type"], "snapshot")
            # Revoke via logout endpoint.
            response = await sync_to_async(Client().post)(
                "/api/v1/logout", secure=True, HTTP_AUTHORIZATION="Bearer " + raw_token,
            )
            self.assertEqual(response.status_code, 200)
            upstream.send(event("loc_den_source", "off"))
            with self.assertRaises(StopAsyncIteration):
                await frame(frames)

            # User update revokes another active token stream immediately.
            token2, _ = await sync_to_async(issue_token)(self.admin, "instant-update")
            snap2 = {"user": self.admin.pk, "revision": self.admin.auth_revision, "token": str(token2.pk)}
            frames2 = streams.stream(adapter, "remote", snap2)
            self.assertEqual((await frame(frames2))["type"], "snapshot")
            await sync_to_async(save_user)(self.admin, {"password": PASSPHRASE + " updated"}, self.admin.pk)
            upstream.send(event("loc_den_source", "player"))
            with self.assertRaises(StopAsyncIteration):
                await frame(frames2)

        async_to_sync(check_logout_and_user_update)()

    def test_cold_start_upstream_failure_notifies_waiting_and_late_subscribers_unavailable(self):
        async def run():
            class FailingThenUp(Upstream):
                def __init__(self):
                    super().__init__()
                    self.fail_first = True

                async def subscribe(self, filters, *, project, opened=None):
                    if self.fail_first:
                        self.fail_first = False
                        raise ConnectionError("openhab starting")
                    async for item in super().subscribe(filters, project=project, opened=opened):
                        yield item

            upstream = FailingThenUp()
            adapter = RuntimeAdapter(contract(), upstream)
            hub = hubs.EventHub(adapter, backoff=(0.05,))
            first = hub.join("remote")
            self.assertEqual(decode(await asyncio.wait_for(first.next(2), 2)), {"type": "unavailable"})
            # A subscriber joining while down hears unavailable immediately too.
            second = hub.join("remote")
            self.assertEqual(decode(await asyncio.wait_for(second.next(2), 2)), {"type": "unavailable"})
            # Once upstream comes up, both receive their snapshot cleanly.
            self.assertEqual(decode(await asyncio.wait_for(first.next(2), 2))["type"], "snapshot")
            self.assertEqual(decode(await asyncio.wait_for(second.next(2), 2))["type"], "snapshot")
            hub.leave(first)
            hub.leave(second)
            hub._close_if_idle()
        async_to_sync(run)()
