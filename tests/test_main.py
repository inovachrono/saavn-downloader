import main
from scripts.helper import RateLimited


class RateLimitedAlbum:
    def __init__(self, session, manager):
        pass

    def start_download(self, url):
        raise RateLimited("JioSaavn is rate-limiting (HTTP 403)")


def test_rate_limited_run_exits_with_an_error(monkeypatch, tmp_path, capsys):
    monkeypatch.setitem(main.CONTENT_TYPES, "album", RateLimitedAlbum)
    assert main.main(["-u", "https://www.jiosaavn.com/album/x/abc_", "-o", str(tmp_path), "--no-db"]) == 1
    assert "Finished with errors" in capsys.readouterr().out


class QuietAlbum:
    def __init__(self, session, manager):
        pass

    def start_download(self, url):
        pass


def test_a_run_lets_go_of_the_database(monkeypatch, tmp_path):
    from scripts import helper
    monkeypatch.setitem(main.CONTENT_TYPES, "album", QuietAlbum)
    args = ["-u", "https://www.jiosaavn.com/album/x/abc_", "-o", str(tmp_path), "--db", str(tmp_path / "saavn.db")]
    assert main.main(args) == 0
    assert helper.API_THROTTLE.store is None
    assert main.main(args) == 0
