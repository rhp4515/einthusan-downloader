"""
Tests for importer.py — the framework-free orchestration layer shared by
api/worker.py and (via the API) app.py.

Mocks EinthusanClient and RadarrClient so no network calls are made, following
the same pattern as tests/test_radarr_import.py.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import importer
from importer import (
    DownloadError,
    ImportFailedError,
    ResolveError,
    ResolvedMovie,
    TmdbCandidate,
    TmdbNotFoundError,
    lookup_tmdb_candidate,
    resolve_movie,
    run_download_and_import,
)

CFG = {
    "einthusan": {"username": "u", "password": "p", "cookies": "", "base_url": "https://einthusan.tv"},
    "radarr": {
        "url": "http://localhost:7878",
        "api_key": "testapikey",
        "root_folder": "/data/media/movies",
        "quality_profile_id": 1,
        "language_profile_id": 1,
    },
    "staging_host": "/data/media/manual_imports",
}

TMDB_LOOKUP_RESULTS = [
    {
        "tmdbId": 111,
        "title": "Sabdham",
        "year": 2025,
        "images": [{"coverType": "poster", "remoteUrl": "https://image.tmdb.org/poster111.jpg"}],
    },
    {
        "tmdbId": 222,
        "title": "Sabdham (Alt)",
        "year": 2025,
        "images": [],
    },
]


def _fake_einthusan_client(monkeypatch, movie_info: dict | None = None, login_error: Exception | None = None):
    fake_session = MagicMock()
    fake_client = MagicMock()
    fake_client.session = fake_session
    if login_error:
        fake_client.login.side_effect = login_error
    else:
        fake_client.login.return_value = None
    fake_client.get_movie_info.return_value = movie_info or {
        "title": "Sabdham",
        "year": 2025,
        "language": "Tamil",
        "video_url": "https://cdn1.einthusan.io/movie.mp4",
        "page_url": "https://einthusan.tv/movie/watch/abc123/",
    }
    monkeypatch.setattr(importer, "EinthusanClient", MagicMock(return_value=fake_client))
    return fake_client


def _fake_radarr_client(monkeypatch, lookup_results: list[dict] | None = None, lookup_error: Exception | None = None):
    fake_radarr = MagicMock()
    if lookup_error:
        fake_radarr.lookup_movie.side_effect = lookup_error
    else:
        fake_radarr.lookup_movie.return_value = lookup_results if lookup_results is not None else TMDB_LOOKUP_RESULTS
    monkeypatch.setattr(importer, "RadarrClient", MagicMock(return_value=fake_radarr))
    return fake_radarr


class TestEinthusanUrlRegex:
    @pytest.mark.parametrize("url", [
        "https://einthusan.tv/movie/watch/abc123/",
        "http://einthusan.tv/movie/watch/abc123",
        "https://www.einthusan.tv/premium/movie/watch/abc123/",
        "https://einthusan.tv/premium/movie/watch/4QmG/?lang=tamil",
        "https://einthusan.tv/movie/watch/abc123/?lang=hindi",
    ])
    def test_accepts_valid_movie_urls(self, url):
        assert importer.EINTHUSAN_URL_RE.match(url)

    @pytest.mark.parametrize("url", [
        "https://example.com/movie/watch/abc123/",
        "not a url",
        "https://einthusan.tv/",
    ])
    def test_rejects_invalid_urls(self, url):
        assert not importer.EINTHUSAN_URL_RE.match(url)


class TestResolveMovie:
    def test_returns_resolved_movie_with_candidates(self, monkeypatch):
        fake_client = _fake_einthusan_client(monkeypatch)
        _fake_radarr_client(monkeypatch)

        result = resolve_movie(CFG, "https://einthusan.tv/movie/watch/abc123/")

        assert isinstance(result, ResolvedMovie)
        assert result.einthusan_title == "Sabdham"
        assert result.einthusan_year == 2025
        assert result.video_url == "https://cdn1.einthusan.io/movie.mp4"
        assert result.session is fake_client.session
        assert len(result.candidates) == 2
        assert result.candidates[0] == TmdbCandidate(
            tmdb_id=111,
            title="Sabdham",
            year=2025,
            tmdb_url="https://www.themoviedb.org/movie/111",
            poster_url="https://image.tmdb.org/poster111.jpg",
        )
        assert result.candidates[1].poster_url is None

    def test_raises_resolve_error_on_login_failure(self, monkeypatch):
        _fake_einthusan_client(monkeypatch, login_error=RuntimeError("bad credentials"))
        _fake_radarr_client(monkeypatch)

        with pytest.raises(ResolveError):
            resolve_movie(CFG, "https://einthusan.tv/movie/watch/abc123/")

    def test_returns_empty_candidates_when_no_tmdb_results(self, monkeypatch):
        # A failed title search must not kill the job: the user can still
        # supply a TMDB id by hand while the job awaits verification.
        _fake_einthusan_client(monkeypatch)
        _fake_radarr_client(monkeypatch, lookup_results=[])
        logs = []

        result = resolve_movie(CFG, "https://einthusan.tv/movie/watch/abc123/",
                               on_log=lambda lvl, txt: logs.append((lvl, txt)))

        assert result.candidates == []
        assert result.video_url == "https://cdn1.einthusan.io/movie.mp4"
        assert any("No TMDB results" in txt for _lvl, txt in logs)

    def test_raises_radarr_unavailable_on_lookup_failure(self, monkeypatch):
        _fake_einthusan_client(monkeypatch)
        _fake_radarr_client(monkeypatch, lookup_error=RuntimeError("connection refused"))

        with pytest.raises(importer.RadarrUnavailableError):
            resolve_movie(CFG, "https://einthusan.tv/movie/watch/abc123/")

    def test_calls_on_log_callback(self, monkeypatch):
        _fake_einthusan_client(monkeypatch)
        _fake_radarr_client(monkeypatch)
        logs = []

        resolve_movie(CFG, "https://einthusan.tv/movie/watch/abc123/", on_log=lambda lvl, txt: logs.append((lvl, txt)))

        assert logs == []  # happy path logs nothing at this stage; failure paths do (see below)

    def test_on_log_called_on_failure(self, monkeypatch):
        _fake_einthusan_client(monkeypatch, login_error=RuntimeError("bad credentials"))
        _fake_radarr_client(monkeypatch)
        logs = []

        with pytest.raises(ResolveError):
            resolve_movie(CFG, "https://einthusan.tv/movie/watch/abc123/", on_log=lambda lvl, txt: logs.append((lvl, txt)))

        assert any(lvl == "ERROR" for lvl, _ in logs)


SABDHAM_CANDIDATE = TmdbCandidate(
    tmdb_id=111,
    title="Sabdham",
    year=2025,
    tmdb_url="https://www.themoviedb.org/movie/111",
    poster_url=None,
)


class TestAddToRadarr:
    def test_adds_new_movie_unmonitored_by_default(self, monkeypatch):
        from importer import add_to_radarr
        fake_radarr = MagicMock()
        fake_radarr.get_or_create_tag.return_value = 5
        fake_radarr.get_existing_movie.return_value = None
        fake_radarr.add_movie.return_value = {"id": 42}
        monkeypatch.setattr(importer, "RadarrClient", MagicMock(return_value=fake_radarr))

        movie_id = add_to_radarr(CFG, SABDHAM_CANDIDATE)

        assert movie_id == 42
        fake_radarr.add_movie.assert_called_once()
        _, kwargs = fake_radarr.add_movie.call_args
        assert kwargs["monitored"] is False
        assert kwargs["tags"] == [5]

    def test_can_add_monitored_when_requested(self, monkeypatch):
        from importer import add_to_radarr
        fake_radarr = MagicMock()
        fake_radarr.get_or_create_tag.return_value = 5
        fake_radarr.get_existing_movie.return_value = None
        fake_radarr.add_movie.return_value = {"id": 42}
        monkeypatch.setattr(importer, "RadarrClient", MagicMock(return_value=fake_radarr))

        add_to_radarr(CFG, SABDHAM_CANDIDATE, monitored=True)

        _, kwargs = fake_radarr.add_movie.call_args
        assert kwargs["monitored"] is True

    def test_reuses_existing_movie_and_tags_it(self, monkeypatch):
        from importer import add_to_radarr
        fake_radarr = MagicMock()
        fake_radarr.get_or_create_tag.return_value = 5
        fake_radarr.get_existing_movie.return_value = {"id": 99, "tags": []}
        monkeypatch.setattr(importer, "RadarrClient", MagicMock(return_value=fake_radarr))

        movie_id = add_to_radarr(CFG, SABDHAM_CANDIDATE)

        assert movie_id == 99
        fake_radarr.add_movie.assert_not_called()
        fake_radarr.update_movie_tags.assert_called_once_with({"id": 99, "tags": []}, [5])

    def test_raises_radarr_unavailable_on_failure(self, monkeypatch):
        from importer import add_to_radarr
        fake_radarr = MagicMock()
        fake_radarr.get_or_create_tag.side_effect = RuntimeError("connection refused")
        monkeypatch.setattr(importer, "RadarrClient", MagicMock(return_value=fake_radarr))

        with pytest.raises(importer.RadarrUnavailableError):
            add_to_radarr(CFG, SABDHAM_CANDIDATE)


class TestRemoveFromRadarr:
    def test_deletes_movie_without_files_by_default(self, monkeypatch):
        from importer import remove_from_radarr
        fake_radarr = MagicMock()
        monkeypatch.setattr(importer, "RadarrClient", MagicMock(return_value=fake_radarr))

        remove_from_radarr(CFG, 42)

        fake_radarr.delete_movie.assert_called_once_with(42, delete_files=False)

    def test_deletes_movie_with_files_when_requested(self, monkeypatch):
        from importer import remove_from_radarr
        fake_radarr = MagicMock()
        monkeypatch.setattr(importer, "RadarrClient", MagicMock(return_value=fake_radarr))

        remove_from_radarr(CFG, 42, delete_files=True)

        fake_radarr.delete_movie.assert_called_once_with(42, delete_files=True)

    def test_raises_radarr_unavailable_on_failure(self, monkeypatch):
        from importer import remove_from_radarr
        fake_radarr = MagicMock()
        fake_radarr.delete_movie.side_effect = RuntimeError("connection refused")
        monkeypatch.setattr(importer, "RadarrClient", MagicMock(return_value=fake_radarr))

        with pytest.raises(importer.RadarrUnavailableError):
            remove_from_radarr(CFG, 42)


def _resolved_movie(session=None):
    return ResolvedMovie(
        einthusan_title="Sabdham",
        einthusan_year=2025,
        einthusan_url="https://einthusan.tv/movie/watch/abc123/",
        video_url="https://cdn1.einthusan.io/movie.mp4",
        session=session or MagicMock(),
        candidates=[SABDHAM_CANDIDATE],
    )


class _ImportHarness:
    """
    Uses pytest's `tmp_path` (a real, unique, auto-cleaned temp directory per
    test) as the staging host instead of the fake CFG['staging_host']
    ('/data/media/manual_imports', which doesn't exist on a dev machine).
    This lets `run_download_and_import`'s real staging-directory preflight
    check and post-download existence check run for real against a real
    writable directory, rather than needing to be mocked out — the fake
    EinthusanClient's `download()` actually writes a small file to
    `dest_path` so those real filesystem checks have something to find.
    """

    def _cfg(self, tmp_path):
        return {**CFG, "staging_host": str(tmp_path)}

    NO_FILE = None
    OLD_FILE = {"id": 1, "size": 500_000_000, "path": "/movies/Sabdham (2025)/Sabdham (2025).mp4",
                "quality": {"quality": {"name": "SDTV"}}}
    NEW_FILE = {"id": 2, "size": 4_000_000_000, "path": "/movies/Sabdham (2025)/Sabdham (2025).mp4",
                "quality": {"quality": {"name": "HDTV-2160p"}}}

    def _fake_radarr(self, monkeypatch, cfg, *, existing_movie=None, import_items=None,
                     file_before=NO_FILE, file_after=NEW_FILE):
        fake_radarr = MagicMock()
        # First call = snapshot before the import, second = check after it.
        fake_radarr.get_movie_file.side_effect = [file_before, file_after]
        fake_radarr.get_existing_movie.return_value = existing_movie or {"id": 42, "monitored": False, "tmdbId": 111}
        fake_radarr.rescan_movie.return_value = 1
        fake_radarr.wait_for_command.return_value = True
        fake_radarr.get_language_id.return_value = 11
        default_path = str(Path(cfg["staging_host"]) / "Sabdham (2025).mp4")
        fake_radarr.manual_import_analyze.return_value = (
            import_items if import_items is not None else [{"id": 9, "path": default_path, "movie": {"id": 42}, "quality": {}}]
        )
        monkeypatch.setattr(importer, "RadarrClient", MagicMock(return_value=fake_radarr))
        return fake_radarr

    def _fake_einthusan_new(self, monkeypatch, download_side_effect=None):
        fake_client = MagicMock()

        def _default_download(video_url, dest_path, on_progress=None):
            Path(dest_path).write_bytes(b"fake video content")
            return Path(dest_path)

        fake_client.download.side_effect = download_side_effect if download_side_effect is not None else _default_download
        monkeypatch.setattr(
            importer.EinthusanClient, "__new__", MagicMock(return_value=fake_client)
        )
        return fake_client


class TestRunDownloadAndImport(_ImportHarness):
    def test_happy_path_downloads_and_imports(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        fake_radarr = self._fake_radarr(monkeypatch, cfg)
        fake_client = self._fake_einthusan_new(monkeypatch)

        dest = run_download_and_import(
            cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42,
        )

        assert dest.name == "Sabdham (2025).mp4"
        assert dest.exists()
        fake_client.download.assert_called_once()
        fake_radarr.manual_import_approve.assert_called_once()

    def test_flips_monitored_true_before_downloading(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        fake_radarr = self._fake_radarr(monkeypatch, cfg, existing_movie={"id": 42, "monitored": False, "tmdbId": 111})
        self._fake_einthusan_new(monkeypatch)

        run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        fake_radarr.update_movie.assert_called_once()
        sent_movie = fake_radarr.update_movie.call_args[0][0]
        assert sent_movie["monitored"] is True

    def test_does_not_repatch_if_already_monitored(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        fake_radarr = self._fake_radarr(monkeypatch, cfg, existing_movie={"id": 42, "monitored": True, "tmdbId": 111})
        self._fake_einthusan_new(monkeypatch)

        run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        fake_radarr.update_movie.assert_not_called()

    def test_raises_import_failed_when_no_match(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        self._fake_radarr(monkeypatch, cfg, import_items=[])
        self._fake_einthusan_new(monkeypatch)

        with pytest.raises(ImportFailedError):
            run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

    def test_uses_staging_radarr_for_manual_import_when_set(self, monkeypatch, tmp_path):
        # STAGING_DIR_RADARR is the path Radarr itself sees, which can differ
        # from staging_host (this process's own path) when Radarr runs in a
        # separate container/host mounting the same shared folder elsewhere.
        cfg = {**self._cfg(tmp_path), "staging_radarr": "/radarr-side/manual_imports"}
        radarr_side_path = "/radarr-side/manual_imports/Sabdham (2025).mp4"
        fake_radarr = self._fake_radarr(
            monkeypatch, cfg,
            import_items=[{"id": 9, "path": radarr_side_path, "movie": {"id": 42}, "quality": {}}],
        )
        self._fake_einthusan_new(monkeypatch)

        run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        fake_radarr.manual_import_analyze.assert_called_once_with("/radarr-side/manual_imports")
        fake_radarr.manual_import_approve.assert_called_once()

    def test_falls_back_to_downloaded_movies_scan_using_staging_radarr_path(self, monkeypatch, tmp_path):
        cfg = {**self._cfg(tmp_path), "staging_radarr": "/radarr-side/manual_imports"}
        fake_radarr = self._fake_radarr(
            monkeypatch, cfg,
            import_items=[{"id": 9, "path": "/radarr-side/manual_imports/Sabdham (2025).mp4", "movie": {"id": 42}, "quality": {}}],
        )
        fake_radarr.manual_import_approve.side_effect = RuntimeError("Radarr 500")
        self._fake_einthusan_new(monkeypatch)

        run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        fake_radarr.downloaded_movies_scan.assert_called_once_with("/radarr-side/manual_imports/Sabdham (2025).mp4")

    def test_retries_download_once_with_fresh_session_on_failure(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        fake_radarr = self._fake_radarr(monkeypatch, cfg)
        fresh_resolved = _resolved_movie()
        monkeypatch.setattr(importer, "resolve_movie", MagicMock(return_value=fresh_resolved))

        call_count = {"n": 0}

        def flaky_download(video_url, dest_path, on_progress=None):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("403 Forbidden")
            Path(dest_path).write_bytes(b"fake video content")
            return Path(dest_path)

        self._fake_einthusan_new(monkeypatch, download_side_effect=flaky_download)

        dest = run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        assert call_count["n"] == 2
        assert dest.name == "Sabdham (2025).mp4"
        assert dest.exists()

    def test_raises_download_error_when_retry_also_fails(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        self._fake_radarr(monkeypatch, cfg)
        monkeypatch.setattr(importer, "resolve_movie", MagicMock(return_value=_resolved_movie()))
        self._fake_einthusan_new(monkeypatch, download_side_effect=RuntimeError("403 Forbidden"))

        with pytest.raises(DownloadError):
            run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

    def test_propagates_download_cancelled_without_retry(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        self._fake_radarr(monkeypatch, cfg)
        resolve_spy = MagicMock()
        monkeypatch.setattr(importer, "resolve_movie", resolve_spy)
        self._fake_einthusan_new(monkeypatch, download_side_effect=importer.DownloadCancelled("stopped"))

        with pytest.raises(importer.DownloadCancelled):
            run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        resolve_spy.assert_not_called()

    def test_falls_back_to_downloaded_movies_scan_when_approve_fails(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        fake_radarr = self._fake_radarr(monkeypatch, cfg)
        fake_radarr.manual_import_approve.side_effect = RuntimeError("Radarr 500")
        self._fake_einthusan_new(monkeypatch)

        run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        expected_path = str(Path(cfg["staging_host"]) / "Sabdham (2025).mp4")
        fake_radarr.downloaded_movies_scan.assert_called_once_with(expected_path)

    def test_raises_download_error_when_staging_dir_not_writable(self, monkeypatch, tmp_path):
        # Point at a file (not a directory) so mkdir/write both fail —
        # deterministic, no root-permission dependency across platforms.
        blocked = tmp_path / "not_a_directory"
        blocked.write_text("occupied")
        cfg = {**CFG, "staging_host": str(blocked / "nested")}
        self._fake_radarr(monkeypatch, cfg)
        self._fake_einthusan_new(monkeypatch)

        with pytest.raises(DownloadError, match="not writable"):
            run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)


class TestVerifyStagingDirWritable:
    def test_creates_missing_directory_and_returns_resolved_path(self, tmp_path):
        target = tmp_path / "nested" / "staging"
        cfg = {"staging_host": str(target)}

        result = importer._verify_staging_dir_writable(cfg, on_log=None)

        assert result == target.resolve()
        assert target.is_dir()

    def test_leaves_no_probe_file_behind(self, tmp_path):
        cfg = {"staging_host": str(tmp_path)}

        importer._verify_staging_dir_writable(cfg, on_log=None)

        assert list(tmp_path.iterdir()) == []

    def test_calls_on_log_with_info_messages(self, tmp_path):
        cfg = {"staging_host": str(tmp_path)}
        logs = []

        importer._verify_staging_dir_writable(cfg, on_log=lambda lvl, txt: logs.append((lvl, txt)))

        assert all(lvl == "INFO" for lvl, _ in logs)
        assert any("writable" in txt for _, txt in logs)

    def test_raises_download_error_when_path_is_a_file_not_a_directory(self, tmp_path):
        blocked = tmp_path / "occupied"
        blocked.write_text("not a directory")
        cfg = {"staging_host": str(blocked)}

        with pytest.raises(DownloadError, match="not writable"):
            importer._verify_staging_dir_writable(cfg, on_log=None)


class TestLookupTmdbCandidate:
    def test_returns_candidate_for_known_tmdb_id(self, monkeypatch):
        fake = _fake_radarr_client(monkeypatch)
        fake.lookup_tmdb_id.return_value = TMDB_LOOKUP_RESULTS[0]

        candidate = lookup_tmdb_candidate(CFG, 111)

        fake.lookup_tmdb_id.assert_called_once_with(111)
        assert candidate == TmdbCandidate(
            tmdb_id=111, title="Sabdham", year=2025,
            tmdb_url="https://www.themoviedb.org/movie/111",
            poster_url="https://image.tmdb.org/poster111.jpg",
        )

    def test_raises_tmdb_not_found_when_radarr_has_no_match(self, monkeypatch):
        fake = _fake_radarr_client(monkeypatch)
        fake.lookup_tmdb_id.return_value = None

        with pytest.raises(TmdbNotFoundError) as exc:
            lookup_tmdb_candidate(CFG, 999)

        assert exc.value.code == "tmdb_not_found"

    def test_raises_radarr_unavailable_when_radarr_errors(self, monkeypatch):
        fake = _fake_radarr_client(monkeypatch)
        fake.lookup_tmdb_id.side_effect = RuntimeError("connection refused")

        with pytest.raises(importer.RadarrUnavailableError):
            lookup_tmdb_candidate(CFG, 111)


class TestStagingProbeIsSafeUnderConcurrency:
    def test_parallel_downloads_do_not_trip_over_each_others_write_probe(self, tmp_path):
        import threading
        errors = []
        start = threading.Barrier(8)

        def check():
            start.wait()
            try:
                for _ in range(25):
                    importer._verify_staging_dir_writable({"staging_host": str(tmp_path)}, on_log=None)
            except Exception as exc:  # noqa: BLE001 - the test reports whatever escapes
                errors.append(exc)

        threads = [threading.Thread(target=check) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]

        assert errors == []
        assert list(tmp_path.iterdir()) == []  # every probe file cleaned up


class TestImportVerification(_ImportHarness):
    """The import must be judged by whether Radarr's movie file CHANGED, not by
    hasFile — on a re-download the old file already makes hasFile true."""

    def test_imports_the_staged_file_not_a_same_named_library_file(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        staged = {"id": 9, "path": str(tmp_path / "Sabdham (2025).mp4"), "movie": {"id": 42}, "quality": {}}
        library = {"id": 8, "path": "/data/media/movies/Sabdham (2025)/Sabdham (2025).mp4", "movie": {"id": 42}, "quality": {}}
        fake_radarr = self._fake_radarr(monkeypatch, cfg, import_items=[library, staged],
                                        file_before=self.OLD_FILE, file_after=self.NEW_FILE)
        self._fake_einthusan_new(monkeypatch)

        run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        approved = fake_radarr.manual_import_approve.call_args.args[0]
        assert approved == [staged]

    def test_fails_loudly_when_radarr_only_sees_the_library_file(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        library = {"id": 8, "path": "/data/media/movies/Sabdham (2025)/Sabdham (2025).mp4", "movie": {"id": 42}, "quality": {}}
        fake_radarr = self._fake_radarr(monkeypatch, cfg, import_items=[library],
                                        file_before=self.OLD_FILE, file_after=self.OLD_FILE)
        self._fake_einthusan_new(monkeypatch)

        with pytest.raises(ImportFailedError, match="could not see"):
            run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        fake_radarr.manual_import_approve.assert_not_called()

    def test_first_import_succeeds_when_file_appears(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        self._fake_radarr(monkeypatch, cfg, file_before=self.NO_FILE, file_after=self.NEW_FILE)
        self._fake_einthusan_new(monkeypatch)

        run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

    def test_first_import_fails_when_no_file_appears(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        self._fake_radarr(monkeypatch, cfg, file_before=self.NO_FILE, file_after=self.NO_FILE)
        self._fake_einthusan_new(monkeypatch)

        with pytest.raises(ImportFailedError, match="no file"):
            run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

    def test_reimport_succeeds_when_radarr_replaces_the_file(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        self._fake_radarr(monkeypatch, cfg, file_before=self.OLD_FILE, file_after=self.NEW_FILE)
        self._fake_einthusan_new(monkeypatch)
        logs = []

        run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE,
                                radarr_movie_id=42, on_log=lambda lvl, txt: logs.append(txt))

        assert any("HDTV-2160p" in t for t in logs)  # the new quality is reported

    def test_reimport_fails_when_radarr_keeps_the_old_file(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        self._fake_radarr(monkeypatch, cfg, file_before=self.OLD_FILE, file_after=self.OLD_FILE)
        self._fake_einthusan_new(monkeypatch)

        with pytest.raises(ImportFailedError) as exc:
            run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        message = str(exc.value)
        assert "previous file" in message and "SDTV" in message  # names what Radarr kept
        assert "upgrade" in message  # points at the quality profile

    def test_unreadable_snapshot_falls_back_to_file_exists_check(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        fake_radarr = self._fake_radarr(monkeypatch, cfg)
        fake_radarr.get_movie_file.side_effect = [RuntimeError("Radarr blip"), self.NEW_FILE]
        self._fake_einthusan_new(monkeypatch)

        run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

    def test_fallback_scan_path_is_also_verified(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        fake_radarr = self._fake_radarr(monkeypatch, cfg, file_before=self.OLD_FILE, file_after=self.OLD_FILE)
        fake_radarr.manual_import_approve.side_effect = RuntimeError("Radarr 500")
        self._fake_einthusan_new(monkeypatch)

        with pytest.raises(ImportFailedError, match="previous file"):
            run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

    def test_removes_stale_staging_file_before_downloading(self, monkeypatch, tmp_path):
        cfg = self._cfg(tmp_path)
        self._fake_radarr(monkeypatch, cfg)
        stale = tmp_path / "Sabdham (2025).mp4"
        stale.write_bytes(b"partial download from a previous attempt")
        seen = {}

        def download(video_url, dest_path, on_progress=None):
            seen["existed_at_download"] = Path(dest_path).exists()
            Path(dest_path).write_bytes(b"fresh")
            return Path(dest_path)

        self._fake_einthusan_new(monkeypatch, download_side_effect=download)

        run_download_and_import(cfg, resolved=_resolved_movie(), candidate=SABDHAM_CANDIDATE, radarr_movie_id=42)

        assert seen["existed_at_download"] is False
        assert stale.read_bytes() == b"fresh"
