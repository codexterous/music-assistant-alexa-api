"""Receive Amazon-signed Music Skill directives for speaker groups."""

from collections.abc import Iterator
from http.client import HTTPException, HTTPResponse
from secrets import compare_digest
from threading import BoundedSemaphore
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener
from uuid import uuid4

import dashboard_link
import dashboard_music
from app_settings import get_setting
from ask_sdk_webservice_support.verifier import RequestVerifier, VerificationException
from dashboard_music_queue import obj
from flask import Blueprint, Response, jsonify, redirect, request
from public_urls import public_base

# The proxy can strip its mount prefix. Both exact paths belong to the native
# handler, independently of the custom skill used by individual Echoes.
MUSIC_SKILL_PATHS = ("/dashboard-music", "/ma-alexa-skill/dashboard-music")
music_skill = Blueprint("dashboard_music", __name__)
_request_verifier = RequestVerifier()


# Gunicorn has eight threads. Allow the current song, its successor and one
# closing connection to overlap without blocking control or status callbacks.
_stream_slots = BoundedSemaphore(3)

# A single ID3v2.3 tag lets us start a valid MP3 response immediately. Its
# zero padding is metadata, so waiting never inserts silence into the track.
# 512 bytes every two seconds covers about 17 minutes, including pauses.
_TAG_BYTES = 256 * 1024
_PADDING_CHUNK = 512
_POLL_SECONDS = 2


def _tag_header() -> bytes:
    """Describe the encoder and reserve the rest of the tag for padding."""
    # ID3v2.3 sizes use four 7-bit bytes for the tag body (excluding its
    # ten-byte header), but a normal big-endian size for each frame.
    size = bytes((_TAG_BYTES >> shift) & 0x7F for shift in (21, 14, 7, 0))
    encoder = b"\x00Music Assistant"  # The first byte selects Latin-1.
    frame = b"TENC" + len(encoder).to_bytes(4, "big") + b"\x00\x00" + encoder
    return b"ID3\x03\x00\x00" + size + frame


def _stream_source(target: str) -> str:
    """Keep the MA item path but allow an internal origin for this server hop."""
    base = public_base(get_setting("MA_HOSTNAME", ""))
    if not base or not target.startswith(base + "/single/"):
        raise ValueError("Missing or invalid Music Assistant stream origin.")

    # The upstream can be behind a proxy that permits an Echo to read MP3s
    # but rejects a server fetching through its own public address. Neither
    # the ticket holder nor the queue item can choose the internal origin.
    local = dashboard_music._option("dashboard_music_stream_origin").rstrip("/")
    if not local:
        return target

    origin = urlsplit(local)
    if (
        origin.scheme not in ("http", "https")
        or not origin.hostname
        or origin.username is not None
        or origin.password is not None
        or origin.path
        or origin.query
        or origin.fragment
    ):
        raise ValueError("Expected a Music Assistant stream origin.")
    return local + target.removeprefix(base)


def _open_stream(target: str) -> HTTPResponse:
    """Read only the approved stream origin, without following redirects."""
    return build_opener(dashboard_music._NoRedirects()).open(
        _stream_source(target), timeout=12
    )


def _stream_successor(ticket: str) -> Iterator[bytes]:
    """Wait on Alexa's original GET, then relay MA's MP3 without re-encoding."""
    started = monotonic()
    header = _tag_header()
    yield header
    padding = _TAG_BYTES + 10 - len(header)

    # Each check revalidates the session and accounts for Pause. No lock
    # spans a sleep, a socket read or a write to an Echo. A disconnected
    # client closes the generator, including any upstream response it owns.
    while True:
        target, retry = dashboard_music.prefetch_target(ticket)
        if target:
            break
        if not retry:
            return
        if padding < _PADDING_CHUNK:
            dashboard_music.logger.warning("Alexa lookahead exceeded its wait budget")
            return
        yield bytes(_PADDING_CHUNK)
        padding -= _PADDING_CHUNK
        sleep(min(retry, _POLL_SECONDS))

    # Complete the metadata now so the very next byte is MA's first byte.
    yield bytes(padding)
    try:
        with _open_stream(target) as source:
            first = True
            while chunk := source.read1(16384):
                if not dashboard_music.prefetch_active(ticket):
                    return
                if first:
                    dashboard_music.logger.info(
                        "Alexa successor audio ready after %.2fs", monotonic() - started
                    )
                    first = False
                yield chunk
            dashboard_music.logger.info("Alexa successor stream complete")
    except (OSError, HTTPException, ValueError) as exc:
        # The response has started. End it without leaking a capability URL
        # into logs or appending a diagnostic message to the audio stream.
        dashboard_music.logger.warning(
            "Alexa successor unavailable (%s)",
            exc.code if isinstance(exc, HTTPError) else type(exc).__name__,
        )


@music_skill.get("/dashboard-music/audio")
def prefetch_audio() -> Response:
    """Honor a single speculative GET even when the source is still busy."""
    ticket = request.args.get("ticket", "")
    target, retry = dashboard_music.prefetch_target(ticket)
    if target:
        response = redirect(target, 307)
    elif not retry:
        response = Response(status=404)
    elif request.method == "HEAD":
        response = Response(mimetype="audio/mpeg")
        response.automatically_set_content_length = False
    elif _stream_slots.acquire(blocking=False):
        response = Response(_stream_successor(ticket), mimetype="audio/mpeg")
        response.call_on_close(_stream_slots.release)
    else:
        response = Response(status=503, headers={"Retry-After": "2"})
    response.headers["Cache-Control"] = "private, no-store, no-transform"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _authorized_home_assistant() -> bool:
    """Restrict the local playback channel to the configured HA application."""
    token = dashboard_music._option("dashboard_music_report_token")
    auth = request.authorization
    return bool(
        dashboard_music.enabled()
        and len(token) >= 32
        and token.isascii()
        and auth
        and auth.type == "bearer"
        and auth.token
        and auth.token.isascii()
        and compare_digest(auth.token, token)
    )


@music_skill.post("/dashboard-music/seek")
def seek_group() -> Response | tuple[Response, int]:
    """Reserve a native seek or wait for its signed callback on the LAN."""
    if not _authorized_home_assistant():
        return Response(status=403)
    request.max_content_length = 2048
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return Response(status=400)
    token = body.get("wait_for")
    if isinstance(token, str):
        return Response(status=dashboard_music.wait_for_seek(token))

    status, reservation = dashboard_music.reserve_seek(body)
    if status != 202:
        return Response(status=status)
    return jsonify({"reservation": reservation}), status


@music_skill.post("/dashboard-music/playback-state")
def report_playback() -> Response:
    """Receive local playback reports or answer HA's read-only session check."""
    if not _authorized_home_assistant():
        return Response(status=403)

    request.max_content_length = 2048
    report = request.get_json(silent=True)
    if not isinstance(report, dict):
        return Response(status=400)

    if report.get("state") == "session":
        return jsonify({"active": dashboard_music.has_active_session()})

    if report.get("state") == "stopped":
        stopped = dashboard_music.stop_playback(report.get("observed_at"))
        return Response(status=204 if stopped else 409)

    dashboard_music.observe_playback(report)
    return Response(status=204)


def _handle_signed_directive() -> Response:
    """Verify Amazon's signature over the original native directive body."""
    if not dashboard_music.enabled():
        return Response("Dashboard Music is disabled.", status=404)

    # Music Skill envelopes do not contain the custom SDK's request.timestamp.
    # The verifier still checks Amazon's certificate and the original body.
    # The handler also restricts lookups to the current launch and its account.
    request.max_content_length = 64 * 1024
    try:
        body = request.get_data().decode("utf-8")
        _request_verifier.verify(request.headers, body, None)
    except (UnicodeDecodeError, VerificationException):
        return Response("Invalid Alexa signature.", status=403)

    directive = request.get_json(silent=True)
    if not isinstance(directive, dict):
        return Response("Invalid Alexa Music directive.", status=400)
    if dashboard_link.required():
        if not dashboard_link.configured():
            return Response("Dashboard Music linking is incomplete.", status=503)
        # Amazon signs the envelope. The user token independently authorizes
        # the owner of this app, including on requests for prefetched tracks.
        payload = obj(directive.get("payload"))
        user = obj(obj(payload.get("requestContext")).get("user"))
        problem = dashboard_link.credential_error(user.get("accessToken"))
        if problem:
            return jsonify(
                {
                    "header": {
                        "namespace": "Alexa",
                        "name": "ErrorResponse",
                        "messageId": str(uuid4()),
                        "payloadVersion": "3.0",
                    },
                    "payload": {
                        "type": problem,
                        "message": "Link Dashboard Music in Alexa.",
                    },
                }
            )
    result = dashboard_music.handle_directive(directive)
    header = obj(directive.get("header"))
    if (header.get("namespace"), header.get("name")) == (
        "Alexa.Audio.PlayQueue",
        "GetNextItem",
    ):
        # Alexa uses one directive for both prefetch and the user's Next.
        # Report the distinction without logging the request or its token.
        payload = obj(directive.get("payload"))
        answer = obj(result.get("payload"))
        dashboard_music.logger.info(
            "Alexa next (user requested=%s): %s",
            payload.get("isUserInitiated") is True,
            answer.get("type") or ("item" if "item" in answer else "end of queue"),
        )
    if (header.get("namespace"), header.get("name")) == (
        "Alexa.Audio.PlayQueue",
        "GetPreviousItem",
    ):
        answer = obj(result.get("payload"))
        dashboard_music.logger.info("Alexa previous: %s", answer.get("type") or "item")
    return jsonify(result)


for path in MUSIC_SKILL_PATHS:
    music_skill.add_url_rule(path, view_func=_handle_signed_directive, methods=["POST"])
