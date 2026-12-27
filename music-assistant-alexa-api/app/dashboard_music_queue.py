"""Serve Music Assistant tracks through the native Alexa Music queue."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, cast
from uuid import uuid4

SEARCH = "Alexa.Media.Search"
PLAYBACK = "Alexa.Media.Playback"
AUDIO_QUEUE = "Alexa.Audio.PlayQueue"
MEDIA_QUEUE = "Alexa.Media.PlayQueue"
# Alexa may cache this descriptor before requesting the track.
ITEM_CACHE_SECONDS = 3600


@dataclass(frozen=True)
class Track:
    """Describe one queue item and the HTTPS URLs Alexa uses to present it."""

    item_id: str
    title: str
    audio_url: str
    artwork_url: str
    duration_ms: int
    artists: tuple[str, ...]
    replacement_id: str = ""

    @property
    def alexa_item_id(self) -> str:
        """Identify this item in Alexa while preserving MA's queue item ID."""
        return self.replacement_id or self.item_id

    def queue_item(
        self, stream_session: str, index: int, count: int, expires: datetime
    ) -> dict[str, object]:
        """Build the item Alexa can buffer before it finishes the prior track."""
        metadata: dict[str, object] = {
            "type": "TRACK",
            "name": _spoken_name(self.title),
            "authors": [{"name": _spoken_name(artist)} for artist in self.artists],
            "art": _art(self.artwork_url),
        }
        return {
            "id": self.alexa_item_id,
            "playbackInfo": {"type": "DEFAULT"},
            "metadata": metadata,
            "durationInMilliseconds": self.duration_ms,
            "controls": [
                {"type": "COMMAND", "name": "NEXT", "enabled": index + 1 < count},
                {"type": "COMMAND", "name": "PREVIOUS", "enabled": index > 0},
            ],
            "rules": {"feedbackEnabled": False},
            "stream": {
                "id": f"{stream_session}-{self.item_id}",
                "uri": self.audio_url,
                # MA already starts the sound at the requested track position.
                # Alexa's offset seeks within that stream, so using MA's
                # elapsed time here would apply the seek again.
                "offsetInMilliseconds": 0,
                "validUntil": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        }


@dataclass(frozen=True)
class Playback:
    """Keep the item order and start position stable for Alexa's callbacks."""

    content_id: str
    tracks: tuple[Track, ...]
    start_index: int
    expires_at: float
    stream_session: str = ""
    queue_id: str = ""
    seek_position: int = 0

    @property
    def alexa_queue_id(self) -> str:
        """Identify one Alexa playback of reusable content."""
        return self.queue_id or self.content_id

    def index_for_item(self, reference: object) -> int | None:
        """Find the track identified by Alexa's item reference."""
        return next(
            (
                index
                for index, track in enumerate(self.tracks)
                if track.alexa_item_id == reference
            ),
            None,
        )

    def item(self, index: int) -> dict[str, object]:
        """Describe a track at its position in this playback snapshot."""
        # GetItem can renew the descriptor while this snapshot is still
        # current. Never advertise a descriptor beyond the snapshot's life.
        remaining = min(ITEM_CACHE_SECONDS, max(0, self.expires_at - monotonic()))
        expires = datetime.now(UTC) + timedelta(seconds=remaining)
        return self.tracks[index].queue_item(
            self.stream_session or self.content_id, index, len(self.tracks), expires
        )


def obj(value: object) -> Mapping[str, object]:
    """Narrow an optional nested JSON field to an object."""
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _art(url: str) -> dict[str, object]:
    """Supply Alexa's required art object even if MA has no public artwork."""
    return {"sources": [{"url": url}] if url else []}


def _spoken_name(text: str) -> dict[str, object]:
    """Supply both the spoken and display forms Alexa expects."""
    return {"speech": {"type": "PLAIN_TEXT", "text": text}, "display": text}


def _event(namespace: str, name: str, payload: dict[str, object]) -> dict[str, Any]:
    """Wrap the native Music Skill event with a unique response message ID."""
    return {
        "header": {
            "namespace": namespace,
            "name": name,
            "messageId": str(uuid4()),
            "payloadVersion": "1.0",
        },
        "payload": payload,
    }


def error(error_type: str, message: str) -> dict[str, Any]:
    """Report a failed media operation in the native skill format."""
    return _event(
        "Alexa.Media", "ErrorResponse", {"type": error_type, "message": message}
    )


def queue_finished() -> dict[str, Any]:
    """Tell Alexa that no more items are available for this playback."""
    return _event(AUDIO_QUEUE, "GetNextItem.Response", {"isQueueFinished": True})


def continued_item(playback: Playback) -> dict[str, Any]:
    """Return the current track's replacement stream in Alexa's active queue."""
    return _event(
        AUDIO_QUEUE,
        "GetNextItem.Response",
        {"isQueueFinished": False, "item": playback.item(playback.start_index)},
    )


def user_id(payload: Mapping[str, object]) -> str:
    """Get the Alexa account identifier signed into a native Music request."""
    user = obj(obj(payload.get("requestContext")).get("user")).get("id")
    return user if isinstance(user, str) else ""


def is_handoff(payload: Mapping[str, object], entity_id: str, phrase: str) -> bool:
    """Match a plain provider launch or the configured catalog alias."""
    selection = obj(payload.get("selectionCriteria"))
    attributes = selection.get("attributes")
    if not isinstance(attributes, list):
        return False
    # A device asking the selected provider to "play music" can omit a
    # particular album, artist or track. Accept only an empty selection or
    # a generic music category. The caller still requires a pending MA start.
    if all(
        obj(attribute).get("type") == "MEDIA_TYPE"
        and obj(attribute).get("value") in ("MUSIC", "TRACK")
        and not obj(attribute).get("entityId")
        for attribute in attributes
    ):
        return True

    for raw_attribute in attributes:
        attribute = obj(raw_attribute)
        # Catalog search includes scoped entity IDs, e.g. playlist.my-handoff.
        resolved_id = attribute.get("entityId")
        if entity_id and resolved_id in (entity_id, f"playlist.{entity_id}"):
            return True
        value = attribute.get("value")
        if (
            phrase
            and isinstance(value, str)
            and value.strip().casefold() == phrase.casefold()
        ):
            return True
    return False


def resolved(playback: Playback, name: str) -> dict[str, Any]:
    """Replace the launch alias with the specific Music Assistant snapshot ID."""
    return _event(
        SEARCH,
        "GetPlayableContent.Response",
        {
            "content": {
                "id": playback.content_id,
                "metadata": {
                    "type": "PLAYLIST",
                    "name": _spoken_name(name),
                    "art": _art(playback.tracks[playback.start_index].artwork_url),
                },
            }
        },
    )


def handle_playback(
    directive: Mapping[str, object], playback: Playback
) -> dict[str, Any]:
    """Answer transport requests by reference without advancing Music Assistant."""
    header = obj(directive.get("header"))
    namespace = header.get("namespace")
    name = header.get("name")
    payload = obj(directive.get("payload"))

    if (namespace, name) == (PLAYBACK, "Initiate"):
        if payload.get("contentId") != playback.content_id:
            return error("CONTENT_NOT_FOUND", "The requested queue expired.")
        return _event(
            PLAYBACK,
            "Initiate.Response",
            {
                "playbackMethod": {
                    "type": "ALEXA_AUDIO_PLAYER_QUEUE",
                    "id": playback.alexa_queue_id,
                    "controls": [],
                    "rules": {"feedback": {"type": "PREFERENCE", "enabled": False}},
                    "firstItem": playback.item(playback.start_index),
                }
            },
        )

    if (namespace, name) not in (
        (AUDIO_QUEUE, "GetNextItem"),
        (AUDIO_QUEUE, "GetPreviousItem"),
        (MEDIA_QUEUE, "GetView"),
        (MEDIA_QUEUE, "GetItem"),
    ):
        return error(
            "INVALID_DIRECTIVE", "Dashboard Music does not handle this directive."
        )

    # Media.PlayQueue wraps the reference that Audio.PlayQueue sends
    # directly. GetItem names a target track to refresh. GetView names the
    # playing track that anchors the display window.
    reference_field = (
        "targetItemReference" if name == "GetItem" else "currentItemReference"
    )
    reference = obj(payload.get(reference_field))
    if namespace == MEDIA_QUEUE:
        reference = obj(reference.get("value"))
    if reference.get("contentId") != playback.content_id:
        return error("ITEM_NOT_FOUND", "The current track is outside this queue.")
    # A seek can reuse the content ID in playback history, but creates a new
    # Alexa queue. A callback from the old playback must not advance the new one.
    reference_queue = reference.get("queueId")
    if reference_queue != playback.alexa_queue_id and (
        reference_queue or playback.queue_id
    ):
        return error("ITEM_NOT_FOUND", "The Alexa queue was replaced.")
    index = playback.index_for_item(reference.get("id"))
    if index is None:
        return error("ITEM_NOT_FOUND", "The current track is outside this queue.")

    if name == "GetItem":
        # Alexa's item response uses Audio.PlayQueue even though its request
        # arrives on Media.PlayQueue. Refreshing the item does not start MA.
        return _event(AUDIO_QUEUE, "GetItem.Response", {"item": playback.item(index)})

    # GetNextItem is also a prefetch request. Derive its result from the
    # reference so two requests for the same track return the same neighbor.
    if name == "GetNextItem":
        next_index = index + 1
        if next_index == len(playback.tracks):
            return queue_finished()
        return _event(
            AUDIO_QUEUE,
            "GetNextItem.Response",
            {"isQueueFinished": False, "item": playback.item(next_index)},
        )

    if name == "GetPreviousItem":
        if index == 0:
            return error("ITEM_NOT_FOUND", "This is the first track in the queue.")
        return _event(
            AUDIO_QUEUE, "GetPreviousItem.Response", {"item": playback.item(index - 1)}
        )

    # The Alexa app only needs a small window around the playing item.
    first = index
    last = min(index + 10, len(playback.tracks))
    return _event(
        AUDIO_QUEUE,
        "GetView.Response",
        {"queueControls": [], "items": [playback.item(i) for i in range(first, last)]},
    )
