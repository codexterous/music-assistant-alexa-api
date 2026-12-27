"""Prepare the configured Music Assistant group's queue for a native Alexa launch."""

import asyncio
import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from math import ceil, isfinite
from pathlib import Path
from secrets import compare_digest
from threading import Event, Lock
from time import monotonic, time
from typing import Any
from urllib.error import URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

import aiohttp
from dashboard_music_queue import (
    AUDIO_QUEUE,
    PLAYBACK,
    SEARCH,
    Playback,
    Track,
    continued_item,
    error,
    handle_playback,
    is_handoff,
    obj,
    queue_finished,
    resolved,
    user_id,
)
from env_secrets import get_env_secret
from music_assistant_client import MusicAssistantClient
from music_assistant_client.exceptions import (
    CannotConnect,
    ConnectionFailed,
    InvalidServerVersion,
)
from music_assistant_models.errors import MusicAssistantError

logger = logging.getLogger(__name__)
# Match the session, queue, start item and protocol player from MA's MP3 URL.
# Single-item and flow playback use these same identifiers in MA 2.11.
QUEUE_PATH = re.compile(r"/(?:flow|single)/([^/]+)/([^/]+)/([^/]+)/([^/]+[.]mp3)$")
OPTIONS_PATH = Path("/data/options.json")
# MA gives /ma/push-url ten seconds. Leave time to return a response after
# reading the queue, dispatching the webhook and waiting for Alexa's Initiate.
START_BUDGET_SECONDS = 8.5
# Leave time for Alexa to consume the new descriptor. Reject a delayed MA
# push briefly after that window so it can't fall through to a second launch.
SKIP_BUDGET_SECONDS = 6.0
SKIP_LATE_PUSH_SECONDS = 15.0
# Keep the latest MA session available for GetItem after Alexa's one-hour
# descriptor cache expires. A newer start still replaces this snapshot.
SNAPSHOT_LIFETIME = 4 * 3600
QUEUE_PAGE_SIZE = 500
# Let Alexa begin buffering close to the actual boundary. Opening the next
# Spotify track while the current one still needs its source can block both.
PREFETCH_LEAD_SECONDS = 6

# One worker shares snapshots between MA push and Alexa callback threads.
# Only a launch acquires _launch_lock. Alexa must be able to read the snapshot
# while the webhook request that triggered it is still in flight.
_launch_lock = Lock()
_state_lock = Lock()
_initiated = Event()
_playback: Playback | None = None
_search_deadline = 0.0
_owner = ""
_initiated_at = 0.0
_observation: tuple[float, str, int] | None = None
_launch_started_at = 0.0
_latest_stop_at = 0.0


@dataclass(frozen=True)
class PrefetchTicket:
    """Authorize one lookahead URL in one Music Assistant stream session."""

    playback: Playback
    index: int
    issued_at: float
    value: str = field(default_factory=lambda: uuid4().hex)


@dataclass(frozen=True)
class EchoPosition:
    """Keep the member-confirmed playback clock independent of MA's track."""

    playback: Playback
    index: int
    observed_at: float
    activity: str
    offset: int


# Alexa can move through several items without changing MA's stream session.
# Tickets remain stable on retries within that session, then expire together.
_prefetch_generation: Playback | None = None
_prefetch_tickets: dict[int, PrefetchTicket] = {}
_confirmed_position: EchoPosition | None = None

# The signed currentItemReference is a queue cursor, not proof that audio
# started. Keep it separate from the Echo clock. Snapshot identity prevents
# a late callback from moving a new session, even after a same-item seek.
_signed_cursor: tuple[Playback, int] | None = None


@dataclass(frozen=True)
class RetiredQueue:
    """Identify the previous Alexa queue without retaining its audio URLs."""

    playback_id: str
    content_id: str
    owner: str
    expires_at: float
    replaced: bool


# Keep one retired queue so its late prefetches reach a normal end-of-queue.
_retired_queue: RetiredQueue | None = None


@dataclass(frozen=True)
class SkipRequest:
    """Bind a signed track change to one MA replacement stream push."""

    before: Playback
    item_id: str
    deadline: float
    replacement_id: str = ""
    seek_position: int = 0
    callback_id: str | None = None


_skip_request: SkipRequest | None = None


@dataclass
class SeekRequest:
    """Own one dashboard position until Alexa asks for the replacement stream."""

    before: Playback
    index: int
    position: int
    deadline: float
    token: str = field(default_factory=lambda: uuid4().hex)
    complete: Event = field(default_factory=Event)
    message_id: str = ""
    result: dict[str, Any] | None = None
    result_session: str = ""


# HA reserves a seek before sending native Next. Only its signed callback may
# act on that reservation. Retain recent message IDs to handle Alexa retries
# without letting a retried seek turn into a second command or a track skip.
_seek_request: SeekRequest | None = None
_seek_callbacks: dict[str, SeekRequest] = {}
SEEK_CALLBACK_SECONDS = 4.0
SEEK_CALLBACK_HISTORY = 8


def reserve_seek(commands: Mapping[str, object]) -> tuple[int, str]:
    """Reserve a position for the playing group before HA issues native Next."""
    global _seek_request
    position = commands.get("position")
    if type(position) not in (int, float) or not isfinite(position) or position < 0:
        return 400, ""

    with _state_lock:
        playback = _playback
        now = monotonic()
        if playback is None or not _initiated.is_set() or now >= playback.expires_at:
            return 409, ""

        # The playlist label guards against controlling another provider.
        # It is never a track selector. A signed Alexa item identifies the
        # song even after several natural advances past MA's starting item.
        labels = {_option("dashboard_music_handoff_phrase"), "Dashboard Music"}
        labels.discard("")
        playlist = commands.get("playlist")
        if not isinstance(playlist, str) or playlist not in labels:
            return 409, ""

        index = playback.start_index
        if _signed_cursor is not None and _signed_cursor[0] is playback:
            index = _signed_cursor[1]

        # Reject an out-of-date display before asking HA for native Next.
        # The Echo reports whole seconds, MA can include fractional seconds.
        # Duration is only a guard. The signed callback must still name
        # exactly the reserved item before any MA command can be sent.
        track = playback.tracks[index]
        duration = commands.get("duration")
        if (
            type(duration) not in (int, float)
            or not isfinite(duration)
            or abs(duration * 1000 - track.duration_ms) >= 1000
            or index + 1 >= len(playback.tracks)
            or position * 1000 >= track.duration_ms
        ):
            return 409, ""

        pending = _seek_request
        replacing = _skip_request
        if (
            replacing is not None
            and replacing.before is playback
            and now < replacing.deadline + SKIP_LATE_PUSH_SECONDS
        ):
            return 423, ""
        if (
            pending is not None
            and pending.before is playback
            and (
                pending.message_id
                and not pending.complete.is_set()
                or now < pending.deadline + SKIP_BUDGET_SECONDS
            )
        ):
            return 423, ""

        _seek_request = SeekRequest(
            playback, index, int(position), now + SEEK_CALLBACK_SECONDS
        )
        return 202, _seek_request.token


def wait_for_seek(token: str) -> int:
    """Confirm a reserved seek without issuing a second playback command."""
    with _state_lock:
        seek = _seek_request
        if seek is None or token != seek.token:
            return 409

    # Wait outside the lock so Alexa can claim the seek and MA can push audio.
    limit = seek.deadline + SKIP_BUDGET_SECONDS
    if not seek.complete.wait(max(0, limit - monotonic())):
        return 504
    return 204 if seek.result and "item" in seek.result["payload"] else 502


class _NoRedirects(HTTPRedirectHandler):
    """Keep the webhook credential on the configured local Home Assistant host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Treat a redirect as failure instead of posting to another destination."""
        return None


def _option(name: str) -> str:
    """Read an optional add-on setting or its standalone environment override."""
    override = os.environ.get(name.upper(), "")
    if override:
        return override.strip()
    try:
        options = obj(json.loads(OPTIONS_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return ""
    value = options.get(name)
    return value.strip() if isinstance(value, str) else ""


def _player() -> str:
    """Enable native playback only when a player and a local webhook are configured."""
    return _option("dashboard_music_player_id") if _webhook_id() else ""


def _webhook_id() -> str:
    """Accept a capability token safe to put in the fixed local webhook path."""
    value = _option("dashboard_music_webhook_id")
    return value if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", value) else ""


def _prefetch_origin() -> str:
    """Accept only the configured HTTPS origin of this add-on's public route."""
    origin = _option("dashboard_music_prefetch_origin")
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return ""
    if (
        _https(origin)
        and origin.isascii()
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    ):
        return origin.rstrip("/")
    return ""


def _prefetch_response(
    answer: dict[str, Any],
    playback: Playback,
    reference: Mapping[str, object],
) -> dict[str, Any]:
    """Keep Alexa's successor metadata while deferring its audio request."""
    global _prefetch_generation, _signed_cursor
    origin = _prefetch_origin()
    index = playback.index_for_item(reference.get("id"))
    if index is None or index < playback.start_index:
        return answer
    item = answer["payload"].get("item")
    if item is None and answer["payload"].get("isQueueFinished") is not True:
        return answer
    next_index = index + 1

    with _state_lock:
        if _playback is not playback:
            return queue_finished()
        # The current reference is signed. Never select the *next* item
        # from the response. Natural playback can only move forward in
        # one snapshot. Explicit Previous, Next and Seek replace it.
        if (
            _signed_cursor is None
            or _signed_cursor[0] is not playback
            or index > _signed_cursor[1]
        ):
            _signed_cursor = (playback, index)
        if not origin or item is None:
            return answer

        # Bind the public URL to this exact snapshot. The request carries no
        # file path or URL that a client could substitute for the next track.
        if _prefetch_generation is not playback:
            _prefetch_generation = playback
            _prefetch_tickets.clear()
        if (ticket := _prefetch_tickets.get(next_index)) is None:
            ticket = PrefetchTicket(playback, next_index, time())
            _prefetch_tickets[next_index] = ticket
        item["stream"]["uri"] = f"{origin}/dashboard-music/audio?ticket={ticket.value}"
    return answer


def _active_ticket(value: str) -> PrefetchTicket | None:
    """Resolve a capability only in the live session under the caller's lock."""
    if _playback is None or monotonic() >= _playback.expires_at:
        return None
    if _prefetch_generation is not _playback or not re.fullmatch(
        r"[a-f0-9]{32}", value
    ):
        return None
    return next(
        (
            ticket
            for ticket in _prefetch_tickets.values()
            if compare_digest(value, ticket.value)
        ),
        None,
    )


def prefetch_active(value: str) -> bool:
    """Stop relaying a retired session without reapplying the startup delay."""
    with _state_lock:
        return _active_ticket(value) is not None


def prefetch_target(value: str) -> tuple[str, int]:
    """Resolve an active prefetch ticket, or report seconds until it is ready."""
    with _state_lock:
        ticket = _active_ticket(value)
        if ticket is None:
            return "", 0

        # A seek or skip can rotate the MA stream before Alexa consumes the
        # callback. Keep the outgoing lookahead idle during that handoff.
        now = monotonic()
        replacement = _skip_request
        if (
            replacement is not None
            and replacement.before is ticket.playback
            and now < replacement.deadline
        ):
            return "", 2

        index = ticket.index - 1
        current = ticket.playback.tracks[index]
        initial_item = index == ticket.playback.start_index
        clock = time()
        confirmed = _confirmed_position
        position = _observation if initial_item else None
        if confirmed is not None and confirmed.playback is ticket.playback:
            if confirmed.index > ticket.index:
                return "", 0
            if confirmed.index == ticket.index:
                # Alexa is playing this successor; retries can reopen it.
                return ticket.playback.tracks[ticket.index].audio_url, 0
            if confirmed.index == index:
                position = (confirmed.observed_at, confirmed.activity, confirmed.offset)
        if position is None:
            # Until a member confirms playback, the first signed lookahead
            # for a later item is the earliest evidence that it has started.
            elapsed = max(
                0.0, clock - (_initiated_at if initial_item else ticket.issued_at)
            )
        else:
            observed_at, activity, offset = position
            if activity == "PAUSED":
                return "", 5
            elapsed = offset / 1000 + max(0.0, clock - observed_at)

        seek_position = ticket.playback.seek_position if initial_item else 0
        remaining = current.duration_ms / 1000 - seek_position - elapsed
        if remaining > PREFETCH_LEAD_SECONDS:
            return "", min(10, ceil(remaining - PREFETCH_LEAD_SECONDS))
        return ticket.playback.tracks[ticket.index].audio_url, 0


def enabled() -> bool:
    """Report whether this deployment is configured to serve the native skill."""
    return bool(_player())


def is_target(player_id: str | None) -> bool:
    """Select the configured MA player by exact ID."""
    return bool(player_id) and player_id == _player()


def observe_playback(report: Mapping[str, object]) -> None:
    """Accept a fresh observation of the native group's current MA stream."""
    global _confirmed_position, _observation
    state = report.get("state")
    observed_at = report.get("observed_at")
    position = report.get("position")
    now = time()
    if (
        state not in ("playing", "paused")
        or type(observed_at) not in (float, int)
        or type(position) not in (float, int)
        or not isfinite(observed_at)
        or not isfinite(position)
        or not now - 30 <= observed_at <= now + 2
        or not 0 <= position < 86400
    ):
        return

    with _state_lock:
        playback = _playback
        if (
            playback is None
            or not _initiated_at
            or observed_at < _initiated_at
            or monotonic() >= playback.expires_at
        ):
            return

        phrase = _option("dashboard_music_handoff_phrase") or "Dashboard Music"
        if report.get("playlist") not in (phrase, "Dashboard Music"):
            return

        # Only a report corroborated by an Echo can identify a successor.
        # A group-level title alone can be speculative metadata.
        index = playback.start_index
        if report.get("confirmed") is True:
            matches = [
                item_index
                for item_index in range(index, len(playback.tracks))
                if playback.tracks[item_index].title == report.get("title")
            ]
            if len(matches) != 1:
                return
            index = matches[0]
        track = playback.tracks[index]
        if report.get("title") != track.title:
            return
        if len(track.artists) == 1 and report.get("artist") != track.artists[0]:
            return
        sample = (
            observed_at,
            "PLAYING" if state == "playing" else "PAUSED",
            min(round(position * 1000), track.duration_ms),
        )
        if report.get("confirmed") is True and (
            _confirmed_position is None
            or _confirmed_position.playback is not playback
            or observed_at > _confirmed_position.observed_at
        ):
            _confirmed_position = EchoPosition(playback, index, *sample)

        # MA still owns its starting item. Do not send the later track's
        # elapsed time back to MA as though the original stream were playing.
        if index == playback.start_index and (
            _observation is None or observed_at > _observation[0]
        ):
            _observation = sample


def has_active_session() -> bool:
    """Check whether the add-on still owns a native queue, even during Pause."""
    # Silence or a missing position is normal during a launch or a long pause.
    # Check the same snapshot and deadline used by Alexa callbacks under the
    # same lock. Polling must never extend the life of an abandoned queue.
    with _state_lock:
        return _playback is not None and monotonic() < _playback.expires_at


def playback_observation() -> dict[str, object]:
    """Return MA's native group report without consulting the custom skill."""
    with _state_lock:
        if _playback is None or monotonic() >= _playback.expires_at or not _observation:
            return {"current": False}

        observed_at, activity, offset = _observation
        return {
            "current": True,
            "activity": activity,
            "offsetMs": offset,
            "observedAt": observed_at,
            "ageSeconds": max(0.0, time() - observed_at),
        }


def _retire(playback: Playback, replaced: bool) -> None:
    """Record the retired identity while the caller holds the playback lock."""
    global _retired_queue
    _retired_queue = RetiredQueue(
        playback.alexa_queue_id,
        playback.content_id,
        _owner,
        playback.expires_at,
        replaced,
    )


def stop_playback(observed_at: object) -> bool:
    """Retire playback after a confirmed Stop or an idle MA queue."""
    global _playback, _search_deadline, _observation, _latest_stop_at
    now = time()
    if (
        type(observed_at) not in (int, float)
        or not isfinite(observed_at)
        or not now - 30 <= observed_at <= now + 2
    ):
        return False

    with _state_lock:
        playback = _playback
        # Alexa history can arrive after another seek or launch. A Stop from
        # before this session must not cancel the newer request.
        if playback is None or observed_at < max(_launch_started_at, _initiated_at):
            return False

        _latest_stop_at = observed_at
        _retire(playback, replaced=False)
        _playback = None
        _search_deadline = 0.0
        _observation = None
        # Wake an in-flight launch so MA learns the start was cancelled.
        _initiated.set()
        return True


def _https(url: object) -> str:
    """Accept only absolute HTTPS URLs without embedded credentials."""
    if not isinstance(url, str):
        return ""
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        return ""
    return url


async def _queue_items(queue_id: str) -> list[dict[str, Any]]:
    """Read the real queue with the app's existing authenticated MA connection."""
    server_url = get_env_secret("MA_API_URL")
    token = get_env_secret("MA_API_TOKEN")
    if not server_url or not token:
        raise ValueError("Music Assistant control API access is required.")

    # MA waits up to 10 seconds for /ma/push-url. Leave time for the webhook
    # and return decisively if a read fails. This connection sends no MA commands.
    async with asyncio.timeout(5):
        async with (
            aiohttp.ClientSession() as session,
            MusicAssistantClient(server_url, session, token=token) as client,
        ):
            queue = await client.send_command("player_queues/get", queue_id=queue_id)
            current_index = (
                queue.get("current_index") if isinstance(queue, dict) else None
            )
            offset = max(0, current_index - 1) if isinstance(current_index, int) else 0
            return await client.send_command(
                "player_queues/items",
                queue_id=queue_id,
                limit=QUEUE_PAGE_SIZE,
                offset=offset,
            )


def _item_url(item_id: str, stream_url: str, stream_path: re.Match[str]) -> str:
    """Address one queue item with the session and player from MA's push."""
    source = urlsplit(stream_url)
    session_id, queue_id, _, protocol_player = stream_path.groups()
    path = (
        source.path[: stream_path.start()]
        + f"/single/{session_id}/{queue_id}/{quote(item_id, safe='')}/{protocol_player}"
    )
    return urlunsplit(source._replace(path=path))


def _track(
    raw_item: Mapping[str, object],
    stream_url: str,
    stream_path: re.Match[str],
    image_url: str | None,
    pushed_title: object = None,
) -> Track | None:
    """Build a finite MP3 stream from a known item in the same MA session."""
    item_id = raw_item.get("queue_item_id")
    duration = raw_item.get("duration")
    if (
        not isinstance(item_id, str)
        or not item_id
        or not isinstance(duration, (int, float))
        or not 0 < duration < 86400
        or raw_item.get("available") is False
    ):
        return None

    # Alexa plays items independently. Keep MA's session and protocol IDs
    # from the pushed URL and address this item through MA's /single route.
    audio_url = _item_url(item_id, stream_url, stream_path)
    media = obj(raw_item.get("media_item"))
    # The current item's push carries the same title MA publishes to HA.
    # For upcoming items, MA's PlayerMedia adds the version to the base
    # library title. Keep that qualifier when we supply the metadata ourselves.
    title = media.get("name")
    version = media.get("version")
    if isinstance(pushed_title, str) and pushed_title:
        title = pushed_title
    elif isinstance(title, str) and title and isinstance(version, str) and version:
        title = f"{title} ({version})"
    artists = media.get("artists")
    artist_names = (
        tuple(
            name
            for artist in artists
            if isinstance(name := obj(artist).get("name"), str)
        )
        if isinstance(artists, list)
        else ()
    )
    image = obj(raw_item.get("image"))
    artwork = _https(image_url) or (
        _https(image.get("path")) if image.get("remotely_accessible") else ""
    )

    return Track(
        item_id,
        str(title or raw_item.get("name") or "Unknown track"),
        audio_url,
        artwork,
        round(duration * 1_000),
        artist_names,
    )


def _snapshot(
    payload: Mapping[str, object], stream_url: str, image_url: str | None
) -> Playback:
    """Anchor the snapshot to the item MA actually asked the group to play."""
    path = QUEUE_PATH.search(urlsplit(stream_url).path)
    if not _https(stream_url) or path is None:
        raise ValueError("Expected a public Music Assistant queue MP3 URL.")
    _, queue_id, start_item, _ = path.groups()
    if queue_id != payload.get("playerId"):
        raise ValueError("The pushed stream belongs to a different queue.")

    tracks = tuple(
        track
        for item in asyncio.run(_queue_items(queue_id))
        if (
            track := _track(
                item,
                stream_url,
                path,
                image_url if item.get("queue_item_id") == start_item else None,
                payload.get("title")
                if item.get("queue_item_id") == start_item
                else None,
            )
        )
        is not None
    )
    index = next(
        (i for i, track in enumerate(tracks) if track.item_id == start_item), None
    )
    if index is None:
        raise ValueError("The requested item is absent or cannot be played as a track.")
    return Playback(
        uuid4().hex, tracks, index, monotonic() + SNAPSHOT_LIFETIME, path[1]
    )


def _dispatch() -> None:
    """Ask the existing HA automation to launch the opted-in Alexa group."""
    # The request carries no command or target. The local automation owns
    # both, so the webhook grants exactly one preconfigured Alexa action.
    request = Request(
        f"http://homeassistant:8123/api/webhook/{_webhook_id()}",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with build_opener(_NoRedirects()).open(request, timeout=3) as response:
        if response.status != 200:
            raise OSError("Home Assistant did not acknowledge the handoff.")


async def _play_replacement(
    queue_id: str,
    item_id: str,
    seek_position: int | None = None,
    seek_from_item: str | None = None,
) -> None:
    """Ask the current MA queue to release its stream and play a specific item."""
    server_url = get_env_secret("MA_API_URL")
    token = get_env_secret("MA_API_TOKEN")
    if not server_url or not token:
        raise ValueError("Music Assistant control API access is required.")

    async with (
        aiohttp.ClientSession() as session,
        MusicAssistantClient(server_url, session, token=token) as client,
    ):
        queue = await client.send_command("player_queues/get", queue_id=queue_id)
        queue = obj(queue)
        if queue.get("state") not in ("playing", "paused"):
            raise ValueError("The Music Assistant queue already stopped.")

        if seek_position is not None:
            # MA can report either the confirmed track or the preceding item
            # from this snapshot. An unrelated current item superseded the seek.
            current = obj(queue.get("current_item")).get("queue_item_id")
            if current is None or current not in (item_id, seek_from_item):
                raise ValueError("The Music Assistant queue already changed tracks.")
            await client.send_command(
                "player_queues/play_index",
                queue_id=queue_id,
                index=item_id,
                seek_position=seek_position,
                fade_in=False,
            )
            return

        # Use Alexa's requested item, since Alexa may have played further into
        # the snapshot than MA's reported position.
        await client.send_command(
            "player_queues/play_index", queue_id=queue_id, index=item_id
        )


def _accept_skip_push(payload: Mapping[str, object], stream_url: str) -> bool | None:
    """Match a replacement stream push, or return None for an ordinary launch."""
    global _playback, _search_deadline, _initiated_at, _observation, _skip_request
    path = QUEUE_PATH.search(urlsplit(stream_url).path)
    if not _https(stream_url) or path is None or path[2] != payload.get("playerId"):
        return None

    with _state_lock:
        request = _skip_request
        now = monotonic()
        if (
            request is None
            or path[3] != request.item_id
            or now >= request.deadline + SKIP_LATE_PUSH_SECONDS
        ):
            return None

        if _playback is not request.before:
            if _playback is None or _playback.content_id != request.before.content_id:
                # The queue was replaced before the skip could take effect.
                return False
            if _playback.stream_session == path[1]:
                return True

            # The matching skip already completed. A dashboard seek in its
            # track has the same item ID but an entirely new MA stream session.
            # Treat it as a new launch rather than a duplicate of the skip.
            _skip_request = None
            return None
        if now >= request.deadline or path[1] == request.before.stream_session:
            return False

        # Preserve the Alexa queue and its metadata. MA rotated the stream
        # session, so every item URL and stream ID in that queue needs updating.
        tracks = [
            replace(track, audio_url=_item_url(track.item_id, stream_url, path))
            for track in request.before.tracks
        ]
        index = next(i for i, track in enumerate(tracks) if track.item_id == path[3])
        if request.replacement_id:
            # Alexa received GetNextItem and expects a distinct queue item.
            # The old stream is gone, but the underlying MA track is the same.
            tracks[index] = replace(
                tracks[index], replacement_id=request.replacement_id
            )
        _playback = replace(
            request.before,
            tracks=tuple(tracks),
            start_index=index,
            stream_session=path[1],
            expires_at=now + SNAPSHOT_LIFETIME,
            seek_position=request.seek_position,
        )
        _search_deadline = 0.0
        _initiated_at = time()
        _observation = None
        return True


def _replace_group_item(
    directive: Mapping[str, object],
    before: Playback,
    item_id: str,
    seek_position: int | None = None,
) -> dict[str, Any]:
    """Replace the stream while keeping Alexa's current queue open."""
    global _skip_request
    started = monotonic()
    callback_id = obj(directive.get("header")).get("messageId")
    request = SkipRequest(
        before,
        item_id,
        started + SKIP_BUDGET_SECONDS,
        replacement_id=uuid4().hex if seek_position is not None else "",
        seek_position=seek_position or 0,
        callback_id=callback_id if isinstance(callback_id, str) else None,
    )
    with _state_lock:
        prior = _skip_request
        if (
            callback_id
            and prior is not None
            and callback_id == prior.callback_id
            and prior.before is not before
            and before.tracks[before.start_index].item_id == item_id
        ):
            # Alexa can retry a signed button press after MA has adopted it.
            # The current snapshot already contains the requested replacement.
            return handle_playback(directive, before)

        if (
            _playback is not before
            or not _initiated.is_set()
            or (
                _skip_request is not None
                and _skip_request.before is before
                and started < _skip_request.deadline + SKIP_LATE_PUSH_SECONDS
            )
        ):
            return error("INTERNAL_ERROR", "The queue is already changing.")
        _skip_request = request

    async def replace_stream() -> None:
        """Keep the MA control call within the Alexa response budget."""
        async with asyncio.timeout(max(0, request.deadline - monotonic())):
            if seek_position is None:
                await _play_replacement(_player(), item_id)
            elif before.tracks[before.start_index].item_id != item_id:
                await _play_replacement(
                    _player(),
                    item_id,
                    seek_position,
                    before.tracks[before.start_index].item_id,
                )
            else:
                await _play_replacement(_player(), item_id, seek_position)

    # MA pushes the new URL before acknowledging play_index. Its request must
    # be able to enter launch() and acquire _state_lock independently.
    try:
        asyncio.run(replace_stream())
    except (
        OSError,
        ValueError,
        aiohttp.ClientError,
        CannotConnect,
        ConnectionFailed,
        InvalidServerVersion,
        MusicAssistantError,
    ) as exc:
        logger.warning("Alexa track change control call ended (%s)", type(exc).__name__)

    with _state_lock:
        after = _playback
        if (
            after is None
            or after is before
            or after.content_id != before.content_id
            or after.tracks[after.start_index].item_id != item_id
        ):
            return error(
                "INTERNAL_ERROR", "Music Assistant could not start the requested track."
            )

        if seek_position is not None:
            logger.info("Alexa group seek prepared in %.2fs", monotonic() - started)
            return continued_item(after)
        logger.info("Alexa track change prepared in %.2fs", monotonic() - started)
        return handle_playback(directive, after)


def _seek_reply(message_id: object, playback: Playback) -> dict[str, Any] | None:
    """Replay an Alexa retry while the corresponding replacement remains current."""
    if isinstance(message_id, str) and (previous := _seek_callbacks.get(message_id)):
        if previous.result_session == playback.stream_session and previous.result:
            return previous.result
        return error("INTERNAL_ERROR", "This seek is pending or was superseded.")
    return None


def _seek_next(
    directive: Mapping[str, object], playback: Playback
) -> dict[str, Any] | None:
    """Consume a reserved seek only from an explicit Next on the current item."""
    message_id = obj(directive.get("header")).get("messageId")
    reference = obj(obj(directive.get("payload")).get("currentItemReference"))
    with _state_lock:
        if (reply := _seek_reply(message_id, playback)) is not None:
            return reply

        seek = _seek_request
        if seek is None or seek.before is not playback:
            return None
        if monotonic() >= seek.deadline:
            # A delayed response to HA's command must not advance to another
            # item. After the callback window closes, normal Next can resume.
            if monotonic() < seek.deadline + SKIP_BUDGET_SECONDS:
                return error("INTERNAL_ERROR", "The seek request expired.")
            return None
        if not isinstance(message_id, str) or not message_id or seek.message_id:
            return error("INTERNAL_ERROR", "The seek is in progress.")

        track = playback.tracks[seek.index]
        if reference.get("id") != track.alexa_item_id:
            # A transition raced the dashboard click. Consuming the callback
            # as an ordinary Next would advance a different song.
            seek.result = error(
                "ITEM_NOT_FOUND", "The group changed tracks before seeking."
            )
            seek.complete.set()
            return seek.result

        seek.message_id = message_id
        if len(_seek_callbacks) == SEEK_CALLBACK_HISTORY:
            _seek_callbacks.pop(next(iter(_seek_callbacks)))
        _seek_callbacks[message_id] = seek

    # MA sends a new stream URL back to this worker while the callback waits.
    # Publishing the claim before releasing the lock prevents double seeks.
    try:
        answer = _replace_group_item(directive, playback, track.item_id, seek.position)
        with _state_lock:
            seek.result = answer
            if _playback and "item" in answer["payload"]:
                seek.result_session = _playback.stream_session
        return answer
    finally:
        seek.complete.set()


def launch(
    payload: Mapping[str, object], stream_url: str, image_url: str | None
) -> bool:
    """Stage the queue, then accept the start only after Alexa requests audio."""
    global _playback, _search_deadline, _owner, _initiated_at, _observation
    global _launch_started_at
    started_at = time()
    deadline = monotonic() + START_BUDGET_SECONDS
    with _launch_lock:
        adopted = _accept_skip_push(payload, stream_url)
        if adopted is not None:
            return adopted

        try:
            playback = _snapshot(payload, stream_url, image_url)
        except (
            ValueError,
            OSError,
            aiohttp.ClientError,
            CannotConnect,
            ConnectionFailed,
            InvalidServerVersion,
            MusicAssistantError,
        ) as exc:
            logger.warning("Native queue preparation failed (%s)", type(exc).__name__)
            return False

        with _state_lock:
            if started_at < _latest_stop_at:
                return False
            before = _playback
            if before is not None:
                _retire(before, replaced=True)
            if (
                before is not None
                and before.tracks[before.start_index].item_id
                == playback.tracks[playback.start_index].item_id
            ):
                # Amazon receives a content ID in its playback history. Keep
                # it stable when the same queue item restarts, including a
                # seek back to its beginning. The new queue ID isolates
                # callbacks from the replacement stream.
                playback = replace(
                    playback,
                    content_id=before.content_id,
                    queue_id=playback.content_id,
                )
            _playback = playback
            _launch_started_at = started_at
            _search_deadline = deadline
            _owner = ""
            _initiated_at = 0.0
            _observation = None
            _initiated.clear()
        try:
            _dispatch()
        except (OSError, URLError) as exc:
            # HA can dispatch the command before the HTTP request times out.
            # Only a matching Alexa callback can settle an ambiguous result.
            logger.warning("Native queue dispatch failed (%s)", type(exc).__name__)

        _initiated.wait(timeout=max(0, deadline - monotonic()))
        with _state_lock:
            if _playback is not playback:
                return False
            if _initiated.is_set():
                return True

            # No valid Initiate arrived. Invalidate the pending ID while holding
            # the callback lock so a late request cannot start this queue.
            _playback = None
        logger.warning("Alexa did not initiate the native queue")
        return False


def handle_directive(directive: Mapping[str, object]) -> dict[str, Any]:
    """Resolve the short-lived launch alias and limit callbacks to its account."""
    global _owner, _initiated_at
    payload = obj(directive.get("payload"))
    header = obj(directive.get("header"))
    user = user_id(payload)
    operation = header.get("namespace"), header.get("name")
    next_item = operation == (AUDIO_QUEUE, "GetNextItem")
    previous_item = operation == (AUDIO_QUEUE, "GetPreviousItem")
    explicit_next = next_item and payload.get("isUserInitiated") is True
    with _state_lock:
        retired = _retired_queue
        if retired and operation == (AUDIO_QUEUE, "GetNextItem"):
            reference = obj(payload.get("currentItemReference"))
            if (
                user
                and user == retired.owner
                and monotonic() < retired.expires_at
                and reference.get("contentId") == retired.content_id
                and reference.get("queueId", retired.content_id) == retired.playback_id
            ):
                return queue_finished()

        playback = _playback
        if playback is None or not user or monotonic() >= playback.expires_at:
            return error("CONTENT_NOT_FOUND", "There is no active dashboard queue.")

        if operation == (SEARCH, "GetPlayableContent"):
            phrase = _option("dashboard_music_handoff_phrase")
            entity = _option("dashboard_music_handoff_entity")
            if (
                monotonic() >= _search_deadline
                or (_owner and _owner != user)
                or not is_handoff(payload, entity, phrase)
            ):
                return error(
                    "CONTENT_NOT_FOUND", "There is no matching dashboard launch."
                )
            # The first signed search for this launch binds its UUID to an
            # Alexa account. Later searches can retry only from that account.
            _owner = user
            logger.info("Alexa resolved the native queue handoff")
            # Alexa displays the catalog playlist name. The content ID still
            # identifies this launch so only the selected MA queue can play.
            return resolved(playback, phrase or "Dashboard Music")

        if _owner != user:
            return error("CONTENT_NOT_FOUND", "There is no active dashboard queue.")

        # Alexa retries a seek using the pre-seek item ID. Check for a retry
        # before validating that reference against the replacement item.
        if explicit_next and (reply := _seek_reply(header.get("messageId"), playback)):
            return reply

        if (header.get("namespace"), header.get("name")) == (
            PLAYBACK,
            "Initiate",
        ) and payload.get("contentId") == playback.content_id:
            if not _initiated.is_set() and monotonic() >= _search_deadline:
                return error("CONTENT_NOT_FOUND", "The dashboard launch expired.")
            response = handle_playback(directive, playback)
            if (
                retired
                and retired.replaced
                and retired.owner == user
                and retired.playback_id != playback.alexa_queue_id
                and monotonic() < retired.expires_at
            ):
                response["payload"]["playbackMethod"]["queueIdsToDeactivate"] = [
                    retired.playback_id
                ]
            if not _initiated.is_set():
                _initiated_at = time()
            _initiated.set()
            logger.info(
                "Alexa initiated the native queue with %d items", len(playback.tracks)
            )
            return response

    answer = handle_playback(directive, playback)
    if previous_item:
        item_id = obj(obj(answer.get("payload")).get("item")).get("id")
        index = playback.index_for_item(item_id)
        if index is not None:
            return _replace_group_item(
                directive, playback, playback.tracks[index].item_id
            )
        return answer

    if explicit_next:
        item_id = obj(obj(answer.get("payload")).get("item")).get("id")
        index = playback.index_for_item(item_id)
        if index is None or index == playback.start_index:
            return answer
        seek_answer = _seek_next(directive, playback)
        return (
            seek_answer
            if seek_answer is not None
            else _replace_group_item(
                directive, playback, playback.tracks[index].item_id
            )
        )
    if next_item:
        return _prefetch_response(
            answer, playback, obj(payload.get("currentItemReference"))
        )
    return answer
