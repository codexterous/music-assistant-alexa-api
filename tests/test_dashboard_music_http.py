"""Verify the real queue handoff through both Flask entry points."""

import asyncio
from collections.abc import Mapping
from datetime import datetime, timedelta
from io import BytesIO
from threading import Event
from urllib.parse import urlsplit

import dashboard_music
import dashboard_music_http
from dashboard_music_http import _request_verifier
from flask.testing import FlaskClient
from freezegun import freeze_time
from pytest import MonkeyPatch, mark, raises

GROUP = "music-assistant-group"
AUTH = ("test-user", "test-password")
PUSH_PATH = "/ma/push-url"
SKILL_PATH = "/ma-alexa-skill/dashboard-music"
START = (
    "https://streams.example.test/flow/session/music-assistant-group/item-b/group.mp3"
)
ALIAS = "house-queue-handoff"
ITEMS = [
    {
        "queue_item_id": "item-a",
        "name": "Past track",
        "duration": 15,
    },
    {
        "queue_item_id": "item-b",
        "duration": 31,
        "media_item": {
            "name": "Selected track",
            "version": "Extended Mix",
            "artists": [{"name": "Artist"}],
        },
    },
    {
        "queue_item_id": "item-c",
        "name": "Upcoming track",
        "duration": 42,
        "media_item": {"name": "Upcoming track", "version": "Acoustic"},
        "image": {
            "path": "https://images.example.test/next.png",
            "remotely_accessible": True,
        },
    },
]


def _configure(monkeypatch: MonkeyPatch) -> None:
    """Enable the test group without connecting to Home Assistant or Amazon."""
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.test")
    monkeypatch.setenv("DASHBOARD_MUSIC_PLAYER_ID", GROUP)
    monkeypatch.setenv("DASHBOARD_MUSIC_WEBHOOK_ID", "x" * 48)
    monkeypatch.setenv("DASHBOARD_MUSIC_HANDOFF_ENTITY", ALIAS)
    monkeypatch.setenv("DASHBOARD_MUSIC_HANDOFF_PHRASE", "House queue")
    monkeypatch.setattr(dashboard_music, "_playback", None)
    monkeypatch.setattr(dashboard_music, "_owner", "")
    monkeypatch.setattr(dashboard_music, "_search_deadline", 0)
    monkeypatch.setattr(dashboard_music, "_launch_started_at", 0.0, raising=False)
    monkeypatch.setattr(dashboard_music, "_retired_queue", None)
    monkeypatch.setattr(dashboard_music, "_latest_stop_at", 0.0, raising=False)
    monkeypatch.setattr(dashboard_music, "_skip_request", None)
    monkeypatch.setattr(dashboard_music, "_seek_request", None)
    monkeypatch.setattr(dashboard_music, "_seek_callbacks", {})
    monkeypatch.setattr(dashboard_music, "_prefetch_generation", None)
    monkeypatch.setattr(dashboard_music, "_prefetch_tickets", {})
    monkeypatch.setattr(dashboard_music, "_confirmed_position", None)
    monkeypatch.setattr(dashboard_music, "_signed_cursor", None)


def _push(player_id: str = GROUP, launch: bool = True) -> dict[str, object]:
    """Build a standard MA push for the second item in the current queue."""
    return {
        "playerId": player_id,
        "canSkipSpeech": launch,
        "streamUrl": START,
        "imageUrl": "https://images.example.test/current.png",
    }


def _directive(
    namespace: str, name: str, payload: dict[str, object], user: str = "account-a"
) -> dict[str, object]:
    """Build the native envelope with the requesting Alexa account."""
    return {
        "header": {"namespace": namespace, "name": name},
        "payload": {
            "requestContext": {"user": {"id": user}},
            **payload,
        },
    }


def _search() -> dict[str, object]:
    """Simulate Alexa resolving the catalog launch alias, which contains no tracks."""
    return _directive(
        "Alexa.Media.Search",
        "GetPlayableContent",
        {"selectionCriteria": {"attributes": [{"entityId": "playlist." + ALIAS}]}},
    )


async def _read_queue(queue_id: str) -> list[dict[str, object]]:
    """Return the existing group queue at the external MA API boundary."""
    assert queue_id == GROUP
    return ITEMS


def _start_lookahead(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> tuple[str, dict[str, str]]:
    """Start an MA session and return the signed successor path and item reference."""
    _configure(monkeypatch)

    async def longer_queue(queue_id: str) -> list[dict[str, object]]:
        """Keep another track available after a natural advance."""
        return [
            *await _read_queue(queue_id),
            {"queue_item_id": "item-d", "name": "Following track", "duration": 40},
        ]

    monkeypatch.setattr(dashboard_music, "_queue_items", longer_queue)
    monkeypatch.setattr(_request_verifier, "verify", lambda *args: None)
    monkeypatch.setenv("DASHBOARD_MUSIC_PREFETCH_ORIGIN", "https://skill.example.test")
    references: list[dict[str, str]] = []

    def dispatch() -> None:
        """Start the actual native queue through the signed HTTP handler."""
        search = client.post(SKILL_PATH, json=_search()).json
        content_id = search["payload"]["content"]["id"]
        initiate = _directive(
            "Alexa.Media.Playback", "Initiate", {"contentId": content_id}
        )
        playback = client.post(SKILL_PATH, json=initiate).json["payload"][
            "playbackMethod"
        ]
        references.append(
            {"contentId": content_id, "queueId": playback["id"], "id": "item-b"}
        )

    monkeypatch.setattr(dashboard_music, "_dispatch", dispatch)
    assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 200
    assert client.get("/dashboard-music/audio").status_code == 404
    payload = {"currentItemReference": references[0], "isUserInitiated": False}
    prefetch = _directive("Alexa.Audio.PlayQueue", "GetNextItem", payload)
    item = client.post(SKILL_PATH, json=prefetch).json["payload"]["item"]
    assert item["id"] == "item-c"
    uri = urlsplit(item["stream"]["uri"])
    assert uri.netloc == "skill.example.test"
    assert uri.path == "/dashboard-music/audio"
    return uri.path + "?" + uri.query, references[0]


def test_prefetch_cannot_open_the_next_source_while_the_current_track_is_playing(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    Alexa fetches the next song once. Keep that GET alive without reading
    from MA until the current song has buffered its tail. A subsequent Echo
    report schedules the following song without changing MA's clock. A new
    session must revoke both URLs and end any outstanding wait.
    """
    now = 1_800_000_000.0
    monkeypatch.setattr(dashboard_music, "time", lambda: now)
    audio, reference = _start_lookahead(client, monkeypatch)

    # Advance the clock between chunks to model one long-lived request.
    # The real Echo did not retry after receiving a temporary HTTP error.
    pending = client.get(audio, buffered=False)
    assert pending.status_code == 200
    assert pending.mimetype == "audio/mpeg"
    assert "Location" not in pending.headers
    assert client.head(audio).status_code == 200
    chunks = iter(pending.response)
    header = next(chunks)
    assert header.startswith(b"ID3")
    tag_size = 0
    for octet in header[6:10]:
        assert octet < 128
        tag_size = tag_size * 128 + octet

    opened: list[str] = []

    def open_stream(target: str) -> BytesIO:
        """Record the first upstream read and supply an opaque MP3 payload."""
        opened.append(target)
        return BytesIO(b"audio payload")

    monkeypatch.setattr(dashboard_music_http, "_open_stream", open_stream)
    monkeypatch.setattr(dashboard_music_http, "sleep", lambda seconds: None)
    now += 24
    padding = next(chunks)
    assert not opened

    now += 1
    body = header + padding + b"".join(chunks)
    assert body[10 + tag_size :] == b"audio payload"
    assert len(opened) == 1
    assert opened[0].endswith("/item-c/group.mp3")
    pending.close()

    response = client.get(audio)
    assert response.status_code == 307
    assert response.headers["Cache-Control"] == "private, no-store, no-transform"
    assert "/single/session/" in response.headers["Location"]
    assert response.headers["Location"].endswith("/item-c/group.mp3")

    ref = {**reference, "id": "item-c"}
    prefetch = _directive(
        "Alexa.Audio.PlayQueue",
        "GetNextItem",
        {
            "currentItemReference": ref,
            "isUserInitiated": False,
        },
    )
    item = client.post(SKILL_PATH, json=prefetch).json["payload"]["item"]
    uri = urlsplit(item["stream"]["uri"])
    later_audio = uri.path + "?" + uri.query
    expired = client.get(later_audio, buffered=False)
    assert expired.status_code == 200
    dashboard_music.observe_playback(
        {
            "confirmed": True,
            "state": "playing",
            "title": "Upcoming track (Acoustic)",
            "playlist": "Dashboard Music",
            "position": 36,
            "observed_at": now,
        }
    )
    response = client.get(later_audio)
    assert response.status_code == 307
    assert response.headers["Location"].endswith("/item-d/group.mp3")
    assert dashboard_music.playback_observation() == {"current": False}

    replacement = {**_push(), "streamUrl": START.replace("/session/", "/changed/")}
    assert client.post(PUSH_PATH, auth=AUTH, json=replacement).status_code == 200
    assert client.get(audio).status_code == 404
    assert client.get(later_audio).status_code == 404

    # No read from the previous session may outlive the replacement.
    assert b"audio payload" not in expired.data
    assert len(opened) == 1
    expired.close()


def test_pause_keeps_one_waiter_and_stop_closes_the_upstream_read(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    A pause can outlast the original song duration. Keep the same request
    pending until the confirmed playback clock resumes. Once MA starts
    delivering bytes, Stop must close its socket and discard any unread tail.
    """
    now = 1_800_000_000.0
    monkeypatch.setattr(dashboard_music, "time", lambda: now)
    monkeypatch.setattr(dashboard_music_http, "sleep", lambda seconds: None)
    audio, _ = _start_lookahead(client, monkeypatch)
    source = BytesIO(b"first block" + bytes(32768))

    def open_stream(target: str) -> BytesIO:
        """Stand in for the MA connection only after the resumed clock allows it."""
        assert target.endswith("/item-c/group.mp3")
        assert now > 1_800_000_100.0
        return source

    monkeypatch.setattr(dashboard_music_http, "_open_stream", open_stream)
    response = client.get(audio, buffered=False)
    chunks = iter(response.response)
    assert next(chunks).startswith(b"ID3")

    report = {
        "confirmed": True,
        "title": "Selected track (Extended Mix)",
        "artist": "Artist",
        "playlist": "Dashboard Music",
        "position": 24,
    }
    now += 24
    dashboard_music.observe_playback({**report, "state": "paused", "observed_at": now})
    now += 70
    assert not any(next(chunks))
    assert source.tell() == 0

    now += 10
    dashboard_music.observe_playback({**report, "state": "playing", "observed_at": now})
    now += 1
    assert not any(next(chunks))  # Remainder of the declared tag.
    assert next(chunks).startswith(b"first block")
    assert dashboard_music.stop_playback(now)
    assert list(chunks) == []
    assert source.closed
    response.close()
    assert client.get(audio).status_code == 404


def test_disconnected_waiters_release_capacity_for_the_next_request(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    Repeated early requests must leave worker threads free for Stop and
    other commands. Closing a response before the first audio byte must
    immediately return its slot so the next client can buffer.
    """
    audio, _ = _start_lookahead(client, monkeypatch)
    waiting = [client.get(audio, buffered=False) for _ in range(3)]
    assert all(response.status_code == 200 for response in waiting)
    assert client.get(audio).status_code == 503
    assert client.head(audio).status_code == 200

    for response in waiting:
        response.close()
    with client.get(audio, buffered=False) as retry:
        assert retry.status_code == 200


@mark.parametrize(
    ("position", "advanced", "numeric_title"),
    [
        (0, False, False),
        (15, False, False),
        (15, True, False),
        (183, True, True),
        (175, True, True),
    ],
)
def test_group_seek_replaces_the_current_stream_in_the_active_queue(
    client: FlaskClient,
    monkeypatch: MonkeyPatch,
    position: int,
    advanced: bool,
    numeric_title: bool,
) -> None:
    """
    An authorized HA seek waits for an explicit signed Next. The replacement
    has a distinct Alexa item ID but plays the same MA track in the same queue.
    Alexa retries receive that same replacement, and it can still prefetch
    its ordinary successor by referencing the new ID. If Alexa already
    advanced, its signed reference authorizes seeking the successor. Both
    recorded seeks on "17" must preserve its numeric caption as display
    text and send only the new item's ID and position to MA.
    """
    _configure(monkeypatch)
    duration = 42 if advanced else 31
    expected = (
        "Upcoming track (Acoustic)" if advanced else "Selected track (Extended Mix)"
    )
    if numeric_title:
        duration = 196
        expected = "17"

    async def seek_queue(queue_id: str) -> list[dict[str, object]]:
        """Keep a successor available after Alexa moves past MA's track."""
        items = list(await _read_queue(queue_id))
        if numeric_title:
            items[2] = {
                "queue_item_id": "item-c",
                "name": expected,
                "duration": duration,
            }
        return [
            *items,
            {"queue_item_id": "item-d", "name": "Later track", "duration": 95},
        ]

    monkeypatch.setattr(dashboard_music, "_queue_items", seek_queue)
    monkeypatch.setattr(_request_verifier, "verify", lambda *args: None)
    seek_path = "/dashboard-music/seek"
    token = "seek-report-token" * 3
    auth = {"Authorization": "Bearer " + token}
    monkeypatch.setenv("DASHBOARD_MUSIC_REPORT_TOKEN", token)
    references: list[dict[str, str]] = []
    commands: list[tuple[str, str, int, str | None]] = []
    sought_item = "item-c" if advanced else "item-b"
    next_item = "item-d" if advanced else "item-c"

    def dispatch() -> None:
        """Simulate the single launch Alexa needs before the seek is possible."""
        search = client.post(SKILL_PATH, json=_search()).json
        content_id = search["payload"]["content"]["id"]
        initiate = _directive(
            "Alexa.Media.Playback", "Initiate", {"contentId": content_id}
        )
        playback = client.post(SKILL_PATH, json=initiate).json["payload"][
            "playbackMethod"
        ]
        references.append(
            {"contentId": content_id, "queueId": playback["id"], "id": sought_item}
        )

    async def replace_stream(
        queue: str, item: str, requested_position: int, previous: str | None = None
    ) -> None:
        """Return the stream MA would start at the requested track position."""
        commands.append((queue, item, requested_position, previous))
        source = START.replace("/session/", "/seek-session/").replace(
            "/item-b/", f"/{sought_item}/"
        )
        pushed = {**_push(), "streamUrl": source}
        other = client.application.test_client()
        answer = await asyncio.to_thread(other.post, PUSH_PATH, auth=AUTH, json=pushed)
        assert answer.status_code == 200

    monkeypatch.setattr(dashboard_music, "_dispatch", dispatch)
    monkeypatch.setattr(dashboard_music, "_play_replacement", replace_stream)
    assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 200

    # The signed current reference anchors the reservation even when MA
    # still reports the earlier song. No title goes into the seek command.
    ref = {"currentItemReference": references[0]}
    prefetch = _directive("Alexa.Audio.PlayQueue", "GetNextItem", ref)
    assert (
        client.post(SKILL_PATH, json=prefetch).json["payload"]["item"]["id"]
        == next_item
    )
    seek = {
        "duration": duration,
        "playlist": "Dashboard Music",
        "position": position,
    }
    stale = {**seek, "duration": 95}
    assert client.post(seek_path, headers=auth, json=stale).status_code == 409
    assert client.post(seek_path, json=seek).status_code == 403
    reservation = client.post(seek_path, headers=auth, json=seek)
    assert reservation.status_code == 202
    assert client.post(seek_path, headers=auth, json=seek).status_code == 423

    assert (
        client.post(SKILL_PATH, json=prefetch).json["payload"]["item"]["id"]
        == next_item
    )
    assert commands == []

    callback = _directive(
        "Alexa.Audio.PlayQueue", "GetNextItem", {**ref, "isUserInitiated": True}
    )
    callback["header"]["messageId"] = "same-signed-request"
    replacement = client.post(SKILL_PATH, json=callback).json["payload"]["item"]
    assert replacement["id"] != references[0]["id"]
    assert replacement["metadata"]["name"]["display"] == expected
    assert replacement["stream"]["offsetInMilliseconds"] == 0
    assert "/seek-session/" in replacement["stream"]["uri"]
    retry = client.post(SKILL_PATH, json=callback).json["payload"]["item"]
    assert retry == replacement
    assert client.post(SKILL_PATH, json=prefetch).json["payload"]["type"] == (
        "ITEM_NOT_FOUND"
    )

    ref = {"currentItemReference": {**references[0], "id": replacement["id"]}}
    prefetch = _directive("Alexa.Audio.PlayQueue", "GetNextItem", ref)
    assert (
        client.post(SKILL_PATH, json=prefetch).json["payload"]["item"]["id"]
        == next_item
    )

    completed = client.post(
        seek_path, headers=auth, json={"wait_for": reservation.json["reservation"]}
    )
    assert completed.status_code == 204
    assert commands == [(GROUP, sought_item, position, "item-b" if advanced else None)]
    assert len(references) == 1
    assert dashboard_music._playback.alexa_queue_id == references[0]["queueId"]


def test_native_handoff_reads_ma_queue_and_answers_alexa(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    Without a catalog alias, Search uses the service name for the playlist.
    A group Play push stages the selected MA track and its real neighbors before
    calling HA. The plain music request and Initiate hand that item and its art to Alexa.
    Repeated Next requests stay on the same successor even when Alexa prefetches.
    """
    _configure(monkeypatch)
    monkeypatch.setattr(dashboard_music, "_queue_items", _read_queue)
    monkeypatch.delenv("DASHBOARD_MUSIC_HANDOFF_PHRASE")
    monkeypatch.delenv("DASHBOARD_MUSIC_HANDOFF_ENTITY")
    searches: list[dict] = []

    def verify(headers: Mapping[str, str], raw_body: str, envelope: None) -> None:
        """Stand in for Amazon at the HTTP verification boundary."""
        assert raw_body
        assert envelope is None

    def dispatch() -> None:
        """Exercise an Alexa callback that races the webhook response."""
        unrelated = client.post(SKILL_PATH, json=_search()).json
        assert unrelated["payload"]["type"] == "CONTENT_NOT_FOUND"

        plain_search = _search()
        plain_search["payload"]["selectionCriteria"]["attributes"] = []
        search = client.post(SKILL_PATH, json=plain_search).json
        searches.append(search)
        content_id = search["payload"]["content"]["id"]
        initiate = _directive(
            "Alexa.Media.Playback", "Initiate", {"contentId": content_id}
        )
        assert (
            "playbackMethod" in client.post(SKILL_PATH, json=initiate).json["payload"]
        )

    unsigned = client.post(SKILL_PATH, json=_search())
    assert unsigned.status_code == 403

    monkeypatch.setattr(_request_verifier, "verify", verify)
    monkeypatch.setattr(dashboard_music, "_dispatch", dispatch)
    answer = client.post(PUSH_PATH, auth=AUTH, json=_push())
    assert answer.json == {"status": "ok", "pageLive": True}
    content = searches[0]["payload"]["content"]
    content_id = content["id"]
    assert content_id != ALIAS
    assert content["metadata"]["name"]["display"] == "Dashboard Music"
    assert content["metadata"]["art"] == {
        "sources": [{"url": "https://images.example.test/current.png"}]
    }
    initiate = _directive("Alexa.Media.Playback", "Initiate", {"contentId": content_id})
    playback = client.post(SKILL_PATH, json=initiate).json["payload"]["playbackMethod"]
    assert playback["rules"]["feedback"]["enabled"] is False
    first = playback["firstItem"]
    assert first["rules"]["feedbackEnabled"] is False
    assert first["id"] == "item-b"
    assert first["durationInMilliseconds"] == 31_000
    assert first["metadata"]["name"]["display"] == "Selected track (Extended Mix)"
    assert first["metadata"]["authors"][0]["name"]["display"] == "Artist"
    assert first["metadata"]["art"]["sources"][0]["url"].endswith("current.png")
    assert first["stream"]["uri"] == START.replace("/flow/", "/single/")

    reference = {"contentId": content_id, "id": first["id"]}
    next_item = _directive(
        "Alexa.Audio.PlayQueue", "GetNextItem", {"currentItemReference": reference}
    )
    for _ in range(2):
        item = client.post(SKILL_PATH, json=next_item).json["payload"]["item"]
        assert item["id"] == "item-c"
        assert item["durationInMilliseconds"] == 42_000
        assert item["metadata"]["name"]["display"] == "Upcoming track (Acoustic)"
        assert item["metadata"]["art"]["sources"][0]["url"].endswith("next.png")
        assert item["stream"]["uri"] == START.replace("/flow/", "/single/").replace(
            "item-b", "item-c"
        )

    reference["id"] = "item-c"
    assert client.post(SKILL_PATH, json=next_item).json["payload"] == {
        "isQueueFinished": True
    }
    reference["id"] = "item-a"
    previous = _directive(
        "Alexa.Audio.PlayQueue", "GetPreviousItem", {"currentItemReference": reference}
    )
    assert (
        client.post(SKILL_PATH, json=previous).json["payload"]["type"]
        == "ITEM_NOT_FOUND"
    )

    other_user = _directive(
        "Alexa.Media.Playback", "Initiate", {"contentId": content_id}, "account-b"
    )
    assert (
        client.post(SKILL_PATH, json=other_user).json["payload"]["type"]
        == "CONTENT_NOT_FOUND"
    )


def test_custom_playback_and_group_metadata_do_not_launch(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    An individual Echo push still updates the shared custom skill stream.
    Whole Home metadata must not overwrite that stream or launch another queue.
    """
    _configure(monkeypatch)
    one_echo = client.post(PUSH_PATH, auth=AUTH, json=_push(player_id="another-echo"))
    assert one_echo.status_code == 200
    assert isinstance(one_echo.json["version"], int)

    update = client.post(PUSH_PATH, auth=AUTH, json=_push(launch=False))
    assert update.json == {"status": "ok", "pageLive": False}
    assert client.get("/ma/latest-url", auth=AUTH).json["playerId"] == "another-echo"
    assert dashboard_music._playback is None


@mark.parametrize(("source", "target"), [("item-b", "item-a"), ("item-c", "item-b")])
def test_previous_plays_the_preceding_item_in_the_same_native_queue(
    client: FlaskClient, monkeypatch: MonkeyPatch, source: str, target: str
) -> None:
    """
    Signed Previous selects the predecessor from Alexa's current reference,
    even if Alexa advanced past the MA cursor. MA creates a new audio session
    for that item without another Alexa launch. A retry reuses the stream.
    """
    _configure(monkeypatch)
    monkeypatch.setattr(dashboard_music, "_queue_items", _read_queue)
    monkeypatch.setattr(_request_verifier, "verify", lambda *args: None)
    launches: list[str] = []
    commands: list[str] = []

    def dispatch() -> None:
        """Bind the initial native queue to the signed Alexa account."""
        content = client.post(SKILL_PATH, json=_search()).json["payload"]["content"]
        launches.append(content["id"])
        initiate = _directive(
            "Alexa.Media.Playback", "Initiate", {"contentId": content["id"]}
        )
        assert (
            "playbackMethod" in client.post(SKILL_PATH, json=initiate).json["payload"]
        )

    async def replace(queue_id: str, item_id: str) -> None:
        """Send the URL that MA produces after selecting the actual previous item."""
        assert queue_id == GROUP
        commands.append(item_id)
        url = START.replace("/session/", "/previous-session/").replace(
            "/item-b/", f"/{item_id}/"
        )
        other = client.application.test_client()
        response = await asyncio.to_thread(
            other.post, PUSH_PATH, auth=AUTH, json={**_push(), "streamUrl": url}
        )
        assert response.status_code == 200

    monkeypatch.setattr(dashboard_music, "_dispatch", dispatch)
    monkeypatch.setattr(dashboard_music, "_play_replacement", replace)
    assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 200
    directive = _directive(
        "Alexa.Audio.PlayQueue",
        "GetPreviousItem",
        {"currentItemReference": {"contentId": launches[0], "id": source}},
    )
    directive["header"]["messageId"] = "same-previous-button-request"
    for _ in range(2):
        reply = client.post(SKILL_PATH, json=directive).json
        assert reply["header"]["name"] == "GetPreviousItem.Response"
        assert reply["payload"]["item"]["id"] == target
        assert (
            f"/previous-session/{GROUP}/{target}/"
            in reply["payload"]["item"]["stream"]["uri"]
        )
    assert commands == [target]
    assert len(launches) == 1


@mark.parametrize("late", (False, True))
def test_voice_next_serves_the_new_ma_session_without_relaunching(
    client: FlaskClient, monkeypatch: MonkeyPatch, late: bool
) -> None:
    """
    Prefetch can ask for the next URI without changing the queue. Spoken Next
    must replace the old MA stream so a single-stream provider can open the
    requested item. The MA push should feed the existing Alexa player, and a
    repeated callback for the same source item must not advance it again.
    A late push must fail without launching audio. After a successful skip,
    a dashboard seek in the new track can start its own MA session. The
    response keeps the full track duration and leaves the stream offset at
    zero because MA serves the new stream from the requested position.
    A seek to the start retains the history identity too. Alexa gets the old
    queue ID to retire so it can replace the controls and stop stale prefetch.
    """
    _configure(monkeypatch)
    monkeypatch.setattr(dashboard_music, "_queue_items", _read_queue)
    monkeypatch.setattr(dashboard_music, "_initiated", Event())
    monkeypatch.setattr(dashboard_music, "_skip_request", None)
    now = 10.0
    monkeypatch.setattr(dashboard_music, "monotonic", lambda: now)
    monkeypatch.setattr(_request_verifier, "verify", lambda *_args: None)
    content_id = ""
    starts = 0
    first_items: list[dict[str, object]] = []
    playback_methods: list[dict[str, object]] = []
    replacements: list[str] = []

    def dispatch() -> None:
        """Open the Alexa queue once through Home Assistant's launch path."""
        nonlocal content_id, starts
        starts += 1
        search = client.post(SKILL_PATH, json=_search()).json
        content_id = search["payload"]["content"]["id"]
        initiate = _directive(
            "Alexa.Media.Playback", "Initiate", {"contentId": content_id}
        )
        playback = client.post(SKILL_PATH, json=initiate).json["payload"][
            "playbackMethod"
        ]
        playback_methods.append(playback)
        first_items.append(playback["firstItem"])

    async def play_replacement(queue_id: str, item_id: str) -> None:
        """Stand in for MA's new stream push after it releases its old session."""
        nonlocal now
        assert queue_id == GROUP
        assert item_id == "item-c"
        replacements.append(item_id)
        update = {
            **_push(),
            "streamUrl": START.replace("/session/", "/replacement/").replace(
                "/item-b/", "/item-c/"
            ),
        }

        # Flask handles the provider POST on a different thread while the
        # Amazon callback is waiting for the command.
        def push_replacement() -> int:
            """Send the replacement through the real MA stream push handler."""
            return (
                client.application.test_client()
                .post(PUSH_PATH, auth=AUTH, json=update)
                .status_code
            )

        if late:
            now += dashboard_music.SKIP_BUDGET_SECONDS + 1
        assert await asyncio.to_thread(push_replacement) == (503 if late else 200)

    monkeypatch.setattr(dashboard_music, "_dispatch", dispatch)
    monkeypatch.setattr(dashboard_music, "_play_replacement", play_replacement)
    assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 200
    reference = {"contentId": content_id, "id": "item-b"}
    payload = {"currentItemReference": reference, "isUserInitiated": False}
    prefetch = _directive("Alexa.Audio.PlayQueue", "GetNextItem", payload)
    original = client.post(SKILL_PATH, json=prefetch).json["payload"]["item"]["stream"]
    assert "/session/" in original["uri"]
    assert replacements == []

    spoken = _directive(
        "Alexa.Audio.PlayQueue", "GetNextItem", {**payload, "isUserInitiated": True}
    )
    for _ in range(2):
        answer = client.post(SKILL_PATH, json=spoken).json["payload"]
        if late:
            assert answer["type"] == "INTERNAL_ERROR"
        else:
            item = answer["item"]
            assert "/replacement/" in item["stream"]["uri"]
            assert original["id"] != item["stream"]["id"]
            assert item["id"] == "item-c"
    assert replacements == ["item-c"]
    assert starts == 1

    if not late:
        # A tablet seek keeps the queue item but MA gives it a new session.
        # This push needs the normal launch because Alexa has no group seek API.
        previous_content = content_id
        seek = {
            **_push(),
            "streamUrl": START.replace("/session/", "/seek/").replace(
                "/item-b/", "/item-c/"
            ),
            "elapsedMs": 15_000,
        }
        assert client.post(PUSH_PATH, auth=AUTH, json=seek).status_code == 200
        assert starts == 2
        assert content_id == previous_content
        stale_next = _directive(
            "Alexa.Audio.PlayQueue",
            "GetNextItem",
            {"currentItemReference": {**reference, "queueId": previous_content}},
        )
        assert client.post(SKILL_PATH, json=stale_next).json["payload"] == {
            "isQueueFinished": True
        }
        assert playback_methods[-1]["queueIdsToDeactivate"] == [previous_content]
        previous_queue = playback_methods[-1]["id"]
        item = first_items[-1]
        assert item["durationInMilliseconds"] == 42_000
        assert "/seek/" in item["stream"]["uri"]
        assert item["stream"]["offsetInMilliseconds"] == 0

        seek["streamUrl"] = seek["streamUrl"].replace("/seek/", "/seek-to-start/")
        seek["elapsedMs"] = 0
        assert client.post(PUSH_PATH, auth=AUTH, json=seek).status_code == 200
        assert starts == 3
        assert content_id == previous_content
        assert playback_methods[-1]["id"] != previous_queue
        assert playback_methods[-1]["queueIdsToDeactivate"] == [previous_queue]
        assert "/seek-to-start/" in first_items[-1]["stream"]["uri"]


def test_explicit_stop_retires_the_native_queue(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    An authenticated Stop closes the Alexa queue without launching or issuing
    another command. Alexa may still ask for prefetched items, so terminate
    that queue normally instead of returning audio from an ended MA session.
    An old Stop cannot cancel a new launch with a later timestamp.
    """
    _configure(monkeypatch)
    monkeypatch.setenv("DASHBOARD_MUSIC_REPORT_TOKEN", "r" * 48)
    monkeypatch.setattr(dashboard_music, "_queue_items", _read_queue)
    monkeypatch.setattr(dashboard_music, "_initiated", Event())
    monkeypatch.setattr(_request_verifier, "verify", lambda *_args: None)
    content_id: str = ""

    def dispatch() -> None:
        """Claim the staged queue and initiate it on the native group."""
        nonlocal content_id
        search = client.post(SKILL_PATH, json=_search()).json
        content_id = search["payload"]["content"]["id"]
        initiate = _directive(
            "Alexa.Media.Playback", "Initiate", {"contentId": content_id}
        )
        assert (
            "playbackMethod" in client.post(SKILL_PATH, json=initiate).json["payload"]
        )

    monkeypatch.setattr(dashboard_music, "_dispatch", dispatch)
    path = "/dashboard-music/playback-state"
    headers = {"Authorization": "Bearer " + "r" * 48}
    with freeze_time("2026-12-26T19:00:00Z", real_asyncio=True) as clock:
        assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 200
        clock.tick(timedelta(seconds=3))
        stop = {"state": "stopped", "observed_at": datetime.now().timestamp()}
        assert client.post(path, headers=headers, json=stop).status_code == 204
        prefetch = _directive(
            "Alexa.Audio.PlayQueue",
            "GetNextItem",
            {
                "currentItemReference": {
                    "contentId": content_id,
                    "queueId": content_id,
                    "id": "item-b",
                }
            },
        )
        assert client.post(SKILL_PATH, json=prefetch).json["payload"] == {
            "isQueueFinished": True
        }
        assert dashboard_music._playback is None

        clock.tick(timedelta(seconds=1))
        assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 200
        assert client.post(path, headers=headers, json=stop).status_code == 409
        assert dashboard_music._playback is not None


def test_session_status_distinguishes_pause_from_lost_queue(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    A paused Echo keeps its title when the add-on restarts or its queue
    expires. HA must see that the session is gone, but a live queue stays
    resumable even if it has no fresh position report. Checking the session
    must not move the playback clock or extend the snapshot's lifetime.
    """
    _configure(monkeypatch)
    monkeypatch.setenv("DASHBOARD_MUSIC_REPORT_TOKEN", "r" * 48)
    path = "/dashboard-music/playback-state"
    headers = {"Authorization": "Bearer " + "r" * 48}
    query = {"state": "session"}

    def active() -> bool:
        """Read session ownership through the same local route HA uses."""
        reply = client.post(path, headers=headers, json=query)
        assert reply.status_code == 200
        return reply.json["active"]

    assert client.post(path, json=query).status_code == 403
    assert active() is False
    with freeze_time("2026-12-27T05:00:00Z", real_asyncio=True) as clock:
        _start_lookahead(client, monkeypatch)
        assert active() is True
        dashboard_music.observe_playback(
            {
                "state": "paused",
                "position": 12,
                "title": "Selected track (Extended Mix)",
                "playlist": "Dashboard Music",
                "artist": "Artist",
                "observed_at": datetime.now().timestamp(),
            }
        )
        clock.tick(timedelta(seconds=dashboard_music.SNAPSHOT_LIFETIME - 1))
        assert active() is True
        assert dashboard_music.playback_observation()["offsetMs"] == 12000
        clock.tick(timedelta(seconds=1))
        assert active() is False


def test_ambiguous_webhook_failure_discards_the_pending_launch(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    The webhook can time out after HA sends the command. Cancel the staged
    queue and report failure so MA cannot launch the legacy stream as well.
    """
    _configure(monkeypatch)
    monkeypatch.setattr(dashboard_music, "_queue_items", _read_queue)

    def timed_out() -> None:
        """Model a timeout after Home Assistant may have received the request."""
        raise TimeoutError

    monkeypatch.setattr(dashboard_music, "_dispatch", timed_out)
    monkeypatch.setattr(dashboard_music, "START_BUDGET_SECONDS", 0)
    assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 503
    assert dashboard_music._playback is None


def test_native_endpoint_requires_configuration(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """Keep the optional native endpoint closed before a group is configured."""
    monkeypatch.setattr(dashboard_music, "_player", lambda: "")
    assert client.post(SKILL_PATH, json={}).status_code == 404


def test_group_playback_report_tracks_a_voice_stop(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    Alexa Media Player reports a voice stop as paused. Expose its real position
    to MA after Initiate, so the dashboard freezes at the Echo's position.
    Ignore a delayed observation from before the launch and unrelated playback.
    """
    _configure(monkeypatch)
    monkeypatch.setenv("DASHBOARD_MUSIC_REPORT_TOKEN", "r" * 48)
    monkeypatch.setattr(dashboard_music, "_queue_items", _read_queue)
    monkeypatch.setattr(dashboard_music, "_initiated_at", 0.0)
    monkeypatch.setattr(dashboard_music, "_observation", None)
    monkeypatch.setattr(dashboard_music, "_initiated", Event())
    path = "/dashboard-music/playback-state"
    query = "/alexa/playback-state?player_id=" + GROUP
    headers = {"Authorization": "Bearer " + "r" * 48}

    def dispatch() -> None:
        """Claim the queue and return the initial stream to the Alexa group."""
        search = client.post(SKILL_PATH, json=_search()).json
        content_id = search["payload"]["content"]["id"]
        request = _directive(
            "Alexa.Media.Playback", "Initiate", {"contentId": content_id}
        )
        assert "playbackMethod" in client.post(SKILL_PATH, json=request).json["payload"]

    monkeypatch.setattr(_request_verifier, "verify", lambda *_args: None)
    monkeypatch.setattr(dashboard_music, "_dispatch", dispatch)
    with freeze_time("2026-12-26T19:00:00Z", real_asyncio=True) as clock:
        assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 200
        clock.tick(timedelta(seconds=8))
        seen = datetime.now().timestamp()
        report = {
            "state": "paused",
            "title": "Selected track (Extended Mix)",
            "artist": "Artist",
            "playlist": "House queue",
            "position": 7.25,
            "observed_at": seen,
        }
        assert client.post(path, json=report).status_code in (401, 403)
        assert (
            client.post(
                path, headers=headers, json={**report, "playlist": "Other queue"}
            ).status_code
            == 204
        )
        assert (
            client.post(
                path, headers=headers, json={**report, "observed_at": seen - 9}
            ).status_code
            == 204
        )
        assert not client.get(query, auth=AUTH).json["current"]
        assert client.post(path, headers=headers, json=report).status_code == 204
        clock.tick(timedelta(seconds=1))
        assert client.get(query, auth=AUTH).json == {
            "current": True,
            "activity": "PAUSED",
            "offsetMs": 7250,
            "observedAt": seen,
            "ageSeconds": 1,
        }


def test_get_item_renews_the_same_active_queue_item(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    Search should identify the configured playlist while its ID identifies
    the specific queue. Alexa may refresh a cached stream after an hour.
    Give the linked account a new descriptor for the same item and MA session.
    A new Alexa account or a replaced queue cannot claim the old item.
    """
    _configure(monkeypatch)
    monkeypatch.setattr(dashboard_music, "_queue_items", _read_queue)

    def dispatch() -> None:
        """Have Alexa claim the snapshot and initiate playback during launch."""
        search = client.post(SKILL_PATH, json=_search()).json
        content_id = search["payload"]["content"]["id"]
        initiate = _directive(
            "Alexa.Media.Playback", "Initiate", {"contentId": content_id}
        )
        assert (
            "playbackMethod" in client.post(SKILL_PATH, json=initiate).json["payload"]
        )

    monkeypatch.setattr(dashboard_music, "_dispatch", dispatch)

    def verify(headers: Mapping[str, str], raw_body: str, envelope: None) -> None:
        """Stand in for a successful verification of an Alexa directive."""
        assert raw_body and envelope is None

    monkeypatch.setattr(_request_verifier, "verify", verify)
    with freeze_time("2026-12-26T19:00:00Z", real_asyncio=True) as clock:
        assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 200
        resolved = client.post(SKILL_PATH, json=_search()).json
        assert (
            resolved["payload"]["content"]["metadata"]["name"]["display"]
            == "House queue"
        )
        content_id = resolved["payload"]["content"]["id"]
        initiate = _directive(
            "Alexa.Media.Playback", "Initiate", {"contentId": content_id}
        )
        first = client.post(SKILL_PATH, json=initiate).json["payload"][
            "playbackMethod"
        ]["firstItem"]

        clock.tick(timedelta(minutes=65))
        reference = {
            "namespace": "Alexa.Audio.PlayQueue",
            "name": "item",
            "value": {
                "contentId": content_id,
                "queueId": content_id,
                "id": first["id"],
            },
        }
        payload = {"targetItemReference": reference}
        request = _directive("Alexa.Media.PlayQueue", "GetItem", payload)
        response = client.post(SKILL_PATH, json=request).json
        assert response["header"]["namespace"] == "Alexa.Audio.PlayQueue"
        assert response["header"]["name"] == "GetItem.Response"
        refreshed = response["payload"]["item"]
        assert refreshed["id"] == first["id"]
        assert refreshed["stream"]["uri"] == first["stream"]["uri"]
        assert datetime.fromisoformat(
            refreshed["stream"]["validUntil"]
        ) > datetime.fromisoformat(first["stream"]["validUntil"])

        other_user = _directive(
            "Alexa.Media.PlayQueue", "GetItem", payload, "account-b"
        )
        assert (
            client.post(SKILL_PATH, json=other_user).json["payload"]["type"]
            == "CONTENT_NOT_FOUND"
        )

        assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 200
        assert (
            client.post(SKILL_PATH, json=_search()).json["payload"]["content"]["id"]
            == content_id
        )
        assert (
            client.post(SKILL_PATH, json=request).json["payload"]["type"]
            == "ITEM_NOT_FOUND"
        )


def test_ma_launch_requires_an_alexa_initiate(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    Home Assistant can accept the webhook even when Alexa ignores the command.
    MA should see a failed start and the pending queue must reject a late
    search after the handoff timeout, rather than playing unexpectedly later.
    """
    _configure(monkeypatch)
    monkeypatch.setattr(dashboard_music, "_queue_items", _read_queue)
    monkeypatch.setattr(dashboard_music, "_dispatch", lambda: None)
    monkeypatch.setattr(dashboard_music, "START_BUDGET_SECONDS", 0)

    assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 503
    assert dashboard_music._playback is None


def test_relay_uses_only_the_configured_stream_origins(
    monkeypatch: MonkeyPatch,
) -> None:
    """
    A public proxy may refuse a server-side read. Use the configured LAN
    origin for that hop while preserving MA's exact queue and item path.
    Refuse foreign destinations and embedded credentials before opening a socket.
    """
    _configure(monkeypatch)
    public = "https://streams.example.test"
    path = "/single/session/group/item/player.mp3?format=mp3"
    monkeypatch.setenv("DASHBOARD_MUSIC_STREAM_ORIGIN", "")
    assert dashboard_music_http._stream_source(public + path) == public + path

    local = "http://music.example.test:8097"
    monkeypatch.setenv("DASHBOARD_MUSIC_STREAM_ORIGIN", local + "/")
    assert dashboard_music_http._stream_source(public + path) == local + path
    with raises(ValueError):
        dashboard_music_http._stream_source(public + ".other.test" + path)

    monkeypatch.setenv(
        "DASHBOARD_MUSIC_STREAM_ORIGIN", "http://user@music.example.test"
    )
    with raises(ValueError):
        dashboard_music_http._stream_source(public + path)


def test_seek_rejects_a_changed_signed_reference_with_the_same_title(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    Two consecutive items can have identical names and durations. A seek
    reserved for the first must never skip or seek the second when Alexa
    advances during the handoff, even if both songs are called "17".
    """
    _configure(monkeypatch)
    monkeypatch.setattr(_request_verifier, "verify", lambda *args: None)
    monkeypatch.setenv("DASHBOARD_MUSIC_PREFETCH_ORIGIN", "https://skill.example.test")

    async def duplicate_titles(queue_id: str) -> list[dict[str, object]]:
        """Model distinct queue items with the same numeric title."""
        assert queue_id == GROUP
        return [
            {"queue_item_id": item, "name": "17", "duration": 196}
            for item in ("item-b", "item-c", "item-d")
        ]

    monkeypatch.setattr(dashboard_music, "_queue_items", duplicate_titles)
    reference: dict[str, str] = {}

    def dispatch() -> None:
        """Obtain the signed queue identity before the first lookahead."""
        content = client.post(SKILL_PATH, json=_search()).json["payload"]["content"][
            "id"
        ]
        initiate = _directive(
            "Alexa.Media.Playback", "Initiate", {"contentId": content}
        )
        playback = client.post(SKILL_PATH, json=initiate).json["payload"][
            "playbackMethod"
        ]
        reference.update(contentId=content, queueId=playback["id"], id="item-b")

    monkeypatch.setattr(dashboard_music, "_dispatch", dispatch)
    assert client.post(PUSH_PATH, auth=AUTH, json=_push()).status_code == 200
    request = _directive(
        "Alexa.Audio.PlayQueue",
        "GetNextItem",
        {"currentItemReference": reference, "isUserInitiated": False},
    )
    assert (
        client.post(SKILL_PATH, json=request).json["payload"]["item"]["id"] == "item-c"
    )
    status, token = dashboard_music.reserve_seek(
        {"playlist": "Dashboard Music", "position": 183, "duration": 196}
    )
    assert status == 202

    reference["id"] = "item-c"
    request["payload"]["isUserInitiated"] = True
    request["header"]["messageId"] = "advanced-at-boundary"
    assert (
        client.post(SKILL_PATH, json=request).json["payload"]["type"]
        == "ITEM_NOT_FOUND"
    )
    assert dashboard_music.wait_for_seek(token) == 502
