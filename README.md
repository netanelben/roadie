# roadie

Spotify mobile screenshots → track list → spotDL downloads + key/BPM analysis →
harmonically ordered set → song list / shopping page → purchased WAVs → rekordbox playlist.

```
input/screenshots/*.png ──extract──▶ output/tracks.csv   (edit me)
                        ──download─▶ output/downloads/*.m4a + key/BPM in tracks.csv
                        ──order────▶ output/setlist.md / setlist.csv
                        ──buylist──▶ output/buylist.html
input/purchased/*.wav   ──import───▶ output/set/NN - Artist - Title (Mix) [Key BPM].wav
                        ──export───▶ output/rekordbox.xml
```

## Setup

```bash
brew install ffmpeg tesseract
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # optional
```

Then use `.venv/bin/python roadie.py …` (or activate the venv with `source .venv/bin/activate`).

## Usage

Drop screenshots into `input/screenshots/` (subfolders like `set001/` are fine). Both kinds of
Spotify screen work: list views (playlist, album, Liked Songs; overlapping scroll shots are fine)
and the Now Playing screen (one track per screenshot). Scrolling titles that are cut off on the
Now Playing screen are flagged as low-confidence so you can complete them in `tracks.csv`. Then:

```bash
python roadie.py run                          # extract → download → order → buylist
python roadie.py run --start "Bicep - Glue" --bpm-min 118 --bpm-max 132
```

Or stage by stage:

```bash
python roadie.py extract                      # OCR → output/tracks.csv, prints low-confidence rows
python roadie.py extract --engine claude      # Claude vision instead of tesseract (asks first; paid)
python roadie.py download -j 3                # spotDL + key/BPM analysis, resumable
python roadie.py download --retry-failed
python roadie.py order --start "Fisher - Losing It"
python roadie.py buylist
# …buy the WAVs, put them in input/purchased/…
python roadie.py import
python roadie.py export --name "Friday warm-up"
```

Every stage reads the CSV written by the previous one, so you can fix things by hand and
re-run from any point:

- **`output/tracks.csv`** — fix OCR typos, delete junk rows, add tracks. Type a `key`
  (`Am`, `C#m`, `8A` all work) and/or `bpm` yourself and they're kept as `manual`
  (analysis won't overwrite them). Set `download_status` to `skipped` to skip a download.
  If spotDL picks the wrong song or version, paste the track's Spotify link into
  `spotify_url`, clear `download_status`, delete the file in `output/downloads/` and re-run
  `download`: it then fetches exactly that track. Rows marked `check match` in `notes` are
  the ones where spotDL's pick doesn't look like what was in the screenshot.
  Re-running `extract` merges new screenshots in without touching existing rows
  (`--fresh` rebuilds).
- **`output/setlist.csv`** — produced by `order`; `import` follows its order.

## What each stage does

**1 · extract** — tesseract (inverted, upscaled screenshots; word boxes grouped into lines; a
title line paired with the smaller artist line under it) or Claude vision (`claude-opus-5-5`,
structured JSON output). Status bar, headers, Shuffle, durations, the `E` badge, download icons,
ads and the now-playing/tab bar are dropped. Titles are split into `title`, `mix`
(`Extended Mix`, `X Remix`, `Radio Edit`…) and `featuring`; common OCR slips are fixed
(`Remlx`, `Orlginal Mlx`, `ft.`…); rows are deduped across screenshots with rapidfuzz ≥ 90
(including `…`-truncated titles). Claude results are cached per image in `output/.cache/`, so a screenshot is only sent once.

**2 · download** — runs `spotdl download "Artist - Title Mix"` per track with
`--format m4a --bitrate disable`, which keeps the original YouTube Music AAC stream with no
re-encode: ~128 kbps normally, 256 kbps if you add a YouTube Music Premium cookie file
(`DJ_SPOTDL_COOKIE_FILE`). That's the ceiling for spotDL, since it sources from YouTube.
Converting to WAV wouldn't add quality. After each download it:
reads what spotDL actually matched (flags `check match` if it looks wrong), pulls the cover
art, and analyses key + BPM locally (librosa: harmonic-only constant-Q chroma vs.
Krumhansl–Kessler profiles; tempo median folded into 85–175 BPM; essentia's EDM profile is
used instead if installed). Failed downloads are marked `failed` and show up as **buy**.

**3 · order** — keys are shown in musical notation but compared on the Camelot wheel.
Transition costs: same key / ±1 / relative major-minor = ✅, +2 / +7 energy boost = ⚠️, anything
else = ❌; BPM jumps over 6 % (half/double-time aware) add cost and turn ✅ into ⚠️. The order
comes from a greedy search with a 3-step lookahead (every track tried as the opener unless you
pass `--start`), then an or-opt pass that moves single tracks to cheaper slots.

**4 · buylist** — `output/buylist.html`: set order, cover, key/Camelot, BPM, download status,
the transition into each track, and Beatport / Traxsource / Bandcamp search buttons. The
"bought" tick boxes are saved in the browser (localStorage). There's a filter for tracks that
failed to download.

**5 · import** — scans `input/purchased/` (WAV/AIFF/FLAC; MP3/M4A are accepted but flagged),
matches files to the set by tags, then filename (fuzzy, handles Beatport `1234567_Title_Mix.wav`
names). For each file it checks:

- codec, sample rate (≥ 44.1 kHz) and bit depth (16/24)
- spectrum cutoff: a hard wall below ~16.5 kHz in a "lossless" file means it was probably made
  from an MP3 (a hard wall below 20.5 kHz is reported as "possibly")
- it re-analyses key + BPM and flags disagreements with the set

Files are copied (originals untouched) to `output/set/NN - Artist - Title (Mix) [Key BPM].wav`
and tagged (ID3-in-WAV: title, artist, key, BPM, Camelot comment). Tracks you haven't bought fall
back to the spotDL file, flagged lossy, so the set has no gaps (`--no-fallback` turns this off).

**6 · export** — `output/rekordbox.xml` with every track's `Location`, `Tonality` (musical key),
`AverageBpm`, plus a playlist in set order named by `--name`. Import steps get printed:
rekordbox → Preferences → Advanced → Database → rekordbox xml → choose the file, then drag
the playlist from the "rekordbox xml" tree into Playlists.

## Credentials & paid APIs

Nothing needs an account by default. Optional settings (see `.env.example`):

| setting | what for | cost |
|---|---|---|
| `ANTHROPIC_API_KEY` | Claude vision OCR | paid per image. The tool asks before sending; results are cached |
| `DJ_SPOTDL_COOKIE_FILE` | 256 kbps downloads (YouTube Music Premium) | your Premium sub |
| `SPOTIFY_CLIENT_ID/SECRET` | your own Spotify app if spotDL's shared keys get rate-limited | free |

## Web app (phone upload) & Railway

`roadie/web.py` is a small password-protected web app around the same pipeline: upload
screenshots from your phone, watch progress, open the song list, fix `tracks.csv` and re-run,
download everything as a zip.

```bash
ROADIE_DEV=1 .venv/bin/python -m uvicorn roadie.web:app --port 8000   # local, no password
```

Each set gets its own folder under `ROADIE_DATA` (default `./data`): `sets/<id>/input/screenshots/`
and `sets/<id>/output/`. Jobs run one at a time as `roadie.py` sub-processes, so the web app and
the command line behave identically. rekordbox needs the audio on your computer, so finish a set
locally: download the zip, unzip it into this folder, then run `import` and `export`.

| setting | what for |
|---|---|
| `ROADIE_PASSWORD` | **required** — admin login. Without it (and without Spotify sign-in) every page returns 503, unless `ROADIE_DEV=1` |
| `ROADIE_DATA` | where sets are stored (`/data` in Docker) |
| `ROADIE_MAX_UPLOAD_MB` | per-screenshot limit, default 25 |
| everything in `.env.example` | same as the command line (spotDL, Spotify app, Claude vision) |

### Spotify sign-in (invitation only)

People you invite can sign in with Spotify, import playlists they own or collaborate on, and refresh
them later without losing edits. Synced sets are never downloaded with spotDL: they get a buy list,
and key/BPM come from bought files they upload (deleted after analysis). Each person sees only their
own sets; "Disconnect Spotify" deletes theirs. Screenshot sets stay with the admin password.

1. Create an app at developer.spotify.com (development mode: 5 users, the owner needs Premium).
   Redirect URI: `https://<your domain>/spotify/callback`
   (locally `http://127.0.0.1:<port>/spotify/callback`, not `localhost`).
2. Add each person in the app's User Management.
3. Set the variables:

| setting | what for |
|---|---|
| `ROADIE_SPOTIFY_CLIENT_ID` | the app's Client ID (PKCE: no client secret is used) |
| `ROADIE_SPOTIFY_ALLOW` | invited Spotify IDs, comma-separated; someone not listed is shown theirs |
| `ROADIE_PUBLIC_URL` | site origin; on Railway it defaults to the Railway domain |
| `ROADIE_SPOTIFY_DEMO=1` | previews: made-up Spotify accounts behind `ROADIE_PASSWORD`; ignored once a Client ID is set |

**Docker:** `docker build -t roadie . && docker run -p 8000:8000 -e ROADIE_PASSWORD=… -v roadie-data:/data roadie`

**Railway:** the service is described in `.railway/railway.py` (Railway's infrastructure-as-code:
Dockerfile build, `/health` check, one replica, a 5 GB volume mounted at `/data`). Variables are
*unmanaged*, so `ROADIE_PASSWORD` and API keys are set in the Railway dashboard and applying the
file never touches them.

```bash
.venv/bin/pip install -r .railway/requirements.txt   # Railway's Python IaC SDK
railway up --detach                                   # deploy the code in this folder
PATH=.venv/bin:$PATH railway config plan              # preview infrastructure changes
PATH=.venv/bin:$PATH railway config apply             # apply them
```

`.railwayignore` keeps local data, screenshots and downloads out of uploads. Keep it at **one
replica**: jobs run inside the app process and the volume attaches to one instance. YouTube
sometimes blocks downloads from cloud IPs; untick "Download" on upload and run `download`
locally if that happens.

## Tests

```bash
.venv/bin/python -m pytest -q
```

Covers key parsing, Camelot transitions, BPM half/double logic, the ordering search, OCR row
pairing + noise filtering, title/mix/feat parsing, dedupe, file matching and the rekordbox XML.

## Notes

- spotDL files are lossy and sourced from YouTube. Use them for prep and auditioning, and buy
  the lossless file for anything you'll play out. `import` will flag every fallback.
- Detected keys/BPMs are estimates. Halftime/doubletime errors are common for DnB and
  trap; fix them in `tracks.csv` and re-run `order`.
