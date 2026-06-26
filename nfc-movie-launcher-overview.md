# NFC Movie Launcher — System Overview & Design Requirements

## The Problem
Digital media is fleeting and hard to navigate, especially for kids. This project brings back the tactile, physical-media feel of grabbing a disc off a shelf — but the "disc" is an NFC card, and it triggers playback automatically.

---

## Hardware

| Component | Role |
|---|---|
| FriendlyElec CM3588 NAS (2x 2TB NVMe) | Runs everything — storage, media player, and launcher script, all on one box |
| TV | Connected via HDMI (middle output port) directly to the NAS |
| PN532 NFC reader (leads, wired to GPIO header) | Wired directly to the NAS's 40-pin header via I2C (Pin 3/SDA, Pin 5/SCL, plus power/ground), detects card taps |
| NTAG215 NFC cards (50-pack) | One per movie/show, decorated with the movie poster, laminated |

Everything runs **fully offline** — no internet or home network required for actual playback. Internet is only needed for acquiring media files in the first place (separate topic) or remote access (not part of this project).

---

## Software Stack

| Layer | Tool | Job |
|---|---|---|
| Storage / file sharing | OpenMediaVault (OMV) | Stores movie/show files; provides a network share so the CSV (below) can be edited from any computer in the house |
| Media playback | Kodi | Runs locally on the NAS, outputs to TV via HDMI, handles the actual video library, watched/resume tracking, and on-screen navigation |
| TV power/input control | HDMI-CEC (built into Kodi) | Wakes TV and switches input automatically when playback starts — confirmed working on your TV |
| NFC detection | Python + `adafruit-circuitpython-pn532` (I2C), via Adafruit-Blinka | Watches the PN532 (wired directly to the GPIO header via I2C — Pin 3/SDA, Pin 5/SCL), polls for a card, reads each card's unique ID. **Blinka is required** to bridge these CircuitPython-style libraries to the CM3588's non-Raspberry-Pi hardware — needs `BLINKA_FORCEBOARD`/`BLINKA_FORCECHIP` env vars set, since the board isn't auto-detected. |
| Card → media lookup | CSV file (`movies.csv`) on the OMV share | Human-editable list mapping card ID → title → file path; editable by anyone on the network via Excel/Notepad, no coding required |
| Launch command | Kodi JSON-RPC API (`Player.Open`, etc.) | The script sends Kodi a "play this" instruction over localhost (no real network needed) |
| Always-on operation | systemd service | Keeps the Python script running permanently in the background, restarts on crash/reboot |

---

## Data Flow (end to end)

1. Card tapped on reader → reader reports the card's unique ID.
2. Script reads `movies.csv`, looks up that ID.
3. Script determines media type (movie vs. episode) and decides where to start (see resume logic below).
4. Script sends Kodi a JSON-RPC `Player.Open` command with the file path and start position.
5. Kodi plays the file; CEC wakes the TV/switches input automatically.
6. Viewer can pick up their normal TV remote at any time to back out into Kodi's menu and navigate manually (season picker, etc.) — the NFC card is a shortcut into Kodi, never a replacement for it.

---

## Design Requirements (for the script)

**1. Card-to-media mapping**
- Single CSV (`card_id`, `title`, `media_type`, `target`) on a network share, editable by non-technical users (e.g. spouse) with no code changes.
  - `media_type` is either `movie` or `show` — tells the script which logic path to use.
  - `target` means different things depending on `media_type`: for a movie, it's the exact file path. For a show, it's the show's name as it appears in Kodi's library (used to look up "next unwatched episode" rather than a single file).
- Script should reload the CSV on every scan (not just once at startup) so new entries work immediately without restarting the service.

**2. Movies — single file, direct play**
- One card = one file. Straightforward lookup and play.

**3. TV shows — one card per show, not per episode**
- On scan, query Kodi's library for the next *unwatched* episode (by season/episode order) and play that.
- Fallback logic: if a season has no unwatched episodes left, roll over to the next season's first episode; if the entire series has been fully watched (no unwatched episodes left anywhere), reset and play Season 1, Episode 1 again from the start.

**4. Resume logic — different rules for movies vs. episodes**
- **Episodes:** resume from saved position whenever there's *any* meaningful progress. Treat ≥95% watched as "finished" (just missed the credits) and restart from 0 in that case only.
- **Movies:** more conservative default toward restarting.
  - ≥95% watched → restart from 0 (finished, missed credits).
  - ≤15% watched → restart from 0 (barely started, likely abandoned).
  - Between 15–95% → resume from saved position.
  - (Thresholds are tunable — adjust after seeing how it feels in practice.)

**5. Playback start command**
- Use Kodi's `Player.Open` with a `resume` parameter to start at the correct position in a single command, rather than playing then seeking.

**6. Manual override always available**
- Nothing in the script should lock out normal Kodi navigation. Remote control (via CEC) must always be able to back out of playback into Kodi's standard menus.

**7. Resilience**
- Script runs as a systemd service: auto-starts on boot, auto-restarts on crash.
- Should handle gracefully (not crash) if: a scanned card ID isn't in the CSV, Kodi isn't running/responding, or a file path in the CSV doesn't exist.

**8. Audible confirmation via buzzer, using real melodies (not just a flat beep)**
- The NAS's onboard buzzer is on a PWM-capable pin, confirmed able to change pitch — not just on/off.
- On a successful library match, play a short success MIDI tune. On any failure (unknown card, file/episode not found, unrecognized media_type), play a different short "fail" tune — giving clear, distinct audible feedback either way, not just silence on failure.
- Implementation: parse the MIDI file with `mido`, and for each note, set the buzzer's PWM frequency to match the note's pitch (driven via `pwmio`/Blinka) for that note's duration, silencing between notes.
- **Important limitation:** a single buzzer is monophonic — it can only sound one pitch at a time. Success/fail MIDI files should be simple single-line melodies (no chords/multiple simultaneous notes), or only the most recently triggered note will be audible.
- Playback runs in a background thread so the chime plays *while* the Kodi play command is being sent, rather than adding to scan-to-playback latency.

---

**9. Unknown cards auto-added to the CSV**
- If a scanned card ID isn't found in the CSV at all, the script appends a new row with just that card_id filled in — title/media_type/target left blank.
- This removes the need to manually copy IDs off the terminal during pairing: tap a new card once, then just go fill in the blank row's other columns in the shared CSV.
- Doesn't apply to cards that already exist in the CSV but reference a missing file/show — that's a different failure (handled by the fail tune only, not a new row), since the card mapping itself isn't actually missing in that case.

**10. Hybrid tap-or-dock behavior**
- A quick tap (card placed on the reader and removed almost immediately) just launches playback and leaves it running — no stop tracking, pure "magic wand" feel.
- If the card stays on the reader continuously past `DOCK_THRESHOLD_SECONDS` (a few seconds), it's considered "docked." From that point on, pulling the card stops playback immediately — the "card *is* the disc" feeling.
- This means you don't have to choose one mode for the whole system — both behaviors are available depending on whether the card is left resting or pulled away right after the tap.
- A nice side effect: a deliberate card-pull is a clear, unambiguous "I'm done" signal — much less ambiguous than the resume-threshold guesswork used for movies/episodes elsewhere, since the person physically chose to end it.

**11. Robustness fixes (from code review)**
- Movie lookups in Kodi filter by the **full file path**, not just the filename — avoids mismatches if two different movies happen to share a filename in different folders.
- The CSV is cached in memory and only re-read when its file modification time actually changes — avoids re-parsing it on every single poll cycle (still picks up edits immediately, just without redundant disk reads).
- Resume-seek commands use the actual active player ID (via `get_active_player_id()`) instead of assuming it's always `1`.
- After opening a file, the script polls Kodi until playback has actually started (up to 5 seconds) before seeking to a resume point, instead of a blind fixed delay — more reliable if the NAS is briefly busy.
- Card removal requires a short sustained absence (`MIN_ABSENCE_SECONDS`) before it counts as a real removal — filters out a single flaky/missed read falsely triggering a stop or a re-trigger.

---

## Not Yet Decided / Open for Later
- Exact resume thresholds (95% / 15%) — placeholders until tested in real use.
- `DOCK_THRESHOLD_SECONDS` — how long a card needs to sit before pulling it counts as a deliberate stop, rather than a quick tap. Worth testing by feel once the case/slot exists.
- Actually composing/finding two short, simple (monophonic) MIDI files for the success and fail tunes.
- Folder/file naming convention for the media library (to be settled once Kodi library setup begins).
