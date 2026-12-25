# Spotify ↔ Yandex Music Sync

A lightweight Python daemon that **bidirectionally** syncs liked tracks between **Spotify** and **Yandex Music** every 2 hours, and mirrors Yandex's weekly **«Премьера»** playlist into Spotify.

---

## How it works

### Spotify → Yandex Music
1. Reads your Spotify liked tracks newest-first, paging until two consecutive pages contain nothing new.
2. Skips anything already recorded as synced — no API calls at all.
3. Searches Yandex Music for each new track and likes the best-scoring match.

### Yandex Music → Spotify
1. Fetches the full list of Yandex liked track IDs in one call and sorts it by like timestamp.
2. Diffs that list against the state database **before** fetching any metadata, so a quiet run costs one request.
3. Searches Spotify for each new track, saves the best-scoring match, and reads the library back to confirm it landed.

> Saves go to `PUT /v1/me/library` first. The documented `PUT /v1/me/tracks`
> currently answers `403 Forbidden` even with `user-library-modify` granted,
> while reads from `/me/tracks` still work; it is kept as a fallback in case
> that reverses.

### «Премьера» → Spotify playlist
Yandex publishes a personal playlist of new releases, «Премьера», every Friday. The daemon keeps a private Spotify playlist with the same name in step with it:

1. Every run reads the current edition from Yandex. There is no Friday timer: a new edition is recognised because the track list changed, so it shows up in Spotify within one sync interval.
2. Tracks are matched by the same rules as likes. Matches are remembered, so between editions no Spotify requests are made.
3. The playlist's contents are replaced in Yandex's order. Its description shows the update date and how many tracks were found.

Fresh releases sometimes reach Spotify a day or two late, so missing tracks are searched for again every 12 hours during the week and added when they appear. If most lookups fail because of an outage, last week's contents stay in place until the next run.

Tracks are not liked. A track you like from this playlist in Spotify goes to Yandex through the regular likes sync.

You can rename the playlist; only its contents and description are overwritten. If you delete it, or lose `sync.db`, create a playlist yourself and point `PREMIERE_PLAYLIST_ID` at it.

### Matching
Rather than accepting whichever result a search returned first, candidates are scored on:

- **title** similarity, after stripping `- Remastered 2011` / `(Deluxe)` / `(Radio Edit)` style decorations and normalising `feat.` credits into the artist list;
- **artist** similarity across all credited artists, comparing transliterated forms too — so Spotify's `Basta` matches Yandex's `Баста`, and `Moya Mishel` matches `Моя Мишель`;
- **duration**, which is the strongest single disambiguator when both services report it.

A clear disagreement on artist or title is disqualifying, and live/karaoke/tribute versions are rejected against a studio original. Anything below `MATCH_THRESHOLD` is logged as a miss along with the best score seen, so the threshold can be tuned from real data. Queries are retried with progressively looser rewrites before a track is declared missing.

### State and retries
State lives in `sync.db` (SQLite) in `DATA_DIR`, recording per direction and per track whether it was **synced**, **not found**, or hit a transient **error**:

- **synced** — final, never looked at again. Removing a like on either side does not resurrect the track.
- **error** — always retried on the next run. A transient failure says nothing about the track, so it must not retire it.
- **not found** — retried up to 4 times, a week apart, then given up on. Catalogues do change.

Successes are mirrored into the opposite direction so a track does not echo back and forth between the two services.

On the **very first run** each library is snapshotted as a baseline, so existing tracks are never pushed across. Flat caches from earlier versions (`synced_spotify_to_yandex.txt`, `synced_yandex_to_spotify.txt`) are imported automatically on startup and left on disk untouched.

---

## One-time setup: get your Spotify Refresh Token

Run `get_spotify_token.py` **once on your local machine** to authorize via browser
and get a long-lived `SPOTIFY_REFRESH_TOKEN`:

```bash
pip install spotipy
SPOTIFY_CLIENT_ID=xxx SPOTIFY_CLIENT_SECRET=yyy python get_spotify_token.py
```

Copy the printed `SPOTIFY_REFRESH_TOKEN` value into Coolify.

> **Important:** If you previously generated a token with only `user-library-read` scope,
> you need to regenerate it. The new version requires `user-library-modify` scope
> for Yandex→Spotify sync to work.
>
> The «Премьера» playlist additionally needs `playlist-modify-private` and
> `playlist-modify-public`. A token issued before this feature existed does not have
> them: likes keep syncing, but the playlist is not written until you generate a new one.

---

## Environment Variables

Set all four variables in your Coolify service settings:

| Variable | Description |
|---|---|
| `SPOTIFY_CLIENT_ID` | Your Spotify app's Client ID (from [Spotify Developer Dashboard](https://developer.spotify.com/dashboard)) |
| `SPOTIFY_CLIENT_SECRET` | Your Spotify app's Client Secret |
| `SPOTIFY_REFRESH_TOKEN` | Long-lived refresh token generated by `get_spotify_token.py` (must include the `user-library-modify` and `playlist-modify-*` scopes) |
| `YANDEX_TOKEN` | Yandex Music OAuth token (see instructions below) |

Optional:

| Variable | Default | Description |
|---|---|---|
| `DATA_DIR` | `/data` | Directory for the state database (`sync.db`) |
| `SYNC_INTERVAL_HOURS` | `2` | Hours between sync runs |
| `MATCH_THRESHOLD` | `0.68` | Minimum match confidence, `0`–`1`. Raise it if wrong tracks slip through, lower it if correct ones are missed |
| `YANDEX_PROXY_URL` | — | Route Yandex API calls through a proxy. Needed only if the host's IP is geo-blocked (HTTP 451) |
| `YANDEX_TIMEOUT` | `30` | Seconds per Yandex API call |
| `PREMIERE_ENABLED` | `1` | Set to `0` to stop mirroring «Премьера» |
| `PREMIERE_PLAYLIST_ID` | — | Write «Премьера» into this existing Spotify playlist (ID or link). **Its current contents are replaced** |

### How to get your Yandex Music token

Run `get_yandex_token.py` on your local machine:

```bash
pip install yandex-music
python get_yandex_token.py
```

It prints the authorization URL, accepts whatever you copy back (the full
redirect URL, or a bare token), and — importantly — **verifies the token against
the Music API** before printing it, so you find out immediately whether it works.

```bash
python get_yandex_token.py --check    # verify a token you already have
```

> **Yandex OAuth tokens are per-application.** A token minted for another Yandex
> app (Books, Disk, …) carries that app's scopes and is *not* accepted by
> `api.music.yandex.net`. The rejection is silent: `/account/status` answers 200
> without a `uid`, and every later call fails with `ownerOtherwiseUserBindingError`.
> Always authorize with the Yandex Music `client_id`, which is what this script
> uses by default.

> **Note:** `Client.from_credentials(email, password)` no longer exists — it was
> removed in `yandex-music` 2.0.0. Older guides still recommend it.

> **Note:** Keep all tokens secret and never commit them to version control.

---

## Deployment on Coolify (Oracle Cloud ARM64)

1. Push this repository to your Git provider (GitHub/GitLab/etc.).
2. In Coolify, create a new **Docker-based service** pointing to your repo.
3. Coolify will use the `Dockerfile` automatically — no extra build config needed.
4. Set the environment variables listed above.
5. **Mount `/data` as a persistent volume** so cache files survive container restarts.
6. Deploy. Check the **Logs** tab to see the sync daemon output.

The image is built on `python:3.11-slim` which is officially available for
`linux/arm64` (aarch64), so no cross-compilation flags are required.

---

## Project structure

```
.
├── main.py               # Daemon — runs the bidirectional sync loop
├── matching.py           # Track matching: normalisation, transliteration, scoring
├── store.py              # SQLite sync state, retry policy, legacy cache import
├── get_spotify_token.py  # One-time local helper to get refresh token
├── get_yandex_token.py   # Local helper to obtain / verify YANDEX_TOKEN
├── convert_tracklist.py  # Legacy helper for the retired v1 ID cache format
├── tests/                # Unit and integration tests
├── requirements.txt      # Python dependencies
├── requirements-dev.txt  # Test dependencies
├── Dockerfile            # Production container definition
└── README.md             # This file
```

## Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -q
```

The matching rules and the retry policy are pure functions, so they are tested
without touching either API; the sync directions are exercised against fake
clients.

---

## Local development

```bash
pip install -r requirements.txt
export SPOTIFY_CLIENT_ID=...
export SPOTIFY_CLIENT_SECRET=...
export SPOTIFY_REFRESH_TOKEN=...
export YANDEX_TOKEN=...
export DATA_DIR=./data    # Local directory instead of /data
python main.py
```
