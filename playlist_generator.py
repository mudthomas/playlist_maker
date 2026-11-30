import bisect
import pylast as pl
import time
import yaml
from urllib.parse import quote_plus

from _library.advanced_pylast import advanced_pylast_User as pl_User
from _library.file_handler import (get_config, get_blacklist, get_graylist,
                                   get_opponent_list,
                                   get_saved_artists, save_artist_info,
                                   get_failed_artists, get_no_song_artists,
                                   blank_no_song_artist,
                                   save_failed_artists as save_failed_artists_to_file,
                                   save_no_song_artists as save_no_song_artists_to_file,
                                   get_lastfm_credentials, save_lastfm_credentials,
                                   get_service_credentials, save_service_credentials,
                                   migrate_legacy_auth_json, write_yaml,
                                   append_string_to_txt,
                                   get_own_scrobbles_cache, save_own_scrobbles_cache,
                                   get_own_scrobbles_fallback,
                                   get_opponent_scrobbles_cache, save_opponent_scrobbles,
                                   backup_opponent_scrobbles,
                                   get_opponent_scrobbles_fallback,
                                   get_artist_corrections,
                                   save_artist_corrections as save_artist_corrections_to_file,
                                   get_artist_genres, save_artist_genres)
from _library.music_services import get_music_service_class
from _library.errors import (GenreError, ArtistNotFoundError, NoSongsFoundError, SearchError,
                             ArtistCorrectionError, AlreadyCaughtUpError, ScrobbleFetchError,
                             GenreLookupError, ArtistUnavailableError)

BIG_NUMBER = 1000000  # Maybe replace this with numpy.inf or something...

# How many last.fm "HTTP 500" responses in a row get_user_scrobbles retries (10s
# apart) before giving up with a ScrobbleFetchError - which callers answer by
# falling back to the saved copy of that scrobble list, if there is one.
MAX_CONSECUTIVE_FETCH_ERRORS = 5

# How many times get_lastfm_artist_genres tries a last.fm tag lookup (1s, 2s apart)
# before raising GenreLookupError. An "artist not found" answer is final and never retried.
MAX_GENRE_LOOKUP_ATTEMPTS = 3

# How many SearchErrors in a row (across different artists) get_track_ids tolerates
# before giving up on the rest of the batch - see the except SearchError handler
# there. A single SearchError is treated as a one-off (the artist is skipped, the
# batch continues); only a run of consecutive ones is treated as evidence the
# service itself is struggling and worth stopping early for.
MAX_CONSECUTIVE_SEARCH_ERRORS = 3

# Friendlier prompt text for credential keys asked for interactively. Keys not
# listed here (e.g. a future service's own extra keys) just use the raw key name.
_CREDENTIAL_PROMPT_HINTS = {
    'FARMING_PLAYLIST_ID': 'Farming playlist id (must be public)',
    'STEALING_PLAYLIST_ID': 'Stealing playlist id (must be public)',
    'CLIENT_ID': 'client id',
    'CLIENT_SECRET': 'client secret',
}


def lastfm_artist_url(artist_name):
    return f"https://www.last.fm/music/{quote_plus(artist_name)}"


class Playlist_Generator:
    def __init__(self, settings, stop_event=None, skip_playlist_write=False):
        # Optional threading.Event - if given, checked at natural per-iteration
        # boundaries (each last.fm page fetched, each artist processed) and treated
        # as a cooperative KeyboardInterrupt. Lets a GUI's Stop button request a
        # clean abort without touching Python's real signal handling. None (the
        # CLI's Playlist_Generator(get_config()) call) means this is never checked,
        # so CLI behavior is unchanged.
        self.stop_event = stop_event
        # When True, farm_crowns/steal_crowns still do all the last.fm/Tidal lookups
        # and update every local cache (saved_artists.json, failed_artists.yaml,
        # no_song_artists.json, artist_corrections.json, own_scrobbles_cache.json,
        # opponent_scrobbles.json) exactly as normal, but skip the final
        # empty_playlist/add_to_playlist calls - a "build the database, don't touch
        # the real playlist" mode. Deliberately a constructor kwarg rather than a
        # config.yaml setting: this is a one-off, per-run choice (mainly useful from
        # the GUI while iterating on genres/blacklist/graylist), not something a
        # scheduled headless run should ever silently inherit.
        self.skip_playlist_write = skip_playlist_write
        self.general_settings = settings['general_settings']
        self.farming_settings = settings['farming_settings']
        self.stealing_settings = settings['stealing_settings']
        self.verbose = self.general_settings['verbose']
        self.genre_source = self.general_settings['genre_source']
        self.popular = self.general_settings['popular']
        self.music_service_name = self.general_settings['music_service']
        self.service_sleep_time = self.general_settings['sleep_time_music_service']
        self.Lastfm_sleep_time = self.general_settings['sleep_time_Lastfm']
        self.own_scrobbles_cache_hours = self.general_settings['own_scrobbles_cache_hours']
        # 0 disables mid-run checkpointing entirely (only do_exit_stuff's end-of-run
        # save applies, as before) - see _checkpoint_if_needed.
        self.checkpoint_after_failures = self.general_settings['checkpoint_after_failures']
        # In-memory cache for get_own_full_dict/get_own_scrobbles - see
        # _load_fresh_own_scrobbles_cache. Populated on first use by whichever of the
        # two is called first, regardless of whether farm_crowns or steal_crowns runs
        # first, so a single process never crawls its own last.fm library twice.
        self._own_scrobbles_full = None
        self.instance_fail_list, self.instance_no_songs = {}, {}
        self.skipped_genres = {}
        self.artist_corrections = get_artist_corrections()
        self.artist_genres = get_artist_genres()
        self.saved_artists = get_saved_artists(self.music_service_name)
        self.failed_artists = get_failed_artists(self.music_service_name)
        self.no_song_artists = get_no_song_artists(self.music_service_name)
        self._move_cached_no_song_artists()
        self.remove_list = []

        # Splits a pre-multi-service auth.json into auth_lastfm.json/auth_<service>.json
        # the first time this runs after upgrading. No-op if auth.json doesn't exist.
        migrate_legacy_auth_json()

        service_class = get_music_service_class(self.music_service_name)
        required_keys = service_class.required_credential_keys()

        lastfm_credentials = get_lastfm_credentials()
        service_credentials = get_service_credentials(self.music_service_name)

        if lastfm_credentials is None or service_credentials is None:
            missing = []
            if lastfm_credentials is None:
                missing.append("last.fm")
            if service_credentials is None:
                missing.append(self.music_service_name)
            self.add_to_error_log(f"No credentials found for: {', '.join(missing)}.", True)
            print("If you generate credential files your details will be saved in plain text.")
            print("It is possible to run the script without saving your credentials,")
            print("but they will still be in active memory.")
            print("I do not feel confident to say whether or not credentials cannot be extracted from memory.")
            print("I have no interest to construct a workaround for that at this point in time.")
            print("Use at own risk.")
            while True:
                generate_flag = input("Generate credential file(s)? Otherwise credentials will not be stored. (y/n): ")
                if generate_flag in ['Y', 'y']:
                    print("\nCredentials will be saved.\n")
                    break
                elif generate_flag in ['N', 'n']:
                    print("\nCredentials will NOT be saved.\n")
                    break
            if lastfm_credentials is None:
                lastfm_credentials = {'LASTFM_API_KEY': input("last.fm API key: "),
                                      'LASTFM_API_SECRET': input("last.fm API secret: "),
                                      'LASTFM_USERNAME': input("last.fm API username: "),
                                      'LASTFM_PASSWORD': input("last.fm API password: ")}
                if generate_flag in ['Y', 'y']:
                    save_lastfm_credentials(lastfm_credentials)
            if service_credentials is None:
                service_credentials = {
                    key: input(f"{self.music_service_name} {_CREDENTIAL_PROMPT_HINTS.get(key, key)}: ")
                    for key in required_keys
                }
                if generate_flag in ['Y', 'y']:
                    save_service_credentials(self.music_service_name, service_credentials)

        self.my_Lastfm_username = lastfm_credentials['LASTFM_USERNAME']
        self.pl_net = pl.LastFMNetwork(api_key=lastfm_credentials['LASTFM_API_KEY'],
                                       api_secret=lastfm_credentials['LASTFM_API_SECRET'],
                                       username=self.my_Lastfm_username,
                                       password_hash=pl.md5(lastfm_credentials['LASTFM_PASSWORD']))

        self.farming_playlist = service_credentials['FARMING_PLAYLIST_ID']
        self.stealing_playlist = service_credentials['STEALING_PLAYLIST_ID']
        self.service = service_class(service_credentials,
                                     sleep_time=self.service_sleep_time,
                                     verbose=self.verbose,
                                     error_logger=self.add_to_error_log)

        self.blacklist_artists = get_blacklist()
        self.graylist_artists = set(get_graylist())
        self.opponent_list = get_opponent_list()

    # LastFM Stuff
    def get_user_scrobbles(self, Lastfm_username, max_scrobbles=BIG_NUMBER, min_scrobbles=1,
                           min_artists=BIG_NUMBER, starting_page=1):
        """Fetches the 1000 top artist for the logged in user and filters out those with scrobbles over the target.
        If the result is less than min_artists, the process is repeated for the next 1000 top artists.

        Args:
            scrobble_target (int): Number of scrobbles that should be reached.
            min_artists (int, optional): The minimum number of artist fetched. Defaults to 20.

        Returns:
            {artist: scrobbles}: A dictionary with artist as keys and number of plays needed to reach target as values.
        """
        def find_first_entry_under_limit(group, limit):
            """First index in `group` (sorted by descending .weight) whose weight is
            under `limit` - the boundary between the 'weight >= limit' and
            'weight < limit' runs. O(log n) via bisect and never reads out of range,
            unlike the hand-rolled step search this replaces (which could stall
            forever once its fixed jump schedule rounded down to a zero-length step
            before finding the boundary - reproducibly common for
            find_last_entry_over_limit below, rarer but still possible here).
            """
            return bisect.bisect_right(group, -limit, key=lambda a: -int(a.weight))

        def find_last_entry_over_limit(group, limit):
            """Last index in `group` (sorted by descending .weight) whose weight is
            still >= limit - one before the same boundary found by
            find_first_entry_under_limit.
            """
            return bisect.bisect_right(group, -limit, key=lambda a: -int(a.weight)) - 1

        Lastfm_user = pl_User(Lastfm_username, self.pl_net)
        page_no = starting_page
        ret = {}
        consecutive_server_errors = 0
        # while len(ret.keys()) < min_artists:
        while True:
            if self.stop_event is not None and self.stop_event.is_set():
                raise KeyboardInterrupt
            try:
                top_artists = Lastfm_user.get_top_artists(limit=1000, page=page_no)
                time.sleep(self.Lastfm_sleep_time)
            except pl.WSError as e:
                # Any failure raises instead of returning what was fetched so far: a
                # partial list silently treated as complete would get cached/saved
                # over the previous good one. Callers fall back to that one instead.
                if e.details == "Connection to the API failed with HTTP code 500":
                    consecutive_server_errors += 1
                    if consecutive_server_errors >= MAX_CONSECUTIVE_FETCH_ERRORS:
                        self.add_to_error_log(
                            f"last.fm kept returning HTTP 500 while fetching scrobbles for {Lastfm_username}.", True)
                        raise ScrobbleFetchError(Lastfm_username) from e
                    time.sleep(10)
                else:
                    self.add_to_error_log("Here follows an error from pyLast. I want to be able to handle it:", True)
                    self.add_to_error_log(e, True)
                    raise ScrobbleFetchError(Lastfm_username) from e
            else:
                consecutive_server_errors = 0
                if len(top_artists):  # Failsafe, just in case all artists have been fetched.
                    if int(top_artists[-1].weight) >= max_scrobbles:
                        page_no += 1
                    else:
                        if max_scrobbles > int(top_artists[0].weight):
                            bottom_index = 0
                        else:
                            bottom_index = find_first_entry_under_limit(top_artists, max_scrobbles)
                        if int(top_artists[-1].weight) >= min_scrobbles:
                            ret.update({a.item.get_name(): int(a.weight) for a in top_artists[bottom_index:]})
                            page_no += 1
                        else:
                            # find_last_entry_over_limit returns the last INCLUSIVE index
                            # over the limit, but the slice below needs an exclusive end -
                            # +1 here keeps that artist in the result instead of dropping it.
                            top_index = find_last_entry_over_limit(top_artists, min_scrobbles) + 1
                            ret.update({a.item.get_name(): int(a.weight) for a in top_artists[bottom_index:top_index]})
                            break
                else:
                    break
        return ret

    def _load_fresh_own_scrobbles_cache(self):
        """Returns the full {artist: scrobbles} snapshot for this account if one is
        already in memory (populated earlier this run) or on disk and still younger
        than general_settings.own_scrobbles_cache_hours, else None.

        Deliberately read-only: it never fetches from last.fm itself, so it can be
        used opportunistically by get_own_scrobbles without forcing a full crawl
        when nothing fresh is available yet.
        """
        if self._own_scrobbles_full is not None:
            return self._own_scrobbles_full
        cached = get_own_scrobbles_cache()
        if cached is None:
            return None
        age_hours = (time.time() - cached['timestamp']) / 3600
        if age_hours >= self.own_scrobbles_cache_hours:
            return None
        self._own_scrobbles_full = cached['data']
        return self._own_scrobbles_full

    def get_own_full_dict(self):
        """Fetches all top artist for the logged in user.

        Reuses a cached snapshot (own_scrobbles_cache.json, from this or an earlier
        run) if it's younger than general_settings.own_scrobbles_cache_hours, instead
        of re-crawling all of last.fm - get_own_scrobbles reads the same cache, so
        whichever of the two runs first in a given process does the one full fetch
        and the other reuses it for free.

        Returns:
            {artist: scrobbles}: A dictionary with artist as keys and scrobbles as values.
        """
        cached = self._load_fresh_own_scrobbles_cache()
        if cached is not None:
            if self.verbose:
                print("## Reusing locally stored data of own scrobbles ##")
            return cached
        if self.verbose:
            print("## Fetching own scrobbles from lastFM ##")
        try:
            data = self.get_user_scrobbles(Lastfm_username=self.my_Lastfm_username)
        except ScrobbleFetchError:
            saved = get_own_scrobbles_fallback()
            if saved is None:
                raise
            age_days = (time.time() - saved['timestamp']) / 86400
            self.add_to_error_log(f"Could not fetch own scrobbles from last.fm - "
                                  f"falling back to the saved copy from {age_days:.1f} days ago.", True)
            # Deliberately not re-saved: that would stamp old data with a fresh timestamp.
            self._own_scrobbles_full = saved['data']
            return saved['data']
        self._own_scrobbles_full = data
        save_own_scrobbles_cache(int(time.time()), data)
        if self.verbose:
            print("\t### Done ###")
        return data

    def get_own_scrobbles(self, scrobble_target):
        """Fetches the logged-in user's full top-artists dict (see get_own_full_dict,
        which handles the cache-or-fetch logic) and filters it down to artists below
        scrobble_target.

        Delegates to get_own_full_dict rather than doing its own bounded fetch (as it
        used to): get_user_scrobbles' pagination only stops once it drops below
        min_scrobbles (always 1 here, never raised), so a "bounded" fetch targeting
        farm_crowns's low scrobble_target still has to crawl every page down to
        1-play artists anyway - identical API cost to the full crawl, just without
        ever populating own_scrobbles_cache.json. Going through get_own_full_dict
        means farm_crowns now benefits from (and populates) the same cache
        steal_crowns already did, instead of that cache going unused by any
        farming-only workflow.

        Args:
            scrobble_target (int): Number of scrobbles that should be reached.

        Returns:
            {artist: scrobbles}: A dictionary with artist as keys and number of plays needed to reach target as values.
        """
        return {artist: plays for artist, plays in self.get_own_full_dict().items() if plays < scrobble_target}

    def get_opponent_scrobbles(self, opponent_Lastfm_username, scrobble_target=30):
        """Fetches the top artists for the specified user that are over or equal to the target.

        Returns:
            {artist: scrobbles}: A dictionary with artist as keys and scrobbles as values.
        """
        return self.get_user_scrobbles(Lastfm_username=opponent_Lastfm_username,
                                       min_scrobbles=scrobble_target,
                                       starting_page=1)

    def get_lastfm_artist_genres(self, artist_name, limit=10):
        """Fetches an artist's top user-submitted tags from last.fm, used as a genre substitute.

        Args:
            artist_name (str): The artist to look up.
            limit (int, optional): Max number of tags to fetch. Defaults to 10.

        Returns:
            [str]: A list of tag names. Empty if last.fm has none, or the artist was not found.

        Raises:
            GenreLookupError: last.fm kept failing for any other reason (server/network
                errors). Distinct from an empty result so the caller doesn't cache a
                failure as "this artist has no genres".
        """
        for attempt in range(MAX_GENRE_LOOKUP_ATTEMPTS):
            try:
                top_tags = pl.Artist(artist_name, self.pl_net).get_top_tags(limit=limit)
                time.sleep(self.Lastfm_sleep_time)
                return [tag.item.get_name() for tag in top_tags]
            except pl.WSError as e:
                if str(e.status) == str(pl.STATUS_INVALID_PARAMS):  # "The artist you supplied could not be found"
                    self.add_to_error_log(f"last.fm tag lookup found no such artist: {artist_name}", self.verbose)
                    return []
                error = e
            except (pl.NetworkError, pl.MalformedResponseError) as e:
                error = e
            self.add_to_error_log(f"last.fm tag lookup failed for {artist_name} "
                                  f"(attempt {attempt + 1} of {MAX_GENRE_LOOKUP_ATTEMPTS}):", self.verbose)
            self.add_to_error_log(error, self.verbose)
            if attempt < MAX_GENRE_LOOKUP_ATTEMPTS - 1:
                time.sleep(2 ** attempt)
        raise GenreLookupError(artist_name)

    def get_lastfm_artist_correction(self, artist_name):
        """Returns last.fm's corrected/canonical form of artist_name, e.g. resolving a
        romanized name to the native-script name last.fm actually aggregates a user's
        scrobbles under (or vice versa) - see steal_crowns, where this is used as a
        fallback when a direct name lookup into my_top_artists misses.

        Cached in self.artist_corrections (artist_corrections.json) so a given artist
        is only ever looked up once, across this and future runs. Returns artist_name
        unchanged if last.fm has no correction for it; a failed lookup also returns
        artist_name unchanged but isn't cached, so it's retried next time instead of
        being stuck on a possibly-transient error.
        """
        if artist_name in self.artist_corrections:
            return self.artist_corrections[artist_name]
        try:
            corrected = pl.Artist(artist_name, self.pl_net).get_correction()
            time.sleep(self.Lastfm_sleep_time)
        except pl.WSError as e:
            if self.verbose:
                print(f"last.fm artist correction lookup failed for {artist_name}")
            self.add_to_error_log(f"last.fm artist correction lookup failed for {artist_name}:", True)
            self.add_to_error_log(e, True)
            return artist_name
        corrected = corrected or artist_name
        self.artist_corrections[artist_name] = corrected
        return corrected
    # End LastFM stuff

    # Playlist stuff
    def _get_skip_artists(self):
        """Returns the set of artist names that should never be added to a playlist:
        the user's blacklist, plus artists already known (from a previous run) to
        fail search or have no matching songs on the active music service.

        A set rather than a list so `artist not in skip_artists` (farm_crowns) is
        O(1) instead of an O(n) scan per artist.
        """
        return set(self.blacklist_artists) | self.failed_artists.keys() | self.no_song_artists.keys()

    def farm_crowns(self):
        """Populates the 'Farming playlist' with enough plays to reach target for each artist.
        The number of songs per artists are also limited to their top tracks on the active music service.

        Args:
            scrobble_target (int, optional): The target number of scrobbles per artist. Defaults to 30.
            number_of_tracks (int, optional): Number of songs to be added to playlist. Defaults to 500.
        """
        try:
            scrobble_target = self.farming_settings['crown_goal']
            self.genres = self.farming_settings['genres']
            # 0 means "no cap" in config.yaml - substitute BIG_NUMBER so min(artist[1], ...)
            # in get_artist_track_ids doesn't slice everyone down to zero tracks.
            self.max_songs_per_artist = self.farming_settings['max_songs_per_artist'] or BIG_NUMBER
            if self.verbose:
                print("\n## Generating list for farming own crowns ##")
            top_artists = self.get_own_scrobbles(scrobble_target)
            skip_artists = self._get_skip_artists()
            top_artists = [[key, scrobble_target - value] for key, value in top_artists.items() if key not in skip_artists]
            # Filtered separately from skip_artists, same as the reuse gap in steal_crowns -
            # get_own_scrobbles can serve a cached snapshot (own_scrobbles_cache.json), so a
            # newly graylisted artist needs its own check here rather than folding into
            # _get_skip_artists.
            top_artists = [[key, value] for key, value in top_artists if key not in self.graylist_artists]
            try:
                track_ids = self.get_track_ids(top_artists, self.farming_settings['playlist_length'])
            finally:
                self.update_bad_artists()
                self.save_local_artist_info()
                self.save_failed_artists()
                self.save_no_song_artists()
            if self.skip_playlist_write:
                if self.verbose:
                    print("Database-only mode: skipping the farming playlist write.")
            else:
                self.service.empty_playlist(self.farming_playlist)
                self.service.add_to_playlist(track_ids, self.farming_playlist)
            self.farming_settings['last_run'] = int(time.strftime('%j'))
        finally:
            # Persist config.yaml/log.yaml for this run regardless of whether the
            # above completed, raised, or was interrupted (e.g. the GUI's Stop
            # button) - otherwise a run cut short before this point silently
            # discards every setting configured for it, not just the artist-level
            # caches the inner try/finally above already protects.
            self.do_exit_stuff()
        return True

    def steal_crowns(self):
        """Populates the 'Stealing playlist' with enough plays to overtake opponents.
        The number of songs per artists are also limited to their top tracks on the active music service.

        Args:
            scrobble_target (int, optional): Lower scrobble limit of opponent entries to target. Defaults to 30.
            number_of_tracks (int, optional): Number of songs to be added to playlist. Defaults to 500.
        """
        try:
            if self.verbose:
                print("\n## Generating list for stealing others crowns ##")
            self.genres = self.stealing_settings['genres']
            self.max_songs_per_artist = self.stealing_settings['max_songs_per_artist'] or BIG_NUMBER
            scrobble_target = self.stealing_settings['crown_goal']
            number_of_tracks = self.stealing_settings['playlist_length']
            reuse = self.should_opp_scrobbles_be_reused()
            if reuse:
                if self.verbose:
                    print("## Reusing previous opponent scrobbles ##")
                top_artists = get_opponent_scrobbles_cache()
                if top_artists is None:
                    self.add_to_error_log("No previous opponent scrobbles found, getting new instead.", True)
                    reuse = False
                elif not len(top_artists):
                    self.add_to_error_log("Old list empty, getting new instead.", True)
                    reuse = False
            if not reuse:
                if self.verbose:
                    print("## Downloading opponent scrobbles ##")
                    print(f"\tOpponent 1 of {len(self.opponent_list)}")
                try:
                    top_artists = self.get_opponent_scrobbles(self.opponent_list[0], scrobble_target)
                    for i in range(1, len(self.opponent_list)):
                        opponent = self.opponent_list[i]
                        if self.verbose:
                            print(f"\tOpponent {i+1} of {len(self.opponent_list)}")
                        opponent_dict = self.get_opponent_scrobbles(opponent, scrobble_target)
                        for artist, scrobbles in opponent_dict.items():
                            top_artists.update({artist: max(scrobbles, top_artists.get(artist, 0))})
                except ScrobbleFetchError:
                    top_artists = get_opponent_scrobbles_fallback()
                    if top_artists is None:
                        raise
                    self.add_to_error_log("Could not fetch all opponents' scrobbles from last.fm - "
                                          "falling back to the previously saved opponent list.", True)
                    # The backup is unculled, so drop artists already known to be unusable.
                    for artist in self._get_skip_artists():
                        top_artists.pop(artist, None)
                    # Counts as a reuse: the stale list must not reset last_opponent_save below.
                    reuse = True
                else:
                    if self.verbose:
                        print("All opponents fetched.")
                    # Backed up exactly as fetched, before any artists are culled from it.
                    backup_opponent_scrobbles(top_artists)
                    skip_artists = self._get_skip_artists()
                    for artist in skip_artists:
                        top_artists.pop(artist, None)
                    save_opponent_scrobbles(top_artists)

            my_top_artists = self.get_own_full_dict()

            top_artists_list = []
            for artist, scrobbles in top_artists.items():
                if artist in self.graylist_artists:
                    continue
                if scrobbles >= scrobble_target:
                    my_scrobble = my_top_artists.get(artist, 0)
                    if self.stealing_settings['overtake'] and not my_scrobble:
                        self.remove_list.append(artist)
                        continue
                    scrobbles -= my_scrobble
                    if scrobbles >= 0:
                        top_artists_list.append([artist, scrobbles + 1])
                    else:
                        self.remove_list.append(artist)

            top_artists_list.sort(key=lambda x: x[1])
            try:
                track_ids = self.get_track_ids(top_artists_list, number_of_tracks, my_top_artists=my_top_artists)
            finally:
                self.update_bad_artists()
                self.save_local_artist_info()
                self.save_failed_artists()
                self.save_no_song_artists()
                self.save_artist_corrections()
                if len(self.remove_list):
                    for artist in self.remove_list:
                        try:
                            top_artists.pop(artist)
                        except KeyError:
                            continue
                    save_opponent_scrobbles(top_artists)

            if self.skip_playlist_write:
                if self.verbose:
                    print("Database-only mode: skipping the stealing playlist write.")
            else:
                self.service.empty_playlist(self.stealing_playlist)
                self.service.add_to_playlist(track_ids, self.stealing_playlist)

            if not reuse:
                self.stealing_settings['last_opponent_save'] = int(time.strftime('%j'))
                self.stealing_settings['saved_opponent_goal'] = self.stealing_settings['crown_goal']
            self.stealing_settings['last_run'] = int(time.strftime('%j'))
        finally:
            # See farm_crowns - persist config.yaml/log.yaml regardless of whether
            # the above completed, raised, or was interrupted (e.g. the GUI's Stop
            # button).
            self.do_exit_stuff()
        return True
    # End Playlist stuff

    def clean_string(self, input_string):
        string_to_clean = input_string.lower()
        return string_to_clean

    def check_genres(self, artist_genres_input):
        artist_genres = [g.lower().strip() for g in artist_genres_input]
        needed_genres = []
        wildcard_genres = []
        wanted_genres = []
        for g in self.genres:
            if g[0] == '-':
                for artist_genre in artist_genres:
                    if g[1:].lower().strip() in artist_genre:
                        return False
            elif g[0] == '+':
                for artist_genre in artist_genres:
                    if g[1:].lower().strip() in artist_genre:
                        needed_genres.append(g[1:].lower().strip())
                        break
                else:
                    return False
            elif g[0] == '*':
                wildcard_genres.append(g[1:].lower().strip())
            else:
                wanted_genres.append(g.lower().strip())
        # If a genre starts with an asterisk it can be a partial genre
        for wanted_genre in wildcard_genres:
            for artist_genre in artist_genres:
                if wanted_genre in artist_genre:
                    return True
        # Other genres must match exactly
        for wanted_genre in wanted_genres:
            for artist_genre in artist_genres:
                if wanted_genre == artist_genre:
                    return True
                 # Also test combinations with needed genres. 
                 # This will catch genres like "swedish rock" that lacks just "rock".
                elif wanted_genre in artist_genre:
                    for needed_genre in needed_genres:
                        if needed_genre in artist_genre:
                            return True
        return False

    def get_relevant_artist_genres(self, artist_name, saved_artist):
        """Returns the cached genre/tag list for whichever source general_settings.genre_source
        selects ('Spotify' or 'LastFM'), fetching and caching it first if needed.

        Spotify genres arrive for free with the artist search result, so only the 'genres_spotify'
        placeholder is filled in here if it's genuinely empty. LastFM tags require a dedicated API
        call, made only the first time an artist is looked up under that source.

        Note this always reads/writes 'genres_spotify' regardless of which music_service is active -
        that field is only meaningful when music_service is also 'Spotify', since genre tags come
        along with whichever service's artist search is actually being used.

        Args:
            artist_name (str): The artist's key in self.saved_artists.
            saved_artist (dict): That artist's saved_artists entry.

        Returns:
            [str]: The artist's genres/tags for the configured source. Never empty -
                   '+ NO GENRE +' is used as a placeholder so a lookup isn't repeated.
        """
        genre_key = 'genres_spotify' if self.genre_source == 'Spotify' else 'genres_lastfm'
        if self.genre_source == 'LastFM':
            # Tags fetched ahead of time (see fetch_own_artist_genres) take priority over an
            # empty entry or a '+ NO GENRE +' placeholder, and need no last.fm call.
            known = self.artist_genres.get(artist_name)
            no_genre = ['+ NO GENRE +']
            if known and (not saved_artist[genre_key]
                          or (saved_artist[genre_key] == no_genre and known != no_genre)):
                saved_artist[genre_key] = list(known)
                self.saved_artists.update({artist_name: saved_artist})
        if not len(saved_artist[genre_key]):
            if self.genre_source == 'LastFM':
                saved_artist[genre_key] = self.get_lastfm_artist_genres(artist_name)
            if not len(saved_artist[genre_key]):
                saved_artist[genre_key] = ['+ NO GENRE +']
            self.saved_artists.update({artist_name: saved_artist})
        return saved_artist[genre_key]

    def recheck_no_genre_artists(self, save_every=200):
        """Looks up the last.fm tags again for every saved artist currently cached as
        '+ NO GENRE +' (for the active music service), e.g. ones wrongly marked during
        a last.fm outage before failed lookups stopped being cached.

        An artist that now has tags gets them. One that still has none (or isn't on
        last.fm) keeps the placeholder, and one whose lookup fails again is left as it
        was. Progress is saved to the artist cache every `save_every` lookups and at the
        end - also when interrupted, e.g. by stop_event - so a long recheck can be
        stopped and resumed (already-fixed artists are no longer '+ NO GENRE +').

        Returns:
            dict: counts of 'checked', 'updated', 'still_no_genre' and 'failed'.
        """
        no_genre = ['+ NO GENRE +']
        targets = [name for name, info in self.saved_artists.items() if info.get('genres_lastfm') == no_genre]
        counts = {'checked': 0, 'updated': 0, 'still_no_genre': 0, 'failed': 0}
        if self.verbose:
            print(f"## Rechecking {len(targets)} artists marked '+ NO GENRE +' ##")
        try:
            for name in targets:
                if self.stop_event is not None and self.stop_event.is_set():
                    raise KeyboardInterrupt
                counts['checked'] += 1
                try:
                    genres = self.get_lastfm_artist_genres(name)
                except GenreLookupError:
                    counts['failed'] += 1
                    continue
                if genres:
                    self.saved_artists[name]['genres_lastfm'] = genres
                    counts['updated'] += 1
                else:
                    counts['still_no_genre'] += 1
                if counts['checked'] % save_every == 0:
                    self.save_local_artist_info()
        finally:
            self.save_local_artist_info()
        if self.verbose:
            print(f"\t### Done: {counts['updated']} updated, {counts['still_no_genre']} still without genres, "
                  f"{counts['failed']} failed (left unchanged) of {counts['checked']} checked ###")
        return counts

    def recheck_no_song_artists(self, save_every=10):
        """Searches the music service again for every artist in no_song_artists. A fresh
        search tries every same-named candidate, which an artist given up on earlier (e.g.
        before get_artist_track_ids tried other candidates) may never have got.

        An artist with songs now moves back into saved_artists (new id/tracks) and leaves
        no_song_artists. One that still has none, or whose search fails, stays as it was.
        Saved every `save_every` lookups and at the end - also when interrupted, e.g. by
        stop_event - and a run stops early after MAX_CONSECUTIVE_SEARCH_ERRORS failed searches.

        Returns:
            dict: counts of 'checked', 'recovered', 'still_no_songs' and 'failed'.
        """
        counts = {'checked': 0, 'recovered': 0, 'still_no_songs': 0, 'failed': 0}
        targets = list(self.no_song_artists)
        # Normally set per run by farm_crowns/steal_crowns. One track proves an artist has
        # songs, and no genre filtering applies here.
        self.genres = []
        self.max_songs_per_artist = 1
        consecutive_failures = 0
        if self.verbose:
            print(f"## Rechecking {len(targets)} artists with no songs on {self.music_service_name} ##")
        try:
            for name in targets:
                if self.stop_event is not None and self.stop_event.is_set():
                    raise KeyboardInterrupt
                counts['checked'] += 1
                track_ids = None
                try:
                    # The artist has no saved_artists entry (it lives in no_song_artists), so
                    # this searches from scratch, keeping the old record's genres.
                    track_ids = self._get_artist_track_ids([name, 1], previous_entry=self.no_song_artists[name])
                except ArtistNotFoundError:
                    track_ids = []
                except SearchError:
                    pass
                finally:
                    if not track_ids:
                        # A search that found no songs can leave an empty entry behind.
                        self.saved_artists.pop(name, None)
                if track_ids is None:
                    counts['failed'] += 1
                    consecutive_failures += 1
                    print(f"{name}: search FAILED")
                    if consecutive_failures >= MAX_CONSECUTIVE_SEARCH_ERRORS:
                        print(f"{MAX_CONSECUTIVE_SEARCH_ERRORS} failed searches in a row - "
                              "stopping early instead of hammering a struggling API.")
                        break
                    continue
                consecutive_failures = 0
                if track_ids:
                    del self.no_song_artists[name]
                    counts['recovered'] += 1
                    print(f"{name}: songs found")
                else:
                    counts['still_no_songs'] += 1
                if counts['checked'] % save_every == 0:
                    self.save_no_song_artists()
                    self.save_local_artist_info()
        finally:
            # no_song_artists first, so an interruption can leave a duplicate but never lose a record.
            self.save_no_song_artists()
            self.save_local_artist_info()
        if self.verbose:
            print(f"\t### Done: {counts['recovered']} recovered, {counts['still_no_songs']} still without "
                  f"songs, {counts['failed']} failed (left unchanged) of {counts['checked']} checked ###")
        return counts

    def print_no_song_artist_links(self):
        """Prints the last.fm page of every artist in no_song_artists (for the active
        music service), alphabetically, with the plays that were needed - for checking by
        hand what they actually are. Returns the number of artists printed.
        """
        for name in sorted(self.no_song_artists, key=str.lower):
            plays_needed = self.no_song_artists[name].get('plays_needed')
            suffix = '' if plays_needed is None else f"  ({plays_needed} plays needed)"
            print(f"{name}: {lastfm_artist_url(name)}{suffix}")
        return len(self.no_song_artists)

    def fetch_own_artist_genres(self):
        """Fetches and saves last.fm tags for your own artists - the ones farm_crowns
        would target (fewer plays than farming's crown_goal) - without building any
        playlist. Prints every artist with your current scrobbles, and says so when a
        lookup fails. Most-played artists come first. Tags go to artist_genres.json.

        Returns:
            dict: counts of 'fetched', 'already_known' and 'failed'.
        """
        target = self.farming_settings['crown_goal']
        print(f"## Fetching genres for own artists with fewer than {target} scrobbles ##")
        own = self.get_own_scrobbles(target)
        return self._fetch_genres(self._unskipped_by_plays(own))

    def fetch_opponent_artist_genres(self):
        """Fetches and saves last.fm tags for the artists in the saved opponent list
        (opponent_scrobbles.json, whatever its age) without building any playlist.
        Prints every artist with the opponents' top scrobble count, and says so when a
        lookup fails. Most-played artists come first. Tags go to artist_genres.json.

        Returns:
            dict: counts of 'fetched', 'already_known' and 'failed'.
        """
        opponents = get_opponent_scrobbles_fallback()
        if opponents is None:
            print("No saved opponent scrobbles found - run stealing once to download them first.")
            return {'fetched': 0, 'already_known': 0, 'failed': 0}
        print(f"## Fetching genres for {len(opponents)} opponent artists ##")
        return self._fetch_genres(self._unskipped_by_plays(opponents))

    def _unskipped_by_plays(self, scrobbles):
        """[(artist, plays)], most plays first, without artists no playlist would ever use
        (blacklisted, graylisted, or known to fail on the music service)."""
        unwanted = self._get_skip_artists() | self.graylist_artists
        return sorted(((artist, plays) for artist, plays in scrobbles.items() if artist not in unwanted),
                      key=lambda item: item[1], reverse=True)

    def _fetch_genres(self, artists, save_every=200):
        """Shared loop of fetch_own_artist_genres/fetch_opponent_artist_genres. Saves
        artist_genres.json every `save_every` fetches and at the end (also when stopped
        via stop_event), and stops early after MAX_CONSECUTIVE_SEARCH_ERRORS failed
        lookups in a row, since that means last.fm itself is struggling.
        """
        counts = {'fetched': 0, 'already_known': 0, 'failed': 0}
        consecutive_failures = 0
        total = len(artists)
        try:
            for i, (artist, plays) in enumerate(artists, start=1):
                if self.stop_event is not None and self.stop_event.is_set():
                    raise KeyboardInterrupt
                prefix = f"[{i}/{total}] {artist}: {plays} scrobbles"
                if self.artist_genres.get(artist) or self.saved_artists.get(artist, {}).get('genres_lastfm'):
                    counts['already_known'] += 1
                    continue
                try:
                    tags = self.get_lastfm_artist_genres(artist)
                except GenreLookupError:
                    counts['failed'] += 1
                    consecutive_failures += 1
                    print(f"{prefix} - FAILED to fetch genres")
                    if consecutive_failures >= MAX_CONSECUTIVE_SEARCH_ERRORS:
                        print(f"{MAX_CONSECUTIVE_SEARCH_ERRORS} failed lookups in a row - "
                              "stopping early instead of hammering a struggling API.")
                        break
                    continue
                consecutive_failures = 0
                self.artist_genres[artist] = tags or ['+ NO GENRE +']
                counts['fetched'] += 1
                print(prefix)
                if counts['fetched'] % save_every == 0:
                    save_artist_genres(self.artist_genres)
        finally:
            save_artist_genres(self.artist_genres)
        print(f"\t### Done: {counts['fetched']} fetched, {counts['already_known']} already known, "
              f"{counts['failed']} failed of {total} ###")
        return counts

    def filter_tracks(self, artist_name, tracks):
        artist_name = self.clean_string(artist_name)
        return [track for track in tracks if self.clean_string(track.artist_name) == artist_name]

    def _resolve_actual_name(self, artist_name):
        """Returns last.fm's corrected name for artist_name, or '' if last.fm already
        considers it canonical (no correction needed). Raises ArtistCorrectionError on
        a last.fm lookup failure.
        """
        try:
            corrected_name = pl.Artist(artist_name, self.pl_net).get_correction()
        except pl.WSError:
            raise ArtistCorrectionError(artist_name)
        return '' if corrected_name == artist_name else corrected_name

    def _apply_correction_adjustment(self, artist, actual_name, my_top_artists):
        """Adjusts artist[1] (plays still needed) in place using the real play count
        under actual_name, since the direct my_top_artists lookup that originally
        computed it (in steal_crowns) may have missed plays filed under a
        differently-spelled name. Raises AlreadyCaughtUpError if this reveals enough
        plays that none are needed anymore, or ArtistCorrectionError on a last.fm
        lookup failure.
        """
        try:
            diff = my_top_artists.get(artist[0], 0)
            diff -= pl.Artist(actual_name, self.pl_net, username=self.my_Lastfm_username).get_userplaycount()
        except pl.WSError:
            raise ArtistCorrectionError(artist[0])
        artist[1] = max(0, artist[1] + diff)
        if artist[1] <= 0:
            raise AlreadyCaughtUpError(artist[0])

    def get_artist_track_ids(self, artist, my_top_artists=None):
        try:
            return self._get_artist_track_ids(artist, my_top_artists)
        except ArtistUnavailableError:
            # The saved id no longer exists on the music service. Drop the stale entry and
            # search again for a current one - keeping its cached genre tags, which can't
            # always be fetched again.
            stale_entry = self.saved_artists.pop(artist[0], None)
            if stale_entry is None:
                raise
            print(f"{artist[0]}: saved id {stale_entry.get('uri')} no longer exists on "
                  f"{self.music_service_name}, searching again.")
            return self._get_artist_track_ids(artist, my_top_artists, previous_entry=stale_entry)

    def _get_artist_track_ids(self, artist, my_top_artists=None, previous_entry=None):
        try:
            saved_artist = self.saved_artists[artist[0]]
            if self.genre_source is not None and len(self.genres):
                artist_genres = self.get_relevant_artist_genres(artist[0], saved_artist)
                if not self.check_genres(artist_genres):
                    raise GenreError(artist_genres)
            if self.music_service_name == "Tidal" and my_top_artists is not None:
                try:
                    if saved_artist['actual_name'] is None:
                        saved_artist['actual_name'] = self._resolve_actual_name(artist[0])
                        self.saved_artists.update({artist[0]: saved_artist})
                    if saved_artist['actual_name'] != '':
                        self._apply_correction_adjustment(artist, saved_artist['actual_name'], my_top_artists)
                except KeyError:
                    saved_artist['actual_name'] = self._resolve_actual_name(artist[0])
                    self.saved_artists.update({artist[0]: saved_artist})

            if self.popular:
                if not len(saved_artist['popular']):
                    try:
                        search_name = saved_artist['search_name']
                    except KeyError:
                        search_name = artist[0]
                    tracks = self.filter_tracks(search_name, self.service.get_artist_top_tracks(saved_artist["uri"]))
                    saved_artist['popular'] = [track.id for track in tracks]
                    self.saved_artists.update({artist[0]: saved_artist})
                return saved_artist['popular'][:min(artist[1], self.max_songs_per_artist)]
            else:
                if not len(saved_artist['full']):
                    try:
                        search_name = saved_artist['search_name']
                    except KeyError:
                        search_name = artist[0]
                    tracks = self.filter_tracks(search_name, self.service.get_artist_all_tracks(saved_artist["uri"]))
                    tracks = {track.name: track for track in tracks}
                    sorted_tracks = sorted(tracks.values(), key=lambda t: t.duration_ms)
                    saved_artist['full'] = [track.id for track in sorted_tracks]
                    self.saved_artists.update({artist[0]: saved_artist})
                if self.music_service_name == "Tidal" and my_top_artists is not None:
                    if artist_dict['actual_name'] is None:
                        artist_dict['actual_name'] = self._resolve_actual_name(artist[0])
                    if artist_dict['actual_name'] != '':
                        self._apply_correction_adjustment(artist, artist_dict['actual_name'], my_top_artists)
                self.saved_artists.update({artist[0]: artist_dict})
                return saved_artist['full'][:min(artist[1], self.max_songs_per_artist)]
        except KeyError:
            if self.genre_source == 'LastFM' and len(self.genres):
                # Genres already fetched ahead of time (artist_genres.json) rule an artist out
                # before any music-service search is spent on it.
                known_genres = self.artist_genres.get(artist[0])
                if known_genres and not self.check_genres(known_genres):
                    raise GenreError(known_genres)
            search_name_methods = [lambda x: x,
                                   #lambda x: x.replace(' and ', ' & ').replace(' och ', ' & '),
                                   #lambda x: x.lower(),
                                   #lambda x: x.upper(),
                                   #lambda x: ''.join(c for c in x if c.isalnum())
                                   ]
            old_search_names = []
            for search_name_method in search_name_methods:
                try:
                    search_name = search_name_method(artist[0])
                    if search_name in old_search_names:
                        continue
                    else:
                        old_search_names.append(search_name)
                    search_results = self.service.search_artist(search_name)
                    for result in search_results:
                        if self.clean_string(result.name) == self.clean_string(search_name):
                            artist_dict = {'full': [],
                                           'popular': [],
                                           'uri': result.id,
                                           'genres_spotify': list((previous_entry or {}).get('genres_spotify', [])),
                                           'genres_lastfm': list((previous_entry or {}).get('genres_lastfm', [])),
                                           'date': int(time.strftime('%j')),
                                           'search_name': search_name,
                                           'actual_name': None}
                            if self.genre_source == 'Spotify':
                                artist_dict['genres_spotify'] = result.genres
                            self.saved_artists.update({artist[0]: artist_dict})
                            if self.genre_source is not None and len(self.genres):
                                artist_genres = self.get_relevant_artist_genres(artist[0], artist_dict)
                                if not self.check_genres(artist_genres):
                                    raise GenreError(artist_genres)
                            try:
                                if self.popular:
                                    tracks = self.filter_tracks(search_name, self.service.get_artist_top_tracks(artist_dict['uri']))
                                    track_ids = [track.id for track in tracks]
                                    artist_dict['popular'] = track_ids
                                else:
                                    tracks = self.filter_tracks(search_name, self.service.get_artist_all_tracks(artist_dict['uri']))
                                    tracks = {track.name: track for track in tracks}
                                    sorted_tracks = sorted(tracks.values(), key=lambda t: t.duration_ms)
                                    track_ids = [track.id for track in sorted_tracks]
                                    artist_dict['full'] = track_ids
                            except ArtistUnavailableError:
                                # The search returned an id the service can't actually load.
                                # Don't cache it; try the next same-named candidate.
                                self.saved_artists.pop(artist[0], None)
                                continue
                            if not track_ids:
                                # The music service can have multiple distinct artist ids sharing
                                # the exact same display name (duplicate/unmerged catalog entries) -
                                # some of those duplicates have no usable tracks. Try the next
                                # same-named candidate instead of giving up on this artist.
                                continue
                            if self.music_service_name == "Tidal" and my_top_artists is not None:
                                if artist_dict['actual_name'] is None:
                                    artist_dict['actual_name'] = self._resolve_actual_name(artist[0])
                                if artist_dict['actual_name'] != '':
                                    self._apply_correction_adjustment(artist, artist_dict['actual_name'], my_top_artists)
                            self.saved_artists.update({artist[0]: artist_dict})
                            return track_ids[:min(artist[1], self.max_songs_per_artist)]
                except (IndexError, TypeError):
                    # Should this be search-error?
                    # Is this even reached?
                    print("### I am here ###")
                    raise ArtistNotFoundError(artist)
            else:
                raise ArtistNotFoundError(artist)

    def _checkpoint_if_needed(self, failure_count):
        """If general_settings.checkpoint_after_failures is set (nonzero) and
        failure_count has reached it, saves saved_artists.json/failed_artists.yaml/
        no_song_artists.json/artist_corrections.json right now instead of waiting
        for the run to finish - protects a long run against losing newly-discovered
        data if the process is killed uncleanly (the graceful Stop button/
        KeyboardInterrupt path already saves everything on its way out regardless).

        Args:
            failure_count (int): Failed artist searches (ArtistNotFoundError,
                NoSongsFoundError, SearchError - see get_track_ids) since the last
                checkpoint (or since the run started, if none yet).

        Returns:
            int: 0 if a checkpoint just happened, else failure_count unchanged.
        """
        if not self.checkpoint_after_failures or failure_count < self.checkpoint_after_failures:
            return failure_count
        self.update_bad_artists()
        self.save_local_artist_info()
        self.save_failed_artists()
        self.save_no_song_artists()
        self.save_artist_corrections()
        if self.verbose:
            print(f"## Checkpoint: saved local databases after {failure_count} failed artist searches ##")
        return 0

    def get_track_ids(self, top_artists, max_entries=500, no_of_old_results=0, my_top_artists=None):
        """Generates a list of track ids from input artist and needed number of plays.

        Args:
            top_artists ([ [str, int] ]): An (preferrably) ordered list of pairs of artist names and number of plays.
            max_entries (int, optional): Number of tracks to add to playlist. Defaults to 500.

        Returns:
            [str]: A list of track ids for the active music service. No longer than max_entries.
        """
        track_ids = [[], [], [], [], [], [], [], [], [], []]
        tracks_added = no_of_old_results
        return_track_ids = []
        consecutive_search_errors = 0
        failed_since_checkpoint = 0
        for artist in top_artists:
            try:
                if self.stop_event is not None and self.stop_event.is_set():
                    raise KeyboardInterrupt
                temp_tracks = self.get_artist_track_ids(artist, my_top_artists)
                if temp_tracks is None:
                    print("### I am here ###")
                    raise ArtistNotFoundError(artist)
                if len(temp_tracks):
                    consecutive_search_errors = 0
                    if self.verbose:
                        art_print_string = artist[0] + ":"
                        if len(artist[0]) < 32:
                            art_print_string = " " * (8 - (len(artist[0]) + 1) % 8) + art_print_string
                        while len(art_print_string) < 32:
                            art_print_string = " " * 8 + art_print_string
                        art_print_string += f" {len(temp_tracks)} of {artist[1]}"
                        if len(temp_tracks) < 10:
                            art_print_string += " "
                        if artist[1] < 10:
                            art_print_string += " "
                        art_print_string += f"\t({tracks_added + len(temp_tracks)}/{max_entries})"
                        print(art_print_string)
                    if len(temp_tracks) <= 10:
                        track_ids[len(temp_tracks) - 1].extend(temp_tracks)
                    else:
                        return_track_ids.extend(temp_tracks)
                    tracks_added += len(temp_tracks)
                    if tracks_added >= max_entries:
                        break
                else:
                    raise NoSongsFoundError(artist)
            except GenreError as e:
                consecutive_search_errors = 0
                self.add_skipped_genres(e.genres)
                continue
            except ArtistUnavailableError as e:
                # Backstop: get_artist_track_ids already replaces a dead saved id by
                # searching again, so this only fires if that couldn't happen. Just move
                # on to the next artist; nothing is blacklisted, so it's tried next run.
                consecutive_search_errors = 0
                print(f"{artist[0]}: {e.message} Skipping.")
                continue
            except GenreLookupError as e:
                # last.fm failed (as opposed to answering "no genres"), so nothing was
                # cached for this artist and it isn't pruned from opponent_scrobbles.json
                # or blacklisted - it's simply skipped now and looked up again next run.
                print(f"last.fm genre lookup failed for {e.artist}, skipping this run.")
                consecutive_search_errors += 1
                if consecutive_search_errors >= MAX_CONSECUTIVE_SEARCH_ERRORS:
                    print(f"{MAX_CONSECUTIVE_SEARCH_ERRORS} lookup errors in a row - "
                          "stopping early instead of hammering a struggling API.")
                    break
                continue
            except SearchError as e:
                print(f"Some error occurred when searching for {e.artist}")
                consecutive_search_errors += 1
                failed_since_checkpoint = self._checkpoint_if_needed(failed_since_checkpoint + 1)
                if consecutive_search_errors >= MAX_CONSECUTIVE_SEARCH_ERRORS:
                    print(f"{MAX_CONSECUTIVE_SEARCH_ERRORS} search errors in a row - "
                          "stopping early instead of hammering a struggling API.")
                    break
                continue
            except ArtistNotFoundError:
                consecutive_search_errors = 0
                if self.verbose:
                    print(f'Add {artist[0]} to failed artists')
                self.remove_list.append(artist[0])
                self.instance_fail_list.update({artist[0]: max(artist[1], self.instance_fail_list.get(artist[1], 0))})
                failed_since_checkpoint = self._checkpoint_if_needed(failed_since_checkpoint + 1)
                continue
            except NoSongsFoundError:
                consecutive_search_errors = 0
                if self.verbose:
                    print(f"Found no songs for {artist[0]}.")
                self.remove_list.append(artist[0])
                self.instance_no_songs.update({artist[0]: max(artist[1], self.instance_no_songs.get(artist[1], 0))})
                # The artist's saved_artists entry becomes its no_song_artists record - moved,
                # not copied, so the artist is in one store or the other.
                self.no_song_artists[artist[0]] = (self.saved_artists.pop(artist[0], None)
                                                   or blank_no_song_artist(artist[0]))
                self.no_song_artists[artist[0]]['plays_needed'] = self.instance_no_songs[artist[0]]
                failed_since_checkpoint = self._checkpoint_if_needed(failed_since_checkpoint + 1)
                continue
            except ArtistCorrectionError as e:
                # A last.fm lookup failure while resolving/correcting this artist's own
                # scrobbles (see get_artist_track_ids) - not a "no songs"/"not found" verdict
                # on the artist itself, so it deliberately doesn't touch failed_artists.yaml
                # or no_song_artists.json. Pruned from opponent_scrobbles.json via
                # remove_list so it isn't retried every reused run, but it's not
                # permanently blacklisted - a future opponent-scrobbles refresh will
                # reconsider it.
                consecutive_search_errors = 0
                if self.verbose:
                    print(f"last.fm correction lookup failed for {e.artist}, skipping this run.")
                self.remove_list.append(artist[0])
                continue
            except AlreadyCaughtUpError as e:
                # The last.fm correction revealed enough of this user's own plays under
                # the corrected name that no more are needed to overtake this artist
                # (see get_artist_track_ids) - same non-blacklisting treatment as
                # ArtistCorrectionError above: pruned from opponent_scrobbles.json for
                # this run via remove_list, but not written to failed_artists.yaml or
                # no_song_artists.json, since standings can shift again later.
                consecutive_search_errors = 0
                if self.verbose:
                    print(f"Already caught up on {e.artist}, skipping.")
                self.remove_list.append(artist[0])
                continue
            except KeyboardInterrupt:
                self.do_exit_stuff()
                raise KeyboardInterrupt
        ret = []
        for mini_list in track_ids:
            ret.extend(mini_list)
        return ret + return_track_ids

    def should_opp_scrobbles_be_reused(self):
        if self.stealing_settings['last_opponent_save'] == 0:
            return False
        elif self.stealing_settings['saved_opponent_goal'] > self.stealing_settings['crown_goal']:
            return False
        else:
            current_day = int(time.strftime('%j'))
            if self.stealing_settings['last_opponent_save'] > current_day:
                current_day += 366
            if current_day >= self.stealing_settings['last_opponent_save'] + self.stealing_settings['reuse']:
                return False
        return True

    def do_exit_stuff(self):
        self.make_logs()
        self.save_settings()
        return True

    # List stuff
    def update_bad_artists(self):
        # no_song_artists isn't merged from instance_no_songs here: its entries are artist
        # records, added directly in get_track_ids, while instance_no_songs (plays needed)
        # is only kept for log.yaml.
        self.failed_artists.update(self.instance_fail_list)
        return True

    def _move_cached_no_song_artists(self):
        """Upgrade step for no-song entries stored before they were artist records. Those
        arrive as blank records (no uri), so each one that has a saved_artists entry takes
        that entry over instead, keeping its service id and genres. Moved, not copied - an
        artist is in saved_artists or in no_song_artists, never both.

        Saved straight away, no_song_artists first so an interruption can leave a duplicate
        but never lose a record. A run that doesn't save no_song_artists itself (e.g.
        recheck_no_genre_artists) would otherwise drop these artists from saved_artists for good.
        """
        to_move = [name for name, record in self.no_song_artists.items()
                   if record.get('uri') is None and name in self.saved_artists]
        for name in to_move:
            plays_needed = self.no_song_artists[name].get('plays_needed')
            self.no_song_artists[name] = self.saved_artists.pop(name)
            self.no_song_artists[name]['plays_needed'] = plays_needed
        if to_move:
            self.save_no_song_artists()
            self.save_local_artist_info()

    def add_skipped_genres(self, genres):
        if len(genres):
            self.skipped_genres.update({genre: self.skipped_genres.get(genre, 0) + 1 for genre in genres})
        else:
            self.skipped_genres.update({'+ NO GENRE +': self.skipped_genres.get('+ NO GENRE +', 0) + 1})
        return True

    def save_local_artist_info(self):
        saved = save_artist_info(self.saved_artists, self.music_service_name)
        # Only after the regular file is safely written: artists whose tags now live in it
        # no longer need an entry in the separate genre file. One is kept if it holds real
        # tags that the saved entry (a '+ NO GENRE +' placeholder) doesn't have yet.
        no_genre = ['+ NO GENRE +']
        moved = [name for name, tags in self.artist_genres.items()
                 if self.saved_artists.get(name, {}).get('genres_lastfm')
                 and not (self.saved_artists[name]['genres_lastfm'] == no_genre and tags != no_genre)]
        if moved:
            for name in moved:
                del self.artist_genres[name]
            save_artist_genres(self.artist_genres)
        return saved

    # File stuff
    def save_failed_artists(self):
        return save_failed_artists_to_file(self.failed_artists, self.music_service_name)

    def save_no_song_artists(self):
        return save_no_song_artists_to_file(self.no_song_artists, self.music_service_name)

    def save_artist_corrections(self):
        return save_artist_corrections_to_file(self.artist_corrections)

    def make_logs(self):
        dumpfile = {'failed_artist': self.instance_fail_list,
                    'no_songs': self.instance_no_songs,
                    'skipped genres': self.skipped_genres}
        return write_yaml('log.yaml', dumpfile)

    def save_settings(self):
        dumpfile = {'general_settings': self.general_settings,
                    'farming_settings': self.farming_settings,
                    'stealing_settings': self.stealing_settings}
        return write_yaml('config.yaml', dumpfile)

    def add_to_error_log(self, error_string, printflag=False):
        try:
            append_string_to_txt('error_log.txt',
                                 f"{time.strftime('%Y %m %d  %H:%M:%S', time.localtime())}\n{error_string}")
        except OSError:
            pass  # a log-file problem must never abort a run
        if printflag:
            print(error_string)
        return True


if __name__ == "__main__":
    pg = Playlist_Generator(get_config())
    if pg.farming_settings['active']:
        try:
            pg.farm_crowns()
            print("Finished generating playlist for farming own crowns successfully.")
        except KeyboardInterrupt:
            print("User aborted generation of list for farming own crowns.")
    if pg.stealing_settings['active']:
        try:
            pg.steal_crowns()
            print("Finished generating playlist for stealing others crowns successfully.")
        except KeyboardInterrupt:
            print("User aborted generation of list for stealing others crowns.")
    if pg.verbose:
        print("Finished run.")
        print("You can close the window or wait for 30 seconds for it to close automatically.")
        # close = input("Finished. Press enter to exit.")  # Multifunction could do this AND a timer.
        try:
            time.sleep(30)
        except KeyboardInterrupt:
            pass
