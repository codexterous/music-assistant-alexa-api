"""Serve a fixed two-track Alexa Music queue for the private Whole Home proof."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import uuid4

CONTENT_ID = "dashboard-music-speaker-check"
SEARCH = "Alexa.Media.Search"
PLAYBACK = "Alexa.Media.Playback"
AUDIO_QUEUE = "Alexa.Audio.PlayQueue"
MEDIA_QUEUE = "Alexa.Media.PlayQueue"


@dataclass(frozen=True)
class DemoTrack:
    """Describe one finite audio fixture and its matching display metadata."""

    title: str
    audio_url: str
    artwork_url: str
    duration_ms: int

    def queue_item(self, index: int, track_count: int) -> dict[str, object]:
        """Build the item Alexa buffers and presents in its native player."""
        # Alexa may cache this descriptor while the previous item plays.
        expires: datetime = datetime.now(UTC) + timedelta(hours=1)
        valid_until: str = expires.strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "id": str(index),
            "playbackInfo": {"type": "DEFAULT"},
            "metadata": {
                "type": "TRACK",
                "name": _spoken_name(self.title),
                "authors": [{"name": _spoken_name("Dashboard Music")}],
                "art": {
                    "sources": [
                        {
                            "url": self.artwork_url,
                            "widthPixels": 512,
                            "heightPixels": 512,
                        }
                    ]
                },
            },
            "durationInMilliseconds": self.duration_ms,
            "controls": [
                {"type": "COMMAND", "name": "NEXT", "enabled": index + 1 < track_count},
                {"type": "COMMAND", "name": "PREVIOUS", "enabled": index > 0},
            ],
            "stream": {
                "id": f"{CONTENT_ID}-{index}",
                "uri": self.audio_url,
                "offsetInMilliseconds": 0,
                "validUntil": valid_until,
            },
        }


def _object(value: object) -> Mapping[str, object]:
    """Narrow an optional nested JSON field to an object."""
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _spoken_name(text: str) -> dict[str, object]:
    """Provide the separate spoken and display strings Alexa expects."""
    return {"speech": {"type": "PLAIN_TEXT", "text": text}, "display": text}


def _event(namespace: str, name: str, payload: dict[str, object]) -> dict[str, Any]:
    """Create the Music Skill event envelope with a unique response message ID."""
    return {
        "header": {
            "namespace": namespace,
            "name": name,
            "messageId": str(uuid4()),
            "payloadVersion": "1.0",
        },
        "payload": payload,
    }


def _error(error_type: str, message: str) -> dict[str, Any]:
    """Report a failed media operation using the native skill error contract."""
    return _event(
        "Alexa.Media", "ErrorResponse", {"type": error_type, "message": message}
    )


def handle_directive(
    directive: Mapping[str, object],
    tracks: tuple[DemoTrack, DemoTrack],
) -> dict[str, Any]:
    """Resolve the test phrase or answer a queue callback from the trusted host."""
    header: Mapping[str, object] = _object(directive.get("header"))
    namespace: object = header.get("namespace")
    name: object = header.get("name")
    payload: Mapping[str, object] = _object(directive.get("payload"))

    if (namespace, name) == (SEARCH, "GetPlayableContent"):
        selection: Mapping[str, object] = _object(payload.get("selectionCriteria"))
        attributes: object = selection.get("attributes")
        if isinstance(attributes, list) and any(
            str(_object(attribute).get("value", "")).strip().casefold()
            == "speaker check"
            for attribute in attributes
        ):
            return _event(
                SEARCH,
                "GetPlayableContent.Response",
                {
                    "content": {
                        "id": CONTENT_ID,
                        "metadata": {
                            "type": "PLAYLIST",
                            "name": _spoken_name("Speaker check"),
                        },
                    },
                },
            )
        return _error(
            "CONTENT_NOT_FOUND", "Dashboard Music only serves the speaker check."
        )

    if (namespace, name) == (PLAYBACK, "Initiate"):
        if payload.get("contentId") != CONTENT_ID:
            return _error(
                "CONTENT_NOT_FOUND", "The requested test queue does not exist."
            )
        return _event(
            PLAYBACK,
            "Initiate.Response",
            {
                "playbackMethod": {
                    "type": "ALEXA_AUDIO_PLAYER_QUEUE",
                    "id": str(uuid4()),
                    "controls": [],
                    "firstItem": tracks[0].queue_item(0, len(tracks)),
                },
            },
        )

    if (namespace, name) not in (
        (AUDIO_QUEUE, "GetNextItem"),
        (AUDIO_QUEUE, "GetPreviousItem"),
        (MEDIA_QUEUE, "GetView"),
    ):
        return _error(
            "INVALID_DIRECTIVE", "Dashboard Music does not handle this directive."
        )

    # Transport requests carry the item reference directly. The queue screen's
    # GetView request wraps the same fields in a namespaced value object.
    reference: Mapping[str, object] = _object(payload.get("currentItemReference"))
    if namespace == MEDIA_QUEUE:
        reference = _object(reference.get("value"))
    item_id: object = reference.get("id")
    if reference.get("contentId") != CONTENT_ID or item_id not in ("0", "1"):
        return _error(
            "ITEM_NOT_FOUND", "The current track is outside the speaker check."
        )
    index: int = 0 if item_id == "0" else 1

    # Alexa can fetch Next while the current track plays. Derive the answer from
    # its reference so retries and speculative requests never advance shared state.
    if name == "GetNextItem":
        next_index: int = index + 1
        if next_index == len(tracks):
            return _event(
                AUDIO_QUEUE, "GetNextItem.Response", {"isQueueFinished": True}
            )
        return _event(
            AUDIO_QUEUE,
            "GetNextItem.Response",
            {
                "isQueueFinished": False,
                "item": tracks[next_index].queue_item(next_index, len(tracks)),
            },
        )

    if name == "GetPreviousItem":
        if index == 0:
            return _error(
                "ITEM_NOT_FOUND", "This is the first track in the speaker check."
            )
        return _event(
            AUDIO_QUEUE,
            "GetPreviousItem.Response",
            {
                "item": tracks[0].queue_item(0, len(tracks)),
            },
        )

    return _event(
        AUDIO_QUEUE,
        "GetView.Response",
        {
            "queueControls": [],
            "items": [
                track.queue_item(i, len(tracks)) for i, track in enumerate(tracks)
            ],
        },
    )
