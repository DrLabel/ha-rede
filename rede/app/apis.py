"""Clientes das APIs do pfSense (REST API v2, pfrest.org) e do Omada Controller (Open API)."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import aiohttp

_LOGGER = logging.getLogger("rede.apis")


class ApiError(Exception):
    """Erro devolvido por uma das APIs, com mensagem legível."""


class PfSense:
    def __init__(self, session: aiohttp.ClientSession, url: str, api_key: str, ssl: bool) -> None:
        self._s = session
        self._base = url.rstrip("/") + "/api/v2/"
        self._headers = {"X-API-Key": api_key}
        self._ssl = ssl

    async def _req(self, method: str, path: str, params: dict | None = None, body: Any = None) -> Any:
        async with self._s.request(
            method,
            self._base + path,
            params=params,
            json=body,
            headers=self._headers,
            ssl=self._ssl,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as r:
            try:
                data = await r.json(content_type=None)
            except Exception as err:  # resposta não-JSON (ex. página de login)
                raise ApiError(f"pfSense {method} {path}: HTTP {r.status}, resposta inválida") from err
        if not isinstance(data, dict) or data.get("code") != 200:
            msg = data.get("message") if isinstance(data, dict) else str(data)
            raise ApiError(f"pfSense {method} {path}: {msg or 'erro desconhecido'}")
        return data.get("data")

    async def get(self, path: str, **params: Any) -> Any:
        return await self._req("GET", path, params={k: str(v) for k, v in params.items()} or None)

    async def post(self, path: str, body: dict) -> Any:
        return await self._req("POST", path, body=body)

    async def patch(self, path: str, body: dict) -> Any:
        return await self._req("PATCH", path, body=body)

    async def delete(self, path: str, **params: Any) -> Any:
        return await self._req("DELETE", path, params={k: str(v) for k, v in params.items()})

    # --- leitura ---------------------------------------------------------
    async def interfaces(self) -> list[dict]:
        return await self.get("interfaces")

    async def vlans(self) -> list[dict]:
        return await self.get("interface/vlans")

    async def leases(self) -> list[dict]:
        return await self.get("status/dhcp_server/leases")

    async def arp(self) -> list[dict]:
        return await self.get("diagnostics/arp_table")

    async def dhcp_servers(self) -> list[dict]:
        return await self.get("services/dhcp_servers")

    async def static_mappings(self, iface: str) -> list[dict]:
        return await self.get("services/dhcp_server/static_mappings", parent_id=iface, limit=0)

    async def haproxy_frontends(self) -> list[dict]:
        return await self.get("services/haproxy/frontends")

    async def haproxy_backends(self) -> list[dict]:
        return await self.get("services/haproxy/backends")

    # --- escrita ---------------------------------------------------------
    async def dhcp_apply(self) -> None:
        await self.post("services/dhcp_server/apply", {})

    async def haproxy_apply(self) -> None:
        await self.post("services/haproxy/apply", {})


class Omada:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str,
        omadac_id: str,
        client_id: str,
        client_secret: str,
        ssl: bool,
    ) -> None:
        self._s = session
        self._url = url.rstrip("/")
        self._cid = omadac_id
        self._client_id = client_id
        self._secret = client_secret
        self._ssl = ssl
        self._token: str | None = None
        self._token_exp = 0.0
        self._site: str | None = None
        self._lock = asyncio.Lock()

    async def _auth(self, force: bool = False) -> str:
        async with self._lock:
            if self._token and not force and time.monotonic() < self._token_exp:
                return self._token
            async with self._s.post(
                f"{self._url}/openapi/authorize/token",
                params={"grant_type": "client_credentials"},
                json={"omadacId": self._cid, "client_id": self._client_id, "client_secret": self._secret},
                ssl=self._ssl,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                try:
                    data = await r.json(content_type=None)
                except Exception as err:
                    raise ApiError(f"Omada: autenticação devolveu HTTP {r.status} sem JSON") from err
            if not isinstance(data, dict) or data.get("errorCode") != 0:
                data = data if isinstance(data, dict) else {}
                raise ApiError(f"Omada: autenticação falhou ({data.get('msg')})")
            res = data["result"]
            self._token = res["accessToken"]
            # renovar um minuto antes de expirar
            self._token_exp = time.monotonic() + max(60, int(res.get("expiresIn", 7200)) - 60)
            return self._token

    async def _req(self, method: str, path: str, params: dict | None = None, body: Any = None, _retry: bool = True) -> Any:
        token = await self._auth()
        async with self._s.request(
            method,
            f"{self._url}/openapi/{path}",
            params=params,
            json=body,
            headers={"Authorization": f"AccessToken={token}"},
            ssl=self._ssl,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as r:
            try:
                data = await r.json(content_type=None)
            except Exception as err:
                raise ApiError(f"Omada {method} {path}: HTTP {r.status}, resposta inválida") from err
        if not isinstance(data, dict):
            raise ApiError(f"Omada {method} {path}: resposta inesperada")
        code = data.get("errorCode")
        # -44112 / -44113 / -44106: token expirado ou inválido
        if code in (-44112, -44113, -44106, -44111) and _retry:
            await self._auth(force=True)
            return await self._req(method, path, params, body, _retry=False)
        if code != 0:
            raise ApiError(f"Omada {method} {path}: {data.get('msg')} ({code})")
        return data.get("result")

    async def site(self) -> str:
        if self._site is None:
            res = await self._req("GET", f"v1/{self._cid}/sites", params={"page": 1, "pageSize": 100})
            sites = res.get("data") or []
            if not sites:
                raise ApiError("Omada: nenhum site encontrado")
            self._site = sites[0]["siteId"]
        return self._site

    async def _paged(self, path: str, page_size: int = 500) -> list[dict]:
        out: list[dict] = []
        page = 1
        while True:
            res = await self._req("GET", path, params={"page": page, "pageSize": page_size})
            if isinstance(res, list):
                return res
            data = res.get("data") or []
            out.extend(data)
            total = res.get("totalRows", len(out))
            if not data or len(out) >= total:
                return out
            page += 1

    async def clients(self) -> list[dict]:
        site = await self.site()
        return await self._paged(f"v1/{self._cid}/sites/{site}/clients")

    async def devices(self) -> list[dict]:
        site = await self.site()
        return await self._paged(f"v1/{self._cid}/sites/{site}/devices")

    async def uplinks(self, macs: list[str]) -> list[dict]:
        if not macs:
            return []
        site = await self.site()
        res = await self._req("POST", f"v1/{self._cid}/sites/{site}/devices/uplink-info", body={"deviceMacs": macs})
        return res or []

    async def topology(self) -> dict:
        """Árvore do Omada (v2): topologyNodes com canais/uplinks e topologyEdges (incluindo mesh)."""
        site = await self.site()
        return await self._req("GET", f"v2/{self._cid}/sites/{site}/topology") or {}

    async def set_client_name(self, mac: str, name: str) -> None:
        site = await self.site()
        await self._req("PATCH", f"v1/{self._cid}/sites/{site}/clients/{omada_mac(mac)}/name", body={"name": name})

    async def client(self, mac: str) -> dict:
        """Detalhe de um cliente (inclui clientLockToApSetting, que a lista não traz)."""
        site = await self.site()
        return await self._req("GET", f"v1/{self._cid}/sites/{site}/clients/{omada_mac(mac)}") or {}

    async def reconnect(self, mac: str) -> None:
        """Desliga o cliente do Wi-Fi para ele voltar a ligar-se (normalmente ao AP com melhor sinal)."""
        site = await self.site()
        await self._req("POST", f"v1/{self._cid}/sites/{site}/clients/{omada_mac(mac)}/reconnect", body={})

    async def lock_to_ap(self, mac: str, ap_macs: list[str]) -> None:
        """Prende o cliente aos APs indicados; lista vazia solta-o."""
        site = await self.site()
        body: dict = {"enable": bool(ap_macs), "aps": [omada_mac(m) for m in ap_macs]}
        await self._req("POST", f"v1/{self._cid}/sites/{site}/clients/{omada_mac(mac)}/lock-to-ap", body=body)


def norm_mac(mac: str | None) -> str:
    """MAC em minúsculas separado por ':' (formato do pfSense)."""
    if not mac:
        return ""
    return mac.strip().lower().replace("-", ":")


def omada_mac(mac: str) -> str:
    """MAC em maiúsculas separado por '-' (formato do Omada)."""
    return norm_mac(mac).upper().replace(":", "-")
