"""Add-on Rede: interface única para o OPNsense e o Omada (ingress do Home Assistant)."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, TCPConnector, web

from apis import ApiError, Omada, OPNsense, norm_mac

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
_LOGGER = logging.getLogger("rede")

STATIC = Path(__file__).parent / "static"
OPTIONS_FILE = Path(os.environ.get("REDE_OPTIONS", "/data/options.json"))
# Só o proxy de ingress do Supervisor pode falar com o add-on.
INGRESS_IPS = {"172.30.32.2", "127.0.0.1", "::1"}
ALLOW_ANY = os.environ.get("REDE_ALLOW_ANY") == "1"  # só para testes locais

MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
FQDN_RE = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


# ---------------------------------------------------------------- utilidades
def _looks_like_mac(s: str | None) -> bool:
    return bool(s) and bool(re.fullmatch(r"([0-9A-Fa-f]{2}[-:]){5}[0-9A-Fa-f]{2}", s.strip()))


def _iface_networks(interfaces: list[dict], gateways: list[dict]) -> list[dict]:
    """Redes IPv4 locais do OPNsense, com a tag VLAN.

    Ficam de fora as interfaces de saída: endereço por DHCP/PPPoE ou com uma gateway dinâmica ou upstream
    (WAN, IPTV…). Uma gateway estática numa LAN (rota para outra rede) não a tira da lista.
    """
    wan = {g.get("interface") for g in gateways if g.get("dynamic") or g.get("upstream") or str(g.get("defaultgw")) in ("1", "True")}
    out = []
    for i in interfaces:
        ident = i.get("identifier")
        cfg = i.get("config") if isinstance(i.get("config"), dict) else {}
        cfg_ip = str(cfg.get("ipaddr") or "")
        dynamic = bool(cfg_ip) and not re.fullmatch(r"[\d.]+", cfg_ip)
        if not ident or ident in wan or dynamic or str(i.get("device") or "").startswith("lo"):
            continue
        for a in i.get("ipv4") or []:
            addr = str(a.get("ipaddr") or "")
            if "/" not in addr and a.get("subnetbits"):
                addr = f"{addr}/{a['subnetbits']}"
            try:
                ifa = ipaddress.ip_interface(addr)
            except ValueError:
                continue
            out.append(
                {
                    "id": ident,
                    "descr": i.get("description") or ident,
                    "if": i.get("device"),
                    "vlan": i.get("vlan_tag") or None,
                    "net": ifa.network,
                    "gw_ip": str(ifa.ip),
                }
            )
            break
    return out


def _pool_ranges(pools: str | None) -> list[tuple[str, str]]:
    """Pools do Kea ("a-b" ou "rede/prefixo", separados por vírgula ou linha) como [(início, fim)]."""
    out = []
    for p in re.split(r"[,\n]+", pools or ""):
        p = p.strip()
        if "-" in p:
            a, b = (x.strip() for x in p.split("-", 1))
            out.append((a, b))
        elif "/" in p:
            try:
                n = ipaddress.ip_network(p, strict=False)
                out.append((str(n.network_address + 1), str(n.broadcast_address - 1)))
            except ValueError:
                pass
    return out


def _in_pools(ip: str, pools: list[tuple[str, str]]) -> tuple[str, str] | None:
    try:
        a = ipaddress.ip_address(ip)
        for f, t in pools:
            if ipaddress.ip_address(f) <= a <= ipaddress.ip_address(t):
                return f, t
    except ValueError:
        return None
    return None


def _dhcp_view(subnets: list[dict], reservations: list[dict], nets: list[dict], enabled: bool) -> tuple[list[dict], dict[str, list[dict]]]:
    """Subnets e reservas do Kea, por interface (o id de cada "servidor" é o da interface, ex. lan)."""
    servers: list[dict] = []
    static: dict[str, list[dict]] = {}
    by_uuid: dict[str, dict] = {}
    for sub in subnets:
        try:
            snet = ipaddress.ip_network(str(sub.get("subnet")), strict=False)
        except ValueError:
            continue
        n = next((x for x in nets if x["net"] == snet), None)
        sid = n["id"] if n else str(snet)
        pools = _pool_ranges(sub.get("pools"))
        rf, rt = pools[0] if pools else ("", "")
        srv = {"id": sid, "uuid": sub.get("uuid"), "net": snet, "pools": pools, "range_from": rf, "range_to": rt, "enable": enabled}
        servers.append(srv)
        by_uuid[str(sub.get("uuid"))] = srv
        static.setdefault(sid, [])
    for r in reservations:
        srv = by_uuid.get(str(r.get("subnet")))
        if not srv:
            continue
        static[srv["id"]].append(
            {
                "id": r.get("uuid"),
                "mac": r.get("hw_address") or "",
                "ipaddr": r.get("ip_address") or "",
                "hostname": r.get("hostname") or "",
                "descr": r.get("description") or "",
            }
        )
    return servers, static


def _net_for_ip(nets: list[dict], ip: str | None) -> dict | None:
    if not ip:
        return None
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return None
    for n in nets:
        if a in n["net"]:
            return n
    return None


async def _gather(**coros: Any) -> dict[str, Any]:
    """Corre as chamadas em paralelo; uma fonte em erro não impede as outras."""
    keys = list(coros)
    res = await asyncio.gather(*coros.values(), return_exceptions=True)
    out: dict[str, Any] = {"_errors": []}
    for k, v in zip(keys, res):
        if isinstance(v, Exception):
            _LOGGER.warning("%s: %s", k, v)
            out["_errors"].append(f"{k}: {v}")
            out[k] = []
        else:
            out[k] = v
    return out


def _fail(cls: type[web.HTTPException], msg: str) -> None:
    raise cls(text=json.dumps({"error": msg}), content_type="application/json")


async def _body(req: web.Request) -> dict:
    """JSON do pedido; exige Content-Type JSON (proteção CSRF simples) e um objeto."""
    if req.content_type != "application/json":
        _fail(web.HTTPUnsupportedMediaType, "Content-Type tem de ser application/json")
    try:
        data = await req.json()
    except ValueError:
        _fail(web.HTTPBadRequest, "JSON inválido")
    if not isinstance(data, dict):
        _fail(web.HTTPBadRequest, "O corpo tem de ser um objeto JSON")
    return data


def _ids(v: Any) -> list[str]:
    return [x for x in str(v or "").split(",") if x]


def _bind_public(binds: list[str], nets: list[dict]) -> bool:
    """Pública, exceto se TODOS os endereços de escuta forem localhost ou IPs das redes locais."""
    if not binds:
        return True
    for b in binds:
        host = b.rsplit(":", 1)[0].strip("[]") if b.count(":") == 1 or b.startswith("[") else b
        if host in ("127.0.0.1", "::1", "localhost"):
            continue
        if _net_for_ip(nets, host):
            continue
        return True
    return False


def _src_local(acl: dict) -> bool:
    """ACL "src" que só deixa passar redes privadas (o serviço não fica acessível da Internet)."""
    if acl.get("expression") != "src" or str(acl.get("negate")) == "1":
        return False
    nets = [x for x in re.split(r"[\s,]+", str(acl.get("src") or "")) if x]
    try:
        return bool(nets) and all(ipaddress.ip_network(x, strict=False).is_private for x in nets)
    except ValueError:
        return False


def _hap_view(h: dict[str, list[dict]], nets: list[dict]) -> dict[str, list[dict]]:
    """HAProxy do OPNsense (objetos ligados por UUID) no formato da interface."""
    servers = {x["uuid"]: x for x in h["servers"]}
    backends = {x["uuid"]: x for x in h["backends"]}
    acls = {x["uuid"]: x for x in h["acls"]}
    actions = {x["uuid"]: x for x in h["actions"]}
    be_out = []
    for b in h["backends"]:
        svs = []
        for sid in _ids(b.get("linkedServers")):
            sv = servers.get(sid)
            if not sv:
                continue
            svs.append(
                {
                    "id": sid,
                    "name": sv.get("name"),
                    "address": sv.get("address"),
                    "port": sv.get("port"),
                    "ssl": str(sv.get("ssl")) == "1",
                    "status": "disabled" if str(sv.get("enabled")) != "1" else (sv.get("mode") or "active"),
                }
            )
        be_out.append(
            {"id": b["uuid"], "name": b.get("name"), "check_type": "check" if str(b.get("healthCheckEnabled")) == "1" else "none", "servers": svs}
        )
    fe_out: list[dict] = []
    services: list[dict] = []
    for f in h["frontends"]:
        binds = [x for x in re.split(r"[,\s]+", str(f.get("bind") or "")) if x]
        public = _bind_public(binds, nets)
        status = "active" if str(f.get("enabled")) == "1" else "disabled"
        ssl = str(f.get("ssl_enabled")) == "1"
        dbe = backends.get(str(f.get("defaultBackend") or ""))
        fe_out.append(
            {
                "id": f["uuid"],
                "name": f.get("name"),
                "status": status,
                "type": f.get("mode"),
                "addresses": [x + (" (SSL)" if ssl else "") for x in binds],
                "default_backend": dbe.get("name") if dbe else "",
                "public": public,
            }
        )
        for aid in _ids(f.get("linkedActions")):
            act = actions.get(aid)
            if not act or act.get("type") != "use_backend":
                continue
            linked = [acls[x] for x in _ids(act.get("linkedAcls")) if x in acls]
            host_acl = next((a for a in linked if str(a.get("expression") or "").startswith("hdr")), linked[0] if linked else {})
            expr = str(host_acl.get("expression") or "")
            # só "local" se a condição for AND (todas as ACLs têm de bater) e uma delas limitar a origem à rede privada
            local = act.get("testType", "if") == "if" and (act.get("operator") or "and") == "and" and any(_src_local(a) for a in linked)
            be = backends.get(str(act.get("use_backend") or ""))
            services.append(
                {
                    "frontend_id": f["uuid"],
                    "frontend": f.get("name"),
                    "frontend_status": status if str(act.get("enabled")) == "1" else "disabled",
                    "public": public and not local,
                    "action_id": aid,
                    "acl": host_acl.get("name"),
                    "match": expr,
                    "host": host_acl.get(expr, "") if expr else "",
                    "backend": be.get("name") if be else "",
                }
            )
    return {"frontends": fe_out, "backends": be_out, "services": services}


class App:
    def __init__(self, opts: dict) -> None:
        self.opts = opts
        self.session: ClientSession | None = None
        self.fw: OPNsense | None = None
        self.om: Omada | None = None
        self._write_lock = asyncio.Lock()

    async def start(self, _app: web.Application) -> None:
        ssl = bool(self.opts.get("verify_ssl", False))
        self.session = ClientSession(connector=TCPConnector(limit=20))
        if self.opts.get("opnsense_api_key") and self.opts.get("opnsense_api_secret"):
            self.fw = OPNsense(
                self.session, self.opts["opnsense_url"], self.opts["opnsense_api_key"], self.opts["opnsense_api_secret"], ssl
            )
        if self.opts.get("omada_client_id"):
            self.om = Omada(
                self.session,
                self.opts["omada_url"],
                self.opts["omada_id"],
                self.opts["omada_client_id"],
                self.opts["omada_client_secret"],
                ssl,
            )

    async def stop(self, _app: web.Application) -> None:
        if self.session:
            await self.session.close()

    def _need_fw(self) -> OPNsense:
        if not self.fw:
            raise web.HTTPServiceUnavailable(text=json.dumps({"error": "OPNsense não configurado"}), content_type="application/json")
        return self.fw

    # ------------------------------------------------------------ recolha
    async def _collect(self) -> dict[str, Any]:
        fw, om = self.fw, self.om
        coros: dict[str, Any] = {}
        if fw:
            coros.update(
                interfaces=fw.interfaces(),
                gateways=fw.gateways(),
                leases=fw.leases(),
                arp=fw.arp(),
                subnets=fw.subnets(),
                reservations=fw.reservations(),
                dhcp_enabled=fw.dhcp_enabled(),
            )
        if om:
            coros.update(om_clients=om.clients(), om_devices=om.devices())
        data = await _gather(**coros)
        for k in ("interfaces", "gateways", "leases", "arp", "subnets", "reservations", "om_clients", "om_devices"):
            data.setdefault(k, [])
        data["nets"] = _iface_networks(data["interfaces"], data["gateways"])
        data["dhcp_servers"], data["static"] = _dhcp_view(
            data["subnets"], data["reservations"], data["nets"], data["dhcp_enabled"] if isinstance(data.get("dhcp_enabled"), bool) else True
        )
        return data

    def _merge_clients(self, d: dict[str, Any]) -> list[dict]:
        nets = d["nets"]
        by: dict[str, dict] = {}

        def rec(mac: str) -> dict:
            mac = norm_mac(mac)
            if mac not in by:
                by[mac] = {"mac": mac, "sources": []}
            return by[mac]

        for iface, maps in d["static"].items():
            for m in maps:
                if not m.get("mac"):
                    continue
                r = rec(m["mac"])
                r["reservation"] = {
                    "iface": iface,
                    "id": m.get("id"),
                    "ip": m.get("ipaddr") or "",
                    "hostname": m.get("hostname") or "",
                    "descr": m.get("descr") or "",
                }
                r["sources"].append("reserva")
        for le in d["leases"]:
            if not le.get("hwaddr") or not MAC_RE.match(norm_mac(le.get("hwaddr"))):
                continue
            r = rec(le["hwaddr"])
            r["lease"] = {
                "ip": le.get("address"),
                "hostname": le.get("hostname") or "",
                "descr": "",
                "status": le.get("lease_type"),
                "online": None,  # o Kea não sabe se o cliente está ligado: vem da ARP
                "iface": le.get("if_name"),
            }
            r["sources"].append("dhcp")
        for a in d["arp"]:
            mac = a.get("mac")
            if not mac or a.get("permanent") or a.get("expired") or not MAC_RE.match(norm_mac(mac)):
                # entradas permanentes = interfaces do próprio OPNsense
                continue
            r = rec(mac)
            r["arp"] = {
                "ip": a.get("ip"),
                "iface": a.get("intf_description") or a.get("intf"),
                "hostname": a.get("hostname") if a.get("hostname") not in ("?", None) else "",
                "permanent": a.get("permanent"),
            }
            r["sources"].append("arp")
        for c in d["om_clients"]:
            if not MAC_RE.match(norm_mac(c.get("mac"))):
                continue
            r = rec(c.get("mac"))
            r["omada"] = {
                "name": c.get("name") or "",
                "hostname": c.get("hostName") or "",
                "ip": c.get("ip"),
                "vid": c.get("vid"),
                "wireless": bool(c.get("wireless")),
                "ssid": c.get("ssid"),
                "ap": c.get("apName"),
                "ap_mac": norm_mac(c.get("apMac")),
                "rssi": c.get("rssi"),
                "signal": c.get("signalLevel"),
                "snr": c.get("snr"),
                "switch": c.get("switchName"),
                "switch_mac": norm_mac(c.get("switchMac")),
                "port": c.get("port"),
                "active": c.get("active"),
                "vendor": c.get("vendor"),
                "category": c.get("deviceCategory"),
                "uptime": c.get("uptime"),
                "last_seen": c.get("lastSeen"),
                "channel": c.get("channel"),
                "wifi_mode": c.get("wifiMode"),
                "rx_rate": c.get("rxRate"),
                "tx_rate": c.get("txRate"),
                "blocked": c.get("blocked"),
            }
            r["sources"].append("omada")

        out = []
        for r in by.values():
            res, le, ar, om = r.get("reservation"), r.get("lease"), r.get("arp"), r.get("omada")
            ip = (om or {}).get("ip") or (ar or {}).get("ip") or (le or {}).get("ip") or (res or {}).get("ip") or ""
            om_name = (om or {}).get("name") or ""
            if _looks_like_mac(om_name):
                om_name = ""
            name = (
                (res or {}).get("descr")
                or (res or {}).get("hostname")
                or om_name
                or (le or {}).get("descr")
                or (le or {}).get("hostname")
                or (om or {}).get("hostname")
                or (ar or {}).get("hostname")
                or ""
            )
            net = _net_for_ip(nets, ip)
            if not net and not om and not le and not res:
                # só ARP e fora das redes locais: router do ISP, IPTV, IP da WAN do próprio OPNsense
                continue
            online = bool(
                (om and om.get("active"))
                or (ar and ar.get("ip"))
                or (le and "online" in str(le.get("online") or ""))
            )
            if om and om.get("wireless"):
                link = {"type": "wifi", "ap": om.get("ap"), "ap_mac": om.get("ap_mac"), "ssid": om.get("ssid")}
            elif om and om.get("switch"):
                link = {"type": "cabo", "switch": om.get("switch"), "switch_mac": om.get("switch_mac"), "port": om.get("port")}
            else:
                link = {"type": "desconhecido"}
            warn = []
            if res and res.get("ip") and ip and res["ip"] != ip:
                warn.append(f"Reservado {res['ip']} mas está com {ip}")
            out.append(
                {
                    "mac": r["mac"],
                    "name": name,
                    "ip": ip,
                    "online": online,
                    "network": net["descr"] if net else ((ar or {}).get("iface") or (le or {}).get("iface") or ""),
                    "iface": net["id"] if net else (le or {}).get("iface") or "",
                    "vlan": net["vlan"] if net else None,
                    "omada_vid": (om or {}).get("vid"),
                    "link": link,
                    "rssi": (om or {}).get("rssi") if link["type"] == "wifi" else None,
                    "signal": (om or {}).get("signal") if link["type"] == "wifi" else None,
                    "vendor": (om or {}).get("vendor") or "",
                    "omada_name": (om or {}).get("name") or "",
                    "reservation": res,
                    "lease": le,
                    "omada": om,
                    "sources": sorted(set(r["sources"])),
                    "warnings": warn,
                }
            )
        out.sort(key=lambda c: (not c["online"], ipaddress.ip_address(c["ip"]) if c["ip"] and re.fullmatch(r"[\d.]+", c["ip"]) else ipaddress.ip_address("255.255.255.255")))
        return out

    # ------------------------------------------------------------ rotas
    async def clients(self, _req: web.Request) -> web.Response:
        d = await self._collect()
        return web.json_response(
            {
                "clients": self._merge_clients(d),
                "networks": [{"id": n["id"], "descr": n["descr"], "vlan": n["vlan"], "net": str(n["net"])} for n in d["nets"]],
                "errors": d["_errors"],
            }
        )

    async def network_map(self, _req: web.Request) -> web.Response:
        """Árvore da rede: OPNsense → equipamentos Omada (uplinks e mesh) → portas partilhadas → clientes."""
        d = await self._collect()
        clients = self._merge_clients(d)
        topo: dict = {}
        omada_failed = any(e.startswith("om_") for e in d["_errors"])
        if self.om and not omada_failed:
            try:
                topo = await self.om.topology() or {}
            except Exception as err:  # noqa: BLE001 — Omada em baixo: mapa só com o OPNsense
                d["_errors"].append(f"topologia: {err}")
        devs = {norm_mac(x.get("mac")): x for x in d["om_devices"]}
        tnodes = {norm_mac(n.get("mac")): n for n in topo.get("topologyNodes") or []}
        parent_of = {norm_mac(e.get("downLinkMac")): norm_mac(e.get("upLinkMac")) for e in topo.get("topologyEdges") or []}
        lan = next((n for n in d["nets"] if n["id"] == "lan"), d["nets"][0] if d["nets"] else None)
        nodes: list[dict] = [
            {"id": "gw", "parent": None, "kind": "gateway", "label": "OPNsense", "sub": lan["gw_ip"] if lan else "", "online": True}
        ]

        def kind_of(t: str | None) -> str:
            return {"switch": "switch", "ap": "ap", "omada controller": "controller", "gateway": "gateway"}.get(str(t), "device")

        # porta do switch onde aparece o próprio OPNsense (o uplink real do switch)
        gw_port: dict[str, Any] = {}
        if lan:
            for c in clients:
                if c["ip"] == lan["gw_ip"] and c["link"]["type"] == "cabo":
                    gw_port[c["link"]["switch_mac"]] = c["link"]["port"]
        infra: dict[str, dict] = {}
        for mac in set(devs) | set(tnodes):
            dv, tn = devs.get(mac, {}), tnodes.get(mac, {})
            kind = kind_of(tn.get("type") or dv.get("type"))
            sub = []
            if kind == "ap":
                ch = [f"{tn['channel2g']}" if tn.get("channel2g") else None, f"{tn['channel5g']}" if tn.get("channel5g") else None]
                ch = [x for x in ch if x]
                if ch:
                    sub.append("ch " + " / ".join(ch))
            if tn.get("clientCount") is not None and kind in ("ap", "switch"):
                sub.append(f"{tn['clientCount']} clientes")
            wl, wd = tn.get("wirelessUpLink"), tn.get("wiredUpLink")
            parent = parent_of.get(mac)
            if wl:
                link, elabel, rssi = "mesh", f"mesh {wl.get('rssi')} dBm", wl.get("rssi")
            elif wd:
                port = (wd.get("upLinkPort") or {}).get("port")
                link, elabel, rssi = "wired", f"p{port}" if port is not None else "", None
            else:
                link, elabel, rssi = "wired", "", None
            if not parent:
                parent = "gw"
                if mac in gw_port:
                    elabel = f"p{gw_port[mac]}"
                elif not tn:
                    link = "unknown"
            infra[mac] = {
                "id": mac,
                "parent": parent,
                "kind": kind,
                "label": dv.get("name") or tn.get("name") or mac,
                "sub": " · ".join(sub),
                "online": (dv.get("status") == 1) if dv else True,
                "link": link,
                "edge_label": elabel,
                "rssi": rssi,
                "ip": dv.get("ip") or "",
                "mac": mac,
                "model": dv.get("model") or tn.get("model") or "",
                "port": (wd.get("upLinkPort") or {}).get("port") if wd else None,
            }
        for mac, n in infra.items():
            if n["parent"] != "gw" and n["parent"] not in infra:
                n["parent"] = "gw"
        # laços na topologia (ex. mesh A→B→A) deixariam ramos fora do mapa: cortar no gateway
        for n in infra.values():
            seen, cur = set(), n
            while cur and cur["parent"] != "gw":
                if cur["id"] in seen:
                    n["parent"], n["link"], n["edge_label"] = "gw", "unknown", ""
                    break
                seen.add(cur["id"])
                cur = infra.get(cur["parent"])
        nodes.extend(infra.values())

        cl_nodes: list[dict] = []
        net_ids: set[str] = set()
        for c in clients:
            if not c["online"] or c["mac"] in infra:
                continue
            if lan and c["ip"] == lan["gw_ip"]:
                continue  # o próprio OPNsense já é a raiz
            lk = c["link"]
            node = {
                "id": "c:" + c["mac"],
                "kind": "client",
                "label": c["name"] or c["vendor"] or c["ip"] or c["mac"],
                "ip": c["ip"],
                "mac": c["mac"],
                "network": c["network"],
                "vlan": c["vlan"],
                "online": True,
                "rssi": c["rssi"],
                "signal": c["signal"],
                "reserved": bool(c["reservation"]),
            }
            if lk["type"] == "wifi" and lk.get("ap_mac") in infra:
                node.update(parent=lk["ap_mac"], link="wifi", edge_label=f"{c['rssi']} dBm" if c["rssi"] is not None else "", ssid=lk.get("ssid"))
            elif lk["type"] == "cabo" and lk.get("switch_mac") in infra:
                node.update(parent=lk["switch_mac"], link="wired", port=lk.get("port"), edge_label=f"p{lk.get('port')}" if lk.get("port") is not None else "")
            else:
                netid = "net:" + (c["iface"] or "outras")
                if netid not in net_ids:
                    net_ids.add(netid)
                    nodes.append(
                        {
                            "id": netid, "parent": "gw", "kind": "network", "online": True, "link": "wired",
                            "label": c["network"] or "Outras", "sub": f"VLAN {c['vlan']}" if c["vlan"] else "sem Omada", "edge_label": "",
                        }
                    )
                node.update(parent=netid, link="unknown", edge_label="")
            cl_nodes.append(node)

        # portas com vários equipamentos = switch não gerido / hipervisor: agrupar num nó intermédio
        by_port: dict[tuple[str, Any], list[dict]] = {}
        for n in [*infra.values(), *cl_nodes]:
            par = infra.get(n.get("parent") or "")
            if par and par["kind"] == "switch" and n.get("link") == "wired" and n.get("port") is not None:
                by_port.setdefault((par["id"], n["port"]), []).append(n)
        for (sw, port), members in by_port.items():
            if len(members) < 2:
                continue
            gid = f"port:{sw}:{port}"
            shared_gw = gw_port.get(sw) == port
            nodes.append(
                {
                    "id": gid, "parent": sw, "kind": "group", "online": True, "link": "wired", "edge_label": f"p{port}",
                    "label": f"Porta {port}", "sub": f"{len(members)} ligados" + (" · inclui o OPNsense" if shared_gw else ""),
                }
            )
            for m in members:
                m["parent"] = gid
                m["edge_label"] = ""
        nodes.extend(cl_nodes)
        return web.json_response({"nodes": nodes, "errors": d["_errors"]})

    async def dhcp(self, _req: web.Request) -> web.Response:
        self._need_fw()
        d = await self._collect()
        clients = {c["mac"]: c for c in self._merge_clients(d)}
        servers = []
        for s in d["dhcp_servers"]:
            net = next((n for n in d["nets"] if n["id"] == s["id"]), None)
            maps = []
            for m in d["static"].get(s["id"], []):
                c = clients.get(norm_mac(m.get("mac")), {})
                maps.append(
                    {
                        "id": m.get("id"),
                        "mac": norm_mac(m.get("mac")),
                        "ip": m.get("ipaddr") or "",
                        "hostname": m.get("hostname") or "",
                        "descr": m.get("descr") or "",
                        "online": c.get("online", False),
                        "current_ip": c.get("ip", ""),
                        "omada_name": c.get("omada_name", ""),
                    }
                )
            servers.append(
                {
                    "id": s["id"],
                    "descr": net["descr"] if net else s["id"],
                    "net": str(s["net"]),
                    "vlan": net["vlan"] if net else None,
                    "enable": s.get("enable"),
                    "range_from": s.get("range_from"),
                    "range_to": s.get("range_to"),
                    "mappings": maps,
                }
            )
        return web.json_response({"servers": servers, "errors": d["_errors"]})

    def _validate_mapping(self, body: dict, nets: list[dict]) -> dict:
        iface = str(body.get("iface") or "")
        mac = norm_mac(body.get("mac"))
        ip = str(body.get("ip") or "").strip()
        hostname = str(body.get("hostname") or "").strip()
        descr = str(body.get("descr") or "").strip()
        if not MAC_RE.match(mac):
            raise web.HTTPBadRequest(text=json.dumps({"error": "MAC inválido"}), content_type="application/json")
        net = next((n for n in nets if n["id"] == iface), None)
        if not net:
            raise web.HTTPBadRequest(text=json.dumps({"error": f"Interface {iface} desconhecida"}), content_type="application/json")
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            raise web.HTTPBadRequest(text=json.dumps({"error": "IP inválido"}), content_type="application/json") from None
        if a not in net["net"] or a in (net["net"].network_address, net["net"].broadcast_address) or ip == net["gw_ip"]:
            raise web.HTTPBadRequest(text=json.dumps({"error": f"O IP tem de estar na rede {net['net']} e não ser o do OPNsense"}), content_type="application/json")
        if hostname and not HOSTNAME_RE.match(hostname):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Hostname só pode ter letras, números e '-'"}), content_type="application/json")
        if len(descr) > 200:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Descrição demasiado longa"}), content_type="application/json")
        return {"iface": iface, "mac": mac, "ipaddr": ip, "hostname": hostname, "descr": descr}

    async def _dhcp_state(self, fw: OPNsense) -> tuple[list[dict], list[dict], dict[str, list[dict]]]:
        """Leituras diretas para uma escrita: um erro de leitura aborta (não pode saltar as verificações)."""
        interfaces, gateways, subnets, reservations = await asyncio.gather(
            fw.interfaces(), fw.gateways(), fw.subnets(), fw.reservations()
        )
        nets = _iface_networks(interfaces, gateways)
        servers, static = _dhcp_view(subnets, reservations, nets, True)
        return nets, servers, static

    async def dhcp_save(self, req: web.Request) -> web.Response:
        fw = self._need_fw()
        body = await _body(req)
        iface = str(body.get("iface") or "")
        async with self._write_lock:
            nets, servers, static = await self._dhcp_state(fw)
            m = self._validate_mapping(body, nets)
            srv = next((x for x in servers if x["id"] == iface), None)
            if not srv:
                _fail(web.HTTPBadRequest, f"A rede {iface} não tem DHCP (Kea) configurado")
            hit = _in_pools(m["ipaddr"], srv.get("pools") or [])
            if hit:
                _fail(web.HTTPBadRequest, f"{m['ipaddr']} está dentro do pool dinâmico ({hit[0]} – {hit[1]}); escolhe um IP fora do pool")
            existing = static.get(iface, [])
            mid = body.get("id")
            if mid is not None:
                mid = str(mid)
                if not UUID_RE.match(mid):
                    _fail(web.HTTPBadRequest, "Identificador de reserva inválido")
                if body.get("orig_iface") and body["orig_iface"] != iface:
                    _fail(web.HTTPBadRequest, "Não é possível mudar a rede de uma reserva; apaga-a e cria outra")
                orig = norm_mac(body.get("orig_mac"))
                cur = next((e for e in existing if e.get("id") == mid), None)
                if not orig or not cur or norm_mac(cur.get("mac")) != orig:
                    _fail(web.HTTPConflict, "A reserva mudou entretanto; recarrega a página")
            for e in existing:
                if mid is not None and e.get("id") == mid:
                    continue
                if norm_mac(e.get("mac")) == m["mac"]:
                    _fail(web.HTTPConflict, f"Já existe uma reserva para {m['mac']} ({e.get('ipaddr')})")
                if e.get("ipaddr") == m["ipaddr"]:
                    _fail(web.HTTPConflict, f"O IP {m['ipaddr']} já está reservado para {e.get('descr') or e.get('hostname') or e.get('mac')}")
            fields = {
                "subnet": srv["uuid"],
                "ip_address": m["ipaddr"],
                "hw_address": m["mac"],
                "hostname": m["hostname"],
                "description": m["descr"],
            }
            if mid is None:
                await fw.add_reservation(fields)
            else:
                await fw.set_reservation(mid, fields)
            await fw.dhcp_apply()
            omada_msg = None
            if body.get("omada_name") and self.om and (m["descr"] or m["hostname"]):
                try:
                    await self.om.set_client_name(m["mac"], (m["descr"] or m["hostname"])[:128])
                    omada_msg = "nome atualizado no Omada"
                except ApiError as err:
                    omada_msg = f"Omada: {err}"
        return web.json_response({"ok": True, "omada": omada_msg})

    async def dhcp_delete(self, req: web.Request) -> web.Response:
        fw = self._need_fw()
        iface = req.query.get("iface", "")
        mac = norm_mac(req.query.get("mac"))
        ip = req.query.get("ip", "")
        async with self._write_lock:
            _nets, _servers, static = await self._dhcp_state(fw)
            found = [e for e in static.get(iface, []) if norm_mac(e.get("mac")) == mac and (e.get("ipaddr") or "") == ip]
            if len(found) != 1:
                _fail(web.HTTPNotFound if not found else web.HTTPConflict, "Reserva não encontrada" if not found else "Há reservas repetidas com este MAC e IP; apaga no OPNsense")
            await fw.del_reservation(found[0]["id"])
            await fw.dhcp_apply()
        return web.json_response({"ok": True})

    async def omada_name(self, req: web.Request) -> web.Response:
        if not self.om:
            raise web.HTTPServiceUnavailable(text=json.dumps({"error": "Omada não configurado"}), content_type="application/json")
        body = await _body(req)
        mac = norm_mac(body.get("mac"))
        name = str(body.get("name") or "").strip()
        if not MAC_RE.match(mac) or not name or len(name) > 128 or name[0] in " +-@=":
            raise web.HTTPBadRequest(text=json.dumps({"error": "Nome ou MAC inválido"}), content_type="application/json")
        await self.om.set_client_name(mac, name)
        return web.json_response({"ok": True})

    # ------------------------------------------------------------ Wi-Fi (Omada)
    def _need_om(self) -> Omada:
        if not self.om:
            _fail(web.HTTPServiceUnavailable, "Omada não configurado")
        return self.om

    @staticmethod
    def _mac_arg(value: Any) -> str:
        mac = norm_mac(str(value or ""))
        if not MAC_RE.match(mac):
            _fail(web.HTTPBadRequest, "MAC inválido")
        return mac

    async def _aps(self, om: Omada) -> list[dict]:
        aps = []
        for d in await om.devices():
            if str(d.get("type")).lower() != "ap" or not MAC_RE.match(norm_mac(d.get("mac"))):
                continue
            aps.append({"mac": norm_mac(d.get("mac")), "name": d.get("name") or d.get("mac"), "online": d.get("status") == 1})
        aps.sort(key=lambda a: str(a["name"]).lower())
        return aps

    async def omada_wifi(self, req: web.Request) -> web.Response:
        """Estado Wi-Fi de um cliente: AP atual, sinal, se está preso a APs, e a lista de APs."""
        om = self._need_om()
        mac = self._mac_arg(req.query.get("mac"))
        aps = await self._aps(om)
        try:
            c = await om.client(mac)
        except ApiError:
            # cliente que o Omada já não lista (ex. ficou sem rede): ainda dá para o soltar
            return web.json_response({"mac": mac, "name": mac, "found": False, "active": False, "lock": None, "aps": aps})
        if not c.get("wireless"):
            _fail(web.HTTPBadRequest, "Este cliente não está ligado por Wi-Fi")
        lock = c.get("clientLockToApSetting") if isinstance(c.get("clientLockToApSetting"), dict) else {}
        name = c.get("name") or ""
        if _looks_like_mac(name):
            name = c.get("hostName") or ""
        return web.json_response(
            {
                "mac": mac,
                "name": name or mac,
                "found": True,
                "active": bool(c.get("active")),
                "ap": c.get("apName"),
                "ap_mac": norm_mac(c.get("apMac")),
                "ssid": c.get("ssid"),
                "rssi": c.get("rssi"),
                "channel": c.get("channel"),
                "lock": {
                    "enable": bool(lock.get("enable")),
                    "aps": [
                        {"mac": norm_mac(a.get("mac")), "name": a.get("name")}
                        for a in lock.get("aps") or []
                        if isinstance(a, dict)
                    ],
                },
                "aps": aps,
            }
        )

    async def omada_reconnect(self, req: web.Request) -> web.Response:
        om = self._need_om()
        body = await _body(req)
        await om.reconnect(self._mac_arg(body.get("mac")))
        return web.json_response({"ok": True})

    async def omada_lock(self, req: web.Request) -> web.Response:
        """Prende o cliente a um ou mais APs ligados ou solta-o (aps vazio) e, se estiver ligado, manda-o religar
        quando isso o faz mudar (preso a outro AP) ou quando é solto (para procurar o melhor AP)."""
        om = self._need_om()
        body = await _body(req)
        mac = self._mac_arg(body.get("mac"))
        raw = body.get("aps")
        if not isinstance(raw, list) or len(raw) > 32:
            _fail(web.HTTPBadRequest, "aps tem de ser uma lista (máximo 32)")
        wanted: list[str] = []
        for item in raw:
            m = norm_mac(str(item or ""))
            if not MAC_RE.match(m):
                _fail(web.HTTPBadRequest, f"MAC de AP inválido: {str(item)[:20]}")
            if m not in wanted:
                wanted.append(m)
        if wanted:
            aps = {a["mac"]: a for a in await self._aps(om)}
            unknown = [m for m in wanted if m not in aps]
            if unknown:
                _fail(web.HTTPBadRequest, f"AP desconhecido: {', '.join(unknown)}")
            off = [aps[m]["name"] for m in wanted if not aps[m]["online"]]
            if off:
                # prender a um AP desligado deixava o cliente sem rede
                _fail(web.HTTPBadRequest, f"AP desligado: {', '.join(map(str, off))}")
        await om.lock_to_ap(mac, wanted)
        try:
            c = await om.client(mac)
        except ApiError:
            return web.json_response({"ok": True, "reconnected": False})
        moved = False
        if c.get("active") and c.get("wireless") and (not wanted or norm_mac(c.get("apMac")) not in wanted):
            await asyncio.sleep(3)  # dar tempo ao Omada para enviar o bloqueio aos APs antes de religar
            await om.reconnect(mac)
            moved = True
        return web.json_response({"ok": True, "reconnected": moved})

    # ------------------------------------------------------------ HAProxy
    async def _tcp_check(self, host: str, port: str) -> bool | None:
        try:
            p = int(port)
        except (TypeError, ValueError):
            return None
        try:
            _r, w = await asyncio.wait_for(asyncio.open_connection(host, p), timeout=2)
            w.close()
            try:
                await w.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _hap_state(self, fw: OPNsense) -> tuple[dict[str, list[dict]], dict[str, list[dict]], list[dict]]:
        raw, interfaces, gateways = await asyncio.gather(fw.haproxy(), fw.interfaces(), fw.gateways())
        nets = _iface_networks(interfaces, gateways)
        return raw, _hap_view(raw, nets), nets

    async def haproxy(self, _req: web.Request) -> web.Response:
        fw = self._need_fw()
        _raw, view, _nets = await self._hap_state(fw)
        checks: dict[tuple[str, str], Any] = {}
        for b in view["backends"]:
            for s in b["servers"]:
                checks[(s.get("address"), s.get("port"))] = None
        res = await asyncio.gather(*(self._tcp_check(h, p) for h, p in checks))
        checks = dict(zip(checks, res))
        for b in view["backends"]:
            for s in b["servers"]:
                s["reachable"] = checks.get((s.get("address"), s.get("port")))
        return web.json_response(view)

    async def haproxy_server(self, req: web.Request) -> web.Response:
        """Alterar um servidor de um backend (estado, endereço, porta, SSL)."""
        fw = self._need_fw()
        body = await _body(req)
        bid, sid = str(body.get("backend_id") or ""), str(body.get("server_id") or "")
        if not UUID_RE.match(bid) or not UUID_RE.match(sid):
            _fail(web.HTTPBadRequest, "Identificador inválido")
        fields: dict[str, Any] = {}
        if "status" in body:
            if body["status"] not in ("active", "disabled", "backup"):
                raise web.HTTPBadRequest(text=json.dumps({"error": "Estado inválido"}), content_type="application/json")
            fields["mode"] = body["status"]
            if body["status"] != "disabled":
                fields["enabled"] = "1"
        if "address" in body:
            addr = str(body["address"]).strip()
            try:
                ipaddress.ip_address(addr)
            except ValueError:
                if not FQDN_RE.match(addr) and not HOSTNAME_RE.match(addr):
                    raise web.HTTPBadRequest(text=json.dumps({"error": "Endereço inválido"}), content_type="application/json") from None
            fields["address"] = addr
        if "port" in body:
            port = int(body["port"])
            if not 1 <= port <= 65535:
                raise web.HTTPBadRequest(text=json.dumps({"error": "Porta inválida"}), content_type="application/json")
            fields["port"] = str(port)
        if "ssl" in body:
            fields["ssl"] = "1" if body["ssl"] is True else "0"
        if not fields:
            _fail(web.HTTPBadRequest, "Nada para alterar")
        async with self._write_lock:
            # confirmar que o servidor ainda é o que a página mostrou
            _raw, view, _nets = await self._hap_state(fw)
            b = next((x for x in view["backends"] if x["id"] == bid), None)
            sv = next((x for x in (b or {}).get("servers") or [] if x.get("id") == sid), None)
            shared = [x["name"] for x in view["backends"] if x["id"] != bid and any(y.get("id") == sid for y in x["servers"])]
            if shared:
                _fail(web.HTTPConflict, f"Este servidor também é usado por {', '.join(shared)}; altera-o no OPNsense")
            if (
                not b
                or not sv
                or b.get("name") != body.get("backend_name")
                or sv.get("name") != body.get("server_name")
                or str(sv.get("address")) != str(body.get("orig_address"))
                or str(sv.get("port")) != str(body.get("orig_port"))
            ):
                _fail(web.HTTPConflict, "A configuração do HAProxy mudou entretanto; recarrega a página")
            await fw.hap_set("server", sid, fields)
            await fw.haproxy_apply()
        return web.json_response({"ok": True})

    async def haproxy_service(self, req: web.Request) -> web.Response:
        """Publicar um serviço novo: servidor + backend + ACL do host + ação use_backend ligada ao frontend."""
        fw = self._need_fw()
        body = await _body(req)
        host = str(body.get("host") or "").strip().lower()
        name = str(body.get("name") or "").strip()
        addr = str(body.get("address") or "").strip()
        fe_id = str(body.get("frontend_id") or "")
        try:
            port = int(body.get("port"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Porta inválida"}), content_type="application/json") from None
        ssl = body.get("ssl") is True
        if not UUID_RE.match(fe_id):
            _fail(web.HTTPBadRequest, "Frontend inválido")
        if not FQDN_RE.match(host):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Domínio inválido"}), content_type="application/json")
        if not NAME_RE.match(name):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Nome: só letras, números, '.', '_' e '-'"}), content_type="application/json")
        try:
            ipaddress.ip_address(addr)
        except ValueError:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Endereço do servidor tem de ser um IP"}), content_type="application/json") from None
        if not 1 <= port <= 65535:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Porta inválida"}), content_type="application/json")
        async with self._write_lock:
            raw, view, _nets = await self._hap_state(fw)
            f_raw = next((x for x in raw["frontends"] if x["uuid"] == fe_id), None)
            f = next((x for x in view["frontends"] if x["id"] == fe_id), None)
            if not f or not f_raw:
                raise web.HTTPBadRequest(text=json.dumps({"error": "Frontend não existe"}), content_type="application/json")
            if f.get("name") != body.get("frontend_name"):
                _fail(web.HTTPConflict, "A configuração do HAProxy mudou entretanto; recarrega a página")
            if f.get("type") != "http" or f.get("status") != "active":
                _fail(web.HTTPBadRequest, "Só é possível publicar em frontends HTTP ligados")
            if f["public"] and body.get("confirm_public") is not True:
                _fail(web.HTTPBadRequest, "Este frontend é público: confirma que o serviço fica acessível da Internet")
            low = name.lower()
            for kind in ("backends", "servers", "acls", "actions"):
                if any(str(x.get("name") or "").lower() == low for x in raw[kind]):
                    _fail(web.HTTPConflict, f"Já existe um objeto '{name}' no HAProxy ({kind}); escolhe outro nome")
            for a in raw["acls"]:
                expr = str(a.get("expression") or "")
                if expr.startswith("hdr") and str(a.get(expr) or "").lower() == host:
                    _fail(web.HTTPConflict, f"{host} já está publicado (ACL {a.get('name')})")
            created: list[tuple[str, str]] = []
            orig_actions = str(f_raw.get("linkedActions") or "")
            fe_changed = False
            try:
                sid = await fw.hap_add(
                    "server",
                    {"enabled": "1", "name": name, "description": host, "address": addr, "port": str(port),
                     "mode": "active", "type": "static", "ssl": "1" if ssl else "0", "sslVerify": "0"},
                )
                created.append(("server", sid))
                bid = await fw.hap_add(
                    "backend",
                    {"enabled": "1", "name": name, "description": host, "mode": "http", "algorithm": "source",
                     "linkedServers": sid, "healthCheckEnabled": "0", "forwardFor": "1"},
                )
                created.append(("backend", bid))
                aclid = await fw.hap_add("acl", {"name": name, "description": host, "expression": "hdr", "hdr": host})
                created.append(("acl", aclid))
                actid = await fw.hap_add(
                    "action",
                    {"enabled": "1", "name": name, "description": host, "testType": "if", "linkedAcls": aclid,
                     "operator": "and", "type": "use_backend", "use_backend": bid},
                )
                created.append(("action", actid))
                await fw.hap_set("frontend", fe_id, {"linkedActions": ",".join([*_ids(orig_actions), actid])})
                fe_changed = True
                await fw.haproxy_apply()
            except Exception:
                # qualquer erro (API, rede, timeout): desfazer o que ficou a meio, senão o próximo apply
                # (ou a renovação do certificado) publicaria o serviço sem ninguém ter confirmado
                await self._rollback(fw, fe_id if fe_changed else None, orig_actions, created)
                raise
        # condições mais largas (fim/início/regex do host) noutras ações podem apanhar o domínio primeiro
        acls = {x["uuid"]: x for x in raw["acls"]}
        acts = {x["uuid"]: x for x in raw["actions"]}
        broad = sorted(
            {
                acls[a].get("name")
                for aid in _ids(orig_actions)
                for a in _ids((acts.get(aid) or {}).get("linkedAcls"))
                if a in acls and str(acls[a].get("expression") or "") in ("hdr_beg", "hdr_end", "hdr_reg", "hdr_sub")
            }
        )
        warn = f"Atenção: o frontend tem regras mais largas antes desta ({', '.join(broad)})" if broad else None
        return web.json_response({"ok": True, "message": warn})

    async def haproxy_service_delete(self, req: web.Request) -> web.Response:
        """Despublicar: tira a ação do frontend e apaga-a, a ACL (se mais nenhuma ação a usar) e, se pedido, o backend."""
        fw = self._need_fw()
        fe_id = req.query.get("frontend_id", "")
        action_id = req.query.get("action_id", "")
        acl_name = req.query.get("acl", "")
        backend = req.query.get("backend", "")
        drop_backend = req.query.get("drop_backend") == "1"
        if not UUID_RE.match(fe_id) or not UUID_RE.match(action_id):
            _fail(web.HTTPBadRequest, "Identificador inválido")
        async with self._write_lock:
            raw, view, _nets = await self._hap_state(fw)
            svc = next((x for x in view["services"] if x["frontend_id"] == fe_id and x["action_id"] == action_id), None)
            # confirmar que o serviço ainda é o mesmo (a configuração pode ter mudado)
            if not svc:
                raise web.HTTPNotFound(text=json.dumps({"error": "Serviço não encontrado"}), content_type="application/json")
            if (svc.get("acl") or "") != acl_name or (svc.get("backend") or "") != backend:
                raise web.HTTPConflict(text=json.dumps({"error": "A configuração mudou entretanto; recarrega a página"}), content_type="application/json")
            f_raw = next(x for x in raw["frontends"] if x["uuid"] == fe_id)
            act = next(x for x in raw["actions"] if x["uuid"] == action_id)
            msg = None
            err: BaseException | None = None
            try:
                await fw.hap_set("frontend", fe_id, {"linkedActions": ",".join(i for i in _ids(f_raw.get("linkedActions")) if i != action_id)})
                # a ação (e as suas ACLs) só se apaga se nenhum outro frontend a usar
                in_other_fe = any(x["uuid"] != fe_id and action_id in _ids(x.get("linkedActions")) for x in raw["frontends"])
                if not in_other_fe:
                    await fw.hap_del("action", action_id)
                    others = [x for x in raw["actions"] if x["uuid"] != action_id]
                    acls = {x["uuid"]: x for x in raw["acls"]}
                    for acl_id in _ids(act.get("linkedAcls")):
                        # só a ACL do domínio; as de origem (ex. rede local) são partilhadas e ficam
                        if not str((acls.get(acl_id) or {}).get("expression") or "").startswith("hdr"):
                            continue
                        if not any(acl_id in _ids(x.get("linkedAcls")) for x in others):
                            await fw.hap_del("acl", acl_id)
                else:
                    others = list(raw["actions"])
                if drop_backend:
                    be_id = str(act.get("use_backend") or "")
                    still_used = (
                        any(be_id in (str(x.get("use_backend") or ""), str(x.get("map_use_backend_default") or "")) for x in others)
                        or any(str(x.get("defaultBackend") or "") == be_id for x in raw["frontends"])
                    )
                    b = next((x for x in raw["backends"] if x["uuid"] == be_id), None)
                    if still_used:
                        msg = f"Backend {backend} mantido: ainda é usado noutro sítio"
                    elif b:
                        await fw.hap_del("backend", be_id)
                        other_be = [x for x in raw["backends"] if x["uuid"] != be_id]
                        for sid in _ids(b.get("linkedServers")):
                            used = any(sid in _ids(x.get("linkedServers")) for x in other_be) or any(
                                sid in _ids(x.get("use_server")) for x in raw["actions"]
                            )
                            if not used:
                                await fw.hap_del("server", sid)
            except Exception as e:  # noqa: BLE001
                err = e
            # aplicar sempre: não deixar alterações parciais pendentes para o próximo apply
            try:
                await fw.haproxy_apply()
            except Exception as e:  # noqa: BLE001
                if err is None:
                    raise
                _LOGGER.error("HAProxy não aplicado depois de um erro ao remover o serviço: %s", e)
            if err is not None:
                raise err
        return web.json_response({"ok": True, "message": msg})

    async def _rollback(self, fw: OPNsense, fe_id: str | None, orig_actions: str, created: list[tuple[str, str]]) -> None:
        try:
            if fe_id:
                await fw.hap_set("frontend", fe_id, {"linkedActions": orig_actions})
            for kind, uuid in reversed(created):
                await fw.hap_del(kind, uuid)
            # o configtest regenera o ficheiro do HAProxy: repô-lo a partir da configuração restaurada
            await fw.haproxy_test()
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Rollback do serviço falhou (rever o HAProxy no OPNsense): %s", err)


@web.middleware
async def guard(request: web.Request, handler: Any) -> web.StreamResponse:
    if not ALLOW_ANY and request.remote not in INGRESS_IPS:
        return web.Response(status=403, text="Só acessível pelo Home Assistant (ingress)")
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except ApiError as err:
        return web.json_response({"error": str(err)}, status=502)
    except (KeyError, ValueError, TypeError) as err:
        return web.json_response({"error": f"Pedido inválido: {err}"}, status=400)
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Erro inesperado")
        return web.json_response({"error": f"Erro inesperado: {err}"}, status=500)


@web.middleware
async def no_cache(request: web.Request, handler: Any) -> web.StreamResponse:
    resp = await handler(request)
    # API nunca em cache; páginas e ficheiros estáticos sempre revalidados (uma versão nova do add-on
    # não pode misturar o index.html novo com o app.js antigo)
    resp.headers["Cache-Control"] = "no-store" if request.path.startswith("/api/") else "no-cache"
    return resp


def _static_version() -> str:
    """Hash dos ficheiros estáticos: muda a cada versão e força o browser a buscar os novos."""
    h = hashlib.sha256()
    for f in sorted(STATIC.glob("*")):
        if f.is_file():
            h.update(f.name.encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:10]


def build_app(opts: dict) -> web.Application:
    a = App(opts)
    app = web.Application(middlewares=[guard, no_cache])
    app.on_startup.append(a.start)
    app.on_cleanup.append(a.stop)

    version = _static_version()
    index_html = (STATIC / "index.html").read_text().replace("__V__", version)

    async def index(_r: web.Request) -> web.Response:
        return web.Response(text=index_html, content_type="text/html")

    app.router.add_get("/", index)
    app.router.add_get("/api/clients", a.clients)
    app.router.add_get("/api/map", a.network_map)
    app.router.add_get("/api/dhcp", a.dhcp)
    app.router.add_post("/api/dhcp", a.dhcp_save)
    app.router.add_delete("/api/dhcp", a.dhcp_delete)
    app.router.add_post("/api/omada/name", a.omada_name)
    app.router.add_get("/api/omada/wifi", a.omada_wifi)
    app.router.add_post("/api/omada/reconnect", a.omada_reconnect)
    app.router.add_post("/api/omada/lock", a.omada_lock)
    app.router.add_get("/api/haproxy", a.haproxy)
    app.router.add_post("/api/haproxy/server", a.haproxy_server)
    app.router.add_post("/api/haproxy/service", a.haproxy_service)
    app.router.add_delete("/api/haproxy/service", a.haproxy_service_delete)
    app.router.add_static("/static/", STATIC)
    return app


def main() -> None:
    opts = json.loads(OPTIONS_FILE.read_text()) if OPTIONS_FILE.exists() else {}
    if not opts.get("opnsense_api_key") or not opts.get("opnsense_api_secret"):
        _LOGGER.warning("Chave/segredo da API do OPNsense em falta nas opções")
    if not opts.get("omada_client_id"):
        _LOGGER.warning("Credenciais do Omada em falta nas opções")
    web.run_app(build_app(opts), host="0.0.0.0", port=int(os.environ.get("REDE_PORT", "8099")), access_log=None)


if __name__ == "__main__":
    main()
