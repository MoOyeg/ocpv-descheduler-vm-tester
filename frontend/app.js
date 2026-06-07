/* OCP-V Descheduler VM Tester — GUI logic (vanilla, no external deps). */

const $ = (id) => document.getElementById(id);
const api = (p, opts) => fetch(p, opts).then((r) => {
  if (!r.ok) return r.text().then((t) => {
    // FastAPI errors are {"detail": "..."} — show just the message.
    let msg = t || r.status;
    try { msg = JSON.parse(t).detail || msg; } catch (_) {}
    return Promise.reject(new Error(msg));
  });
  return r.headers.get("content-type")?.includes("json") ? r.json() : r.text();
});

let CONFIG = {};
let LAST = null;  // last /summary payload, for re-render on sort change
let LINKS = {};
let debounceTimers = {};

function pct(x) { return Math.round((x || 0) * 100); }
function utilClass(u) { return u >= 0.85 ? "bad" : u >= 0.65 ? "warn" : "ok"; }
function barColor(u) {
  return u >= 0.85 ? "var(--bad)" : u >= 0.65 ? "var(--warn)" : "var(--ok)";
}

/* --- node utilization ---------------------------------------------------- */
/* A utilization bar — coloured by load (green/amber/red). */
function utilBar(util, label) {
  return `<div class="bar"><span style="width:${pct(util)}%;background:${barColor(util)}"></span></div>
          <span class="barlabel">${label}</span>`;
}
/* A request bar — what the scheduler reserved. Fixed accent colour so it reads
   as a different metric from the (load-coloured) utilization bar beside it. */
function reqBar(util, label) {
  return `<div class="bar"><span style="width:${pct(util)}%;background:var(--accent)"></span></div>
          <span class="barlabel">${label}</span>`;
}

function renderNodes(nodes, err) {
  const el = $("nodes");
  if (err) { el.innerHTML = `<span class="pill bad">prometheus error</span> <span class="muted">${err}</span>`; return; }
  if (!nodes || !nodes.length) { el.textContent = "No node metrics."; return; }
  let html = '<table><thead><tr>'
    + '<th>Node</th>'
    + '<th>CPU used</th><th>CPU requested</th><th>CPU headroom</th>'
    + '<th>Mem used</th><th>Mem requested</th>'
    + '<th>PSI(cpu)</th><th></th>'
    + '</tr></thead><tbody>';
  for (const n of nodes) {
    html += `<tr>
      <td class="mono">${n.node}</td>
      <td style="min-width:150px">${utilBar(n.cpuUtil, `${pct(n.cpuUtil)}% of ${n.cpuCores} cores`)}</td>
      <td style="min-width:150px">${reqBar(n.cpuReqUtil, `${pct(n.cpuReqUtil)}% · ${n.cpuReqCores}/${n.cpuAllocCores} cores`)}</td>
      <td class="mono">${n.cpuHeadroomCores} cores</td>
      <td style="min-width:150px">${utilBar(n.memUtil, `${pct(n.memUtil)}% · ${n.memAvailGB}/${n.memTotalGB} GB free`)}</td>
      <td style="min-width:150px">${reqBar(n.memReqUtil, `${pct(n.memReqUtil)}% · ${n.memReqGB}/${n.memAllocGB} GB`)}</td>
      <td class="mono">${n.cpuPSI}</td>
      <td><a href="${(LINKS.nodes||'')}/${n.node}" target="_blank" rel="noopener">view ↗</a></td>
    </tr>`;
  }
  el.innerHTML = html + "</tbody></table>";
}

/* --- stress sliders ------------------------------------------------------ */
function pushStress(host, cpu, mem) {
  const key = host || "__all__";
  clearTimeout(debounceTimers[key]);
  debounceTimers[key] = setTimeout(() => {
    api("/api/v1/stress", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ host: host || null, cpu, memMB: mem }),
    }).catch((e) => console.error(e));
  }, 250);
}

function renderVmSliders(vms, stress) {
  const el = $("vmSliders");
  if (!vms.length) { el.innerHTML = '<p class="muted">No VMs yet — create one →</p>'; return; }
  const ov = stress.overrides || {};
  const reports = stress.reports || {};
  el.innerHTML = "<hr style='border-color:var(--border)'>";
  for (const vm of vms) {
    const o = ov[vm.name] || stress.default || { cpu: 0, memMB: 0 };
    const rep = reports[vm.name];
    const alive = rep && rep.alive;
    const row = document.createElement("div");
    row.innerHTML = `
      <div class="slider-row">
        <span style="width:90px" class="mono" title="${vm.name}">${vm.name.slice(0,12)}</span>
        <span class="dot" style="background:${alive ? 'var(--ok)' : 'var(--muted)'}" title="${alive ? 'agent alive' : 'no agent heartbeat'}"></span>
        <input type="range" min="0" max="100" value="${o.cpu}" data-vm="${vm.name}" />
        <span class="mono" style="width:40px">${Math.round(o.cpu)}%</span>
      </div>`;
    const range = row.querySelector("input");
    range.addEventListener("input", (e) => {
      row.querySelector(".mono:last-of-type").textContent = e.target.value + "%";
      pushStress(vm.name, parseFloat(e.target.value), o.memMB || 0);
    });
    el.appendChild(row);
  }
}

/* --- VM table + lifecycle ------------------------------------------------ */
let NODES = [];  // node names, for the migrate dropdown

let SORT_BY = "name";   // active column: name | phase | node | agent
let SORT_DIR = 1;       // 1 = ascending, -1 = descending

function sortVms(vms, reports) {
  const list = vms.slice();
  const cpu = (v) => (reports[v.name] ? reports[v.name].cpu : -1);
  const keys = {
    name: (v) => v.name,
    phase: (v) => v.phase || "",
    node: (v) => v.node || "~",      // unscheduled sink to the end
    agent: (v) => cpu(v),
  };
  const key = keys[SORT_BY] || keys.name;
  list.sort((a, b) => {
    const ka = key(a), kb = key(b);
    let c = typeof ka === "number" ? ka - kb : String(ka).localeCompare(String(kb));
    if (c === 0) c = a.name.localeCompare(b.name);  // stable tiebreak
    return c * SORT_DIR;
  });
  return list;
}

function renderSortIndicators() {
  document.querySelectorAll("table.sortable th[data-sort]").forEach((th) => {
    const active = th.dataset.sort === SORT_BY;
    th.classList.toggle("active", active);
    const base = th.textContent.replace(/[ ▲▼]+$/, "");
    th.innerHTML = base + (active ? `<span class="arrow"> ${SORT_DIR > 0 ? "▲" : "▼"}</span>` : "");
  });
}

function setSort(col) {
  if (SORT_BY === col) SORT_DIR = -SORT_DIR;        // same header -> flip direction
  else { SORT_BY = col; SORT_DIR = 1; }
  renderSortIndicators();
  if (LAST) renderVmTable(LAST.vms, LAST.stress);
}

function renderVmTable(vms, stress) {
  const reports = (stress && stress.reports) || {};
  const tb = $("vmTable");
  if (!vms.length) { tb.innerHTML = '<tr><td colspan="7" class="muted">none</td></tr>'; return; }
  tb.innerHTML = sortVms(vms, reports).map((vm) => {
    const rep = reports[vm.name];
    const agent = rep ? `<span class="dot" style="background:${rep.alive?'var(--ok)':'var(--muted)'}"></span>${Math.round(rep.cpu)}% / ${rep.memMB}MB` : '<span class="muted">—</span>';
    const phase = vm.migrating
      ? '<span class="pill warn">Migrating</span>'
      : `<span class="pill ${vm.ready?'ok':''}">${vm.phase}</span>`;
    // Offer every node except the one the VM is already on as a migration target.
    const opts = ['<option value="">auto</option>']
      .concat(NODES.filter((n) => n !== vm.node).map((n) => `<option value="${n}">${n}</option>`))
      .join("");
    const canMigrate = vm.ready && !vm.migrating;
    return `<tr>
      <td><a href="${vm.consoleVM}" target="_blank" rel="noopener" class="mono">${vm.name}</a></td>
      <td>${phase}</td>
      <td class="mono">${vm.node || '—'}</td>
      <td class="mono">${agent}</td>
      <td><select class="mig-node" data-vm="${vm.name}" ${canMigrate?'':'disabled'}>${opts}</select>
          <button class="ghost" data-mig="${vm.name}" ${canMigrate?'':'disabled'} title="Live-migrate">⇄</button></td>
      <td style="text-align:center"><input type="checkbox" data-noevict="${vm.name}" ${vm.evictionProtected?'checked':''} title="Stop the descheduler from evicting/migrating this VM" /></td>
      <td><button class="ghost danger" data-del="${vm.name}">✕</button></td>
    </tr>`;
  }).join("");
  tb.querySelectorAll("[data-del]").forEach((b) =>
    b.addEventListener("click", () => deleteVm(b.dataset.del)));
  tb.querySelectorAll("[data-noevict]").forEach((c) =>
    c.addEventListener("change", () => setNoEvict(c.dataset.noevict, c.checked)));
  tb.querySelectorAll("[data-mig]").forEach((b) =>
    b.addEventListener("click", () => {
      const sel = tb.querySelector(`select.mig-node[data-vm="${b.dataset.mig}"]`);
      migrateVm(b.dataset.mig, sel ? sel.value : "");
    }));
}

async function setNoEvict(name, protect) {
  try {
    await api(`/api/v1/vms/${name}/eviction`, {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ protect }),
    });
    $("createMsg").textContent = `${name}: prefer-no-eviction ${protect ? "on" : "off"} ✓`;
  } catch (e) { $("createMsg").textContent = "error: " + e.message; }
  refresh();
}

async function migrateVm(name, node) {
  try {
    await api(`/api/v1/vms/${name}/migrate`, {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ node }),
    });
    $("createMsg").textContent = `migrating ${name}${node ? " → " + node : ""} ✓`;
  } catch (e) { $("createMsg").textContent = "error: " + e.message; }
  refresh();
}

async function deleteVm(name) {
  await api(`/api/v1/vms/${name}`, { method: "DELETE" }).catch((e) => alert(e.message));
  refresh();
}

/* How many VMs named <base>-<n> currently exist (works for single VMs + pools). */
function currentCount(name) {
  if (!LAST || !name) return 0;
  const re = new RegExp("^" + name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "-\\d+$");
  return (LAST.vms || []).filter((v) => re.test(v.name)).length;
}

function updateCountHint() {
  const n = currentCount($("vmName").value);
  $("countHint").textContent = n ? `(${n} exist — change count to scale)` : "";
  const box = $("vmReplicas");
  if (n && document.activeElement !== box) box.value = n;  // reflect live count
}
$("vmName").addEventListener("input", updateCountHint);

$("createBtn").addEventListener("click", async () => {
  const body = {
    kind: $("kind").value,
    name: $("vmName").value,
    replicas: parseInt($("vmReplicas").value, 10),
    cpuCores: parseInt($("vmCpu").value, 10),
    memory: $("vmMem").value,
    image: $("vmImage").value,
    cpuOvercommit: parseFloat($("vmCpuOC").value) || 1,
    memOvercommit: parseFloat($("vmMemOC").value) || 1,
    guestUser: $("vmUser").value,
    guestPassword: $("vmPass").value,
  };
  $("createMsg").textContent = "applying…";
  try {
    const r = await api("/api/v1/vms", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
    if (r.scaled !== undefined) $("createMsg").textContent = `scaled ${r.scaled} → ${r.replicas} ✓`;
    else if (r.created !== undefined) $("createMsg").textContent = `+${r.created.length} / -${(r.removed||[]).length} VM(s) ✓`;
    else $("createMsg").textContent = "created ✓";
  } catch (e) { $("createMsg").textContent = "error: " + e.message; }
  refresh();
});

$("deleteAllBtn").addEventListener("click", async () => {
  if (!confirm("Delete ALL VMs and VM pools created by this tester?")) return;
  $("createMsg").textContent = "deleting all…";
  try {
    const r = await api("/api/v1/vms", { method: "DELETE" });
    $("createMsg").textContent = `deleted ${r.pools.length} pool(s), ${r.vms.length} VM(s) ✓`;
  } catch (e) { $("createMsg").textContent = "error: " + e.message; }
  refresh();
});

/* --- migrations ---------------------------------------------------------- */
function renderMigrations(migs) {
  const tb = $("migTable");
  if (!migs.length) { tb.innerHTML = '<tr><td colspan="7" class="muted">No migrations yet.</td></tr>'; return; }
  tb.innerHTML = migs.map((m) => {
    const done = m.phase === "Succeeded", failed = m.phase === "Failed";
    const cls = done ? "ok" : failed ? "bad" : "warn";
    const trig = m.trigger.includes("descheduler") || m.trigger.includes("evacuation")
      ? `<span class="pill ok">${m.trigger}</span>` : `<span class="pill">${m.trigger}</span>`;
    return `<tr>
      <td><a href="${m.consoleMigration}" target="_blank" rel="noopener" class="mono">${m.name}</a></td>
      <td class="mono">${m.vmi}</td>
      <td><span class="pill ${cls}">${m.phase}</span></td>
      <td>${trig}</td>
      <td class="mono">${(m.sourceNode||'?')} → ${(m.targetNode||'?')}</td>
      <td class="mono muted">${m.created||''}</td>
      <td><a href="${m.consoleVMI||'#'}" target="_blank" rel="noopener">vmi ↗</a></td>
    </tr>`;
  }).join("");
}

/* --- header / descheduler status ----------------------------------------- */
function renderHeader(desched) {
  const p = $("deschedPill");
  if (!desched.installed) { p.textContent = "descheduler: not installed"; p.className = "pill bad"; $("modePill").textContent = ""; return; }
  const kvProfile = (desched.profiles || []).some((x) => x.includes("KubeVirt"));
  p.textContent = "descheduler: " + (desched.profiles || []).join(",");
  p.className = "pill " + (kvProfile ? "ok" : "warn");
  $("modePill").textContent = "mode: " + (desched.mode || "?");
  $("modePill").className = "pill " + (desched.mode === "Automatic" ? "ok" : "warn");
}

/* --- logs / events / links ----------------------------------------------- */
/* --- migration limits ---------------------------------------------------- */
async function loadLimits() {
  try {
    const l = await api("/api/v1/limits");
    const set = (id, v) => { const el = $(id); if (document.activeElement !== el && v != null) el.value = v; };
    set("evTotal", l.descheduler.total);
    set("evNode", l.descheduler.node);
    set("lmCluster", l.liveMigration.parallelMigrationsPerCluster);
    set("lmNode", l.liveMigration.parallelOutboundMigrationsPerNode);
    const chk = (id, v) => { const el = $(id); if (document.activeElement !== el && v != null) el.checked = !!v; };
    chk("lmAutoConverge", l.liveMigration.allowAutoConverge);
    chk("lmPostCopy", l.liveMigration.allowPostCopy);
  } catch (e) { /* ignore */ }
}

$("limitsBtn").addEventListener("click", async () => {
  const num = (id) => $(id).value === "" ? undefined : parseInt($(id).value, 10);
  const body = {};
  const et = num("evTotal"), en = num("evNode"), lc = num("lmCluster"), ln = num("lmNode");
  if (et !== undefined) body.evictionTotal = et;
  if (en !== undefined) body.evictionNode = en;
  if (lc !== undefined) body.parallelCluster = lc;
  if (ln !== undefined) body.parallelNode = ln;
  body.allowAutoConverge = $("lmAutoConverge").checked;
  body.allowPostCopy = $("lmPostCopy").checked;
  $("limitsMsg").textContent = "applying…";
  try {
    await api("/api/v1/limits", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
    $("limitsMsg").textContent = "applied ✓";
  } catch (e) { $("limitsMsg").textContent = "error: " + e.message; }
  loadLimits();
});

async function loadLogs(showLoading) {
  const el = $("logs");
  if (showLoading) el.textContent = "loading…";
  try { el.textContent = (await api("/api/v1/descheduler/logs")).logs; }
  catch (e) { el.textContent = "error: " + e.message; }
  // Always jump to the newest log lines.
  el.scrollTop = el.scrollHeight;
}
$("logBtn").addEventListener("click", () => loadLogs(true));

function renderEvents(events) {
  $("eventTable").innerHTML = (events || []).slice(0, 25).map((e) => `
    <tr>
      <td class="mono muted">${(e.time||'').replace('T',' ').slice(5,19)}</td>
      <td class="${/migrat|evict/i.test(e.reason)?'':''}">${e.reason}</td>
      <td class="mono">${e.object}</td>
      <td class="muted">${(e.message||'').slice(0,80)}</td>
    </tr>`).join("") || '<tr><td colspan="4" class="muted">none</td></tr>';
}

function renderLinks(links) {
  LINKS = links;
  $("links").innerHTML = `
    <a href="${links.deschedulerCR}" target="_blank" rel="noopener">KubeDescheduler CR ↗</a>
    <a href="${links.deschedulerPods}" target="_blank" rel="noopener">Descheduler pods ↗</a>
    <a href="${links.vmList}" target="_blank" rel="noopener">VMs ↗</a>
    <a href="${links.migrationList}" target="_blank" rel="noopener">Migrations ↗</a>
    <a href="${links.nodeCpuMetric}" target="_blank" rel="noopener">CPU metric query ↗</a>`;
  $("logConsole").href = links.deschedulerPods;
  if (links.consoleBase) $("consoleLink").href = links.consoleBase;
}

/* --- main poll loop ------------------------------------------------------ */
async function refresh() {
  try {
    const s = await api("/api/v1/summary");
    LAST = s;
    NODES = (s.nodes || []).map((n) => n.node);
    renderNodes(s.nodes, s.nodesError);
    renderVmTable(s.vms, s.stress);
    renderVmSliders(s.vms, s.stress);
    renderMigrations(s.migrations);
    renderHeader(s.descheduler);
    updateCountHint();
  } catch (e) { console.error(e); }
  api("/api/v1/events").then(renderEvents).catch(() => {});
  if ($("logAuto").checked) loadLogs(false);
}

async function boot() {
  CONFIG = await api("/api/v1/config");
  $("nsPill").textContent = "ns: " + CONFIG.namespace;
  $("kvPill").textContent = "kubevirt: " + (CONFIG.kubevirt ? "yes" : "no");
  $("kvPill").className = "pill " + (CONFIG.kubevirt ? "ok" : "bad");
  $("vmUser").value = CONFIG.guestUser || "fedora";
  $("vmPass").value = CONFIG.guestPassword || "";
  renderLinks(await api("/api/v1/links"));
  loadLimits();
  refresh();
  setInterval(() => { if ($("autoRefresh").checked) { refresh(); loadLimits(); } }, 5000);
}

document.querySelectorAll("table.sortable th[data-sort]").forEach((th) =>
  th.addEventListener("click", () => setSort(th.dataset.sort)));
renderSortIndicators();  // show default sort (name ▲) on load

$("allCpu").addEventListener("input", (e) => {
  $("allCpuVal").textContent = e.target.value + "%";
  pushStress(null, parseFloat(e.target.value), parseInt($("allMem").value, 10));
});
$("allMem").addEventListener("input", (e) => {
  $("allMemVal").textContent = e.target.value + " MB";
  pushStress(null, parseFloat($("allCpu").value), parseInt(e.target.value, 10));
});

boot();
