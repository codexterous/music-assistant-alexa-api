# Dashboard Music pilot

This is the maintained skill fork for the existing Home Assistant
`ma_alexa_api_pilot` app. It starts at upstream release `v2026.12.2` and carries
forward the deployed Echo transport, progress, and artwork patches. Dashboard
Music has a separate, signed callback. The custom skill, its stored settings,
and Music Assistant's provider use their original interfaces.

## Updating the fork

Fetch `upstream` and merge its chosen release or commit into a review branch.
Check the diff against the installed release, especially changes to the custom
skill, upstream app packaging, and the ASK SDK verifier. Resolve conflicts in
the fork and run `python -m pytest tests/ -q`. The Windows host has differences
in upstream tests that exercise Linux file modes and process signals. Compare
the installed pilot baseline on the same host before treating such failures
as regressions.

The `pilot/` recipe builds on the same pinned upstream skill image as the
existing pilot. When adopting another upstream release, update the base
tag and digest in `pilot/Dockerfile`. Supervisor validates `build.yaml` image
names without digests, so the pinned base belongs in the Dockerfile. Keep the app
slug and ingress ports stable when exporting an in-place upgrade. Bump the
pilot version before exporting a new package.

Export a committed revision with `python scripts/export_dashboard_music_pilot.py
DESTINATION --ref REF --fixture-base HTTPS_DIRECTORY`. Without a fixture base,
the native endpoint stays disabled. The build does not package any local or
untracked files. The four test assets are `first.mp3`, `second.mp3`,
`first.png`, and `second.png`. Use separate finite, authorized test fixtures
with the durations and dimensions in `app/dashboard_music_http.py`.

Add this repository in Home Assistant's app store to install the packaged
pilot. The suffix selects the distribution branch.

`https://github.com/codexterous/music-assistant-alexa-api#dashboard-music-addon`

Set `dashboard_music_fixture_base` in the installed app's Configuration tab.
A new repository URL gives the app a different Supervisor identity. Take a
partial backup of the running pilot and plan the settings handover before
starting this one. Only one app can use the host's port 5000. Check the new
app's health and a single Echo after the handover.

For a repository migration, stage `app-settings.json`, `device_players.json`,
`skill-deployment.json`, and `skill-access.json` from an app-only backup in the
new app's protected configuration directory. Create the `ready` marker after
verifying all four files. Startup imports the snapshot into the app's private
data directory before it binds a port. Keep the staged copy private. Remove it
after verifying the import and the existing Echo playback. The development Music Skill manifest uses
`POST /ma-alexa-skill/dashboard-music` and keeps its own skill ID. Test the
phrase **speaker check** on Whole Home and check sync, per-track artwork and
elapsed time, and touch and voice controls on the member Shows. Enable the
development skill on the account that owns the group.

[Amazon Music Skill API](https://developer.amazon.com/en-US/docs/alexa/music-skills/api-reference-overview.html)
