"""Add-on Rede: interface única para o pfSense e o Omada (ingress do Home Assistant)."""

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

from apis import ApiError, Omada, PfSense, norm_mac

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


# ---------------------------------------------------------------- utilidades
def _looks_like_mac(s: str | None) -> bool:
    return bool(s) and bool(re.fullmatch(r"([0-9A-Fa-f]{2}[-:]){5}[0-9A-Fa-f]{2}", s.strip()))


def _iface_networks(interfaces: list[dict], vlans: list[dict]) -> list[dict]:
    """Redes IPv4 de cada interface do pfSense, com a tag VLAN se existir."""
    tags = {v.get("vlanif"): v.get("tag") for v in vlans}
    out = []
    for i in interfaces:
        ip, sub = i.get("ipaddr"), i.get("subnet")
        if not ip or not sub or not re.fullmatch(r"[\d.]+", str(ip)):
            continue
        try:
            net = ipaddress.ip_network(f"{ip}/{sub}", strict=False)
        except ValueError:
            continue
        out.append(
            {
                "id": i.get("id"),
                "descr": i.get("descr") or i.get("id"),
                "if": i.get("if"),
                "vlan": tags.get(i.get("if")),
                "net": net,
                "gw_ip": ip,
            }
        )
    return out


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


def _frontend_public(f: dict, nets: list[dict]) -> bool:
    """Pública, exceto se TODOS os endereços forem de interfaces locais conhecidas, localhost ou IPs dessas redes."""
    local_ids = {n["id"] for n in nets}
    addrs = f.get("a_extaddr") or []
    if not addrs:
        return True
    for a in addrs:
        ext = str(a.get("extaddr") or "").lower()
        if ext.startswith("localhost"):
            continue
        m = re.fullmatch(r"(.+)_ipv[46]", ext)
        if m and m.group(1) in local_ids:
            continue
        if ext == "custom" and _net_for_ip(nets, str(a.get("extaddr_custom") or "").strip()):
            continue
        return True
    return False


class App:
    def __init__(self, opts: dict) -> None:
        self.opts = opts
        self.session: ClientSession | None = None
        self.pf: PfSense | None = None
        self.om: Omada | None = None
        self._write_lock = asyncio.Lock()

    async def start(self, _app: web.Application) -> None:
        ssl = bool(self.opts.get("verify_ssl", False))
        self.session = ClientSession(connector=TCPConnector(limit=20))
        if self.opts.get("pfsense_api_key"):
            self.pf = PfSense(self.session, self.opts["pfsense_url"], self.opts["pfsense_api_key"], ssl)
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

    def _need_pf(self) -> PfSense:
        if not self.pf:
            raise web.HTTPServiceUnavailable(text=json.dumps({"error": "pfSense não configurado"}), content_type="application/json")
        return self.pf

    # ------------------------------------------------------------ recolha
    async def _collect(self) -> dict[str, Any]:
        pf, om = self.pf, self.om
        coros: dict[str, Any] = {}
        if pf:
            coros.update(
                interfaces=pf.interfaces(),
                vlans=pf.vlans(),
                leases=pf.leases(),
                arp=pf.arp(),
                dhcp_servers=pf.dhcp_servers(),
            )
        if om:
            coros.update(om_clients=om.clients(), om_devices=om.devices())
        data = await _gather(**coros)
        for k in ("interfaces", "vlans", "leases", "arp", "dhcp_servers", "om_clients", "om_devices"):
            data.setdefault(k, [])
        # reservas de todas as interfaces com DHCP
        if pf and data["dhcp_servers"]:
            maps = await _gather(**{s["id"]: pf.static_mappings(s["id"]) for s in data["dhcp_servers"]})
            data["_errors"] += maps.pop("_errors")
            data["static"] = maps
        else:
            data["static"] = {}
        data["nets"] = _iface_networks(data["interfaces"], data["vlans"])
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
            if not le.get("mac"):
                continue
            r = rec(le["mac"])
            r["lease"] = {
                "ip": le.get("ip"),
                "hostname": le.get("hostname") or "",
                "descr": le.get("descr") or "",
                "status": le.get("active_status"),
                "online": le.get("online_status"),
                "iface": le.get("if"),
            }
            r["sources"].append("dhcp")
        for a in d["arp"]:
            mac = a.get("mac_address")
            if not mac or a.get("permanent") or not MAC_RE.match(norm_mac(mac)):
                # entradas permanentes = interfaces do próprio pfSense
                continue
            r = rec(mac)
            r["arp"] = {
                "ip": a.get("ip_address"),
                "iface": a.get("interface"),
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
                # só ARP e fora das redes locais: router do ISP, IPTV, IP da WAN do próprio pfSense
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
        """Árvore da rede: pfSense → equipamentos Omada (uplinks e mesh) → portas partilhadas → clientes."""
        d = await self._collect()
        clients = self._merge_clients(d)
        topo: dict = {}
        omada_failed = any(e.startswith("om_") for e in d["_errors"])
        if self.om and not omada_failed:
            try:
                topo = await self.om.topology() or {}
            except Exception as err:  # noqa: BLE001 — Omada em baixo: mapa só com o pfSense
                d["_errors"].append(f"topologia: {err}")
        devs = {norm_mac(x.get("mac")): x for x in d["om_devices"]}
        tnodes = {norm_mac(n.get("mac")): n for n in topo.get("topologyNodes") or []}
        parent_of = {norm_mac(e.get("downLinkMac")): norm_mac(e.get("upLinkMac")) for e in topo.get("topologyEdges") or []}
        lan = next((n for n in d["nets"] if n["id"] == "lan"), d["nets"][0] if d["nets"] else None)
        nodes: list[dict] = [
            {"id": "gw", "parent": None, "kind": "gateway", "label": "pfSense", "sub": lan["gw_ip"] if lan else "", "online": True}
        ]

        def kind_of(t: str | None) -> str:
            return {"switch": "switch", "ap": "ap", "omada controller": "controller", "gateway": "gateway"}.get(str(t), "device")

        # porta do switch onde aparece o próprio pfSense (o uplink real do switch)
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
                continue  # o próprio pfSense já é a raiz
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
                    "label": f"Porta {port}", "sub": f"{len(members)} ligados" + (" · inclui o pfSense" if shared_gw else ""),
                }
            )
            for m in members:
                m["parent"] = gid
                m["edge_label"] = ""
        nodes.extend(cl_nodes)
        return web.json_response({"nodes": nodes, "errors": d["_errors"]})

    async def dhcp(self, _req: web.Request) -> web.Response:
        pf = self._need_pf()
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
                    "net": str(net["net"]) if net else "",
                    "vlan": net["vlan"] if net else None,
                    "enable": s.get("enable"),
                    "range_from": s.get("range_from"),
                    "range_to": s.get("range_to"),
                    "mappings": maps,
                }
            )
        del pf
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
            raise web.HTTPBadRequest(text=json.dumps({"error": f"O IP tem de estar na rede {net['net']} e não ser o do pfSense"}), content_type="application/json")
        if hostname and not HOSTNAME_RE.match(hostname):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Hostname só pode ter letras, números e '-'"}), content_type="application/json")
        if len(descr) > 200:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Descrição demasiado longa"}), content_type="application/json")
        return {"parent_id": iface, "mac": mac, "ipaddr": ip, "hostname": hostname, "descr": descr}

    async def dhcp_save(self, req: web.Request) -> web.Response:
        pf = self._need_pf()
        body = await _body(req)
        iface = str(body.get("iface") or "")
        async with self._write_lock:
            # leituras diretas: numa escrita, um erro de leitura aborta (não pode saltar as verificações)
            interfaces, vlans, servers, existing = await asyncio.gather(
                pf.interfaces(), pf.vlans(), pf.dhcp_servers(), pf.static_mappings(iface)
            )
            m = self._validate_mapping(body, _iface_networks(interfaces, vlans))
            srv = next((x for x in servers if x.get("id") == iface), None)
            if srv and srv.get("range_from") and srv.get("range_to"):
                try:
                    a = ipaddress.ip_address(m["ipaddr"])
                    if ipaddress.ip_address(srv["range_from"]) <= a <= ipaddress.ip_address(srv["range_to"]):
                        _fail(web.HTTPBadRequest, f"{m['ipaddr']} está dentro do pool dinâmico ({srv['range_from']} – {srv['range_to']}); escolhe um IP fora do pool")
                except ValueError:
                    pass
            mid = body.get("id")
            if mid is not None:
                mid = int(mid)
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
            if mid is None:
                await pf.post("services/dhcp_server/static_mapping", m)
            else:
                await pf.patch("services/dhcp_server/static_mapping", {**m, "id": mid})
            await pf.dhcp_apply()
            omada_msg = None
            if body.get("omada_name") and self.om and (m["descr"] or m["hostname"]):
                try:
                    await self.om.set_client_name(m["mac"], (m["descr"] or m["hostname"])[:128])
                    omada_msg = "nome atualizado no Omada"
                except ApiError as err:
                    omada_msg = f"Omada: {err}"
        return web.json_response({"ok": True, "omada": omada_msg})

    async def dhcp_delete(self, req: web.Request) -> web.Response:
        pf = self._need_pf()
        iface = req.query.get("iface", "")
        mac = norm_mac(req.query.get("mac"))
        ip = req.query.get("ip", "")
        async with self._write_lock:
            maps = await pf.static_mappings(iface)
            found = [e for e in maps if norm_mac(e.get("mac")) == mac and (e.get("ipaddr") or "") == ip]
            if len(found) != 1:
                _fail(web.HTTPNotFound if not found else web.HTTPConflict, "Reserva não encontrada" if not found else "Há reservas repetidas com este MAC e IP; apaga no pfSense")
            await pf.delete("services/dhcp_server/static_mapping", parent_id=iface, id=found[0]["id"])
            await pf.dhcp_apply()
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

    async def haproxy(self, _req: web.Request) -> web.Response:
        pf = self._need_pf()
        fe, be, interfaces, vlans = await asyncio.gather(pf.haproxy_frontends(), pf.haproxy_backends(), pf.interfaces(), pf.vlans())
        nets = _iface_networks(interfaces, vlans)
        checks: dict[tuple[str, str], Any] = {}
        for b in be:
            for s in b.get("servers") or []:
                checks[(s.get("address"), s.get("port"))] = None
        res = await asyncio.gather(*(self._tcp_check(h, p) for h, p in checks))
        checks = dict(zip(checks, res))
        backends = []
        for b in be:
            backends.append(
                {
                    "id": b["id"],
                    "name": b["name"],
                    "check_type": b.get("check_type"),
                    "servers": [
                        {
                            "id": s.get("id"),
                            "name": s.get("name"),
                            "address": s.get("address"),
                            "port": s.get("port"),
                            "ssl": bool(s.get("ssl")),
                            "status": s.get("status"),
                            "reachable": checks.get((s.get("address"), s.get("port"))),
                        }
                        for s in b.get("servers") or []
                    ],
                }
            )
        frontends = []
        services = []
        for f in fe:
            acls = {a.get("name"): a for a in f.get("ha_acls") or []}
            addrs = [f"{a.get('extaddr')}:{a.get('extaddr_port')}{' (SSL)' if a.get('extaddr_ssl') else ''}" for a in f.get("a_extaddr") or []]
            public = _frontend_public(f, nets)
            frontends.append({"id": f["id"], "name": f["name"], "status": f.get("status"), "type": f.get("type"), "addresses": addrs, "default_backend": f.get("backend_serverpool") or "", "public": public})
            for i, act in enumerate(f.get("a_actionitems") or []):
                if act.get("action") != "use_backend":
                    continue
                acl = acls.get(act.get("acl")) or {}
                services.append(
                    {
                        "frontend_id": f["id"],
                        "frontend": f["name"],
                        "frontend_status": f.get("status"),
                        "public": public,
                        "action_id": i,
                        "acl": act.get("acl"),
                        "match": acl.get("expression"),
                        "host": acl.get("value"),
                        "backend": act.get("backend"),
                    }
                )
        return web.json_response({"frontends": frontends, "backends": backends, "services": services})

    async def haproxy_server(self, req: web.Request) -> web.Response:
        """Alterar um servidor de um backend (estado, endereço, porta, SSL)."""
        pf = self._need_pf()
        body = await _body(req)
        patch: dict[str, Any] = {"parent_id": int(body["backend_id"]), "id": int(body["server_id"])}
        if "status" in body:
            if body["status"] not in ("active", "disabled", "backup", "inactive"):
                raise web.HTTPBadRequest(text=json.dumps({"error": "Estado inválido"}), content_type="application/json")
            patch["status"] = body["status"]
        if "address" in body:
            addr = str(body["address"]).strip()
            try:
                ipaddress.ip_address(addr)
            except ValueError:
                if not FQDN_RE.match(addr) and not HOSTNAME_RE.match(addr):
                    raise web.HTTPBadRequest(text=json.dumps({"error": "Endereço inválido"}), content_type="application/json") from None
            patch["address"] = addr
        if "port" in body:
            port = int(body["port"])
            if not 1 <= port <= 65535:
                raise web.HTTPBadRequest(text=json.dumps({"error": "Porta inválida"}), content_type="application/json")
            patch["port"] = str(port)
        if "ssl" in body:
            patch["ssl"] = bool(body["ssl"])
        async with self._write_lock:
            # os ids são posicionais: confirmar que ainda apontam para o mesmo backend/servidor
            be = await pf.haproxy_backends()
            b = next((x for x in be if x["id"] == patch["parent_id"]), None)
            sv = next((x for x in (b or {}).get("servers") or [] if x.get("id") == patch["id"]), None)
            if (
                not b
                or not sv
                or b.get("name") != body.get("backend_name")
                or sv.get("name") != body.get("server_name")
                or str(sv.get("address")) != str(body.get("orig_address"))
                or str(sv.get("port")) != str(body.get("orig_port"))
            ):
                _fail(web.HTTPConflict, "A configuração do HAProxy mudou entretanto; recarrega a página")
            await pf.patch("services/haproxy/backend/server", patch)
            await pf.haproxy_apply()
        return web.json_response({"ok": True})

    async def haproxy_service(self, req: web.Request) -> web.Response:
        """Publicar um serviço novo: backend + servidor + ACL host_matches + use_backend num frontend."""
        pf = self._need_pf()
        body = await _body(req)
        host = str(body.get("host") or "").strip().lower()
        name = str(body.get("name") or "").strip()
        addr = str(body.get("address") or "").strip()
        try:
            port = int(body.get("port"))
            fe_id = int(body.get("frontend_id"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Porta ou frontend inválidos"}), content_type="application/json") from None
        ssl = bool(body.get("ssl"))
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
            fe, be, interfaces, vlans = await asyncio.gather(pf.haproxy_frontends(), pf.haproxy_backends(), pf.interfaces(), pf.vlans())
            f = next((x for x in fe if x["id"] == fe_id), None)
            if not f:
                raise web.HTTPBadRequest(text=json.dumps({"error": "Frontend não existe"}), content_type="application/json")
            if f.get("name") != body.get("frontend_name"):
                _fail(web.HTTPConflict, "A configuração do HAProxy mudou entretanto; recarrega a página")
            if _frontend_public(f, _iface_networks(interfaces, vlans)) and body.get("confirm_public") is not True:
                _fail(web.HTTPBadRequest, "Este frontend é público: confirma que o serviço fica acessível da Internet")
            if any(b["name"].lower() == name.lower() for b in be):
                raise web.HTTPConflict(text=json.dumps({"error": f"Já existe um backend '{name}'"}), content_type="application/json")
            for x in fe:
                for a in x.get("ha_acls") or []:
                    if str(a.get("value", "")).lower() == host:
                        raise web.HTTPConflict(text=json.dumps({"error": f"{host} já está publicado no frontend {x['name']}"}), content_type="application/json")
                    if x["id"] == fe_id and a.get("name") == name:
                        raise web.HTTPConflict(text=json.dumps({"error": f"Já existe uma ACL '{name}' no frontend"}), content_type="application/json")
            await pf.post(
                "services/haproxy/backend",
                {
                    "name": name,
                    "check_type": "none",
                    "agent_port": "",
                    "persist_cookie_name": "",
                    "servers": [{"name": name, "address": addr, "port": str(port), "ssl": ssl, "sslserververify": False, "status": "active"}],
                },
            )
            try:
                await pf.post("services/haproxy/frontend/acl", {"parent_id": fe_id, "name": name, "expression": "host_matches", "value": host})
                await pf.post("services/haproxy/frontend/action", {"parent_id": fe_id, "action": "use_backend", "acl": name, "backend": name})
                await pf.haproxy_apply()
            except ApiError:
                # desfazer o que ficou a meio para não deixar configuração órfã nem pendente
                await self._rollback_service(pf, fe_id, name)
                raise
        # regras mais largas antes desta (ex. host_ends_with) podem apanhar o domínio primeiro
        broad = [
            a.get("name") for a in f.get("ha_acls") or []
            if a.get("expression") not in ("host_matches", None) and str(a.get("expression", "")).startswith("host")
        ]
        warn = f"Atenção: o frontend tem regras mais largas antes desta ({', '.join(broad)})" if broad else None
        return web.json_response({"ok": True, "message": warn})

    async def haproxy_service_delete(self, req: web.Request) -> web.Response:
        """Despublicar: apaga a ação use_backend, a ACL (se mais nenhuma ação a usar) e, se pedido, o backend."""
        pf = self._need_pf()
        fe_id = int(req.query["frontend_id"])
        action_id = int(req.query["action_id"])
        acl_name = req.query.get("acl", "")
        backend = req.query.get("backend", "")
        drop_backend = req.query.get("drop_backend") == "1"
        async with self._write_lock:
            fe, be = await asyncio.gather(pf.haproxy_frontends(), pf.haproxy_backends())
            f = next((x for x in fe if x["id"] == fe_id), None)
            actions = (f or {}).get("a_actionitems") or []
            if not f or action_id >= len(actions):
                raise web.HTTPNotFound(text=json.dumps({"error": "Serviço não encontrado"}), content_type="application/json")
            act = actions[action_id]
            # confirmar que o índice ainda aponta para o mesmo serviço (a lista pode ter mudado)
            if act.get("action") != "use_backend" or act.get("acl") != acl_name or act.get("backend") != backend:
                raise web.HTTPConflict(text=json.dumps({"error": "A configuração mudou entretanto; recarrega a página"}), content_type="application/json")
            msg = None
            try:
                await pf.delete("services/haproxy/frontend/action", parent_id=fe_id, id=action_id)
                if not any(i != action_id and a.get("acl") == acl_name for i, a in enumerate(actions)):
                    acl_idx = next((i for i, a in enumerate(f.get("ha_acls") or []) if a.get("name") == acl_name), None)
                    if acl_idx is not None:
                        await pf.delete("services/haproxy/frontend/acl", parent_id=fe_id, id=acl_idx)
                if drop_backend:
                    still_used = any(
                        x.get("backend_serverpool") == backend
                        or any(
                            a.get("backend") == backend
                            for i, a in enumerate(x.get("a_actionitems") or [])
                            if not (x["id"] == fe_id and i == action_id)
                        )
                        for x in fe
                    )
                    b = next((x for x in be if x["name"] == backend), None)
                    if still_used:
                        msg = f"Backend {backend} mantido: ainda é usado noutro sítio"
                    elif b:
                        await pf.delete("services/haproxy/backend", id=b["id"])
            finally:
                # aplicar sempre: não deixar alterações parciais pendentes para o próximo apply
                await pf.haproxy_apply()
        return web.json_response({"ok": True, "message": msg})

    async def _rollback_service(self, pf: PfSense, fe_id: int, name: str) -> None:
        try:
            fe, be = await asyncio.gather(pf.haproxy_frontends(), pf.haproxy_backends())
            f = next((x for x in fe if x["id"] == fe_id), {})
            for i, a in reversed(list(enumerate(f.get("a_actionitems") or []))):
                if a.get("acl") == name and a.get("backend") == name:
                    await pf.delete("services/haproxy/frontend/action", parent_id=fe_id, id=i)
            for i, a in reversed(list(enumerate(f.get("ha_acls") or []))):
                if a.get("name") == name:
                    await pf.delete("services/haproxy/frontend/acl", parent_id=fe_id, id=i)
            for b in be:
                if b["name"] == name:
                    await pf.delete("services/haproxy/backend", id=b["id"])
            await pf.haproxy_apply()
        except ApiError as err:
            _LOGGER.error("Rollback do serviço %s falhou: %s", name, err)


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
    if not opts.get("pfsense_api_key"):
        _LOGGER.warning("Chave do pfSense em falta nas opções")
    if not opts.get("omada_client_id"):
        _LOGGER.warning("Credenciais do Omada em falta nas opções")
    web.run_app(build_app(opts), host="0.0.0.0", port=int(os.environ.get("REDE_PORT", "8099")), access_log=None)


if __name__ == "__main__":
    main()
