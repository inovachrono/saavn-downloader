import html

from ..download_manager import ALBUMS
from ..helper import SaavnError


class Album:
    def __init__(self, session, manager):
        self.session = session
        self.manager = manager

    def get_album_id(self, url):
        album_id = self.manager.api.url_id(url, "album")
        if not album_id:
            raise SaavnError(f"Could not find an album at {url}")
        return album_id

    def get_album(self, album_id):
        album = self.manager.api.call("content.getAlbumDetails", albumid=album_id)
        if "songs" not in album:
            raise SaavnError(f"No album found with ID {album_id}")
        return album

    def download_album(self, album_id, parent=(ALBUMS,)):
        album = self.get_album(album_id)
        print(f"Album: {html.unescape(album.get('name', album_id))}")
        folder = self.manager.with_id(album.get("name"), album_id)
        album_artist = html.unescape(album.get("primary_artists") or "") or None
        self.manager.download_songs(album["songs"], *parent, folder, album_artist=album_artist, numbered=True,
                                    collection=("album", album_id))

    def start_download(self, url):
        self.download_album(self.get_album_id(url))
