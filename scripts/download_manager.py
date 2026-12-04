import base64
import html
import os
import re

import requests
from mutagen.mp4 import MP4, MP4Cover

from . import helper
from .helper import RATE_LIMIT_STATUSES, RECOVERABLE_ERRORS, REQUEST_TIMEOUT, RateLimited, download_file, sanitize_name
from .library import Api
from .pyDes import ECB, PAD_PKCS5, des

DES_KEY = b"38346591"
ALBUMS = "Albums"
ARTISTS = "Artists"
PLAYLISTS = "Playlists"
SHOWS = "Shows"
SONGS = "Songs"


def _split_names(value):
    if not value:
        return []
    if isinstance(value, str):
        value = value.split(",")
    return [html.unescape(str(name)).strip() for name in value if str(name).strip()]


def _text(value):
    return html.unescape(str(value)) if value else ""


def tags_from_list_song(song):
    return {
        "title": _text(song.get("song")),
        "artists": _split_names(song.get("primary_artists")),
        "album": _text(song.get("album")),
        "composers": _split_names(song.get("music")),
        "starring": _split_names(song.get("starring")),
        "year": _text(song.get("year")),
        "copyright": _text(song.get("copyright_text") or song.get("label")),
        "image": song.get("image", ""),
    }


def tags_from_song_details(song):
    more_info = song.get("more_info", {})
    artist_map = more_info.get("artistMap", {})
    artists = artist_map.get("artists", [])

    def by_role(role):
        return [a["name"] for a in artists if a.get("role") == role]

    return {
        "title": _text(song.get("title")),
        "artists": _split_names([a["name"] for a in artist_map.get("primary_artists", [])]),
        "album": _text(more_info.get("album")),
        "composers": _split_names(by_role("music") or more_info.get("music")),
        "starring": _split_names(by_role("starring")),
        "year": _text(song.get("year")),
        "copyright": _text(more_info.get("copyright_text") or more_info.get("label")),
        "image": song.get("image", ""),
    }


def has_320(info):
    return str(info.get("320kbps", "true")).lower() != "false"


class LimitReached(Exception):
    pass


class Manager:
    def __init__(self, session, out_folder, dry_run=False, limit=None, api=None, library=None):
        self.session = session
        # without a database, api passes every call straight to jiosaavn, and no files are recorded
        self.api = api or Api(session)
        self.library = library
        self.out_folder = os.path.abspath(out_folder)
        self.des_cipher = des(DES_KEY, ECB, b"\0" * 8, pad=None, padmode=PAD_PKCS5)
        self.failures = 0
        self.dry_run = dry_run
        self.limit = limit
        self.count = 0
        self.cdn_blocked_by = None

    def record_failure(self, message):
        self.failures += 1
        print(message)

    def decrypt_url(self, enc_url, high_quality=True):
        enc_url = base64.b64decode(enc_url.strip())
        dec_url = self.des_cipher.decrypt(enc_url, padmode=PAD_PKCS5).decode("utf-8")
        return dec_url.replace("_96.mp4", "_320.mp4" if high_quality else "_160.mp4")

    def with_id(self, name, item_id):
        return sanitize_name(f"{html.unescape(name or 'Unknown')} [{item_id}]")

    def format_filename(self, title, song_id, ext=".mp4"):
        return self.with_id(title, song_id) + ext

    def get_download_location(self, *folders, filename):
        return os.path.join(self.out_folder, *folders, filename)

    def download(self, label, location, url, tags=None, item=None):
        """item: (collection, collection id, song id), so the library can recognise the song under any name."""
        if self.library and item:
            reason = self.library.check(item, write=not self.dry_run)
            if reason:
                print(f"Skipped, {reason}: {label}")
                return False
        if os.path.isfile(location):
            print(f"Already downloaded: {label}")
            if self.library and item and not self.dry_run:
                self.library.record(location, item)
            return False
        if self.limit is not None and self.count >= self.limit:
            raise LimitReached
        self.count += 1
        if self.dry_run:
            print(f"Would download: {os.path.relpath(location, self.out_folder)}")
            return False
        if self.cdn_blocked_by:
            raise RateLimited(f"JioSaavn is rate-limiting (HTTP {self.cdn_blocked_by}), skipped")
        print(f"Downloading {label}")
        kbps = 320 if "_320.mp4" in url else 160 if "_160.mp4" in url else None
        fallback_status = None
        try:
            part_path = self.fetch(url, location)
        except requests.HTTPError as e:
            # only a missing file means there's no 320 kbps version
            if kbps != 320 or e.response is None or e.response.status_code != 404:
                raise
            print("No 320 kbps version, downloading 160 kbps instead")
            part_path = self.fetch(url.replace("_320.mp4", "_160.mp4"), location)
            kbps, fallback_status = 160, 404
        if tags:
            try:
                self.add_tags(part_path, tags)
            except Exception as e:
                print(f"Error adding metadata: {e}")
        os.replace(part_path, location)
        if self.library and item:
            self.library.record(location, item, requested_kbps=kbps, fallback_status=fallback_status, downloaded=True)
        return True

    def fetch(self, url, location):
        try:
            return download_file(self.session, url, location, show_progress=True)
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status in RATE_LIMIT_STATUSES:
                if not self.cdn_blocked_by:
                    print(f"JioSaavn is rate-limiting downloads (HTTP {status}), stopping downloads for this run")
                self.cdn_blocked_by = status
                # fetching more album details is pointless now, and only adds to the load
                helper.API_THROTTLE.block(status)
                raise RateLimited(f"JioSaavn is rate-limiting downloads (HTTP {status})") from e
            raise

    def download_songs(self, songs, *folders, album_artist=None, numbered=False, collection=None):
        """collection: (kind, id) of what the songs belong to, e.g. ("album", "1050719")."""
        for position, song in enumerate(songs, start=1):
            try:
                dec_url = self.decrypt_url(song["encrypted_media_url"], has_320(song))
                filename = self.format_filename(song["song"], song["id"])
                location = self.get_download_location(*folders, filename=filename)
                tags = tags_from_list_song(song)
                if album_artist:
                    tags["album_artist"] = album_artist
                # the api has no track numbers, but it lists an album's songs in track order
                if numbered:
                    tags["track"] = (position, len(songs))
                item = (collection[0], str(collection[1]), song["id"]) if collection else None
                self.download(filename, location, dec_url, tags, item=item)
            except RECOVERABLE_ERRORS as e:
                self.record_failure(f"Download error for {song.get('song', 'unknown song')}: {e}")

    def fetch_cover(self, image_url):
        if not image_url:
            return None
        cover_url = re.sub(r"-\d+x\d+\.(webp|jpg|png)$", r"-500x500.jpg", image_url)
        try:
            response = self.session.get(cover_url, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
        except requests.RequestException as e:
            print(f"Could not fetch cover art: {e}")
            return None
        image_format = MP4Cover.FORMAT_PNG if cover_url.endswith(".png") else MP4Cover.FORMAT_JPEG
        return MP4Cover(response.content, image_format)

    def add_tags(self, path, tags):
        # https://mutagen.readthedocs.io/en/latest/api/mp4.html
        audio = MP4(path)
        if tags.get("title"):
            audio["\xa9nam"] = tags["title"]
        if tags.get("artists"):
            audio["\xa9ART"] = tags["artists"]
        # players group albums by album + album artist, so it has to be the same on every track
        if tags.get("album_artist"):
            audio["aART"] = [tags["album_artist"]]
        elif tags.get("artists"):
            audio["aART"] = tags["artists"]
        if tags.get("album"):
            audio["\xa9alb"] = tags["album"]
        if tags.get("track"):
            audio["trkn"] = [tags["track"]]
        if tags.get("composers"):
            audio["\xa9wrt"] = tags["composers"]
        if tags.get("starring"):
            audio["desc"] = "Starring: " + ", ".join(tags["starring"])
        if tags.get("year"):
            audio["\xa9day"] = tags["year"]
        if tags.get("copyright"):
            audio["cprt"] = tags["copyright"]
        cover = self.fetch_cover(tags.get("image"))
        if cover is not None:
            audio["covr"] = [cover]
        audio.save()
