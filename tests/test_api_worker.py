import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import importer
from api.jobs import JobStore, Progress
from api import worker

CFG = {"radarr": {"url": "http://localhost:7878", "api_key": "k"}, "staging_host": "/staging"}


def _candidate(tmdb_id=111):
    return importer.TmdbCandidate(tmdb_id=tmdb_id, title="Sabdham", year=2025, tmdb_url="https://tmdb/111", poster_url=None)


class TestRunResolve:
    def test_success_sets_awaiting_verification_with_candidates(self, monkeypatch):
        store = JobStore()
        job = store.create("https://einthusan.tv/movie/watch/abc/")
        resolved = importer.ResolvedMovie(
            einthusan_title="Sabdham", einthusan_year=2025, einthusan_url=job.einthusan_url,
            video_url="https://cdn/movie.mp4", session=MagicMock(), candidates=[_candidate()],
        )
        monkeypatch.setattr(importer, "resolve_movie", MagicMock(return_value=resolved))

        worker._run_resolve(store, CFG, job.id)

        updated = store.get(job.id)
        assert updated.state == "awaiting_verification"
        assert updated.candidates == [_candidate()]
        assert updated.selected_tmdb_id == 111

    def test_resolve_error_sets_resolve_failed_with_code(self, monkeypatch):
        store = JobStore()
        job = store.create("https://einthusan.tv/movie/watch/abc/")
        monkeypatch.setattr(importer, "resolve_movie", MagicMock(side_effect=importer.ResolveError("no results")))

        worker._run_resolve(store, CFG, job.id)

        updated = store.get(job.id)
        assert updated.state == "resolve_failed"
        assert updated.error == {"code": "resolve_failed", "message": "no results"}

    def test_unexpected_exception_also_sets_resolve_failed(self, monkeypatch):
        store = JobStore()
        job = store.create("https://einthusan.tv/movie/watch/abc/")
        monkeypatch.setattr(importer, "resolve_movie", MagicMock(side_effect=RuntimeError("boom")))

        worker._run_resolve(store, CFG, job.id)

        updated = store.get(job.id)
        assert updated.state == "resolve_failed"
        assert updated.error["code"] == "internal"


class TestRunDownload:
    def _job_ready_for_download(self, store):
        job = store.create("https://einthusan.tv/movie/watch/abc/")
        resolved = importer.ResolvedMovie(
            einthusan_title="Sabdham", einthusan_year=2025, einthusan_url=job.einthusan_url,
            video_url="https://cdn/movie.mp4", session=MagicMock(), candidates=[_candidate()],
        )
        store.update(job.id, state="awaiting_verification", candidates=[_candidate()],
                     selected_tmdb_id=111, resolved=resolved, radarr_movie_id=42)
        return job.id

    def test_success_sets_done_with_result(self, monkeypatch):
        store = JobStore()
        job_id = self._job_ready_for_download(store)
        monkeypatch.setattr(importer, "run_download_and_import", MagicMock(return_value=Path("/staging/Sabdham (2025).mp4")))

        worker._run_download(store, CFG, job_id)

        updated = store.get(job_id)
        assert updated.state == "done"
        assert updated.result == {"file": "/staging/Sabdham (2025).mp4", "radarr_movie_id": 42, "tmdb_id": 111}

    def test_importer_error_sets_error_state_with_code(self, monkeypatch):
        store = JobStore()
        job_id = self._job_ready_for_download(store)
        monkeypatch.setattr(importer, "run_download_and_import", MagicMock(side_effect=importer.DownloadError("timed out")))

        worker._run_download(store, CFG, job_id)

        updated = store.get(job_id)
        assert updated.state == "error"
        assert updated.error == {"code": "download_failed", "message": "timed out"}

    def test_cancelled_sets_error_with_cancelled_code(self, monkeypatch):
        store = JobStore()
        job_id = self._job_ready_for_download(store)
        monkeypatch.setattr(importer, "run_download_and_import", MagicMock(side_effect=importer.DownloadCancelled("stopped")))

        worker._run_download(store, CFG, job_id)

        updated = store.get(job_id)
        assert updated.state == "error"
        assert updated.error["code"] == "cancelled"

    def test_progress_callback_updates_progress_and_flips_to_importing_at_100_percent(self):
        store = JobStore()
        job_id = self._job_ready_for_download(store)
        cb = worker._make_progress_callback(store, job_id)

        cb(50, 100)
        mid = store.get(job_id)
        assert mid.progress.total_bytes == 100
        assert mid.state == "downloading"

        cb(100, 100)
        after = store.get(job_id)
        assert after.state == "importing"

    def test_progress_callback_first_sample_reports_no_speed_or_eta_then_second_sample_computes_real_values(self, monkeypatch):
        store = JobStore()
        job_id = self._job_ready_for_download(store)
        cb = worker._make_progress_callback(store, job_id)

        # Increment on every call to time.time() (both worker.py's own calls
        # and the ones JobStore.update makes internally for updated_at,
        # since "time" is a shared module singleton) so the second sample
        # is guaranteed to look >= _PROGRESS_SAMPLE_SECONDS later than the
        # first, without relying on wall-clock sleeps.
        clock = {"now": 1000.0}

        def fake_time():
            clock["now"] += 0.3
            return clock["now"]

        monkeypatch.setattr(worker.time, "time", fake_time)

        cb(10, 100)
        first = store.get(job_id)
        assert first.progress.speed_bps == 0.0
        assert first.progress.eta_seconds is None

        cb(60, 100)
        second = store.get(job_id)
        assert second.progress.speed_bps > 0
        assert second.progress.eta_seconds is not None

    def test_progress_callback_raises_when_job_cancelled(self):
        store = JobStore()
        job_id = self._job_ready_for_download(store)
        store.update(job_id, cancelled=True)
        cb = worker._make_progress_callback(store, job_id)

        with pytest.raises(importer.DownloadCancelled):
            cb(10, 100)


class TestDownloadPool:
    @pytest.fixture(autouse=True)
    def _fresh_pool(self):
        # The pool is built lazily from the environment and cached; reset it so
        # each test sees its own DOWNLOAD_WORKERS, and don't leak threads.
        worker._download_pool.cache_clear()
        yield
        if worker._download_pool.cache_info().currsize:
            worker._download_pool().shutdown(wait=True)
        worker._download_pool.cache_clear()

    def _ready_job(self, store):
        job = store.create("https://einthusan.tv/movie/watch/abc/")
        resolved = importer.ResolvedMovie(
            einthusan_title="Sabdham", einthusan_year=2025, einthusan_url=job.einthusan_url,
            video_url="https://cdn/movie.mp4", session=MagicMock(), candidates=[_candidate()],
        )
        store.update(job.id, state="awaiting_verification", candidates=[_candidate()],
                     selected_tmdb_id=111, resolved=resolved, radarr_movie_id=42)
        return job

    def test_defaults_to_a_single_worker(self, monkeypatch):
        monkeypatch.delenv("DOWNLOAD_WORKERS", raising=False)
        assert worker._download_pool()._max_workers == 1

    def test_pool_size_follows_download_workers(self, monkeypatch):
        monkeypatch.setenv("DOWNLOAD_WORKERS", "3")
        assert worker._download_pool()._max_workers == 3

    def test_two_workers_run_two_downloads_at_once(self, monkeypatch):
        monkeypatch.setenv("DOWNLOAD_WORKERS", "2")
        store = JobStore()
        jobs = [self._ready_job(store), self._ready_job(store)]
        both_running = threading.Barrier(2, timeout=3)  # only passes if they overlap

        def fake_import(cfg, **kwargs):
            both_running.wait()
            return Path("/staging/x.mp4")

        monkeypatch.setattr(importer, "run_download_and_import", fake_import)

        for job in jobs:
            worker.submit_download(store, CFG, job)
        worker._download_pool().shutdown(wait=True)

        assert [store.get(j.id).state for j in jobs] == ["done", "done"]

    def test_one_worker_runs_downloads_one_after_another(self, monkeypatch):
        monkeypatch.delenv("DOWNLOAD_WORKERS", raising=False)
        store = JobStore()
        jobs = [self._ready_job(store), self._ready_job(store)]
        running, max_running, lock = 0, 0, threading.Lock()

        def fake_import(cfg, **kwargs):
            nonlocal running, max_running
            with lock:
                running += 1
                max_running = max(max_running, running)
            time.sleep(0.05)
            with lock:
                running -= 1
            return Path("/staging/x.mp4")

        monkeypatch.setattr(importer, "run_download_and_import", fake_import)

        for job in jobs:
            worker.submit_download(store, CFG, job)
        worker._download_pool().shutdown(wait=True)

        assert max_running == 1
        assert [store.get(j.id).state for j in jobs] == ["done", "done"]
