"""Exercise playback account linking through the pilot's actual HTTP listeners."""

from urllib.parse import parse_qs, urlsplit

import dashboard_music
import dashboard_music_http
from flask.testing import FlaskClient
from pytest import MonkeyPatch

BASE = "/ma-alexa-skill/dashboard-music"
PAIR = "/status/dashboard-music-code"
REDIRECT = "https://pitangui.amazon.com/api/skill/link/EXAMPLE"
AUTH = ("dashboard-music", "a" * 48)
INGRESS = {
    "SERVER_PORT": "8099",
    "REMOTE_ADDR": "172.30.32.2",
    "HTTP_X_INGRESS_PATH": "/api/hassio_ingress/example",
}
QUERY = {
    "response_type": "code",
    "scope": "music",
    "redirect_uri": REDIRECT,
    "client_id": AUTH[0],
    "state": "test + & /",
}


def configure(monkeypatch: MonkeyPatch) -> None:
    """Install a private test client with one exact Amazon redirect URL."""
    monkeypatch.setenv("HA_INGRESS_ENABLED", "true")
    monkeypatch.setenv("DASHBOARD_MUSIC_PLAYER_ID", "group")
    monkeypatch.setenv("DASHBOARD_MUSIC_WEBHOOK_ID", "x" * 48)
    monkeypatch.setenv("DASHBOARD_MUSIC_LINK_SECRET", AUTH[1])
    monkeypatch.setenv("DASHBOARD_MUSIC_REDIRECTS", REDIRECT)
    monkeypatch.setattr(dashboard_music, "_playback", None)


def test_link(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    """Require ingress consent and a single-use grant before accepting signed playback.

    A bad client or callback must never obtain a token. Refresh must survive the
    original code being consumed, and the access token cannot itself refresh.
    """
    configure(monkeypatch)
    blocked = client.post(
        "/ma/push-url",
        auth=("test-user", "test-password"),
        json={
            "playerId": "group",
            "canSkipSpeech": True,
            "streamUrl": "https://streams.example.com/flow/example/group/item/group.mp3",
        },
    )
    assert blocked.status_code == 409
    assert client.post(PAIR).status_code == 403
    form = client.get(BASE + "/authorize", query_string=QUERY)
    assert form.status_code == 200
    assert form.cache_control.no_store
    assert AUTH[1] not in form.text

    pin_page = client.post(PAIR, environ_overrides=INGRESS)
    assert pin_page.status_code == 200
    pin = pin_page.text.split("<code>")[1].split("</code>")[0]
    assert pin.isdigit()

    def approve(pin_value: str, redirect_uri: str = REDIRECT):
        """Submit the code from ingress to the public authorization form."""
        return client.post(
            BASE + "/authorize",
            query_string=dict(QUERY, redirect_uri=redirect_uri),
            data={"pin": pin_value},
        )

    assert approve(pin, REDIRECT + "-another").status_code == 400
    assert approve("invalid").status_code == 403
    response = approve(pin)
    assert response.status_code == 302
    assert response.location.startswith(REDIRECT + "?")
    assert approve(pin).status_code == 403
    args = parse_qs(urlsplit(response.location).query)
    assert args["state"] == [QUERY["state"]]
    grant = {
        "grant_type": "authorization_code",
        "redirect_uri": REDIRECT,
        "code": args["code"][0],
    }
    token_url = BASE + "/token"
    assert client.post(token_url, data=grant).status_code == 401
    wrong = dict(grant, redirect_uri=REDIRECT + "-wrong")
    assert client.post(token_url, data=wrong, auth=AUTH).status_code == 400
    tokens = client.post(token_url, data=grant, auth=AUTH)
    assert tokens.status_code == 200 and tokens.cache_control.no_store
    assert client.post(token_url, data=grant, auth=AUTH).status_code == 400
    refresh = {
        "grant_type": "refresh_token",
        "refresh_token": tokens.json["access_token"],
    }
    assert client.post(token_url, data=refresh, auth=AUTH).status_code == 400
    refresh["refresh_token"] = tokens.json["refresh_token"]
    renewed = client.post(token_url, data=refresh, auth=AUTH)
    assert renewed.status_code == 200
    assert client.post(BASE, json={}).status_code == 403
    monkeypatch.setattr(
        dashboard_music_http._request_verifier, "verify", lambda *_: None
    )
    user = {"id": "example"}
    body = {"payload": {"requestContext": {"user": user}}}
    invalid = client.post(BASE, json=body).json["payload"]
    assert invalid["type"] == "INVALID_AUTHORIZATION_CREDENTIAL"
    user["accessToken"] = renewed.json["access_token"]
    assert client.post(BASE, json=body).json["payload"]["type"] == "CONTENT_NOT_FOUND"


def test_expired_pin(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    """A stale code from a previously opened ingress tab must never link a new client."""
    from freezegun import freeze_time

    configure(monkeypatch)
    with freeze_time("2026-12-26") as clock:
        page = client.post(PAIR, environ_overrides=INGRESS)
        pin = page.text.split("<code>")[1].split("</code>")[0]
        clock.tick(301)
        expired = client.post(
            BASE + "/authorize", query_string=QUERY, data={"pin": pin}
        )
        assert expired.status_code == 403


def test_partial_configuration(client: FlaskClient, monkeypatch: MonkeyPatch) -> None:
    """An incomplete link setup must never let a signed search skip owner validation."""
    configure(monkeypatch)
    monkeypatch.delenv("DASHBOARD_MUSIC_REDIRECTS")
    monkeypatch.setattr(
        dashboard_music_http._request_verifier, "verify", lambda *_: None
    )
    assert client.post(BASE, json={}).status_code == 503
    assert client.post(PAIR, environ_overrides=INGRESS).status_code == 404
