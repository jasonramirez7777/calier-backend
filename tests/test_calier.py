import asyncio
import json
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from calier.app import create_app
from calier.config import HOST, PORT, load_config
from calier.downloader import Downloader
from calier.paths import normalize_url, resource_path, subfolder_path
from calier.store import Store

CLIENT_HEADERS = {"X-Calier-Client": "extension"}


@pytest.fixture
def backend(tmp_path):
    calls = []
    failures = {}

    async def respond(request):
        calls.append(request)
        path = request.url.path
        if path == "/redirect":
            return httpx.Response(302, headers={"Location": "/image.png?version=2"})
        if path == "/loop":
            return httpx.Response(302, headers={"Location": "/loop"})
        if path == "/bad-redirect":
            return httpx.Response(302, headers={"Location": "file:///etc/passwd"})
        if path == "/missing":
            return httpx.Response(404)
        if path == "/partial":
            return httpx.Response(206, content=b"incomplete")
        if path == "/huge":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"a" * 2048)
        if path == "/flaky":
            failures[path] = failures.get(path, 0) + 1
            if failures[path] < 2:
                return httpx.Response(503)
        response_types = {"/login.png": "text/html", "/script.jpg": "text/javascript",
                          "/style.gif": "text/css", "/font.png": "font/woff2",
                          "/json.webp": "application/json", "/audio.mp4": "audio/mpeg",
                          "/binary.gif": "application/octet-stream",
                          "/binary.mp4": "application/octet-stream", "/video": "video/mp4"}
        if path in response_types:
            return httpx.Response(200, headers={"Content-Type": response_types[path]}, content=b"fixture bytes")
        return httpx.Response(200, headers={"Content-Type": "image/png", "Set-Cookie": "secret=never-replay"}, content=b"resource:" + str(request.url).encode())

    app = create_app(tmp_path / "abc", tmp_path / "queue.db", concurrency=3,
                     max_bytes=1024, transport=httpx.MockTransport(respond), subfolder="design/assets")
    with TestClient(app) as client:
        client.headers.update(CLIENT_HEADERS)
        yield client, calls, tmp_path


def session(client, **fields):
    response = client.post("/api/sessions", json={"page_url": "https://example.com/pages/index.html", **fields})
    assert response.status_code == 201, response.text
    return response.json()


def wait(client, session_id, expected):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        snapshot = client.get(f"/api/sessions/{session_id}").json()
        if snapshot["total"] == expected and not snapshot["counts"]["queued"] and not snapshot["counts"]["downloading"]:
            return snapshot
        time.sleep(.02)
    pytest.fail(f"Downloads did not settle: {snapshot}")


@pytest.mark.parametrize(("value", "base", "expected"), [
    ("../images/a.png", "https://example.com/a/b/", "https://example.com/a/images/a.png"),
    ("/a.gif?x=1#part", "https://example.com/base/", "https://example.com/a.gif?x=1"),
    ("//cdn.example.org/font.woff2", "https://example.com/", "https://cdn.example.org/font.woff2"),
    ("https://EXAMPLE.com:443", "", "https://example.com/"),
    ("http://[::1]:8080/a", "", "http://[::1]:8080/a"),
])
def test_relative_urls(value, base, expected):
    assert normalize_url(value, base) == expected


@pytest.mark.parametrize("value", ["file:///etc/passwd", "blob:https://example.com/1", "data:image/png;base64,QQ==", "https://user:pass@example.com/", "https://example.com:99999/a"])
def test_unsupported_urls(value):
    with pytest.raises(ValueError):
        normalize_url(value)


@pytest.mark.parametrize("value", ["../escape", "C:/Windows", "/absolute", "a/../../b", "CON", "a/", "a\\..\\b", "a:stream"])
def test_folder_traversal(tmp_path, value):
    with pytest.raises(ValueError):
        subfolder_path(tmp_path, value)


def test_paths_are_safe_and_query_variants_do_not_collide(tmp_path):
    a = resource_path(tmp_path, "https://example.com/%2e%2e%2fCON?version=1", "image/png")
    b = resource_path(tmp_path, "https://example.com/%2e%2e%2fCON?version=2", "image/png")
    assert a != b
    assert a.suffix == ".png"
    assert a.resolve().is_relative_to(tmp_path.resolve())
    assert all(c not in a.name for c in '<>:"/\\|?*')


def test_download_and_deduplication(backend):
    client, calls, _ = backend
    capture = session(client)
    assert Path(capture["folder"]) == backend[2] / "abc/design/assets/example.com"
    response = client.post(f"/api/sessions/{capture['id']}/resources", json={
        "base_url": "https://example.com/assets/",
        "resources": [{"url": "./image.png?v=1#x"}, {"url": "image.png?v=1#y"},
                      {"url": "image.png?v=2"}, {"url": "/redirect", "kind": "image"}, {"url": "file:///no"}],
    })
    assert response.status_code == 200
    assert response.json()["accepted"] == 3
    assert response.json()["duplicates"] == 1
    assert len(response.json()["rejected"]) == 1
    result = wait(client, capture["id"], 3)
    assert result["counts"]["completed"] == 3
    assert len({job["path"] for job in result["jobs"]}) == 3
    for job in result["jobs"]:
        assert Path(job["path"]).read_bytes().startswith(b"resource:")
        assert Path(job["path"]).parent == Path(capture["folder"])
    assert all("cookie" not in request.headers for request in calls)
    manifest = client.get(f"/api/sessions/{capture['id']}/manifest")
    assert len(json.loads(manifest.content)["jobs"]) == 3


def test_failures_and_retry(backend):
    client, calls, tmp_path = backend
    capture = session(client)
    client.post(f"/api/sessions/{capture['id']}/resources", json={"resources": [
        {"url": f"https://example.com/{path}", "kind": "image"} for path in ("missing", "huge", "partial", "bad-redirect", "loop", "flaky")
    ]})
    result = wait(client, capture["id"], 6)
    assert result["counts"]["failed"] == 5
    assert result["counts"]["completed"] == 1
    assert next(job for job in result["jobs"] if job["url"].endswith("flaky"))["attempts"] == 2
    assert not list(tmp_path.rglob("*.part"))
    assert all(request.url.scheme == "https" for request in calls)
    assert client.post(f"/api/sessions/{capture['id']}/retry").json()["retried"] == 5
    assert wait(client, capture["id"], 6)["counts"]["failed"] == 5


def test_token_free_api_and_validation(backend):
    client, _, _ = backend
    assert client.get("/health").json()["name"] == "Calier"
    assert client.get("/api/info").status_code == 200
    assert client.get("/api/info", headers={"X-Calier-Client": ""}).status_code == 403
    assert client.get("/api/info", headers={"Origin": "https://untrusted.example"}).status_code == 403
    assert client.get("/api/info", headers={"Host": "evil.example"}).status_code == 400
    assert client.get("/api/info", headers={"Origin": "chrome-extension://" + "a" * 32}).status_code == 200
    assert client.post("/api/sessions", json={"page_url": "https://example.com", "subfolder": "../escape"}).status_code == 422
    assert client.get("/api/sessions/missing").status_code == 404
    capture = session(client)
    assert client.post(f"/api/sessions/{capture['id']}/resources", json={"resources": []}).status_code == 422
    response = client.post(f"/api/sessions/{capture['id']}/resources", json={"resources": [{"url": "http://127.0.0.1:8765/api/info"}]})
    assert len(response.json()["rejected"]) == 1


def test_queue_recovers_interrupted_jobs(tmp_path):
    path = tmp_path / "queue.db"
    store = Store(path)
    store.create_session("https://example.com/", "test", tmp_path / "abc", "session")
    store.enqueue("session", [{"url": "https://example.com/a", "page_url": "https://example.com/", "kind": "image", "source": "dom"}])
    assert store.claim()["url"] == "https://example.com/a"
    assert store.snapshot("session", 10, 0)["counts"]["downloading"] == 1
    store.close()
    recovered = Store(path)
    assert recovered.snapshot("session", 10, 0)["counts"]["queued"] == 1
    recovered.close()


def test_chunked_download_limit(tmp_path):
    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * 600
            yield b"y" * 600

    async def run():
        store = Store(tmp_path / "queue.db")
        store.create_session("https://example.com", "", tmp_path / "abc", "test")
        store.enqueue("test", [{"url": "https://example.com/chunks", "page_url": "https://example.com", "kind": "image", "source": "network"}])
        downloader = Downloader(store, 1024, transport=httpx.MockTransport(lambda _: httpx.Response(200, headers={"Content-Type": "image/png"}, stream=Chunks())))
        await downloader.start()
        for _ in range(100):
            if store.snapshot("test", 10, 0)["counts"]["failed"]:
                break
            await asyncio.sleep(.01)
        await downloader.stop()
        assert store.snapshot("test", 10, 0)["counts"]["failed"] == 1
        assert not list(tmp_path.rglob("*.part"))
        store.close()

    asyncio.run(run())


def test_unicode_urls_and_cross_origin_referrers(backend):
    client, calls, _ = backend
    capture = session(client, page_url="https://example.com/旅行?private=value")
    client.post(f"/api/sessions/{capture['id']}/resources", json={"resources": [
        {"url": "https://example.com/画像.png"}, {"url": "https://cdn.example.org/image.png"},
        {"url": "http://cdn.example.org/insecure.png"},
    ]})
    assert wait(client, capture["id"], 3)["counts"]["completed"] == 3
    same = next(request for request in calls if request.url.host == "example.com")
    assert "%E6%97%85" in same.headers["referer"]
    cross = next(request for request in calls if request.url.host == "cdn.example.org" and request.url.scheme == "https")
    assert cross.headers["referer"] == "https://example.com/"
    assert "referer" not in next(request for request in calls if request.url.scheme == "http").headers


def test_client_session_ids_are_idempotent_and_cannot_override_backend_folders(backend):
    client, _, _ = backend
    payload = {"id": "a" * 32, "page_url": "https://example.com/page"}
    first = client.post("/api/sessions", json=payload)
    assert first.status_code == 201
    second = client.post("/api/sessions", json=payload)
    assert second.status_code == 200
    assert first.json() == second.json()
    assert client.post("/api/sessions", json={**payload, "id": "../escape"}).status_code == 422
    assert client.post("/api/sessions", json={**payload, "subfolder": "client-folder"}).status_code == 422


def test_config_paths_are_relative_to_the_config_file(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"output_dir": "downloads", "subfolder": "images/site",
                                "database": "state/queue.db", "concurrency": 2, "max_file_mb": 10}))
    config, output, database = load_config(path)
    assert output == tmp_path / "downloads"
    assert database == tmp_path / "state/queue.db"
    assert config.subfolder == "images/site"
    assert config.concurrency == 2
    assert config.max_file_mb == 10
    assert HOST == "127.0.0.1" and PORT == 8765


@pytest.mark.parametrize("fields", [{"subfolder": "../escape"}, {"concurrency": 0},
                                    {"concurrency": True}, {"max_file_mb": 0},
                                    {"port": 9999}, {"backend_url": "https://other.example"}])
def test_invalid_backend_config(tmp_path, fields):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(fields))
    with pytest.raises(ValueError):
        load_config(path)


def test_non_media_are_not_enqueued_or_requested(backend):
    client, calls, _ = backend
    capture = session(client)
    response = client.post(f"/api/sessions/{capture['id']}/resources", json={"resources": [
        {"url": "https://example.com/" + name} for name in
        ("app.js", "main.css", "font.woff2", "page.html", "result.json", "sound.mp3")
    ] + [
        {"url": "https://example.com/sound.mp3", "kind": "media"}
    ]})
    assert response.json()["accepted"] == 0
    assert response.json()["ignored"] == 7
    assert wait(client, capture["id"], 0)["total"] == 0
    assert calls == []
    assert not Path(capture["folder"]).exists()


def test_content_type_wins_over_media_filename(backend):
    client, _, _ = backend
    capture = session(client)
    client.post(f"/api/sessions/{capture['id']}/resources", json={"resources": [
        {"url": "https://example.com/" + name} for name in
        ("login.png", "script.jpg", "style.gif", "font.png", "json.webp", "audio.mp4")
    ]})
    result = wait(client, capture["id"], 6)
    assert result["counts"]["skipped"] == 6
    assert all(job["path"] is None and job["bytes"] == 0 for job in result["jobs"])
    assert not Path(capture["folder"]).exists()


def test_binary_and_extensionless_media(backend):
    client, _, _ = backend
    capture = session(client)
    client.post(f"/api/sessions/{capture['id']}/resources", json={"resources": [
        {"url": "https://example.com/binary.gif"}, {"url": "https://example.com/binary.mp4"},
        {"url": "https://example.com/video", "kind": "video"},
    ]})
    result = wait(client, capture["id"], 3)
    assert result["counts"]["completed"] == 3
    assert {Path(job["path"]).suffix for job in result["jobs"]} == {".gif", ".mp4"}


def test_pages_and_cdns_share_one_flat_website_folder(backend):
    client, _, root = backend
    first = session(client, page_url="https://discord.com/channels/one")
    second = session(client, page_url="https://discord.com/channels/two")
    expected = root / "abc/design/assets/discord.com"
    assert first["folder"] == second["folder"] == str(expected)
    urls = ["https://cdn-one.example/picture.png?a=1", "https://cdn-one.example/picture.png?a=2",
            "https://cdn-two.example/picture.png?a=1"]
    for capture in (first, second):
        client.post(f"/api/sessions/{capture['id']}/resources", json={"resources": [{"url": url} for url in urls]})
    for capture in (first, second):
        result = wait(client, capture["id"], 3)
        assert result["counts"]["completed"] == 3
        assert all(Path(job["path"]).parent == expected for job in result["jobs"])
    assert len(list(expected.iterdir())) == 3
    assert all(path.is_file() for path in expected.iterdir())


def test_old_queued_jobs_use_new_folders_and_skip_non_media(tmp_path):
    database = tmp_path / "queue.db"
    store = Store(database)
    store.create_session("https://discord.com/channels/one", "", tmp_path / "abc/old-capture/cdn.example", "old-session")
    store.enqueue("old-session", [
        {"url": "https://cdn.example/a.png", "page_url": "https://discord.com/", "kind": "image", "source": "network"},
        {"url": "https://cdn.example/app.js", "page_url": "https://discord.com/", "kind": "script", "source": "network"},
    ])
    store.close()
    requested = []

    def respond(request):
        requested.append(str(request.url))
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"image bytes")

    with TestClient(create_app(tmp_path / "abc", database, transport=httpx.MockTransport(respond))) as client:
        client.headers.update(CLIENT_HEADERS)
        result = wait(client, "old-session", 2)
    assert result["session"]["folder"] == str(tmp_path / "abc/discord.com")
    assert result["counts"]["completed"] == 1 and result["counts"]["skipped"] == 1
    assert requested == ["https://cdn.example/a.png"]
    assert (tmp_path / "abc/discord.com").is_dir()
    assert not (tmp_path / "abc/old-capture").exists()


def test_skipped_response_body_is_not_consumed(tmp_path):
    class UnreadBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise AssertionError("Non-media response body must not be downloaded")
            yield b""

    with TestClient(create_app(tmp_path / "abc", tmp_path / "queue.db", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, headers={"Content-Type": "text/html"}, stream=UnreadBody())))) as client:
        client.headers.update(CLIENT_HEADERS)
        capture = session(client)
        client.post(f"/api/sessions/{capture['id']}/resources", json={"resources": [{"url": "https://example.com/pretend.png"}]})
        result = wait(client, capture["id"], 1)
    assert result["counts"]["skipped"] == 1
    assert not Path(capture["folder"]).exists()


@pytest.mark.parametrize("url", ["blob:https://example.com/generated-image",
                                 "blob:null/12345678-1234-1234-1234-123456789abc",
                                 "data:image/gif;sha256=" + "a" * 64])
def test_browser_generated_gifs_are_saved_without_modifying_bytes(backend, url):
    client, _, _ = backend
    capture = session(client)
    endpoint = f"/api/sessions/{capture['id']}/uploads"
    body = {"url": url, "kind": "image", "source": "browser-body"}
    upload = client.post(endpoint, json=body)
    assert upload.status_code == 200
    job = upload.json()
    assert job["status"] == "receiving"
    gif = b"GIF89a" + bytes(range(256)) * 2
    response = client.put(endpoint + "/" + job["id"], content=gif, headers={"Content-Type": "image/gif"})
    assert response.status_code == 200
    assert Path(response.json()["path"]).read_bytes() == gif
    assert Path(response.json()["path"]).parent == Path(capture["folder"])
    assert client.post(endpoint, json=body).json()["status"] == "completed"


def test_protected_media_can_be_completed_by_browser_upload(tmp_path):
    app = create_app(tmp_path / "abc", tmp_path / "queue.db", transport=httpx.MockTransport(lambda _: httpx.Response(401)))
    with TestClient(app) as client:
        client.headers.update(CLIENT_HEADERS)
        capture = session(client)
        endpoint = f"/api/sessions/{capture['id']}"
        resource = {"url": "https://example.com/private.gif", "kind": "image"}
        client.post(endpoint + "/resources", json={"resources": [resource]})
        assert wait(client, capture["id"], 1)["counts"]["failed"] == 1
        assert len(client.get(endpoint + "/browser-fallbacks").json()) == 1
        upload = client.post(endpoint + "/uploads", json=resource).json()
        gif = b"GIF89a preserved browser bytes"
        result = client.put(endpoint + "/uploads/" + upload["id"], content=gif, headers={"Content-Type": "image/gif"})
        assert result.status_code == 200
        assert Path(result.json()["path"]).read_bytes() == gif
        assert client.get(endpoint + "/browser-fallbacks").json() == []


def test_browser_upload_rejects_non_media_and_size_overflow(backend):
    client, _, root = backend
    capture = session(client)
    endpoint = f"/api/sessions/{capture['id']}/uploads"
    for content_type, data, expected in [("text/html", b"<html>login</html>", 415), ("image/png", b"x" * 2048, 413)]:
        job = client.post(endpoint, json={"url": "blob:https://example.com/" + str(expected), "kind": "image"}).json()
        assert client.put(endpoint + "/" + job["id"], content=data, headers={"Content-Type": content_type}).status_code == expected
    assert not list(root.rglob("*.part"))
    assert not list(root.rglob("*.png"))
    assert client.post(endpoint, json={"url": "file:///secret", "kind": "image"}).status_code == 422


def test_extensionless_binary_gif_is_detected_and_complete(tmp_path):
    gif = b"GIF89a" + b"frames" * 20000
    with TestClient(create_app(tmp_path / "abc", tmp_path / "queue.db", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, headers={"Content-Type": "application/octet-stream"}, content=gif)))) as client:
        client.headers.update(CLIENT_HEADERS)
        capture = session(client)
        client.post(f"/api/sessions/{capture['id']}/resources", json={"resources": [
            {"url": "https://example.com/opaque", "kind": "image"}]})
        result = wait(client, capture["id"], 1)
    assert result["counts"]["completed"] == 1
    assert result["jobs"][0]["content_type"] == "image/gif"
    assert Path(result["jobs"][0]["path"]).read_bytes() == gif


def test_missing_or_old_folder_images_are_redownloaded_on_rediscovery(backend):
    client, calls, root = backend
    capture = session(client)
    endpoint = f"/api/sessions/{capture['id']}/resources"
    resource = {"url": "https://example.com/rediscovered.png", "kind": "image"}
    client.post(endpoint, json={"resources": [resource]})
    first = wait(client, capture["id"], 1)["jobs"][0]
    target = Path(first["path"])
    target.unlink()
    assert client.post(endpoint, json={"resources": [resource]}).json()["accepted"] == 1
    assert wait(client, capture["id"], 1)["counts"]["completed"] == 1
    assert target.is_file()
    old_path = root / "old-folder/image.png"
    old_path.parent.mkdir()
    target.replace(old_path)
    # Simulate a completed record from the old timestamp/CDN folder layout.
    with sqlite3.connect(root / "queue.db") as connection:
        connection.execute("UPDATE jobs SET path=? WHERE id=?", (str(old_path), first["id"]))
    assert client.post(endpoint, json={"resources": [resource]}).json()["accepted"] == 1
    assert wait(client, capture["id"], 1)["counts"]["completed"] == 1
    assert target.is_file() and old_path.is_file()
    assert len([request for request in calls if request.url.path.endswith('rediscovered.png')]) == 3
