# Music Assistant Alexa API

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
the installed version on the same host before treating such failures
as regressions.

The `pilot/` recipe builds on the same pinned upstream skill image as the
installed app. When adopting another upstream release, update the base
tag and digest in `pilot/Dockerfile`. Supervisor validates `build.yaml` image
names without digests, so the pinned base belongs in the Dockerfile. Keep the app
slug and ingress ports stable when exporting an in-place upgrade. Bump the
app version before exporting a new package.

Export a committed revision with
`python scripts/export_dashboard_music_pilot.py DESTINATION --ref REF`.
The build packages tracked files only. The Home Assistant app store uses
`https://github.com/codexterous/music-assistant-alexa-api#dashboard-music-addon`.

For a repository migration, stage `app-settings.json`, `device_players.json`,
`skill-deployment.json`, and `skill-access.json` from an app-only backup in the
new app's protected configuration directory. Create the `ready` marker after
verifying all four files. Startup imports the snapshot into the app's private
data directory before it binds a port. Check health and single-Echo playback
after the handover.

## Native queue for one Alexa group

Keep the skill in development with an en-US voice model. The development
account must own or have test access on the Echoes. The supported Amazon
console setup uses an AWS Lambda ARN. This deployment instead stores the
HTTPS endpoint through Alexa Skill Management API. Both the console and the
development manifest schema require an ARN for the Music model. Amazon accepted
the HTTPS registration and delivered signed Search requests with a valid user
token. Verify Playback.Initiate separately. Use the certificate type that
matches the public host.

Set the endpoint path to POST /ma-alexa-skill/dashboard-music. Enable exactly
the interfaces and requests the app implements.

| Interface | Requests |
| --- | --- |
| Alexa.Media.Search | GetPlayableContent |
| Alexa.Media.Playback | Initiate |
| Alexa.Audio.PlayQueue | GetNextItem, GetPreviousItem |
| Alexa.Media.PlayQueue | GetItem, GetView |

GetItem refreshes a cached descriptor for the same queue and track. The latest
snapshot can serve a refresh for up to four hours, but Music Assistant still
controls the audio session. A stopped or superseded session cannot be revived
through this callback.

Set these values in the app's Configuration tab.

| Option | Value |
| --- | --- |
| `dashboard_music_player_id` | Music Assistant's player ID for the Alexa group |
| `dashboard_music_handoff_phrase` | Optional spoken launch alias in the skill catalog |
| `dashboard_music_handoff_entity` | Optional catalog entity ID of that alias |
| `dashboard_music_webhook_id` | Random secret of at least 32 URL-safe characters shared with the local HA automation |
| `dashboard_music_link_secret` | Dedicated random OAuth client secret shared with the development Music skill |
| `dashboard_music_redirects` | Space-separated exact Amazon redirect URLs for the skill vendor |

### Link the Alexa playback account

Developer sign-in manages skill deployment. Alexa also needs a playback account
link for the native queue. Configure authorization code grant with client ID
`dashboard-music`, scope `music`, HTTP Basic client authentication, a 3600-second
access token, and linking required on enablement. Set the authorization and token
URLs by appending `/authorize` and `/token` to the Music endpoint. Allow GET and
POST for authorization and POST with Authorization for token exchange. Set the
redirect allowlist from the vendor's Alexa Redirect URLs in Account Linking.

Open Music Assistant Alexa API in Home Assistant and select **Get linking code**.
In the Alexa app, link Dashboard Music with that eight-digit code within five
minutes. Each new code replaces the previous PIN. The private key in app data
survives restarts. A completed relink replaces it and revokes older tokens.
The app holds group launches until the first token exchange to prevent an
unlinked request falling through to another music service. A successful Search
alone does not confirm playback. Check for Initiate and group player activity.
Cycling development enablement can drop the account link.

### Launch the group

Home Mix is the catalog playlist for the selected Music Assistant queue.
Set `dashboard_music_handoff_phrase` to `Home Mix` and
`dashboard_music_handoff_entity` to `dashboard-music-home-mix` to match the
playlist entry in the skill's Amazon catalog. Search returns the configured
name and a unique ID for the current launch. The tracks come from the queue.

Create an Alexa+ routine named **Dashboard Music Whole Home** with one
custom action, `play the playlist Home Mix on Dashboard Music in the Whole Home group`.
Use the local webhook to run that routine on a physical member of the group.
Alexa+ can route a generic music request to another provider even after
Dashboard Music receives Search. Check the member's command history alongside
the signed callbacks before repeating a failed launch.

```yaml
alias: Dashboard Music Whole Home handoff
triggers:
  - trigger: webhook
    webhook_id: !secret dashboard_music_webhook_id
    local_only: true
    allowed_methods: [POST]
actions:
  - action: media_player.play_media
    target:
      entity_id: media_player.echo_group_member
    data:
      media_content_type: routine
      media_content_id: Dashboard Music Whole Home
mode: single
```

A plain request to play music on the skill can claim the queue during its
short launch window. A named catalog alias can also claim it when configured.
The selected Music Assistant queue supplies the track order, titles, durations,
artwork, and audio URLs.
The app reads it with the existing Music Assistant control API URL and token.
Only the opted-in player's playback pushes launch this path. The app uses the
MA 2.11 MP3 `/single/` route for each item in the current session. Its public
audio host must allow these paths.

The app snapshots up to 500 items and keeps the latest launch only. Queue
edits or new Endless Mix tracks after launch aren't included in that snapshot.
Alexa can ask for Next while it buffers, so the app returns the next item
without issuing any command to Music Assistant. The app does not infer actual
progress from queue lookups. A launch succeeds when Alexa requests the first
item with Initiate. If it never arrives, the app discards the pending snapshot
before answering Music Assistant so a late callback cannot start music.
Verify native playback and controls on the Echoes separately from Initiate.

### Report the Alexa group's playback state

Music Assistant polls `/alexa/playback-state`. The native skill's queue
callbacks can run while Alexa buffers and do not confirm playback or a voice
stop. Use the actual group media player in Home Assistant to report those
observations. Configure a dedicated random `dashboard_music_report_token` and
send it as a Bearer credential to the add-on's local
`POST /dashboard-music/playback-state` endpoint. Keep this route blocked at
the public proxy.

Send `state` (playing or paused), `title`, `artist`, `playlist`,
`position` in seconds, and `observed_at` as the Unix timestamp that goes with
that position. Alexa Media Player can report a voice Stop as paused. MA
2.11 uses the same paused state and retains the resume position. The app
accepts recent observations of the currently launched playlist and starting
track. It cannot apply a later track's position to the starting stream.

While the group is paused, send `{"state":"session"}` to the same local endpoint.
Only HTTP 200 with `{"active":false}` confirms the queue has expired or been
lost, for example after an app restart. This read never extends the queue or
sends a device command. A missing playback observation alone is inconclusive.

Send `state: stopped` with `observed_at` when the configured MA queue
becomes idle while Alexa is quiet, or when a recent spoken Stop is confirmed
by the Alexa group's transition to paused. The report retires the current
queue, so later Next prefetches get a clean end-of-queue response. The Home
Assistant automation sends MA Stop only when a spoken Stop successfully retired
that queue. Pause reports keep the current queue available for Resume.

### Defer speculative audio requests

Set `dashboard_music_prefetch_origin` to the existing public HTTPS origin of
the Alexa add-on. Allow only GET and HEAD to `/dashboard-music/audio` on that
origin. The redirect requires a short URL ticket issued to the active signed
Alexa queue. A seek, skip, stop, or replacement invalidates the old ticket.
Alexa often fetches the next song only once, immediately after playback
starts. An HTTP error here can end the entire queue. The add-on keeps that
GET open with a single ID3v2.3 tag, trickling its padding until the Echo
clock reaches the last six seconds. Padding has no duration. The response
then carries the successor's original Music Assistant MP3 bytes. Requests
already near the boundary redirect directly to the same MA stream.

Set `dashboard_music_stream_origin` to the LAN origin of the Music
Assistant **stream** server (for example, `http://music.example.lan:8097`)
to keep the relay's upstream traffic local. An empty value uses the public
stream origin. Only the relay uses this setting. The Echo never sees the
local address. Both paths use the same MA session for every provider. Waiting does not consume an MA source slot. The add-on
limits relays to three threads, leaves five available for control traffic
and ends a wait after about 17 minutes, including pauses. Stop or a session
change retires outstanding tickets. Only an actual member observation can
confirm that Alexa started playing a prefetched item.
Signed Previous resolves the predecessor from Alexa's current item ID and
opens a new Music Assistant stream in the same Alexa queue.

Keep the origin empty until the path is reachable externally. An unauthenticated
request with no valid ticket should return HTTP 404 even when the path is open.

### Seek inside the running group queue

Home Assistant sends the requested position, the observed track duration
in seconds and the skill playlist label. The song title is display metadata.
The add-on reserves Alexa's signed current item ID, then verifies it again
on the explicit Next callback. A queue change invalidates the reservation.
The first item comes from Initiate. Later items use the current reference
on GetNextItem, never the successor being offered for buffering.

Reserve the seek with
local `POST /dashboard-music/seek` using the same Bearer credential. After a
reservation, HA sends native Next to the group. The signed user-initiated
callback returns a fresh Alexa item ID and the replacement Music Assistant
stream for the same track in the same queue. A retry receives the same
replacement item ID. The signed current-item reference also lets the group
seek a track it has already reached, even if the MA queue still reports the
previous song. Only
ordinary prefetches get the next song while the reservation is pending.
HA uses the returned reservation ID to wait for the replacement. Alexa
still measures its on-device progress from the start of the replacement stream.
Keep the seek endpoint blocked at the public proxy.

Alexa can request the next item either for prefetch or because the user asked
to skip. Prefetch leaves the queue alone. An explicit Next tells MA to play
the requested item in a new stream session. This lets single-stream sources
such as Spotify Soloist release the outgoing track first. The replacement
push updates stream URLs and IDs in the existing Alexa queue and skips the
launch routine. If MA takes too long to prepare the replacement, the callback
returns an error and rejects the late push. An unavailable source or an expired
lookahead can still interrupt playback.

### Position after a dashboard seek

Music Assistant restarts the audio stream at the requested track position.
Alexa's Show progress bar measures time from the start of that replacement
stream, while the item metadata still gives the full song duration. Charlotte
shows Music Assistant's track position. For example, after seeking to 1:00 of
a 6:22 song, an Echo Show can start its display at 0:00 of 6:22 while the audio
plays from 1:00.

Alexa's stream offset instructs the player where to start reading the stream.
It cannot set the displayed position independently. Adding the Music Assistant
seek time to that field would seek again within audio that already starts at
the requested point. A native track-relative clock would require a seekable
stream for the full track.

Use the title from MA's playback push for the starting item. Upcoming items
use the library title with its version, such as `Plush (Acoustic)`. Keeping
this title consistent lets HA compare the group and queue without treating
different versions of the same song as interchangeable.

A same-item seek reuses the content ID returned to Alexa, including a seek
to the beginning. Every replacement playback has its own queue ID and asks
Alexa to deactivate the previous queue for that account. Late prefetch for
the old queue gets an end-of-queue response. The stable content ID describes
the same song, but Alexa can still show each playback start in Recently
Played.

[Alexa stream and item fields](https://developer.amazon.com/en-US/docs/alexa/music-skills/api-components-reference.html)

[Amazon Music Skill API](https://developer.amazon.com/en-US/docs/alexa/music-skills/api-reference-overview.html)
