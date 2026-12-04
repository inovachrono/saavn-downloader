import pytest

from scripts import helper


@pytest.mark.parametrize("url, result", [
    ("https://www.jiosaavn.com/album/bewafai/y3DlZsa6XD0_", "album"),
    ("https://www.jiosaavn.com/featured/icons---mohd-rafi/HzNAgZVIJT4_", "playlist"),
    ("https://www.jiosaavn.com/artist/udit-narayan-songs/kLtmb7Vh8Rs_", "artist"),
    ("https://www.jiosaavn.com/song/psycho-saiyaan-from-saaho/B1EORCx4blc", "song"),
    ("https://example.com/whatever", None),
])
def test_scan_url(url, result):
    assert helper.scan_url(url) == result


def test_url_token_ignores_trailing_slash():
    assert helper.url_token("https://www.jiosaavn.com/album/bewafai/y3DlZsa6XD0_/") == "y3DlZsa6XD0_"


@pytest.mark.parametrize("name, expected", [
    ('Psycho *Saiyaan ?(From "Saaho")', "Psycho -Saiyaan -(From -Saaho-)"),
    ("AC/DC: Live", "AC-DC- Live"),
    ("trailing dot.", "trailing dot"),
    ("...", "_"),
])
def test_sanitize_name(name, expected):
    assert helper.sanitize_name(name) == expected


def test_parse_json_payload_skips_junk_lines():
    assert helper.parse_json_payload('<!-- junk -->\n  {"a": 1}\n') == {"a": 1}
    assert helper.parse_json_payload("noise\n[1, 2]") == [1, 2]


def test_parse_json_payload_raises_without_json():
    with pytest.raises(helper.SaavnError):
        helper.parse_json_payload("<html>error</html>")


def test_url_token_ignores_query_and_fragment():
    assert helper.url_token("https://www.jiosaavn.com/song/x/QVsJYCJYAV0?referrer=share#top") == "QVsJYCJYAV0"


class FakeClock:
    def __init__(self):
        self.now = 100.0
        self.slept = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Response:
    def __init__(self, status_code=200, text='{"ok": true}'):
        self.status_code = status_code
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise helper.requests.HTTPError(str(self.status_code), response=self)


class ApiSession:
    def __init__(self, *statuses):
        self.statuses = list(statuses)
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        return self._next()

    def post(self, url, data=None, timeout=None):
        return self._next()

    def _next(self):
        self.calls += 1
        return Response(self.statuses.pop(0) if self.statuses else 200)


def test_throttle_waits_between_calls():
    fake = FakeClock()
    throttle = helper.Throttle(min_gap=2.0, clock=fake.clock, sleep=fake.sleep)
    throttle.before_call()
    fake.now += 0.5
    throttle.before_call()
    fake.now += 5
    throttle.before_call()
    assert fake.slept == [1.5]


@pytest.mark.parametrize("status", [403, 429])
def test_rate_limit_stops_later_api_calls(status):
    session = ApiSession(status)
    with pytest.raises(helper.RateLimited):
        helper.api_get(session, "content.getAlbumDetails", albumid="1")
    with pytest.raises(helper.RateLimited):
        helper.api_post(session, {"__call": "song.getDetails", "pids": "x"})
    assert session.calls == 1


def test_other_http_errors_do_not_stop_the_run():
    session = ApiSession(404, 200)
    with pytest.raises(helper.requests.HTTPError):
        helper.api_get(session, "content.getAlbumDetails", albumid="1")
    assert helper.api_get(session, "content.getAlbumDetails", albumid="2") == {"ok": True}
