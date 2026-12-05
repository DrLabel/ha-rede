"use strict";
// Mapa da rede em árvore horizontal (SVG próprio, sem bibliotecas).
// Atualiza sozinho: os nós deslizam para a posição nova e o zoom/posição/ramos recolhidos mantêm-se.

const NetMap = (() => {
  const NS = "http://www.w3.org/2000/svg";
  const X_STEP = 210;      // distância entre colunas
  const ROW = 34;          // altura de cada folha
  const R = 19;            // raio dos nós de infraestrutura
  const PILL_H = 26;

  const ICONS = {
    // traços simples, desenhados num quadrado de 24x24 centrado em (0,0)
    gateway: "M0-9 L8-6 V1 C8 6 4 9 0 10 C-4 9-8 6-8 1 V-6 Z M-3 0 L-1 3 L4-3",
    switch: "M-8-5 H8 V5 H-8 Z M-5 0 H-3 M-1 0 H1 M3 0 H5",
    ap: "M-8-2 A11 11 0 0 1 8-2 M-5 1 A7 7 0 0 1 5 1 M-2 4 A3 3 0 0 1 2 4 M0 7 L0 7.5",
    controller: "M-7 5 H7 A4 4 0 0 0 6-3 A6 6 0 0 0-5-3 A4 4 0 0 0-7 5 Z",
    group: "M0-7 V-2 M-7 2 H7 M-7 2 V7 M0 2 V7 M7 2 V7 M-3-9 H3 V-5 H-3 Z",
    network: "M0-8 A8 8 0 1 0 0.01-8 Z M-8 0 H8 M0-8 C-4-4-4 4 0 8 M0-8 C4-4 4 4 0 8",
    device: "M-7-6 H7 V4 H-7 Z M-3 8 H3 M0 4 V8",
    wifi: "M-6-1 A8 8 0 0 1 6-1 M-3 2 A4 4 0 0 1 3 2 M0 5 L0 5.5",
    wired: "M-6-5 H6 V3 H-6 Z M-2 7 H2 M0 3 V7",
  };

  // localStorage pode não existir (modo privado, iframe sem permissão): nunca falhar por isso
  const store = {
    get(k, def) { try { const v = localStorage.getItem(k); return v == null ? def : JSON.parse(v); } catch { return def; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* sem armazenamento */ } },
  };
  let svg, root, gEdges, gNodes, tip, measureCtx;
  let data = [];
  let collapsed = new Set(store.get("rede.map.collapsed", []));
  let view = store.get("rede.map.view", null); // {x,y,k}
  let positions = new Map();   // id -> {x,y} da última renderização (para animar)
  let onSelect = () => {};
  let highlight = "";
  let firstDraw = true;

  let colors = {};
  const readColors = () => {
    const cs = getComputedStyle(document.documentElement);
    for (const k of ["good", "fair", "poor", "wired"]) colors[k] = cs.getPropertyValue("--" + k).trim();
  };
  const css = (n) => colors[n];
  const sigColor = (rssi) => (rssi == null ? css("wired") : rssi >= -60 ? css("good") : rssi >= -70 ? css("fair") : css("poor"));
  const el = (tag, attrs = {}, parent) => {
    const e = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) if (v != null) e.setAttribute(k, v);
    if (parent) parent.appendChild(e);
    return e;
  };
  const textWidth = (t, font = "12px system-ui") => {
    measureCtx = measureCtx || document.createElement("canvas").getContext("2d");
    measureCtx.font = font;
    return measureCtx.measureText(t).width;
  };
  const clip = (t, max) => (t.length > max ? t.slice(0, max - 1) + "…" : t);

  function init(container, selectCb) {
    onSelect = selectCb || onSelect;
    container.innerHTML = "";
    svg = el("svg", { class: "netmap", width: "100%", height: "100%" }, container);
    root = el("g", {}, svg);
    gEdges = el("g", {}, root);
    gNodes = el("g", {}, root);
    tip = document.createElement("div");
    tip.className = "netmap-tip";
    tip.hidden = true;
    container.appendChild(tip);
    setupPanZoom();
  }

  // ---------------------------------------------------------------- pan / zoom
  let saveTimer = null;
  function applyView() {
    root.setAttribute("transform", `translate(${view.x},${view.y}) scale(${view.k})`);
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => store.set("rede.map.view", view), 300);
  }
  function setupPanZoom() {
    let drag = null;
    svg.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      if (!ev.deltaY) return; // scroll horizontal do trackpad
      const r = svg.getBoundingClientRect();
      const mx = ev.clientX - r.left, my = ev.clientY - r.top;
      const k = Math.min(3, Math.max(0.15, view.k * (ev.deltaY < 0 ? 1.12 : 1 / 1.12)));
      view.x = mx - ((mx - view.x) * k) / view.k;
      view.y = my - ((my - view.y) * k) / view.k;
      view.k = k;
      applyView();
    }, { passive: false });
    svg.addEventListener("pointerdown", (ev) => {
      if (ev.target.closest(".node")) return;
      drag = { x: ev.clientX - view.x, y: ev.clientY - view.y };
      svg.setPointerCapture(ev.pointerId);
      svg.classList.add("dragging");
    });
    svg.addEventListener("pointermove", (ev) => {
      if (!drag) return;
      view.x = ev.clientX - drag.x;
      view.y = ev.clientY - drag.y;
      applyView();
    });
    const endDrag = () => { drag = null; svg.classList.remove("dragging"); };
    svg.addEventListener("pointerup", endDrag);
    svg.addEventListener("pointercancel", endDrag);
    svg.addEventListener("lostpointercapture", endDrag);
  }

  // readable=true: não descer abaixo de 0,6 (mapas grandes ficam legíveis, centrados na raiz)
  function fit(readable) {
    const b = root.getBBox();
    const r = svg.getBoundingClientRect();
    if (!b.width || !r.width) return;
    let k = Math.min(1.4, Math.max(0.15, Math.min((r.width - 40) / b.width, (r.height - 40) / b.height)));
    if (readable === true && k < 0.6) {
      k = 0.6;
      const rootPos = current.get("gw");
      const ry = rootPos ? rootPos.y : b.y + b.height / 2;
      view = { k, x: 40 - b.x * k + R * k, y: r.height / 2 - ry * k };
    } else {
      view = { k, x: (r.width - b.width * k) / 2 - b.x * k, y: (r.height - b.height * k) / 2 - b.y * k };
    }
    applyView();
  }

  // ---------------------------------------------------------------- layout
  function buildTree() {
    const byId = new Map(data.map((n) => [n.id, { ...n, children: [] }]));
    let rootNode = null;
    for (const n of byId.values()) {
      const p = n.parent && byId.get(n.parent);
      if (p) p.children.push(n);
      else if (!rootNode || n.kind === "gateway") rootNode = n;
    }
    const order = { switch: 0, ap: 1, controller: 2, group: 3, network: 4, device: 5, client: 6 };
    const sortRec = (n) => {
      n.children.sort((a, b) => (order[a.kind] ?? 9) - (order[b.kind] ?? 9) || String(a.label).localeCompare(String(b.label), "pt"));
      n.children.forEach(sortRec);
    };
    if (rootNode) sortRec(rootNode);
    return rootNode;
  }

  function countLeaves(n) {
    return n.children.length ? n.children.reduce((s, c) => s + countLeaves(c), 0) : 1;
  }

  function layout(rootNode) {
    const out = [];
    let y = 0;
    const walk = (n, depth) => {
      n.depth = depth;
      n.x = depth * X_STEP;
      const kids = collapsed.has(n.id) ? [] : n.children;
      n.hidden = n.children.length - kids.length ? countLeaves(n) : 0;
      if (!kids.length) {
        // equipamentos sem filhos têm rótulo por baixo do círculo: precisam de mais espaço
        const h = n.kind === "client" ? ROW : ROW * 1.9;
        n.y = y + (h - ROW) / 2;
        y += h;
      } else {
        kids.forEach((c) => walk(c, depth + 1));
        // infraestrutura: centrada nos filhos
        n.y = (kids[0].y + kids[kids.length - 1].y) / 2;
      }
      n.shown = kids;
      out.push(n);
    };
    walk(rootNode, 0);
    return out;
  }

  // ---------------------------------------------------------------- desenho
  function edgePath(a, b) {
    const x1 = a.x + (a.kind === "client" ? 0 : R), y1 = a.y;
    const x2 = b.x - (b.kind === "client" ? 4 : R), y2 = b.y;
    const mx = (x1 + x2) / 2;
    return `M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2}`;
  }

  function nodeTitle(n) {
    const lines = [n.label];
    if (n.model) lines.push(n.model);
    if (n.ip) lines.push(n.ip);
    if (n.mac && n.kind !== "client") lines.push(n.mac);
    if (n.kind === "client") {
      lines.push(n.mac);
      if (n.network) lines.push(n.network + (n.vlan ? ` · VLAN ${n.vlan}` : ""));
      if (n.ssid) lines.push(`${n.ssid} · ${n.rssi} dBm`);
      lines.push(n.reserved ? "IP reservado" : "sem reserva DHCP");
    }
    if (n.sub) lines.push(n.sub);
    if (n.hidden) lines.push(`${n.hidden} recolhidos (clica para abrir)`);
    return lines;
  }

  function drawNode(n, g) {
    g.innerHTML = "";
    const off = n.online === false;
    if (n.kind === "client") {
      const icon = n.link === "wifi" ? ICONS.wifi : ICONS.wired;
      const label = clip(String(n.label || ""), 26);
      const dbm = n.link === "wifi" && n.rssi != null ? `${n.rssi}` : "";
      const dbmW = dbm ? textWidth(dbm, "10.5px system-ui") + 8 : 0;
      const w = Math.max(70, textWidth(label) + 44 + dbmW);
      const col = n.link === "wifi" ? sigColor(n.rssi) : "";
      el("rect", { x: 0, y: -PILL_H / 2, width: w, height: PILL_H, rx: PILL_H / 2, class: "pill" }, g).style.stroke = col;
      el("path", { d: icon, transform: `translate(16,0) scale(.75)`, class: "icon" }, g).style.stroke = col;
      el("text", { x: 30, y: 4, class: "pill-text" }, g).textContent = label;
      if (dbm) el("text", { x: w - 14, y: 4, class: "pill-dbm", "text-anchor": "end" }, g).textContent = dbm;
      if (!n.reserved) el("circle", { cx: w - 9, cy: -PILL_H / 2 + 6, r: 3, class: "noreserve" }, g);
      n.width = w;
    } else {
      el("circle", { r: R, class: `infra ${n.kind}${off ? " off" : ""}` }, g);
      el("path", { d: ICONS[n.kind] || ICONS.device, class: "icon" }, g);
      el("text", { y: R + 15, class: "label", "text-anchor": "middle" }, g).textContent = clip(String(n.label), 24);
      if (n.sub) el("text", { y: R + 28, class: "sub", "text-anchor": "middle" }, g).textContent = clip(n.sub, 34);
      if (n.hidden) {
        el("circle", { cx: R - 2, cy: -R + 2, r: 9, class: "badge" }, g);
        el("text", { x: R - 2, y: -R + 6, class: "badge-text", "text-anchor": "middle" }, g).textContent = n.hidden > 99 ? "99+" : n.hidden;
      }
    }
  }

  function render() {
    if (!svg) return;
    const rootNode = buildTree();
    if (!rootNode) return;
    readColors();
    // esquecer ramos recolhidos que já não existem
    const ids = new Set(data.map((n) => n.id));
    for (const id of collapsed) if (!ids.has(id)) collapsed.delete(id);
    const nodes = layout(rootNode);
    const byId = new Map(nodes.map((n) => [n.id, n]));
    const q = highlight.toLowerCase();

    // ---- arestas
    const seenE = new Set();
    for (const n of nodes) {
      for (const c of n.shown) {
        const id = `${n.id}>${c.id}`;
        seenE.add(id);
        let g = gEdges.querySelector(`[data-id="${CSS.escape(id)}"]`);
        const isNew = !g;
        if (isNew) {
          g = el("g", { "data-id": id }, gEdges);
          el("path", { class: "edge" }, g);
          el("text", { class: "edge-label" }, g);
        }
        const p = g.firstChild;
        const kind = c.link === "wifi" ? "wifi" : c.link === "mesh" ? "mesh" : c.link === "unknown" ? "unknown" : c.kind === "client" ? "wired" : "uplink";
        p.setAttribute("class", `edge ${kind}`);
        p.style.stroke = c.link === "wifi" || c.link === "mesh" ? sigColor(c.rssi) : "";
        // animar a partir da posição anterior do pai/filho
        const from = positions.get(id);
        const d = edgePath(n, c);
        if (from && from !== d && !firstDraw) animateAttr(p, "d", from, d);
        else p.setAttribute("d", d);
        positions.set(id, d);
        const t = g.lastChild;
        t.textContent = c.kind === "client" ? "" : c.edge_label || "";
        t.setAttribute("x", c.x - (c.kind === "client" ? 8 : R + 4));
        t.setAttribute("y", c.y - 5);
        t.setAttribute("text-anchor", "end");
        g.classList.toggle("dim", !!q && !matches(c, q));
      }
    }
    gEdges.querySelectorAll(":scope > g[data-id]").forEach((g) => { const id = g.dataset.id; if (!seenE.has(id)) fadeOut(g, () => positions.delete(id)); });

    // ---- nós
    const seenN = new Set();
    for (const n of nodes) {
      seenN.add(n.id);
      let g = gNodes.querySelector(`[data-id="${CSS.escape(n.id)}"]`);
      const isNew = !g;
      if (isNew) {
        g = el("g", { "data-id": n.id, class: "node" }, gNodes);
        g.addEventListener("click", (ev) => { ev.stopPropagation(); if (g.dataset.id) clickNode(g.dataset.id); });
        g.addEventListener("pointerenter", (ev) => { if (g.dataset.id) showTip(g.dataset.id, ev); });
        g.addEventListener("pointermove", (ev) => moveTip(ev));
        g.addEventListener("pointerleave", () => (tip.hidden = true));
      }
      drawNode(n, g);
      g.classList.toggle("dim", !!q && !matches(n, q));
      g.classList.toggle("hit", !!q && matches(n, q));
      g.classList.toggle("collapsible", n.children.length > 0);
      const to = `translate(${n.x},${n.y})`;
      const prev = positions.get("n:" + n.id);
      if (isNew && !firstDraw) {
        g.setAttribute("transform", to);
        g.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 500 });
      } else if (prev && prev !== to && !firstDraw) {
        animateAttr(g, "transform", prev, to);
      } else {
        g.setAttribute("transform", to);
      }
      positions.set("n:" + n.id, to);
    }
    gNodes.querySelectorAll(":scope > g[data-id]").forEach((g) => { const id = g.dataset.id; if (!seenN.has(id)) fadeOut(g, () => positions.delete("n:" + id)); });

    current = byId;
    if (firstDraw && !svg.getBoundingClientRect().width) return; // escondido: ajustar quando ficar visível
    if (firstDraw) {
      firstDraw = false;
      if (view) applyView(); else { view = { x: 0, y: 0, k: 1 }; requestAnimationFrame(() => fit(true)); }
    }
  }
  let current = new Map();
  let searchTimer = null;

  // anima um atributo SVG interpolando os números das duas strings
  function animateAttr(node, attr, from, to, ms = 600) {
    const a = from.match(/-?\d+(\.\d+)?/g)?.map(Number) || [];
    const b = to.match(/-?\d+(\.\d+)?/g)?.map(Number) || [];
    if (a.length !== b.length) { node.setAttribute(attr, to); return; }
    const t0 = performance.now();
    node._anim = t0;
    const step = (t) => {
      if (node._anim !== t0) return; // houve outra animação entretanto
      const p = Math.min(1, (t - t0) / ms);
      const e = p < 0.5 ? 2 * p * p : 1 - Math.pow(-2 * p + 2, 2) / 2;
      let i = 0;
      node.setAttribute(attr, to.replace(/-?\d+(\.\d+)?/g, () => { const v = a[i] + (b[i] - a[i]) * e; i++; return v.toFixed(1); }));
      if (p < 1) requestAnimationFrame(step); else node.setAttribute(attr, to);
    };
    requestAnimationFrame(step);
  }
  // o elemento deixa de ter data-id: um render seguinte já não o encontra nem o reutiliza
  function fadeOut(g, done) {
    g.dataset.dying = g.dataset.id;
    delete g.dataset.id;
    done && done();
    const a = g.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 400 });
    a.onfinish = () => g.remove();
  }

  function matches(n, q) {
    return [n.label, n.ip, n.mac, n.ssid, n.network, n.model].join(" ").toLowerCase().includes(q);
  }

  function clickNode(id) {
    const n = current.get(id);
    if (!n) return;
    if (n.children.length) {
      if (collapsed.has(id)) collapsed.delete(id); else collapsed.add(id);
      store.set("rede.map.collapsed", [...collapsed]);
      render();
    }
    onSelect(n);
  }

  function showTip(id, ev) {
    const n = current.get(id);
    if (!n) return;
    tip.innerHTML = nodeTitle(n).map((l, i) => (i ? `<div>${escHtml(l)}</div>` : `<b>${escHtml(l)}</b>`)).join("");
    tip.hidden = false;
    moveTip(ev);
  }
  function moveTip(ev) {
    const r = svg.getBoundingClientRect();
    tip.style.left = ev.clientX - r.left + 14 + "px";
    tip.style.top = ev.clientY - r.top + 14 + "px";
  }
  const escHtml = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  return {
    init,
    update(nodes) { data = nodes; render(); },
    fit,
    search(q) {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => { highlight = q || ""; render(); }, 150);
    },
    collapseClients() {
      data.filter((n) => data.some((c) => c.parent === n.id && c.kind === "client")).forEach((n) => collapsed.add(n.id));
      store.set("rede.map.collapsed", [...collapsed]);
      render();
    },
    expandAll() { collapsed.clear(); store.set("rede.map.collapsed", []); render(); },
  };
})();
