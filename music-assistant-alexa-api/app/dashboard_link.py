"""Single-household authorization-code flow for the Dashboard Music skill."""

import logging
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import dashboard_music
from flask import (
    Blueprint,
    Response,
    jsonify,
    redirect,
    render_template_string,
    request,
)
from itsdangerous import BadData, SignatureExpired, URLSafeTimedSerializer
from skill_deployment import atomic_write

link = Blueprint("dashboard_link", __name__)
logger = logging.getLogger(__name__)
CLIENT_ID = "dashboard-music"
BASE = "/ma-alexa-skill/dashboard-music"
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 365 * 86400

# One Gunicorn worker serves both listeners. Only the short interactive exchange
# lives in memory. A restart cancels pending codes but preserves the completed link.
_lock = threading.Lock()
_pin = ""
_pin_deadline = 0.0
_attempts = 0
_grant = ""
_grant_redirect = ""
_grant_deadline = 0.0


def configured() -> bool:
    """Require an independent client secret and the vendor's exact callback list."""
    return (
        dashboard_music.enabled()
        and len(dashboard_music._option("dashboard_music_link_secret")) >= 32
        and bool(dashboard_music._option("dashboard_music_redirects"))
    )


def required() -> bool:
    """Fail closed during partial setup, while preserving unconfigured pilots."""
    return bool(
        dashboard_music._option("dashboard_music_link_secret")
        or dashboard_music._option("dashboard_music_redirects")
    )


def _key_file() -> Path:
    """Keep the local token signing key beside the app's other private data."""
    settings = Path(os.getenv("APP_SETTINGS_PATH", "/data/app-settings.json"))
    return settings.with_name("dashboard-music-link.key")


def awaiting_link() -> bool:
    """Suppress the voice command until Alexa completes its first token exchange."""
    return required() and (not configured() or not _key_file().is_file())


def _tokens(key: bytes, kind: str) -> URLSafeTimedSerializer:
    """Separate access and refresh purposes even though they belong to one owner."""
    return URLSafeTimedSerializer(key, salt="dashboard-music-" + kind)


def credential_error(token: object, kind: str = "access") -> str | None:
    """Validate Alexa's bearer token before allowing a request to claim a queue."""
    if not isinstance(token, str) or not token or not token.isascii():
        return "INVALID_AUTHORIZATION_CREDENTIAL"
    try:
        key = _key_file().read_bytes()
        lifetime = ACCESS_SECONDS if kind == "access" else REFRESH_SECONDS
        if (
            len(key) == 32
            and _tokens(key, kind).loads(token, max_age=lifetime) == "owner"
        ):
            return None
    except SignatureExpired:
        return "EXPIRED_AUTHORIZATION_CREDENTIAL"
    except (BadData, FileNotFoundError):
        pass
    return "INVALID_AUTHORIZATION_CREDENTIAL"


@link.before_request
def _limit_request() -> Response | None:
    """Restrict both public handlers to small form submissions on configured pilots."""
    request.max_content_length = 16384
    if not configured():
        return Response("Linking is unavailable.", 404)
    return None


@link.after_request
def _protect_response(response: Response) -> Response:
    """Keep approval codes, redirects and tokens out of caches and referrers."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; frame-ancestors 'none'"
    )
    if request.endpoint == "dashboard_link.pair":
        # Only the authenticated Home Assistant iframe displays the PIN.
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; frame-ancestors 'self'"
        )
    return response


@link.post("/status/dashboard-music-code")
def pair() -> Response:
    """Issue a short-lived approval code exclusively through authenticated HA ingress."""
    global _pin, _pin_deadline, _attempts
    if not request.environ.get("ma.trusted_ingress"):
        return Response("Open Dashboard Music in Home Assistant.", 403)
    with _lock:
        _pin = f"{secrets.randbelow(100_000_000):08d}"
        _pin_deadline = time.monotonic() + 300
        _attempts = 5
        return Response(
            "<h2>Link Dashboard Music</h2>"
            f"<p>Enter <strong><code>{_pin}</code></strong> in the Alexa app "
            "within five minutes. This code works once.</p>"
            '<a href="/status">Back to status</a>',
            mimetype="text/html",
        )


@link.route(BASE + "/authorize", methods=["GET", "POST"])
def authorize() -> Response:
    """Approve only the Amazon client and callback URLs registered for this vendor."""
    global _pin, _attempts, _grant, _grant_redirect, _grant_deadline
    args = request.args
    callback = args.get("redirect_uri", "")
    redirects = dashboard_music._option("dashboard_music_redirects").split()
    if (
        args.get("client_id") != CLIENT_ID
        or args.get("response_type") != "code"
        or args.get("scope") != "music"
        or not args.get("state")
        or callback not in redirects
        or not callback.startswith("https://")
        or "code_challenge" in args
    ):
        return Response("Invalid linking request.", 400)

    # Posting to the same URL preserves Amazon's state and redirect parameters.
    # Consume the PIN before leaving the lock so simultaneous submits cannot win.
    if request.method == "POST":
        with _lock:
            if _attempts > 0 and _pin and time.monotonic() < _pin_deadline:
                _attempts -= 1
                if secrets.compare_digest(
                    request.form.get("pin", "").encode(), _pin.encode()
                ):
                    _pin = ""
                    _grant = secrets.token_urlsafe(32)
                    _grant_redirect = callback
                    _grant_deadline = time.monotonic() + 120
                    query = urlencode({"state": args["state"], "code": _grant})
                    return redirect(f"{callback}?{query}")

    page = render_template_string(
        """<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Link Dashboard Music</title><h2>Link Dashboard Music</h2>
        <p>Allow Alexa to play the Music Assistant group queue. In Home Assistant,
        open the Alexa pilot and select Get linking code.</p>
        {% if failed %}<p role="alert">Invalid or expired code. Get a new code in Home Assistant.</p>{% endif %}
        <form method="post"><label>Linking code <input name="pin" inputmode="numeric"
        autocomplete="one-time-code" maxlength="8" required></label>
        <button type="submit">Link account</button></form>""",
        failed=request.method == "POST",
    )
    return Response(
        page, 403 if request.method == "POST" else 200, mimetype="text/html"
    )


@link.post(BASE + "/token")
def token() -> tuple[Response, int] | Response:
    """Exchange one grant or a valid refresh token for this household's access."""
    global _grant
    auth = request.authorization
    secret = dashboard_music._option("dashboard_music_link_secret")
    if (
        not auth
        or auth.type != "basic"
        or auth.username != CLIENT_ID
        or not secrets.compare_digest((auth.password or "").encode(), secret.encode())
    ):
        return jsonify(error="invalid_client"), 401

    form = request.form
    with _lock:
        if form.get("grant_type") == "authorization_code":
            if (
                not _grant
                or time.monotonic() >= _grant_deadline
                or form.get("redirect_uri") != _grant_redirect
                or not secrets.compare_digest(
                    form.get("code", "").encode(), _grant.encode()
                )
            ):
                return jsonify(error="invalid_grant"), 400

            # Relinking replaces the one household key only after the authenticated
            # token exchange. Opening the form never revokes an existing session.
            key = secrets.token_bytes(32)
            atomic_write(_key_file(), key)
            _grant = ""
            logger.info("Dashboard Music account link completed")
        elif form.get("grant_type") == "refresh_token":
            if credential_error(form.get("refresh_token"), "refresh"):
                return jsonify(error="invalid_grant"), 400
            key = _key_file().read_bytes()
        else:
            return jsonify(error="unsupported_grant_type"), 400
        return jsonify(
            access_token=_tokens(key, "access").dumps("owner"),
            refresh_token=_tokens(key, "refresh").dumps("owner"),
            token_type="Bearer",
            expires_in=ACCESS_SECONDS,
        )
