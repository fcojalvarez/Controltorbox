import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.torbox import TorboxClient, TorboxError

DATA = {
    "/torrents/mylist": [
        {"id": 1, "name": "Movie.2023.1080p.Castellano", "size": 100,
         "files": [{"id": 10, "name": "Movie.2023.1080p.Castellano/m.mkv", "size": 100}]},
        {"id": 2, "name": "Show.S01E01.1080p.WEB", "size": 300,
         "files": [{"id": 20, "name": "Show/s.mkv", "size": 300}]},
    ],
    "/usenet/mylist": [
        {"id": 5, "name": "Film.2020.VOSE", "size": 200,
         "files": [{"id": 50, "name": "f.mp4", "size": 200}]},
    ],
    "/webdl/mylist": [],
}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("TORBOX_API_KEY", "test")
    calls = []

    def handler(request: httpx.Request):
        path = request.url.path.removeprefix("/v1/api")
        if request.headers["authorization"] not in ("Bearer test", "Bearer nueva"):
            return httpx.Response(403, json={"success": False, "detail": "BAD_TOKEN"})
        if path in DATA:
            return httpx.Response(200, json={"success": True, "data": DATA[path]})
        if request.method == "POST":
            calls.append((path, request.read()))
            return httpx.Response(200, json={"success": True, "data": None})
        return httpx.Response(404, json={"success": False, "detail": "nope"})

    transport = httpx.MockTransport(handler)
    app = create_app(
        client_factory=lambda key: TorboxClient(key, transport=transport),
        data_dir=tmp_path,
    )
    return TestClient(app), calls


def test_list_items(setup):
    client, _ = setup
    items = client.get("/api/items").json()["items"]
    by_id = {(i["kind"], i["id"]): i for i in items}
    assert [i["id"] for i in items] == [2, 5, 1]  # ordenados por tamaño
    assert by_id[("torrent", 1)]["audio_status"] == "es"
    assert by_id[("torrent", 2)]["audio_status"] == "unknown"
    assert by_id[("usenet", 5)]["audio_status"] == "no_es"


def test_delete(setup):
    client, calls = setup
    r = client.post("/api/delete", json={"items": [{"kind": "torrent", "id": 2}, {"kind": "usenet", "id": 5}]})
    assert all(x["ok"] for x in r.json()["results"])
    sent = dict(calls)   # los borrados van en paralelo: el orden no importa
    body = sent["/torrents/controltorrent"]
    assert b'"torrent_id":2' in body and b'"operation":"delete"' in body
    assert b'"all":false' in body
    assert "/usenet/controlusenetdownload" in sent


def test_delete_rejects_bad_kind(setup):
    client, _ = setup
    r = client.post("/api/delete", json={"items": [{"kind": "foo", "id": 1}]})
    assert r.status_code == 422


def test_analyze_uses_cache(setup, monkeypatch):
    client, _ = setup
    from app import language
    monkeypatch.setattr(language, "find_ffprobe", lambda custom=None: "/x/ffprobe")
    monkeypatch.setattr(TorboxClient, "download_link", lambda self, k, i, f: "http://x/file.mkv")
    monkeypatch.setattr(
        language, "probe_media",
        lambda url, ffprobe: {"duration": 100.0, "tracks": [
            {"n": 0, "language": "eng", "title": "", "codec": "ac3", "channels": 6},
            {"n": 1, "language": "jpn", "title": "", "codec": "aac", "channels": 2},
        ]} if ffprobe == "/x/ffprobe" else {"duration": None, "tracks": []},
    )
    r = client.post("/api/analyze", json={"items": [{"kind": "torrent", "id": 1}]})
    assert r.json()["results"][0]["status"] == "no_es"
    item = next(i for i in client.get("/api/items").json()["items"] if i["id"] == 1)
    assert item["audio_status"] == "no_es" and item["audio_source"] == "ffprobe"


def test_settings_api_key_from_browser(setup, monkeypatch):
    client, _ = setup
    s = client.get("/api/settings").json()
    assert s["api_key_source"] == "env" and "test" not in s["api_key_masked"]

    # Una clave inválida se rechaza
    r = client.put("/api/settings", json={"api_key": "mala"})
    assert r.status_code == 400 and "BAD_TOKEN" in r.json()["detail"]

    # Una clave válida se acepta, pero el servidor NO la guarda (la guarda el navegador)
    r = client.put("/api/settings", json={"api_key": " nueva "})
    assert r.status_code == 200 and r.json()["api_key_source"] == "navegador"
    assert "nueva" not in r.json()["api_key_masked"]
    monkeypatch.delenv("TORBOX_API_KEY")
    assert client.get("/api/status").json()["api_key_configured"] is False
    assert client.get("/api/items").status_code == 400

    # El token enviado por el navegador en la cabecera es el que se usa
    h = {"X-Torbox-Token": "nueva"}
    assert client.get("/api/status", headers=h).json()["api_key_source"] == "navegador"
    assert client.get("/api/items", headers=h).status_code == 200
    assert client.get("/api/items", headers={"X-Torbox-Token": "mala"}).status_code == 502


def test_browser_token_wins_over_legacy_server_token(tmp_path, monkeypatch):
    import json
    monkeypatch.delenv("TORBOX_API_KEY", raising=False)
    (tmp_path / "settings.json").write_text(json.dumps({"api_key": "viejo1234"}))
    seen = []

    def handler(r):
        seen.append(r.headers["authorization"])
        return httpx.Response(200, json={"success": True, "data": []})

    transport = httpx.MockTransport(handler)
    client = TestClient(create_app(client_factory=lambda k: TorboxClient(k, transport=transport), data_dir=tmp_path))
    assert client.get("/api/settings").json()["api_key_source"] == "ajustes"  # compatibilidad
    client.get("/api/items", headers={"X-Torbox-Token": "nuevo"})
    assert set(seen) == {"Bearer nuevo"}
    # «Borrar token» también elimina el antiguo del servidor
    client.delete("/api/settings/api_key")
    assert client.get("/api/status").json()["api_key_configured"] is False


def test_storage_failure_returns_readable_error(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    monkeypatch.delenv("TORBOX_API_KEY", raising=False)
    (tmp_path / "settings.json").write_text(json.dumps({"api_key": "viejo1234"}))
    app = create_app(client_factory=lambda k: TorboxClient(k), data_dir=tmp_path)

    def boom(self, *a, **kw):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "write_text", boom)
    r = TestClient(app, raise_server_exceptions=False).delete("/api/settings/api_key")
    assert r.status_code == 500
    assert "No se pudo guardar" in r.json()["detail"]


def test_unexpected_errors_are_json(tmp_path, monkeypatch):
    monkeypatch.setenv("TORBOX_API_KEY", "x")

    class Broken:
        def list(self, kind):
            raise ValueError("algo raro")

        def close(self):
            pass

    app = create_app(client_factory=lambda k: Broken(), data_dir=tmp_path)
    r = TestClient(app, raise_server_exceptions=False).get("/api/items")
    assert r.status_code == 500 and "algo raro" in r.json()["detail"]


def test_default_data_dir_is_project_dir(monkeypatch, tmp_path):
    from app import main
    monkeypatch.delenv("CONTROLTORBOX_DATA_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    assert main.resolve_data_dir() == main.PROJECT_DIR / "data"


def test_tracks_clip_and_manual_status(setup, monkeypatch):
    client, _ = setup
    from app import language
    monkeypatch.setattr(language, "find_ffprobe", lambda custom=None: "/x/ffprobe")
    monkeypatch.setattr(language, "find_ffmpeg", lambda p=None: "/x/ffmpeg")
    links = []
    monkeypatch.setattr(TorboxClient, "download_link", lambda self, k, i, f: links.append((k, i, f)) or "http://x/f.mkv")
    monkeypatch.setattr(language, "probe_media", lambda url, ffprobe: {
        "duration": 5400.0,
        "tracks": [{"n": 0, "language": "und", "title": "", "codec": "ac3", "channels": 6}],
    })
    calls = []

    def fake_clip(url, track, start, duration, ffmpeg):
        calls.append((url, track, start, duration, ffmpeg))
        return b"ID3fake", "audio/mpeg"

    monkeypatch.setattr(language, "extract_audio_clip", fake_clip)

    r = client.get("/api/items/torrent/2/tracks").json()
    assert r["duration"] == 5400.0 and r["tracks"][0]["language"] == "und" and r["can_play"]
    assert r["status"] == "unknown"

    r = client.get("/api/items/torrent/2/clip", params={"track": 0, "start": 600, "duration": 30})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg" and r.content == b"ID3fake"
    client.get("/api/items/torrent/2/clip", params={"track": 0, "start": 600, "duration": 30})
    assert len(calls) == 1          # el fragmento se reutiliza
    assert len(links) == 1          # el enlace de TorBox también
    assert calls[0][1:] == (0, 600.0, 30.0, "/x/ffmpeg")

    assert client.get("/api/items/torrent/2/clip", params={"duration": 9999}).status_code == 422
    assert client.get("/api/items/foo/2/clip").status_code == 404

    # Marcar a mano tras escuchar: prevalece sobre el análisis y sobrevive a re-analizar
    assert client.put("/api/items/torrent/2/audio_status", json={"status": "es"}).status_code == 200
    item = next(i for i in client.get("/api/items").json()["items"] if i["id"] == 2)
    assert item["audio_status"] == "es" and item["audio_source"] == "manual"
    client.post("/api/analyze", json={"items": [{"kind": "torrent", "id": 2}]})
    item = next(i for i in client.get("/api/items").json()["items"] if i["id"] == 2)
    assert item["audio_status"] == "es" and item["audio_source"] == "manual"
    # Quitar la marca vuelve al resultado automático
    client.put("/api/items/torrent/2/audio_status", json={"status": None})
    item = next(i for i in client.get("/api/items").json()["items"] if i["id"] == 2)
    assert item["audio_source"] == "ffprobe" and item["audio_status"] == "unknown"
    assert client.put("/api/items/torrent/2/audio_status", json={"status": "x"}).status_code == 422


def test_items_include_file_list_and_date(tmp_path, monkeypatch):
    monkeypatch.setenv("TORBOX_API_KEY", "x")
    data = [{"id": 9, "name": "Show.S01", "size": 30, "created_at": "2026-03-01T10:00:00Z", "files": [
        {"id": 1, "name": "Show.S01/e1.mkv", "short_name": "e1.mkv", "size": 10},
        {"id": 2, "name": "Show.S01/e2.mkv", "short_name": "e2.mkv", "size": 20},
    ]}]
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={
        "success": True, "data": data if "torrents" in r.url.path else []}))
    app = create_app(client_factory=lambda k: TorboxClient(k, transport=transport), data_dir=tmp_path)
    item = TestClient(app).get("/api/items").json()["items"][0]
    assert item["created_at"] == "2026-03-01T10:00:00Z"
    assert item["file_list"] == [
        {"id": 2, "name": "e2.mkv", "size": 20, "is_video": True},
        {"id": 1, "name": "e1.mkv", "size": 10, "is_video": True},
    ]
    assert item["title"] == "Show · T1" and item["video_count"] == 2


def test_items_mark_duplicates(tmp_path, monkeypatch):
    monkeypatch.setenv("TORBOX_API_KEY", "x")
    torrents = [
        {"id": 1, "name": "Dune.Part.Two.2024.2160p.WEB-DL", "size": 18, "files": []},
        {"id": 2, "name": "Dune Part Two (2024) [1080p][Castellano]", "size": 9, "files": []},
        {"id": 3, "name": "Oppenheimer.2023.1080p", "size": 14, "files": []},
    ]
    usenet = [{"id": 7, "name": "Oppenheimer (2023) [4K]", "size": 30, "files": []}]
    def handler(r):
        data = torrents if "torrents" in r.url.path else usenet if "usenet" in r.url.path else []
        return httpx.Response(200, json={"success": True, "data": data})
    transport = httpx.MockTransport(handler)
    app = create_app(client_factory=lambda k: TorboxClient(k, transport=transport), data_dir=tmp_path)
    items = {(i["kind"], i["id"]): i for i in TestClient(app).get("/api/items").json()["items"]}
    assert items[("torrent", 1)]["duplicate_group"] == items[("torrent", 2)]["duplicate_group"] is not None
    assert items[("torrent", 3)]["duplicate_group"] == items[("usenet", 7)]["duplicate_group"]  # entre tipos
    assert items[("torrent", 1)]["duplicate_group"] != items[("torrent", 3)]["duplicate_group"]
    assert items[("usenet", 7)]["duplicate_label"] == "Oppenheimer (2023)"


def test_index_is_not_cached_and_assets_are_versioned(setup):
    client, _ = setup
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert "/static/app.js?v=" in r.text and "/static/style.css?v=" in r.text
    assert "{{APP_VERSION}}" not in r.text and '<meta name="app-version" content="' in r.text
    assert 'id="tabs"' in r.text


def _series_app(tmp_path, monkeypatch, user=None):
    monkeypatch.setenv("TORBOX_API_KEY", "x")
    series = [{"id": 9, "name": "The.Bear.S03.1080p.WEB", "size": 30, "files": [
        {"id": 1, "name": "B/The.Bear.S03E01.mkv", "short_name": "The.Bear.S03E01.mkv", "size": 10},
        {"id": 2, "name": "B/The.Bear.S03E02.mkv", "short_name": "The.Bear.S03E02.mkv", "size": 10},
        {"id": 3, "name": "B/Sample/sample.mkv", "short_name": "sample.mkv", "size": 1},
    ]}]

    def handler(r):
        path = r.url.path.removeprefix("/v1/api")
        if path == "/torrents/mylist":
            return httpx.Response(200, json={"success": True, "data": series})
        if path == "/torrents/requestdl":
            return httpx.Response(200, json={"success": True, "data": f"http://cdn/{r.url.params['file_id']}.mkv"})
        if path == "/user/me":
            return httpx.Response(200, json={"success": True, "data": user or {"plan": 2, "email": "x"}})
        return httpx.Response(200, json={"success": True, "data": []})

    transport = httpx.MockTransport(handler)
    app = create_app(client_factory=lambda k: TorboxClient(k, transport=transport), data_dir=tmp_path)
    return TestClient(app)


def test_series_is_analyzed_episode_by_episode(tmp_path, monkeypatch):
    from app import language
    client = _series_app(tmp_path, monkeypatch)
    monkeypatch.setattr(language, "find_tools", lambda custom=None: {"ffprobe": "/x/ffprobe", "ffmpeg": "/x/ffmpeg"})
    probed = []

    def fake_probe(tools, url):
        probed.append(url)
        lang = "spa" if url.endswith("/1.mkv") else "eng"
        return {"duration": 1500.0, "tracks": [{"n": 0, "language": lang, "title": "", "codec": "ac3", "channels": 6}]}

    monkeypatch.setattr(language, "probe_with", fake_probe)
    r = client.get("/api/items/torrent/9/tracks").json()
    assert sorted(probed) == ["http://cdn/1.mkv", "http://cdn/2.mkv"]          # sin el «sample»
    assert [(e["label"], e["status"]) for e in r["episodes"]] == [("T3 E1", "es"), ("T3 E2", "no_es")]
    assert r["status"] == "no_es"
    assert r["episode_summary"] == "1 de 2 episodios sin español"
    item = client.get("/api/items").json()["items"][0]
    assert item["audio_status"] == "no_es" and item["episode_summary"] == "1 de 2 episodios sin español"
    assert [e["label"] for e in item["episodes"]] == ["T3 E1", "T3 E2"]
    probed.clear()
    client.get("/api/items/torrent/9/tracks", params={"refresh": "true"})     # «refresh» vuelve a leer
    assert len(probed) == 2


def test_clip_of_a_specific_episode(tmp_path, monkeypatch):
    from app import language
    client = _series_app(tmp_path, monkeypatch)
    monkeypatch.setattr(language, "find_tools", lambda custom=None: {"ffprobe": None, "ffmpeg": "/x/ffmpeg"})
    urls = []
    monkeypatch.setattr(language, "extract_audio_clip", lambda url, t, s, d, ff: urls.append(url) or (b"x", "audio/mpeg"))
    assert client.get("/api/items/torrent/9/clip", params={"file_id": 2}).status_code == 200
    assert urls == ["http://cdn/2.mkv"]


def test_kept_survives_new_analysis(tmp_path, monkeypatch):
    from app import language
    client = _series_app(tmp_path, monkeypatch)
    assert client.put("/api/items/torrent/9/kept", json={"kept": True}).status_code == 200
    assert client.get("/api/items").json()["items"][0]["kept"] is True
    monkeypatch.setattr(language, "find_tools", lambda custom=None: {"ffprobe": "/x", "ffmpeg": "/y"})
    monkeypatch.setattr(language, "probe_with", lambda t, u: {"duration": 1.0, "tracks": []})
    client.get("/api/items/torrent/9/tracks", params={"refresh": "true"})
    assert client.get("/api/items").json()["items"][0]["kept"] is True
    client.put("/api/items/torrent/9/kept", json={"kept": False})
    assert client.get("/api/items").json()["items"][0]["kept"] is False


def test_account_plan_and_detected_limit(tmp_path, monkeypatch):
    client = _series_app(tmp_path, monkeypatch)
    assert client.get("/api/account").json() == {"plan": 2, "plan_name": "Pro", "storage_limit": None}
    client = _series_app(tmp_path / "b", monkeypatch, user={"plan": 3, "storage_limit": 1000})
    assert client.get("/api/account").json()["storage_limit"] == 1000 * 1024 ** 3


def test_download_info_and_stalled():
    from app.main import download_info
    d = download_info("torrent", {"download_state": "downloading", "progress": 0.4, "download_speed": 100, "seeds": 3,
                                  "eta": 60, "expires_at": "2026-12-01T00:00:00Z"})
    assert d["in_progress"] and not d["stalled"] and d["progress"] == 0.4 and d["eta"] == 60
    assert d["expires_at"] == "2026-12-01T00:00:00Z"
    assert download_info("torrent", {"downloadState": "stalled (no seeds)", "progress": 37})["stalled"]
    assert download_info("torrent", {"downloadState": "stalled", "progress": 37})["progress"] == 0.37
    assert download_info("torrent", {"download_state": "downloading", "seeds": 0, "download_speed": 0})["stalled"]
    assert not download_info("usenet", {"download_state": "downloading", "seeds": 0, "download_speed": 0})["stalled"]
    assert not download_info("torrent", {"download_state": "paused", "seeds": 0})["stalled"]
    done = download_info("usenet", {"download_state": "completed"})
    assert not done["in_progress"] and done["progress"] == 1.0


def test_control_and_queue_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("TORBOX_API_KEY", "x")
    calls = []

    def handler(r):
        path = r.url.path.removeprefix("/v1/api")
        if r.method == "POST":
            body = json.loads(r.read())
            calls.append((path, body))
            return httpx.Response(200, json={"success": True, "data": None})
        if path == "/queued/getqueued":
            # Ignora «type»: misma cola para cada tipo, con el tipo en el elemento.
            data = [{"id": 7, "name": "Show.S01.1080p", "created_at": "2026-11-22T10:00:00Z", "type": "usenet"}]
            return httpx.Response(200, json={"success": True, "data": data})
        return httpx.Response(200, json={"success": True, "data": []})

    import json
    transport = httpx.MockTransport(handler)
    client = TestClient(create_app(client_factory=lambda k: TorboxClient(k, transport=transport), data_dir=tmp_path))
    q = client.get("/api/queued").json()["queued"]
    assert q == [{"kind": "usenet", "id": 7, "name": "Show.S01.1080p", "title": "Show · T1", "created_at": "2026-11-22T10:00:00Z"}]
    assert client.post("/api/queued/usenet/7", json={"operation": "delete"}).status_code == 200
    assert calls[-1] == ("/queued/controlqueued", {"queued_id": 7, "operation": "delete"})
    assert client.post("/api/queued/usenet/7", json={"operation": "start"}).status_code == 200
    assert calls[-1] == ("/queued/controlqueued", {"queued_id": 7, "operation": "start"})
    assert client.post("/api/items/torrent/5/control", json={"operation": "reannounce"}).status_code == 200
    assert calls[-1] == ("/torrents/controltorrent", {"torrent_id": 5, "operation": "reannounce", "all": False})
    assert client.post("/api/items/torrent/5/control", json={"operation": "delete"}).status_code == 422  # borrar va por /api/delete


def test_items_without_state_are_finished():
    from app.main import download_info
    assert not download_info("torrent", {"name": "x"})["in_progress"]
    assert download_info("torrent", {"download_finished": False})["in_progress"]


# -- Peticiones a TorBox y seguridad --------------------------------------------
def _counting_app(tmp_path, monkeypatch, respond):
    monkeypatch.setenv("TORBOX_API_KEY", "x")
    seen = []

    def handler(r):
        seen.append(r)
        return respond(r)

    transport = httpx.MockTransport(handler)
    app = create_app(client_factory=lambda k: TorboxClient(k, transport=transport), data_dir=tmp_path)
    return TestClient(app, raise_server_exceptions=False), seen


def test_list_reads_every_page():
    data = [{"id": i} for i in range(2300)]

    def handler(r):
        o, n = int(r.url.params["offset"]), int(r.url.params["limit"])
        return httpx.Response(200, json={"success": True, "data": data[o:o + n]})

    assert len(TorboxClient("x", transport=httpx.MockTransport(handler)).list("torrent")) == 2300
    # Si el servidor ignorase «offset», no se repite ni se queda en bucle.
    same = httpx.MockTransport(lambda r: httpx.Response(200, json={"success": True, "data": data[:1000]}))
    assert len(TorboxClient("x", transport=same).list("torrent")) == 1000


def test_reads_retry_on_429_but_writes_do_not():
    calls = []

    def handler(r):
        calls.append(r.method)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, json={"success": False, "detail": "slow"})
        return httpx.Response(200, json={"success": True, "data": []})

    c = TorboxClient("x", transport=httpx.MockTransport(handler))
    waits = []
    c._sleep = waits.append
    assert c.list("torrent") == [] and waits == [3.0]
    calls.clear()
    with pytest.raises(TorboxError):
        c.delete("torrent", 1)
    assert calls == ["POST"]


def test_network_failure_of_one_kind_keeps_the_rest(tmp_path, monkeypatch):
    def respond(r):
        if "usenet" in r.url.path:
            raise httpx.ConnectError("https://secreto?token=x")
        return httpx.Response(200, json={"success": True, "data": [{"id": 1, "name": "A"}] if "torrents" in r.url.path else []})

    client, _ = _counting_app(tmp_path, monkeypatch, respond)
    body = client.get("/api/items").json()
    assert len(body["items"]) == 1
    assert len(body["errors"]) == 1 and "token" not in body["errors"][0]


def test_local_actions_do_not_reload_torbox(tmp_path, monkeypatch):
    def respond(r):
        data = [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}] if "torrents/mylist" in r.url.path else []
        return httpx.Response(200, json={"success": True, "data": data})

    client, seen = _counting_app(tmp_path, monkeypatch, respond)
    client.get("/api/items", params={"fresh": True})
    assert len(seen) == 3
    client.put("/api/items/torrent/1/audio_status", json={"status": "es"})
    client.get("/api/items")
    client.post("/api/delete", json={"items": [{"kind": "torrent", "id": 1}]})
    assert [i["id"] for i in client.get("/api/items").json()["items"]] == [2]
    assert [r.method for r in seen[3:]] == ["POST"]        # solo el borrado
    client.get("/api/items", params={"fresh": True})
    assert len(seen) == 7


def test_foreign_sites_and_hosts_are_rejected(setup):
    client, calls = setup
    body = {"items": [{"kind": "torrent", "id": 2}]}
    assert client.post("/api/delete", json=body, headers={"Origin": "https://malo.example"}).status_code == 403
    assert client.post("/api/delete", json=body, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/api/items", headers={"Host": "malo.example"}).status_code == 400
    assert calls == []
    assert client.post("/api/delete", json=body, headers={"Origin": "http://testserver"}).status_code == 200
    for host in ("localhost:8000", "192.168.1.20:8000", "[::1]:8000", "nas.local"):
        assert client.get("/api/status", headers={"Host": host}).status_code == 200


def test_security_and_cache_headers(setup):
    client, _ = setup
    r = client.get("/")
    assert "script-src 'self';" in r.headers["content-security-policy"] and "<script>" not in r.text
    assert "immutable" in client.get("/static/app.js?v=1").headers["cache-control"]
    assert client.get("/api/status").headers["cache-control"] == "no-store"


def test_remote_input_is_restricted_and_links_are_hidden():
    from app import language
    args = language.input_args("https://cdn/x.mkv")
    assert "hls" not in args[args.index("-format_whitelist") + 1] and "file" not in args[1]
    assert language.redact("falló https://cdn/x?token=abc: 403") == "falló (enlace) 403"
