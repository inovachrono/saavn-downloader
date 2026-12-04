import argparse
import json
import os
import re
import time

import requests
from tqdm import tqdm

API_URL = "https://www.jiosaavn.com/api.php"
REQUEST_TIMEOUT = 30
DOWNLOAD_TIMEOUT = 60
# jiosaavn starts answering 403 after a burst of calls
API_MIN_GAP = 2.0
RATE_LIMIT_STATUSES = (403, 429)
# with a database, how long a later run waits after a rate limit before asking again
BLOCK_SECONDS = 30 * 60

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
    "cache-control": "private, max-age=0, no-cache",
}

ANDROID_HEADERS = {
    "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 9.1; Samsung S10 Build/LMY47O)",
    "Connection": "Keep-Alive",
    "Accept-Encoding": "gzip",
    "Content-Type": "application/x-www-form-urlencoded",
}
ANDROID_PARAMS = {
    "_marker": "0",
    "_format": "json",
    "cc": "",
    "ctx": "android",
    "v": "224",
    "app_version": "6.8.2",
    "readable_version": "6.8.2",
    "build": "Pro",
    "api_version": "4",
    "network_operator": "",
    "network_type": "WIFI",
    "network_subtype": "",
    "manufacturer": "Samsung",
    "model": "Samsung Galaxy S10",
}


class SaavnError(Exception):
    pass


class RateLimited(SaavnError):
    pass


RECOVERABLE_ERRORS = (SaavnError, requests.RequestException, KeyError, IndexError, TypeError, ValueError, OSError)


class Throttle:
    """Spaces out api.php calls, and stops them for the rest of the run once jiosaavn starts rate-limiting.
    With a store (the database), the last call and a block carry over to the next run."""

    def __init__(self, min_gap=API_MIN_GAP, clock=time.time, sleep=time.sleep, store=None):
        self.min_gap = min_gap
        self.clock = clock
        self.sleep = sleep
        self.store = store
        self.last_call = None
        self.blocked_by = None

    def before_call(self):
        if self.blocked_by:
            raise RateLimited(f"JioSaavn is rate-limiting (HTTP {self.blocked_by}), no more API calls this run")
        last_call = self.last_call
        if self.store is not None:
            blocked_until = self.store.get("blocked_until")
            if blocked_until and self.clock() < blocked_until:
                until = time.strftime("%H:%M", time.localtime(blocked_until))
                raise RateLimited(f"JioSaavn was rate-limiting recently, no API calls until {until}")
            last_call = max(filter(None, (last_call, self.store.get("last_call_at"))), default=None)
        if last_call is not None:
            wait = self.min_gap - (self.clock() - last_call)
            if wait > 0:
                self.sleep(min(wait, self.min_gap))
        self.last_call = self.clock()
        if self.store is not None:
            self.store.set("last_call_at", self.last_call)

    def block(self, status):
        if not self.blocked_by:
            print(f"JioSaavn is rate-limiting (HTTP {status}), stopping API calls for this run")
        self.blocked_by = status
        if self.store is not None:
            self.store.set("blocked_until", self.clock() + BLOCK_SECONDS)

    def check(self, response):
        if response.status_code in RATE_LIMIT_STATUSES:
            self.block(response.status_code)
            raise RateLimited(f"JioSaavn is rate-limiting (HTTP {response.status_code})")


API_THROTTLE = Throttle()


def create_session(headers=None):
    session = requests.Session()
    session.headers.update(headers or BROWSER_HEADERS)
    return session


# the api sometimes sends junk lines before the json
def parse_json_payload(text):
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("{", "[")):
            return json.loads(stripped)
    raise SaavnError("No JSON found in API response")


def api_get(session, call, **params):
    # __call can't be a keyword argument, python mangles it inside classes
    params = {"__call": call, "_format": "json", "_marker": "0", **params}
    API_THROTTLE.before_call()
    response = session.get(API_URL, params=params, timeout=REQUEST_TIMEOUT)
    API_THROTTLE.check(response)
    response.raise_for_status()
    return parse_json_payload(response.text)


def webapi_get(session, page_url, entity_type, **params):
    return api_get(
        session, "webapi.get", token=url_token(page_url), type=entity_type,
        includeMetaTags=0, ctx="web6dot0", api_version=4, **params,
    )


def api_post(session, data, url=API_URL):
    API_THROTTLE.before_call()
    response = session.post(url, data=data, timeout=REQUEST_TIMEOUT)
    API_THROTTLE.check(response)
    response.raise_for_status()
    return parse_json_payload(response.text)


def require_dict(data, what):
    if not isinstance(data, dict):
        raise SaavnError(f"Unexpected response for {what}")
    return data


def url_token(url):
    return url.split("?")[0].split("#")[0].rstrip("/").split("/")[-1]


def scan_url(url):
    url_parts = url.split("/")
    if "album" in url_parts:
        return "album"
    if "artist" in url_parts:
        return "artist"
    if "playlist" in url_parts or "featured" in url_parts:
        return "playlist"
    if "song" in url_parts:
        return "song"
    return None


def sanitize_name(name):
    # windows drops trailing dots and spaces from names
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", name).strip().rstrip(".")
    return name or "_"


def download_file(session, url, dest_path, timeout=DOWNLOAD_TIMEOUT, show_progress=False, retries=3):
    # returns the .part path, the caller renames it
    part_path = dest_path + ".part"
    os.makedirs(os.path.dirname(part_path), exist_ok=True)

    for attempt in range(retries + 1):
        try:
            with session.get(url, stream=True, timeout=timeout) as response:
                response.raise_for_status()
                total_size = int(response.headers.get("content-length", 0))
                with tqdm(
                    total=total_size or None,
                    unit="B",
                    unit_scale=True,
                    desc=os.path.basename(dest_path),
                    bar_format="{percentage:3.0f}%|{bar:40}{r_bar}",
                    disable=not show_progress,
                ) as progress_bar, open(part_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        f.write(chunk)
                        progress_bar.update(len(chunk))
            return part_path
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code < 500:
                raise
            error = e
        except requests.RequestException as e:
            error = e
        print(f"Attempt {attempt + 1} failed: {error}")
        if attempt < retries:
            print("Retrying...")
    raise SaavnError(f"Download failed after {retries + 1} attempts: {error}") from error


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Download songs, albums, playlists and artists from JioSaavn")
    parser.add_argument("-song", "--song", action="store_true", help="Download all songs of an artist (instead of albums)")
    parser.add_argument("-album", "--album", action="store_true", help="Download all albums of an artist (default)")

    parser.add_argument("-user", "--user", action="store_true", help="Sign in as a JioSaavn user")
    parser.add_argument("-p", "--playlists", action="store_true", help="Download the playlists in your library")
    parser.add_argument("-a", "--albums", action="store_true", help="Download the albums in your library")
    parser.add_argument("-s", "--shows", action="store_true", help="Download the shows/podcasts in your library")

    parser.add_argument("-clone", "--clone", action="store_true", help="Clone songs, albums, playlists to another account")
    parser.add_argument("-create", "--create", action="store_true", help="Create a new account")
    parser.add_argument("-copy", "--copy", action="store_true", help="Copy to an existing account")

    parser.add_argument("-o", "--outFolder", help="Folder to download into (default: Downloads)")
    parser.add_argument("-u", "--url", help="URL of the song, playlist, album or artist")
    parser.add_argument("-e", "--email", help="Email of the JioSaavn user")
    parser.add_argument("-pw", "--password", help="Password of the JioSaavn user")
    parser.add_argument("-f", "--file", help="File with the URLs of songs, albums, playlists, artists")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be downloaded without downloading it")
    parser.add_argument("--limit", type=int, help="Stop after this many songs")
    parser.add_argument("--db", help="Database of saved JioSaavn details (default: saavn.db next to main.py)")
    parser.add_argument("--no-db", action="store_true", help="Don't use the database; ask JioSaavn for everything")
    parser.add_argument("--no-api", action="store_true",
                        help="Don't call the JioSaavn API, only use saved details (songs are still downloaded)")
    parser.add_argument("--refresh", action="store_true", help="Ask JioSaavn again even for details saved recently")
    parser.add_argument("--library", help="Name for the library being downloaded into or scanned (default: its folder)")
    parser.add_argument("--scan", nargs="?", const="", metavar="FOLDER",
                        help="Record the songs already in a folder (default: the download folder), then exit")
    parser.add_argument("--scan-listing", metavar="FILE",
                        help="Record the songs in a 'size|path' listing of a library elsewhere (needs --library)")
    parser.add_argument("--forget", nargs="+", metavar="PATH_OR_ID",
                        help="Mark files (by path or song ID) as removed on purpose, so they aren't downloaded again")
    parser.add_argument("--import-albums", metavar="FILE", help="Load saved album details from an albums.json file")
    return parser.parse_args(argv)
