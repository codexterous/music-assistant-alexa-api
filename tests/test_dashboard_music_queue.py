"""Offline contract checks for the private Dashboard Music playback proof."""

import unittest

from dashboard_music_queue import DemoTrack, handle_directive

TRACKS: tuple[DemoTrack, DemoTrack] = (
    DemoTrack(
        title="First test track",
        audio_url="https://example.test/first.mp3",
        artwork_url="https://example.test/first.png",
        duration_ms=36_000,
    ),
    DemoTrack(
        title="Second test track",
        audio_url="https://example.test/second.mp3",
        artwork_url="https://example.test/second.png",
        duration_ms=47_000,
    ),
)


def request(namespace: str, name: str, payload: dict[str, object]) -> dict[str, object]:
    """Build the top-level directive envelope Amazon Music Skills receive."""
    return {
        "header": {"namespace": namespace, "name": name, "payloadVersion": "1.0"},
        "payload": payload,
    }


class NativeQueueTest(unittest.TestCase):
    """Exercise Amazon's native search, launch, queue, and transport callbacks."""

    def test_next_uses_the_echoed_track_reference_for_every_request(self) -> None:
        """
        Alexa can prefetch or retry Next before hearing the second track.
        The same reference must always return the same track, art, and duration.
        """
        search = handle_directive(
            request(
                "Alexa.Media.Search",
                "GetPlayableContent",
                {
                    "selectionCriteria": {"attributes": [{"value": "speaker check"}]},
                },
            ),
            TRACKS,
        )
        content_id = search["payload"]["content"]["id"]
        started = handle_directive(
            request("Alexa.Media.Playback", "Initiate", {"contentId": content_id}),
            TRACKS,
        )
        queue = started["payload"]["playbackMethod"]
        first = queue["firstItem"]
        self.assertEqual(first["durationInMilliseconds"], TRACKS[0].duration_ms)
        self.assertEqual(first["stream"]["uri"], TRACKS[0].audio_url)

        reference = {"contentId": content_id, "queueId": queue["id"], "id": first["id"]}
        get_next = request(
            "Alexa.Audio.PlayQueue",
            "GetNextItem",
            {
                "currentItemReference": reference,
            },
        )
        next_track = handle_directive(get_next, TRACKS)["payload"]["item"]
        repeated = handle_directive(get_next, TRACKS)["payload"]["item"]
        self.assertEqual(next_track["id"], repeated["id"])
        self.assertEqual(next_track["stream"]["uri"], TRACKS[1].audio_url)
        self.assertEqual(next_track["durationInMilliseconds"], TRACKS[1].duration_ms)
        self.assertEqual(
            next_track["metadata"]["art"]["sources"][0]["url"],
            TRACKS[1].artwork_url,
        )

        reference["id"] = next_track["id"]
        self.assertEqual(
            handle_directive(get_next, TRACKS)["payload"],
            {"isQueueFinished": True},
        )

    def test_now_playing_view_accepts_alexas_wrapped_track_reference(self) -> None:
        """
        The native queue screen sends a wrapped item reference. Return both
        tracks with distinct metadata in the Audio.PlayQueue response namespace
        Alexa expects for its screen, even when the request uses Media.PlayQueue.
        """
        response = handle_directive(
            request(
                "Alexa.Media.PlayQueue",
                "GetView",
                {
                    "currentItemReference": {
                        "namespace": "Alexa.Audio.PlayQueue",
                        "name": "item",
                        "value": {
                            "contentId": "dashboard-music-speaker-check",
                            "queueId": "test-queue",
                            "id": "1",
                        },
                    },
                },
            ),
            TRACKS,
        )

        self.assertEqual(response["header"]["namespace"], "Alexa.Audio.PlayQueue")
        self.assertEqual(response["header"]["name"], "GetView.Response")
        self.assertEqual(
            [
                item["metadata"]["name"]["display"]
                for item in response["payload"]["items"]
            ],
            [track.title for track in TRACKS],
        )

    def test_unrelated_search_does_not_capture_another_music_request(self) -> None:
        """
        Only the pilot phrase should resolve to the two fixture tracks.
        An unrelated artist request must leave the caller free to try another skill.
        """
        response = handle_directive(
            request(
                "Alexa.Media.Search",
                "GetPlayableContent",
                {
                    "selectionCriteria": {
                        "attributes": [{"value": "my favorite artist"}]
                    },
                },
            ),
            TRACKS,
        )

        self.assertEqual(response["header"]["name"], "ErrorResponse")
        self.assertEqual(response["payload"]["type"], "CONTENT_NOT_FOUND")
