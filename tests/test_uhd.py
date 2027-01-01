"""Automatic upgrade to the uhd=true page when a movie offers it."""
from unittest.mock import MagicMock

import pytest

import importer

from einthusan_dl import EinthusanClient

HD_URL = "https://einthusan.tv/movie/watch/4am9/?lang=tamil"
UHD_URL = "https://einthusan.tv/movie/watch/4am9/?lang=tamil&uhd=true"


def page(video, link=""):
    return (
        "<html><head><title>Film (2026) Tamil in HD - Einthusan</title></head><body>"
        f'<section id="UIVideoPlayer" data-content-title="Film" data-mp4-link="{video}"></section>'
        f"{link}</body></html>"
    )


def uhd_link(movie_id):
    return f'<a href="/movie/watch/{movie_id}/?lang=tamil&amp;uhd=true">Available In 4K</a>'


HD_VIDEO = "https://cdn1.einthusan.io/hd.mp4"
UHD_VIDEO = "https://cdn1.einthusan.io/uhd.mp4"
HD_PAGE = page(HD_VIDEO, uhd_link("4am9"))


def client_serving(pages):
    """pages: {requested_url: (final_url, html)}"""
    def get(url, **_):
        final_url, html = pages[url]
        return MagicMock(status_code=200, url=final_url, text=html, content=html.encode())

    client = EinthusanClient()
    client._logged_in = True
    client.session = MagicMock()
    client.session.get.side_effect = get
    return client


def requested(client):
    return [c.args[0] for c in client.session.get.call_args_list]


def test_uses_uhd_version_when_page_offers_it():
    client = client_serving({
        HD_URL: (HD_URL, HD_PAGE),
        UHD_URL: (UHD_URL, page(UHD_VIDEO)),
    })
    info = client.get_movie_info(HD_URL)
    assert info["video_url"] == UHD_VIDEO
    assert info["page_url"] == UHD_URL


@pytest.mark.parametrize("final_url, html", [
    ("https://einthusan.tv/buy/?lang=tamil", "<html>buy</html>"),
    ("https://einthusan.tv/ratelimited/?lang=tamil", "<html>slow down</html>"),
    (UHD_URL, "<html>no player</html>"),
])
def test_falls_back_to_hd_when_uhd_page_is_unusable(final_url, html):
    client = client_serving({HD_URL: (HD_URL, HD_PAGE), UHD_URL: (final_url, html)})
    info = client.get_movie_info(HD_URL)
    assert info["video_url"] == HD_VIDEO
    assert info["page_url"] == HD_URL


def test_ignores_uhd_links_for_other_movies():
    client = client_serving({HD_URL: (HD_URL, page(HD_VIDEO, uhd_link("zzzz")))})
    assert client.get_movie_info(HD_URL)["video_url"] == HD_VIDEO
    assert requested(client) == [HD_URL]


def test_url_already_uhd_is_fetched_once():
    client = client_serving({UHD_URL: (UHD_URL, page(UHD_VIDEO, uhd_link("4am9")))})
    client.get_movie_info(UHD_URL)
    assert requested(client) == [UHD_URL]


@pytest.mark.parametrize("fresh_url, expected_partial", [
    ("https://cdn2.einthusan.io/hd.mp4?md5=new", None),
    ("https://cdn2.einthusan.io/uhd.mp4?md5=new", b"partial"),
])
def test_retry_only_resumes_the_same_video_file(monkeypatch, tmp_path, fresh_url, expected_partial):
    dest = tmp_path / "Film (2026).mp4"
    seen_on_retry = []

    def download(self, url, path, on_progress=None):
        if url == UHD_VIDEO:
            path.write_bytes(b"partial")
            raise RuntimeError("connection reset")
        seen_on_retry.append(path.read_bytes() if path.exists() else None)

    monkeypatch.setattr(EinthusanClient, "download", download)
    monkeypatch.setattr(importer, "resolve_movie", lambda *a, **k: MagicMock(video_url=fresh_url))

    importer._download_with_retry(
        {}, MagicMock(video_url=UHD_VIDEO), dest, on_progress=None, on_log=None
    )
    assert seen_on_retry == [expected_partial]
