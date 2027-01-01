"""
Framework-free orchestration layer shared by the HTTP API (api/) and the
Streamlit UI (app.py, via api_client.py). Extracted from the previous
app.py::_run_preview / _background_import so both front ends drive the exact
same Einthusan -> Radarr pipeline.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests

from einthusan_dl import (
    EinthusanClient,
    RadarrClient,
    detect_extension,
    match_staged_import_items,
    movie_file_changed,
    safe_filename,
)

log = logging.getLogger("einthusan_dl.importer")

OnLog = Callable[[str, str], None]
OnProgress = Callable[[int, int], None]

EINTHUSAN_URL_RE = re.compile(
    r"^https?://(?:www\.)?einthusan\.tv/(?:premium/)?movie/watch/[^/?#]+/?(?:\?[^#]*)?(?:#.*)?$",
    re.IGNORECASE,
)


# ── Errors ────────────────────────────────────────────────────────────────

class ImporterError(Exception):
    """Base class for all importer failures. Always carries a stable `code`
    used by api/worker.py to populate a job's `error.code`."""
    code = "internal"


class ResolveError(ImporterError):
    code = "resolve_failed"


class RadarrUnavailableError(ImporterError):
    code = "radarr_unavailable"


class TmdbNotFoundError(ImporterError):
    code = "tmdb_not_found"


class DownloadError(ImporterError):
    code = "download_failed"


class DownloadCancelled(ImporterError):
    code = "cancelled"


class ImportFailedError(ImporterError):
    code = "import_failed"


# ── Data ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class TmdbCandidate:
    tmdb_id: int
    title: str
    year: int
    tmdb_url: str
    poster_url: str | None


@dataclass
class ResolvedMovie:
    einthusan_title: str
    einthusan_year: int
    einthusan_url: str
    video_url: str
    session: requests.Session
    candidates: list[TmdbCandidate]


def _log(on_log: OnLog | None, level: str, text: str) -> None:
    if on_log:
        on_log(level, text)
    getattr(log, level.lower(), log.info)(text)


def _poster_url(tmdb_result: dict) -> str | None:
    for image in tmdb_result.get("images", []) or []:
        if image.get("coverType") == "poster":
            return image.get("remoteUrl") or image.get("url")
    return None


def _to_candidate(tmdb_result: dict) -> TmdbCandidate:
    tmdb_id = tmdb_result["tmdbId"]
    return TmdbCandidate(
        tmdb_id=tmdb_id,
        title=tmdb_result["title"],
        year=tmdb_result.get("year", 0),
        tmdb_url=f"https://www.themoviedb.org/movie/{tmdb_id}",
        poster_url=_poster_url(tmdb_result),
    )


# ── Resolve ───────────────────────────────────────────────────────────────

def resolve_movie(cfg: dict, einthusan_url: str, *, on_log: OnLog | None = None) -> ResolvedMovie:
    """Log in to Einthusan, scrape the movie page, and look up TMDB candidates
    via Radarr. Raises ResolveError or RadarrUnavailableError on failure."""
    try:
        client = EinthusanClient(
            cfg["einthusan"]["username"],
            cfg["einthusan"]["password"],
            cfg["einthusan"]["cookies"],
        )
        client.login()
        movie_info = client.get_movie_info(einthusan_url)
    except Exception as exc:
        _log(on_log, "ERROR", f"Failed to resolve Einthusan movie: {exc}")
        raise ResolveError(str(exc)) from exc

    radarr = RadarrClient(cfg["radarr"]["url"], cfg["radarr"]["api_key"])
    try:
        results = radarr.lookup_movie(movie_info["title"], movie_info["year"])
    except Exception as exc:
        _log(on_log, "ERROR", f"Radarr TMDB lookup failed: {exc}")
        raise RadarrUnavailableError(str(exc)) from exc

    if not results:
        # Not fatal: the job still awaits verification so the user can supply a
        # TMDB id by hand (PATCH /jobs/{id}).
        _log(on_log, "WARNING",
             f"No TMDB results found for '{movie_info['title']}' ({movie_info['year']}) "
             "— a TMDB id must be chosen manually")

    candidates = [_to_candidate(r) for r in results[:5]]

    return ResolvedMovie(
        einthusan_title=movie_info["title"],
        einthusan_year=movie_info["year"],
        einthusan_url=einthusan_url,
        video_url=movie_info["video_url"],
        session=client.session,
        candidates=candidates,
    )


def lookup_tmdb_candidate(cfg: dict, tmdb_id: int) -> TmdbCandidate:
    """Resolve a user-supplied TMDB id to a candidate via Radarr.
    Raises TmdbNotFoundError (no such id) or RadarrUnavailableError."""
    radarr = RadarrClient(cfg["radarr"]["url"], cfg["radarr"]["api_key"])
    try:
        result = radarr.lookup_tmdb_id(tmdb_id)
    except Exception as exc:
        log.error(f"Radarr TMDB id lookup failed: {exc}")
        raise RadarrUnavailableError(str(exc)) from exc
    if result is None:
        raise TmdbNotFoundError(f"TMDB id {tmdb_id} was not found")
    return _to_candidate(result)


# ── Add / remove in Radarr ───────────────────────────────────────────────

def add_to_radarr(
    cfg: dict,
    candidate: TmdbCandidate,
    *,
    monitored: bool = False,
    on_log: OnLog | None = None,
) -> int:
    """Add (or reuse + tag) the given TMDB candidate in Radarr.
    Returns the Radarr movie ID. Defaults to unmonitored so no automatic
    search fires before the user has verified the match."""
    radarr = RadarrClient(cfg["radarr"]["url"], cfg["radarr"]["api_key"])
    try:
        tag_id = radarr.get_or_create_tag("einthusan")
        existing = radarr.get_existing_movie(candidate.tmdb_id)
        if existing:
            _log(on_log, "INFO", f"Movie already in Radarr (id={existing['id']}): {candidate.title}")
            radarr.update_movie_tags(existing, [tag_id])
            return existing["id"]

        _log(on_log, "INFO", f"Adding '{candidate.title} ({candidate.year})' to Radarr …")
        movie = radarr.add_movie(
            {"title": candidate.title, "year": candidate.year, "tmdbId": candidate.tmdb_id},
            cfg["radarr"]["root_folder"],
            cfg["radarr"]["quality_profile_id"],
            cfg["radarr"]["language_profile_id"],
            tags=[tag_id],
            monitored=monitored,
        )
        return movie["id"]
    except Exception as exc:
        _log(on_log, "ERROR", f"Failed to add movie to Radarr: {exc}")
        raise RadarrUnavailableError(str(exc)) from exc


def remove_from_radarr(
    cfg: dict,
    radarr_movie_id: int,
    *,
    delete_files: bool = False,
    on_log: OnLog | None = None,
) -> None:
    """Undo add_to_radarr — used when a job is cancelled/deleted before
    downloading (e.g. the user rejected all candidates)."""
    radarr = RadarrClient(cfg["radarr"]["url"], cfg["radarr"]["api_key"])
    try:
        radarr.delete_movie(radarr_movie_id, delete_files=delete_files)
        _log(on_log, "INFO", f"Removed movie id={radarr_movie_id} from Radarr")
    except Exception as exc:
        _log(on_log, "ERROR", f"Failed to remove movie from Radarr: {exc}")
        raise RadarrUnavailableError(str(exc)) from exc


# ── Download + import ────────────────────────────────────────────────────

_STAGING_PROBE_PREFIX = ".einthusan_write_check"


def _verify_staging_dir_writable(cfg: dict, *, on_log: OnLog | None) -> Path:
    """Fail fast, before any download traffic, if the staging directory
    isn't writable from THIS process.

    Downloads can take minutes; discovering a bad `STAGING_DIR_HOST` only
    after the file lands and Radarr's manual-import scan comes back empty
    wastes that whole download. This also logs the fully-resolved absolute
    path actually in use, since a shell-exported STAGING_DIR_HOST silently
    overrides whatever `.env` says (python-dotenv does not override
    already-set environment variables).
    """
    staging = Path(cfg["staging_host"]).resolve()
    _log(on_log, "INFO", f"Staging directory (resolved): {staging}")
    try:
        staging.mkdir(parents=True, exist_ok=True)
        # Unique per call: downloads can run in parallel, and a shared name lets
        # one download delete another's probe mid-check.
        probe = staging / f"{_STAGING_PROBE_PREFIX}_{uuid.uuid4().hex}"
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        raise DownloadError(
            f"Staging directory '{staging}' is not writable from this process: {exc}. "
            "Check STAGING_DIR_HOST (and any shell-exported STAGING_DIR_HOST, which "
            "silently overrides .env) — it must point at a folder THIS process can "
            "write to. If Radarr sees that same shared folder at a different mount "
            "path (its own container/host), set STAGING_DIR_RADARR separately so "
            "the manual-import call tells Radarr the right path."
        ) from exc
    _log(on_log, "INFO", f"Staging directory verified writable: {staging}")
    return staging


def run_download_and_import(
    cfg: dict,
    *,
    resolved: ResolvedMovie,
    candidate: TmdbCandidate,
    radarr_movie_id: int,
    on_progress: OnProgress | None = None,
    on_log: OnLog | None = None,
) -> Path:
    """Download the resolved video and hand it to Radarr's manual import.

    On a download failure that isn't a cancellation, re-resolves the
    Einthusan session once (the CDN-signed URL may have expired) and retries
    the download exactly once before giving up.
    """
    staging = _verify_staging_dir_writable(cfg, on_log=on_log)

    radarr = RadarrClient(cfg["radarr"]["url"], cfg["radarr"]["api_key"])

    # Flip monitored=True now that the user has verified the match.
    try:
        movie = radarr.get_existing_movie(candidate.tmdb_id)
        if movie and not movie.get("monitored"):
            movie["monitored"] = True
            radarr.update_movie(movie)
    except Exception as exc:
        _log(on_log, "WARNING", f"Could not set movie monitored: {exc}")

    _log(on_log, "INFO", "Waiting for Radarr to create the movie folder …")
    cmd_id = radarr.rescan_movie(radarr_movie_id)
    if cmd_id:
        radarr.wait_for_command(cmd_id, timeout=30)

    ext = detect_extension(resolved.video_url)
    filename = safe_filename(candidate.title, candidate.year, ext)
    dest_path = staging / filename

    if dest_path.exists():
        # download() resumes into an existing file, which would splice a stale
        # partial (possibly a different quality) onto this download.
        _log(on_log, "WARNING",
             f"Removing stale staging file from an earlier attempt: {dest_path} "
             f"({dest_path.stat().st_size / 1e6:.1f} MB)")
        dest_path.unlink()

    _log(on_log, "INFO", f"Downloading to: {dest_path}")
    _download_with_retry(cfg, resolved, dest_path, on_progress=on_progress, on_log=on_log)

    if not dest_path.exists():
        raise DownloadError(f"Download reported success but file is missing at {dest_path}")
    size_mb = dest_path.stat().st_size / 1e6
    _log(on_log, "INFO", f"Download complete: {dest_path} ({size_mb:.1f} MB)")

    _manual_import(cfg, radarr, radarr_movie_id, dest_path, on_log=on_log)

    return dest_path


def _download_with_retry(
    cfg: dict,
    resolved: ResolvedMovie,
    dest_path: Path,
    *,
    on_progress: OnProgress | None,
    on_log: OnLog | None,
) -> None:
    client = EinthusanClient.__new__(EinthusanClient)
    client.session = resolved.session
    try:
        client.download(resolved.video_url, dest_path, on_progress=on_progress)
        return
    except DownloadCancelled:
        raise
    except Exception as exc:
        _log(on_log, "WARNING", f"Download failed ({exc}); re-resolving Einthusan session and retrying once …")

    try:
        fresh = resolve_movie(cfg, resolved.einthusan_url, on_log=on_log)
    except ResolveError as re_exc:
        raise DownloadError(f"Download failed and re-resolve also failed: {re_exc}") from re_exc

    retry_client = EinthusanClient.__new__(EinthusanClient)
    retry_client.session = fresh.session

    # download() resumes into an existing file. If the retry resolved to a
    # different video (e.g. HD instead of UHD), appending would corrupt it.
    if urlparse(fresh.video_url).path != urlparse(resolved.video_url).path:
        _log(on_log, "WARNING", "Retry resolved to a different video file; restarting from zero")
        dest_path.unlink(missing_ok=True)

    try:
        retry_client.download(fresh.video_url, dest_path, on_progress=on_progress)
    except DownloadCancelled:
        raise
    except Exception as retry_exc:
        raise DownloadError(str(retry_exc)) from retry_exc


def _describe_movie_file(movie_file: dict) -> str:
    quality = (movie_file.get("quality") or {}).get("quality", {}).get("name", "unknown quality")
    size_mb = (movie_file.get("size") or 0) / 1e6
    return f"{quality}, {size_mb:.0f} MB"


def _snapshot_movie_file(radarr: RadarrClient, radarr_movie_id: int, on_log: OnLog | None) -> dict | None:
    """Radarr's current movie file, taken before importing so the result can be
    compared afterwards. None if there is none (or it can't be read)."""
    try:
        return radarr.get_movie_file(radarr_movie_id)
    except Exception as exc:
        _log(on_log, "WARNING",
             f"Could not read the movie's current file from Radarr ({exc}); "
             "the import will only be checked for a file existing")
        return None


def _confirm_import_landed(
    radarr: RadarrClient,
    radarr_movie_id: int,
    file_before: dict | None,
    staging_radarr: str,
    on_log: OnLog | None,
) -> None:
    """Raise ImportFailedError unless Radarr's movie file was added or replaced.

    ManualImport can report success while Radarr silently rejected the file,
    and `hasFile` alone can't detect that once an older file exists.
    """
    try:
        file_after = radarr.get_movie_file(radarr_movie_id)
    except Exception as exc:
        raise ImportFailedError(f"Could not confirm the import with Radarr: {exc}") from exc

    if movie_file_changed(file_before, file_after):
        _log(on_log, "INFO", f"Import confirmed — Radarr now has {_describe_movie_file(file_after)} ✓")
        return

    if file_before is None:
        raise ImportFailedError(
            "Radarr's ManualImport command completed but the movie still has no "
            f"file. The file may remain in '{staging_radarr}' — check Radarr's logs "
            "(Activity → Events) for the rejection reason."
        )
    raise ImportFailedError(
        f"Radarr kept its previous file ({_describe_movie_file(file_before)}) and did not "
        f"replace it with the new download. The new file may remain in '{staging_radarr}'. "
        "Check Activity → Events for the reason — most likely the movie's quality profile "
        "doesn't allow upgrades, or doesn't include the new file's quality."
    )


def _manual_import(cfg: dict, radarr: RadarrClient, radarr_movie_id: int, dest_path: Path, *, on_log: OnLog | None) -> None:
    staging_radarr = cfg.get("staging_radarr") or cfg["staging_host"]
    radarr_file_path = str(Path(staging_radarr) / dest_path.name)
    file_before = _snapshot_movie_file(radarr, radarr_movie_id, on_log)
    try:
        tamil_lang_id = radarr.get_language_id("Tamil")

        local_exists = dest_path.exists()
        local_size_mb = dest_path.stat().st_size / 1e6 if local_exists else 0.0
        _log(
            on_log, "INFO",
            f"Asking Radarr to analyse the staging folder ({staging_radarr}) — "
            f"local file exists on this process: {local_exists} ({local_size_mb:.1f} MB)",
        )
        import_items = radarr.manual_import_analyze(staging_radarr)
        matching = match_staged_import_items(import_items, staging_radarr, dest_path.name)

        if not matching:
            all_paths = [i.get("path", "") for i in import_items]
            hint = (
                "The file exists on this process's filesystem but Radarr's scan of "
                f"'{staging_radarr}' returned no files at all — check that STAGING_DIR_RADARR "
                "is the exact path Radarr itself sees for this folder (it can differ from "
                "STAGING_DIR_HOST when Radarr runs in its own container/host with a "
                "different mount point for the same shared folder)."
                if local_exists and not all_paths
                else "Radarr saw files in the folder but none matched this filename — check "
                "for a stale/partial file or a filename mismatch."
                if local_exists
                else "The file does not even exist on this process's filesystem — the download "
                "likely wrote to a different path than STAGING_DIR_HOST resolves to here."
            )
            raise ImportFailedError(
                f"Radarr could not see '{dest_path.name}' in the staging folder. "
                f"Files Radarr did see: {all_paths or 'none'}. {hint}"
            )

        import_cmd_id = radarr.manual_import_approve(
            matching,
            language_id=tamil_lang_id,
            language_name="Tamil",
            release_group="einthusan",
            movie_id=radarr_movie_id,
        )
        if not import_cmd_id:
            raise ImportFailedError(
                "Radarr accepted the request but queued no ManualImport command, "
                "so nothing was imported."
            )
        _log(on_log, "INFO", f"ManualImport command {import_cmd_id} queued — waiting for it …")
        if not radarr.wait_for_command(import_cmd_id, timeout=180):
            raise ImportFailedError(
                f"Radarr's ManualImport command {import_cmd_id} did not complete successfully."
            )

        cmd_id = radarr.rescan_movie(radarr_movie_id)
        if cmd_id:
            radarr.wait_for_command(cmd_id, timeout=60)

        _confirm_import_landed(radarr, radarr_movie_id, file_before, staging_radarr, on_log)
    except ImportFailedError:
        raise
    except Exception as imp_exc:
        _log(on_log, "WARNING", f"Manual import API failed ({imp_exc}). Falling back to DownloadedMoviesScan …")
        try:
            radarr.downloaded_movies_scan(radarr_file_path)
            cmd_id = radarr.rescan_movie(radarr_movie_id)
            if cmd_id:
                radarr.wait_for_command(cmd_id, timeout=60)
        except Exception as scan_exc:
            raise ImportFailedError(f"Both manual import and DownloadedMoviesScan failed: {scan_exc}") from scan_exc
        _confirm_import_landed(radarr, radarr_movie_id, file_before, staging_radarr, on_log)
