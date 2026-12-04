import json

import pytest
import requests

from scripts import helper
from scripts.content.artist import Artist
from scripts.download_manager import Manager
from scripts.library import DAY, Api, Database, cache_key

ALBUM = {"name": "Album", "songs": [{"id": "s1"}]}


class Response:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.text = json.dumps(body)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)


class JioSaavn:
    """Answers api.php calls from a table of call name -> answer (or a function of the parameters)."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []
        self.down = None

    def reply(self, params):
        call = params["__call"]
        self.calls.append(call)
        if self.down is not None:
            return Response(self.down, {})
        answer = self.answers[call.replace(".", "_")]
        return Response(200, answer(params) if callable(answer) else answer)

    def get(self, url, params=None, timeout=None):
        return self.reply(params)

    def post(self, url, data=None, timeout=None):
        return self.reply(data)


class Clock:
    def __init__(self):
        self.now = 1_000_000

    def __call__(self):
        return self.now


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "saavn.db"))
    yield database
    database.close()


def make_api(session, db, clock, **kwargs):
    return Api(session, db, clock=clock, rand=lambda a, b: 1.0, **kwargs)


def test_album_is_answered_from_the_database_until_it_expires(db):
    session, clock = JioSaavn(content_getAlbumDetails=ALBUM), Clock()
    api = make_api(session, db, clock)
    assert api.call("content.getAlbumDetails", albumid="1") == ALBUM
    assert api.call("content.getAlbumDetails", albumid=1) == ALBUM
    assert session.calls == ["content.getAlbumDetails"]
    clock.now += 31 * DAY
    api.call("content.getAlbumDetails", albumid="1")
    assert len(session.calls) == 2


def test_cache_key_leaves_out_constant_parameters():
    params = {"albumid": "1", "_format": "json", "ctx": "android"}
    assert cache_key("content.getAlbumDetails", params, ("albumid",)) == "content.getAlbumDetails?albumid=1"


def test_expiry_is_spread_out(db):
    api = Api(None, db, rand=lambda a, b: a)
    assert api.expiry(0, 10 * DAY) == 8 * DAY


def test_song_details_go_through_a_post(db):
    session = JioSaavn(song_getDetails={"s1": {"title": "Song"}})
    api = make_api(session, db, Clock())
    assert api.call("song.getDetails", pids="s1") == {"s1": {"title": "Song"}}
    api.call("song.getDetails", pids="s1")
    assert session.calls == ["song.getDetails"]


def test_calls_outside_the_list_are_never_cached(db):
    session = JioSaavn(library_add={"status": "ok"})
    api = make_api(session, db, Clock())
    api.call("library.add", entity_type="song", entity_ids="s1")
    api.call("library.add", entity_type="song", entity_ids="s1")
    assert session.calls == ["library.add", "library.add"]


def test_calls_with_paging_parameters_are_not_cached_one_by_one(db):
    session = JioSaavn(artist_getArtistPageDetails={"topAlbums": {"albums": []}})
    api = make_api(session, db, Clock())
    api.call("artist.getArtistPageDetails", artistId="7", n_album=10, page=0)
    api.call("artist.getArtistPageDetails", artistId="7", n_album=10, page=0)
    assert len(session.calls) == 2


def test_playlists_are_always_asked_for_but_kept_for_when_jiosaavn_is_down(db):
    playlist = {"listname": "Mine", "songs": [{"id": "s1"}]}
    session = JioSaavn(playlist_getDetails=playlist)
    api = make_api(session, db, Clock())
    api.call("playlist.getDetails", listid="9")
    api.call("playlist.getDetails", listid="9")
    assert len(session.calls) == 2
    session.down = 503
    assert api.call("playlist.getDetails", listid="9") == playlist


def test_an_empty_album_is_not_kept_as_good(db):
    session = JioSaavn(content_getAlbumDetails={})
    api = make_api(session, db, Clock())
    assert api.call("content.getAlbumDetails", albumid="1") == {}
    response, _, _, gone_since = db.get_row("content.getAlbumDetails?albumid=1")
    assert response is None and gone_since


def test_a_missing_album_is_not_asked_for_again_for_a_week(db):
    session, clock = JioSaavn(content_getAlbumDetails={}), Clock()
    api = make_api(session, db, clock)
    api.call("content.getAlbumDetails", albumid="1")
    assert api.call("content.getAlbumDetails", albumid="1") == {}
    assert len(session.calls) == 1
    clock.now += 8 * DAY
    api.call("content.getAlbumDetails", albumid="1")
    assert len(session.calls) == 2


def test_an_album_that_disappears_keeps_its_last_details(db):
    answers = [ALBUM, {}]
    session, clock = JioSaavn(content_getAlbumDetails=lambda p: answers.pop(0)), Clock()
    api = make_api(session, db, clock)
    api.call("content.getAlbumDetails", albumid="1")
    clock.now += 31 * DAY
    assert api.call("content.getAlbumDetails", albumid="1") == {}
    response, _, _, gone_since = db.get_row("content.getAlbumDetails?albumid=1")
    assert json.loads(response) == ALBUM and gone_since == clock.now


def test_an_error_message_is_not_taken_for_a_missing_album(db):
    session = JioSaavn(content_getAlbumDetails={"error": "try later"})
    api = make_api(session, db, Clock())
    api.call("content.getAlbumDetails", albumid="1")
    assert db.get_row("content.getAlbumDetails?albumid=1") is None


@pytest.mark.parametrize("status", [403, 503])
def test_old_details_are_used_when_jiosaavn_fails(db, status):
    session, clock = JioSaavn(content_getAlbumDetails=ALBUM), Clock()
    api = make_api(session, db, clock)
    api.call("content.getAlbumDetails", albumid="1")
    clock.now += 31 * DAY
    session.down = status
    assert api.call("content.getAlbumDetails", albumid="1") == ALBUM


def test_refresh_asks_again(db):
    session = JioSaavn(content_getAlbumDetails=ALBUM)
    make_api(session, db, Clock()).call("content.getAlbumDetails", albumid="1")
    make_api(session, db, Clock(), refresh=True).call("content.getAlbumDetails", albumid="1")
    assert len(session.calls) == 2


def test_no_api_uses_old_details_and_never_calls(db):
    session, clock = JioSaavn(content_getAlbumDetails=ALBUM), Clock()
    make_api(session, db, clock).call("content.getAlbumDetails", albumid="1")
    clock.now += 365 * DAY
    offline = make_api(session, db, clock, offline=True)
    assert offline.call("content.getAlbumDetails", albumid="1") == ALBUM
    with pytest.raises(helper.SaavnError):
        offline.call("content.getAlbumDetails", albumid="2")
    assert len(session.calls) == 1


@pytest.mark.parametrize("kind, answer, expected", [
    ("album", {"id": 1050719}, "1050719"),
    ("playlist", {"id": "39416670"}, "39416670"),
    ("artist", {"artistId": "455127"}, "455127"),
    ("song", {"songs": [{"id": "13bQVh6n"}]}, "13bQVh6n"),
    ("album", {}, None),
])
def test_page_ids_are_kept_for_good(db, kind, answer, expected):
    session = JioSaavn(webapi_get=answer)
    api = make_api(session, db, Clock())
    url = f"https://www.jiosaavn.com/{kind}/x/token_"
    assert api.url_id(url, kind) == expected
    assert api.url_id(url, kind) == expected
    assert len(session.calls) == (1 if expected else 2)


def artist_pages(failing_page=None):
    def answer(params):
        if params["page"] == failing_page:
            return {"error": "busy"}
        return {"topAlbums": {"albums": [{"albumid": f"a{params['page']}"}]}}
    return answer


def test_an_artists_album_list_is_kept_as_one_entry(db, tmp_path):
    session = JioSaavn(artist_getArtistPageDetails=artist_pages())
    manager = Manager(session, str(tmp_path), api=make_api(session, db, Clock()))
    artist = Artist(session, manager)
    assert artist.get_album_ids("7", 25) == ["a0", "a1", "a2"]
    assert artist.get_album_ids("7", 25) == ["a0", "a1", "a2"]
    assert len(session.calls) == 3
    artist.get_album_ids("7", 26)
    assert len(session.calls) == 6


def test_a_list_cut_short_is_used_but_not_kept(db, tmp_path):
    session = JioSaavn(artist_getArtistPageDetails=artist_pages(failing_page=1))
    manager = Manager(session, str(tmp_path), api=make_api(session, db, Clock()))
    artist = Artist(session, manager)
    assert artist.get_album_ids("7", 25) == ["a0", "a2"]
    assert manager.failures == 1
    artist.get_album_ids("7", 25)
    assert len(session.calls) == 6
    assert db.get_row("artist-albums?artistId=7&total=25") is None


def test_a_rate_limit_carries_over_to_the_next_run(db):
    clock, slept = Clock(), []
    first = helper.Throttle(clock=clock, sleep=slept.append, store=db)
    first.before_call()
    first.block(403)
    second = helper.Throttle(clock=clock, sleep=slept.append, store=db)
    with pytest.raises(helper.RateLimited):
        second.before_call()
    clock.now += helper.BLOCK_SECONDS + 1
    second.before_call()


def test_the_gap_carries_over_to_the_next_run(db):
    clock, slept = Clock(), []
    helper.Throttle(clock=clock, sleep=slept.append, store=db).before_call()
    clock.now += 0.5
    helper.Throttle(clock=clock, sleep=slept.append, store=db).before_call()
    assert slept == [1.5]


def test_two_runs_cant_share_a_database(db, tmp_path):
    with pytest.raises(helper.SaavnError, match="Another run"):
        Database(str(tmp_path / "saavn.db"))


def test_a_rate_limit_falls_back_to_the_saved_artist_list(db, tmp_path):
    session, clock = JioSaavn(artist_getArtistPageDetails=artist_pages()), Clock()
    manager = Manager(session, str(tmp_path), api=make_api(session, db, clock))
    artist = Artist(session, manager)
    artist.get_album_ids("7", 25)
    clock.now += 8 * DAY
    session.down = 403
    assert artist.get_album_ids("7", 25) == ["a0", "a1", "a2"]
    assert manager.failures == 0


def test_a_newer_database_is_refused_and_let_go(tmp_path):
    path = str(tmp_path / "saavn.db")
    database = Database(path)
    database.conn.execute("PRAGMA user_version = 99")
    database.close()
    with pytest.raises(helper.SaavnError, match="newer version"):
        Database(path)
    with pytest.raises(helper.SaavnError, match="newer version"):
        Database(path)
