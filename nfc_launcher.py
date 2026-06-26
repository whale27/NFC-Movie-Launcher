"""
NFC Movie Launcher
-------------------
Watches an NFC reader for card taps, looks up the card in movies.csv,
and tells Kodi to play the right movie or next-unwatched episode.

Places marked ************ are decisions/info you still need to fill in.

SETUP NOTE — Adafruit-Blinka required:
The `board`, `busio`, and `pwmio` imports below come from Adafruit's
CircuitPython libraries, which are built for boards like the Raspberry Pi.
The CM3588 isn't one of Blinka's auto-detected boards, so before running
this script you'll need:

    pip install adafruit-blinka --break-system-packages

...and then tell Blinka to treat the board generically, by setting these
environment variables before running the script (e.g. in the systemd
service file's [Service] section, or exported in your shell for testing):

    BLINKA_FORCEBOARD=GENERIC_LINUX_PC
    BLINKA_FORCECHIP=RK3588

(Exact values may need adjusting once you're testing — this tells Blinka
"don't try to auto-detect, just expose the Linux I2C/GPIO devices directly.")
"""

import csv
import os
import time
import threading
import requests
import busio
import board
from adafruit_pn532.i2c import PN532_I2C
import mido
import pwmio

# ----------------------------------------------------------------------
# CONFIG — fill these in
# ----------------------------------------------------------------------

CSV_PATH = "************"          # e.g. "/srv/shared/movies.csv"
KODI_URL = "http://localhost:8080/jsonrpc"

# Thresholds (fraction watched, 0.0–1.0) — tune after real-world testing
EPISODE_FINISHED_THRESHOLD = 0.95   # ************ (treat as "done", restart at 0)
MOVIE_FINISHED_THRESHOLD = 0.95     # ************ (treat as "done", restart at 0)
MOVIE_ABANDON_THRESHOLD = 0.15      # ************ (treat as "barely started", restart at 0)

# Buzzer / MIDI feedback — one short, simple (monophonic) melody per outcome
ENABLE_BUZZER_FEEDBACK = True
BUZZER_PIN = "************"          # e.g. board.D12 — whichever GPIO the buzzer's PWM line is wired to
SUCCESS_MIDI_FILE = "************"   # played when a card matches and is about to play
FAIL_MIDI_FILE = "************"      # played when a card doesn't match (and gets added to the CSV)
DOCKED_MIDI_FILE = "************"    # played the moment a card crosses the dock threshold
STOP_MIDI_FILE = "************"      # played when a docked card is pulled and playback stops
BUZZER_DUTY_CYCLE = 32768            # ~50% duty (range 0-65535) — volume/loudness of the tone, tweak to taste

# Hybrid tap/dock behavior:
# - A quick tap (card removed before this many seconds) just launches playback and leaves it running.
# - If the card stays on the reader past this threshold, removal will stop playback (the "disc" feeling).
DOCK_THRESHOLD_SECONDS = "************"   # e.g. 3 — tune by feel once you're testing with real cards
MIN_ABSENCE_SECONDS = 0.25                 # how long the reader must see "nothing" before a removal counts as real (filters out flaky single misreads)

# Double-tap gesture (show cards only): tap, remove, tap again within this window -> random episode
# instead of "next unwatched". Deliberately a different timing pattern than the dock hold, so the two
# gestures can't be confused with each other.
DOUBLE_TAP_WINDOW_SECONDS = 1.5


# ----------------------------------------------------------------------
# CSV LOOKUP
# ----------------------------------------------------------------------

_csv_cache = None
_csv_cache_mtime = None


def load_card_lookup():
    """Reload the CSV only if it's changed since last time (checked via file
    modification time) — avoids re-reading/parsing it on every single poll."""
    global _csv_cache, _csv_cache_mtime

    try:
        current_mtime = os.path.getmtime(CSV_PATH)
    except OSError as e:
        print("Could not check CSV file (non-fatal):", e)
        return _csv_cache or {}

    if _csv_cache is not None and current_mtime == _csv_cache_mtime:
        return _csv_cache  # unchanged since last load

    lookup = {}
    with open(CSV_PATH, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            lookup[row["card_id"].strip()] = {
                "title": row["title"].strip(),
                "media_type": row["media_type"].strip().lower(),  # "movie" or "show"
                "target": row["target"].strip(),
            }

    _csv_cache = lookup
    _csv_cache_mtime = current_mtime
    return lookup


def add_unknown_card_to_csv(card_id):
    """
    Called when a scanned card isn't in the CSV at all.
    Appends a new row with just the card_id filled in, leaving
    title/media_type/target blank for you (or your wife) to fill in later —
    saves having to copy the ID off the terminal by hand.
    NOTE: if the CSV is open/locked in Excel or similar at the exact moment
    of a scan, this append could fail — keep an eye on the printed error
    if cards don't seem to be showing up as expected.
    """
    global _csv_cache, _csv_cache_mtime
    try:
        with open(CSV_PATH, "a", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([card_id, "", "", ""])
        # Force the next load to actually re-read the file, rather than relying
        # on the filesystem's mtime resolution to reflect our own just-made write.
        _csv_cache = None
        _csv_cache_mtime = None
        print("New card detected — added blank row to CSV for:", card_id)
    except Exception as e:
        print("Could not auto-add new card to CSV (non-fatal):", e)


# ----------------------------------------------------------------------
# KODI JSON-RPC HELPERS
# ----------------------------------------------------------------------

def kodi_call(method, params=None):
    payload = {
        "jsonrpc": "2.0",
        "method": method,
        "params": params or {},
        "id": 1,
    }
    response = requests.post(KODI_URL, json=payload, timeout=5)
    response.raise_for_status()
    return response.json().get("result")


def get_active_player_id():
    """Returns the id of whatever's currently playing in Kodi, or None if nothing is."""
    try:
        players = kodi_call("Player.GetActivePlayers") or []
        if players:
            return players[0]["playerid"]
    except Exception as e:
        print("Could not check active player (non-fatal):", e)
    return None


def stop_active_player():
    """Stops whatever's currently playing — used when a docked card is pulled."""
    player_id = get_active_player_id()
    if player_id is None:
        return
    try:
        kodi_call("Player.Stop", {"playerid": player_id})
        print("Playback stopped — card removed after dock threshold.")
    except Exception as e:
        print("Could not stop player (non-fatal):", e)


def get_movie_resume_info(filepath):
    """Look up resume position + total runtime for a movie file already in Kodi's library.
    Filters by the FULL file path (not just the filename) — avoids accidentally
    matching the wrong file if two movies share a filename in different folders."""
    result = kodi_call("VideoLibrary.GetMovies", {
        "filter": {"field": "file", "operator": "is", "value": filepath},
        "properties": ["resume", "runtime", "file"],
    })
    movies = result.get("movies", [])
    if not movies:
        return None
    return movies[0]


def get_next_unwatched_episode(show_title):
    """
    Find the next unwatched episode for a show, in season/episode order.
    Falls back to Season 1 Episode 1 if everything has been watched.
    """
    shows = kodi_call("VideoLibrary.GetTVShows", {
        "filter": {"field": "title", "operator": "is", "value": show_title},
        "properties": ["title"],
    }).get("tvshows", [])

    if not shows:
        return None
    show_id = shows[0]["tvshowid"]

    episodes = kodi_call("VideoLibrary.GetEpisodes", {
        "tvshowid": show_id,
        "properties": ["season", "episode", "playcount", "resume", "runtime", "file"],
        "sort": {"method": "episode", "order": "ascending"},
    }).get("episodes", [])

    # Sort properly by season then episode (Kodi's "episode" sort can be flat-numbered)
    episodes.sort(key=lambda e: (e["season"], e["episode"]))

    unwatched = [e for e in episodes if e.get("playcount", 0) == 0]

    if unwatched:
        return unwatched[0]

    # Fallback: everything watched -> reset to S1E1
    if episodes:
        first_episodes = [e for e in episodes if e["season"] == episodes[0]["season"]]
        s1e1_candidates = [e for e in episodes if e["season"] == min(e["season"] for e in episodes)]
        s1e1_candidates.sort(key=lambda e: e["episode"])
        return s1e1_candidates[0]

    return None


def get_random_episode(show_title):
    """Pick a genuinely random episode from the show (any season, watched or not) —
    used for the double-tap 'surprise me' gesture."""
    import random

    shows = kodi_call("VideoLibrary.GetTVShows", {
        "filter": {"field": "title", "operator": "is", "value": show_title},
        "properties": ["title"],
    }).get("tvshows", [])

    if not shows:
        return None
    show_id = shows[0]["tvshowid"]

    episodes = kodi_call("VideoLibrary.GetEpisodes", {
        "tvshowid": show_id,
        "properties": ["season", "episode", "resume", "runtime", "file"],
    }).get("episodes", [])

    if not episodes:
        return None

    return random.choice(episodes)


def decide_start_position(resume_seconds, total_seconds, finished_threshold, abandon_threshold=None):
    """Shared logic for deciding where playback should start."""
    if not total_seconds:
        return 0

    percent_watched = resume_seconds / total_seconds

    if percent_watched >= finished_threshold:
        return 0  # basically finished, just missed the credits

    if abandon_threshold is not None and percent_watched <= abandon_threshold:
        return 0  # barely started, treat as abandoned

    return resume_seconds


def wait_until_playing(max_wait_seconds=5, poll_interval=0.2):
    """Poll Kodi until something is actually playing, rather than guessing with a fixed delay.
    Gives up after max_wait_seconds and returns None if nothing started."""
    waited = 0.0
    while waited < max_wait_seconds:
        player_id = get_active_player_id()
        if player_id is not None:
            return player_id
        time.sleep(poll_interval)
        waited += poll_interval
    return None


def play_file(filepath, resume_seconds=0):
    kodi_call("Player.Open", {
        "item": {"file": filepath},
    })
    if resume_seconds:
        player_id = wait_until_playing()
        if player_id is not None:
            kodi_call("Player.Seek", {
                "playerid": player_id,
                "value": {"seconds": int(resume_seconds)},
            })
        else:
            print("Playback didn't start in time — skipping resume seek for:", filepath)


# ----------------------------------------------------------------------
# MIDI PLAYBACK OVER THE BUZZER (PWM frequency = pitch)
# ----------------------------------------------------------------------

def midi_note_to_freq(note):
    """Convert a MIDI note number to its frequency in Hz (A4 = note 69 = 440Hz)."""
    return 440.0 * (2 ** ((note - 69) / 12))


def _play_midi_blocking(filepath):
    """
    Plays a MIDI file's melody over the buzzer.
    NOTE: a single buzzer is monophonic — only one note sounds at a time.
    Keep these MIDI files simple, single-track melodies (no chords),
    or only the most recent note_on will be heard if several overlap.
    """
    try:
        midi_file = mido.MidiFile(filepath)
    except Exception as e:
        print("Could not load MIDI file:", filepath, e)
        return

    buzzer = pwmio.PWMOut(BUZZER_PIN, frequency=440, duty_cycle=0, variable_frequency=True)
    try:
        for msg in midi_file.play():  # mido's play() handles real-time timing/tempo for us
            if msg.type == "note_on" and msg.velocity > 0:
                buzzer.frequency = int(midi_note_to_freq(msg.note))
                buzzer.duty_cycle = BUZZER_DUTY_CYCLE
            elif msg.type == "note_off" or (msg.type == "note_on" and msg.velocity == 0):
                buzzer.duty_cycle = 0  # silence between notes
    except Exception as e:
        print("MIDI playback error (non-fatal):", e)
    finally:
        buzzer.duty_cycle = 0
        buzzer.deinit()


def play_midi(filepath):
    """Fire-and-forget: play the MIDI file in the background so it doesn't
    delay sending the Kodi play command (keeps scan-to-playback latency low)."""
    if not ENABLE_BUZZER_FEEDBACK:
        return
    threading.Thread(target=_play_midi_blocking, args=(filepath,), daemon=True).start()


# ----------------------------------------------------------------------
# MAIN SCAN HANDLER
# ----------------------------------------------------------------------

def handle_scan(card_id, random_mode=False):
    lookup = load_card_lookup()
    entry = lookup.get(card_id)

    if not entry:
        print("Unknown card:", card_id)
        add_unknown_card_to_csv(card_id)
        play_midi(FAIL_MIDI_FILE)
        return

    media_type = entry["media_type"]
    target = entry["target"]

    if media_type == "movie":
        movie_info = get_movie_resume_info(target)
        if not movie_info:
            print("Movie not found in Kodi library:", target)
            play_midi(FAIL_MIDI_FILE)
            return
        resume = movie_info.get("resume", {})
        start_at = decide_start_position(
            resume.get("position", 0),
            movie_info.get("runtime", 0),
            MOVIE_FINISHED_THRESHOLD,
            MOVIE_ABANDON_THRESHOLD,
        )
        play_midi(SUCCESS_MIDI_FILE)
        play_file(target, start_at)

    elif media_type == "show":
        if random_mode:
            episode = get_random_episode(target)
            if episode:
                print("Double-tap detected — playing a random episode.")
        else:
            episode = get_next_unwatched_episode(target)

        if not episode:
            print("Show not found or has no episodes:", target)
            play_midi(FAIL_MIDI_FILE)
            return
        resume = episode.get("resume", {})
        start_at = decide_start_position(
            resume.get("position", 0),
            episode.get("runtime", 0),
            EPISODE_FINISHED_THRESHOLD,
        )
        play_midi(SUCCESS_MIDI_FILE)
        play_file(episode["file"], start_at)

    else:
        print("Unrecognized media_type in CSV for card:", card_id, "->", media_type)
        play_midi(FAIL_MIDI_FILE)


# ----------------------------------------------------------------------
# NFC SCAN LOOP (I2C — PN532 wired directly to the GPIO header)
# ----------------------------------------------------------------------

def format_card_id(uid_bytes):
    """Format raw UID bytes as a colon-separated hex string, e.g. '04:A2:B1:9C'."""
    return ":".join(f"{b:02X}" for b in uid_bytes)


def main():
    i2c = busio.I2C(board.SCL, board.SDA)
    pn532 = PN532_I2C(i2c, debug=False)
    pn532.SAM_configuration()

    print("NFC Movie Launcher running (I2C). Waiting for card taps...")

    last_card_id = None        # used to debounce — don't re-trigger while the same card just sits on the reader
    card_present_since = None  # timestamp of when the current card first appeared
    docked = False              # becomes True once the card has stayed past DOCK_THRESHOLD_SECONDS
    absent_since = None         # timestamp of when the reader first stopped seeing a card — requires a
                                 # sustained absence (MIN_ABSENCE_SECONDS) before counting as a real removal,
                                 # so one flaky/missed read doesn't cause a false "card pulled" trigger
    last_removed_card_id = None # which card was most recently confirmed removed (for double-tap detection)
    last_removed_time = None    # when that removal happened

    while True:
        uid = pn532.read_passive_target(timeout=0.5)
        now = time.time()

        if uid is None:
            if last_card_id is not None:
                if absent_since is None:
                    absent_since = now
                elif (now - absent_since) >= MIN_ABSENCE_SECONDS:
                    # Confirmed removal — card's really gone, not just a missed read.
                    if docked:
                        stop_active_player()
                        play_midi(STOP_MIDI_FILE)
                    last_removed_card_id = last_card_id
                    last_removed_time = now
                    last_card_id = None
                    card_present_since = None
                    docked = False
                    absent_since = None
            # else: nothing was present anyway, nothing to do
        else:
            absent_since = None  # card is visible again — cancel any pending "removed" countdown
            card_id = format_card_id(uid)
            if card_id != last_card_id:
                # Brand new tap. Check if it's a double-tap (same card, removed and re-tapped quickly)
                # — that means "give me something random" instead of "next unwatched".
                is_double_tap = (
                    card_id == last_removed_card_id
                    and last_removed_time is not None
                    and (now - last_removed_time) <= DOUBLE_TAP_WINDOW_SECONDS
                )
                print("Card scanned:", card_id, "(double-tap — random)" if is_double_tap else "")
                handle_scan(card_id, random_mode=is_double_tap)
                last_card_id = card_id
                card_present_since = now
                docked = False
                last_removed_card_id = None  # consumed — a third quick tap won't also count as random
            elif not docked and (now - card_present_since) >= DOCK_THRESHOLD_SECONDS:
                # Same card has now stayed long enough — arm it so removal will stop playback.
                docked = True
                print("Card has stayed docked — removing it now will stop playback.")
                play_midi(DOCKED_MIDI_FILE)
            # else: same card, still under the dock threshold — nothing to do yet.

        time.sleep(0.1)


if __name__ == "__main__":
    main()
