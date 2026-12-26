"""Receive Amazon-signed Music Skill directives on the private pilot endpoint."""

from ask_sdk_webservice_support.verifier import RequestVerifier, VerificationException
import dashboard_music
from flask import Blueprint, Response, jsonify, request

# The proxy can strip its mount prefix. Both exact paths belong to the native
# handler, independently of the custom skill used by individual Echoes.
MUSIC_SKILL_PATHS = ("/dashboard-music", "/ma-alexa-skill/dashboard-music")
music_skill = Blueprint("dashboard_music", __name__)
_request_verifier = RequestVerifier()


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
    return jsonify(dashboard_music.handle_directive(directive))


for path in MUSIC_SKILL_PATHS:
    music_skill.add_url_rule(path, view_func=_handle_signed_directive, methods=["POST"])
