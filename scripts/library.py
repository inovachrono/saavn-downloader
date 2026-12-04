"""The local database: cached JioSaavn answers and the throttle's state, shared between runs."""
import json
import os
import random
import sqlite3
import time

import requests

from .helper import ANDROID_PARAMS, RateLimited, SaavnError, api_get, api_post, url_token, webapi_get

DAY = 86400
GONE_TTL = 7 * DAY
EXPIRY_SPREAD = 0.2
SCHEMA_VERSION = 1


def _has_songs(answer, params):
    return isinstance(answer, dict) and bool(answer.get("songs"))


class Policy:
    def __init__(self, keys, ttl, valid, ignore=(), fallback_only=False):
        self.keys = keys
        self.ttl = ttl
        self.valid = valid
        # parameters that don't change the answer's identity, e.g. a page size
        self.ignore = ignore
        # stored, but only used when jiosaavn can't be asked (playlists get edited)
        self.fallback_only = fallback_only


POLICIES = {
    "content.getAlbumDetails": Policy(("albumid",), 30 * DAY, _has_songs),
    "song.getDetails": Policy(("pids",), 30 * DAY, lambda a, p: isinstance(a, dict) and p["pids"] in a),
    "playlist.getDetails": Policy(("listid",), 7 * DAY, _has_songs, fallback_only=True),
    "artist.getArtistPageDetails": Policy(
        ("artistId",), 7 * DAY, lambda a, p: isinstance(a, dict) and bool(a.get("topAlbums") or a.get("topSongs"))),
    "show.getHomePage": Policy(("show_id",), 7 * DAY, lambda a, p: isinstance(a, dict) and bool(a.get("seasons"))),
    "show.getAllEpisodes": Policy(("show_id", "season_number"), 7 * DAY, lambda a, p: isinstance(a, list) and bool(a),
                                  ignore=("n", "sort_order")),
}
POST_CALLS = {"song.getDetails"}
LIST_TTL = 7 * DAY
# where webapi.get puts the ID for each page type
URL_IDS = {
    "album": lambda d: d.get("id"),
    "playlist": lambda d: d.get("id"),
    "artist": lambda d: d.get("artistId"),
    "song": lambda d: (d.get("songs") or [{}])[0].get("id"),
}


def cache_key(call, params, keys):
    return call + "?" + "&".join(f"{k}={params[k]}" for k in sorted(keys))


class FileLock:
    """Stops two runs from using the same database at once. The OS releases it if the process dies."""

    def __init__(self, path):
        self.file = open(path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise SaavnError(f"Another run is using {path[:-len('.lock')]}") from None

    def release(self):
        self.file.close()


class Database:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.lock = FileLock(self.path + ".lock")
        try:
            self.conn = sqlite3.connect(self.path, timeout=10)
            self.conn.execute("PRAGMA busy_timeout = 10000")
            self.migrate()
        except BaseException:
            if getattr(self, "conn", None) is not None:
                self.conn.close()
            self.lock.release()
            raise

    def migrate(self):
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise SaavnError(f"{self.path} was made by a newer version of this script")
        if version < 1:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS api_cache (
                    key TEXT PRIMARY KEY, response TEXT, fetched_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL, gone_since INTEGER);
                CREATE TABLE IF NOT EXISTS url_ids (
                    type TEXT NOT NULL, token TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY (type, token));
                CREATE TABLE IF NOT EXISTS throttle (key TEXT PRIMARY KEY, value REAL);
            """)
        self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.conn.commit()

    def close(self):
        self.conn.close()
        self.lock.release()

    def get_row(self, key):
        return self.conn.execute(
            "SELECT response, fetched_at, expires_at, gone_since FROM api_cache WHERE key = ?", (key,)).fetchone()

    def put_row(self, key, response, fetched_at, expires_at, gone_since):
        self.conn.execute(
            "INSERT OR REPLACE INTO api_cache (key, response, fetched_at, expires_at, gone_since) VALUES (?, ?, ?, ?, ?)",
            (key, response, fetched_at, expires_at, gone_since))
        self.conn.commit()

    def get_url_id(self, kind, token):
        row = self.conn.execute("SELECT id FROM url_ids WHERE type = ? AND token = ?", (kind, token)).fetchone()
        return row and row[0]

    def put_url_id(self, kind, token, item_id):
        self.conn.execute("INSERT OR REPLACE INTO url_ids (type, token, id) VALUES (?, ?, ?)", (kind, token, item_id))
        self.conn.commit()

    # the throttle's state, so a rerun right after a 403 doesn't ask again
    def get(self, key):
        row = self.conn.execute("SELECT value FROM throttle WHERE key = ?", (key,)).fetchone()
        return row and row[0]

    def set(self, key, value):
        self.conn.execute("INSERT OR REPLACE INTO throttle (key, value) VALUES (?, ?)", (key, value))
        self.conn.commit()


class Api:
    """JioSaavn's read calls, answered from the database when possible. Without a database it only passes calls on."""

    def __init__(self, session, db=None, offline=False, refresh=False, clock=time.time, rand=random.uniform):
        self.session = session
        self.db = db
        self.offline = offline
        self.refresh = refresh
        self.clock = clock
        self.rand = rand

    def network(self, call, params):
        if self.offline:
            raise SaavnError(f"{call} isn't cached, and --no-api is on")
        if call in POST_CALLS:
            return api_post(self.session, {**ANDROID_PARAMS, "__call": call, **params})
        return api_get(self.session, call, **params)

    def expiry(self, now, ttl):
        return int(now + ttl * self.rand(1 - EXPIRY_SPREAD, 1 + EXPIRY_SPREAD))

    def call(self, call, **params):
        policy = POLICIES.get(call)
        extra = set(params) - set(policy.keys) - set(policy.ignore) if policy else None
        if self.db is None or policy is None or extra:
            return self.network(call, params)
        params = {k: str(v) if k in policy.keys else v for k, v in params.items()}
        key = cache_key(call, params, policy.keys)
        return self.cached(key, lambda: self.network(call, params), policy.ttl,
                           lambda answer: policy.valid(answer, params), policy.fallback_only)

    def cached(self, key, fetch, ttl, valid, fallback_only=False, gone=None):
        """valid: the answer is good and worth keeping. gone: jiosaavn has nothing for this (default: any answer
        that isn't valid and isn't an error message)."""
        if gone is None:
            def gone(answer):
                return not (isinstance(answer, dict) and answer.get("error"))
        now = int(self.clock())
        row = self.db.get_row(key)
        stored, _, expires_at, gone_since = row if row else (None, None, 0, None)
        use_stored = self.offline or not (self.refresh or fallback_only or now >= expires_at)
        if row and use_stored:
            if gone_since or stored is None:
                return {}
            return json.loads(stored)
        try:
            answer = fetch()
        except (RateLimited, requests.RequestException, SaavnError, ValueError) as e:
            if stored is not None and not gone_since:
                print(f"Using saved details from {time.strftime('%Y-%m-%d', time.localtime(row[1]))} ({e})")
                return json.loads(stored)
            raise
        if valid(answer):
            self.db.put_row(key, json.dumps(answer), now, self.expiry(now, ttl), None)
        elif gone(answer):
            # jiosaavn answered with nothing: remember that, and keep what it said before
            self.db.put_row(key, stored, now, self.expiry(now, GONE_TTL), gone_since or now)
        return answer

    def url_id(self, page_url, kind, **params):
        """The ID behind a page URL; a page's ID never changes, so it's kept for good."""
        token = url_token(page_url)
        if self.db is not None:
            item_id = self.db.get_url_id(kind, token)
            if item_id:
                return item_id
        if self.offline:
            raise SaavnError(f"{page_url} isn't cached, and --no-api is on")
        data = webapi_get(self.session, page_url, kind, **params)
        item_id = URL_IDS[kind](data) if isinstance(data, dict) else None
        if item_id and self.db is not None:
            self.db.put_url_id(kind, token, str(item_id))
        return item_id and str(item_id)

    def cached_list(self, name, params, fetch):
        """A list fetched as several pages, kept as one entry so the pages can't drift apart.
        fetch returns (items, complete); a list cut short is used but not kept."""
        if self.db is None:
            return fetch()[0]
        key = cache_key(name, {k: str(v) for k, v in params.items()}, params)
        result = {}

        def fetch_all():
            items, complete = fetch()
            result["complete"] = complete
            return items

        items = self.cached(key, fetch_all, LIST_TTL, lambda items: bool(items) and result["complete"],
                            gone=lambda items: not items and result["complete"])
        return items if isinstance(items, list) else []
