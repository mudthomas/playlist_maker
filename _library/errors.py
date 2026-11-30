# Error classes
class PlayListError(Exception):
    def __init__(self, message):
        self.message = message
        super().__init__(self.message)


class GenreError(PlayListError):
    def __init__(self, genres):
        self.message = "Artist does not match any genres."
        self.genres = genres
        super().__init__(self.message)


class ArtistNotFoundError(PlayListError):
    def __init__(self, artist):
        self.message = "Artist not found."
        self.artist = artist
        super().__init__(self.message)


class NoSongsFoundError(PlayListError):
    def __init__(self, artist):
        self.message = "No songs found matching artist."
        self.artist = artist
        super().__init__(self.message)


class SearchError(PlayListError):
    def __init__(self, artist):
        self.artist = artist
        self.message = f"Could not complete search for artist: {self.artist}."
        super().__init__(self.message)


class ArtistUnavailableError(PlayListError):
    def __init__(self, artist_id):
        self.artist_id = artist_id
        self.message = f"The music service no longer has an artist with id {self.artist_id}."
        super().__init__(self.message)


class GenreLookupError(PlayListError):
    def __init__(self, artist):
        self.artist = artist
        self.message = f"last.fm genre lookup failed (not a 'no genres' result) for artist: {self.artist}."
        super().__init__(self.message)


class ArtistCorrectionError(PlayListError):
    def __init__(self, artist):
        self.artist = artist
        self.message = f"last.fm lookup failed while resolving/correcting scrobbles for artist: {self.artist}."
        super().__init__(self.message)


class ScrobbleFetchError(PlayListError):
    def __init__(self, username):
        self.username = username
        self.message = f"Could not fetch the complete scrobble list for last.fm user: {self.username}."
        super().__init__(self.message)


class AlreadyCaughtUpError(PlayListError):
    def __init__(self, artist):
        self.artist = artist
        self.message = f"Already have enough corrected plays to overtake artist: {self.artist}."
        super().__init__(self.message)
