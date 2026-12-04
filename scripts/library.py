"""The local database: cached JioSaavn answers, the throttle's state, and the song files in each library."""
import json
import os
import random
import re
import sqlite3
import time
import unicodedata

import requests

from .helper import ANDROID_PARAMS, RateLimited, SaavnError, api_get, api_post, url_token, webapi_get

DAY = 86400
GONE_TTL = 7 * DAY
EXPIRY_SPREAD = 0.2
SCHEMA_VERSION = 2
AUDIO_EXTENSIONS = (".mp4", ".mp3", ".m4a")
# fields an album needs before it can be trusted from an import: tags and download links come from them
ALBUM_FIELDS = ("primary_artists", "image")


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
        if version < 2:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS libraries (name TEXT PRIMARY KEY, root TEXT);
                CREATE TABLE IF NOT EXISTS files (
                    library TEXT NOT NULL REFERENCES libraries(name), path TEXT NOT NULL,
                    collection TEXT NOT NULL, collection_id TEXT NOT NULL DEFAULT '', song_id TEXT NOT NULL,
                    size INTEGER, requested_kbps INTEGER, fallback_status INTEGER, downloaded_at INTEGER,
                    status TEXT NOT NULL DEFAULT 'present', PRIMARY KEY (library, path));
                CREATE UNIQUE INDEX IF NOT EXISTS files_item ON files (library, collection, collection_id, song_id);
                CREATE INDEX IF NOT EXISTS files_song ON files (collection, collection_id, song_id);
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


def clean_path(path):
    """A path as stored: relative, / separators, Unicode NFC."""
    path = unicodedata.normalize("NFC", path.replace("\\", "/"))
    return path[2:] if path.startswith("./") else path


_ID = r"\[([^\]/]+)\]"
_PATTERNS = [
    # albums from an artist page count as albums, so the album URL finds them too
    (re.compile(rf"^Artists/[^/]* {_ID}/[^/]* {_ID}/[^/]* {_ID}\.\w+$"), lambda m: ("album", m[2], m[3])),
    (re.compile(rf"^Artists/[^/]* {_ID}/[^/]* {_ID}\.\w+$"), lambda m: ("artist", m[1], m[2])),
    (re.compile(rf"^Albums/[^/]* {_ID}/[^/]* {_ID}\.\w+$"), lambda m: ("album", m[1], m[2])),
    (re.compile(rf"^Playlists/[^/]* {_ID}/[^/]* {_ID}\.\w+$"), lambda m: ("playlist", m[1], m[2])),
    (re.compile(rf"^Songs/[^/]* {_ID}\.\w+$"), lambda m: ("song", "", m[1])),
    (re.compile(rf"^Shows/[^/]* {_ID}/[^/]*/[^/]* {_ID}\.\w+$"), lambda m: ("show", m[1], m[2])),
]


def parse_path(path):
    """(collection, collection id, song id) for a file the app wrote, or None for anything else (e.g. YouTube/)."""
    path = clean_path(path)
    if not path.lower().endswith(AUDIO_EXTENSIONS):
        return None
    for pattern, item in _PATTERNS:
        m = pattern.match(path)
        if m:
            return item(m)
    return None


def read_listing(text):
    """(size, path) pairs from 'size|./path' or 'size<TAB>path' lines."""
    for line in text.splitlines():
        size, sep, path = line.partition("|") if "|" in line else line.partition("\t")
        if sep and size.strip().isdigit():
            yield int(size), path.strip()


class Library:
    """The song files in one library: a local folder, or one known only from a listing (e.g. a phone)."""

    def __init__(self, db, name=None, root=None, clock=time.time):
        self.db = db
        self.root = os.path.abspath(root) if root else None
        self.name = name or clean_path(self.root)
        self.clock = clock
        db.conn.execute("INSERT INTO libraries (name, root) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET root = "
                        "COALESCE(excluded.root, root)", (self.name, self.root))
        db.conn.commit()

    def relative(self, location):
        return clean_path(os.path.relpath(location, self.root))

    def check(self, item, write=True):
        """Why to skip this song, or None to go ahead. A present row here whose file is gone is marked missing,
        or moved to the file's new name if it was renamed; write=False (a dry run) leaves the rows as they are."""
        rows = self.db.conn.execute(
            "SELECT library, path, status FROM files WHERE collection = ? AND collection_id = ? AND song_id = ?",
            item).fetchall()
        if any(status == "deleted" for _, _, status in rows):
            return "removed on purpose"
        for library, path, status in rows:
            if status != "present":
                continue
            if library != self.name:
                return f"already in {library}"
            if self.root and os.path.isfile(os.path.join(self.root, path)):
                return "already downloaded"
            renamed = self.find_renamed(path, item)
            if renamed:
                if write:
                    self.upsert(renamed, item, os.path.getsize(os.path.join(self.root, renamed)))
                return "already downloaded"
            if write:
                self.set_status(path, "missing")
        return None

    def find_renamed(self, path, item):
        """The file of this song if it was renamed in its folder (the [id] stays in the name), else None."""
        folder = os.path.join(self.root, os.path.dirname(path))
        if not os.path.isdir(folder):
            return None
        for filename in os.listdir(folder):
            renamed = clean_path(os.path.join(os.path.dirname(path), filename))
            if renamed != path and parse_path(renamed) == item:
                return renamed
        return None

    def record(self, location, item, requested_kbps=None, fallback_status=None, downloaded=False):
        path = self.relative(location)
        size = os.path.getsize(location) if os.path.isfile(location) else None
        self.upsert(path, item, size, requested_kbps, fallback_status, int(self.clock()) if downloaded else None)

    def upsert(self, path, item, size, requested_kbps=None, fallback_status=None, downloaded_at=None, status="present",
               commit=True):
        # INSERT OR REPLACE also drops another row of the same song in the same collection, e.g. under an old title
        old = self.db.conn.execute(
            "SELECT requested_kbps, fallback_status, downloaded_at FROM files WHERE library = ? AND path = ?",
            (self.name, path)).fetchone() or (None, None, None)
        self.db.conn.execute(
            "INSERT OR REPLACE INTO files (library, path, collection, collection_id, song_id, size, requested_kbps, "
            "fallback_status, downloaded_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.name, path, *item, size, requested_kbps or old[0], fallback_status or old[1],
             downloaded_at or old[2], status))
        if commit:
            self.db.conn.commit()

    def set_status(self, path, status, commit=True):
        self.db.conn.execute("UPDATE files SET status = ? WHERE library = ? AND path = ?", (status, self.name, path))
        if commit:
            self.db.conn.commit()

    def scan(self, entries):
        """Record (size, path) entries as present; rows of this library that weren't seen become missing.
        Returns (recorded, skipped, now missing)."""
        seen, skipped = set(), 0
        for size, path in entries:
            path = clean_path(path)
            item = parse_path(path)
            if item is None:
                skipped += 1
                continue
            self.upsert(path, item, size, commit=False)
            seen.add(path)
        missing = 0
        for (path,) in self.db.conn.execute(
                "SELECT path FROM files WHERE library = ? AND status = 'present'", (self.name,)).fetchall():
            if path not in seen:
                self.set_status(path, "missing", commit=False)
                missing += 1
        self.db.conn.commit()
        return len(seen), skipped, missing

    def scan_folder(self):
        def entries():
            for folder, _, names in os.walk(self.root):
                for filename in names:
                    full = os.path.join(folder, filename)
                    yield os.path.getsize(full), self.relative(full)
        return self.scan(entries())

    def forget(self, target):
        """Mark a file, or every file of a song ID, as removed on purpose so it isn't downloaded again.
        Returns how many were marked."""
        path = clean_path(os.path.relpath(target, self.root) if self.root and os.path.isabs(target) else target)
        item = parse_path(path)
        if item:
            self.upsert(path, item, None, status="deleted")
            return 1
        marked = self.db.conn.execute("UPDATE files SET status = 'deleted' WHERE song_id = ?", (target,)).rowcount
        self.db.conn.commit()
        return marked


def import_albums(db, albums, clock=time.time, rand=random.uniform):
    """Load saved album answers (a dict of id -> answer, as in albums.json) into the cache.
    Returns (imported, rejected ids). Albums missing fields the tags or downloads need are rejected."""
    api = Api(None, db, clock=clock, rand=rand)
    now = int(clock())
    imported, rejected = 0, []
    for album_id, album in (albums.items() if isinstance(albums, dict) else ((a.get("albumid"), a) for a in albums)):
        songs = album.get("songs") if isinstance(album, dict) else None
        if not songs or any(not album.get(f) for f in ALBUM_FIELDS) or any(
                not s.get("encrypted_media_url") for s in songs):
            rejected.append(str(album_id))
            continue
        key = cache_key("content.getAlbumDetails", {"albumid": str(album_id)}, ("albumid",))
        db.put_row(key, json.dumps(album), now, api.expiry(now, POLICIES["content.getAlbumDetails"].ttl), None)
        if album.get("perma_url"):
            db.put_url_id("album", url_token(album["perma_url"]), str(album_id))
        imported += 1
    return imported, rejected
