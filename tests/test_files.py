import json
import os

import pytest
import requests

import main
from scripts.download_manager import Manager
from scripts.library import Api, Database, Library, import_albums, parse_path, read_listing

ITEM = ("album", "1050719", "s1")
URL = "https://cdn/x_320.mp4"


class Response:
    def __init__(self, status_code=200, body=b"audio"):
        self.status_code = status_code
        self.body = body
        self.headers = {"content-length": str(len(body))}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)

    def iter_content(self, chunk_size):
        yield self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Cdn:
    """Serves song files; URLs listed in missing answer 404."""

    def __init__(self, missing=()):
        self.missing = set(missing)
        self.urls = []

    def get(self, url, stream=False, timeout=None):
        self.urls.append(url)
        return Response(404) if url in self.missing else Response()


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "saavn.db"))
    yield database
    database.close()


def manager_for(db, root, session=None, **kwargs):
    session = session or Cdn()
    return Manager(session, str(root), api=Api(session, db), library=Library(db, root=str(root)), **kwargs)


def song_path(root, title="Song"):
    return os.path.join(str(root), "Albums", "Album [1050719]", f"{title} [s1].mp4")


def rows(db):
    return db.conn.execute("SELECT library, path, status, requested_kbps, fallback_status FROM files").fetchall()


@pytest.mark.parametrize("path, item", [
    ("Albums/Ab [1]/Song [s1].mp4", ("album", "1", "s1")),
    ("./Artists/X [7]/Alb [9]/S [s2].mp4", ("album", "9", "s2")),
    ("Artists/X [7]/S [s3].mp4", ("artist", "7", "s3")),
    ("Songs/S [s4].mp4", ("song", "", "s4")),
    ("Shows/Sh [5]/Season 1/E [e1].mp3", ("show", "5", "e1")),
    ("Playlists/P [8]/S [s5].mp4", ("playlist", "8", "s5")),
    ("Albums\\Ab [1]\\Song [s1].mp4", ("album", "1", "s1")),
    ("YouTube/Awari [-S1IhJ_DHjw].opus", None),
    ("Albums/A [1]/cover.jpg", None),
    ("Spotify/Liked Songs.m3u8", None),
])
def test_paths_the_app_wrote_give_their_ids(path, item):
    assert parse_path(path) == item


def test_both_listing_formats_are_read():
    text = "123|./Albums/A [1]/S [s1].mp4\n456\tSongs/S [s2].mp4\nnot a line\n"
    assert list(read_listing(text)) == [(123, "./Albums/A [1]/S [s1].mp4"), (456, "Songs/S [s2].mp4")]


def test_a_download_is_recorded_with_its_quality(db, tmp_path):
    manager_for(db, tmp_path).download("Song", song_path(tmp_path), URL, item=ITEM)
    assert rows(db) == [(Library(db, root=str(tmp_path)).name, "Albums/Album [1050719]/Song [s1].mp4", "present", 320,
                         None)]


def test_a_160_fallback_is_recorded_with_why(db, tmp_path):
    manager_for(db, tmp_path, Cdn(missing={URL})).download("Song", song_path(tmp_path), URL, item=ITEM)
    assert rows(db)[0][3:] == (160, 404)


def test_a_renamed_song_isnt_downloaded_again(db, tmp_path):
    manager_for(db, tmp_path).download("Song", song_path(tmp_path), URL, item=ITEM)
    cdn = Cdn()
    assert manager_for(db, tmp_path, cdn).download("New title", song_path(tmp_path, "New title"), URL, item=ITEM) is False
    assert cdn.urls == []


def test_a_song_whose_file_is_gone_is_downloaded_again(db, tmp_path):
    manager_for(db, tmp_path).download("Song", song_path(tmp_path), URL, item=ITEM)
    os.remove(song_path(tmp_path))
    assert manager_for(db, tmp_path).download("Song", song_path(tmp_path), URL, item=ITEM) is True
    assert rows(db)[0][2] == "present"


def test_a_song_in_another_library_is_trusted(db, tmp_path):
    Library(db, "phone").scan([(1, "Albums/Album [1050719]/Song [s1].mp4")])
    cdn = Cdn()
    assert manager_for(db, tmp_path / "pc", cdn).download("Song", song_path(tmp_path / "pc"), URL, item=ITEM) is False
    assert cdn.urls == []


@pytest.mark.parametrize("target", ["Albums/Album [1050719]/Song [s1].mp4", "s1"])
def test_a_forgotten_song_isnt_downloaded_again(db, tmp_path, target):
    manager_for(db, tmp_path).download("Song", song_path(tmp_path), URL, item=ITEM)
    os.remove(song_path(tmp_path))
    assert Library(db, root=str(tmp_path)).forget(target) == 1
    cdn = Cdn()
    assert manager_for(db, tmp_path, cdn).download("Song", song_path(tmp_path), URL, item=ITEM) is False
    assert cdn.urls == []


def test_a_song_deleted_by_hand_can_be_forgotten_by_path(db, tmp_path):
    library = Library(db, root=str(tmp_path))
    assert library.forget(song_path(tmp_path)) == 1
    assert rows(db)[0][2] == "deleted"


def test_a_dry_run_records_nothing(db, tmp_path):
    os.makedirs(os.path.dirname(song_path(tmp_path)))
    open(song_path(tmp_path), "wb").close()
    manager_for(db, tmp_path, dry_run=True).download("Song", song_path(tmp_path), URL, item=ITEM)
    manager_for(db, tmp_path, dry_run=True).download("Other", song_path(tmp_path, "Other"), URL, item=("album", "1", "s9"))
    assert rows(db) == []


def test_an_existing_file_is_recorded_when_found(db, tmp_path):
    os.makedirs(os.path.dirname(song_path(tmp_path)))
    open(song_path(tmp_path), "wb").close()
    manager_for(db, tmp_path).download("Song", song_path(tmp_path), URL, item=ITEM)
    assert rows(db)[0][2] == "present"


def test_a_scan_records_app_files_and_marks_the_rest_missing(db):
    library = Library(db, "phone")
    assert library.scan([(1, "Albums/A [1]/S [s1].mp4"), (2, "Albums/A [1]/S2 [s2].mp4"),
                         (3, "YouTube/T [abc].opus")]) == (2, 1, 0)
    assert library.scan([(1, "Albums/A [1]/S [s1].mp4")]) == (1, 0, 1)
    statuses = dict(db.conn.execute("SELECT path, status FROM files").fetchall())
    assert statuses == {"Albums/A [1]/S [s1].mp4": "present", "Albums/A [1]/S2 [s2].mp4": "missing"}


def test_a_folder_scan_reads_the_disk(db, tmp_path):
    root = tmp_path / "library"
    os.makedirs(os.path.dirname(song_path(root)))
    open(song_path(root), "wb").close()
    open(os.path.join(os.path.dirname(song_path(root)), "Song [s1].mp4.part"), "wb").close()
    assert Library(db, root=str(root)).scan_folder() == (1, 1, 0)


ALBUM = {"name": "A", "primary_artists": "X", "image": "img", "perma_url": "https://www.jiosaavn.com/album/a/tok_",
         "songs": [{"id": "s1", "encrypted_media_url": "e"}]}


def test_imported_albums_are_used_without_asking_jiosaavn(db):
    imported, rejected = import_albums(db, {"1": ALBUM, "2": {**ALBUM, "image": ""}, "3": {"songs": []}})
    assert (imported, rejected) == (1, ["2", "3"])

    class NoNetwork:
        def get(self, *a, **k):
            raise AssertionError("no API call expected")
    api = Api(NoNetwork(), db)
    assert api.call("content.getAlbumDetails", albumid="1")["name"] == "A"
    assert api.url_id("https://www.jiosaavn.com/album/a/tok_", "album") == "1"


def test_scan_listing_needs_a_library_name(tmp_path, capsys):
    assert main.main(["--scan-listing", "x.txt", "--db", str(tmp_path / "s.db")]) == 2
    assert "--library" in capsys.readouterr().out


def test_scan_listing_from_the_command_line(tmp_path, capsys):
    listing = tmp_path / "files.txt"
    listing.write_text("10|./Albums/A [1]/S [s1].mp4\n20|./YouTube/T [x].opus\n", encoding="utf-8")
    db_path = str(tmp_path / "s.db")
    assert main.main(["--scan-listing", str(listing), "--library", "phone", "--db", db_path]) == 0
    assert "phone: recorded 1 song(s), left out 1 other file(s), 0 no longer there" in capsys.readouterr().out
    assert main.main(["--forget", "s1", "--db", db_path]) == 0


def test_import_albums_from_the_command_line(tmp_path, capsys):
    albums = tmp_path / "albums.json"
    albums.write_text(json.dumps({"1": ALBUM}), encoding="utf-8")
    assert main.main(["--import-albums", str(albums), "--db", str(tmp_path / "s.db")]) == 0
    assert "Imported 1 album(s)" in capsys.readouterr().out


def test_a_file_renamed_by_hand_isnt_downloaded_again(db, tmp_path):
    manager_for(db, tmp_path).download("Song", song_path(tmp_path), URL, item=ITEM)
    os.rename(song_path(tmp_path), song_path(tmp_path, "My name"))
    cdn = Cdn()
    assert manager_for(db, tmp_path, cdn).download("Song", song_path(tmp_path), URL, item=ITEM) is False
    assert cdn.urls == []
    assert [r[1] for r in rows(db)] == ["Albums/Album [1050719]/My name [s1].mp4"]


def test_a_dry_run_leaves_existing_rows_alone(db, tmp_path):
    manager_for(db, tmp_path).download("Song", song_path(tmp_path), URL, item=ITEM)
    os.remove(song_path(tmp_path))
    manager_for(db, tmp_path, dry_run=True).download("Song", song_path(tmp_path), URL, item=ITEM)
    assert rows(db)[0][2] == "present"


def test_the_song_lookup_uses_an_index(db):
    plan = db.conn.execute("EXPLAIN QUERY PLAN SELECT library, path, status FROM files "
                           "WHERE collection = ? AND collection_id = ? AND song_id = ?", ITEM).fetchall()
    assert "files_song" in str(plan)
