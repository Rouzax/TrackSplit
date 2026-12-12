"""CLI entry point for TrackSplit."""

from __future__ import annotations

import errno
import logging
import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import typer

import tracksplit.pipeline as _pipeline
from tracksplit import paths
from tracksplit.console import (
    BatchProgress,
    FileProgress,
    make_console,
    print_error,
    status_text,
    summary_panel,
)
from tracksplit.log import setup_logging
from tracksplit.pipeline import AlbumCollisionError, find_video_files, process_file
from tracksplit.probe import is_video_file
from tracksplit.subprocess_utils import CancelledError, kill_active_processes
from tracksplit.tools import install_hint, verify_required_tools

app = typer.Typer(
    name="tracksplit",
    help="Turn chaptered videos into gapless, tagged albums.",
    no_args_is_help=True,
    add_completion=False,
)

console = make_console()

_VALID_FORMATS = {"auto", "flac", "opus"}

_FATAL_DISK_ERRNOS = {errno.ENOSPC, errno.EDQUOT, errno.EROFS}

# Shared cancellation state
_cancel_event = threading.Event()


def _friendly_error(exc: BaseException) -> str:
    """Translate known exceptions into a short, user-facing reason."""
    if isinstance(exc, AlbumCollisionError):
        return str(exc)
    if isinstance(exc, FileNotFoundError):
        target = getattr(exc, "filename", None) or str(exc)
        return f"not found: {target}"
    if isinstance(exc, OSError) and exc.errno in _FATAL_DISK_ERRNOS:
        return f"disk error: {exc.strerror or 'write failed'}"
    if isinstance(exc, subprocess.CalledProcessError):
        raw = exc.stderr
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        text = (raw or "").strip()
        tail = text.splitlines()[-1] if text else f"exit {exc.returncode}"
        cmd = (
            exc.cmd[0]
            if isinstance(exc.cmd, list | tuple) and exc.cmd
            else "subprocess"
        )
        return f"{Path(str(cmd)).name} failed: {tail}"
    return f"{type(exc).__name__}: {exc}"


def _report_failure(name: str, exc: BaseException) -> str:
    """Log full traceback at debug, return a short one-liner for display."""
    detail = _friendly_error(exc)
    logger = logging.getLogger(__name__)
    logger.debug("Full traceback for %s", name, exc_info=exc)
    logger.error("Failed to process %s: %s", name, detail)
    return detail


def _live_display_enabled() -> bool:
    """Check whether the live progress display should be active.

    The spinner would overwrite INFO/DEBUG console lines, so it only runs
    when the console handler is at WARNING or stricter. We inspect the
    tracksplit logger's RichHandler level rather than the root logger
    because the file handler is always at DEBUG.
    """
    from rich.logging import RichHandler

    logger = logging.getLogger("tracksplit")
    for handler in logger.handlers:
        if isinstance(handler, RichHandler):
            return handler.level > logging.INFO
    # No console handler configured (e.g. tests that skip setup_logging);
    # err on the side of showing the spinner, matching prior default.
    return True


def _process_single_file(
    input_path: Path,
    output_dir: Path,
    force: bool,
    dry_run: bool,
    output_format: str,
) -> None:
    """Process a single file with a live spinner display."""
    use_live = _live_display_enabled()
    result: dict[str, object] = {}

    def _capture(album_dir: Path, track_count: int) -> None:
        result["album_dir"] = album_dir
        result["track_count"] = track_count

    try:
        with FileProgress(console, enabled=use_live) as progress:
            progress.set_filename(input_path.name)
            success = process_file(
                input_path,
                output_dir,
                force=force,
                dry_run=dry_run,
                output_format=output_format,
                on_progress=progress.update,
                cancel_event=_cancel_event,
                on_complete=_capture,
            )
    except (CancelledError, KeyboardInterrupt):
        _cancel_event.set()
        console.print(status_text("cancelled", input_path.name))
        raise typer.Exit(code=130) from None
    except Exception as exc:
        detail = _report_failure(input_path.name, exc)
        console.print(status_text("error", input_path.name, detail))
        raise typer.Exit(code=1) from exc

    if success:
        console.print(status_text("done", input_path.name))
        album_dir = result.get("album_dir")
        track_count = result.get("track_count")
        if isinstance(album_dir, Path) and isinstance(track_count, int):
            verb = "Would create" if dry_run else "Created"
            console.print(
                f"[green]\u2713[/green] {verb} {track_count} track(s) in {album_dir}",
            )
    else:
        console.print(status_text("skipped", input_path.name, "unchanged"))


def _process_directory(
    input_dir: Path,
    output_dir: Path,
    force: bool,
    dry_run: bool,
    output_format: str,
    workers: int,
    log_path: object = None,
) -> None:
    """Process a directory of video files with parallel workers."""
    video_files = find_video_files(input_dir)

    if not video_files:
        logging.getLogger(__name__).warning("No video files found in %s", input_dir)
        return

    use_live = _live_display_enabled()
    processed = 0
    skipped = 0
    failed = 0
    cancelled = 0

    # Build the identity index once for the whole run so each file does not
    # re-scan the output directory. Albums created during this run are not
    # in it; two sources resolving to one album are caught by run_claims.
    run_index = _pipeline.build_identity_index(output_dir)
    run_claims = _pipeline.AlbumClaims()

    if workers <= 1:
        # Sequential mode with simple spinner
        with FileProgress(console, enabled=use_live) as progress:
            for video_file in video_files:
                if _cancel_event.is_set():
                    cancelled += 1
                    progress.print(status_text("cancelled", video_file.name))
                    continue
                progress.set_filename(video_file.name)
                try:
                    if process_file(
                        video_file,
                        output_dir,
                        force=force,
                        dry_run=dry_run,
                        output_format=output_format,
                        on_progress=progress.update,
                        cancel_event=_cancel_event,
                        index=run_index,
                        claims=run_claims,
                    ):
                        processed += 1
                        progress.print(status_text("done", video_file.name))
                    else:
                        skipped += 1
                        progress.print(
                            status_text("skipped", video_file.name, "unchanged")
                        )
                except (CancelledError, KeyboardInterrupt):
                    _cancel_event.set()
                    cancelled += 1
                    progress.print(status_text("cancelled", video_file.name))
                except Exception as exc:
                    if _cancel_event.is_set():
                        cancelled += 1
                        progress.print(status_text("cancelled", video_file.name))
                    else:
                        detail = _report_failure(video_file.name, exc)
                        failed += 1
                        progress.print(status_text("error", video_file.name, detail))
    else:
        # Parallel mode with batch progress display
        with BatchProgress(
            console, total_files=len(video_files), enabled=use_live
        ) as batch:

            def _make_callback(key: str, filename: str):
                """Create a progress callback bound to a specific worker key."""

                def _cb(step: str, current: int = 0, total: int = 0) -> None:
                    batch.worker_update(key, filename, step, current, total)

                return _cb

            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {}
                for i, video_file in enumerate(video_files):
                    key = f"worker-{i}"
                    cb = _make_callback(key, video_file.name)
                    future = executor.submit(
                        process_file,
                        video_file,
                        output_dir,
                        force=force,
                        dry_run=dry_run,
                        output_format=output_format,
                        on_progress=cb,
                        cancel_event=_cancel_event,
                        index=run_index,
                        claims=run_claims,
                    )
                    futures[future] = (video_file, key)

                try:
                    for future in as_completed(futures):
                        video_file, key = futures[future]
                        try:
                            result = future.result()
                            if result:
                                processed += 1
                                batch.file_done(
                                    key, status_text("done", video_file.name)
                                )
                            else:
                                skipped += 1
                                batch.file_done(
                                    key,
                                    status_text(
                                        "skipped", video_file.name, "unchanged"
                                    ),
                                )
                        except CancelledError:
                            cancelled += 1
                            batch.file_done(
                                key, status_text("cancelled", video_file.name)
                            )
                        except Exception as exc:
                            if _cancel_event.is_set():
                                cancelled += 1
                                batch.file_done(
                                    key, status_text("cancelled", video_file.name)
                                )
                            else:
                                detail = _report_failure(video_file.name, exc)
                                failed += 1
                                batch.file_done(
                                    key, status_text("error", video_file.name, detail)
                                )
                except KeyboardInterrupt:
                    _cancel_event.set()
                    kill_active_processes()
                    for f in futures:
                        f.cancel()

    console.print()
    console.print(
        summary_panel(processed, skipped, failed, cancelled, log_path=log_path)
    )
    if failed:
        raise typer.Exit(code=1)


_TOOLS: list[tuple[str, bool]] = [
    ("ffmpeg", True),
    ("ffprobe", True),
    ("mkvextract", False),
    ("mkvmerge", False),
]

_PACKAGES: list[str] = ["Pillow", "mutagen", "rich", "numpy", "ftfy", "typer"]


def _run_check() -> int:
    """Probe tools, config, and packages. Returns exit code (1 if required check fails)."""
    from importlib.metadata import PackageNotFoundError, version

    from tracksplit.tools import find_active_config, install_hint, verify_tool

    out = make_console(file=sys.stdout)
    errors = 0
    warnings = 0

    out.print("\n[bold]Tools[/bold]")
    for name, required in _TOOLS:
        ok, detail = verify_tool(name)
        if ok:
            out.print(f"  [green]\u2713[/green] {name:<12} {detail}")
        else:
            marker = "[red]\u2717[/red]" if required else "[yellow]![/yellow]"
            suffix = "" if required else " (optional, cover art only)"
            out.print(f"  {marker} {name:<12} {detail}{suffix}")
            out.print(f"    [cyan]{install_hint(name)}[/cyan]")
            if required:
                errors += 1
            else:
                warnings += 1

    out.print("\n[bold]Config[/bold]")
    cfg = find_active_config()
    if cfg:
        out.print(f"  [green]\u2713[/green] {cfg}")
    else:
        out.print(
            f"  [dim]\u007e[/dim] No config file found at {paths.config_file()}, "
            f"using built-in defaults",
            soft_wrap=True,
        )

    # --- Update status ---
    out.print("\n[bold]Update status[/bold]")
    from tracksplit.update_check import (
        PACKAGE_NAME,
        _is_newer,
        _is_suppressed_explicit,
        _read_cache,
        format_freshness_line,
        refresh_update_cache,
    )

    try:
        update_installed = version(PACKAGE_NAME)
    except PackageNotFoundError:
        update_installed = "unknown"

    if update_installed == "unknown":
        out.print(f"  [dim]~[/dim] {PACKAGE_NAME:<14} version not detected")
    elif _is_suppressed_explicit():
        out.print(
            f"  [dim]~[/dim] {PACKAGE_NAME:<14} {update_installed} "
            f"(update check suppressed)"
        )
    else:
        refresh_update_cache(force=True)
        update_entry = _read_cache()
        update_latest = update_entry.get("latest_version") if update_entry else None
        annotation = format_freshness_line(
            update_installed,
            update_latest,
            package_name=PACKAGE_NAME,
        )
        if update_latest is None:
            out.print(
                f"  [dim]~[/dim] {PACKAGE_NAME:<14} {update_installed} {annotation}"
            )
        elif _is_newer(installed=update_installed, candidate=update_latest):
            out.print(
                f"  [yellow]![/yellow] {PACKAGE_NAME:<14} {update_installed} "
                f"{annotation}"
            )
            warnings += 1
        else:
            out.print(
                f"  [green]✓[/green] {PACKAGE_NAME:<14} {update_installed} {annotation}"
            )

    out.print("\n[bold]Log directory[/bold]")
    log_directory = paths.log_dir()
    if log_directory.is_dir():
        log_count = sum(1 for f in log_directory.iterdir() if f.suffix == ".log")
        out.print(f"  [green]\u2713[/green] {log_directory} ({log_count} file(s))")
    else:
        out.print(f"  [dim]~[/dim] {log_directory} (not yet created)")

    out.print("\n[bold]Python packages[/bold]")
    for pkg in _PACKAGES:
        try:
            ver = version(pkg)
            out.print(f"  [green]\u2713[/green] {pkg:<16} {ver}")
        except PackageNotFoundError:
            out.print(f"  [red]\u2717[/red] {pkg:<16} not found")
            errors += 1

    out.print()
    if errors == 0 and warnings == 0:
        out.print("[green]All checks passed.[/green]")
    else:
        parts = []
        if errors:
            parts.append(f"[red]{errors} {'error' if errors == 1 else 'errors'}[/red]")
        if warnings:
            parts.append(
                f"[yellow]{warnings} {'warning' if warnings == 1 else 'warnings'}[/yellow]"
            )
        out.print(", ".join(parts) + ".")

    return 1 if errors else 0


def _print_version_with_freshness() -> None:
    """Print 'tracksplit X.Y.Z' and an indented freshness annotation.

    Always performs a live fetch (force=True) when not env-suppressed.
    Constructs a fresh Console bound to current sys.stdout so test runners
    that swap sys.stdout (e.g. typer.testing.CliRunner) capture the output;
    the module-level console caches the original sys.stdout at import time.
    """
    from importlib.metadata import PackageNotFoundError, version

    from tracksplit.update_check import (
        _is_newer,
        _is_suppressed_explicit,
        _read_cache,
        _upgrade_command,
        refresh_update_cache,
    )

    try:
        installed = version("tracksplit")
    except PackageNotFoundError:
        installed = "unknown"

    typer.echo(f"tracksplit {installed}")

    if installed == "unknown":
        return
    if _is_suppressed_explicit():
        return

    refresh_update_cache(force=True)
    entry = _read_cache()
    latest = entry.get("latest_version") if entry else None
    if latest is None:
        return
    out = make_console(file=sys.stdout)
    if _is_newer(installed=installed, candidate=latest):
        cmd = _upgrade_command()
        # ASCII "->" on purpose: this line must survive cp1252 pipes
        # (scheduled runs capture output), where a Unicode arrow raises
        # UnicodeEncodeError.
        out.print(
            f"[yellow]![/yellow] A new tracksplit version is available: "
            f"{installed} -> {latest}"
        )
        out.print(f"  Upgrade: [cyan]{cmd}[/cyan]")
    else:
        out.print("  [dim](latest)[/dim]")


@app.command()
def main(
    input_path: Path | None = typer.Argument(
        None,
        exists=True,
        help="Video file or directory of video files to process.",
    ),
    version_flag: bool = typer.Option(
        False,
        "--version",
        help="Show version and check for updates, then exit.",
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Output directory. Defaults to current working directory.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Force regeneration even if output is up to date.",
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Enable verbose (INFO) logging.",
    ),
    debug: bool = typer.Option(
        False,
        "--debug",
        help="Enable debug logging.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Show what would be done without writing files.",
    ),
    output_format: str = typer.Option(
        "auto",
        "--format",
        "-f",
        help="Output format: auto, flac, or opus.",
    ),
    workers: int = typer.Option(
        # Each worker spawns its own ffmpeg, which is already multi-threaded,
        # so 1:1 with logical cores oversubscribes. Scale with the box:
        # dual-core → 2, 16 logical cores → 4, 40 logical cores → 10.
        # Cap at 12 so very large servers don't thrash disk I/O.
        min(max((os.cpu_count() or 4) // 4, 2), 12),
        "--workers",
        "-w",
        help=(
            "Parallel workers for directory mode. Default scales with CPU "
            "(logical_cores // 4, clamped to [2, 12]). Use 1 for sequential."
        ),
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="Verify tools, config file, and Python packages, then exit.",
    ),
) -> None:
    """Process video files and extract audio chapters into tagged albums."""
    _log_path = setup_logging(verbose, debug, console=console, command="split")
    paths.warn_if_legacy_paths_exist()

    if version_flag:
        _print_version_with_freshness()
        raise typer.Exit()

    from tracksplit.update_check import print_cached_update_notice

    print_cached_update_notice(console)

    if check:
        raise typer.Exit(code=_run_check())

    if input_path is None:
        print_error(
            "Missing argument 'INPUT_PATH'. Pass a video file or directory, "
            "or run 'tracksplit --check' to verify your setup.",
            console=console,
        )
        raise typer.Exit(code=2)
    assert input_path is not None

    if output_format not in _VALID_FORMATS:
        print_error(
            f"Invalid format: {output_format}. "
            f"Choose from: {', '.join(sorted(_VALID_FORMATS))}",
            console=console,
        )
        raise typer.Exit(code=1)

    # Pre-flight: fail fast if required tools are missing
    tool_errors = verify_required_tools()
    if tool_errors:
        for name, detail in tool_errors:
            print_error(f"{name}: {detail}", console=console)
            console.print(f"  [cyan]{install_hint(name)}[/cyan]")
        console.print(
            "  Or set tool paths in config.toml "
            "(see [cyan]tracksplit.toml.example[/cyan] and "
            "[cyan]docs/configuration.md[/cyan]).",
        )
        raise typer.Exit(code=1)

    output_dir = output if output is not None else Path.cwd()

    interior = paths.detect_library_interior(output_dir)
    if interior is not None:
        interior_root, kind = interior
        label = "an album folder" if kind == "album" else "an artist folder"
        out = make_console(file=sys.stdout)
        print_error(
            f"--output points inside an existing TrackSplit library.\n"
            f"  '{output_dir}' is {label}; "
            f"the library root is '{interior_root}'.\n"
            f"Pass the library root instead:\n"
            f'  tracksplit "<input>" --output "{interior_root}"\n'
            f"TrackSplit creates the <artist>/<album> folders for you.",
            console=out,
        )
        raise typer.Exit(code=1)

    # Install signal handler for clean Ctrl+C
    is_main_thread = threading.current_thread() is threading.main_thread()
    original_handler = signal.getsignal(signal.SIGINT) if is_main_thread else None

    def _sigint_handler(_signum: int, _frame: object) -> None:
        _cancel_event.set()
        kill_active_processes()
        console.print("\n[yellow]Interrupted, stopping...[/yellow]")

    try:
        if is_main_thread:
            signal.signal(signal.SIGINT, _sigint_handler)

        if input_path.is_file():
            if not is_video_file(input_path):
                print_error(
                    f"Not a recognized video file: {input_path.name}",
                    console=console,
                )
                raise typer.Exit(code=1)

            _process_single_file(
                input_path,
                output_dir,
                force=force,
                dry_run=dry_run,
                output_format=output_format,
            )

        elif input_path.is_dir():
            _process_directory(
                input_path,
                output_dir,
                force=force,
                dry_run=dry_run,
                output_format=output_format,
                workers=workers,
                log_path=_log_path,
            )

        else:
            print_error(
                f"Input path is neither a file nor a directory: {input_path}",
                console=console,
            )
            raise typer.Exit(code=1)

    except KeyboardInterrupt:
        _cancel_event.set()
        kill_active_processes()
    finally:
        if is_main_thread and original_handler is not None:
            signal.signal(signal.SIGINT, original_handler)


def _make_stdio_encoding_safe() -> None:
    """Degrade unencodable output to '?' instead of crashing.

    When stdout/stderr is a pipe on Windows, Python encodes with the legacy
    ANSI codepage (e.g. cp1252) rather than UTF-8, so any glyph outside it
    (the update notice's old arrow, track titles with exotic characters)
    raised UnicodeEncodeError from deep inside a print and killed the
    command. Unattended scheduled runs always capture output through a
    pipe, so replacement characters are strictly better than a crash.
    """
    import contextlib

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(OSError, ValueError):
                reconfigure(errors="replace")


def run() -> None:
    """Entry point referenced in pyproject.toml."""
    _make_stdio_encoding_safe()
    try:
        app()
    finally:
        try:
            from tracksplit.update_check import refresh_update_cache

            refresh_update_cache()
        except BaseException:
            pass
