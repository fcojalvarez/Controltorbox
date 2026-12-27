"""Controltorbox: gestiona y limpia tu almacenamiento de TorBox."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from urllib.parse import urlsplit

from . import language
from . import titles
from .duplicates import find_duplicates
from .torbox import DEFAULT_BASE_URL, KINDS, TorboxClient, TorboxError

STATIC_DIR = Path(__file__).parent / "static"
PROJECT_DIR = Path(__file__).resolve().parent.parent
log = logging.getLogger("controltorbox")


def static_version() -> str:
    """Huella de los archivos de la interfaz: cambia en cuanto cambia alguno."""
    h = hashlib.sha1()
    for path in sorted(STATIC_DIR.iterdir()):
        if path.is_file():
            h.update(path.name.encode())
            h.update(path.read_bytes())
    return h.hexdigest()[:10]


def app_version() -> str:
    """Commit de git en uso (si la app se descargó con git) para mostrarlo en pantalla."""
    git = PROJECT_DIR / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = head[5:]
            ref_file = git / ref
            if ref_file.exists():
                return ref_file.read_text(encoding="utf-8").strip()[:7]
            packed = git / "packed-refs"
            if packed.exists():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if line.endswith(" " + ref):
                        return line[:7]
            return "desconocida"
        return head[:7]
    except OSError:
        return static_version()[:7]


class StorageError(RuntimeError):
    pass


def _writable_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def resolve_data_dir(explicit: Path | str | None = None) -> Path:
    """Carpeta donde se guardan ajustes y caché.

    Por defecto es <proyecto>/data (no depende de desde dónde se lance la app).
    Si no se puede escribir ahí, se usa ~/.controltorbox.
    """
    if explicit:
        return Path(explicit)
    env = os.environ.get("CONTROLTORBOX_DATA_DIR")
    if env:
        return Path(env)
    default = PROJECT_DIR / "data"
    if _writable_dir(default):
        return default
    fallback = Path.home() / ".controltorbox"
    log.warning("No se puede escribir en %s; usando %s", default, fallback)
    return fallback


def _load_dotenv(path: Path | None = None) -> None:
    if path is None:
        path = Path(".env") if Path(".env").exists() else PROJECT_DIR / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class AnalysisCache:
    """Guarda en disco el resultado del análisis de las pistas de audio."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        try:
            self._data: dict = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._data = {}

    def get(self, key: str) -> dict | None:
        return self._data.get(key)

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._data, separators=(",", ":")), encoding="utf-8")
        except OSError as exc:  # la caché es opcional: no rompemos nada
            log.warning("No se pudo guardar la caché de análisis: %s", exc)

    def set(self, key: str, value: dict) -> None:
        """Guarda un análisis nuevo conservando la marca manual, si la hay."""
        with self._lock:
            prev = self._data.get(key) or {}
            keep = {k: prev[k] for k in ("manual", "kept") if prev.get(k)}
            self._data[key] = {**value, **keep}
            self._save()

    def update(self, key: str, **fields) -> None:
        with self._lock:
            entry = dict(self._data.get(key) or {})
            for k, v in fields.items():
                if v is None:
                    entry.pop(k, None)
                else:
                    entry[k] = v
            if entry:
                self._data[key] = entry
            else:
                self._data.pop(key, None)
            self._save()

    def drop(self, keys: set[str]) -> None:
        with self._lock:
            found = [k for k in keys if self._data.pop(k, None) is not None]
            if found:
                self._save()


# ---------------------------------------------------------------------------
# Modelos
# ---------------------------------------------------------------------------
class SettingsStore:
    """Ajustes guardados desde la interfaz (p.ej. la API key de TorBox)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self._data: dict = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(self._data, dict):
                self._data = {}
        except (OSError, ValueError):
            self._data = {}

    def get(self, key: str, default=None):
        return self._data.get(key, default)

    def set(self, key: str, value) -> None:
        if value is None:
            self._data.pop(key, None)
        else:
            self._data[key] = value
        content = json.dumps(self._data, indent=2)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Escritura directa (sin renombrar un temporal): en Windows,
            # OneDrive o el antivirus pueden bloquear el renombrado.
            self.path.write_text(content, encoding="utf-8")
        except OSError as exc:
            raise StorageError(
                f"No se pudo guardar en {self.path}: {exc.strerror or exc}. "
                "Comprueba los permisos de la carpeta o define CONTROLTORBOX_DATA_DIR."
            ) from exc
        try:
            os.chmod(self.path, 0o600)  # contiene la API key
        except OSError:
            pass


def mask_key(key: str) -> str:
    if not key:
        return ""
    return ("•" * 8) + key[-4:] if len(key) > 4 else "•" * len(key)


class ItemRef(BaseModel):
    kind: str = Field(pattern="^(torrent|usenet|webdl)$")
    id: int


class ItemsRequest(BaseModel):
    items: list[ItemRef]


class SettingsRequest(BaseModel):
    api_key: str = Field(min_length=1, max_length=512)


class ControlRequest(BaseModel):
    operation: str = Field(pattern="^(reannounce|pause|resume)$")


class QueuedControlRequest(BaseModel):
    operation: str = Field(pattern="^(start|delete)$")


class KeptRequest(BaseModel):
    kept: bool


class ManualStatusRequest(BaseModel):
    status: str | None = Field(default=None, pattern="^(es|no_es)$")


# ---------------------------------------------------------------------------
# Lógica
# ---------------------------------------------------------------------------
def _key(kind: str, item_id) -> str:
    return f"{kind}:{item_id}"


def episode_summary(episodes: list[dict]) -> str | None:
    """«Los 10 episodios con español», «2 de 10 episodios sin español»…"""
    if not episodes:
        return None
    n = len(episodes)
    no_es = sum(1 for e in episodes if e.get("status") == language.NO_ES)
    unk = sum(1 for e in episodes if e.get("status") == language.UNKNOWN)
    if no_es == 0 and unk == 0:
        return f"Los {n} episodios con español"
    if no_es == n:
        return "Ningún episodio con español"
    parts = []
    if no_es:
        parts.append(f"{no_es} de {n} episodios sin español")
    if unk:
        parts.append(f"{unk} sin poder leer")
    return " · ".join(parts)


def _field(raw: dict, *keys, default=None):
    """TorBox puede devolver los campos en snake_case o camelCase."""
    for k in keys:
        if raw.get(k) is not None:
            return raw[k]
    return default


FINISHED_STATES = {"completed", "cached", "uploading", "seeding"}


def download_info(kind: str, raw: dict) -> dict:
    """Estado de la descarga: progreso, velocidad, fuentes, atascada…"""
    state = str(_field(raw, "download_state", "downloadState", default="") or "")
    flag = _field(raw, "download_finished", "downloadFinished")
    # Sin ningún dato de estado se da por terminado (no se inventan descargas en curso).
    finished = bool(flag) or state.lower() in FINISHED_STATES or (flag is None and not state)
    progress = _field(raw, "progress")
    if isinstance(progress, (int, float)):
        progress = progress / 100 if progress > 1 else progress
        progress = max(0.0, min(1.0, float(progress)))
    else:
        progress = 1.0 if finished else 0.0
    speed = int(_field(raw, "download_speed", "downloadSpeed", default=0) or 0)
    seeds = _field(raw, "seeds")
    availability = _field(raw, "availability")
    paused = "pause" in state.lower()
    stalled = False
    if not finished and not paused:
        s = state.lower()
        if any(w in s for w in ("stalled", "error", "missing", "failed")):
            stalled = True
        elif kind == "torrent":  # Usenet no tiene «seeds»
            no_sources = seeds == 0 or (isinstance(availability, (int, float)) and availability < 1)
            stalled = no_sources and speed == 0
    eta = _field(raw, "eta")
    return {
        "state": state,
        "in_progress": not finished,
        "progress": progress,
        "download_speed": speed,
        "eta": eta if isinstance(eta, (int, float)) and eta > 0 else None,
        "seeds": seeds,
        "peers": _field(raw, "peers"),
        "availability": availability,
        "paused": paused,
        "stalled": stalled,
        "expires_at": _field(raw, "expires_at", "expiresAt"),
    }


def build_item(kind: str, raw: dict, cache: AnalysisCache) -> dict:
    files = raw.get("files") or []
    main = language.pick_main_video(files)
    videos = language.video_files(files)
    main_name = (main or {}).get("short_name") or (main or {}).get("name") or ""
    name_guess = language.guess_from_name(raw.get("name") or "", main_name)

    analysis = cache.get(_key(kind, raw.get("id"))) or {}
    if analysis.get("manual"):
        audio_status, source = analysis["manual"], "manual"
    elif analysis.get("status"):
        audio_status, source = analysis["status"], "ffprobe"
    else:
        audio_status, source = name_guess, "nombre"

    name = raw.get("name") or main_name or f"{kind} {raw.get('id')}"
    episodes = analysis.get("episodes") or []
    return {
        "kind": kind,
        "id": raw.get("id"),
        "name": name,
        "title": titles.clean(name),
        "quality": titles.quality(name),
        **download_info(kind, raw),
        "kept": bool(analysis.get("kept")),
        "analyzed": "tracks" in analysis,
        "video_count": len(videos),
        "episodes": [
            {"file_id": e.get("file_id"), "label": titles.episode_label(e.get("name") or ""), "status": e.get("status")}
            for e in episodes
        ],
        "episode_summary": episode_summary(episodes),
        "size": raw.get("size") or sum((f.get("size") or 0) for f in files),
        "created_at": raw.get("created_at"),
        "state": raw.get("download_state") or ("completed" if raw.get("download_finished") else ""),
        "hash": raw.get("hash") or "",
        "files": len(files),
        "file_list": sorted(
            (
                {"id": f.get("id"), "name": f.get("short_name") or f.get("name") or "", "size": f.get("size") or 0,
                 "is_video": language.is_video_file(f)}
                for f in files
            ),
            key=lambda f: f["size"],
            reverse=True,
        ),
        "has_video": main is not None,
        "main_file": main_name,
        "audio_status": audio_status,
        "audio_source": source,
        "audio_languages": analysis.get("languages", []),
        "audio_auto_status": analysis.get("status") or name_guess,
        "analysis_error": analysis.get("error"),
    }


def error_text(exc: Exception, limit: int = 300) -> str:
    """Mensaje para la interfaz, sin enlaces de descarga."""
    return language.redact(str(exc))[:limit]


# ---------------------------------------------------------------------------
# Seguridad de la web local
# ---------------------------------------------------------------------------
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; media-src 'self' blob:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def allowed_host(host: str, extra: set[str]) -> bool:
    """¿Se puede servir la app en esta dirección?

    Se aceptan IP, nombres de la red local (sin punto, .local, .lan, .home, .internal) y los de
    CONTROLTORBOX_ALLOWED_HOSTS. Un dominio de internet apuntado a tu equipo («DNS rebinding»)
    no entra: esa web podría leer y borrar tu TorBox si el token está en .env.
    """
    try:
        name = (urlsplit(f"//{host}").hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return "." not in name or name.endswith((".local", ".localhost", ".lan", ".home", ".home.arpa", ".internal")) or name in extra


def same_origin(headers) -> bool:
    """Las peticiones que cambian algo solo se aceptan desde la propia app."""
    if headers.get("sec-fetch-site") in ("cross-site", "same-site"):
        return False
    origin = headers.get("origin")
    return origin is None or urlsplit(origin).netloc.lower() == headers.get("host", "").lower()


def create_app(client_factory=None, data_dir: Path | None = None) -> FastAPI:
    _load_dotenv()
    data_dir = resolve_data_dir(data_dir)
    cache = AnalysisCache(data_dir / "analysis.json")
    settings = SettingsStore(data_dir / "settings.json")

    def current_api_key(browser_token: str | None = None) -> tuple[str, str]:
        """Devuelve (clave, origen).

        Prioridad: token guardado en el navegador (cabecera X-Torbox-Token),
        token guardado en el servidor por versiones anteriores, y .env.
        """
        if browser_token and browser_token.strip():
            return browser_token.strip(), "navegador"
        saved = settings.get("api_key") or ""
        if saved:
            return saved, "ajustes"
        env = os.environ.get("TORBOX_API_KEY", "")
        return env, ("env" if env else "")

    def make_client(api_key: str):
        if client_factory is not None:
            return client_factory(api_key)
        return TorboxClient(api_key, os.environ.get("TORBOX_BASE_URL", DEFAULT_BASE_URL))

    app = FastAPI(title="Controltorbox", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    extra_hosts = {h.strip().lower() for h in os.environ.get("CONTROLTORBOX_ALLOWED_HOSTS", "").split(",") if h.strip()}

    @app.middleware("http")
    async def protect(request, call_next):
        if not allowed_host(request.headers.get("host", ""), extra_hosts):
            response = JSONResponse(status_code=400, content={
                "detail": "Dirección no permitida. Si usas un dominio propio, añádelo a CONTROLTORBOX_ALLOWED_HOSTS."})
        elif request.method not in ("GET", "HEAD", "OPTIONS") and not same_origin(request.headers):
            response = JSONResponse(status_code=403, content={"detail": "Petición de otro sitio web rechazada."})
        else:
            response = await call_next(request)
            if request.url.path.startswith("/static/") and "v" in request.query_params and response.status_code == 200:
                # La URL lleva la huella del contenido: el navegador no necesita volver a pedirla.
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            elif request.url.path.startswith("/api/"):
                response.headers.setdefault("Cache-Control", "no-store")
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(StorageError)
    async def storage_error(request, exc: StorageError):
        log.error("%s", exc)
        return JSONResponse(status_code=500, content={"detail": str(exc)})

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc: Exception):
        # Siempre devolvemos JSON con la causa para que la interfaz la muestre.
        log.exception("Error inesperado en %s", request.url.path)
        return JSONResponse(
            status_code=500,
            content={"detail": f"Error interno: {type(exc).__name__}: {error_text(exc)}"},
        )

    # -- conexión con TorBox -------------------------------------------------
    # Un cliente por token, reutilizado: evita abrir una conexión TLS nueva en cada petición.
    clients: OrderedDict[str, object] = OrderedDict()
    # Últimas listas leídas de TorBox. Las acciones locales (marcar, conservar, analizar,
    # escuchar) trabajan sobre ellas sin volver a pedir toda la biblioteca.
    raw_lists: dict[tuple[str, str], tuple[float, list[dict]]] = {}
    LIST_TTL = 10 * 60
    lock = threading.Lock()

    def account_id(api_key: str) -> str:
        return hashlib.sha256(api_key.encode()).hexdigest()

    def get_client(x_torbox_token: str | None = Header(default=None)):
        api_key = current_api_key(x_torbox_token)[0]
        who = account_id(api_key)
        with lock:
            client = clients.get(who)
            if client is None:
                try:
                    client = make_client(api_key)
                except TorboxError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                client.account_id = who
                clients[who] = client
                while len(clients) > 4:
                    old, _ = clients.popitem(last=False)
                    for k in [k for k in raw_lists if k[0] == old]:
                        raw_lists.pop(k, None)
            clients.move_to_end(who)
        return client

    def raw_list(client, kind: str, fresh: bool = False) -> list[dict]:
        k = (client.account_id, kind)
        entry = raw_lists.get(k)
        if not fresh and entry and time.monotonic() - entry[0] < LIST_TTL:
            return entry[1]
        data = client.list(kind)
        raw_lists[k] = (time.monotonic(), data)
        return data

    def for_each_kind(fn) -> list[tuple[str, object, str | None]]:
        """Ejecuta fn(tipo) a la vez para los tres tipos: [(tipo, resultado, error)]."""
        def one(kind: str):
            try:
                return kind, fn(kind), None
            except TorboxError as exc:
                return kind, [], str(exc)

        with ThreadPoolExecutor(max_workers=len(KINDS)) as pool:
            return list(pool.map(one, KINDS))

    def _fetch_all(client, fresh: bool) -> tuple[list[dict], list[str]]:
        items, errors = [], []
        for kind, raws, error in for_each_kind(lambda k: raw_list(client, k, fresh)):
            if error:
                errors.append(f"{kind}: {error}")
            items += [build_item(kind, raw, cache) for raw in raws]
        if errors and not items:
            raise HTTPException(status_code=502, detail="; ".join(errors))
        return items, errors

    @app.get("/api/status")
    def status(x_torbox_token: str | None = Header(default=None)):
        key, source = current_api_key(x_torbox_token)
        return {
            "version": app_version(),
            "api_key_configured": bool(key),
            "api_key_source": source,
            "api_key_masked": mask_key(key),
            # True si se puede analizar (con ffprobe o, si no, con ffmpeg)
            "ffprobe": any(tools().values()),
        }

    def tools() -> dict:
        return language.find_tools()

    @app.get("/api/settings")
    def get_settings(x_torbox_token: str | None = Header(default=None)):
        key, source = current_api_key(x_torbox_token)
        return {
            "api_key_configured": bool(key),
            "api_key_masked": mask_key(key),
            "api_key_source": source,
        }

    @app.put("/api/settings")
    def save_settings(req: SettingsRequest):
        key = req.api_key.strip()
        if not key:
            raise HTTPException(status_code=400, detail="La API key no puede estar vacía.")
        # Solo se comprueba que funciona: el navegador la guarda en localStorage.
        try:
            client = make_client(key)
            try:
                client.list("torrent")
            finally:
                client.close()
        except TorboxError as exc:
            raise HTTPException(status_code=400, detail=f"La API key no es válida: {exc}")
        except Exception as exc:  # noqa: BLE001 - errores de red
            raise HTTPException(status_code=502, detail=f"No se pudo contactar con TorBox: {exc}")
        return get_settings(key)

    @app.delete("/api/settings/api_key")
    def clear_api_key():
        # Borra el token que guardaban en el servidor versiones anteriores.
        if settings.get("api_key"):
            settings.set("api_key", None)
        return get_settings(None)

    @app.get("/api/items")
    def list_items(fresh: bool = False, client=Depends(get_client)):
        """`fresh=true` vuelve a leer TorBox; si no, se reutiliza la última lectura."""
        items, errors = _fetch_all(client, fresh)
        items.sort(key=lambda i: i["size"] or 0, reverse=True)
        dups = find_duplicates(items)
        for it in items:
            d = dups.get(_key(it["kind"], it["id"]))
            it["duplicate_group"] = d["group"] if d else None
            it["duplicate_label"] = d["label"] if d else None
        return {"items": items, "errors": errors}

    # -- análisis y escucha ------------------------------------------------
    links: dict[tuple, tuple[float, str]] = {}
    clips: OrderedDict[tuple, tuple[bytes, str]] = OrderedDict()
    LINK_TTL = 30 * 60

    def link_for(client, kind: str, item_id: int, file_id: int) -> str:
        """Enlace de descarga de TorBox, reutilizado durante un rato."""
        k = (client.account_id, kind, item_id, file_id)
        now = time.monotonic()
        for old in [x for x, (t, _) in list(links.items()) if now - t >= LINK_TTL]:
            links.pop(old, None)
        hit = links.get(k)
        if hit:
            return hit[1]
        url = client.download_link(kind, item_id, file_id)
        links[k] = (now, url)
        return url

    def probe_item(client, tl: dict, kind: str, raw: dict) -> dict:
        """Lee las pistas. En una serie con varios episodios lee cada uno."""
        files = raw.get("files") or []
        videos = language.video_files(files)
        if not videos:
            result = {"status": language.UNKNOWN, "languages": [], "tracks": [], "episodes": [], "error": "Sin archivo de vídeo"}
        elif len(videos) == 1:
            info = language.probe_with(tl, link_for(client, kind, raw["id"], videos[0]["id"]))
            langs = [t["language"] for t in info["tracks"]]
            result = {
                "status": language.classify_audio_languages(langs),
                "languages": langs,
                "tracks": info["tracks"],
                "duration": info["duration"],
                "episodes": [],
                "error": None,
            }
        else:
            def one(f: dict) -> dict:
                name = f.get("short_name") or (f.get("name") or "").rsplit("/", 1)[-1]
                try:
                    info = language.probe_with(tl, link_for(client, kind, raw["id"], f["id"]))
                    langs = [t["language"] for t in info["tracks"]]
                    return {"file_id": f["id"], "name": name, "status": language.classify_audio_languages(langs),
                            "languages": langs, "tracks": info["tracks"], "duration": info["duration"], "error": None}
                except Exception as exc:  # noqa: BLE001 - se informa por episodio
                    return {"file_id": f["id"], "name": name, "status": language.UNKNOWN,
                            "languages": [], "tracks": [], "duration": None, "error": error_text(exc, 200)}

            with ThreadPoolExecutor(max_workers=3) as pool:
                episodes = list(pool.map(one, videos))
            if all(e["error"] for e in episodes):
                raise RuntimeError(f"No se pudo leer ningún episodio: {episodes[0]['error']}")
            first = next(e for e in episodes if not e["error"])
            result = {
                "status": language.combine([e["status"] for e in episodes]),
                "languages": sorted({lang for e in episodes for lang in e["languages"]}),
                "tracks": first["tracks"],
                "duration": first["duration"],
                "episodes": episodes,
                "error": None,
            }
        cache.set(_key(kind, raw.get("id")), result)
        return result

    def find_raw(client, kind: str, item_id: int) -> dict:
        try:
            for fresh in (False, True):   # si no está en la última lectura, se vuelve a pedir
                for raw in raw_list(client, kind, fresh):
                    if raw.get("id") == item_id:
                        return raw
        except TorboxError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        raise HTTPException(status_code=404, detail="No encontrado en TorBox")

    def require_tools() -> dict:
        tl = tools()
        if not any(tl.values()):
            raise HTTPException(
                status_code=400,
                detail="No se encuentra ffmpeg. Ejecuta «pip install -r requirements.txt» (lo instala solo) y reinicia la app.",
            )
        return tl

    @app.get("/api/items/{kind}/{item_id}/tracks")
    def item_tracks(kind: str, item_id: int, refresh: bool = False, client=Depends(get_client)):
        if kind not in KINDS:
            raise HTTPException(status_code=404, detail="Tipo desconocido")
        entry = cache.get(_key(kind, item_id)) or {}
        if "tracks" not in entry or refresh:
            tl = require_tools()
            raw = find_raw(client, kind, item_id)
            try:
                probe_item(client, tl, kind, raw)
            except TorboxError as exc:
                raise HTTPException(status_code=502, detail=str(exc))
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=502, detail=f"No se pudo leer el archivo: {error_text(exc)}")
            entry = cache.get(_key(kind, item_id)) or {}
        return {
            "tracks": entry.get("tracks", []),
            "episodes": [
                {**e, "label": titles.episode_label(e.get("name") or "")} for e in entry.get("episodes") or []
            ],
            "episode_summary": episode_summary(entry.get("episodes") or []),
            "duration": entry.get("duration"),
            "status": entry.get("status"),
            "manual": entry.get("manual"),
            "error": entry.get("error"),
            "can_play": tools()["ffmpeg"] is not None,
        }

    @app.get("/api/items/{kind}/{item_id}/clip")
    def item_clip(
        kind: str, item_id: int,
        track: int = Query(0, ge=0, le=64),
        start: float = Query(0, ge=0, le=24 * 3600),
        duration: float = Query(30, ge=5, le=90),
        file_id: int | None = Query(None),
        client=Depends(get_client),
    ):
        if kind not in KINDS:
            raise HTTPException(status_code=404, detail="Tipo desconocido")
        ffmpeg = tools()["ffmpeg"]
        if not ffmpeg:
            raise HTTPException(status_code=400, detail="No se encuentra ffmpeg (necesario para escuchar el audio).")
        ck = (client.account_id, kind, item_id, file_id, track, round(start), round(duration))
        with lock:
            clip = clips.get(ck)
        if clip is None:
            raw = find_raw(client, kind, item_id)
            files = raw.get("files") or []
            target = next((f for f in files if f.get("id") == file_id), None) if file_id is not None else language.pick_main_video(files)
            if target is None:
                raise HTTPException(status_code=400, detail="Este elemento no tiene archivo de vídeo")
            try:
                url = link_for(client, kind, item_id, target["id"])
                clip = language.extract_audio_clip(url, track, start, duration, ffmpeg)
            except TorboxError as exc:
                raise HTTPException(status_code=502, detail=str(exc))
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=502, detail=f"No se pudo extraer el audio: {error_text(exc)}")
        with lock:
            clips[ck] = clip
            clips.move_to_end(ck)
            while len(clips) > 12:
                clips.popitem(last=False)
        data, mime = clip
        return Response(content=data, media_type=mime, headers={
            "Cache-Control": "private, max-age=600",
            "Content-Encoding": "identity",   # el audio ya va comprimido: sin gzip
        })

    @app.put("/api/items/{kind}/{item_id}/audio_status")
    def set_manual_status(kind: str, item_id: int, req: ManualStatusRequest):
        if kind not in KINDS:
            raise HTTPException(status_code=404, detail="Tipo desconocido")
        cache.update(_key(kind, item_id), manual=req.status)
        return {"ok": True, "manual": req.status}

    @app.put("/api/items/{kind}/{item_id}/kept")
    def set_kept(kind: str, item_id: int, req: KeptRequest):
        """Marcar como «conservado» al revisar: no vuelve a salir en «Para limpiar»."""
        if kind not in KINDS:
            raise HTTPException(status_code=404, detail="Tipo desconocido")
        cache.update(_key(kind, item_id), kept=True if req.kept else None)
        return {"ok": True, "kept": req.kept}

    @app.post("/api/items/{kind}/{item_id}/control")
    def control_item(kind: str, item_id: int, req: ControlRequest, client=Depends(get_client)):
        """Reanunciar un torrent atascado, o pausar/reanudar una descarga."""
        if kind not in KINDS:
            raise HTTPException(status_code=404, detail="Tipo desconocido")
        try:
            client.control(kind, item_id, req.operation)
        except TorboxError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        return {"ok": True}

    @app.get("/api/queued")
    def list_queued(client=Depends(get_client)):
        """Cola de TorBox de los tres tipos (si uno falla, se ignora)."""
        out, seen = [], set()
        for kind, queue, _ in for_each_kind(client.queued):
            for q in queue:
                # Si el elemento dice su tipo, manda; y sin repetidos por si TorBox ignora «type».
                k = str(q.get("type") or "").lower()
                k = k if k in KINDS else kind
                if (k, q.get("id")) in seen:
                    continue
                seen.add((k, q.get("id")))
                out.append({
                    "kind": k, "id": q.get("id"), "name": q.get("name") or f"{k} en cola",
                    "title": titles.clean(q.get("name") or ""),
                    "created_at": _field(q, "created_at", "createdAt"),
                })
        return {"queued": out}

    @app.post("/api/queued/{kind}/{queued_id}")
    def control_queued(kind: str, queued_id: int, req: QueuedControlRequest, client=Depends(get_client)):
        if kind not in KINDS:
            raise HTTPException(status_code=404, detail="Tipo desconocido")
        try:
            client.control_queued(queued_id, req.operation)
        except TorboxError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        return {"ok": True}

    @app.get("/api/account")
    def account(client=Depends(get_client)):
        try:
            return client.account()
        except TorboxError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @app.post("/api/analyze")
    def analyze(req: ItemsRequest, client=Depends(get_client)):
        tl = require_tools()
        wanted = {_key(r.kind, r.id) for r in req.items}
        raws = {}
        for kind in {r.kind for r in req.items}:
            try:
                found = raw_list(client, kind)
            except TorboxError as exc:
                raise HTTPException(status_code=502, detail=str(exc))
            for raw in found:
                if _key(kind, raw.get("id")) in wanted:
                    raws[_key(kind, raw.get("id"))] = (kind, raw)

        def work(key: str) -> dict:
            if key not in raws:
                return {"key": key, "error": "No encontrado en TorBox"}
            kind, raw = raws[key]
            try:
                result = probe_item(client, tl, kind, raw)
            except Exception as exc:  # noqa: BLE001 - se informa al usuario
                return {"key": key, "error": error_text(exc)}
            return {"key": key, **result}

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(work, sorted(wanted)))
        return {"results": results}

    @app.post("/api/delete")
    def delete(req: ItemsRequest, client=Depends(get_client)):
        def one(ref: ItemRef) -> dict:
            try:
                client.delete(ref.kind, ref.id)
            except TorboxError as exc:
                return {"kind": ref.kind, "id": ref.id, "ok": False, "error": str(exc)}
            return {"kind": ref.kind, "id": ref.id, "ok": True}

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(one, req.items))
        gone = {_key(x["kind"], x["id"]) for x in results if x["ok"]}
        cache.drop(gone)
        # Se quitan de la última lectura: no hace falta volver a pedir la lista.
        for kind in KINDS:
            entry = raw_lists.get((client.account_id, kind))
            if entry:
                raw_lists[(client.account_id, kind)] = (
                    entry[0], [raw for raw in entry[1] if _key(kind, raw.get("id")) not in gone])
        return {"results": results}

    @app.get("/")
    def index():
        # Se sirve sin caché y con los recursos versionados, para que tras
        # actualizar la app el navegador nunca muestre la versión anterior.
        version = static_version()
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        html = html.replace("/static/style.css", f"/static/style.css?v={version}")
        html = html.replace("/static/app.js", f"/static/app.js?v={version}")
        html = html.replace("{{APP_VERSION}}", app_version())
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


app = create_app()
