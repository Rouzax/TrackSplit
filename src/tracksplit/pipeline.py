"""Pipeline orchestration for TrackSplit.

Coordinates probing, extraction, splitting, tagging, and cover art
composition for individual video files and directories of video files.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import logging
import os
import shutil
import tempfile
import threading
from collections.abc import Callable
from dataclasses import replace as dataclass_replace
from pathlib import Path

from tracksplit.cover import (
    COVER_SCHEMA_VERSION,
    compose_artist_cover,
    compose_cover,
    extract_cover_from_mkv,
    find_dj_artwork,
)
from tracksplit.cratedigger import apply_cratedigger_canon_with, load_config
from tracksplit.extract import decide_codec, prepare_audio
from tracksplit.manifest import (
    ALBUM_MANIFEST_FILENAME,
    LEGACY_CHAPTER_CACHE_FILENAME,
    MANIFEST_SCHEMA,
    AlbumManifest,
    ArtistManifest,
    AudioFingerprint,
    artwork_sha256,
    atomic_write_bytes,
    build_album_manifest,
    load_album_manifest,
    load_artist_manifest,
    save_album_manifest,
    save_artist_manifest,
)
from tracksplit.metadata import build_album_meta, safe_filename
from tracksplit.models import AlbumMeta, Chapter, TrackMeta
from tracksplit.probe import (
    detect_tier,
    get_opus_packet_duration_ms,
    has_audio,
    is_video_file,
    parse_chapters,
    parse_tags,
    run_ffprobe,
)
from tracksplit.reconcile import (
    IdentityIndex,
    build_desired_album,
    build_identity_index,
    plan_reconciliation,
)
from tracksplit.reconcile import (
    RegenLevel as _RegenLevel,
)
from tracksplit.split import build_track_filename, split_tracks
from tracksplit.tagger import replace_cover_only, tag_all

logger = logging.getLogger(__name__)

FATAL_DISK_ERRNOS = (errno.ENOSPC, errno.EDQUOT, errno.EROFS)

INTRO_MIN_SECONDS = 5.0

TEMP_RENAME_SUFFIX = ".tsmv-"


class AlbumCollisionError(Exception):
    """A source resolves to an album folder another source already claimed."""


class AlbumClaims:
    """Album folders claimed by the sources of one batch run.

    Two sources can resolve to one album folder, for example two recordings
    of the same set carrying identical tags. Splitting both would have two
    encoders write the same track files at once and interleave their output
    into unreadable files, so the first source to claim a folder keeps it
    and every later one fails. Claims are held for the whole run, not just
    while a source is being written: a second source processed afterwards
    would otherwise replace the first one's album on every run.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owners: dict[Path, Path] = {}

    def claim(self, source: Path, *album_dirs: Path) -> None:
        """Claim every folder in album_dirs for source, or claim none.

        Raises AlbumCollisionError when another source holds any of them.
        """
        with self._lock:
            for album_dir in album_dirs:
                owner = self._owners.get(album_dir)
                if owner is not None and owner != source:
                    raise AlbumCollisionError(
                        f"same album as {owner.name} ({album_dir}); "
                        "keep one of the two sources"
                    )
            for album_dir in album_dirs:
                self._owners[album_dir] = source


def _safe_log_name(path: Path) -> str:
    """Return a logging-safe filename, replacing surrogate bytes."""
    try:
        name = path.name
        name.encode("utf-8")
        return name
    except (UnicodeEncodeError, UnicodeDecodeError):
        return path.name.encode("utf-8", errors="replace").decode("utf-8")


_AUDIO_EXTS = (".flac", ".opus")


def prune_orphan_tracks(album_dir: Path, expected: set[str]) -> list[str]:
    """Delete audio files in album_dir whose filename is not in expected.

    Only top-level *.flac and *.opus files are considered. Subdirectories,
    cover.jpg, sidecar JSON files, and unrelated files are untouched.

    Returns the list of removed filenames. Returns an empty list and
    deletes nothing if ``expected`` is empty, which guards against
    mass-deletion when an upstream step silently produced no tracks.

    Assumes a single writer per album_dir: callers must not invoke this
    concurrently with split_tracks or tag_all for the same album.
    """
    if not expected:
        return []
    removed: list[str] = []
    for p in album_dir.iterdir():
        if not p.is_file():
            continue
        if p.suffix.lower() not in _AUDIO_EXTS:
            continue
        if p.name in expected:
            continue
        try:
            p.unlink()
            removed.append(p.name)
        except OSError as exc:
            logger.warning(
                'pipeline.orphan_prune_fail: file=%s error="%s"', p.name, exc
            )
    if removed:
        logger.info(
            "pipeline.orphan_prune: dir=%s count=%d",
            album_dir.name,
            len(removed),
        )
    return removed


def build_intro_track(chapters: list[Chapter], album: AlbumMeta) -> TrackMeta | None:
    """Build an intro track if the first chapter starts at or after INTRO_MIN_SECONDS.

    Returns a TrackMeta with number=0 and title="Intro" spanning from
    0.0 to the first chapter's start time. Returns None if chapters is
    empty, the first chapter already starts at 0.0, or the gap before
    the first chapter is smaller than INTRO_MIN_SECONDS (the audio is
    folded into track 1 elsewhere in the pipeline).

    The intro has no tracklist entry of its own, so it is credited to the
    set's artists: it inherits the album's individual artists and their
    MBIDs. Without them the written file carries a bare ARTIST holding the
    joined credit, and a consumer reading only that invents an artist
    entity for the whole string.

    ``artist`` is deliberately left empty. build_tag_dict already falls
    back to the album credit for the ARTIST tag, and build_track_filename
    drops the artist segment when it is empty, which is what keeps the
    file named "00 - Intro" rather than "00 - <joined credit> - Intro".
    """
    if not chapters:
        return None
    if chapters[0].start < INTRO_MIN_SECONDS:
        return None
    return TrackMeta(
        number=0,
        title="Intro",
        start=0.0,
        end=chapters[0].start,
        artists=list(album.albumartists),
        artist_mbids=list(album.albumartist_mbids),
    )


def _apply_intro_track(album: AlbumMeta, chapters: list[Chapter]) -> None:
    """Insert an intro track, slide track 1, or leave the album alone.

    When the pre-chapter gap meets the INTRO_MIN_SECONDS threshold, prepend
    an Intro track. When the gap is positive but under the threshold, move
    the first track's start to 0.0 so no audio is dropped. Otherwise
    (zero gap, no chapters, no tracks) do nothing.
    """
    intro = build_intro_track(chapters, album)
    if intro is not None:
        album.tracks.insert(0, intro)
        return
    if chapters and chapters[0].start > 0.0 and album.tracks:
        logger.debug(
            "pipeline.intro_adjust: first_start=%.3fs",
            chapters[0].start,
        )
        album.tracks[0].start = 0.0


def rename_track_files(album_dir: Path, renames: list[tuple[str, str]]) -> None:
    """Rename track files inside album_dir according to the given list of (old, new) pairs.

    Case-only changes use a two-step rename via a temp name to satisfy
    case-insensitive filesystems. Missing source files are skipped with a
    warning. When the target already exists with different content, a warning
    is emitted and both files are kept (no overwrite).
    """
    for old_name, new_name in renames:
        src = album_dir / old_name
        dst = album_dir / new_name
        if not src.exists():
            logger.warning("pipeline.rename_skip: missing=%s", old_name)
            continue
        if src == dst:
            continue
        if dst.exists() and src.resolve() != dst.resolve():
            logger.warning(
                "pipeline.rename_conflict: target_exists=%s (kept both)", new_name
            )
            continue
        if old_name.casefold() == new_name.casefold():
            # Case-only: two-step via temp to satisfy case-insensitive FS.
            tmp = album_dir / (new_name + TEMP_RENAME_SUFFIX)
            os.replace(src, tmp)
            os.replace(tmp, dst)
        else:
            os.replace(src, dst)
        logger.info("pipeline.rename: %s -> %s", old_name, new_name)


def move_album_dir(old_dir: Path, new_dir: Path) -> Path:
    """Move old_dir to new_dir, returning the final directory path.

    Creates the new parent directory as needed. When old and new differ only
    in case, a two-step rename via a temp name is used to satisfy
    case-insensitive filesystems. If new_dir already exists (and is not the
    same inode), logs a warning and returns old_dir unchanged. After a
    successful move, prunes the old artist directory if it is now empty.
    """
    if old_dir.resolve() == new_dir.resolve():
        return new_dir
    new_dir.parent.mkdir(parents=True, exist_ok=True)
    if new_dir.exists():
        logger.warning(
            "pipeline.move_conflict: target_exists=%s (left source in place)",
            new_dir.name,
        )
        return old_dir
    if str(old_dir).casefold() == str(new_dir).casefold():
        tmp = new_dir.parent / (new_dir.name + TEMP_RENAME_SUFFIX)
        os.replace(old_dir, tmp)
        os.replace(tmp, new_dir)
    else:
        os.replace(old_dir, new_dir)
    logger.info("pipeline.move: %s -> %s", old_dir.name, new_dir.name)
    old_artist = old_dir.parent
    try:
        if old_artist.exists() and not any(old_artist.iterdir()):
            old_artist.rmdir()
    except OSError:
        pass
    return new_dir


def sweep_temp_renames(album_dir: Path) -> None:
    """Remove stray temp files left by an interrupted rename_track_files call."""
    for p in album_dir.glob("*" + TEMP_RENAME_SUFFIX):
        try:
            p.unlink()
            logger.info("pipeline.temp_sweep: removed=%s", p.name)
        except OSError:
            pass


# Multiple album worker threads (ThreadPoolExecutor) can share one artist
# directory: every album of an artist refreshes that artist's cover. Two
# threads writing folder.jpg/artist.jpg at once race, and concurrent
# os.replace onto the same destination fails on Windows (WinError 5
# "Access is denied"). Serialize per artist dir so only one thread writes a
# given artist's cover at a time; different artists still run in parallel.
_ARTIST_COVER_LOCKS: dict[str, threading.Lock] = {}
_ARTIST_COVER_LOCKS_GUARD = threading.Lock()


def _artist_cover_lock(artist_dir: Path) -> threading.Lock:
    key = str(artist_dir.resolve(strict=False)).casefold()
    with _ARTIST_COVER_LOCKS_GUARD:
        lock = _ARTIST_COVER_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _ARTIST_COVER_LOCKS[key] = lock
        return lock


def refresh_artist_cover(
    artist_dir: Path,
    *,
    artist_name: str,
    dj_artwork_data: bytes | None,
    compose,
) -> None:
    """Write folder.jpg / artist.jpg iff the DJ artwork hash changed.

    ``compose`` is a callable matching ``cover.compose_artist_cover``'s
    keyword signature, injected so tests can substitute a stub.

    Serialized per artist directory: parallel album workers share an artist's
    cover files, so concurrent writes are held off to avoid a Windows
    os.replace race. The hash/schema guard is re-checked inside the lock so a
    later worker skips the redundant write once the first has finished.
    """
    new_hash = artwork_sha256(dj_artwork_data)
    folder_jpg = artist_dir / "folder.jpg"
    artist_jpg = artist_dir / "artist.jpg"
    with _artist_cover_lock(artist_dir):
        existing = load_artist_manifest(artist_dir)
        if (
            existing is not None
            and existing.dj_artwork_sha256 == new_hash
            and existing.cover_schema_version >= COVER_SCHEMA_VERSION
            and folder_jpg.exists()
            and artist_jpg.exists()
        ):
            return
        try:
            artist_dir.mkdir(parents=True, exist_ok=True)
            cover_bytes = compose(
                artist=artist_name,
                dj_artwork_data=dj_artwork_data,
            )
            atomic_write_bytes(folder_jpg, cover_bytes)
            atomic_write_bytes(artist_jpg, cover_bytes)
            save_artist_manifest(
                artist_dir,
                ArtistManifest(
                    schema=MANIFEST_SCHEMA,
                    artist=artist_name,
                    dj_artwork_sha256=new_hash,
                    cover_schema_version=COVER_SCHEMA_VERSION,
                ),
            )
            logger.info("pipeline.cover_refresh: artist=%s", artist_dir.name)
        except OSError as exc:
            if exc.errno in FATAL_DISK_ERRNOS:
                raise
            logger.warning(
                'pipeline.cover_refresh_fail: artist=%s error="%s"',
                artist_dir.name,
                exc,
            )


def rebuild_cover_only(
    *,
    album_dir: Path,
    manifest: AlbumManifest,
    source_path: Path,
    ffprobe_data: dict,
    extract: Callable = extract_cover_from_mkv,
    compose: Callable = compose_cover,
) -> None:
    """Recompose the album cover from the stored tag values and re-embed
    it into every existing track, without touching audio frames. Updates
    the on-disk manifest to record the new ``cover_schema_version`` and
    ``cover_sha256``.

    Short-circuits when the freshly composed bytes match the stored
    ``cover_sha256``: in that case only the schema version is bumped so
    future runs can skip this path cleanly.

    Raises on any failure. Callers on the skip branch are expected to
    catch, delete the manifest, and fall through to a full regen.
    """
    background_data = extract(source_path, ffprobe_data=ffprobe_data)
    if background_data is None:
        logger.debug(
            "pipeline.cover_rebuild: file=%s reason=no_embedded_cover",
            source_path.name,
        )
    tags = manifest.album_tags
    cover_bytes = compose(
        artist=tags.get("artist", ""),
        festival=tags.get("festival", ""),
        date=tags.get("date", ""),
        stage=tags.get("stage", ""),
        venue=tags.get("venue", ""),
        background_data=background_data,
        albumartists=tags.get("albumartists") or None,
    )
    new_sha = hashlib.sha256(cover_bytes).hexdigest() if cover_bytes else ""

    if new_sha == manifest.cover_sha256:
        updated = dataclass_replace(
            manifest,
            cover_schema_version=COVER_SCHEMA_VERSION,
        )
        save_album_manifest(album_dir, updated)
        logger.info(
            "pipeline.cover_rebuild: file=%s reason=schema_bump version=%d",
            album_dir.name,
            COVER_SCHEMA_VERSION,
        )
        return

    cover_path = album_dir / "cover.jpg"
    atomic_write_bytes(cover_path, cover_bytes)
    folder_path = album_dir / "folder.jpg"
    if folder_path.exists():
        atomic_write_bytes(folder_path, cover_bytes)

    track_filenames = [t.filename for t in manifest.tracks]
    missing: list[str] = []
    for name in track_filenames:
        track_path = album_dir / name
        if track_path.exists():
            replace_cover_only(track_path, cover_bytes)
        else:
            missing.append(name)
    if missing:
        logger.warning(
            "pipeline.cover_rebuild_missing: dir=%s count=%d",
            album_dir.name,
            len(missing),
        )

    updated = dataclass_replace(
        manifest,
        cover_schema_version=COVER_SCHEMA_VERSION,
        cover_sha256=new_sha,
    )
    save_album_manifest(album_dir, updated)
    logger.info(
        "pipeline.cover_rebuild: file=%s tracks=%d",
        album_dir.name,
        len(track_filenames),
    )


def retag_album(
    *,
    album_dir: Path,
    album: AlbumMeta,
    source_path: Path,
    ffprobe_data: dict,
    tags: dict,
    artist_folder: str,
    album_folder: str,
    codec_mode: str,
    source_id: str | None = None,
    track_filenames: list[str] | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
    reuse_cover: bool = False,
) -> None:
    """Re-tag existing track files and rebuild cover art without
    re-extracting or re-splitting audio. Updates the on-disk manifest.

    When ``reuse_cover`` is True and the cover schema is current, the
    existing ``cover.jpg`` is read from disk instead of recomposing from
    the source MKV. Falls back to recomposition when the cover schema is
    outdated or ``cover.jpg`` is missing.

    ``track_filenames`` overrides the filenames read from the stored
    manifest. Callers that have already renamed track files on disk (for
    example the reconciliation flow after applying ``plan.renames``) pass
    the post-rename names so the right files are located and tagged.

    Raises ``FileNotFoundError`` when any expected track file is missing.
    Callers should catch and fall through to a full regeneration.
    """
    manifest = load_album_manifest(album_dir)
    if manifest is None:
        raise FileNotFoundError("no manifest in album dir")

    stored_filenames = (
        track_filenames
        if track_filenames is not None
        else [t.filename for t in manifest.tracks]
    )
    track_paths = [album_dir / name for name in stored_filenames]
    missing = [p for p in track_paths if not p.exists()]
    if missing:
        raise FileNotFoundError(f"{len(missing)} track(s) missing: {missing[0].name}")

    cover_path = album_dir / "cover.jpg"
    can_reuse = (
        reuse_cover
        and manifest.cover_schema_version >= COVER_SCHEMA_VERSION
        and cover_path.exists()
    )
    if can_reuse:
        cover_bytes = cover_path.read_bytes()
    else:
        cover_data = extract_cover_from_mkv(source_path, ffprobe_data=ffprobe_data)
        cover_bytes = compose_cover(
            artist=album.artist,
            festival=album.festival,
            date=album.date,
            stage=album.stage,
            venue=album.venue or album.location,
            background_data=cover_data,
            albumartists=tags.get("albumartists") or None,
        )
        atomic_write_bytes(cover_path, cover_bytes)
        folder_jpg = album_dir / "folder.jpg"
        if folder_jpg.exists():
            atomic_write_bytes(folder_jpg, cover_bytes)

    tag_all(track_paths, album, cover_data=cover_bytes, on_progress=on_progress)

    ext = Path(stored_filenames[0]).suffix.lstrip(".")
    updated = build_album_manifest(
        source_path=source_path,
        ffprobe_data=ffprobe_data,
        album=album,
        track_filenames=stored_filenames,
        artist_folder=artist_folder,
        album_folder=album_folder,
        output_format=ext,
        codec_mode=codec_mode,
        source_id=source_id,
        cover_bytes=cover_bytes,
    )
    save_album_manifest(album_dir, updated)
    logger.info(
        "pipeline.retag: file=%s tracks=%d",
        album_dir.name,
        len(stored_filenames),
    )


def _rewrite_manifest_only(
    *,
    album_dir: Path,
    album: AlbumMeta,
    source_path: Path,
    ffprobe_data: dict,
    artist_folder: str,
    album_folder: str,
    ext: str,
    codec_mode: str,
    source_id: str | None,
    track_filenames: list[str],
) -> None:
    """Write a refreshed schema-4 manifest without touching audio files.

    Reads cover.jpg from disk for the hash; uses an empty hash when absent.
    Used for the SKIP-with-path-refresh path and for upgrading migrated v3
    manifests in-place.
    """
    cover_path = album_dir / "cover.jpg"
    cover_bytes = cover_path.read_bytes() if cover_path.exists() else b""
    manifest = build_album_manifest(
        source_path=source_path,
        ffprobe_data=ffprobe_data,
        album=album,
        track_filenames=track_filenames,
        artist_folder=artist_folder,
        album_folder=album_folder,
        output_format=ext.lstrip("."),
        codec_mode=codec_mode,
        source_id=source_id,
        cover_bytes=cover_bytes,
    )
    save_album_manifest(album_dir, manifest)


def _resolve_opus_copy_packet_ms(
    audio_path: Path,
    ext: str,
    codec_mode: str,
) -> tuple[str, int | None]:
    """Decide whether the Opus copy path can use the prefix-frame fix.

    Returns (codec_mode, opus_packet_ms). For non-opus or non-copy cases
    the inputs are returned unchanged with packet_ms=None. For the opus
    copy case, probes the source and either confirms 20 ms packets or
    escalates to libopus re-encode (logging a warning) when the packet
    duration is anything else.
    """
    if ext != ".opus" or codec_mode != "copy":
        return codec_mode, None
    packet_ms = get_opus_packet_duration_ms(audio_path)
    if packet_ms == 20:
        return "copy", 20
    logger.warning(
        "pipeline.opus_fallback: file=%s packet_ms=%s mode=libopus",
        audio_path.name,
        packet_ms,
    )
    return "libopus", None


def process_file(
    input_path: Path,
    output_dir: Path,
    force: bool = False,
    dry_run: bool = False,
    output_format: str = "auto",
    on_progress: Callable[[str, int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    on_complete: Callable[[Path, int], None] | None = None,
    index: IdentityIndex | None = None,
    claims: AlbumClaims | None = None,
) -> bool:
    """Process a single video file through the full pipeline.

    Steps: probe, build metadata, extract audio, split tracks, compose
    cover art, tag files, save cover and chapter cache.

    A batch caller passes one shared claims registry so that two sources
    resolving to the same album folder fail instead of writing it together.

    Returns True on success, False if skipped or failed.
    """

    def _progress(step: str, current: int = 0, total: int = 0) -> None:
        if on_progress:
            on_progress(step, current, total)

    input_path = Path(input_path)
    output_dir = Path(output_dir)

    # Probe
    _progress("Probing")
    ffprobe_data = run_ffprobe(input_path)

    if not has_audio(ffprobe_data):
        logger.warning(
            "pipeline.skip: file=%s reason=no_audio", _safe_log_name(input_path)
        )
        return False

    chapters = parse_chapters(ffprobe_data)
    tags = parse_tags(ffprobe_data)
    cd_cfg = load_config(input_path)
    apply_cratedigger_canon_with(tags, cd_cfg)
    tier = detect_tier(tags)

    # Build album metadata
    album = build_album_meta(tags, chapters, input_path.stem, tier, cd_config=cd_cfg)

    # Handle intro track and short-gap merge
    _apply_intro_track(album, chapters)

    # Handle no chapters: single track spanning full duration
    if not chapters:
        duration = float(ffprobe_data.get("format", {}).get("duration", 0))
        if duration <= 0:
            logger.warning(
                "pipeline.skip: file=%s reason=no_chapters_no_duration",
                _safe_log_name(input_path),
            )
            return False
        single_track = TrackMeta(
            number=1,
            title=album.album,
            start=0.0,
            end=duration,
        )
        album.tracks = [single_track]

    # Build output path
    artist_folder = safe_filename(album.artist_folder)
    album_folder = safe_filename(album.album_folder)
    album_dir = output_dir / artist_folder / album_folder

    ext, codec_mode = decide_codec(ffprobe_data, output_format)
    expected_filenames = [build_track_filename(t, ext) for t in album.tracks]

    # -- Identity-based reconciliation ------------------------------------
    source_id: str | None = tags.get("CRATEDIGGER_1001TL_ID") or None

    # Locate existing album by identity (fingerprint or CrateDigger ID).
    # When index is provided by the caller (batch run), reuse it; otherwise
    # build one lazily so standalone / test calls remain self-contained.
    _index = index if index is not None else build_identity_index(output_dir)
    boundaries = [(t.start, t.end) for t in album.tracks]
    existing_dir = _index.lookup(
        source_id, AudioFingerprint.from_ffprobe(ffprobe_data), boundaries
    )
    if existing_dir is None and album_dir.exists():
        existing_dir = album_dir
    if claims is not None:
        # Claim before anything below touches disk, including the dry-run
        # report, so a collision is reported the same way in both modes.
        claimed = [album_dir]
        if existing_dir is not None and existing_dir != album_dir:
            claimed.append(existing_dir)
        claims.claim(input_path, *claimed)
    stored = load_album_manifest(existing_dir) if existing_dir else None

    def _artist_cover_refresh() -> None:
        primary_artist = album.albumartists[0] if album.albumartists else album.artist
        primary_slug = (tags.get("albumartist_slugs") or [""])[0]
        dj_artwork_data = find_dj_artwork(
            input_path,
            slug=primary_slug,
            artist=primary_artist,
        )
        artist_dir = output_dir / safe_filename(album.artist_folder)
        refresh_artist_cover(
            artist_dir,
            artist_name=primary_artist,
            dj_artwork_data=dj_artwork_data,
            compose=compose_artist_cover,
        )

    # Why the full extract+split pipeline ran, logged on the fall-through
    # below. Narrowed as the cheap paths are ruled out.
    regen_reason = "force" if force else "no_manifest"

    if not force and stored is not None and existing_dir is not None:
        desired = build_desired_album(
            album=album,
            ffprobe_data=ffprobe_data,
            tags=tags,
            artist_folder=artist_folder,
            album_folder=album_folder,
            output_format=ext.lstrip("."),
            codec_mode=codec_mode,
            source_path=str(input_path),
            cover_sha256=stored.cover_sha256,
            track_filenames=expected_filenames,
        )
        plan = plan_reconciliation(stored, desired)
        if plan.full_reason:
            regen_reason = plan.full_reason

        if dry_run and plan.level is not _RegenLevel.FULL:
            # Report the planned cheap operation without mutating anything.
            logger.info(
                "pipeline.dry_run: file=%s plan=%s move=%s renames=%d retag=%s",
                _safe_log_name(input_path),
                plan.level.name.lower(),
                plan.move,
                len(plan.renames),
                plan.retag,
            )
            if on_complete:
                on_complete(existing_dir, len(album.tracks))
            return plan.level is _RegenLevel.RETAG

        if plan.level is not _RegenLevel.FULL:
            current_dir = existing_dir
            sweep_temp_renames(current_dir)
            if plan.move:
                current_dir = move_album_dir(current_dir, album_dir)
            # Resolve the folder names that reflect where the files actually are.
            # When the move succeeded current_dir == album_dir, so these equal
            # artist_folder/album_folder. When a conflict left the files in the
            # old location, we use the old names so the manifest stays consistent
            # with disk and plan.move remains True on the next run.
            effective_artist_folder = current_dir.parent.name
            effective_album_folder = current_dir.name
            if plan.renames:
                rename_track_files(current_dir, plan.renames)
            if plan.retag:
                try:
                    retag_album(
                        album_dir=current_dir,
                        album=album,
                        source_path=input_path,
                        ffprobe_data=ffprobe_data,
                        tags=tags,
                        artist_folder=effective_artist_folder,
                        album_folder=effective_album_folder,
                        codec_mode=codec_mode,
                        on_progress=on_progress,
                        source_id=source_id,
                        track_filenames=expected_filenames,
                    )
                except OSError as exc:
                    if exc.errno in FATAL_DISK_ERRNOS:
                        raise
                    logger.warning(
                        'pipeline.retag: file=%s reason=failed error="%s"',
                        _safe_log_name(input_path),
                        exc,
                    )
                    (current_dir / ALBUM_MANIFEST_FILENAME).unlink(missing_ok=True)
                    stored = None  # trigger FULL below
                    regen_reason = "retag_failed"
                except Exception as exc:
                    logger.warning(
                        'pipeline.retag: file=%s reason=failed error="%s"',
                        _safe_log_name(input_path),
                        exc,
                    )
                    (current_dir / ALBUM_MANIFEST_FILENAME).unlink(missing_ok=True)
                    stored = None  # trigger FULL below
                    regen_reason = "retag_failed"
                else:
                    _artist_cover_refresh()
                    logger.info(
                        "pipeline.retag_done: file=%s dir=%s",
                        _safe_log_name(input_path),
                        current_dir.name,
                    )
                    if on_complete:
                        on_complete(current_dir, len(album.tracks))
                    return True
            else:
                # SKIP: rewrite manifest for path refresh / schema upgrade.
                _rewrite_manifest_only(
                    album_dir=current_dir,
                    album=album,
                    source_path=input_path,
                    ffprobe_data=ffprobe_data,
                    artist_folder=effective_artist_folder,
                    album_folder=effective_album_folder,
                    ext=ext,
                    codec_mode=codec_mode,
                    source_id=source_id,
                    track_filenames=[t.filename for t in stored.tracks],
                )
                _artist_cover_refresh()
                logger.info(
                    "pipeline.skip: file=%s reason=unchanged",
                    _safe_log_name(input_path),
                )
                return False

    # Retag failed above (stored reset to None) or plan.level is FULL or force.
    # Fall through to the full extract+split pipeline.
    logger.info(
        "pipeline.regen: file=%s reason=%s",
        _safe_log_name(input_path),
        regen_reason,
    )

    # Dry run: log and return
    if dry_run:
        logger.info(
            "pipeline.process_start: file=%s dir=%s tracks=%d dry_run=true",
            _safe_log_name(input_path),
            album_dir.name,
            len(album.tracks),
        )
        if on_complete:
            on_complete(album_dir, len(album.tracks))
        return True

    # Extract, split, tag
    album_dir.mkdir(parents=True, exist_ok=True)
    logger.debug(
        "pipeline.process_start: file=%s tracks=%d codec=%s",
        _safe_log_name(input_path),
        len(album.tracks),
        ext.lstrip("."),
    )

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_dir = Path(tmp_str)

        # Prepare audio (detect codec, extract if needed)
        _progress("Extracting audio")
        audio_path, ext, codec_mode = prepare_audio(
            input_path,
            ext,
            codec_mode,
            tmp_dir,
            cancel_event=cancel_event,
        )
        from_video = audio_path == input_path

        codec_mode, opus_packet_ms = _resolve_opus_copy_packet_ms(
            audio_path,
            ext,
            codec_mode,
        )

        # Split into tracks
        _progress("Splitting tracks")
        track_paths = split_tracks(
            audio_path,
            album.tracks,
            album_dir,
            ext=ext,
            codec_mode=codec_mode,
            from_video=from_video,
            on_progress=on_progress,
            cancel_event=cancel_event,
            opus_packet_ms=opus_packet_ms,
        )

        # Cover art
        _progress("Extracting cover art")
        cover_data = extract_cover_from_mkv(input_path, ffprobe_data=ffprobe_data)
        primary_artist = album.albumartists[0] if album.albumartists else album.artist
        primary_slug = (tags.get("albumartist_slugs") or [""])[0]
        dj_artwork_data = find_dj_artwork(
            input_path,
            slug=primary_slug,
            artist=primary_artist,
        )

        _progress("Composing covers")
        cover_bytes = compose_cover(
            artist=album.artist,
            festival=album.festival,
            date=album.date,
            stage=album.stage,
            venue=album.venue or album.location,
            background_data=cover_data,
            albumartists=tags.get("albumartists") or None,
        )

        # Tag all tracks
        _progress("Tagging tracks")
        tag_all(track_paths, album, cover_data=cover_bytes, on_progress=on_progress)

        prune_orphan_tracks(album_dir, {p.name for p in track_paths})

        # Save cover.jpg
        _progress("Saving")
        cover_path = album_dir / "cover.jpg"
        atomic_write_bytes(cover_path, cover_bytes)

        manifest = build_album_manifest(
            source_path=input_path,
            ffprobe_data=ffprobe_data,
            album=album,
            track_filenames=[p.name for p in track_paths],
            artist_folder=artist_folder,
            album_folder=album_folder,
            output_format=ext.lstrip("."),
            codec_mode=codec_mode,
            source_id=source_id,
            cover_bytes=cover_bytes,
        )
        save_album_manifest(album_dir, manifest)
        legacy = album_dir / LEGACY_CHAPTER_CACHE_FILENAME
        if legacy.exists():
            with contextlib.suppress(OSError):
                legacy.unlink()

        # If an existing album was found at a different path, remove it now
        # that the canonical album_dir has been fully written.
        if existing_dir is not None and existing_dir.resolve() != album_dir.resolve():
            logger.info(
                "pipeline.stale_dir_remove: old=%s new=%s",
                existing_dir.name,
                album_dir.name,
            )
            with contextlib.suppress(OSError):
                shutil.rmtree(existing_dir)

    artist_dir = output_dir / safe_filename(album.artist_folder)
    refresh_artist_cover(
        artist_dir,
        artist_name=primary_artist,
        dj_artwork_data=dj_artwork_data,
        compose=compose_artist_cover,
    )

    logger.info(
        "pipeline.process_done: file=%s dir=%s",
        _safe_log_name(input_path),
        album_dir.name,
    )
    if on_complete:
        on_complete(album_dir, len(album.tracks))
    return True


def find_video_files(input_dir: Path) -> list[Path]:
    """Find all video files in a directory, sorted by name."""
    return sorted(f for f in input_dir.rglob("*") if f.is_file() and is_video_file(f))
