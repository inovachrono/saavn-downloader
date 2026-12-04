import math

from .album import Album
from ..download_manager import ARTISTS
from ..helper import RECOVERABLE_ERRORS, RateLimited, SaavnError

PAGE_SIZE = 10


class Artist:
    def __init__(self, session, manager, songs_only=False):
        self.session = session
        self.manager = manager
        self.songs_only = songs_only

    def get_artist_id(self, url):
        artist_id = self.manager.api.url_id(url, "artist", p="", n_song=10, n_album=14,
                                            sub_type="", category="", sort_order="")
        if not artist_id:
            raise SaavnError(f"Could not find an artist at {url}")
        return artist_id

    def get_artist_page(self, artist_id, **params):
        return self.manager.api.call("artist.getArtistPageDetails", artistId=artist_id, **params)

    def get_pages(self, name, artist_id, total, section):
        # all pages are fetched together and kept as one list, so pages fetched at different times can't drift apart
        def fetch():
            items, complete = [], True
            for page in range(math.ceil(total / PAGE_SIZE)):
                print(f"Getting {name} page {page + 1}")
                try:
                    data = self.get_artist_page(artist_id, **{f"n_{name}": PAGE_SIZE, "page": page})
                    items.extend(data[section][f"{name}s"])
                except RateLimited:
                    # no point asking for the other pages; the saved list (if any) is used instead
                    raise
                except RECOVERABLE_ERRORS as e:
                    self.manager.record_failure(f"Error getting {name} page {page + 1}: {e}")
                    complete = False
            return items, complete

        return self.manager.api.cached_list(f"artist-{name}s", {"artistId": artist_id, "total": total}, fetch)

    def get_album_ids(self, artist_id, total_albums):
        return [album["albumid"] for album in self.get_pages("album", artist_id, total_albums, "topAlbums")]

    def download_all_albums(self, artist_id, artist):
        total = int(artist["topAlbums"]["total"])
        print(f"Total albums of the artist: {total}")
        album_ids = self.get_album_ids(artist_id, total)
        print(f"Albums found: {len(album_ids)}")
        artist_folder = self.manager.with_id(artist.get("name"), artist_id)
        album = Album(self.session, self.manager)
        for album_id in album_ids:
            try:
                album.download_album(album_id, parent=(ARTISTS, artist_folder))
            except RECOVERABLE_ERRORS as e:
                self.manager.record_failure(f"Error getting album with ID {album_id}: {e}")

    def download_all_songs(self, artist_id, artist):
        total = int(artist["topSongs"]["total"])
        print(f"Total songs of the artist: {total}")
        artist_folder = self.manager.with_id(artist.get("name"), artist_id)
        songs = self.get_pages("song", artist_id, total, "topSongs")
        self.manager.download_songs(songs, ARTISTS, artist_folder, collection=("artist", artist_id))

    def start_download(self, url):
        artist_id = self.get_artist_id(url)
        artist = self.get_artist_page(artist_id)
        if self.songs_only:
            print("Downloading all songs of the artist")
            self.download_all_songs(artist_id, artist)
        else:
            print("Downloading all albums of the artist")
            self.download_all_albums(artist_id, artist)
