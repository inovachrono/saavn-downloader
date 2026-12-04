import main
from scripts.helper import RateLimited


class RateLimitedAlbum:
    def __init__(self, session, manager):
        pass

    def start_download(self, url):
        raise RateLimited("JioSaavn is rate-limiting (HTTP 403)")


def test_rate_limited_run_exits_with_an_error(monkeypatch, tmp_path, capsys):
    monkeypatch.setitem(main.CONTENT_TYPES, "album", RateLimitedAlbum)
    assert main.main(["-u", "https://www.jiosaavn.com/album/x/abc_", "-o", str(tmp_path)]) == 1
    assert "Finished with errors" in capsys.readouterr().out
