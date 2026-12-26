"""HTTP boundary for the private Dashboard Music development skill."""

import os
from urllib.parse import urlsplit

from ask_sdk_webservice_support.verifier import RequestVerifier, VerificationException
from dashboard_music_queue import DemoTrack, handle_directive
from flask import Blueprint, Response, jsonify, request

# A public proxy may preserve or strip its mount prefix. Keep both exact paths
# tied to the signed native handler and keep all custom-skill paths independent.
MUSIC_SKILL_PATHS = ("/dashboard-music", "/ma-alexa-skill/dashboard-music")
music_skill = Blueprint("dashboard_music", __name__)
_request_verifier = RequestVerifier()


def _demo_tracks() -> tuple[DemoTrack, DemoTrack] | None:
    """Resolve the fixed fixtures from the deployment's configured HTTPS base."""
    base: str = os.environ.get("DASHBOARD_MUSIC_FIXTURE_BASE", "").strip().rstrip("/")
    try:
        url = urlsplit(base)
    except ValueError:
        return None
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
    ):
        return None

    return (
        DemoTrack(
            "Speaker check one", f"{base}/first.mp3", f"{base}/first.png", 36_050
        ),
        DemoTrack(
            "Speaker check two", f"{base}/second.mp3", f"{base}/second.png", 47_050
        ),
    )


def _handle_signed_directive() -> Response:
    """Verify Alexa's signature before passing the intact directive to the queue."""
    tracks: tuple[DemoTrack, DemoTrack] | None = _demo_tracks()
    if tracks is None:
        return Response("Dashboard Music is disabled.", status=404)

    # Music Skill envelopes omit the custom SDK's request.timestamp. The
    # verifier still checks the Amazon certificate and the signature over the
    # original UTF-8 bytes. These callbacks read fixed fixtures without touching
    # Music Assistant or issuing commands, so repeated directives are harmless.
    request.max_content_length = 64 * 1024
    try:
        body: str = request.get_data().decode("utf-8")
        _request_verifier.verify(request.headers, body, None)
    except (UnicodeDecodeError, VerificationException):
        return Response("Invalid Alexa signature.", status=403)

    directive = request.get_json(silent=True)
    if not isinstance(directive, dict):
        return Response("Invalid Alexa Music directive.", status=400)
    return jsonify(handle_directive(directive, tracks))


for path in MUSIC_SKILL_PATHS:
    music_skill.add_url_rule(path, view_func=_handle_signed_directive, methods=["POST"])
