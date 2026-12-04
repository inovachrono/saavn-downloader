# Plan: a local library database

## Goal

Keep a local record of two things:

1. **What JioSaavn told us:** album, song, artist and show details, saved with the time they were fetched, so repeat lookups don't call the API.
2. **What the user has:** every song file in each of their libraries (the download folder, the phone), with its JioSaavn IDs and path, so the app knows what's already there without matching titles.

And make the app gentler on JioSaavn, which rate-limits after bursts.

Today the app keeps neither record. It calls the API for every album or song it touches, even when everything is already downloaded. It decides whether a song is downloaded only by checking whether a file with the expected name exists in the current download folder.

## What the code does now

- All API traffic goes through `api_get`, `webapi_get` (which calls `api_get`) and `api_post` in `scripts/helper.py`. Read calls and account calls share them:
  - `library.getAll` and `library.add` use `api_get` (`scripts/saavnaccount.py:41` and `:98`). `library.add` changes the user's account.
  - `Account.clone()` calls `api_get("playlist.getDetails")` (`saavnaccount.py:109`) with the anonymous session created in `main.py`.
  - `song.getDetails` is a POST with `ANDROID_PARAMS` (`scripts/content/song.py:18`).
  - The `clone` loop calls `library.add` once per song or album. It is the app's biggest burst of calls, and nothing slows it down today.
- `webapi_get` turns a page URL's token into an ID. The ID sits in a different place per type: `id` for albums and playlists, `artistId` for artists, `songs[0].id` for songs.
- `Manager.download(label, location, url, tags)` (`scripts/download_manager.py:101`) skips a song when `os.path.isfile(location)` is true. The location is built from the title and ID, so a renamed song is downloaded again. `download()` doesn't receive the song or collection ID.
- If a `_320.mp4` download fails with any status below 500, the app falls back to `_160.mp4` (`download_manager.py:113-118`). That includes 403 and 429, so rate limiting can silently lower the quality.
- The decrypted media URLs are fixed CDN paths with no token, so they don't expire.
- The content classes import `api_get` and friends by name, and each holds `self.manager`. The test fixture builds `Manager(session, out_folder=str(tmp_path))` (`tests/conftest.py:31`). Two tests replace `manager.download` with a 4-argument lambda (`tests/test_download_manager.py:204`, `:222`).
- `main.py` uses flat `argparse` flags with two modes: `-user` and URL downloads.
- Download folders: `Albums/<album> [id]/`, `Playlists/<name> [id]/`, `Artists/<artist> [id]/<album> [id]/` (albums) or `Artists/<artist> [id]/` (songs), `Songs/`, `Shows/<show> [id]/Season n/`. The user's library also has hand-added `YouTube/<title> [<YouTube id>].opus` files and `.m3u8` playlists.

## Step 1a: be gentle with JioSaavn (no database)

This lands first, on its own. It doesn't depend on the database.

In `helper.py`, every `api.php` call goes through one throttle, so this covers account calls and `clone` too:

- **A gap:** wait until at least 2 seconds have passed since the previous `api.php` call.
- **A stop rule:** after the first 403 or 429 from `api.php`, raise `RateLimited`, which is part of `RECOVERABLE_ERRORS`, for every further `api.php` call in this run.

The CDN is handled separately:

- A 403 or 429 on a song file stops further song downloads for the run. It does not fall back to 160 kbps.
- The 320 → 160 fallback happens only on 404.
- Every item skipped this way counts as a failure, so the run ends with "Finished with errors" and exit code 1.

Tests: the gap, the stop rule, no fallback on 403/429, and the exit code. With a fake clock.

## Step 1b: the cache

### Where the data lives

One SQLite file, `saavn.db`, next to `main.py` by default (added to `.gitignore`):

- `--db <path>` uses another file.
- `--no-db` turns it off and keeps today's behaviour.
- Without a database, the app works exactly as after step 1a.

The database isn't inside the download folder. The library gets copied to places SQLite can't be used from, such as the phone it's on now (reached over ADB). And `-o` can point each run at a different folder.

SQLite rather than JSON: it's in the standard library, a write can't leave a half-written file, and checks like "songs listed twice in one album" are one query. The database uses:

- the default rollback journal, so copying the one file is enough;
- a `busy_timeout`;
- a commit after each item, so an interrupted run loses at most one item;
- `PRAGMA user_version` for the schema version, with a small upgrade function per version.

A lock file next to the database stops two runs at once. Two runs into the same folder would otherwise write the same `.part` files.

### Tables

```sql
CREATE TABLE api_cache (
    key        TEXT PRIMARY KEY,  -- see "Cache keys"
    response   TEXT,              -- the last good answer as JSON, or NULL if never found
    fetched_at INTEGER NOT NULL,  -- unix time of the last attempt that got an answer
    expires_at INTEGER NOT NULL,
    gone_since INTEGER            -- set when JioSaavn answers with nothing; response keeps the old answer
);

CREATE TABLE url_ids (           -- page token → ID, instead of caching whole webapi.get answers
    type  TEXT NOT NULL,         -- album, playlist, artist, song
    token TEXT NOT NULL,
    id    TEXT NOT NULL,
    PRIMARY KEY (type, token)
);

CREATE TABLE throttle (          -- shared between runs
    key   TEXT PRIMARY KEY,      -- last_call_at, blocked_until
    value INTEGER
);
```

With a database, the throttle reads and writes `last_call_at` and `blocked_until` here. An immediate rerun after a 403 then waits 30 minutes instead of hitting JioSaavn again.

### What is cached

Only these calls. Everything else always goes to the network: every account call, `library.add`, and playlists.

| Call | Max age | Stored only if |
|---|---|---|
| `content.getAlbumDetails` | 30 days | it has a non-empty `songs` list |
| `song.getDetails` | 30 days | the requested ID is in the answer |
| `artist.getArtistPageDetails` | 7 days, see below | it has `topAlbums` or `topSongs` |
| `show.getHomePage`, `show.getAllEpisodes` | 7 days | it has `seasons` / episodes |
| `webapi.get` | permanent, in `url_ids` | the ID for its type is present |

- **Expiry spread:** each expiry is spread by ±20%, so a thousand albums fetched on one day don't all expire together.
- **Playlists aren't cached for normal runs**, because the user edits them and a week-old copy would hide new songs. Their answers are still stored, and used only with `--no-api` or after the stop rule.
- **Artist pages:** the album list and the song list are each fetched as several pages (`scripts/content/artist.py:26` and `:51`). Pages fetched at different times can shift and duplicate or miss items. So each list is stored as one combined entry (`artist-albums` and `artist-songs`), and all its pages are fetched again together when it expires. A list cut short by an error is never stored.

### Cache keys

`Manager.api.call(call, **params)` hides whether the call is a GET or a POST. Each cached call has a fixed list of key parameters:

| Call | Key parameters |
|---|---|
| `content.getAlbumDetails` | `albumid` |
| `song.getDetails` | `pids` |
| `artist-albums`, `artist-songs` | `artistId` |
| `show.getHomePage` | `show_id` |
| `show.getAllEpisodes` | `show_id`, `season_number` |

The key is the call name followed by these parameters, sorted, with values turned into strings: for example `content.getAlbumDetails?albumid=1050719`. Constant parameters (`_format`, `_marker`, `ctx`, `api_version`, `ANDROID_PARAMS`) are left out. `Manager(..., db=None)`, which the existing tests use, makes `call` go straight to the network.

### A lookup

1. If a row exists and hasn't expired, return it. No network.
2. Otherwise call JioSaavn, through the throttle.
3. If the answer passes the check above: store it, clear `gone_since`, return it.
4. If JioSaavn answers with nothing: keep any old response, set `gone_since`, set the expiry to 7 days, and raise the same error as today. Items never found are stored too (with `response` NULL), so three removed albums aren't asked about on every run.
5. If the call fails or the stop rule is on, and a stored response exists: return it with a warning that it's stale.
6. Otherwise raise as today.

## Step 2: the user's files

### Tables

```sql
CREATE TABLE libraries (
    name TEXT PRIMARY KEY,       -- e.g. "downloads", "phone"
    root TEXT                    -- local folder, or NULL for a library known only from a listing
);

CREATE TABLE files (
    library        TEXT NOT NULL REFERENCES libraries(name),
    path           TEXT NOT NULL,              -- relative to the root, / separators, Unicode NFC
    collection     TEXT NOT NULL,              -- album, playlist, artist, song, show
    collection_id  TEXT NOT NULL DEFAULT '',   -- '' for Songs/
    song_id        TEXT NOT NULL,
    size           INTEGER,
    requested_kbps INTEGER,      -- 320 or 160: which file JioSaavn gave
    fallback_status INTEGER,     -- the HTTP status that caused a 160 fallback, so it can be retried
    downloaded_at  INTEGER,
    status         TEXT NOT NULL DEFAULT 'present',  -- present, missing, or deleted (removed on purpose)
    PRIMARY KEY (library, path)
);
CREATE UNIQUE INDEX files_item ON files (library, collection, collection_id, song_id);
```

Albums downloaded from an artist page are recorded as collection `album` with the album's ID, so they're recognised from the album URL as well. Only files with app IDs are recorded. Hand-added files (`YouTube/` and anything else outside `Albums/`, `Playlists/`, `Artists/`, `Songs/`, `Shows/`) are skipped, so a YouTube video ID is never taken for a JioSaavn song ID.

### How downloads change

The library for a run is `--library <name>`, with the `-o` folder (or `Downloads/`) as its root. Without a name, a library is known by its folder's full path, so pointing `-o` at another folder makes a separate library rather than marking every row missing. `download_songs`, `Song.download_song` and `Podcast.download_show` pass the song ID, collection and collection ID to `Manager.download()`. It then checks:

1. A row with this collection, collection ID and song ID **in any library**:
   - `deleted` in any library: skip, and say it was removed on purpose.
   - `present` in the current library: skip if the file exists, or if a file with the same `[id]` is in its folder (renamed by hand); otherwise mark it `missing` and continue. A dry run doesn't change these rows.
   - `present` in another library (for example the phone): skip. Those rows are trusted, because they can't be checked from here.
2. A file at the expected path (today's check): skip, and add the row.
3. Otherwise download, then add the row.

A dry run uses and fills the API cache but writes no `files` rows, so a dry run followed by a real run costs no extra API calls. With `--limit`, answers already fetched stay cached.

Behaviour changes to state in the README:

- An album already downloaded from an artist URL is now skipped when you download it from its album URL (the files stay under `Artists/`).
- A playlist song that's also in an album is still downloaded again into the playlist folder, as today. The collections differ.

### Commands

These are new flags, which fit `main.py`'s flat options. Each runs on its own and then exits.

- `--scan [folder]` walks a folder and records every song file with an app ID, taking the collection from the folder (`Albums/<name> [id]/` and so on). Rows in that library that weren't seen become `missing`. Reads only names and sizes.
- `--scan-listing <file>` does the same from a listing, for a library that isn't local. It accepts `size|./path` lines (the format already in `bitrate-check/files.txt`) and `size<TAB>path`. On the phone, such a listing comes from `find /sdcard/Music -type f -exec stat -c '%s|%n' {} +`, run from inside `/sdcard/Music`; its `find` has no `-printf`.
- `--forget <path or song id>` marks a file as removed on purpose. The file is usually already deleted, so the IDs come from its folder and `[id]` and a `deleted` row is inserted. For example, the duplicate *Rangrez* in *Tanu Weds Manu* and the duplicate track in *Billu*.
- `--import-albums <albums.json>` loads album answers into the cache and fills `url_ids` from each album's `perma_url`. Albums missing the fields the tags need (`primary_artists`, `image`, and `encrypted_media_url` on every song) are rejected and listed.

The scan flags take `--library <name>`.

### Checks on options

- `--no-api` makes no `api.php` calls: it uses stored answers and reports the rest as skipped. Song downloads from the CDN still happen.
- `--refresh` ignores expiry for this run. The gap and stop rule still apply.
- `--no-api` with `-user` is rejected, because signing in is itself an API call.
- `--no-api`, `--refresh` and the library flags with `--no-db` are rejected.

## Order of work

1. **1a: the throttle and the fallback fix** (no database). Tests as listed in that section.
2. **1b: the cache.** Tests:
   - a fake clock and a fake session;
   - the cache keys (constants left out, int and string IDs give the same key, artist pages combined);
   - account calls and playlists never served from the cache;
   - an empty album isn't stored as good;
   - `gone_since` keeps the old answer;
   - items never found are stored;
   - the stale fallback;
   - the existing tests pass unchanged with `db=None`.
3. **2: files and commands.** Updates the two tests that replace `download()` (`test_download_manager.py:204`, `:222`) to the new signature. Tests:
   - renamed songs;
   - `deleted` rows from `--forget`;
   - rows from another library being trusted;
   - `--scan` marking unseen files `missing` and skipping `YouTube/`;
   - both listing formats;
   - a dry run writing no rows.
4. **Later, not in this plan:**
   - an `update` command that downloads only new tracks in albums and artists already present;
   - storing audio quality per file (bitrate, cutoff) once the parked quality check is done;
   - reports such as duplicates and songs JioSaavn no longer lists. Until then the `sqlite3` command line answers these.

Each step is its own commit.

## Risks

- **A stale cache hides changes.** Mitigated by the maximum ages, `--refresh`, the stale warning, and playlists not being cached for normal runs.
- **The database disagreeing with the disk.** The disk wins: rows in the current library are checked against the file before they're trusted. `--scan` corrects them at any time, including after files are deleted on the phone.
- **Rows from another library are trusted without checking.** If files were deleted there, rescan it.
- **Paths.** Stored relative, with `/` separators and in NFC. Comparisons are exact, which is safe because every app path includes its ID.
