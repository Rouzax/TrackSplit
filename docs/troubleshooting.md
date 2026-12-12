# Troubleshooting

**First step for any issue:** run `tracksplit --check`. It tests whether `ffmpeg`, `ffprobe`, and `mkvextract` are reachable and prints their versions or an install hint. Most setup problems show up here.

If the check passes but something still goes wrong, check the log file for the run. TrackSplit writes a log file automatically for every invocation, and it contains the exact FFmpeg commands TrackSplit ran and all subprocess output, which usually points straight at the cause. The log path is shown in the summary panel at the end of each run and under `tracksplit --check`.

---

## TrackSplit says ffmpeg or ffprobe is missing

**What you see:** `tracksplit --check` prints a red `✗` next to `ffmpeg` or `ffprobe`, with an install hint.

**What is happening:** TrackSplit cannot find one or both tools on your `PATH`. Both are required and come together in a single FFmpeg install.

**Fix:**

- **Linux (Debian/Ubuntu):** `sudo apt install ffmpeg`
- **Linux (Fedora):** `sudo dnf install ffmpeg`
- **macOS:** `brew install ffmpeg`
- **Windows:** `choco install ffmpeg` or `scoop install ffmpeg`. If you installed manually, make sure the `bin/` folder is added to your `PATH`.

After installing, run `tracksplit --check` again to confirm the green `✓` appears for both tools.

If FFmpeg is installed but in a non-standard location, see [Configuration](configuration.md) to point TrackSplit at the exact path.

---

## TrackSplit says mkvextract is missing

**What you see:** `tracksplit --check` prints a yellow `!` next to `mkvextract`.

**What is happening:** MKVToolNix is not installed. This is optional. TrackSplit will still run and still generate cover art, but it uses a fallback method (reading from the video stream) rather than extracting MKV attachment covers directly.

**Fix:** Install MKVToolNix from your package manager (`mkvtoolnix`) if you want the best cover extraction for MKV files. Otherwise you can ignore this warning.

---

## The video was skipped with no output

**What you see:** A `skip` line in the terminal but no album folder appeared.

**Two common causes:**

1. **The album already exists and nothing changed.** TrackSplit detected that it already processed this file and the output is up to date. This is normal behaviour on repeat runs. To force a rebuild, add `--force` to your command.

2. **The file has no chapters and no readable duration.** TrackSplit splits audio at chapter boundaries. If a file has no chapters and FFprobe cannot determine its duration, there is nothing to work with and the file is skipped with a warning.

   - If you expected chapters but there are none, the source may have had them stripped. Tools like MKVToolNix can add chapter markers, or [CrateDigger](https://github.com/Rouzax/CrateDigger) can embed them automatically.
   - If you want a single-track album from a file with no chapters, make sure the file has a readable duration. TrackSplit will then produce one track covering the whole file.

**To see exactly which reason triggered**, re-run with `--verbose`.

---

## A run failed partway through

**What you see:** An error message mid-run, possibly with a traceback.

**FFmpeg returned an error:**

The underlying FFmpeg command failed. Common causes: corrupt input file, an unusual codec, or the disk filling up mid-write.

Fix: open the log file for the run. It contains the exact FFmpeg command and its error output, which usually identifies the cause immediately. The log path is shown in the summary panel at the end of the run and under `tracksplit --check`.

**A tool is no longer found:**

A tool was found during `--check` but is now missing or was moved. Re-run `tracksplit --check` to see which tool is affected, then reinstall or update your [config file](configuration.md).

**`same album as <file>`:**

Two files in the input folder would produce the same album, usually two recordings of the same set with the same tags. TrackSplit keeps the album of the first file it reached and fails the other, so the two are never mixed into one set of tracks. Remove or move one of the two source files and re-run.

If your music server shows an album with untitled tracks numbered 0 and no cover, it may have been written by an older TrackSplit version. Those versions could split both files into the same folder at once, leaving tracks that cannot be read. Delete that album folder and re-run TrackSplit after removing the extra source.

**`No space left on device` or similar disk error:**

Free up space on your output volume and re-run. TrackSplit will skip albums that completed cleanly and only redo the ones that did not finish.

---

## Output appeared in the wrong place

**What you see:** An album folder appeared somewhere unexpected, not where you intended.

**What is happening:** If you did not pass `--output`, TrackSplit writes into your current working directory, whatever that is when you run the command.

**Fix:** Always pass `--output` explicitly:

```bash
tracksplit ~/videos/set.mkv --output ~/music/library/
```

The full output path for an album is: `<output>/<Artist>/<Festival Year (Stage)>/` for CrateDigger-tagged festival sets, `<output>/<Artist>/<Venue Year>/` (or `<Location Year>/` when only a location tag is present) for CrateDigger-tagged venue recordings without a festival tag, or `<output>/<Artist>/<filename-stem>/` for plain chaptered videos.

---

## TrackSplit refuses, saying output is inside a library

**What you see:** TrackSplit exits immediately with an error like:

```
--output points inside an existing TrackSplit library.
  '<path you gave>' is an artist folder; the library root is '<correct root>'.
Pass the library root instead:
  tracksplit "<input>" --output "<correct root>"
TrackSplit creates the <artist>/<album> folders for you.
```

(For an album folder it says "is an album folder" instead.)

**What is happening:** You passed `--output` pointing at a folder TrackSplit has already filled as an artist or album folder, rather than the library root that contains it. If TrackSplit proceeded it would create a doubled path such as `.../Audio/AFROJACK/AFROJACK/<album>` instead of `.../Audio/AFROJACK/<album>`.

This check runs even under `--dry-run`. No files are written.

**Fix:** Re-run using the library root that the error message reports:

```bash
tracksplit video.mkv --output ~/music/library/
```

TrackSplit creates the `Artist/Album/` folder structure itself. You do not need to pre-create or navigate into those folders.

**Limit to be aware of:** The check only triggers for folders TrackSplit has already created and populated. A brand-new, empty folder that merely happens to share a name with an artist is not detected.

---

## Files are rebuilt every run even though nothing changed

**What you see:** TrackSplit processes the same files repeatedly instead of skipping them.

**What is happening:** TrackSplit uses a `.tracksplit_manifest.json` file in each album folder to detect whether a rebuild is needed. If that file is missing, unreadable, or was written by an older version with a different format, TrackSplit rebuilds the album.

Note: mtime-only changes (files restored from backup, files reorganized on disk but not re-encoded) no longer cause this. The manifest keys off the source recording's identity and audio-stream properties, not the file's modification time or path. Moving or renaming a source file without changing its audio does not trigger a rebuild.

**Fix:**

- Check that the album folder contains a `.tracksplit_manifest.json` file after a run. If it does not appear, TrackSplit may be writing to a different output directory than you expect.
- If the manifest exists but rebuilds keep happening, re-run with `--verbose` to see what changed.
- If you changed `--format` or `--output` since the last run, a rebuild is expected and correct.

---

## After reorganizing my CrateDigger library, TrackSplit re-split everything

**What you see:** After moving source MKV files to a different folder (for example, you restructured your CrateDigger library's folder layout), TrackSplit treated every album as changed and re-split them all.

**What is happening (old behavior):** Before schema 4, TrackSplit used the source file path as the primary key to recognize an album. Moving a file looked identical to replacing it, so a full re-split followed.

**What happens now:** The manifest records the CrateDigger 1001Tracklists ID (`CRATEDIGGER_1001TL_ID`) embedded in each MKV as the stable album identity. For sources without that tag, a best-effort fingerprint of the audio and chapter boundaries is used. On rerun, TrackSplit matches by identity first, then checks what actually changed:

- Source file moved or renamed (same recording, different path): the stored path is updated in the manifest. Nothing else happens. No re-split, no retag.
- Metadata changed (artist spelling, festival name, etc.): tags are rewritten in the existing files and the album folder is moved if the folder name changed. Still no re-split.
- Audio changed, a track start time moved, or the final track's end time moved by more than a second: full re-split.

If you are still seeing unexpected re-splits after upgrading, check that your source files carry the `CRATEDIGGER_1001TL_ID` tag (requires a recent CrateDigger enrich pass). Without that tag, identity falls back to the audio fingerprint, which is less reliable across codec changes.

---

## TrackSplit re-split an album even though only a tag changed

**What you see:** An album was fully re-split when you expected only a retag.

**What is happening:** A full re-split is only needed when the audio itself must change: different audio stream, different output format or codec mode, different number of tracks, a track start time that moved, or the final track's end time moving by more than a second. Everything else (tag change, folder rename, track rename) is handled without touching the audio.

If you see a re-split you did not expect:

1. Re-run with `--verbose` and look for the `pipeline.regen` log line (`pipeline.regen: file=<name> reason=<reason>`). It is logged at INFO, so `--verbose` is enough to see it. The `reason` is one of: `audio` (the audio stream itself changed), `output_format` or `codec_mode` (the output format or codec mode changed), `track_count` (the number of chapters changed), `boundary` (a track start time moved, or the final track's end moved by more than a second), `no_manifest` (no manifest was found to compare against), `retag_failed` (a retag-only attempt failed and TrackSplit fell back to a full re-split), or `force` (you passed `--force`).
2. Check whether the number of chapters changed, or whether a track start time shifted. A moved start time always forces a re-split because the audio cut must move; the final track's end time is allowed to drift by up to a second, since ffmpeg synthesises it from the container duration and different ffmpeg builds compute it slightly differently even for an unchanged file.
3. Check whether you changed `--format` (FLAC vs Opus). A format change always triggers a re-split.

If none of the above applies, open an issue and include the `--verbose` output and the log file from the run.

---

## After re-running CrateDigger, TrackSplit ran again unexpectedly

**What you see:** TrackSplit retagged or re-split an album after CrateDigger updated the source file, even though you did not change the audio.

**What is happening:** TrackSplit compares the tags it would embed (genre, album artists, MusicBrainz IDs, and others) against what the manifest recorded. If CrateDigger's enrichment changed any of those tags, TrackSplit correctly treats the album as outdated and retags it in place. Only the tag blocks are rewritten; the audio data is not touched and no re-split occurs.

A full re-split is only triggered when the audio itself must change: a track start time moved, the final track's end time moved by more than a second, the number of tracks changed, the audio stream changed (different codec, sample rate, channels, or time base), or the output format changed. A tag-only update from CrateDigger does not cause a re-split.

Enrichments that touch only bookkeeping fields (the DJ artwork URL, the CrateDigger enrichment timestamp) do not trigger a retag or re-split, because those fields are not embedded into the output tracks.

If you see a retag or re-split you were not expecting, check the debug log for the exact field that changed:

```bash
grep -i manifest ~/.local/state/TrackSplit/log/split-*.log
```

The exact log path is shown at the end of each run. On macOS use `~/Library/Logs/TrackSplit/`; on Windows use `$env:LOCALAPPDATA\TrackSplit\Logs\`.

---

## Files are never rebuilt even after I changed something

**What you see:** TrackSplit skips an album you know needs updating.

**Fix:** Pass `--force` to rebuild everything, or delete the `.tracksplit_manifest.json` in the specific album folder to rebuild just that one album.

```bash
# Rebuild one album
tracksplit ~/videos/set.mkv --output ~/music/library/ --force
```

---

## Batch processing is slow or hanging

**What you see:** Directory mode is making slow progress, or individual workers appear stuck.

**Start here:** set `--workers 1` to process files sequentially. If that fixes the hang, the problem is contention between workers (common on spinning disks and network shares).

**If it is just slow:**

The default worker count is tuned for re-encode workloads (FLAC output or Opus-from-AAC). If your sources are Opus audio (common with CrateDigger MKVs), the output is a fast copy and CPU usage per worker is near zero. You can run many more workers safely:

| Workload | CPU per worker | Suggested `--workers` |
|---|---|---|
| Opus source to Opus output (copy) | Near zero | 2-3x the default; bottleneck becomes disk I/O |
| FLAC output or Opus re-encode | High | Stick with the default |
| Mixed batch | Varies | Default is a safe compromise |

Quick check: watch CPU while a batch runs. Near idle means you can raise `--workers`. Near 100% means you should not.

On spinning disks or network shares, `--workers 1` is usually faster than the default regardless of codec, because disk seeks between parallel writes cost more than any CPU saving.

---

## Short click or gap between tracks

**What you see:** A brief click at the start of each non-first track, or a gap of 1-2 seconds, when playing Opus output.

**Step 1: Check whether your player supports gapless playback.**

The Jellyfin mobile app decodes tracks independently and does not support gapless playback. A 1-2s gap between tracks in that app is a player architecture limitation that no file-level change can remove. Use Symfonium, mpv, or another gapless-aware player if seamless playback matters to you. FLAC output is inherently gapless in any player that handles FLAC correctly.

**Step 2: If your player is gapless-aware and a click is still audible, check whether the files were produced by version 0.6.5 or later.**

Earlier versions did not insert the warmup frame, so the first window of each non-first track could lose audio and sometimes decoded as silence. Re-run TrackSplit on the source video to trigger a rebuild; the manifest staleness check will detect the outdated output and replace it.

**Step 3: If the click persists on a gapless-aware player after rebuilding, gather diagnostic information.**

Run `opusinfo` on a few consecutive output tracks and open an issue, including the `opusinfo` output, the exact player and version, and the output of `tracksplit --check`.

---

## Album covers look outdated after upgrading TrackSplit

**What you see:** `cover.jpg`, `folder.jpg`, and embedded track artwork still show the old cover layout after upgrading TrackSplit, even though audio tracks are correct.

**What is happening:** Earlier versions had no way to detect that the cover renderer had changed, so existing albums kept their old cover files until you forced a full rebuild. Since version 0.6.7, TrackSplit tracks which cover layout was used for each album and detects the mismatch automatically on the next normal run.

**What to do:** Nothing. On the first run after upgrading, TrackSplit recomposes and re-embeds the cover for each affected album and logs either `Cover-only rebuild for <album>: N track(s) re-embedded` or `Cover already current for <album>; schema version bumped`. Audio is not re-extracted or re-encoded during this refresh, so it completes quickly. You do not need to pass `--force`.

---

## Artist image looks squashed, or album cover shows a plain gradient instead of artwork

**What you see:** The artist photo on `folder.jpg` / `artist.jpg` looks stretched or squashed, or `cover.jpg` shows a gradient background instead of the source image you expected.

**Artist photo squashing:** this was fixed in a recent release. TrackSplit now center-crops the source image to a square before compositing, so a landscape `fanart.jpg` no longer gets squashed horizontally. Covers regenerate automatically on the next run (no `--force` needed).

**Album cover gradient fallback:** TrackSplit requires a landscape source image (aspect ratio at least 1.2) for the album cover background. A portrait or near-square embedded image is rejected in favor of the generated gradient, and a warning is logged. To get an image background, provide a landscape cover. If your MKV has multiple image attachments, the one named `cover_land` is used in preference to `cover`.

---

## Cover art looks wrong or fonts are missing

**What you see:** An error mentioning a missing font file, or generated artwork looks broken.

**What is happening:** A font file bundled with TrackSplit is missing or corrupt.

**Fix:** Reinstall the package:

```bash
pip install -e . --force-reinstall
```

---

## Artist image is missing or shows a placeholder

**What you see:** The `folder.jpg` / `artist.jpg` for an artist is absent or falls back to a generic placeholder, even though CrateDigger has a profile for that artist.

**What is happening:** TrackSplit looks up the artist image by the CrateDigger canonical slug, read from the `CRATEDIGGER_ALBUMARTIST_SLUGS` tag embedded in the source file. It then looks for `cache/artists/<slug>/portrait.jpg`, then `dj-artwork.jpg`, then `fanart.jpg` in the CrateDigger data directory. The image is missing if:

- CrateDigger has no cached artwork for that artist yet. Run CrateDigger on the source file to fetch it, then re-run TrackSplit.
- The source file lacks the `CRATEDIGGER_ALBUMARTIST_SLUGS` tag. Cache folders are named with hyphenated slugs (for example `martin-garrix`), but TrackSplit's fallback derives the slug from the artist name with `slugify`, which produces a concatenated key (for example `martingarrix`) instead. A concatenated key does not match a hyphenated folder, so the artwork lookup fails. Re-enriching the file with a current version of CrateDigger embeds the slug tag and removes the ambiguity.
- The CrateDigger data directory is not found. Check that `CRATEDIGGER_DATA_DIR` is set correctly, or that CrateDigger is installed in its default location.

**Fix:** Re-run CrateDigger on the source video to refresh its artwork cache and embed the slug tag, then re-run TrackSplit.

---

## Where are my logs?

TrackSplit creates a new log file for each CLI invocation, named with the timestamp and a short random suffix (for example, `split-2026-05-08T14-22-01-a3f2.log`). Log files are stored in:

| Platform | Path |
|---|---|
| Linux | `~/.local/state/TrackSplit/log/` |
| macOS | `~/Library/Logs/TrackSplit/` |
| Windows | `$env:LOCALAPPDATA\TrackSplit\Logs\` |

Log files older than seven days are automatically deleted at the start of each run. Each log file contains the same information as `--debug` output, so it is the first place to look if something went wrong during an unattended run. You do not need to re-run with `--debug` to retrieve it.

Per-command log files eliminate the multi-process log corruption issue that affected the previous rotating log design. Each concurrent TrackSplit invocation writes to its own file.

---

## "Legacy TrackSplit or CrateDigger files detected" warning

**What you see:** A `WARNING` line on startup listing one or more old paths.

**What is happening:** TrackSplit found files or directories at locations used by a version before 0.7.0. These paths are no longer read:

Linux / macOS:

- `~/.config/tracksplit/config.toml` (old config location)
- `~/.cache/tracksplit/` (old cache location)
- `~/tracksplit.toml` or `~/.tracksplit.toml` (old home-directory config locations)

Windows:

- `$env:APPDATA\tracksplit\config.toml` (old config location)
- `$env:APPDATA\tracksplit\tracksplit.toml` (old config location)
- `$env:LOCALAPPDATA\tracksplit\` (old update-check cache directory)

TrackSplit does not migrate them automatically. The warning fires on every run while any of these paths still exist.

**Fix:** For each listed path, choose one of:

- **Move it** to the new location. For a config file:
  - Linux / macOS: copy it to `~/TrackSplit/config.toml`
  - Windows: copy it to `Documents\TrackSplit\config.toml`
- **Delete it** if you no longer need it.

The warning disappears on the next run once none of the old paths exist.

---

## Still stuck?

Open an issue and include:

- The exact command you ran.
- The log file for the run. TrackSplit creates a per-run log file in the log directory. Find it at:
  - Linux: `~/.local/state/TrackSplit/log/`
  - macOS: `~/Library/Logs/TrackSplit/`
  - Windows: `$env:LOCALAPPDATA\TrackSplit\Logs\`
- The output of `ffmpeg -version` and `ffprobe -version`.
- Your OS and how you installed TrackSplit.
