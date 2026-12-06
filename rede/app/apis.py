"""Clientes das APIs do OPNsense (API MVC) e do Omada Controller (Open API)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import aiohttp

_LOGGER = logging.getLogger("rede.apis")


class ApiError(Exception):
    """Erro devolvido por uma das APIs, com mensagem legível."""


class OPNsense:
    """API MVC do OPNsense (autenticação básica com chave e segredo de um utilizador com privilégios limitados)."""

    def __init__(self, session: aiohttp.ClientSession, url: str, key: str, secret: str, ssl: bool) -> None:
        self._s = session
        self._base = url.rstrip("/") + "/api/"
        self._auth = aiohttp.BasicAuth(key, secret)
        self._ssl = ssl

    async def _req(self, method: str, path: str, body: Any = None) -> Any:
        kw: dict[str, Any] = {}
        if method == "POST":
            kw["json"] = body if body is not None else {}
        try:
            async with self._s.request(
                method,
                self._base + path,
                auth=self._auth,
                ssl=self._ssl,
                timeout=aiohttp.ClientTimeout(total=60),
                **kw,
            ) as r:
                try:
                    data = await r.json(content_type=None)
                except Exception as err:  # resposta não-JSON (ex. página de login)
                    raise ApiError(f"OPNsense {method} {path}: HTTP {r.status}, resposta inválida") from err
                status = r.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise ApiError(f"OPNsense {method} {path}: sem ligação ({err.__class__.__name__})") from err
        if status == 403:
            raise ApiError(f"OPNsense {method} {path}: sem permissão (privilégios do utilizador da API)")
        if status != 200:
            msg = data.get("message") or data.get("errorMessage") if isinstance(data, dict) else None
            raise ApiError(f"OPNsense {method} {path}: HTTP {status} {msg or ''}".strip())
        if isinstance(data, dict) and data.get("result") == "failed":
            val = data.get("validations") or {}
            det = "; ".join(f"{k.split('.')[-1]}: {v}" for k, v in val.items()) if isinstance(val, dict) else str(val)
            raise ApiError(f"OPNsense {method} {path}: {det or 'falhou'}")
        return data

    async def get(self, path: str) -> Any:
        return await self._req("GET", path)

    async def post(self, path: str, body: dict | None = None) -> Any:
        return await self._req("POST", path, body)

    async def _rows(self, path: str) -> list[dict]:
        sep = "&" if "?" in path else "?"
        data = await self.get(f"{path}{sep}rowCount=-1")
        if not isinstance(data, dict):
            return []
        return data.get("rows") or []

    async def _add(self, path: str, body: dict) -> str:
        res = await self.post(path, body)
        uuid = res.get("uuid") if isinstance(res, dict) else None
        if not uuid:
            raise ApiError(f"OPNsense POST {path}: não devolveu uuid")
        return uuid

    # --- leitura ---------------------------------------------------------
    async def interfaces(self) -> list[dict]:
        """Interfaces atribuídas (lan, optN…) com IPv4 e tag VLAN."""
        data = await self.get("interfaces/overview/interfaces_info")
        rows = data.get("rows") if isinstance(data, dict) else data
        return [r for r in rows or [] if r.get("identifier")]

    async def gateways(self) -> list[dict]:
        return await self._rows("routing/settings/search_gateway")

    async def leases(self) -> list[dict]:
        return await self._rows("kea/leases4/search")

    async def arp(self) -> list[dict]:
        data = await self.get("diagnostics/interface/get_arp")
        return data if isinstance(data, list) else []

    async def subnets(self) -> list[dict]:
        return await self._rows("kea/dhcpv4/search_subnet")

    async def dhcp_enabled(self) -> bool:
        data = await self.get("kea/dhcpv4/get")
        return str(((data or {}).get("dhcpv4") or {}).get("general", {}).get("enabled")) == "1"

    async def reservations(self) -> list[dict]:
        return await self._rows("kea/dhcpv4/search_reservation")

    async def haproxy(self) -> dict[str, list[dict]]:
        keys = ("frontends", "backends", "servers", "acls", "actions")
        res = await asyncio.gather(*(self._rows(f"haproxy/settings/search_{k}") for k in keys))
        return dict(zip(keys, res))

    # --- escrita: DHCP (Kea) ------------------------------------------------
    async def add_reservation(self, fields: dict) -> str:
        return await self._add("kea/dhcpv4/add_reservation", {"reservation": fields})

    async def set_reservation(self, uuid: str, fields: dict) -> None:
        await self.post(f"kea/dhcpv4/set_reservation/{uuid}", {"reservation": fields})

    async def del_reservation(self, uuid: str) -> None:
        await self.post(f"kea/dhcpv4/del_reservation/{uuid}")

    async def _reconfigure(self, path: str) -> None:
        res = await self.post(path)
        st = str((res or {}).get("status") or "").strip().lower() if isinstance(res, dict) else ""
        if st != "ok":
            raise ApiError(f"OPNsense {path}: o serviço não aplicou ({res})")

    async def dhcp_apply(self) -> None:
        await self._reconfigure("kea/service/reconfigure")

    # --- escrita: HAProxy ---------------------------------------------------
    async def hap_add(self, kind: str, fields: dict) -> str:
        return await self._add(f"haproxy/settings/add_{kind}", {kind: fields})

    async def hap_set(self, kind: str, uuid: str, fields: dict) -> None:
        await self.post(f"haproxy/settings/set_{kind}/{uuid}", {kind: fields})

    async def hap_del(self, kind: str, uuid: str) -> None:
        await self.post(f"haproxy/settings/del_{kind}/{uuid}")

    async def haproxy_test(self) -> None:
        """configtest: regenera o ficheiro e corre haproxy -c. Sem saída = válido; só NOTICE/WARNING é aceite."""
        test = await self.get("haproxy/service/configtest")
        if not isinstance(test, dict) or "result" not in test:
            raise ApiError(f"HAProxy: teste da configuração sem resposta ({test})")
        bad = [ln for ln in str(test["result"]).splitlines() if ln.strip() and not re.match(r"\[(NOTICE|WARNING)\]", ln.strip())]
        if bad:
            raise ApiError("HAProxy recusou a configuração: " + " ".join(" ".join(bad).split())[:400])

    async def haproxy_apply(self) -> None:
        """Testa a configuração antes de a aplicar: um erro não pode derrubar o HAProxy."""
        await self.haproxy_test()
        await self._reconfigure("haproxy/service/reconfigure")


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
    """MAC em minúsculas separado por ':' (formato do OPNsense)."""
    if not mac:
        return ""
    return mac.strip().lower().replace("-", ":")


def omada_mac(mac: str) -> str:
    """MAC em maiúsculas separado por '-' (formato do Omada)."""
    return norm_mac(mac).upper().replace(":", "-")
