"""
Tkinter GUI for playlist_generator.py.

This is an additional, independent way to run farm_crowns()/steal_crowns() - it
shares config.yaml and every cache/credential file with the CLI, and does not
change how `python playlist_generator.py` behaves. Run this instead of the CLI
when you want a settings form, a live log, and a Stop button rather than editing
config.yaml by hand and watching a console window.

Run with: python gui.py
"""
import copy
import io
import re
import sys
import threading
import webbrowser
import tkinter as tk
from tkinter import ttk, messagebox

from playlist_generator import Playlist_Generator, _CREDENTIAL_PROMPT_HINTS, lastfm_artist_url
from _library.file_handler import (get_config, GENRE_SOURCES, get_skipped_genres, get_no_song_artists,
                                   save_no_song_artists,
                                   get_lastfm_credentials, save_lastfm_credentials,
                                   get_service_credentials, save_service_credentials)
from _library.music_services import get_music_service_class, MUSIC_SERVICES

# Matches the exact text tidalapi's login_oauth_simple() passes to its fn_print
# callback (see tidalapi.Session.login_oauth_simple) - lets the log-redirector
# below recognize a first-run Tidal login prompt and open it automatically,
# instead of the user having to find and copy the link out of the log by hand.
TIDAL_LOGIN_URL_RE = re.compile(r'Visit (https?://\S+) to log in')

LASTFM_CREDENTIAL_FIELDS = [
    ('LASTFM_API_KEY', 'API key', False),
    ('LASTFM_API_SECRET', 'API secret', False),
    ('LASTFM_USERNAME', 'Username', False),
    ('LASTFM_PASSWORD', 'Password', True),
]

# GENRE_SOURCES is [None, 'Spotify', 'LastFM'] - Combobox values must be strings, so
# None displays/round-trips as the literal string 'None'.
GENRE_SOURCE_DISPLAY = [str(source) for source in GENRE_SOURCES]


class TextRedirector(io.TextIOBase):
    """Redirects sys.stdout into a Tkinter Text widget line-by-line, thread-safely
    (widget mutation always happens via widget.after, so it runs on the main
    thread even though writes come from the worker thread running farm_crowns/
    steal_crowns). Every existing print() in Playlist_Generator just works as-is -
    nothing in playlist_generator.py needed to change for logging.

    Also recognizes tidalapi's own login-link message and opens it in the
    default browser automatically - see TIDAL_LOGIN_URL_RE.
    """

    def __init__(self, widget):
        self.widget = widget
        self._buffer = ""
        self._opened_urls = set()

    def write(self, s):
        self._buffer += s
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._emit(line)
        return len(s)

    def flush(self):
        pass

    def _emit(self, line):
        match = TIDAL_LOGIN_URL_RE.search(line)
        if match and match.group(1) not in self._opened_urls:
            self._opened_urls.add(match.group(1))
            webbrowser.open(match.group(1))
        self.widget.after(0, self._append, line)

    def _append(self, line):
        self.widget.configure(state="normal")
        self.widget.insert("end", line + "\n")
        self.widget.see("end")
        self.widget.configure(state="disabled")


class CredentialsDialog(tk.Toplevel):
    """Modal dialog collecting missing last.fm and/or music-service credentials -
    the GUI equivalent of the input() prompts in Playlist_Generator.__init__.

    Always saves to disk on submit, via the same save_lastfm_credentials/
    save_service_credentials functions the CLI uses (so files land in the exact
    same auth_lastfm.json/auth_<service>.json the CLI would create) - unlike the
    CLI's y/n prompt, there is no "don't save" option here, to keep this dialog
    simple. Sets self.result to the collected {key: value} dict on success, or
    leaves it None if cancelled.
    """

    def __init__(self, parent, need_lastfm, missing_service_keys, service_name):
        super().__init__(parent)
        self.title("Credentials needed")
        self.resizable(False, False)
        self.transient(parent)
        self.result = None
        self._entries = {}

        form = ttk.Frame(self, padding=12)
        form.pack()
        row = 0

        if need_lastfm:
            ttk.Label(form, text="last.fm", font=("", 10, "bold")).grid(
                row=row, column=0, columnspan=2, sticky="w")
            row += 1
            for key, label, is_password in LASTFM_CREDENTIAL_FIELDS:
                row = self._add_field(form, row, key, label, is_password)

        if missing_service_keys:
            ttk.Label(form, text=f"{service_name}", font=("", 10, "bold")).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=(10, 0))
            row += 1
            for key in missing_service_keys:
                label = _CREDENTIAL_PROMPT_HINTS.get(key, key)
                row = self._add_field(form, row, key, label, False)

        ttk.Label(form, text="Credentials are saved in plain text next to the script,\n"
                             "the same way the command-line version stores them.",
                 foreground="#a06000", justify="left").grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(10, 4))
        row += 1

        buttons = ttk.Frame(form)
        buttons.grid(row=row, column=0, columnspan=2, pady=(6, 0))
        ttk.Button(buttons, text="Save and continue", command=self._on_save).pack(side="left", padx=4)
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left", padx=4)

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.grab_set()
        self.wait_window(self)

    def _add_field(self, form, row, key, label, is_password):
        ttk.Label(form, text=label + ":").grid(row=row, column=0, sticky="w", pady=2)
        entry = ttk.Entry(form, width=32, show="*" if is_password else "")
        entry.grid(row=row, column=1, pady=2, padx=(6, 0))
        self._entries[key] = entry
        return row + 1

    def _on_save(self):
        values = {}
        for key, entry in self._entries.items():
            value = entry.get().strip()
            if not value:
                messagebox.showerror("Missing value", "Please fill in every field.", parent=self)
                return
            values[key] = value
        self.result = values
        self.destroy()


class CrownClaimerGUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Crown Claimer")
        self.geometry("700x700")
        self.minsize(620, 520)

        self.base_config = get_config()

        self._stop_event = None
        self._worker = None

        # Column 0 holds everything the window used to pack directly onto itself;
        # column 1 is the collapsible genres sidebar (see _build_genres_panel),
        # kept a sibling of main_frame - not nested under it - so it spans the
        # full window height instead of just sitting next to the output log.
        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=0)
        self.grid_columnconfigure(2, weight=0)  # collapsible no-song artists sidebar
        self.grid_rowconfigure(0, weight=1)

        self.main_frame = ttk.Frame(self)
        self.main_frame.grid(row=0, column=0, sticky="nsew")

        self._build_top_bar()
        self._build_settings_columns()
        self._build_run_buttons()
        self._build_log_panel()
        self._build_genres_panel()
        self._load_skipped_genres()
        self._build_no_song_panel()
        self._load_no_song_artists()

    # --- Layout -----------------------------------------------------------

    def _build_top_bar(self):
        general = self.base_config['general_settings']

        row1 = ttk.Frame(self.main_frame, padding=(10, 10, 10, 0))
        row1.pack(fill="x")

        ttk.Label(row1, text="Music service:").pack(side="left")
        self.service_var = tk.StringVar(value=general['music_service'])
        ttk.Combobox(row1, textvariable=self.service_var, values=list(MUSIC_SERVICES.keys()),
                    width=10, state="readonly").pack(side="left", padx=(4, 16))

        ttk.Label(row1, text="Genre source:").pack(side="left")
        self.genre_source_var = tk.StringVar(value=str(general['genre_source']))
        ttk.Combobox(row1, textvariable=self.genre_source_var, values=GENRE_SOURCE_DISPLAY,
                    width=10, state="readonly").pack(side="left", padx=(4, 8))

        self.recheck_btn = ttk.Button(row1, text="Recheck Genres",
                                      command=lambda: self._run('recheck'))
        self.recheck_btn.pack(side="left")

        row_fetch = ttk.Frame(self.main_frame, padding=(10, 6, 10, 0))
        row_fetch.pack(fill="x")

        self.fetch_own_btn = ttk.Button(row_fetch, text="Fetch Own Genres",
                                        command=lambda: self._run('fetch_own'))
        self.fetch_own_btn.pack(side="left")
        self.fetch_opponent_btn = ttk.Button(row_fetch, text="Fetch Opponent Genres",
                                             command=lambda: self._run('fetch_opponent'))
        self.fetch_opponent_btn.pack(side="left", padx=(4, 0))
        self.recheck_no_songs_btn = ttk.Button(row_fetch, text="Recheck No-Song Artists",
                                               command=lambda: self._run('recheck_no_songs'))
        self.recheck_no_songs_btn.pack(side="left", padx=(4, 0))

        row2 =ttk.Frame(self.main_frame, padding=(10, 6, 10, 0))
        row2.pack(fill="x")

        self.skip_playlist_write_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(row2, text="Database only (don't write the playlist)",
                        variable=self.skip_playlist_write_var).pack(side="left")

        row3 = ttk.Frame(self.main_frame, padding=(10, 6, 10, 0))
        row3.pack(fill="x")

        ttk.Label(row3, text="Music service sleep (s):").pack(side="left")
        self.service_sleep_entry = ttk.Entry(row3, width=5)
        self.service_sleep_entry.insert(0, str(general['sleep_time_music_service']))
        self.service_sleep_entry.pack(side="left", padx=(4, 16))

        ttk.Label(row3, text="last.fm sleep (s):").pack(side="left")
        self.lastfm_sleep_entry = ttk.Entry(row3, width=5)
        self.lastfm_sleep_entry.insert(0, str(general['sleep_time_Lastfm']))
        self.lastfm_sleep_entry.pack(side="left", padx=(4, 16))

        ttk.Label(row3, text="Own scrobbles cache (hours):").pack(side="left")
        self.own_scrobbles_cache_entry = ttk.Entry(row3, width=5)
        self.own_scrobbles_cache_entry.insert(0, str(general['own_scrobbles_cache_hours']))
        self.own_scrobbles_cache_entry.pack(side="left", padx=(4, 0))

        row4 = ttk.Frame(self.main_frame, padding=(10, 6, 10, 0))
        row4.pack(fill="x")

        ttk.Label(row4, text="Checkpoint after N failed searches (0 = off):").pack(side="left")
        self.checkpoint_entry = ttk.Entry(row4, width=5)
        self.checkpoint_entry.insert(0, str(general['checkpoint_after_failures']))
        self.checkpoint_entry.pack(side="left", padx=(4, 0))

    def _build_settings_columns(self):
        columns = ttk.Frame(self.main_frame, padding=(10, 0))
        columns.pack(fill="x")
        columns.columnconfigure(0, weight=1)
        columns.columnconfigure(1, weight=1)

        self.farm_widgets = self._build_settings_group(
            columns, "Farming", column=0, settings=self.base_config['farming_settings'],
            include_overtake=False,
            advanced_fields=[])
        self.steal_widgets = self._build_settings_group(
            columns, "Stealing", column=1, settings=self.base_config['stealing_settings'],
            include_overtake=True,
            advanced_fields=[('reuse', "Opponent reuse (days)"),
                             ('last_opponent_save', "Last opponent save (day)"),
                             ('saved_opponent_goal', "Saved opponent goal")])

    def _build_settings_group(self, parent, title, column, settings, include_overtake, advanced_fields):
        group = ttk.LabelFrame(parent, text=title, padding=10)
        group.grid(row=0, column=column, sticky="nsew", padx=6, pady=6)

        widgets = {}

        fields = [
            ('crown_goal', "Crown goal"),
            ('playlist_length', "Playlist length"),
            ('max_songs_per_artist', "Max songs/artist"),
        ]
        row = 0
        for field_key, label in fields:
            ttk.Label(group, text=label + ":").grid(row=row, column=0, sticky="w", pady=2)
            entry = ttk.Entry(group, width=10)
            entry.insert(0, str(settings[field_key]))
            entry.grid(row=row, column=1, sticky="w", pady=2)
            widgets[field_key] = entry
            row += 1

        ttk.Label(group, text="Genres:").grid(row=row, column=0, sticky="nw", pady=2)
        genres_text = tk.Text(group, width=22, height=4, wrap="word")
        genres_text.insert("1.0", ", ".join(settings['genres']))
        genres_text.grid(row=row, column=1, sticky="w", pady=2)
        widgets['genres'] = genres_text
        row += 1

        if include_overtake:
            widgets['overtake'] = tk.BooleanVar(value=bool(settings['overtake']))
            ttk.Checkbutton(group, text="Overtake (skip if I have 0 plays)",
                           variable=widgets['overtake']).grid(row=row, column=0, columnspan=2, sticky="w", pady=(6, 0))
            row += 1

        if advanced_fields:
            ttk.Separator(group, orient="horizontal").grid(
                row=row, column=0, columnspan=2, sticky="ew", pady=(8, 4))
            row += 1
            ttk.Label(group, text="Advanced (usually auto-managed):",
                     font=("", 8, "italic")).grid(row=row, column=0, columnspan=2, sticky="w")
            row += 1
            for field_key, label in advanced_fields:
                ttk.Label(group, text=label + ":").grid(row=row, column=0, sticky="w", pady=2)
                entry = ttk.Entry(group, width=10)
                entry.insert(0, str(settings[field_key]))
                entry.grid(row=row, column=1, sticky="w", pady=2)
                widgets[field_key] = entry
                row += 1

        return widgets

    def _build_run_buttons(self):
        bar = ttk.Frame(self.main_frame, padding=10)
        bar.pack(fill="x")
        self.run_farm_btn = ttk.Button(bar, text="Run Farming",
                                       command=lambda: self._run('farm'))
        self.run_farm_btn.pack(side="left", padx=4)
        self.run_steal_btn = ttk.Button(bar, text="Run Stealing",
                                        command=lambda: self._run('steal'))
        self.run_steal_btn.pack(side="left", padx=4)
        self.stop_btn =ttk.Button(bar, text="Stop", command=self._stop, state="disabled")
        self.stop_btn.pack(side="left", padx=4)
        self.toggle_log_btn = ttk.Button(bar, text="Hide Output", command=self._toggle_log)
        self.toggle_log_btn.pack(side="left", padx=4)
        self.toggle_genres_btn = ttk.Button(bar, text="Show Skipped Genres",
                                            command=self._toggle_genres_panel)
        self.toggle_genres_btn.pack(side="left", padx=4)
        self.toggle_no_song_btn = ttk.Button(bar, text="Show No-Song Artists",
                                             command=self._toggle_no_song_panel)
        self.toggle_no_song_btn.pack(side="left", padx=4)
        self.status_var = tk.StringVar(value="Idle")
        ttk.Label(bar, textvariable=self.status_var).pack(side="right")

    def _build_log_panel(self):
        self.log_frame = ttk.Frame(self.main_frame, padding=(10, 0, 10, 10))
        self.log_frame.pack(fill="both", expand=True)

        self.log_text = tk.Text(self.log_frame, wrap="word", height=12, state="disabled",
                                background="#111", foreground="#ddd", insertbackground="#ddd")
        scrollbar = ttk.Scrollbar(self.log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    def _toggle_log(self):
        if self.log_frame.winfo_ismapped():
            self.log_frame.pack_forget()
            self.toggle_log_btn.configure(text="Show Output")
        else:
            self.log_frame.pack(fill="both", expand=True)
            self.toggle_log_btn.configure(text="Hide Output")

    def _build_genres_panel(self):
        """Collapsible panel on the right of the whole window (a sibling of
        main_frame, not nested under it - see the grid setup in __init__) listing
        genres skipped by the most recent farm_crowns/steal_crowns run (see
        get_skipped_genres). Starts collapsed - toggled via _toggle_genres_panel.
        """
        self.genres_frame = ttk.Frame(self, padding=(0, 10, 10, 10))
        # Not gridded here - starts collapsed, see _toggle_genres_panel.

        ttk.Label(self.genres_frame, text="Genres skipped (last run):").pack(anchor="w")

        tree_row = ttk.Frame(self.genres_frame)
        tree_row.pack(fill="both", expand=True)
        self.genres_tree = ttk.Treeview(tree_row, columns=("genre", "count"), show="headings")
        self.genres_tree.heading("genre", text="Genre", command=lambda: self._sort_skipped_genres("genre"))
        self.genres_tree.heading("count", text="Skipped", command=lambda: self._sort_skipped_genres("count"))
        self.genres_tree.column("genre", width=150, anchor="w")
        self.genres_tree.column("count", width=60, anchor="e")
        scrollbar = ttk.Scrollbar(tree_row, command=self.genres_tree.yview)
        self.genres_tree.configure(yscrollcommand=scrollbar.set)
        self.genres_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="left", fill="y")

        self._skipped_genres = {}
        self._skipped_genres_sort = ("count", True)  # (column, descending)

    def _toggle_genres_panel(self):
        if self.genres_frame.winfo_ismapped():
            self.genres_frame.grid_forget()
            self.toggle_genres_btn.configure(text="Show Skipped Genres")
        else:
            self.genres_frame.grid(row=0, column=1, sticky="ns")
            self.toggle_genres_btn.configure(text="Hide Skipped Genres")

    def _load_skipped_genres(self):
        self._skipped_genres = get_skipped_genres()
        self._render_skipped_genres()

    def _render_skipped_genres(self):
        column, descending = self._skipped_genres_sort
        sort_key = (lambda item: item[1]) if column == "count" else (lambda item: item[0].lower())
        rows = sorted(self._skipped_genres.items(), key=sort_key, reverse=descending)
        self.genres_tree.delete(*self.genres_tree.get_children())
        for genre, count in rows:
            self.genres_tree.insert("", "end", values=(genre, count))

    def _sort_skipped_genres(self, column):
        current_column, descending = self._skipped_genres_sort
        descending = not descending if column == current_column else (column == "count")
        self._skipped_genres_sort = (column, descending)
        self._render_skipped_genres()

    def _build_no_song_panel(self):
        """Collapsible panel to the right of the genres one, listing the artists in
        no_song_artists.json for the selected music service with their last.fm page.
        Double-click a row to open that page. Starts collapsed - see _toggle_no_song_panel.
        """
        self.no_song_frame = ttk.Frame(self, padding=(0, 10, 10, 10))
        # Not gridded here - starts collapsed.

        ttk.Label(self.no_song_frame, text="Artists without songs (double-click opens last.fm):").pack(anchor="w")

        tree_row = ttk.Frame(self.no_song_frame)
        tree_row.pack(fill="both", expand=True)
        self.no_song_tree = ttk.Treeview(tree_row, columns=("artist", "plays", "link"), show="headings")
        self.no_song_tree.heading("artist", text="Artist", command=lambda: self._sort_no_song("artist"))
        self.no_song_tree.heading("plays", text="Plays needed", command=lambda: self._sort_no_song("plays"))
        self.no_song_tree.heading("link", text="last.fm")
        self.no_song_tree.column("artist", width=150, anchor="w")
        self.no_song_tree.column("plays", width=80, anchor="e")
        self.no_song_tree.column("link", width=260, anchor="w")
        scrollbar = ttk.Scrollbar(tree_row, command=self.no_song_tree.yview)
        self.no_song_tree.configure(yscrollcommand=scrollbar.set)
        self.no_song_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="left", fill="y")
        self.no_song_tree.bind("<Double-1>", self._open_no_song_link)
        self.no_song_tree.bind("<Delete>", lambda event: self._remove_selected_no_song())

        self.remove_no_song_btn = ttk.Button(self.no_song_frame, text="Remove Selected",
                                             command=self._remove_selected_no_song)
        self.remove_no_song_btn.pack(anchor="w", pady=(6, 0))

        self._no_song_artists = {}
        self._no_song_sort = ("artist", False)  # (column, descending)

    def _toggle_no_song_panel(self):
        if self.no_song_frame.winfo_ismapped():
            self.no_song_frame.grid_forget()
            self.toggle_no_song_btn.configure(text="Show No-Song Artists")
        else:
            self._load_no_song_artists()
            self.no_song_frame.grid(row=0, column=2, sticky="ns")
            self.toggle_no_song_btn.configure(text="Hide No-Song Artists")

    def _load_no_song_artists(self):
        self._no_song_artists = get_no_song_artists(self.service_var.get())
        self._render_no_song_artists()

    def _render_no_song_artists(self):
        column, descending = self._no_song_sort
        if column == "plays":
            # Artists without a known number sort last either way.
            known = sorted(((n, r['plays_needed']) for n, r in self._no_song_artists.items()
                            if r.get('plays_needed') is not None), key=lambda i: i[1], reverse=descending)
            rows = known + [(n, None) for n, r in sorted(self._no_song_artists.items(), key=lambda i: i[0].lower())
                            if r.get('plays_needed') is None]
        else:
            rows = [(n, self._no_song_artists[n].get('plays_needed')) for n in
                    sorted(self._no_song_artists, key=str.lower, reverse=descending)]
        self.no_song_tree.delete(*self.no_song_tree.get_children())
        for name, plays in rows:
            self.no_song_tree.insert("", "end",
                                     values=(name, "" if plays is None else plays, lastfm_artist_url(name)))

    def _sort_no_song(self, column):
        current_column, descending = self._no_song_sort
        descending = not descending if column == current_column else False
        self._no_song_sort = (column, descending)
        self._render_no_song_artists()

    def _remove_selected_no_song(self):
        """Deletes the selected artists' records from no_song_artists.json, so the next
        farm/steal run considers them again. Refused during a run, which would write the
        list back over this change.
        """
        if self._worker is not None and self._worker.is_alive():
            messagebox.showinfo("Run in progress", "Wait for the current run to finish first.", parent=self)
            return
        names = [self.no_song_tree.item(row, "values")[0] for row in self.no_song_tree.selection()]
        if not names:
            return
        if not messagebox.askyesno("Remove artists",
                                   f"Remove {len(names)} artist(s) from the no-song list?", parent=self):
            return
        service = self.service_var.get()
        no_song_artists = get_no_song_artists(service)
        for name in names:
            no_song_artists.pop(name, None)
        save_no_song_artists(no_song_artists, service)
        self._load_no_song_artists()

    def _open_no_song_link(self, event):
        row = self.no_song_tree.identify_row(event.y)
        if row:
            webbrowser.open(self.no_song_tree.item(row, "values")[2])

    # --- Settings <-> form -------------------------------------------------

    def _read_group(self, widgets, advanced_keys):
        """Returns (settings_overrides, error) - error is an error message string
        if any numeric field is invalid, in which case settings_overrides is None.
        """
        try:
            overrides = {
                'crown_goal': int(widgets['crown_goal'].get()),
                'playlist_length': int(widgets['playlist_length'].get()),
                'max_songs_per_artist': int(widgets['max_songs_per_artist'].get()),
            }
            for key in advanced_keys:
                overrides[key] = int(widgets[key].get())
        except ValueError:
            return None, "Every numeric field in this section (including the advanced ones) must be a whole number."
        genres_raw = widgets['genres'].get("1.0", "end").strip()
        overrides['genres'] = [g.strip() for g in genres_raw.split(",") if g.strip()]
        if 'overtake' in widgets:
            overrides['overtake'] = int(widgets['overtake'].get())
        return overrides, None

    def _gather_settings(self):
        """Returns a full settings dict (same shape as get_config()'s return value),
        i.e. every setting in config.yaml, all of them read fresh from the form.
        Returns None (after showing an error dialog) if the form contains invalid
        values.
        """
        settings = copy.deepcopy(self.base_config)
        settings['general_settings']['music_service'] = self.service_var.get()
        # Always verbose from the GUI - there's no console to lose output to here,
        # only the log panel, and it's hideable (see _toggle_log) if it's in the way.
        settings['general_settings']['verbose'] = 1
        genre_source = self.genre_source_var.get()
        settings['general_settings']['genre_source'] = None if genre_source == 'None' else genre_source

        try:
            settings['general_settings']['sleep_time_music_service'] = int(self.service_sleep_entry.get())
            settings['general_settings']['sleep_time_Lastfm'] = int(self.lastfm_sleep_entry.get())
            settings['general_settings']['own_scrobbles_cache_hours'] = int(self.own_scrobbles_cache_entry.get())
        except ValueError:
            messagebox.showerror("Invalid settings",
                                 "Both sleep timers and the own-scrobbles cache hours must be whole numbers.")
            return None

        try:
            settings['general_settings']['checkpoint_after_failures'] = int(self.checkpoint_entry.get())
        except ValueError:
            messagebox.showerror("Invalid settings",
                                 "Checkpoint threshold must be a whole number (0 to disable).")
            return None

        farm_overrides, error = self._read_group(self.farm_widgets, [])
        if error:
            messagebox.showerror("Invalid farming settings", error)
            return None
        settings['farming_settings'].update(farm_overrides)

        steal_overrides, error = self._read_group(
            self.steal_widgets, ['reuse', 'last_opponent_save', 'saved_opponent_goal'])
        if error:
            messagebox.showerror("Invalid stealing settings", error)
            return None
        settings['stealing_settings'].update(steal_overrides)

        return settings

    # --- Credentials --------------------------------------------------------

    def _ensure_credentials(self, music_service_name):
        """Returns True once last.fm + the given service's credentials exist on
        disk (prompting via CredentialsDialog and saving them if they don't yet),
        or False if the user cancelled the dialog.
        """
        need_lastfm = get_lastfm_credentials() is None
        missing_service_keys = []
        if get_service_credentials(music_service_name) is None:
            service_class = get_music_service_class(music_service_name)
            missing_service_keys = service_class.required_credential_keys()

        if not need_lastfm and not missing_service_keys:
            return True

        dialog = CredentialsDialog(self, need_lastfm, missing_service_keys, music_service_name)
        if dialog.result is None:
            return False

        if need_lastfm:
            lastfm_keys = [key for key, _, _ in LASTFM_CREDENTIAL_FIELDS]
            save_lastfm_credentials({key: dialog.result[key] for key in lastfm_keys})
        if missing_service_keys:
            save_service_credentials(music_service_name,
                                     {key: dialog.result[key] for key in missing_service_keys})
        return True

    # --- Running -------------------------------------------------------------

    def _run(self, mode):
        settings = self._gather_settings()
        if settings is None:
            return
        music_service_name = settings['general_settings']['music_service']
        if not self._ensure_credentials(music_service_name):
            return

        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

        self._stop_event = threading.Event()
        skip_playlist_write = self.skip_playlist_write_var.get()
        self._set_running(True)
        self._worker = threading.Thread(
            target=self._worker_main, args=(settings, mode, self._stop_event, skip_playlist_write),
            daemon=True)
        self._worker.start()

    def _worker_main(self, settings, mode, stop_event, skip_playlist_write):
        old_stdout = sys.stdout
        sys.stdout = TextRedirector(self.log_text)
        try:
            pg = Playlist_Generator(settings, stop_event=stop_event,
                                    skip_playlist_write=skip_playlist_write)
            if mode == 'farm':
                pg.farm_crowns()
            elif mode == 'recheck':
                pg.recheck_no_genre_artists()
            elif mode == 'recheck_no_songs':
                pg.recheck_no_song_artists()
            elif mode == 'fetch_own':
                pg.fetch_own_artist_genres()
            elif mode == 'fetch_opponent':
                pg.fetch_opponent_artist_genres()
            else:
                pg.steal_crowns()
            status = "Finished."
        except KeyboardInterrupt:
            status = "Stopped."
        except Exception as e:
            print(f"Run failed: {e!r}")
            status = "Failed - see log."
        finally:
            sys.stdout = old_stdout
            self.after(0, self._on_worker_done, status)

    def _on_worker_done(self, status):
        self.status_var.set(status)
        self._set_running(False)
        self._load_skipped_genres()
        self._load_no_song_artists()
        self._refresh_bookkeeping_fields()

    def _refresh_bookkeeping_fields(self):
        """Reloads config.yaml into self.base_config and refreshes the auto-managed
        'Advanced' entries (last_opponent_save/saved_opponent_goal) from it.

        farm_crowns/steal_crowns update and persist these during a run - and
        last_run, which has no widget and is passed through from self.base_config -
        but self.base_config and the form widgets are otherwise only populated once
        at __init__. Without this, a second run in the same GUI session would send
        the stale values via _gather_settings and write them straight back to
        config.yaml, silently reverting the first run's bookkeeping.
        User-editable fields are left untouched so in-progress edits aren't lost.
        """
        self.base_config = get_config()
        self._set_entry_value(self.steal_widgets['last_opponent_save'],
                              self.base_config['stealing_settings']['last_opponent_save'])
        self._set_entry_value(self.steal_widgets['saved_opponent_goal'],
                              self.base_config['stealing_settings']['saved_opponent_goal'])

    @staticmethod
    def _set_entry_value(entry, value):
        entry.delete(0, "end")
        entry.insert(0, str(value))

    def _stop(self):
        if self._stop_event is not None:
            self._stop_event.set()
        self.status_var.set("Stopping...")
        self.stop_btn.configure(state="disabled")

    def _set_running(self, running):
        self.run_farm_btn.configure(state="disabled" if running else "normal")
        self.run_steal_btn.configure(state="disabled" if running else "normal")
        for button in (self.recheck_btn, self.fetch_own_btn, self.fetch_opponent_btn,
                       self.recheck_no_songs_btn, self.remove_no_song_btn):
            button.configure(state="disabled" if running else "normal")
        self.stop_btn.configure(state="normal" if running else "disabled")
        if running:
            self.status_var.set("Running...")


if __name__ == "__main__":
    CrownClaimerGUI().mainloop()
