"""
main.py
-------
Daemon that syncs liked tracks bidirectionally between Spotify and Yandex Music.

Direction 1: Spotify liked tracks → Yandex Music likes
Direction 2: Yandex Music liked tracks → Spotify liked tracks

It also mirrors Yandex's weekly personal playlist "Премьера" into a Spotify
playlist, replacing the contents whenever Yandex publishes a new edition.

State lives in a SQLite database (see store.py) that records, per direction and
per track, whether it was synced, not found, or failed transiently — so a
momentary API error no longer retires a track permanently.

Matching is handled by matching.py, which scores candidates on title, artist and
duration instead of blindly taking the first search result.

Required environment variables:
    SPOTIFY_CLIENT_ID       — Spotify application client ID
    SPOTIFY_CLIENT_SECRET   — Spotify application client secret
    SPOTIFY_REFRESH_TOKEN   — Long-lived refresh token (from get_spotify_token.py)
    YANDEX_TOKEN            — Yandex Music OAuth token (from get_yandex_token.py)

Optional environment variables:
    DATA_DIR                — Directory for the state database (default: /data).
                              Mount as a volume so it survives restarts.
    SYNC_INTERVAL_HOURS     — Hours between runs (default: 2)
    MATCH_THRESHOLD         — Minimum match confidence, 0..1 (default: 0.68)
    YANDEX_PROXY_URL        — Route Yandex API calls through a proxy. Needed only
                              if the host's IP is geo-blocked (HTTP 451).
    YANDEX_TIMEOUT          — Seconds per Yandex API call (default: 30)
    PREMIERE_ENABLED        — Set to 0 to stop mirroring "Премьера" (default: 1)
    PREMIERE_PLAYLIST_ID    — Write "Премьера" into this existing Spotify playlist
                              (ID or link) instead of one created automatically.
                              Its current contents are replaced.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence

import requests as http_client
import schedule
import spotipy
from yandex_music import Client as YandexClient
from yandex_music.utils.request import Request as YandexRequest

import matching
from matching import TrackMeta
from store import PREMIERE, SP_TO_YA, YA_TO_SP, SyncStore

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SYNC_INTERVAL_HOURS: int = _env_int("SYNC_INTERVAL_HOURS", 2)
MATCH_THRESHOLD: float = _env_float("MATCH_THRESHOLD", matching.DEFAULT_THRESHOLD)

SPOTIFY_PAGE_SIZE: int = 50          # Spotify API max per request
SPOTIFY_MAX_PAGES: int = 40          # hard stop, ~2000 tracks
# Stop paging once this many consecutive pages contain nothing new. Keeps the
# steady state cheap while still catching a burst of new likes.
SPOTIFY_QUIET_PAGES: int = 2

YANDEX_REQUEST_DELAY: float = 1.5    # seconds between Yandex API calls
YANDEX_TRACK_BATCH: int = 10         # tracks per metadata fetch
YANDEX_TIMEOUT: int = _env_int("YANDEX_TIMEOUT", 30)

SEARCH_CANDIDATES: int = 10          # results to score per query
MAX_QUERY_VARIANTS: int = 3          # query rewrites to try before giving up

PREMIERE_ENABLED: bool = (
    os.environ.get("PREMIERE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
)
# Accepts a bare id, a spotify:playlist: URI or an open.spotify.com link.
PREMIERE_PLAYLIST_ID: str = re.split(
    r"[/:]", os.environ.get("PREMIERE_PLAYLIST_ID", "").strip().split("?")[0]
)[-1]
PREMIERE_PLAYLIST_NAME = "Премьера"
PREMIERE_YANDEX_TYPE = "recentTracks"   # Yandex's internal name for "Премьера"
# These are brand-new releases, so one that is missing from Spotify on Friday
# often turns up a day or two later. The playlist only lives for a week.
PREMIERE_RETRY_AFTER = timedelta(hours=12)
PREMIERE_MAX_ATTEMPTS: int = 14

SPOTIFY_PLAYLIST_BATCH: int = 100    # Spotify API max items per playlist write
# A new edition means a burst of searches; pace them to stay off the rate limit.
SPOTIFY_REQUEST_DELAY: float = 0.5

SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"

DATA_DIR: str = os.environ.get("DATA_DIR", "/data")
STATE_DB: str = os.path.join(DATA_DIR, "sync.db")

# Flat caches written by earlier versions, imported once into the database.
LEGACY_SP_TO_YA: str = os.path.join(DATA_DIR, "synced_spotify_to_yandex.txt")
LEGACY_YA_TO_SP: str = os.path.join(DATA_DIR, "synced_yandex_to_spotify.txt")


def _require_env(name: str) -> str:
    """Return the value of an environment variable or exit with a clear error."""
    value = os.environ.get(name)
    if not value:
        raise SystemExit(
            f"FATAL: Required environment variable '{name}' is not set. "
            "Set it in Coolify and restart the container."
        )
    return value


def normalize_key(artist: str, title: str) -> str:
    """
    Build a stable cache key from artist + title.

    The exact formatting is load-bearing: keys imported from the pre-SQLite
    flat caches were written this way, and changing it would orphan every
    existing entry and re-sync the whole library.
    """
    return f"{artist.strip().lower()}|{title.strip().lower()}"


# ---------------------------------------------------------------------------
# Spotify client — fully headless, no browser, no stdin
# ---------------------------------------------------------------------------

def _get_spotify_access_token() -> str:
    """Exchange the refresh token for a fresh Spotify access token."""
    client_id = _require_env("SPOTIFY_CLIENT_ID")
    client_secret = _require_env("SPOTIFY_CLIENT_SECRET")
    refresh_token = _require_env("SPOTIFY_REFRESH_TOKEN")

    credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()

    response = http_client.post(
        SPOTIFY_TOKEN_URL,
        data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        timeout=15,
    )
    response.raise_for_status()
    token_data = response.json()

    scope: str = token_data.get("scope", "")
    if "user-library-modify" not in scope:
        logger.warning(
            "Spotify: token is missing the 'user-library-modify' scope — "
            "Yandex→Spotify likes will fail. Re-run get_spotify_token.py."
        )
    if PREMIERE_ENABLED and "playlist-modify-private" not in scope:
        logger.warning(
            "Spotify: token is missing the playlist scopes — the 'Премьера' "
            "playlist cannot be written. Re-run get_spotify_token.py and update "
            "SPOTIFY_REFRESH_TOKEN, or set PREMIERE_ENABLED=0."
        )
    return token_data["access_token"]


def build_spotify_client() -> spotipy.Spotify:
    """Build a Spotipy client with a freshly minted access token."""
    client = spotipy.Spotify(auth=_get_spotify_access_token())
    logger.info("Spotify: access token refreshed successfully.")
    return client


# ---------------------------------------------------------------------------
# Yandex Music client
# ---------------------------------------------------------------------------

def _patch_yandex_artist_model() -> None:
    """
    Tolerate artist payloads that arrive without an `id`.

    yandex-music declares Artist.id as required, but the API does return
    artists without one. The whole batch of tracks then fails to deserialise
    with "Artist.__init__() missing 1 required positional argument: 'id'",
    and those tracks silently vanish from the sync.
    """
    from yandex_music import Artist

    if getattr(Artist, "_id_optional_patch", False):
        return

    original = Artist.de_json.__func__

    def de_json(cls, data, client):  # noqa: ANN001
        if isinstance(data, dict) and "id" not in data:
            data = dict(data, id=None)
        return original(cls, data, client)

    Artist.de_json = classmethod(de_json)
    Artist._id_optional_patch = True


def build_yandex_client() -> YandexClient:
    """
    Build and initialise the Yandex Music client, verifying it is authenticated.

    A token issued for a different Yandex application is not rejected outright:
    /account/status answers 200 with an anonymous account, init() raises
    nothing, and every later call fails with `ownerOtherwiseUserBindingError`
    against /users/None/likes/tracks. Checking for a uid here turns that silent
    misconfiguration into an immediate, explicit failure.
    """
    _patch_yandex_artist_model()

    token = _require_env("YANDEX_TOKEN").strip()
    for prefix in ("OAuth ", "Bearer "):
        if token.startswith(prefix):
            token = token[len(prefix):].strip()

    proxy_url = os.environ.get("YANDEX_PROXY_URL") or None
    request = YandexRequest(proxy_url=proxy_url, timeout=YANDEX_TIMEOUT)
    if proxy_url:
        logger.info("Yandex: routing API calls through a proxy.")

    client = YandexClient(token=token, request=request).init()

    account = getattr(client.me, "account", None)
    if not account or not account.uid:
        raise RuntimeError(
            "YANDEX_TOKEN is not authenticated for Yandex Music: /account/status "
            "returned an anonymous account with no uid. The token is probably "
            "issued for a different Yandex application, or it has expired. "
            "Run get_yandex_token.py to mint a working one."
        )

    logger.info("Yandex: authenticated as uid=%s (%s).", account.uid, account.login)
    return client


# ---------------------------------------------------------------------------
# Spotify helpers
# ---------------------------------------------------------------------------

def _spotify_track_to_meta(track: dict) -> Optional[TrackMeta]:
    """Convert a Spotify track object into the matcher's representation."""
    if not track or not track.get("name"):
        return None
    artists = tuple(a["name"] for a in track.get("artists", []) if a.get("name"))
    if not artists:
        return None
    return TrackMeta(
        artists=artists,
        title=track["name"],
        duration_ms=track.get("duration_ms"),
        source_id=track.get("id"),
    )


def get_spotify_liked_tracks(sp: spotipy.Spotify, store: SyncStore) -> list[TrackMeta]:
    """
    Fetch Spotify liked tracks, newest first, stopping once the pages go quiet.

    The previous version read only the first 50, so liking more than that
    between runs silently dropped the overflow.
    """
    tracks: list[TrackMeta] = []
    quiet_pages = 0

    for page in range(SPOTIFY_MAX_PAGES):
        results = sp.current_user_saved_tracks(
            limit=SPOTIFY_PAGE_SIZE, offset=page * SPOTIFY_PAGE_SIZE
        )
        items = results.get("items", [])
        if not items:
            break

        page_has_new = False
        for item in items:
            meta = _spotify_track_to_meta(item.get("track"))
            if meta is None:
                continue
            tracks.append(meta)
            key = normalize_key(", ".join(meta.artists), meta.title)
            if store.should_attempt(SP_TO_YA, key):
                page_has_new = True

        quiet_pages = 0 if page_has_new else quiet_pages + 1
        if quiet_pages >= SPOTIFY_QUIET_PAGES or len(items) < SPOTIFY_PAGE_SIZE:
            break

    logger.info("Spotify: fetched %d liked tracks.", len(tracks))
    return tracks


def search_spotify_candidates(sp: spotipy.Spotify, query: str) -> list[TrackMeta]:
    """Run one Spotify search and return the results as candidates."""
    try:
        results = sp.search(q=query, type="track", limit=SEARCH_CANDIDATES)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Spotify search error for %r: %s", query, exc)
        raise

    candidates = []
    for track in results.get("tracks", {}).get("items", []):
        meta = _spotify_track_to_meta(track)
        if meta is not None:
            candidates.append(meta)
    return candidates


def _like_via_library(sp: spotipy.Spotify, track_id: str) -> None:
    """PUT /v1/me/library?uris=… — undocumented, but the one that works."""
    sp._put(f"me/library?uris=spotify:track:{track_id}")


def _like_via_tracks(sp: spotipy.Spotify, track_id: str) -> None:
    """PUT /v1/me/tracks?ids=… — the documented endpoint."""
    sp.current_user_saved_tracks_add([track_id])


# Write endpoints in the order they are tried. /me/library is first because
# /me/tracks currently answers 403 Forbidden for saves even with the
# user-library-modify scope granted, while reads from /me/tracks still work.
# The documented endpoint stays as a fallback in case that reverses again.
_LIKE_ENDPOINTS = (
    ("me/library", _like_via_library),
    ("me/tracks", _like_via_tracks),
)


def like_track_on_spotify(sp: spotipy.Spotify, track_id: str) -> bool:
    """
    Save a track to the user's Spotify library and confirm it landed.

    Reads the library back afterwards: a 2xx from the write says the request
    was accepted, not that the track is actually saved.
    """
    failures: list[str] = []
    for name, endpoint in _LIKE_ENDPOINTS:
        try:
            endpoint(sp, track_id)
            break
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{name}: {exc}")
    else:
        logger.warning("Failed to like track on Spotify (id=%s): %s",
                       track_id, " | ".join(failures))
        return False

    if failures:
        logger.info("Spotify: liked id=%s via a fallback endpoint (%s).",
                    track_id, failures[0].split(":")[0])

    try:
        contains = sp.current_user_saved_tracks_contains([track_id])
        if not contains or not contains[0]:
            logger.warning(
                "Spotify accepted the like for id=%s but the track is not in the "
                "library — treating as a failure so it is retried.", track_id,
            )
            return False
    except Exception as exc:  # noqa: BLE001
        # The write succeeded; only the read-back failed. Trust the write.
        logger.debug("Could not verify Spotify like for id=%s: %s", track_id, exc)

    return True


# ---------------------------------------------------------------------------
# Yandex helpers
# ---------------------------------------------------------------------------

def _yandex_track_to_meta(track) -> Optional[TrackMeta]:  # noqa: ANN001
    """Convert a Yandex track object into the matcher's representation."""
    if not track or not getattr(track, "title", None):
        return None
    artists = tuple(a.name for a in (track.artists or []) if getattr(a, "name", None))
    if not artists:
        return None

    # Yandex keeps "feat. X" and "Remastered" style qualifiers in a separate
    # `version` field; the matcher wants them attached to the title.
    title = track.title
    version = getattr(track, "version", None)
    if version:
        title = f"{title} ({version})"

    return TrackMeta(
        artists=artists,
        title=title,
        duration_ms=getattr(track, "duration_ms", None),
        source_id=str(track.id),
    )


def _short_track_id(track_short) -> str:  # noqa: ANN001
    """TrackShort ids look like "123:456" (track:album) or plain "123"."""
    return str(track_short.id).split(":")[0]


def get_yandex_liked_shorts(yandex: YandexClient) -> list:
    """
    Fetch every liked track reference, newest first.

    One cheap call returns the whole list, so the sync no longer works from a
    fixed-size window whose ordering the API never guaranteed — sorting by the
    like timestamp makes "most recent" explicit instead of assumed.
    """
    liked = yandex.users_likes_tracks()
    if not liked:
        return []
    shorts = [ts for ts in liked if ts.id is not None]
    shorts.sort(key=lambda ts: ts.timestamp or "", reverse=True)
    logger.info("Yandex: %d liked tracks in the library.", len(shorts))
    return shorts


def fetch_yandex_tracks(yandex: YandexClient, track_ids: Sequence[str]) -> list:
    """
    Fetch full track objects in batches, falling back to one-by-one.

    Reports the ids that could not be fetched at all, which the previous
    version discarded silently.
    """
    fetched: list = []
    missing: list[str] = []

    for start in range(0, len(track_ids), YANDEX_TRACK_BATCH):
        batch = list(track_ids[start:start + YANDEX_TRACK_BATCH])
        try:
            time.sleep(YANDEX_REQUEST_DELAY)
            result = yandex.tracks(batch)
            if result:
                fetched.extend(result)
                continue
        except Exception as exc:  # noqa: BLE001
            logger.warning("Batch fetch failed (%d tracks), retrying one by one: %s",
                           len(batch), exc)

        for track_id in batch:
            try:
                time.sleep(YANDEX_REQUEST_DELAY * 0.5)
                single = yandex.tracks([track_id])
                if single:
                    fetched.extend(single)
                else:
                    missing.append(track_id)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Could not fetch Yandex track %s: %s", track_id, exc)
                missing.append(track_id)

    if missing:
        logger.warning("Yandex: %d track(s) could not be fetched: %s",
                       len(missing), ", ".join(missing[:10]))
    return fetched


def search_yandex_candidates(yandex: YandexClient, query: str) -> list[TrackMeta]:
    """Run one Yandex search and return the results as candidates."""
    time.sleep(YANDEX_REQUEST_DELAY)
    result = yandex.search(query, type_="track")
    if not result or not result.tracks or not result.tracks.results:
        return []

    candidates = []
    for track in result.tracks.results[:SEARCH_CANDIDATES]:
        meta = _yandex_track_to_meta(track)
        if meta is not None:
            candidates.append((meta, track))
    # Keep the raw objects around so the caller can call .like() on the winner.
    return candidates


def like_track_on_yandex(yandex: YandexClient, track) -> bool:  # noqa: ANN001
    """Like a track on Yandex Music."""
    time.sleep(YANDEX_REQUEST_DELAY)
    try:
        return bool(track.like())
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to like Yandex track id=%s: %s", track.id, exc)
        return False


# ---------------------------------------------------------------------------
# Matching driver
# ---------------------------------------------------------------------------

def find_match(source: TrackMeta, search, threshold: float):  # noqa: ANN001
    """
    Search for `source` using progressively looser queries.

    Returns (match, score, best_seen). `match` is None when nothing cleared the
    threshold; `best_seen` is the highest score any candidate reached, which
    makes near-misses visible in the logs instead of indistinguishable from
    "no results at all".

    Raises whatever the search callable raises, so the caller can tell a
    transient API failure apart from a genuine miss.
    """
    best_seen = 0.0
    for query in matching.query_variants(source)[:MAX_QUERY_VARIANTS]:
        candidates = search(query)
        if not candidates:
            continue
        metas = [c[0] if isinstance(c, tuple) else c for c in candidates]
        match, value = matching.pick_best(source, metas, threshold)
        best_seen = max(best_seen, value)
        if match is not None:
            for candidate in candidates:
                if (candidate[0] if isinstance(candidate, tuple) else candidate) is match:
                    return candidate, value, best_seen
    return None, 0.0, best_seen


# ---------------------------------------------------------------------------
# Sync directions
# ---------------------------------------------------------------------------

def sync_spotify_to_yandex(sp: spotipy.Spotify, yandex: YandexClient,
                           store: SyncStore) -> None:
    """Sync Spotify liked tracks → Yandex Music likes."""
    logger.info("— Syncing Spotify → Yandex Music …")

    try:
        spotify_tracks = get_spotify_liked_tracks(sp, store)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to fetch Spotify liked tracks: %s", exc)
        return

    added = skipped = not_found = errors = 0

    for source in spotify_tracks:
        key = normalize_key(", ".join(source.artists), source.title)
        if not store.should_attempt(SP_TO_YA, key):
            skipped += 1
            continue

        try:
            match, value, best_seen = find_match(
                source, lambda q: search_yandex_candidates(yandex, q), MATCH_THRESHOLD
            )
        except Exception as exc:  # noqa: BLE001
            # A transient failure says nothing about the track. Record it as an
            # error so the next run tries again instead of retiring the track.
            logger.warning("Yandex search failed for %r: %s", source.label(), exc)
            store.mark_error(SP_TO_YA, key, str(exc))
            errors += 1
            continue

        if match is None:
            logger.info("NOT FOUND on Yandex: %r (best candidate scored %.2f)",
                        source.label(), best_seen)
            store.mark_not_found(SP_TO_YA, key, best_score=best_seen)
            not_found += 1
            continue

        meta, raw_track = match
        if like_track_on_yandex(yandex, raw_track):
            store.mark_synced(SP_TO_YA, key, src_id=source.source_id,
                              dst_id=meta.source_id, score=value)
            # Suppress the echo: this track is now liked on Yandex, and the
            # other direction must not treat it as a new Yandex like.
            store.mark_synced(YA_TO_SP, str(meta.source_id), dst_id=source.source_id,
                              score=value, detail="mirrored from Spotify→Yandex")
            logger.info("✅ LIKED on Yandex: %r (%.2f)", meta.label(), value)
            added += 1
        else:
            store.mark_error(SP_TO_YA, key, "like failed")
            errors += 1

    logger.info("Spotify→Yandex: Added: %d | Skipped: %d | Not found: %d | Errors: %d",
                added, skipped, not_found, errors)


def sync_yandex_to_spotify(sp: spotipy.Spotify, yandex: YandexClient,
                           store: SyncStore) -> None:
    """Sync Yandex Music liked tracks → Spotify likes."""
    logger.info("— Syncing Yandex Music → Spotify …")

    try:
        shorts = get_yandex_liked_shorts(yandex)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to fetch Yandex liked tracks: %s", exc)
        return

    # Diff before fetching metadata: in the steady state this makes the whole
    # direction free, instead of paying for a hundred track lookups every run.
    pending = [_short_track_id(ts) for ts in shorts]
    pending = [tid for tid in pending if store.should_attempt(YA_TO_SP, tid)]
    skipped = len(shorts) - len(pending)

    if not pending:
        logger.info("Yandex→Spotify: nothing new (%d already processed).", skipped)
        return

    logger.info("Yandex→Spotify: %d new track(s) to look up.", len(pending))
    tracks = fetch_yandex_tracks(yandex, pending)

    added = not_found = errors = 0

    for track in tracks:
        source = _yandex_track_to_meta(track)
        if source is None:
            continue
        yandex_id = str(track.id)

        try:
            match, value, best_seen = find_match(
                source, lambda q: search_spotify_candidates(sp, q), MATCH_THRESHOLD
            )
        except Exception as exc:  # noqa: BLE001
            store.mark_error(YA_TO_SP, yandex_id, str(exc))
            errors += 1
            continue

        if match is None:
            logger.info("NOT FOUND on Spotify: %r (best candidate scored %.2f)",
                        source.label(), best_seen)
            store.mark_not_found(YA_TO_SP, yandex_id, best_score=best_seen)
            not_found += 1
            continue

        if like_track_on_spotify(sp, match.source_id):
            store.mark_synced(YA_TO_SP, yandex_id, src_id=yandex_id,
                              dst_id=match.source_id, score=value)
            # Mirror into the other direction so Spotify→Yandex skips it.
            store.mark_synced(SP_TO_YA,
                              normalize_key(", ".join(match.artists), match.title),
                              dst_id=yandex_id, score=value,
                              detail="mirrored from Yandex→Spotify")
            logger.info("✅ LIKED on Spotify: %r (%.2f)", match.label(), value)
            added += 1
        else:
            store.mark_error(YA_TO_SP, yandex_id, "like failed")
            errors += 1

    logger.info("Yandex→Spotify: Added: %d | Skipped: %d | Not found: %d | Errors: %d",
                added, skipped, not_found, errors)


# ---------------------------------------------------------------------------
# Weekly "Премьера" playlist
# ---------------------------------------------------------------------------

def _yandex_get(yandex: YandexClient, path: str) -> dict:
    time.sleep(YANDEX_REQUEST_DELAY)
    return yandex.request.get(f"{yandex.base_url}/{path}") or {}


def get_premiere_track_ids(yandex: YandexClient) -> list[str]:
    """
    Fetch the track ids of the current "Премьера" edition, in playlist order.

    Tries the dedicated endpoint first, then /feed, which carries all the
    generated playlists at once. Works on the raw JSON because yandex-music 2.x
    has no wrapper for the former, and its playlist models raise on any missing
    field although only the ids matter here.
    """
    playlist: Optional[dict] = None
    try:
        playlist = _yandex_get(
            yandex, f"playlists/personal/{PREMIERE_YANDEX_TYPE}"
        ).get("data")
    except Exception as exc:  # noqa: BLE001
        logger.info("Yandex: direct 'Премьера' lookup failed (%s), trying the feed.", exc)

    if not playlist:
        generated = _yandex_get(yandex, "feed").get("generated_playlists") or []
        by_type = {g.get("type"): g.get("data") for g in generated}
        playlist = by_type.get(PREMIERE_YANDEX_TYPE)
        if not playlist:
            raise LookupError(
                f"Yandex returned no '{PREMIERE_YANDEX_TYPE}' playlist "
                f"(available: {', '.join(sorted(map(str, by_type))) or 'none'})"
            )

    tracks = playlist.get("tracks") or []
    # Both endpoints may embed only a preview of the track list.
    if not tracks or len(tracks) < (playlist.get("track_count") or 0):
        owner = playlist["owner"]["uid"]
        tracks = _yandex_get(
            yandex, f"users/{owner}/playlists/{playlist['kind']}"
        ).get("tracks") or []

    # Ids look like 123 or "123:456" (track:album).
    ids = (str(track["id"]).split(":")[0] for track in tracks if track.get("id"))
    return list(dict.fromkeys(ids))


def _search_spotify_paced(sp: spotipy.Spotify, query: str) -> list[TrackMeta]:
    time.sleep(SPOTIFY_REQUEST_DELAY)
    return search_spotify_candidates(sp, query)


def match_premiere_tracks(sp: spotipy.Spotify, yandex: YandexClient, store: SyncStore,
                          track_ids: Sequence[str]) -> int:
    """
    Look up the tracks that have no Spotify match yet and record the results.

    Returns how many could not be looked up because of an error, as opposed to
    being genuinely absent from Spotify.
    """
    pending = [
        tid for tid in track_ids
        if store.should_attempt(PREMIERE, tid, retry_after=PREMIERE_RETRY_AFTER,
                                max_attempts=PREMIERE_MAX_ATTEMPTS)
    ]
    if not pending:
        return 0

    logger.info("Премьера: %d track(s) to look up on Spotify.", len(pending))
    unresolved = len(pending)

    for track in fetch_yandex_tracks(yandex, pending):
        source = _yandex_track_to_meta(track)
        if source is None:
            continue
        yandex_id = str(track.id)

        try:
            match, value, best_seen = find_match(
                source, lambda q: _search_spotify_paced(sp, q), MATCH_THRESHOLD
            )
        except Exception as exc:  # noqa: BLE001
            store.mark_error(PREMIERE, yandex_id, str(exc))
            continue

        unresolved -= 1
        if match is None:
            logger.info("NOT FOUND on Spotify: %r (best candidate scored %.2f)",
                        source.label(), best_seen)
            store.mark_not_found(PREMIERE, yandex_id, best_score=best_seen)
        else:
            store.mark_synced(PREMIERE, yandex_id, src_id=yandex_id,
                              dst_id=match.source_id, score=value)
    return unresolved


def write_spotify_playlist(sp: spotipy.Spotify, playlist_id: str,
                           uris: Sequence[str], description: str) -> None:
    """
    Replace a playlist's contents and description.

    Goes through spotipy's raw helpers because the pinned version still writes
    to /playlists/{id}/tracks, which Spotify replaced with /items in 2026.
    """
    path = f"playlists/{playlist_id}/items"
    # PUT drops whatever was there; anything past the first batch is appended.
    sp._put(path, payload={"uris": list(uris[:SPOTIFY_PLAYLIST_BATCH])})
    for start in range(SPOTIFY_PLAYLIST_BATCH, len(uris), SPOTIFY_PLAYLIST_BATCH):
        sp._post(path, payload={"uris": list(uris[start:start + SPOTIFY_PLAYLIST_BATCH])})

    try:
        sp._put(f"playlists/{playlist_id}", payload={"description": description})
    except Exception as exc:  # noqa: BLE001
        # Cosmetic only: the tracks are already in place.
        logger.warning("Could not update the playlist description: %s", exc)


def sync_premiere(sp: spotipy.Spotify, yandex: YandexClient, store: SyncStore) -> None:
    """
    Mirror Yandex's weekly "Премьера" playlist into a Spotify playlist.

    Runs on every pass rather than on a Friday timer: a new edition is noticed
    because the track list changed, so nothing depends on the exact moment
    Yandex publishes it or on the daemon being up at that moment. Matches are
    remembered, so between editions this costs a request or two to Yandex and
    none to Spotify.
    """
    logger.info("— Mirroring 'Премьера' → Spotify playlist …")

    try:
        track_ids = get_premiere_track_ids(yandex)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to fetch 'Премьера' from Yandex: %s", exc)
        return
    if not track_ids:
        logger.warning("Премьера: Yandex returned an empty playlist, keeping the old one.")
        return

    errors = match_premiere_tracks(sp, yandex, store, track_ids)

    rows = [store.get(PREMIERE, tid) for tid in track_ids]
    uris = list(dict.fromkeys(
        f"spotify:track:{row['dst_id']}" for row in rows if row and row["dst_id"]
    ))
    # More failures than matches means an outage, not a new edition. Keep last
    # week's playlist rather than replacing it with a handful of tracks.
    if not uris or errors > len(uris):
        logger.warning("Премьера: only %d of %d tracks matched (%d errors), "
                       "keeping the old playlist.", len(uris), len(track_ids), errors)
        return

    saved_id, saved_uris = store.get_playlist(PREMIERE) or (None, [])
    playlist_id = PREMIERE_PLAYLIST_ID or saved_id
    if playlist_id == saved_id and uris == saved_uris:
        logger.info("Премьера: no changes (%d tracks).", len(uris))
        return

    today = datetime.now(timezone.utc).strftime("%d.%m.%Y")
    description = (f"Премьера из Яндекс Музыки. Обновлено {today}, "
                   f"найдено {len(uris)} из {len(track_ids)}.")
    try:
        if not playlist_id:
            playlist_id = sp._post("me/playlists", payload={
                "name": PREMIERE_PLAYLIST_NAME, "public": False, "description": description,
            })["id"]
            # Remember it before writing: if the write fails, the next run must
            # reuse this playlist instead of creating another.
            store.save_playlist(PREMIERE, playlist_id, [])
            logger.info("Премьера: created Spotify playlist %s.", playlist_id)
        write_spotify_playlist(sp, playlist_id, uris, description)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to write the 'Премьера' playlist: %s", exc)
        return

    store.save_playlist(PREMIERE, playlist_id, uris)
    logger.info("✅ Премьера updated: %d of %d tracks → "
                "https://open.spotify.com/playlist/%s",
                len(uris), len(track_ids), playlist_id)


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

def bootstrap(sp: spotipy.Spotify, yandex: YandexClient, store: SyncStore) -> None:
    """
    Prepare state on first run.

    Flat caches from earlier versions are imported so their history is kept.
    Only when there is nothing at all to import does a direction get a baseline
    snapshot of the existing library, which marks what is already there as
    handled rather than flooding the other service with a full back-catalogue.
    """
    store.import_legacy_cache(SP_TO_YA, LEGACY_SP_TO_YA)
    store.import_legacy_cache(YA_TO_SP, LEGACY_YA_TO_SP)

    if store.is_empty(SP_TO_YA):
        logger.info("Bootstrapping Spotify→Yandex baseline …")
        keys = []
        for page in range(SPOTIFY_MAX_PAGES):
            results = sp.current_user_saved_tracks(
                limit=SPOTIFY_PAGE_SIZE, offset=page * SPOTIFY_PAGE_SIZE
            )
            items = results.get("items", [])
            if not items:
                break
            for item in items:
                meta = _spotify_track_to_meta(item.get("track"))
                if meta is not None:
                    keys.append(normalize_key(", ".join(meta.artists), meta.title))
            if len(items) < SPOTIFY_PAGE_SIZE:
                break
        logger.info("Bootstrap: %d Spotify tracks recorded as baseline.",
                    store.bulk_mark_synced(SP_TO_YA, keys))

    if store.is_empty(YA_TO_SP):
        logger.info("Bootstrapping Yandex→Spotify baseline …")
        ids = [_short_track_id(ts) for ts in get_yandex_liked_shorts(yandex)]
        logger.info("Bootstrap: %d Yandex tracks recorded as baseline.",
                    store.bulk_mark_synced(YA_TO_SP, ids))


# ---------------------------------------------------------------------------
# Main sync job
# ---------------------------------------------------------------------------

def sync_job() -> None:
    """One full pass: likes in both directions, then the weekly playlist."""
    logger.info("=" * 60)
    logger.info("Starting sync job …")
    logger.info("=" * 60)

    try:
        sp = build_spotify_client()
        yandex = build_yandex_client()
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to initialise API clients: %s", exc)
        return

    try:
        with SyncStore(STATE_DB) as store:
            bootstrap(sp, yandex, store)
            sync_spotify_to_yandex(sp, yandex, store)
            sync_yandex_to_spotify(sp, yandex, store)
            if PREMIERE_ENABLED:
                sync_premiere(sp, yandex, store)
            logger.info("State: Spotify→Yandex %s | Yandex→Spotify %s",
                        store.counts(SP_TO_YA), store.counts(YA_TO_SP))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Sync job failed: %s", exc)
        return

    logger.info("-" * 60)
    logger.info("Sync complete. Next run in %d hour(s).", SYNC_INTERVAL_HOURS)
    logger.info("=" * 60)


def _check_data_dir() -> None:
    """Fail fast if the state directory is not writable."""
    os.makedirs(DATA_DIR, exist_ok=True)
    probe = os.path.join(DATA_DIR, ".write-test")
    try:
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
    except OSError as exc:
        raise SystemExit(
            f"FATAL: DATA_DIR '{DATA_DIR}' is not writable ({exc}). Sync state "
            "would be lost on every restart. Check the volume's ownership — the "
            "container runs as a non-root user."
        )


def main() -> None:
    logger.info("Spotify ↔ Yandex Music bidirectional sync daemon starting up.")
    logger.info("Sync interval: every %d hour(s). Match threshold: %.2f.",
                SYNC_INTERVAL_HOURS, MATCH_THRESHOLD)
    _check_data_dir()

    logger.info("Running initial sync now …")
    sync_job()

    schedule.every(SYNC_INTERVAL_HOURS).hours.do(sync_job)

    while True:
        try:
            schedule.run_pending()
        except Exception as exc:  # noqa: BLE001
            # Never let one bad run kill the daemon.
            logger.exception("Scheduler error: %s", exc)
        time.sleep(30)


if __name__ == "__main__":
    main()
