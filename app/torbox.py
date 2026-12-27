"""Cliente mínimo de la API de TorBox (v1).

Cubre los tres tipos de descarga que ocupan almacenamiento:
torrents, usenet y descargas web.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import httpx

# httpx registra cada URL en nivel INFO y «requestdl» lleva el token en la URL:
# así nunca acaba en los registros, aunque se active el nivel INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)

DEFAULT_BASE_URL = "https://api.torbox.app/v1/api"
PAGE_SIZE = 1000   # máximo de elementos que TorBox devuelve por petición
MAX_PAGES = 50     # tope de seguridad
RETRY_STATUS = {429, 503}
MAX_RETRY_WAIT = 10.0


@dataclass(frozen=True)
class Kind:
    name: str            # "torrent" | "usenet" | "webdl"
    list_path: str
    control_path: str
    control_id_field: str
    requestdl_path: str
    requestdl_id_param: str


KINDS: dict[str, Kind] = {
    "torrent": Kind(
        "torrent",
        "/torrents/mylist",
        "/torrents/controltorrent",
        "torrent_id",
        "/torrents/requestdl",
        "torrent_id",
    ),
    "usenet": Kind(
        "usenet",
        "/usenet/mylist",
        "/usenet/controlusenetdownload",
        "usenet_id",
        "/usenet/requestdl",
        "usenet_id",
    ),
    "webdl": Kind(
        "webdl",
        "/webdl/mylist",
        "/webdl/controlwebdownload",
        "webdl_id",
        "/webdl/requestdl",
        "web_id",
    ),
}


class TorboxError(RuntimeError):
    pass


class TorboxClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not api_key:
            raise TorboxError("Falta la API key de TorBox (TORBOX_API_KEY).")
        self._api_key = api_key
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    # -- helpers -----------------------------------------------------------
    def _unwrap(self, resp: httpx.Response):
        try:
            payload = resp.json()
        except ValueError:
            raise TorboxError(f"Respuesta no válida de TorBox (HTTP {resp.status_code})")
        if not isinstance(payload, dict):
            raise TorboxError(f"Respuesta no válida de TorBox (HTTP {resp.status_code})")
        if resp.status_code >= 400 or not payload.get("success", False):
            detail = payload.get("detail") or payload.get("error") or resp.text[:200]
            raise TorboxError(f"TorBox: {detail} (HTTP {resp.status_code})")
        return payload.get("data")

    def _request(self, method: str, path: str, **kwargs):
        """Petición a TorBox. Los fallos de red salen como TorboxError (sin URL: lleva el token).

        Solo las lecturas se reintentan si TorBox pide esperar (429/503): repetir una
        operación como borrar no es seguro.
        """
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                resp = self._client.request(method, path, **kwargs)
            except httpx.TimeoutException:
                raise TorboxError("TorBox tarda demasiado en responder.") from None
            except httpx.HTTPError as exc:
                raise TorboxError(f"No se pudo contactar con TorBox ({type(exc).__name__}).") from None
            if resp.status_code in RETRY_STATUS and attempt < attempts - 1:
                self._sleep(retry_wait(resp.headers.get("retry-after"), attempt))
                continue
            return self._unwrap(resp)

    _sleep = staticmethod(time.sleep)

    def _list_all(self, path: str, **extra) -> list[dict]:
        """Recorre todas las páginas: TorBox devuelve como mucho 1000 elementos por petición."""
        out: list[dict] = []
        seen: set = set()
        for page in range(MAX_PAGES):
            params = {**extra, "bypass_cache": "true", "limit": PAGE_SIZE, "offset": page * PAGE_SIZE}
            data = self._request("GET", path, params=params) or []
            new = [d for d in data if d.get("id") not in seen]
            seen.update(d.get("id") for d in new)
            out += new
            # Sin elementos nuevos: el servidor ignora «offset».
            if len(data) < PAGE_SIZE or not new:
                break
        return out

    # -- API ---------------------------------------------------------------
    def list(self, kind: str) -> list[dict]:
        """Todos los elementos de un tipo, recién leídos (quien llama decide cuándo reutilizar)."""
        return self._list_all(KINDS[kind].list_path)

    def delete(self, kind: str, item_id: int) -> None:
        self.control(kind, item_id, "delete")

    def control(self, kind: str, item_id: int, operation: str) -> None:
        """Operaciones sobre una descarga: delete, reannounce, pause, resume."""
        k = KINDS[kind]
        self._request(
            "POST", k.control_path,
            # TorBox exige también "all" (False = solo este elemento).
            json={k.control_id_field: int(item_id), "operation": operation, "all": False},
        )

    def queued(self, kind: str) -> list[dict]:
        """Cola de TorBox (aún sin empezar) para un tipo de descarga."""
        return self._list_all("/queued/getqueued", type=kind)

    def control_queued(self, queued_id: int, operation: str) -> None:
        """Iniciar («start») o borrar («delete») algo de la cola (formato del SDK oficial)."""
        self._request("POST", "/queued/controlqueued", json={"queued_id": int(queued_id), "operation": operation})

    def account(self) -> dict:
        """Plan de la cuenta y, si TorBox lo indica, su límite de almacenamiento en bytes."""
        data = self._request("GET", "/user/me", params={"settings": "false"}) or {}
        return parse_account(data)

    def download_link(self, kind: str, item_id: int, file_id: int) -> str:
        k = KINDS[kind]
        link = self._request(
            "GET", k.requestdl_path,
            # Este endpoint solo admite el token como parámetro de la URL.
            params={
                "token": self._api_key,
                k.requestdl_id_param: int(item_id),
                "file_id": int(file_id),
                "redirect": "false",
            },
        )
        if not isinstance(link, str) or not link:
            raise TorboxError("TorBox no devolvió un enlace de descarga.")
        return link


def retry_wait(header: str | None, attempt: int) -> float:
    """Segundos de espera: lo que diga «Retry-After» o, si no, 1 s, 2 s…"""
    try:
        wait = float(header)
    except (TypeError, ValueError):
        wait = 2.0 ** attempt
    return max(0.0, min(MAX_RETRY_WAIT, wait))


PLAN_NAMES = {0: "Free", 1: "Essential", 2: "Pro", 3: "Standard"}


def parse_account(data: dict) -> dict:
    """La API documentada no da el almacenamiento máximo; si la respuesta real trae un
    campo numérico de almacenamiento y límite, se usa (en bytes, o en GB si es pequeño)."""
    plan = data.get("plan")
    plan = plan if isinstance(plan, int) else None
    limit = None
    for key, value in data.items():
        k = key.lower()
        about = "storage" in k or "space" in k or "quota" in k
        is_limit = "limit" in k or "max" in k or "total" in k or "quota" in k
        if about and is_limit and "used" not in k and isinstance(value, (int, float)) and value > 0:
            limit = int(value) if value > 1e7 else int(value * 1024 ** 3)
            break
    return {"plan": plan, "plan_name": PLAN_NAMES.get(plan), "storage_limit": limit}
