"""Check that native Music Skill requests follow a separate verified route."""

from collections.abc import Mapping

from dashboard_music_http import _request_verifier
from flask.testing import FlaskClient
from pytest import MonkeyPatch


def test_native_endpoint_checks_amazon_signature_before_reading_queue(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    An unsigned listener cannot use the public route. A verified request gets
    the native queue contract without app Basic Auth or the custom SDK envelope.
    """
    monkeypatch.setenv(
        "DASHBOARD_MUSIC_FIXTURE_BASE", "https://example.test/local/dashboard-music"
    )
    body: bytes = (
        b'{"header":{"namespace":"Alexa.Media.Playback","name":"Initiate"},'
        b'"payload":{"contentId":"dashboard-music-speaker-check"}}\n'
    )
    path: str = "/ma-alexa-skill/dashboard-music"
    denied = client.post(path, data=body, content_type="application/json")
    assert denied.status_code == 403

    def verify(headers: Mapping[str, str], raw_body: str, envelope: None) -> None:
        """Stand in for a successful AWS signature check on the original body."""
        assert raw_body.encode() == body
        assert envelope is None

    monkeypatch.setattr(_request_verifier, "verify", verify)
    response = client.post(path, data=body, content_type="application/json")
    assert response.status_code == 200
    item = response.json["payload"]["playbackMethod"]["firstItem"]
    assert (
        item["stream"]["uri"] == "https://example.test/local/dashboard-music/first.mp3"
    )


def test_native_endpoint_requires_configuration(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """
    The fork must preserve a usable custom skill before anyone configures the
    optional native endpoint. An unconfigured native request stops before auth.
    """
    monkeypatch.delenv("DASHBOARD_MUSIC_FIXTURE_BASE", raising=False)
    response = client.post("/dashboard-music", json={})
    assert response.status_code == 404


def test_bad_fixture_url_keeps_the_development_endpoint_disabled(
    client: FlaskClient, monkeypatch: MonkeyPatch
) -> None:
    """Reject a malformed store configuration without affecting the running app."""
    monkeypatch.setenv("DASHBOARD_MUSIC_FIXTURE_BASE", "https://[broken")
    assert client.post("/dashboard-music", json={}).status_code == 404
