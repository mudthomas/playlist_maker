import os
import shutil
import yaml
import json

from _library.music_services import MUSIC_SERVICES, DEFAULT_MUSIC_SERVICE

# Valid values for general_settings.genre_source.
# None disables genre checking entirely, avoiding any related API calls.
GENRE_SOURCES = [None, 'Spotify', 'LastFM']


# YAML Getters
def read_yaml(filename):
    try:
        with open(filename, 'r') as file:
            ret = yaml.safe_load(file)
    except FileNotFoundError:
        ret = {}
    return ret or {}


def _read_service_nested_yaml(filename):
    """Reads a YAML file whose contents are namespaced by music service, e.g.
    {"Spotify": {...}, "Tidal": {...}}. A pre-multi-service file (a flat dict with
    no known service name among its top-level keys) is treated as legacy Spotify
    data and wrapped accordingly, so nothing is lost or misread on upgrade.
    """
    data = read_yaml(filename)
    if data and not any(key in MUSIC_SERVICES for key in data.keys()):
        return {DEFAULT_MUSIC_SERVICE: data}
    return data


def get_failed_artists(music_service=DEFAULT_MUSIC_SERVICE):
    return _read_service_nested_yaml('failed_artists.yaml').get(music_service, {})


def get_skipped_genres():
    """Returns the {genre: count} dict from the most recent farm_crowns/steal_crowns
    run - see Playlist_Generator.make_logs, which writes it to log.yaml under the
    'skipped genres' key every time do_exit_stuff runs. Unlike failed_artists.yaml/
    no_song_artists.json, log.yaml isn't nested by music_service.
    """
    return read_yaml('log.yaml').get('skipped genres', {})


def get_config():
    try:
        with open('config.yaml', 'r') as file:
            settings = yaml.safe_load(file)
            # Backfill settings introduced after this config.yaml was first generated,
            # so older config files on disk do not break on a missing key.
            general = settings['general_settings']
            general.setdefault('genre_source', None)
            general.setdefault('music_service', DEFAULT_MUSIC_SERVICE)
            general.setdefault('own_scrobbles_cache_hours', 8)
            # 0 = only save at the very end of a run (the original behavior); a
            # positive N re-saves saved_artists.json/failed_artists.yaml/
            # no_song_artists.json/artist_corrections.json every N failed artist
            # searches, so a long run loses less progress if killed uncleanly.
            general.setdefault('checkpoint_after_failures', 0)
            if 'sleep_time_Spotify' in general and 'sleep_time_music_service' not in general:
                general['sleep_time_music_service'] = general.pop('sleep_time_Spotify')
            general.setdefault('sleep_time_music_service', 2)
            # genres used to live under general_settings and applied to both farm and
            # steal. Migrate it into each section that doesn't already have its own.
            old_genres = general.pop('genres', None)
            settings['farming_settings'].setdefault('genres', old_genres if old_genres is not None else [])
            settings['stealing_settings'].setdefault('genres', old_genres if old_genres is not None else [])
            settings['farming_settings'].setdefault('max_songs_per_artist', 10)
            settings['stealing_settings'].setdefault('max_songs_per_artist', 10)
            verify_config(settings)
    except FileNotFoundError:
        settings = generate_settings()
        write_yaml('config.yaml', settings)
    return settings


def verify_config(settings):
    for setting_set in settings.keys():
        for setting in settings[setting_set].keys():
            if setting == 'genres':
                if isinstance(settings[setting_set]['genres'], list):
                    for genre in settings[setting_set]['genres']:
                        if not isinstance(genre, str):
                            raise ValueError(
                                f"Error in config.yaml, {setting_set}, {setting}. Value should be an a list of strings."
                            )
                else:
                    raise ValueError(
                        f"Error in config.yaml, {setting_set}, {setting}. Value should be an a list of strings."
                    )
            elif setting == 'genre_source':
                if settings[setting_set]['genre_source'] not in GENRE_SOURCES:
                    raise ValueError(
                        f"Error in config.yaml, {setting_set}, {setting}. Value should be one of {GENRE_SOURCES}."
                    )
            elif setting == 'music_service':
                if settings[setting_set]['music_service'] not in MUSIC_SERVICES:
                    raise ValueError(
                        f"Error in config.yaml, {setting_set}, {setting}. "
                        f"Value should be one of {list(MUSIC_SERVICES.keys())}."
                    )
            else:
                if not isinstance(settings[setting_set][setting], int):
                    raise ValueError(f"Error in config.yaml, {setting_set}, {setting}. Value should be an integer.")


# YAML Setters
def write_yaml(filename, dumpfile):
    return _atomic_write(filename, lambda file: yaml.dump(dumpfile, file))


def save_failed_artists(failed_artists, music_service=DEFAULT_MUSIC_SERVICE):
    all_failed = _read_service_nested_yaml('failed_artists.yaml')
    all_failed[music_service] = failed_artists
    return write_yaml('failed_artists.yaml', all_failed)


def generate_settings():
    settings = {'general_settings': {'verbose': 1,
                                     'sleep_time_music_service': 2,
                                     'sleep_time_Lastfm': 2,
                                     'genre_source': None,
                                     'music_service': DEFAULT_MUSIC_SERVICE,
                                     'own_scrobbles_cache_hours': 8,
                                     'checkpoint_after_failures': 0,
                                     'popular': 1},
                'farming_settings': {'active': 1,
                                     'crown_goal': 30,
                                     'genres': [],
                                     'last_run': 0,
                                     'max_songs_per_artist': 10,
                                     'playlist_length': 100},
                'stealing_settings': {'active': 1,
                                      'crown_goal': 30,
                                      'genres': [],
                                      'last_opponent_save': 0,
                                      'last_run': 0,
                                      'max_songs_per_artist': 10,
                                      'overtake': 0,
                                      'playlist_length': 100,
                                      'reuse': 7,
                                      'saved_opponent_goal': 30}}
    return settings


# JSON
def _read_json_or_none(filename):
    try:
        with open(filename, 'r', encoding='UTF-8') as file:
            return json.load(file)
    except FileNotFoundError:
        return None


def _read_service_nested_json(filename):
    """Same idea as _read_service_nested_yaml, but for the JSON artist stores (saved_artists
    and no_song_artists). While there's no JSON file yet, a .yaml file of the same name is
    read instead, as both were stored before they moved to JSON.
    """
    data = _read_json_or_none(filename)
    if data is None:
        try:
            with open(filename.replace('.json', '.yaml'), 'r') as file:
                data = yaml.safe_load(file)
        except FileNotFoundError:
            data = None
    data = data or {}
    if data and not any(key in MUSIC_SERVICES for key in data.keys()):
        return {DEFAULT_MUSIC_SERVICE: data}
    return data


# The artist cache grows into several files once it gets big: saved_artists.json,
# then saved_artists_2.json, saved_artists_3.json, ... Each file has the same
# per-service layout, and an artist stays in whichever file it was first saved
# to. New artists go into the newest file until it passes SAVED_ARTISTS_MAX_BYTES,
# then a new file is started. Existing files are never split or rebalanced, so one
# that is already over the limit simply stops receiving new artists.
SAVED_ARTISTS_MAX_BYTES = 5_000_000


def _saved_artists_filenames():
    filenames = ['saved_artists.json']
    while os.path.exists(f'saved_artists_{len(filenames) + 1}.json'):
        filenames.append(f'saved_artists_{len(filenames) + 1}.json')
    return filenames


def get_saved_artists(music_service=DEFAULT_MUSIC_SERVICE):
    saved = {}
    for filename in _saved_artists_filenames():
        saved.update(_read_service_nested_json(filename).get(music_service, {}))
    return _migrate_saved_artists(saved)


def _migrate_saved_artists(saved_art):
    """Migrates entries saved before genres were split by source.

    Older cache entries store a single 'genres' list (Spotify-sourced). This moves
    that data to 'genres_spotify' and adds an empty 'genres_lastfm', so both sources
    can be cached independently going forward.
    """
    for artist_info in saved_art.values():
        if 'genres' in artist_info:
            artist_info.setdefault('genres_spotify', artist_info.pop('genres'))
        artist_info.setdefault('genres_spotify', [])
        artist_info.setdefault('genres_lastfm', [])
    return saved_art


def save_artist_info(artist_info, music_service=DEFAULT_MUSIC_SERVICE):
    filenames = _saved_artists_filenames()
    shards = [_read_service_nested_json(filename) for filename in filenames]
    original_shards = [json.dumps(shard) for shard in shards]

    location = {name: i for i, shard in enumerate(shards) for name in shard.get(music_service, {})}
    kept = [{} for _ in shards]
    new_names = []
    for name, info in artist_info.items():
        if name in location:
            kept[location[name]][name] = info
        else:
            new_names.append(name)
    for shard, artists in zip(shards, kept):
        if artists:
            shard[music_service] = artists
        else:
            shard.pop(music_service, None)

    sizes = [len(text) for text in original_shards]
    for name in new_names:
        entry_size = len(json.dumps({name: artist_info[name]}))
        if sizes[-1] + entry_size > SAVED_ARTISTS_MAX_BYTES and sizes[-1] > 2:
            shards.append({})
            sizes.append(2)
            filenames.append(f'saved_artists_{len(filenames) + 1}.json')
            original_shards.append(None)
        shards[-1].setdefault(music_service, {})[name] = artist_info[name]
        sizes[-1] += entry_size

    # Only files whose content actually changed are rewritten.
    for filename, shard, original in zip(filenames, shards, original_shards):
        if json.dumps(shard) != original:
            write_json(filename, shard)
    return True


# Artists without matching songs
# no_song_artists.json mirrors saved_artists.json: one dict per music service of
# artist name -> artist record, each record having the same keys as a saved_artists
# entry, so an artist's record can simply move between the two. saved_artists holds the
# artists that have songs on the music service, this holds the ones found to have none;
# farm_crowns/steal_crowns skip every artist listed here (see
# Playlist_Generator._get_skip_artists). Unlike saved_artists it is never split into
# several files - the list stays small. An old no_song_artists.yaml is still read (see
# _read_service_nested_json) until the first save writes the JSON file.
def get_no_song_artists(music_service=DEFAULT_MUSIC_SERVICE):
    return _migrate_no_song_artists(_read_service_nested_json('no_song_artists.json').get(music_service, {}))


def blank_no_song_artist(artist_name, plays_needed=None):
    """A no-song record carrying no music-service data, with the same keys as a
    saved_artists entry plus plays_needed (the plays needed when the artist was found to
    have no songs). It is what a legacy entry becomes (see _migrate_no_song_artists) and
    the stand-in for an artist that has no saved_artists entry to move over. uri is None
    because the service id isn't known.
    """
    return {'full': [], 'popular': [], 'uri': None, 'genres_spotify': [], 'genres_lastfm': [],
            'date': None, 'search_name': artist_name, 'actual_name': None,
            'plays_needed': plays_needed}


def _migrate_no_song_artists(no_song_art):
    """Migrates entries saved before no-song artists were stored as artist records.

    Older entries are just a number (the plays needed when the artist was found to have
    no songs) and say nothing about the artist itself. Each becomes a blank record keeping
    that number as plays_needed - see Playlist_Generator._move_cached_no_song_artists for
    how its saved_artists entry, if it has one, is moved over. Records then get the same
    genre-key migration as saved_artists entries.
    """
    for name, entry in no_song_art.items():
        if isinstance(entry, dict):
            entry.setdefault('plays_needed', None)
        else:
            no_song_art[name] = blank_no_song_artist(name, entry)
    return _migrate_saved_artists(no_song_art)


def save_no_song_artists(no_song_artists, music_service=DEFAULT_MUSIC_SERVICE):
    all_no_song = _read_service_nested_json('no_song_artists.json')
    all_no_song[music_service] = no_song_artists
    return write_json('no_song_artists.json', all_no_song)


def write_json(filename, dumpfile):
    return _atomic_write(filename, lambda file: json.dump(dumpfile, file))


def _atomic_write(filename, dump):
    """Calls dump(file) on a temp file and swaps it over filename, so a crash or
    kill mid-write can never leave a truncated (unparseable) file behind - the old
    file stays intact.
    """
    temp_filename = filename + '.tmp'
    try:
        with open(temp_filename, 'w') as file:
            dump(file)
        os.replace(temp_filename, filename)
    except BaseException:
        try:
            os.remove(temp_filename)
        except OSError:
            pass
        raise
    return True


# Own-scrobbles cache
# A snapshot of the logged-in last.fm user's full top-artists dict, shared by
# Playlist_Generator.get_own_full_dict (steal_crowns) and get_own_scrobbles
# (farm_crowns) so a full last.fm crawl isn't repeated needlessly - see
# general_settings.own_scrobbles_cache_hours for the freshness window. Not
# nested by music_service: this is pure last.fm data, independent of which
# music_service is active.
def get_own_scrobbles_cache():
    """Returns the cached {'timestamp': <unix seconds>, 'data': {artist: scrobbles}}
    snapshot, or None if there isn't one yet.
    """
    return _read_json_or_none('own_scrobbles_cache.json')


def save_own_scrobbles_cache(timestamp, data):
    _backup_before_overwrite('own_scrobbles_cache.json')
    return write_json('own_scrobbles_cache.json', {'timestamp': timestamp, 'data': data})


def get_own_scrobbles_fallback():
    """Newest readable own-scrobbles snapshot (the cache file, else its backup),
    regardless of age - for when a fresh fetch from last.fm fails. None if neither exists.
    """
    return _read_with_backup_fallback('own_scrobbles_cache.json')


# Opponent scrobbles
# The merged {artist: scrobbles} list of every opponent in opponent_list.txt,
# reused between runs for general_settings's stealing 'reuse' days.
def get_opponent_scrobbles_cache():
    """Returns the saved opponent list, or None if it's missing or unreadable."""
    return _read_json_or_none_if_unreadable('opponent_scrobbles.json')


def save_opponent_scrobbles(data):
    return write_json('opponent_scrobbles.json', data)


def backup_opponent_scrobbles(data):
    """Stores a freshly fetched opponent list as opponent_scrobbles.json.bkup, exactly
    as fetched. Call it before any artists are culled from the list, so the backup
    keeps everything last.fm returned; later culling/pruning never touches it.
    """
    return write_json('opponent_scrobbles.json.bkup', data)


def get_opponent_scrobbles_fallback():
    """Newest readable opponent list (the file, else its backup), regardless of
    age - for when a fresh fetch from last.fm fails. None if neither exists.
    """
    return _read_with_backup_fallback('opponent_scrobbles.json')


# Scrobble-list backups (<file>.bkup, already covered by .gitignore's *.bkup)
# Own scrobbles: before a fresh fetch replaces the cache, the previous cache is kept.
# Opponents: the fresh fetch itself is kept, unculled (see backup_opponent_scrobbles).
def _read_json_or_none_if_unreadable(filename):
    try:
        return _read_json_or_none(filename)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _backup_before_overwrite(filename):
    # Only back up a file that actually parses, so a corrupted file never replaces a good backup.
    if _read_json_or_none_if_unreadable(filename) is not None:
        shutil.copy2(filename, filename + '.bkup')


def _read_with_backup_fallback(filename):
    for candidate in (filename, filename + '.bkup'):
        data = _read_json_or_none_if_unreadable(candidate)
        if data:
            return data
    return None


# Artist name corrections
# Caches last.fm's own artist-alias resolution (e.g. a romanized name -> the
# native-script name last.fm actually aggregates a user's scrobbles under - see
# Playlist_Generator.get_lastfm_artist_correction), so the same artist is never
# looked up twice. Pure last.fm data, independent of which music_service is
# active. Unlike the own-scrobbles cache, a correction doesn't go stale, so this
# has no timestamp/expiry.
def get_artist_corrections():
    return _read_json_or_none('artist_corrections.json') or {}


def save_artist_corrections(corrections):
    return write_json('artist_corrections.json', corrections)


# Artist genres
# last.fm tags per artist name, filled in ahead of time by Playlist_Generator's
# fetch_own_artist_genres/fetch_opponent_artist_genres and consulted by
# get_relevant_artist_genres before it calls last.fm. Kept apart from saved_artists
# because it needs no music-service entry (uri, tracks) to exist for the artist.
# Pure last.fm data; '+ NO GENRE +' marks an artist last.fm has no tags for.
def get_artist_genres():
    return _read_json_or_none_if_unreadable('artist_genres.json') or {}


def save_artist_genres(genres):
    return write_json('artist_genres.json', genres)


# Credentials
# last.fm credentials are shared regardless of which music_service is active.
# Each music service gets its own auth_<service>.json, holding whatever keys its
# MusicService subclass declares via required_credential_keys() (see
# _library/music_services/base.py) - so adding a new service never touches
# another service's stored credentials.
def get_lastfm_credentials():
    return _read_json_or_none('auth_lastfm.json')


def save_lastfm_credentials(credentials):
    return write_json('auth_lastfm.json', credentials)


def _service_credentials_filename(music_service):
    return f"auth_{music_service.lower()}.json"


def get_service_credentials(music_service):
    return _read_json_or_none(_service_credentials_filename(music_service))


def save_service_credentials(music_service, credentials):
    return write_json(_service_credentials_filename(music_service), credentials)


def migrate_legacy_auth_json():
    """One-time migration: splits a pre-multi-service auth.json (a single flat file
    holding last.fm and Spotify credentials together) into auth_lastfm.json and
    auth_spotify.json, so existing users don't need to re-enter anything after
    upgrading. The old auth.json is left on disk afterward, just unused.
    """
    legacy = _read_json_or_none('auth.json')
    if legacy is None:
        return
    if get_lastfm_credentials() is None:
        lastfm_keys = ['LASTFM_API_KEY', 'LASTFM_API_SECRET', 'LASTFM_USERNAME', 'LASTFM_PASSWORD']
        if all(key in legacy for key in lastfm_keys):
            save_lastfm_credentials({key: legacy[key] for key in lastfm_keys})
    if get_service_credentials('Spotify') is None:
        spotify_key_map = {
            'CLIENT_ID': 'SPOTIFY_CLIENT_ID',
            'CLIENT_SECRET': 'SPOTIFY_CLIENT_SECRET',
            'FARMING_PLAYLIST_ID': 'FARMING_PLAYLIST_ID',
            'STEALING_PLAYLIST_ID': 'STEALING_PLAYLIST_ID',
        }
        if all(old_key in legacy for old_key in spotify_key_map.values()):
            save_service_credentials(
                'Spotify', {new_key: legacy[old_key] for new_key, old_key in spotify_key_map.items()}
            )


# TXT Getters
def get_blacklist():
    return _get_list_from_txt('blacklist_artists.txt')


def get_graylist():
    return _get_list_from_txt('graylist_artists.txt')


def get_opponent_list():
    return _get_list_from_txt('opponent_list.txt')


def _get_list_from_txt(filename):
    ret_list = []
    try:
        with open(filename, 'r') as f:
            while True:
                line = f.readline()
                if not line:
                    break
                ret_list.append(line.strip())
    except FileNotFoundError:
        # self.add_to_error_log(f"{filename} not found. Generating new, empty file.", True)
        with open(filename, 'x') as f:
            pass
    return ret_list


# TXT Setters
def append_string_to_txt(filename, dump_string):
    with open(filename, 'a', encoding='utf-8', errors='replace') as f:
        print(dump_string, file=f)
    return True
