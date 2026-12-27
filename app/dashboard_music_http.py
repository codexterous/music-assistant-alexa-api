"""Receive Amazon-signed Music Skill directives for speaker groups."""

from secrets import compare_digest
from uuid import uuid4

from ask_sdk_webservice_support.verifier import RequestVerifier, VerificationException
import dashboard_music
import dashboard_link
from dashboard_music_queue import obj
from flask import Blueprint, Response, jsonify, redirect, request

# The proxy can strip its mount prefix. Both exact paths belong to the native
# handler, independently of the custom skill used by individual Echoes.
MUSIC_SKILL_PATHS = ("/dashboard-music", "/ma-alexa-skill/dashboard-music")
music_skill = Blueprint("dashboard_music", __name__)
_request_verifier = RequestVerifier()


@music_skill.get("/dashboard-music/audio")
def prefetch_audio() -> Response:
    """Release a capability URL only when prefetch can use the source safely."""
    target, retry = dashboard_music.prefetch_target(request.args.get("ticket", ""))
    if target:
        response = redirect(target, 307)
    elif retry:
        response = Response(status=503, headers={"Retry-After": str(retry)})
    else:
        response = Response(status=404)
    response.headers["Cache-Control"] = "private, no-store"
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
    """Accept playback observations from the local Home Assistant automation."""
    if not _authorized_home_assistant():
        return Response(status=403)

    request.max_content_length = 2048
    report = request.get_json(silent=True)
    if not isinstance(report, dict):
        return Response(status=400)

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
