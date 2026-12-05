"use strict";

// ------------------------------------------------------------------ utilidades
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const ipKey = (ip) => (/^\d+\.\d+\.\d+\.\d+$/.test(ip || "") ? ip.split(".").reduce((a, b) => a * 256 + +b, 0) : Infinity);

async function api(path, opts = {}) {
  const r = await fetch(path, {
    method: opts.method || "GET",
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  let data = null;
  try { data = await r.json(); } catch { /* resposta vazia */ }
  if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status}`);
  return data;
}

function showErrors(list) {
  const el = $("#errors");
  if (!list || !list.length) { el.hidden = true; return; }
  el.hidden = false;
  el.innerHTML = list.map(esc).join("<br>");
}

function signalClass(rssi) {
  if (rssi == null) return "wired";
  if (rssi >= -60) return "good";
  if (rssi >= -70) return "fair";
  return "poor";
}

// Diálogo genérico: fields = [{name,label,type,value,options,hint,readonly}]
function dialog(title, fields, onOk, okLabel = "Guardar") {
  const dlg = $("#dlg");
  $("#dlg-title").textContent = title;
  $("#dlg-ok").textContent = okLabel;
  $("#dlg-error").hidden = true;
  $("#dlg-body").innerHTML = fields.map((f) => {
    if (f.type === "checkbox")
      return `<label class="inline"><input type="checkbox" name="${f.name}" ${f.value ? "checked" : ""}> ${esc(f.label)}</label>${f.hint ? `<div class="hint">${esc(f.hint)}</div>` : ""}`;
    if (f.type === "select")
      return `<label>${esc(f.label)}</label><select name="${f.name}">${f.options.map((o) => `<option value="${esc(o.value)}" ${o.value == f.value ? "selected" : ""}>${esc(o.label)}</option>`).join("")}</select>${f.hint ? `<div class="hint">${esc(f.hint)}</div>` : ""}`;
    if (f.type === "text-only")
      return `<p>${f.html}</p>`;
    return `<label>${esc(f.label)}</label><input type="${f.type || "text"}" name="${f.name}" value="${esc(f.value ?? "")}" ${f.readonly ? "readonly" : ""} ${f.required ? "required" : ""} placeholder="${esc(f.placeholder || "")}">${f.hint ? `<div class="hint">${esc(f.hint)}</div>` : ""}`;
  }).join("");
  const form = $("#dlg-form");
  form.onsubmit = async (ev) => {
    if (ev.submitter && ev.submitter.value === "cancel") return;
    ev.preventDefault();
    const vals = {};
    for (const f of fields) {
      const el = form.elements[f.name];
      if (!el) continue;
      vals[f.name] = f.type === "checkbox" ? el.checked : el.value.trim();
    }
    const btn = $("#dlg-ok");
    btn.disabled = true;
    try {
      await onOk(vals);
      dlg.close();
    } catch (e) {
      $("#dlg-error").textContent = e.message;
      $("#dlg-error").hidden = false;
    } finally {
      btn.disabled = false;
    }
  };
  dlg.showModal();
}

// ------------------------------------------------------------------ separadores
const loaders = {};
let current = "clientes";
$$("nav button").forEach((b) => b.addEventListener("click", () => {
  $$("nav button").forEach((x) => x.classList.toggle("active", x === b));
  $$("main > section").forEach((s) => (s.hidden = s.id !== "tab-" + b.dataset.tab));
  current = b.dataset.tab;
  location.hash = current;
  load();
}));
$("#refresh").addEventListener("click", () => load(true));

async function load(force) {
  const btn = $("#refresh");
  btn.classList.add("spin");
  try { await loaders[current](force); }
  catch (e) { showErrors([e.message]); }
  finally { btn.classList.remove("spin"); }
}

// ------------------------------------------------------------------ clientes
let clients = [];
let networks = [];
let cSort = { key: "ip", dir: 1 };

loaders.clientes = async () => {
  const d = await api("api/clients");
  clients = d.clients;
  networks = d.networks;
  showErrors(d.errors);
  const sel = $("#c-net");
  const v = sel.value;
  sel.innerHTML = `<option value="">Todas as redes</option>` + networks.map((n) => `<option value="${esc(n.id)}">${esc(n.descr)}${n.vlan ? " (VLAN " + esc(n.vlan) + ")" : ""} · ${esc(n.net)}</option>`).join("");
  sel.value = v;
  renderClients();
};

function linkText(c) {
  const l = c.link;
  if (l.type === "wifi") return `📶 ${esc(l.ap || "?")} <span class="muted">${esc(l.ssid || "")}</span>`;
  if (l.type === "cabo") return `🔌 ${esc(l.switch || "?")}${l.port ? " p" + esc(l.port) : ""}`;
  return `<span class="muted">—</span>`;
}

function sortVal(c, k) {
  switch (k) {
    case "ip": return ipKey(c.ip);
    case "online": return c.online ? 0 : 1;
    case "rssi": return c.rssi == null ? 999 : -c.rssi;
    case "reserved": return c.reservation ? 0 : 1;
    case "link": return (c.link.ap || c.link.switch || "~") + (c.link.port || "");
    default: return String(c[k] || "~").toLowerCase();
  }
}

function renderClients() {
  const q = $("#c-search").value.toLowerCase();
  const net = $("#c-net").value;
  const lk = $("#c-link").value;
  const showOff = $("#c-offline").checked;
  const noRes = $("#c-noreserve").checked;
  let rows = clients.filter((c) => {
    if (!showOff && !c.online) return false;
    if (net && c.iface !== net) return false;
    if (lk && c.link.type !== lk) return false;
    if (noRes && c.reservation) return false;
    if (q) {
      const hay = [c.name, c.ip, c.mac, c.vendor, c.network, c.link.ap, c.link.ssid, c.link.switch, c.omada_name].join(" ").toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
  rows.sort((a, b) => {
    const x = sortVal(a, cSort.key), y = sortVal(b, cSort.key);
    return (x < y ? -1 : x > y ? 1 : 0) * cSort.dir;
  });
  $("#c-count").textContent = `${rows.length} de ${clients.length}`;
  $("#c-table tbody").innerHTML = rows.map((c, i) => {
    const sig = c.rssi != null
      ? `<span class="bar"><i style="width:${Math.max(5, Math.min(100, c.signal ?? 0))}%;background:var(--${signalClass(c.rssi)})"></i></span>${esc(c.rssi)} dBm`
      : "";
    const res = c.reservation
      ? `<span title="${esc(c.reservation.iface)}">✔ ${esc(c.reservation.ip)}</span>`
      : (c.iface && c.ip ? `<button class="small" data-reserve="${esc(c.mac)}">Reservar</button>` : "");
    const warn = c.warnings.map((w) => `<span class="tag warn" title="${esc(w)}">!</span>`).join("");
    const vlan = c.vlan ? `<span class="tag">VLAN ${esc(c.vlan)}</span>` : "";
    return `<tr class="${c.online ? "" : "offline"}">
      <td><span class="dot ${c.online ? "on" : "off"}"></span></td>
      <td>${esc(c.name) || `<span class="muted">${esc(c.vendor || "sem nome")}</span>`}${warn}</td>
      <td class="mono">${esc(c.ip)}</td>
      <td class="mono">${esc(c.mac)}</td>
      <td>${esc(c.network)}${vlan}</td>
      <td>${linkText(c)}</td>
      <td>${sig}</td>
      <td>${res}</td>
    </tr>`;
  }).join("");
}

["#c-search", "#c-net", "#c-link", "#c-offline", "#c-noreserve"].forEach((s) => $(s).addEventListener("input", renderClients));
$$("#c-table th").forEach((th) => th.addEventListener("click", () => {
  const k = th.dataset.sort;
  cSort = { key: k, dir: cSort.key === k ? -cSort.dir : 1 };
  renderClients();
}));
$("#c-table").addEventListener("click", (ev) => {
  const mac = ev.target.dataset && ev.target.dataset.reserve;
  if (!mac) return;
  const c = clients.find((x) => x.mac === mac);
  reservationDialog({
    iface: c.iface, mac: c.mac, ip: c.ip,
    hostname: (c.lease && c.lease.hostname) || "",
    descr: c.name || c.omada_name || "",
  }, () => loaders.clientes());
});

// ------------------------------------------------------------------ reservas DHCP
let dhcp = { servers: [] };

function slugHost(s) {
  return String(s || "").normalize("NFD").replace(/[̀-ͯ]/g, "").replace(/[^A-Za-z0-9-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 63);
}

function reservationDialog(m, after) {
  const isNew = m.id == null;
  const servers = dhcp.servers.length ? dhcp.servers : networks.map((n) => ({ id: n.id, descr: n.descr, net: n.net }));
  const srv = servers.find((s) => s.id === m.iface);
  const rangeHint = srv && srv.range_from ? `Pool dinâmico: ${srv.range_from} – ${srv.range_to}` : "";
  dialog(isNew ? "Nova reserva DHCP" : "Editar reserva DHCP", [
    { name: "iface", label: "Rede", type: "select", value: m.iface, options: (isNew ? servers : servers.filter((s) => s.id === m.iface)).map((s) => ({ value: s.id, label: `${s.descr} · ${s.net || ""}` })), hint: isNew ? "" : "Para mudar de rede, apaga a reserva e cria outra." },
    { name: "mac", label: "MAC", value: m.mac, required: true, placeholder: "aa:bb:cc:dd:ee:ff" },
    { name: "ip", label: "IP", value: m.ip, required: true, hint: rangeHint },
    { name: "hostname", label: "Hostname (DNS)", value: m.hostname || slugHost(m.descr), hint: "Só letras, números e '-'. Fica registado no DNS do pfSense." },
    { name: "descr", label: "Descrição", value: m.descr },
    { name: "omada_name", label: "Usar a descrição como nome do cliente no Omada", type: "checkbox", value: true },
  ], async (v) => {
    if (!confirm(`${isNew ? "Criar" : "Alterar"} a reserva ${v.mac} → ${v.ip} no pfSense e aplicar o DHCP?`)) throw new Error("Cancelado");
    const r = await api("api/dhcp", { method: "POST", body: { ...v, id: m.id, orig_mac: m.mac, orig_iface: isNew ? undefined : m.iface } });
    if (r.omada && !r.omada.startsWith("nome")) alert(r.omada);
    await after();
  });
}

loaders.dhcp = async () => {
  dhcp = await api("api/dhcp");
  showErrors(dhcp.errors);
  const sel = $("#d-server");
  const v = sel.value;
  sel.innerHTML = dhcp.servers.map((s) => `<option value="${esc(s.id)}">${esc(s.descr)}${s.vlan ? " (VLAN " + esc(s.vlan) + ")" : ""} · ${s.mappings.length} reservas</option>`).join("");
  if (v && dhcp.servers.some((s) => s.id === v)) sel.value = v;
  renderDhcp();
};

function renderDhcp() {
  const s = dhcp.servers.find((x) => x.id === $("#d-server").value);
  if (!s) { $("#d-table tbody").innerHTML = ""; return; }
  $("#d-range").textContent = `${s.net} · pool ${s.range_from || "?"} – ${s.range_to || "?"}${s.enable ? "" : " · DHCP desligado"}`;
  const q = $("#d-search").value.toLowerCase();
  const rows = s.mappings
    .filter((m) => !q || [m.ip, m.mac, m.hostname, m.descr, m.omada_name].join(" ").toLowerCase().includes(q))
    .sort((a, b) => ipKey(a.ip) - ipKey(b.ip));
  $("#d-table tbody").innerHTML = rows.map((m) => {
    const diff = m.current_ip && m.current_ip !== m.ip ? `<span class="tag warn" title="Está com ${esc(m.current_ip)}">${esc(m.current_ip)}</span>` : "";
    return `<tr class="${m.online ? "" : "offline"}">
      <td><span class="dot ${m.online ? "on" : "off"}"></span></td>
      <td class="mono">${esc(m.ip)}${diff}</td>
      <td class="mono">${esc(m.mac)}</td>
      <td>${esc(m.hostname)}</td>
      <td>${esc(m.descr)}</td>
      <td>${esc(m.omada_name)}</td>
      <td><button class="small" data-edit="${esc(m.mac)}">Editar</button> <button class="small danger" data-del="${esc(m.mac)}">Apagar</button></td>
    </tr>`;
  }).join("");
}

$("#d-server").addEventListener("input", renderDhcp);
$("#d-search").addEventListener("input", renderDhcp);
$("#d-new").addEventListener("click", () => reservationDialog({ iface: $("#d-server").value, mac: "", ip: "", hostname: "", descr: "" }, loaders.dhcp));
$("#d-table").addEventListener("click", async (ev) => {
  const s = dhcp.servers.find((x) => x.id === $("#d-server").value);
  const ed = ev.target.dataset.edit, del = ev.target.dataset.del;
  if (ed) {
    const m = s.mappings.find((x) => x.mac === ed);
    reservationDialog({ ...m, iface: s.id }, loaders.dhcp);
  } else if (del) {
    const m = s.mappings.find((x) => x.mac === del);
    if (!confirm(`Apagar a reserva ${m.descr || m.hostname || m.mac} (${m.ip})?`)) return;
    try {
      await api(`api/dhcp?iface=${encodeURIComponent(s.id)}&mac=${encodeURIComponent(m.mac)}&ip=${encodeURIComponent(m.ip)}`, { method: "DELETE" });
      await loaders.dhcp();
    } catch (e) { alert(e.message); }
  }
});

// ------------------------------------------------------------------ mapa
let network = null;
let mapData = null;

loaders.mapa = async () => {
  mapData = await api("api/map");
  showErrors(mapData.errors);
  drawMap();
};

function drawMap() {
  if (!mapData) return;
  const showClients = $("#m-clients").checked;
  const showArp = $("#m-arp").checked;
  const css = getComputedStyle(document.documentElement);
  const col = (n) => css.getPropertyValue("--" + n).trim();
  const keep = new Set();
  const nodes = mapData.nodes.filter((n) => {
    if (n.group === "client") {
      if (!showClients) return false;
      const viaArp = mapData.edges.some((e) => e.to === n.id && e.kind === "arp");
      if (viaArp && !showArp) return false;
    }
    if (n.group === "network" && !showArp) return false;
    keep.add(n.id);
    return true;
  }).map((n) => {
    const base = { id: n.id, label: n.label, title: n.title };
    switch (n.group) {
      case "gateway": return { ...base, shape: "box", color: { background: col("accent"), border: col("accent") }, font: { color: "#fff", size: 16 }, level: 0 };
      case "switch": return { ...base, shape: "box", color: { background: n.online ? "#5c6bc0" : col("line"), border: "#5c6bc0" }, font: { color: "#fff" }, level: 1 };
      case "ap": return { ...base, shape: "ellipse", color: { background: n.online ? "#26a69a" : col("line"), border: "#26a69a" }, font: { color: "#fff" }, level: 2, label: "📡 " + n.label };
      case "network": return { ...base, shape: "box", color: { background: col("line"), border: col("muted") }, font: { color: col("text") }, level: 1 };
      default: {
        const c = n.wifi ? col(signalClass(n.rssi)) : col("wired");
        return { ...base, shape: "dot", size: 8, color: { background: c, border: c }, font: { color: col("text"), size: 11 }, level: 3 };
      }
    }
  });
  const edges = mapData.edges.filter((e) => keep.has(e.from) && keep.has(e.to)).map((e) => ({
    from: e.from, to: e.to, label: e.label || undefined, dashes: !!e.dashes,
    color: { color: e.kind === "uplink" ? col("accent") : col("line") },
    width: e.kind === "uplink" ? 2 : 1,
    font: { size: 10, color: col("muted"), strokeWidth: 0 },
    smooth: false,
  }));
  const data = { nodes: new vis.DataSet(nodes), edges: new vis.DataSet(edges) };
  const options = {
    layout: showClients ? { improvedLayout: nodes.length < 150 } : { hierarchical: { direction: "UD", sortMethod: "directed", levelSeparation: 110 } },
    physics: showClients
      ? { solver: "forceAtlas2Based", forceAtlas2Based: { gravitationalConstant: -60, springLength: 70 }, stabilization: { iterations: 300 } }
      : false,
    interaction: { hover: true, tooltipDelay: 150 },
  };
  if (network) network.destroy();
  network = new vis.Network($("#map"), data, options);
  network.on("click", (p) => {
    const n = mapData.nodes.find((x) => x.id === p.nodes[0]);
    $("#map-info").textContent = n ? `${n.label} — ${n.title || ""}` : "";
  });
}
$("#m-clients").addEventListener("input", drawMap);
$("#m-arp").addEventListener("input", drawMap);

// ------------------------------------------------------------------ HAProxy
let hap = null;
const srvId = (b, sv) => ({ backend_name: b.name, server_name: sv.name, orig_address: sv.address, orig_port: sv.port });

loaders.haproxy = async () => {
  hap = await api("api/haproxy");
  showErrors([]);
  const beByName = Object.fromEntries(hap.backends.map((b) => [b.name, b]));
  const used = new Set(hap.services.map((s) => s.backend));
  const rows = hap.services.map((s) => ({ s, b: beByName[s.backend] }));
  // backends sem domínio (só por defeito ou órfãos)
  hap.backends.filter((b) => !used.has(b.name)).forEach((b) => rows.push({ s: null, b }));
  $("#h-services tbody").innerHTML = rows.map(({ s, b }) => {
    const servers = (b ? b.servers : []).map((sv) => {
      const st = sv.status === "active"
        ? (sv.reachable === false ? `<span class="dot poor"></span>sem resposta` : sv.reachable ? `<span class="dot good"></span>ativo` : `<span class="dot wired"></span>ativo`)
        : `<span class="dot off"></span>${esc(sv.status)}`;
      const toggle = sv.status === "active"
        ? `<button class="small danger" data-srv="${b.id}:${sv.id}:disabled">Desligar</button>`
        : `<button class="small" data-srv="${b.id}:${sv.id}:active">Ligar</button>`;
      return { html: `<span class="mono">${esc(sv.address)}:${esc(sv.port)}</span>${sv.ssl ? '<span class="tag">SSL</span>' : ""}`, st, actions: `${toggle} <button class="small" data-edit-srv="${b.id}:${sv.id}">Editar</button>` };
    });
    const first = servers[0] || { html: '<span class="muted">sem servidores</span>', st: "", actions: "" };
    const host = s ? `${esc(s.host || "?")}${s.public ? '<span class="tag pub" title="Frontend na WAN">Internet</span>' : '<span class="tag">LAN</span>'}` : `<span class="muted">(sem domínio)</span>`;
    const fe = s ? `${esc(s.frontend)}${s.frontend_status !== "active" ? ' <span class="tag">desligado</span>' : ""}` : "";
    const unpub = s ? ` <button class="small danger" data-unpub="${hap.services.indexOf(s)}" title="Remover o domínio do frontend">Remover</button>` : "";
    return `<tr><td>${host}</td><td>${fe}</td><td>${esc(b ? b.name : s.backend)}</td><td>${first.html}</td><td>${first.st}</td><td>${first.actions}${unpub}</td></tr>`;
  }).join("");
  $("#h-frontends tbody").innerHTML = hap.frontends.map((f) => `<tr>
    <td>${esc(f.name)}</td><td>${f.status === "active" ? '<span class="dot on"></span>ativo' : '<span class="dot off"></span>' + esc(f.status)}</td>
    <td class="mono">${f.addresses.map(esc).join(", ")}</td><td>${esc(f.default_backend)}</td></tr>`).join("");
};

$("#h-services").addEventListener("click", async (ev) => {
  const t = ev.target.dataset;
  if (t.srv) {
    const [bid, sid, status] = t.srv.split(":");
    const b = hap.backends.find((x) => x.id == bid);
    const sv = b.servers.find((x) => x.id == sid);
    if (!confirm(`${status === "active" ? "Ligar" : "Desligar"} o servidor ${sv.name} (${sv.address}:${sv.port}) do backend ${b.name} e aplicar o HAProxy?`)) return;
    try {
      await api("api/haproxy/server", { method: "POST", body: { backend_id: +bid, server_id: +sid, status, ...srvId(b, sv) } });
      await loaders.haproxy();
    } catch (e) { alert(e.message); }
  } else if (t.unpub) {
    const s = hap.services[+t.unpub];
    dialog(`Remover ${s.host}`, [
      { type: "text-only", name: "_", html: `Remove o domínio <b>${esc(s.host)}</b> do frontend <b>${esc(s.frontend)}</b> (ação e ACL).` },
      { name: "drop_backend", label: `Apagar também o backend ${s.backend} (só se mais nada o usar)`, type: "checkbox", value: false },
    ], async (v) => {
      if (!confirm(`Remover ${s.host} do HAProxy e aplicar?`)) throw new Error("Cancelado");
      const q = new URLSearchParams({ frontend_id: s.frontend_id, action_id: s.action_id, acl: s.acl || "", backend: s.backend || "", drop_backend: v.drop_backend ? "1" : "0" });
      const r = await api(`api/haproxy/service?${q}`, { method: "DELETE" });
      if (r.message) alert(r.message);
      await loaders.haproxy();
    }, "Remover");
  } else if (t.editSrv) {
    const [bid, sid] = t.editSrv.split(":");
    const b = hap.backends.find((x) => x.id == bid);
    const sv = b.servers.find((x) => x.id == sid);
    dialog(`Servidor ${sv.name} (backend ${b.name})`, [
      { name: "address", label: "Endereço", value: sv.address, required: true },
      { name: "port", label: "Porta", type: "number", value: sv.port, required: true },
      { name: "ssl", label: "Ligar ao servidor por HTTPS (SSL)", type: "checkbox", value: sv.ssl },
    ], async (v) => {
      if (!confirm(`Alterar ${b.name} para ${v.address}:${v.port} e aplicar o HAProxy?`)) throw new Error("Cancelado");
      await api("api/haproxy/server", { method: "POST", body: { backend_id: +bid, server_id: +sid, address: v.address, port: +v.port, ssl: v.ssl, ...srvId(b, sv) } });
      await loaders.haproxy();
    });
  }
});

$("#h-new").addEventListener("click", () => {
  if (!hap) return;
  const fes = hap.frontends.filter((f) => f.status === "active" && f.type === "http");
  dialog("Publicar serviço no HAProxy", [
    { name: "frontend_id", label: "Frontend", type: "select", value: fes[0] && fes[0].id, options: fes.map((f) => ({ value: f.id, label: `${f.public ? "🌐 INTERNET · " : "🏠 LAN · "}${f.name} · ${f.addresses.join(", ")}` })), hint: "🌐 = o serviço fica acessível da Internet." },
    { name: "host", label: "Domínio", required: true, placeholder: "servico.exemplo.net", hint: "Tem de estar coberto pelo certificado do frontend (ex. *.exemplo.net); o pfSense recusa os outros com 503." },
    { name: "name", label: "Nome do backend", required: true, placeholder: "Servico" },
    { name: "address", label: "IP do servidor", required: true, placeholder: "192.168.1.x" },
    { name: "port", label: "Porta do servidor", type: "number", required: true },
    { name: "ssl", label: "O servidor usa HTTPS", type: "checkbox", value: false },
  ], async (v) => {
    const fe = hap.frontends.find((f) => f.id == v.frontend_id);
    const pub = !!fe.public;
    if (!confirm(`Publicar ${v.host} → ${v.address}:${v.port} no frontend ${fe.name}${pub ? " (FICA ACESSÍVEL DA INTERNET)" : ""} e aplicar o HAProxy?`)) throw new Error("Cancelado");
    const r = await api("api/haproxy/service", { method: "POST", body: { ...v, frontend_id: +v.frontend_id, frontend_name: fe.name, port: +v.port, confirm_public: pub } });
    if (r.message) alert(r.message);
    await loaders.haproxy();
  }, "Publicar");
});

// ------------------------------------------------------------------ arranque
const start = (location.hash || "").slice(1);
if (loaders[start]) $(`nav button[data-tab="${start}"]`).click();
else load();
