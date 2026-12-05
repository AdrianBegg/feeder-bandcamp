"use strict";

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const text = await response.text();
  let body = null;
  try { body = text ? JSON.parse(text) : null; } catch { body = text; }
  if (!response.ok) {
    const detail = body && body.detail ? JSON.stringify(body.detail) : text;
    throw new Error(`${response.status}: ${detail}`);
  }
  return body;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function pretty(value) {
  return JSON.stringify(value, null, 2);
}

function setResult(selector, value, isError = false) {
  const element = $(selector);
  element.textContent = typeof value === "string" ? value : pretty(value);
  element.style.color = isError ? "var(--danger)" : "";
}

function stat(label, value) {
  return `<div class="stat"><div class="label">${escapeHtml(label)}</div><div class="value">${escapeHtml(value)}</div></div>`;
}

function kv(rows) {
  return rows
    .map(([key, value]) => `<span class="k">${escapeHtml(key)}</span><span class="v">${escapeHtml(value)}</span>`)
    .join("");
}

function eventArtist(event) {
  const payload = event.payload || {};
  if (event.event_type.startsWith("artist_")) {
    return { id: event.entity_id, name: payload.name || "" };
  }
  if (payload.track?.artist_id) {
    return { id: payload.track.artist_id, name: payload.track.artist || "" };
  }
  if (payload.artist_id) {
    return { id: payload.artist_id, name: payload.artist || "" };
  }
  return null;
}

function eventCard(event) {
  const payload = event.payload || {};
  const reason = payload.recommendation_reason || {};
  const reasonType = reason.type || "";
  const artist = eventArtist(event);
  const blockButton = artist
    ? `<div class="event-actions">
         <button class="danger small" data-block-artist="${escapeHtml(artist.id)}"
           data-artist-name="${escapeHtml(artist.name)}">Block artist</button>
       </div>`
    : "";
  let title = payload.title || payload.name || payload.track?.title || event.entity_id;
  if (event.feed_name === "mixtape.track_suggested" && payload.track) {
    title = `${payload.track.title} — ${payload.track.artist || "unknown"}`;
  }
  if (event.feed_name === "performance.announced") {
    title = `${payload.title} — ${payload.city || ""} ${payload.country || ""}`.trim();
  }
  const ticket = payload.ticket_url
    ? `<div class="event-ticket">
         ${payload.price ? `<span class="price">${escapeHtml(payload.price)}</span>` : ""}
         <a href="${escapeHtml(payload.ticket_url)}" target="_blank" rel="noopener noreferrer">
           ${escapeHtml(payload.ticket_vendor || "Tickets")}
         </a>
       </div>`
    : "";
  return `<article class="event ${escapeHtml(reasonType)}">
    <div class="head">
      <span class="title">${escapeHtml(title)}</span>
      <span class="meta">#${event.seq_id} · ${escapeHtml(event.event_type)}${payload.source ? ` · source: ${escapeHtml(payload.source)}` : ""} · ${escapeHtml(event.timestamp)}</span>
    </div>
    ${ticket}
    ${blockButton}
    <pre>${escapeHtml(pretty(payload))}</pre>
  </article>`;
}

async function loadHealth() {
  try {
    await api("/healthz");
    $("#health").textContent = "online";
    $("#health").classList.add("ok");
  } catch (error) {
    $("#health").textContent = "offline";
    $("#health").classList.remove("ok");
  }
}

async function loadDashboard() {
  try {
    const status = await api("/api/v1/status");
    const entityTotal = Object.values(status.entities || {}).reduce((a, b) => a + b, 0);
    const eventTotal = Object.values(status.events || {}).reduce((a, b) => a + b, 0);
    const missingToken = !status.fake_upstream && status.identity_token_configured === false;
    const warning = missingToken
      ? `<article class="card warn span-all">
           <h2>Bandcamp identity token missing</h2>
           <p class="muted">Collection, wishlist, fan-feed, and library syncs need the
             <code>identity</code> cookie from a logged-in Bandcamp session.
             Add it in Config, or enable the offline demo dataset.</p>
           <div class="toolbar"><button data-tab="config" class="primary">Open Config</button></div>
         </article>`
      : "";
    $("#stat-cards").innerHTML = warning + [
      stat("Seed artists", status.seed_artists ?? 0),
      stat("Entities", entityTotal),
      stat("Library items", Object.values(status.library || {}).reduce((a, b) => a + b, 0)),
      stat("Feed events", eventTotal),
    ].join("");
    $("#feed-counts").innerHTML = kv(
      Object.entries(status.events || {}).sort(([a], [b]) => a.localeCompare(b))
    ) || `<span class="k">No events yet</span><span class="v">—</span>`;
    const scheduler = status.scheduler || {};
    const rows = Object.entries(scheduler).map(([name, job]) => [
      `${name}${job.running ? " (running)" : ""}`,
      `${job.runs} runs · ${job.interval}s${job.last_error ? " · error" : ""}`,
    ]);
    const sync = status.sync;
    if (sync) {
      const details = [sync.phase];
      if (sync.artists_total != null) {
        details.push(`artists ${sync.artists_done ?? 0}/${sync.artists_total}`);
      }
      if (sync.releases_total != null) {
        details.push(`releases ${sync.releases_done ?? 0}/${sync.releases_total}`);
      } else if (sync.releases_checked != null) {
        details.push(`releases ${sync.releases_checked}`);
      }
      if (sync.error) details.push(sync.error);
      rows.unshift([`sync ${sync.job}`, details.join(" · ")]);
    }
    $("#scheduler").innerHTML = kv(rows) || `<span class="k">Scheduler disabled</span><span class="v">—</span>`;
    const recent = await api("/api/v1/events?limit=10");
    $("#recent-events").innerHTML = (recent.events || []).reverse().map(eventCard).join("") ||
      `<p class="muted">No events yet. Run a sync from the Sync tab.</p>`;
  } catch (error) {
    $("#stat-cards").innerHTML = `<article class="card"><p class="muted">${escapeHtml(error.message)}</p></article>`;
  }
}

async function loadFeed() {
  const name = $("#feed-name").value;
  const after = Number($("#after-seq").value || 0);
  const limit = Number($("#feed-limit").value || 25);
  try {
    const data = await api(`/api/v1/feeds/${encodeURIComponent(name)}?after_seq=${after}&limit=${limit}`);
    $("#feed-events").innerHTML = (data.events || []).map(eventCard).join("") ||
      `<p class="muted">No events for this feed.</p>`;
    $("#after-seq").value = data.next_after_seq ?? after;
  } catch (error) {
    $("#feed-events").innerHTML = `<p class="muted">${escapeHtml(error.message)}</p>`;
  }
}

async function loadConfig() {
  try {
    const config = await api("/api/v1/config");
    $("#config-json").value = pretty(config);
  } catch (error) {
    setResult("#config-result", error.message, true);
  }
}

async function saveConfig() {
  const button = $("#save-config");
  button.disabled = true;
  try {
    const value = JSON.parse($("#config-json").value);
    const saved = await api("/api/v1/config", { method: "PUT", body: JSON.stringify(value) });
    $("#config-json").value = pretty(saved);
    setResult("#config-result", "Saved.");
  } catch (error) {
    setResult("#config-result", error.message, true);
  } finally {
    button.disabled = false;
  }
}

async function loadBlocklists() {
  try {
    const data = await api("/api/v1/blocklist");
    $("#artist-blocklist").innerHTML = (data.artists || []).map((row) => {
      const label = row.name ? `${row.entity_id} (${row.name})` : row.entity_id;
      return `<div class="row"><span>${escapeHtml(label)}</span>
       <button data-unblock-artist="${escapeHtml(row.entity_id)}">Unblock</button></div>`;
    }).join("") || `<p class="muted">No blocked artists.</p>`;
    $("#fan-blocklist").innerHTML = (data.fans || []).map((row) =>
      `<div class="row"><span>${escapeHtml(row.fan_id)}${row.reason ? ` · ${escapeHtml(row.reason)}` : ""}</span>
       <button data-unblock-fan="${escapeHtml(row.fan_id)}">Unblock</button></div>`
    ).join("") || `<p class="muted">No blocked fans.</p>`;
  } catch (error) {
    $("#artist-blocklist").innerHTML = `<p class="muted">${escapeHtml(error.message)}</p>`;
  }
}

async function runSync(job) {
  const buttons = $$("[data-job]");
  buttons.forEach((button) => { button.disabled = true; });
  setResult("#sync-result", `Running ${job}…`);
  try {
    const result = await api(`/api/v1/sync/${job}`, { method: "POST" });
    setResult("#sync-result", result);
    await loadDashboard();
  } catch (error) {
    setResult("#sync-result", error.message, true);
  } finally {
    buttons.forEach((button) => { button.disabled = false; });
  }
}

let logCursor = 0;
let logLines = [];
let logPollTimer = null;

function renderLogs(reset = false) {
  const view = $("#log-view");
  const atBottom = view.scrollTop + view.clientHeight >= view.scrollHeight - 30;
  view.textContent = logLines.length ? logLines.join("\n") : "(no log lines)";
  if (reset || atBottom) view.scrollTop = view.scrollHeight;
}

async function loadLogs({ reset = false } = {}) {
  if (reset) {
    logCursor = 0;
    logLines = [];
  }
  try {
    const query = reset || logCursor === 0 ? "tail=500" : `after=${logCursor}&tail=500`;
    const data = await api(`/api/v1/logs?${query}`);
    $("#log-path").textContent = data.path || "unavailable";
    if (data.reset) {
      logLines = data.lines || [];
    } else {
      logLines = logLines.concat(data.lines || []);
      if (logLines.length > 5000) logLines = logLines.slice(-5000);
    }
    logCursor = data.cursor || 0;
    renderLogs(data.reset);
    setResult(
      "#log-result",
      data.exists === false
        ? "Log file does not exist yet. Start Bandcamp Feeder with `python -m feeder`, or check the configured data directory."
        : ""
    );
  } catch (error) {
    setResult("#log-result", error.message, true);
  }
}

function startLogPolling() {
  if (logPollTimer !== null) return;
  logPollTimer = setInterval(() => {
    if ($("#logs").classList.contains("active") && $("#log-auto").checked) {
      loadLogs();
    }
  }, 2000);
}

async function waitForHealth(attempts = 40) {
  for (let index = 0; index < attempts; index += 1) {
    try {
      await api("/healthz");
      return true;
    } catch {
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
  }
  return false;
}

async function loadControl() {
  try {
    const status = await api("/api/v1/status");
    const scheduler = status.scheduler
      ? `${Object.keys(status.scheduler).length} jobs`
      : "disabled";
    const sync = status.sync;
    $("#control-status").innerHTML = kv([
      ["Upstream", status.fake_upstream ? "offline demo dataset" : "Bandcamp + Songkick"],
      ["Scheduler", scheduler],
      ["Sync", sync ? `${sync.job}: ${sync.phase}` : "idle"],
      ["Seed artists", status.seed_artists ?? 0],
      ["Last event", status.last_event_at || "—"],
    ]);
  } catch (error) {
    $("#control-status").innerHTML = `<span class="k">Status unavailable</span><span class="v">${escapeHtml(error.message)}</span>`;
  }
}

async function restartScheduler() {
  const button = $("#restart-scheduler");
  button.disabled = true;
  setResult("#scheduler-result", "Restarting scheduler…");
  try {
    const result = await api("/api/v1/control/scheduler/restart", { method: "POST" });
    setResult("#scheduler-result", result.message || "Scheduler restarted.");
    await loadDashboard();
    await loadControl();
  } catch (error) {
    setResult("#scheduler-result", error.message, true);
  } finally {
    button.disabled = false;
  }
}

async function restartApp() {
  if (!window.confirm("Restart Bandcamp Feeder now? The page will reconnect when it is back.")) return;
  const button = $("#restart-app");
  button.disabled = true;
  setResult("#restart-result", "Restart requested. Waiting for Bandcamp Feeder…");
  let requestError = null;
  try {
    await api("/api/v1/control/restart", { method: "POST" });
  } catch (error) {
    requestError = error;
  }
  const back = await waitForHealth();
  if (back) {
    setResult(
      "#restart-result",
      requestError
        ? "Bandcamp Feeder is back online (the restart interrupted the response)."
        : "Bandcamp Feeder is back online."
    );
    await loadLogs({ reset: true });
    await loadDashboard();
    await loadControl();
  } else {
    setResult(
      "#restart-result",
      "Restart requested, but Bandcamp Feeder did not return within 20 seconds. Check the container or service logs.",
      true
    );
  }
  button.disabled = false;
}

function activateTab(name) {
  $$(".tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.tab === name));
  $$(".panel").forEach((panel) => panel.classList.toggle("active", panel.id === name));
  if (name === "dashboard") loadDashboard();
  if (name === "config") loadConfig();
  if (name === "blocklists") loadBlocklists();
  if (name === "logs") loadLogs({ reset: true });
  if (name === "control") loadControl();
}

document.addEventListener("click", async (event) => {
  const target = event.target;
  if (!(target instanceof HTMLElement)) return;
  if (target.dataset.tab) activateTab(target.dataset.tab);
  if (target.dataset.job) runSync(target.dataset.job);
  if (target.dataset.blockArtist) {
    const artistId = target.dataset.blockArtist;
    const artistName = target.dataset.artistName || artistId;
    if (!window.confirm(`Block ${artistName}?`)) return;
    target.disabled = true;
    try {
      await api(`/api/v1/blocklist/artists/${encodeURIComponent(artistId)}`, {
        method: "POST",
        body: JSON.stringify({ reason: "blocked from feed" }),
      });
      target.textContent = "Blocked";
      await loadBlocklists();
      await loadDashboard();
    } catch (error) {
      target.disabled = false;
      window.alert(error.message);
    }
    return;
  }
  if (target.dataset.unblockArtist) {
    await api(`/api/v1/blocklist/artists/${encodeURIComponent(target.dataset.unblockArtist)}`, { method: "DELETE" });
    await loadBlocklists();
  }
  if (target.dataset.unblockFan) {
    await api(`/api/v1/blocklist/fans/${encodeURIComponent(target.dataset.unblockFan)}`, { method: "DELETE" });
    await loadBlocklists();
  }
});

$("#load-feed").addEventListener("click", loadFeed);
$("#save-config").addEventListener("click", saveConfig);
$("#block-artist").addEventListener("click", async () => {
  const value = $("#artist-id").value.trim();
  if (!value) return;
  await api(`/api/v1/blocklist/artists/${encodeURIComponent(value)}`, { method: "POST", body: "{}" });
  $("#artist-id").value = "";
  await loadBlocklists();
});
$("#block-fan").addEventListener("click", async () => {
  const value = $("#fan-id").value.trim();
  if (!value) return;
  await api(`/api/v1/blocklist/fans/${encodeURIComponent(value)}`, { method: "POST", body: "{}" });
  $("#fan-id").value = "";
  await loadBlocklists();
});
$("#log-refresh").addEventListener("click", () => loadLogs({ reset: true }));
$("#log-clear").addEventListener("click", () => {
  logLines = [];
  renderLogs();
});
$("#restart-scheduler").addEventListener("click", restartScheduler);
$("#restart-app").addEventListener("click", restartApp);

loadHealth();
loadDashboard();
startLogPolling();
setInterval(() => {
  loadHealth();
  if ($("#dashboard").classList.contains("active")) loadDashboard();
}, 15000);
