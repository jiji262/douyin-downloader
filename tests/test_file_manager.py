import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from storage.file_manager import FileManager


def test_file_exists_returns_false_for_missing(tmp_path):
    fm = FileManager(str(tmp_path))
    assert fm.file_exists(tmp_path / "nope.mp4") is False


def test_file_exists_returns_false_for_empty(tmp_path):
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    fm = FileManager(str(tmp_path))
    assert fm.file_exists(empty) is False


def test_file_exists_returns_true_for_non_empty(tmp_path):
    real = tmp_path / "real.mp4"
    real.write_bytes(b"data")
    fm = FileManager(str(tmp_path))
    assert fm.file_exists(real) is True


def test_get_file_size_returns_0_for_missing(tmp_path):
    fm = FileManager(str(tmp_path))
    assert fm.get_file_size(tmp_path / "nope.mp4") == 0


def test_init_creates_base_dir_unless_create_false(tmp_path):
    # 默认照旧当场建目录（CLI 直接下载靠它尽早报错）；create=False 只记路径。
    created = tmp_path / "created" / "Downloaded"
    FileManager(str(created))
    assert created.is_dir()

    skipped = tmp_path / "Volumes" / "GL" / "1111"
    fm = FileManager(str(skipped), create=False)
    assert fm.base_path == skipped
    assert not (tmp_path / "Volumes").exists()


def test_get_save_path_creates_directories(tmp_path):
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path(
        "Author", mode="post", aweme_title="Title", aweme_id="123", download_date="2024-01-01"
    )
    assert path.exists()
    assert "Author" in str(path)
    assert "post" in str(path)
    assert "123" in str(path)


def test_get_save_path_author_dir_nickname_default(tmp_path):
    """Default (style omitted or ``nickname``) keeps legacy behaviour."""
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path(
        "测试作者",
        mode="post",
        aweme_title="T",
        aweme_id="1",
        author_sec_uid="MS4wLjABAAAA_abc",
        author_dir_style="nickname",
    )
    assert "测试作者" in str(path)
    assert "MS4wLjABAAAA_abc" not in str(path)


def test_get_author_dir_matches_save_path_author_root(tmp_path):
    fm = FileManager(str(tmp_path))
    author_dir = fm.get_author_dir(
        "测试作者",
        author_sec_uid="sec_uid_x",
        author_dir_style="nickname_uid",
    )
    save_path = fm.get_save_path(
        "测试作者",
        mode="post",
        aweme_title="T",
        aweme_id="1",
        author_sec_uid="sec_uid_x",
        author_dir_style="nickname_uid",
    )

    assert author_dir == tmp_path / "测试作者_sec_uid_x"
    assert author_dir.exists()
    assert author_dir in save_path.parents


def test_get_save_path_author_dir_sec_uid(tmp_path):
    """``sec_uid`` style puts the sec_uid at the author level."""
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path(
        "测试作者",
        mode="post",
        aweme_title="T",
        aweme_id="1",
        author_sec_uid="MS4wLjABAAAA_abc",
        author_dir_style="sec_uid",
    )
    parts = path.parts
    # Author layer is directly under base_path: .../{base}/{author}/{mode}/...
    author_layer = parts[parts.index("post") - 1]
    assert author_layer == "MS4wLjABAAAA_abc"


def test_get_save_path_author_dir_nickname_uid(tmp_path):
    """``nickname_uid`` joins nickname and sec_uid with an underscore."""
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path(
        "测试作者",
        mode="post",
        aweme_title="T",
        aweme_id="1",
        author_sec_uid="MS4wLjABAAAA_abc",
        author_dir_style="nickname_uid",
    )
    parts = path.parts
    author_layer = parts[parts.index("post") - 1]
    assert author_layer == "测试作者_MS4wLjABAAAA_abc"


def test_get_save_path_sec_uid_missing_falls_back_to_nickname(tmp_path, caplog, monkeypatch):
    """sec_uid style with missing uid must degrade to nickname + warning."""
    import logging

    # FileManager uses a namespaced logger with ``propagate=False``; enable
    # propagation temporarily so pytest's ``caplog`` can see the warning.
    monkeypatch.setattr(logging.getLogger("FileManager"), "propagate", True)
    fm = FileManager(str(tmp_path))
    with caplog.at_level(logging.WARNING):
        path = fm.get_save_path(
            "测试作者",
            mode="live",
            aweme_title="T",
            aweme_id="room1",
            author_sec_uid=None,
            author_dir_style="sec_uid",
        )
    parts = path.parts
    author_layer = parts[parts.index("live") - 1]
    assert author_layer == "测试作者"
    assert any("sec_uid is missing" in r.message for r in caplog.records)


def test_get_save_path_nickname_uid_missing_falls_back(tmp_path, caplog, monkeypatch):
    """nickname_uid with missing sec_uid must degrade to nickname + warning."""
    import logging

    monkeypatch.setattr(logging.getLogger("FileManager"), "propagate", True)
    fm = FileManager(str(tmp_path))
    with caplog.at_level(logging.WARNING):
        path = fm.get_save_path(
            "测试作者",
            mode="music",
            aweme_title="T",
            aweme_id="music_1",
            author_sec_uid="   ",  # whitespace counts as missing
            author_dir_style="nickname_uid",
        )
    parts = path.parts
    author_layer = parts[parts.index("music") - 1]
    assert author_layer == "测试作者"
    assert any("sec_uid is missing" in r.message for r in caplog.records)


def test_get_save_path_unknown_style_falls_back(tmp_path, caplog, monkeypatch):
    """An unknown author_dir style warns and falls back to nickname."""
    import logging

    monkeypatch.setattr(logging.getLogger("FileManager"), "propagate", True)
    fm = FileManager(str(tmp_path))
    with caplog.at_level(logging.WARNING):
        path = fm.get_save_path(
            "测试作者",
            mode="post",
            aweme_title="T",
            aweme_id="1",
            author_sec_uid="MS4w_abc",
            author_dir_style="bogus",
        )
    parts = path.parts
    author_layer = parts[parts.index("post") - 1]
    assert author_layer == "测试作者"
    assert any("Unknown author_dir style" in r.message for r in caplog.records)


def test_get_save_path_group_by_mode_false_flattens(tmp_path):
    """group_by_mode=False drops the mode (e.g. ``post``) segment entirely so
    files land directly under the author directory — reproducing the legacy
    ``{base}/{author}/...`` layout (no ``POST`` folder)."""
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path(
        "某作者",
        mode="post",
        aweme_title="T",
        aweme_id="1",
        folderstyle=False,
        group_by_mode=False,
    )
    parts = path.parts
    assert "post" not in parts
    # Author dir is the leaf when folderstyle is also off.
    assert path.name == "某作者"


def test_get_save_path_group_by_mode_false_keeps_leaf_folder(tmp_path):
    """group_by_mode only removes the mode layer; folderstyle's per-aweme
    subfolder is independent and must still apply when enabled."""
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path(
        "某作者",
        mode="post",
        aweme_title="标题",
        aweme_id="123",
        folderstyle=True,
        folder_name="2024-01-01_标题_123",
        group_by_mode=False,
    )
    parts = path.parts
    assert "post" not in parts
    assert path.name == "2024-01-01_标题_123"
    assert path.parent.name == "某作者"


def test_get_save_path_group_by_mode_true_default_keeps_mode(tmp_path):
    """Default (omitted) keeps the mode folder — zero behaviour change."""
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path("某作者", mode="post", aweme_title="T", aweme_id="1", folderstyle=False)
    assert path.parts[-1] == "post"
    assert path.parts[-2] == "某作者"


def test_get_save_path_collection_dir_inserts_folder(tmp_path):
    """``collection_dir`` inserts a folder between the mode layer and the
    per-aweme leaf: ``base/<author>/mix/<collection>/<leaf>``. This is what
    puts each 合集 in its own directory."""
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path(
        "某作者",
        mode="mix",
        folderstyle=True,
        folder_name="2024-01-01_标题_123",
        collection_dir="我的合集",
    )
    assert path.name == "2024-01-01_标题_123"
    assert path.parent.name == "我的合集"
    assert path.parent.parent.name == "mix"
    assert path.parent.parent.parent.name == "某作者"


def test_get_save_path_collection_dir_is_sanitized(tmp_path):
    """Mix names can contain path separators / illegal chars; the collection
    layer must be sanitized so it never escapes into sub-paths."""
    from utils.validators import sanitize_filename

    fm = FileManager(str(tmp_path))
    raw = "a/b:c*d?"
    path = fm.get_save_path("A", mode="mix", folderstyle=False, collection_dir=raw)
    # folderstyle off → the collection folder is the leaf.
    assert path.name == sanitize_filename(raw)
    assert "/" not in path.name


def test_get_save_path_collection_dir_empty_keeps_legacy_layout(tmp_path):
    """Empty/None ``collection_dir`` inserts no extra layer — zero behaviour
    change for every non-mix caller."""
    fm = FileManager(str(tmp_path))
    for empty in ("", None, "   "):
        path = fm.get_save_path("A", mode="mix", folderstyle=False, collection_dir=empty)
        assert path.name == "mix"
        assert path.parent.name == "A"


def test_get_save_path_collection_dir_group_by_mode_false(tmp_path):
    """With group_by_mode off there is no ``mix`` layer, but the collection
    folder still applies directly under the author dir."""
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path(
        "A",
        mode="mix",
        folderstyle=False,
        collection_dir="合集X",
        group_by_mode=False,
    )
    assert path.name == "合集X"
    assert path.parent.name == "A"
    assert "mix" not in path.parts


def test_get_save_path_author_dir_user_sec_uid(tmp_path):
    """``user_sec_uid`` style prefixes the sec_uid with ``user_`` to match the
    legacy DouYin-Downloader on-disk layout."""
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path(
        "某作者",
        mode="post",
        aweme_title="T",
        aweme_id="1",
        author_sec_uid="MS4wLjABAAAA_abc",
        author_dir_style="user_sec_uid",
    )
    parts = path.parts
    author_layer = parts[parts.index("post") - 1]
    assert author_layer == "user_MS4wLjABAAAA_abc"


def test_get_save_path_user_sec_uid_preserves_double_underscore(tmp_path):
    """Real sec_uids contain ``__`` (double underscore). ``user_sec_uid`` must
    NOT collapse them — otherwise new downloads land in a different folder than
    the user's existing ``user_MS4wLjABAAAA__Wip...`` directory, defeating the
    whole point of the style. (The legacy tool used the raw, un-collapsed
    sec_uid.)"""
    fm = FileManager(str(tmp_path))
    path = fm.get_save_path(
        "某作者",
        mode="post",
        aweme_title="T",
        aweme_id="1",
        author_sec_uid="MS4wLjABAAAA__WipbB2",
        author_dir_style="user_sec_uid",
    )
    parts = path.parts
    author_layer = parts[parts.index("post") - 1]
    assert author_layer == "user_MS4wLjABAAAA__WipbB2"


def test_get_save_path_user_sec_uid_missing_falls_back(tmp_path, caplog, monkeypatch):
    """user_sec_uid with missing sec_uid must degrade to nickname + warning."""
    import logging

    monkeypatch.setattr(logging.getLogger("FileManager"), "propagate", True)
    fm = FileManager(str(tmp_path))
    with caplog.at_level(logging.WARNING):
        path = fm.get_save_path(
            "某作者",
            mode="post",
            aweme_title="T",
            aweme_id="1",
            author_sec_uid=None,
            author_dir_style="user_sec_uid",
        )
    parts = path.parts
    author_layer = parts[parts.index("post") - 1]
    assert author_layer == "某作者"
    assert any("sec_uid is missing" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_download_file_atomic_write(tmp_path):
    """Downloaded file should appear only after successful completion (atomic rename)."""
    fm = FileManager(str(tmp_path))
    save_path = tmp_path / "video.mp4"
    content = b"fake video content"

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.content_length = len(content)

    async def iter_chunked(size):
        yield content

    mock_response.content = MagicMock()
    mock_response.content.iter_chunked = iter_chunked

    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=mock_response)
    ctx.__aexit__ = AsyncMock(return_value=False)

    mock_session = MagicMock()
    mock_session.get.return_value = ctx

    result = await fm.download_file("https://example.com/v.mp4", save_path, session=mock_session)
    assert result is True
    assert save_path.exists()
    assert save_path.read_bytes() == content
    assert not save_path.with_suffix(".mp4.tmp").exists()


def _aiohttp_session_returning_status(status):
    """Build a mock aiohttp session whose ``get`` yields a response with the
    given HTTP status (and no body — the non-200 path never reads content)."""
    mock_response = AsyncMock()
    mock_response.status = status

    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=mock_response)
    ctx.__aexit__ = AsyncMock(return_value=False)

    mock_session = MagicMock()
    mock_session.get.return_value = ctx
    return mock_session


class _FakeHttpxResponse:
    def __init__(self, status_code, content, headers):
        self.status_code = status_code
        self._content = content
        self.headers = headers

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        yield self._content


class _FakeHttpxClient:
    def __init__(self, response, calls):
        self._response = response
        self._calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, headers=None):
        self._calls.append((method, url, headers))
        return self._response


class _CloseTrackingHttpxClient(_FakeHttpxClient):
    def __init__(self, response, closed):
        super().__init__(response, [])
        self._closed = closed

    async def aclose(self):
        self._closed.set()


_THREAD_EVENT_TIMEOUT_S = 5.0


async def _wait_for_thread_event(event, timeout=_THREAD_EVENT_TIMEOUT_S):
    deadline = asyncio.get_running_loop().time() + timeout
    while not event.is_set():
        if asyncio.get_running_loop().time() >= deadline:
            pytest.fail("worker thread event was not set before timeout")
        await asyncio.sleep(0.001)


@pytest.mark.asyncio
async def test_download_file_falls_back_to_httpx_on_403(tmp_path, monkeypatch):
    """Douyin's image CDN 403s aiohttp's TLS fingerprint for some assets
    (e.g. ``biz_tag=pcweb_cover`` covers) while serving httpx/curl. On a 403
    we must retry the same URL via httpx and persist the result."""
    fm = FileManager(str(tmp_path))
    save_path = tmp_path / "cover.jpg"
    content = b"jpeg-bytes-from-httpx"

    calls = []
    response = _FakeHttpxResponse(
        200, content, {"Content-Type": "image/jpeg", "Content-Length": str(len(content))}
    )
    monkeypatch.setattr(
        "storage.file_manager.httpx.AsyncClient",
        lambda *a, **k: _FakeHttpxClient(response, calls),
    )

    result = await fm.download_file(
        "https://p3-pc-sign.douyinpic.com/cover.jpg",
        save_path,
        session=_aiohttp_session_returning_status(403),
    )

    assert result is True
    assert save_path.exists()
    assert save_path.read_bytes() == content
    assert not save_path.with_suffix(".jpg.tmp").exists()
    assert len(calls) == 1  # httpx was actually used


@pytest.mark.asyncio
async def test_httpx_fallback_keeps_event_loop_responsive_during_client_setup(
    tmp_path, monkeypatch
):
    """Slow synchronous HTTPX setup must not starve sidecar health requests."""
    fm = FileManager(str(tmp_path))
    response = _FakeHttpxResponse(
        200,
        b"cover",
        {"Content-Type": "image/jpeg", "Content-Length": "5"},
    )
    setup_started = threading.Event()
    release_setup = threading.Event()
    released_while_setting_up = []

    def _slow_client(*args, **kwargs):
        setup_started.set()
        released_while_setting_up.append(release_setup.wait(timeout=_THREAD_EVENT_TIMEOUT_S))
        return _FakeHttpxClient(response, [])

    async def _heartbeat():
        while not setup_started.is_set():
            await asyncio.sleep(0)
        release_setup.set()

    monkeypatch.setattr("storage.file_manager.httpx.AsyncClient", _slow_client)
    heartbeat = asyncio.create_task(_heartbeat())

    result = await fm.download_file(
        "https://p3-pc-sign.douyinpic.com/cover.jpg",
        tmp_path / "cover.jpg",
        session=_aiohttp_session_returning_status(403),
    )
    await heartbeat

    assert result is True
    assert released_while_setting_up == [True]


@pytest.mark.asyncio
async def test_httpx_fallback_closes_client_when_cancelled_during_setup(tmp_path, monkeypatch):
    """Cancellation must not orphan a client that the worker finishes constructing."""
    fm = FileManager(str(tmp_path))
    response = _FakeHttpxResponse(200, b"cover", {"Content-Type": "image/jpeg"})
    setup_started = threading.Event()
    release_setup = threading.Event()
    setup_finished = threading.Event()
    client_closed = threading.Event()

    def _blocking_client(*args, **kwargs):
        setup_started.set()
        release_setup.wait(timeout=_THREAD_EVENT_TIMEOUT_S)
        client = _CloseTrackingHttpxClient(response, client_closed)
        setup_finished.set()
        return client

    monkeypatch.setattr("storage.file_manager.httpx.AsyncClient", _blocking_client)
    task = asyncio.create_task(
        fm.download_file(
            "https://p3-pc-sign.douyinpic.com/cover.jpg",
            tmp_path / "cover.jpg",
            session=_aiohttp_session_returning_status(403),
        )
    )

    await _wait_for_thread_event(setup_started)
    task.cancel()
    release_setup.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _wait_for_thread_event(setup_finished)

    assert client_closed.is_set()


@pytest.mark.asyncio
async def test_download_file_no_httpx_fallback_on_404(tmp_path, monkeypatch):
    """A genuine 404 (dead/expired asset) must NOT trigger the httpx fallback —
    falling back on every non-200 would double every doomed request."""
    fm = FileManager(str(tmp_path))
    save_path = tmp_path / "gone.jpg"

    calls = []

    def _boom(*a, **k):
        calls.append((a, k))
        raise AssertionError("httpx must not be called on 404")

    monkeypatch.setattr("storage.file_manager.httpx.AsyncClient", _boom)

    result = await fm.download_file(
        "https://example.com/gone.jpg",
        save_path,
        session=_aiohttp_session_returning_status(404),
    )

    assert result is False
    assert not save_path.exists()
    assert calls == []


@pytest.mark.asyncio
async def test_download_file_sets_granular_timeouts(tmp_path):
    """/aweme/v1/play/ 302 后可能落到打不通的 PCDN 节点（高位端口 SYN 黑洞），
    没有 connect 细分超时时握手会一直挂着，批量任务队尾因此长时间停滞。
    整次下载不设总时长（#256），卡死只靠连接 / 读间隙上限与吞吐地板兜住。"""
    fm = FileManager(str(tmp_path))
    session = _aiohttp_session_returning_status(404)

    await fm.download_file("https://example.com/v.mp4", tmp_path / "v.mp4", session=session)

    timeout = session.get.call_args.kwargs["timeout"]
    assert timeout.total is None
    assert timeout.connect == 15
    assert timeout.sock_read == 60


def _local_server(handler):
    """真实本地 HTTP 服务：mock 的 session 不会触发 aiohttp 自己的超时计时。"""
    app = web.Application()
    app.router.add_get("/v.mp4", handler)
    return TestServer(app)


@pytest.mark.asyncio
async def test_download_file_keeps_long_healthy_stream(tmp_path, monkeypatch):
    """#256：超长视频 / 直播回放一直有数据时，不能被固定总时长掐断。

    旧的 total=300s 会在「网速 × 300s」处切断仍在正常传输的下载，重试又从
    0 字节开始，用户看到的就是反复断在同一进度。这里把那个常量压到 0.3s，
    让一个声明了长度的响应体花约 0.8s 慢慢传完。
    """
    monkeypatch.setattr("storage.file_manager._DOWNLOAD_TOTAL_TIMEOUT_S", 0.3)
    chunk = b"\0" * 1024
    chunks = 8

    async def slow_body(request):
        response = web.StreamResponse(headers={"Content-Length": str(len(chunk) * chunks)})
        await response.prepare(request)
        for _ in range(chunks):
            await response.write(chunk)
            await asyncio.sleep(0.1)
        return response

    save_path = tmp_path / "v.mp4"
    async with _local_server(slow_body) as server, aiohttp.ClientSession() as session:
        result = await FileManager(str(tmp_path)).download_file(
            str(server.make_url("/v.mp4")), save_path, session=session
        )

    assert result is True
    assert save_path.stat().st_size == len(chunk) * chunks


@pytest.mark.asyncio
async def test_download_file_gives_up_when_server_never_answers(tmp_path, monkeypatch):
    """去掉总时长后，对端一直不回响应头也要被读间隙上限兜住，不能无限挂起。"""
    monkeypatch.setattr("storage.file_manager._DOWNLOAD_READ_STALL_TIMEOUT_S", 0.3)
    release = asyncio.Event()

    async def never_answers(request):
        await release.wait()
        return web.Response(body=b"late")

    save_path = tmp_path / "v.mp4"
    async with _local_server(never_answers) as server, aiohttp.ClientSession() as session:
        try:
            result = await asyncio.wait_for(
                FileManager(str(tmp_path)).download_file(
                    str(server.make_url("/v.mp4")), save_path, session=session
                ),
                timeout=5,
            )
        finally:
            release.set()

    assert result is False
    assert not save_path.exists()


@pytest.mark.asyncio
async def test_httpx_fallback_sets_granular_timeouts(tmp_path, monkeypatch):
    """httpx 403 兜底路径与 aiohttp 主路径保持同样的连接/读间隙上限。"""
    fm = FileManager(str(tmp_path))
    captured = {}
    calls = []
    response = _FakeHttpxResponse(200, b"x", {"Content-Type": "image/jpeg", "Content-Length": "1"})

    def _fake_client(*args, **kwargs):
        captured.update(kwargs)
        return _FakeHttpxClient(response, calls)

    monkeypatch.setattr("storage.file_manager.httpx.AsyncClient", _fake_client)

    await fm.download_file(
        "https://p3-pc-sign.douyinpic.com/x.jpg",
        tmp_path / "x.jpg",
        session=_aiohttp_session_returning_status(403),
    )

    timeout = captured["timeout"]
    assert timeout.connect == 15
    assert timeout.read == 60


@pytest.mark.asyncio
async def test_download_file_size_mismatch_cleans_up(tmp_path):
    fm = FileManager(str(tmp_path))
    save_path = tmp_path / "video.mp4"

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.content_length = 999

    async def iter_chunked(size):
        yield b"short"

    mock_response.content = MagicMock()
    mock_response.content.iter_chunked = iter_chunked

    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=mock_response)
    ctx.__aexit__ = AsyncMock(return_value=False)

    mock_session = MagicMock()
    mock_session.get.return_value = ctx

    result = await fm.download_file("https://example.com/v.mp4", save_path, session=mock_session)
    assert result is False
    assert not save_path.exists()
    assert not save_path.with_suffix(".mp4.tmp").exists()


class _FakeContent:
    def __init__(self, chunks):
        self._chunks = chunks

    async def iter_chunked(self, _size):
        for chunk in self._chunks:
            yield chunk


class _FakeResponse:
    def __init__(self, status=206, chunks=(b"abc",), headers=None):
        self.status = status
        self.content = _FakeContent(chunks)
        self.content_length = sum(len(chunk) for chunk in chunks)
        self.headers = headers or {"Content-Type": "video/mp4", "Content-Range": "bytes 0-2/3"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, response):
        self.response = response

    def get(self, *args, **kwargs):
        return self.response


@pytest.mark.asyncio
async def test_download_file_accepts_complete_partial_content_206(tmp_path):
    fm = FileManager(str(tmp_path))
    target = tmp_path / "range.mp4"
    session = _FakeSession(_FakeResponse(status=206, chunks=(b"ab", b"c")))

    ok = await fm.download_file("https://cdn.example/range.mp4", target, session=session)

    assert ok is True
    assert target.read_bytes() == b"abc"


@pytest.mark.asyncio
async def test_download_file_rejects_incomplete_partial_content_206(tmp_path):
    fm = FileManager(str(tmp_path))
    target = tmp_path / "range.mp4"
    session = _FakeSession(
        _FakeResponse(
            status=206,
            chunks=(b"abc",),
            headers={"Content-Type": "video/mp4", "Content-Range": "bytes 100-102/1000"},
        )
    )

    ok = await fm.download_file("https://cdn.example/range.mp4", target, session=session)

    assert ok is False
    assert not target.exists()


@pytest.mark.parametrize("content_type,suffix", [("image/heic", ".heic"), ("image/heif", ".heif")])
def test_heic_response_is_not_saved_as_jpg(tmp_path, content_type, suffix):
    path = FileManager._resolve_save_path_from_content_type(
        tmp_path / "demo_1.jpg",
        {"Content-Type": content_type},
        prefer_response_content_type=True,
    )
    assert path.suffix == suffix
