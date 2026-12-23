const STORAGE_KEYS = {
  theme: "pyvis.theme",
  session: "pyvis.session_id",
};

const API_BASE = String(window.PYVIS_API_BASE || "").trim().replace(/\/+$/, "");
const API_URL_OBJ = (() => {
  if (!API_BASE) return null;
  try {
    return new URL(API_BASE, window.location.origin);
  } catch {
    return null;
  }
})();
const IS_CROSS_ORIGIN = Boolean(API_URL_OBJ && API_URL_OBJ.origin !== window.location.origin);
const IS_NGROK_FREE = Boolean(API_URL_OBJ && /\.ngrok-free\.(dev|app)$/i.test(API_URL_OBJ.hostname));

const ACTIVE_STATUSES = new Set(["queued", "resolving", "downloading", "merging"]);
const DONE_STATUSES = new Set(["completed"]);
const ISSUE_STATUSES = new Set(["failed", "cancelled"]);
const TERMINAL_STATUSES = new Set([...DONE_STATUSES, ...ISSUE_STATUSES]);

const STATUS_LABELS = {
  queued: "Queued",
  resolving: "Preparing",
  downloading: "Preparing",
  merging: "Merging",
  completed: "Ready",
  failed: "Failed",
  cancelled: "Cancelled",
};

const YOUTUBE_ID_RE = /^[a-zA-Z0-9_-]{11}$/;
const YOUTUBE_HOSTS = new Set([
  "youtube.com",
  "www.youtube.com",
  "m.youtube.com",
  "music.youtube.com",
]);
const SHORT_HOSTS = new Set(["youtu.be", "www.youtu.be"]);

const state = {
  config: null,
  jobs: new Map(),
  jobOrder: [],
  filter: "all",
  preview: null,
  previewLoading: false,
  previewCache: new Map(),
  submitting: false,
  eventSource: null,
  reconnectTimer: null,
  domRefs: new Map(),
  autoDownloadedIds: new Set(),
  sessionId: null,
};

const el = {
  themeToggle: document.getElementById("themeToggle"),
  envBtn: document.getElementById("envBtn"),
  envDot: document.getElementById("envDot"),
  envLabel: document.getElementById("envLabel"),
  envPanel: document.getElementById("envPanel"),
  envList: document.getElementById("envList"),
  envNote: document.getElementById("envNote"),
  connectionBanner: document.getElementById("connectionBanner"),
  connectionBannerText: document.getElementById("connectionBannerText"),
  envBanner: document.getElementById("envBanner"),
  envBannerText: document.getElementById("envBannerText"),
  composerCard: document.getElementById("composerCard"),
  downloadForm: document.getElementById("downloadForm"),
  urlInput: document.getElementById("urlInput"),
  pasteBtn: document.getElementById("pasteBtn"),
  clearInputBtn: document.getElementById("clearInputBtn"),
  parseStatus: document.getElementById("parseStatus"),
  previewBtn: document.getElementById("previewBtn"),
  previewBtnText: document.getElementById("previewBtnText"),
  downloadBtn: document.getElementById("downloadBtn"),
  downloadBtnText: document.getElementById("downloadBtnText"),
  previewCard: document.getElementById("previewCard"),
  totalCount: document.getElementById("totalCount"),
  liveSpeed: document.getElementById("liveSpeed"),
  countAll: document.getElementById("countAll"),
  countActive: document.getElementById("countActive"),
  countDone: document.getElementById("countDone"),
  countFailed: document.getElementById("countFailed"),
  clearFinishedBtn: document.getElementById("clearFinishedBtn"),
  jobsList: document.getElementById("jobsList"),
  emptyState: document.getElementById("emptyState"),
  emptyTitle: document.getElementById("emptyTitle"),
  emptyText: document.getElementById("emptyText"),
  formatExamples: document.getElementById("formatExamples"),
  toastStack: document.getElementById("toastStack"),
};

/* Helpers */
function svgEl(paths, viewBox = "0 0 24 24", strokeWidth = "1.9") {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", viewBox);
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", strokeWidth);
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  for (const spec of paths) {
    const node = document.createElementNS(ns, spec.tag || "path");
    for (const [k, v] of Object.entries(spec)) {
      if (k !== "tag") node.setAttribute(k, v);
    }
    svg.appendChild(node);
  }
  return svg;
}

const ICONS = {
  film: () =>
    svgEl(
      [
        { tag: "rect", width: "18", height: "14", x: "3", y: "5", rx: "2.5" },
        { d: "m10 9.5 4.5 2.5-4.5 2.5v-5Z" },
      ],
      "0 0 24 24",
      "1.7"
    ),
  close: () => svgEl([{ d: "M18 6 6 18M6 6l12 12" }]),
  retry: () =>
    svgEl([
      { d: "M21 12a9 9 0 1 1-2.64-6.36" },
      { d: "M21 3v6h-6" },
    ]),
  folder: () =>
    svgEl([
      { d: "M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z" },
    ]),
  copy: () =>
    svgEl([
      { tag: "rect", width: "14", height: "14", x: "8", y: "8", rx: "2" },
      { d: "M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2" },
    ]),
  trash: () =>
    svgEl([
      { d: "M3 6h18" },
      { d: "M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6" },
      { d: "M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" },
    ]),
  download: () =>
    svgEl([
      { d: "M12 4v11" },
      { d: "m7.5 10.5 4.5 4.5 4.5-4.5" },
      { d: "M5 19h14" },
    ], "0 0 24 24", "2.1"),
};

function readStorage(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStorage(key, val) {
  try {
    localStorage.setItem(key, val);
  } catch {}
}

function showToast(message, tone = "default") {
  const node = document.createElement("div");
  node.className = `toast ${tone}`;
  node.textContent = message;
  el.toastStack.appendChild(node);
  setTimeout(() => {
    node.style.opacity = "0";
    node.style.transform = "translateY(6px)";
    node.style.transition = "opacity 160ms ease, transform 160ms ease";
    setTimeout(() => node.remove(), 180);
  }, 3200);
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = bytes / 1024;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i += 1;
  }
  return `${value >= 100 ? value.toFixed(0) : value.toFixed(1)} ${units[i]}`;
}

function formatSpeed(bps) {
  if (!Number.isFinite(bps) || bps <= 0) return "";
  return `${formatBytes(bps)}/s`;
}

function formatDuration(sec) {
  if (!Number.isFinite(sec) || sec <= 0) return "";
  const total = Math.round(sec);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function formatEta(sec) {
  if (!Number.isFinite(sec) || sec < 0) return "";
  const total = Math.round(sec);
  if (total < 60) return `${total}s left`;
  const m = Math.floor(total / 60);
  const s = total % 60;
  if (m < 60) return `${m}m ${s}s left`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m left`;
}

function formatViews(count) {
  if (!Number.isFinite(count) || count < 0) return "";
  if (count >= 1e9) return `${(count / 1e9).toFixed(1).replace(/\.0$/, "")}B views`;
  if (count >= 1e6) return `${(count / 1e6).toFixed(1).replace(/\.0$/, "")}M views`;
  if (count >= 1e3) return `${(count / 1e3).toFixed(1).replace(/\.0$/, "")}K views`;
  return `${count} views`;
}

function qualityLabel(q) {
  return q === "best" ? "Best" : `${q}p`;
}

function folderBasename(dirPath) {
  if (!dirPath) return "";
  const parts = dirPath.replace(/[\\/]+$/, "").split(/[\\/]/);
  return parts[parts.length - 1] || dirPath;
}

/* Client-side URL mirror matching youtube_downloader.py */
function normalizeVideoUrl(raw) {
  const cleaned = raw.trim().replace(/^['"]+|['"]+$/g, "");
  if (!cleaned) return null;
  const candidate = cleaned.includes("://") ? cleaned : `https://${cleaned}`;
  let parsed;
  try {
    parsed = new URL(candidate);
  } catch {
    return null;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
  const host = parsed.hostname.toLowerCase();
  const segments = parsed.pathname.replace(/^\/+|\/+$/g, "").split("/").filter(Boolean);
  let videoId = "";
  let isShort = false;
  if (SHORT_HOSTS.has(host) && segments.length === 1) {
    videoId = segments[0];
  } else if (YOUTUBE_HOSTS.has(host)) {
    if (segments.length === 1 && segments[0] === "watch") {
      videoId = parsed.searchParams.get("v") || "";
    } else if (segments.length === 2 && ["shorts", "embed", "live", "v"].includes(segments[0])) {
      videoId = segments[1];
      isShort = segments[0] === "shorts";
    }
  }
  if (!YOUTUBE_ID_RE.test(videoId)) return null;
  return {
    raw: cleaned,
    canonical: `https://www.youtube.com/watch?v=${videoId}`,
    id: videoId,
    isShort,
  };
}

function parseInputLinks(text) {
  const tokens = text
    .split(/[\s,;]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  const valid = [];
  const invalid = [];
  const seen = new Set();
  let duplicates = 0;

  for (const token of tokens) {
    const parsed = normalizeVideoUrl(token);
    if (!parsed) {
      invalid.push(token);
      continue;
    }
    if (seen.has(parsed.canonical)) {
      duplicates += 1;
      continue;
    }
    seen.add(parsed.canonical);
    valid.push(parsed);
  }
  return { valid, invalid, duplicates };
}

/* API */
function apiUrl(path) {
  return API_BASE ? `${API_BASE}${path}` : path;
}

function withSessionQuery(url) {
  if (!IS_CROSS_ORIGIN || !state.sessionId) return url;
  const sep = url.includes("?") ? "&" : "?";
  return `${url}${sep}sid=${encodeURIComponent(state.sessionId)}`;
}

function fileDownloadUrl(job) {
  return withSessionQuery(apiUrl(job.download_url));
}

async function apiRequest(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (IS_CROSS_ORIGIN && state.sessionId) {
    headers["X-PyVis-Session"] = state.sessionId;
  }
  if (IS_NGROK_FREE) {
    headers["ngrok-skip-browser-warning"] = "true";
  }
  const response = await fetch(apiUrl(path), {
    credentials: "include",
    ...options,
    headers,
  });
  let data = {};
  try {
    data = await response.json();
  } catch {}
  if (!response.ok) {
    throw new Error(data.error || `Request failed (${response.status})`);
  }
  return data;
}

/* Environment UI */
function renderEnvironment(env) {
  if (!env) return;
  const issues = [];
  if (!env.yt_dlp_installed) issues.push("yt-dlp missing");
  if (!env.ffmpeg) issues.push("FFmpeg missing");
  if (!env.js_runtime) issues.push("Node/Deno missing");

  el.envDot.className = "status-dot " + (!env.yt_dlp_installed ? "err" : issues.length ? "warn" : "ok");
  el.envLabel.textContent = !env.yt_dlp_installed
    ? "Setup needed"
    : issues.length
      ? `${issues.length} warning${issues.length > 1 ? "s" : ""}`
      : "Ready";

  el.envList.innerHTML = "";
  const rows = [
    {
      name: "yt-dlp",
      val: env.yt_dlp_installed ? env.yt_dlp_version || "Installed" : "Missing",
      tone: env.yt_dlp_installed ? "ok" : "err",
    },
    {
      name: "FFmpeg (merge)",
      val: env.ffmpeg ? "Available" : "Missing",
      tone: env.ffmpeg ? "ok" : "warn",
    },
    {
      name: "JS runtime",
      val: env.deno ? "Deno" : env.node ? "Node.js" : "Missing",
      tone: env.js_runtime ? "ok" : "warn",
    },
  ];
  for (const row of rows) {
    const item = document.createElement("div");
    item.className = "env-row";
    const name = document.createElement("span");
    name.className = "env-row-name";
    name.textContent = row.name;
    const val = document.createElement("span");
    val.className = `env-row-val ${row.tone}`;
    val.textContent = row.val;
    item.append(name, val);
    el.envList.appendChild(item);
  }
  el.envNote.textContent = "Private browser session · Downloads save directly to your device.";

  if (!env.yt_dlp_installed) {
    el.envBanner.classList.remove("hidden");
    el.envBannerText.innerHTML =
      "<code>yt-dlp</code> is not installed in this Python interpreter. Restart with <code>.venv/bin/python frontend/server.py</code>.";
  } else if (!env.ffmpeg) {
    el.envBanner.classList.remove("hidden");
    el.envBannerText.innerHTML =
      "<code>ffmpeg</code> was not found. Downloads will fall back to a single combined stream without merging.";
  } else {
    el.envBanner.classList.add("hidden");
  }
}

/* Composer UI */
function autoResizeTextarea() {
  el.urlInput.style.height = "auto";
  const next = Math.min(220, Math.max(70, el.urlInput.scrollHeight));
  el.urlInput.style.height = `${next}px`;
}

function updateComposerState() {
  autoResizeTextarea();
  const text = el.urlInput.value;
  el.clearInputBtn.classList.toggle("hidden", !text.trim());

  const { valid, invalid, duplicates } = parseInputLinks(text);
  el.parseStatus.innerHTML = "";

  const addPill = (label, tone) => {
    const pill = document.createElement("span");
    pill.className = `status-pill ${tone}`;
    pill.textContent = label;
    el.parseStatus.appendChild(pill);
  };

  if (valid.length > 0) {
    const shortsCount = valid.filter((v) => v.isShort).length;
    const base = `${valid.length} valid ${valid.length === 1 ? "link" : "links"}`;
    addPill(shortsCount ? `${base} (${shortsCount} Short${shortsCount > 1 ? "s" : ""})` : base, "ok");
  }
  if (duplicates > 0) {
    addPill(`${duplicates} duplicate ignored`, "muted");
  }
  if (invalid.length > 0) {
    const label =
      invalid.length === 1
        ? `Unrecognized link: ${invalid[0].slice(0, 36)}${invalid[0].length > 36 ? "…" : ""}`
        : `${invalid.length} unrecognized links`;
    addPill(label, "err");
  }

  const canDownload = valid.length > 0 && !state.submitting;
  el.downloadBtn.disabled = !canDownload;
  el.downloadBtnText.textContent = state.submitting
    ? "Queueing…"
    : valid.length > 1
      ? `Download ${valid.length}`
      : "Download";

  const canPreview = valid.length > 0 && !state.previewLoading;
  el.previewBtn.disabled = !canPreview;
  el.previewBtnText.textContent = state.previewLoading ? "Loading…" : "Preview";

  // Keep preview card aligned when user switches to a different single link.
  if (
    state.preview &&
    !state.previewLoading &&
    (valid.length === 0 || !valid.some((v) => v.canonical === state.preview.url))
  ) {
    state.preview = null;
    renderPreview();
  }
}

/* Preview card */
function renderPreview() {
  if (state.previewLoading) {
    el.previewCard.classList.remove("hidden");
    el.previewCard.innerHTML = "";
    const row = document.createElement("div");
    row.className = "preview-loading";
    const spinner = document.createElement("span");
    spinner.className = "spinner";
    const msg = document.createElement("span");
    msg.textContent = "Fetching video details and available resolutions…";
    row.append(spinner, msg);
    el.previewCard.appendChild(row);
    return;
  }

  const video = state.preview;
  if (!video) {
    el.previewCard.classList.add("hidden");
    el.previewCard.innerHTML = "";
    return;
  }

  el.previewCard.classList.remove("hidden");
  el.previewCard.innerHTML = "";

  const layout = document.createElement("div");
  layout.className = "preview-layout";

  const thumbWrap = document.createElement("div");
  thumbWrap.className = "preview-thumb-wrap" + (video.is_short ? " is-short" : "");
  if (video.thumbnail) {
    const img = document.createElement("img");
    img.src = video.thumbnail;
    img.alt = video.title || "Video thumbnail";
    img.referrerPolicy = "no-referrer";
    img.addEventListener("error", () => {
      img.remove();
      thumbWrap.appendChild(ICONS.film());
    });
    thumbWrap.appendChild(img);
  } else {
    thumbWrap.appendChild(ICONS.film());
  }
  if (video.is_short) {
    const shortBadge = document.createElement("span");
    shortBadge.className = "thumb-badge-short";
    shortBadge.textContent = "Short";
    thumbWrap.appendChild(shortBadge);
  }
  const dur = formatDuration(video.duration);
  if (dur) {
    const durBadge = document.createElement("span");
    durBadge.className = "thumb-badge";
    durBadge.textContent = dur;
    thumbWrap.appendChild(durBadge);
  }

  const body = document.createElement("div");
  body.className = "preview-body";

  const top = document.createElement("div");
  top.className = "preview-top";
  const title = document.createElement("h3");
  title.className = "preview-title";
  title.textContent = video.title;
  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "mini-btn";
  closeBtn.title = "Dismiss preview";
  closeBtn.setAttribute("aria-label", "Dismiss preview");
  closeBtn.appendChild(ICONS.close());
  closeBtn.addEventListener("click", () => {
    state.preview = null;
    renderPreview();
  });
  top.append(title, closeBtn);

  const meta = document.createElement("div");
  meta.className = "preview-meta";
  const parts = [];
  if (video.uploader) parts.push(video.uploader);
  const views = formatViews(video.view_count);
  if (views) parts.push(views);
  if (video.width && video.height) parts.push(`Max ${video.width}×${video.height}`);
  if (video.is_live) parts.push("Live stream");
  for (const part of parts) {
    const span = document.createElement("span");
    span.textContent = part;
    meta.appendChild(span);
  }

  const qualitiesWrap = document.createElement("div");
  qualitiesWrap.className = "preview-qualities";
  const qLabel = document.createElement("span");
  qLabel.className = "preview-qualities-label";
  qLabel.textContent = "Available:";
  qualitiesWrap.appendChild(qLabel);

  const chips = video.available_qualities || [];
  if (chips.length > 0) {
    for (const q of chips) {
      const chip = document.createElement("span");
      chip.className = "quality-chip";
      chip.textContent = qualityLabel(q);
      qualitiesWrap.appendChild(chip);
    }
  } else {
    const chip = document.createElement("span");
    chip.className = "quality-chip";
    chip.textContent = "Best available";
    qualitiesWrap.appendChild(chip);
  }

  const actions = document.createElement("div");
  actions.className = "preview-actions";
  const dlNow = document.createElement("button");
  dlNow.type = "button";
  dlNow.className = "btn btn-primary btn-sm";
  const dlIcon = ICONS.download();
  dlIcon.classList.add("btn-icon");
  const dlText = document.createElement("span");
  dlText.textContent = "Download this video";
  dlNow.append(dlIcon, dlText);
  dlNow.addEventListener("click", () => enqueueUrls([video.url]));
  actions.appendChild(dlNow);

  body.append(top, meta, qualitiesWrap, actions);
  layout.append(thumbWrap, body);
  el.previewCard.appendChild(layout);
}

async function handlePreview() {
  const { valid } = parseInputLinks(el.urlInput.value);
  if (!valid.length) return;
  const target = valid[0];

  const cached = state.previewCache.get(target.canonical);
  if (cached) {
    state.preview = cached;
    renderPreview();
    return;
  }

  state.previewLoading = true;
  updateComposerState();
  renderPreview();
  try {
    const data = await apiRequest("/api/inspect", {
      method: "POST",
      body: JSON.stringify({ url: target.raw }),
    });
    state.previewCache.set(data.video.url, data.video);
    state.preview = data.video;
  } catch (err) {
    state.preview = null;
    showToast(err.message || "Could not load video details.", "error");
  } finally {
    state.previewLoading = false;
    updateComposerState();
    renderPreview();
  }
}

/* Downloads */
async function enqueueUrls(rawUrls) {
  if (!rawUrls.length || state.submitting) return;
  state.submitting = true;
  updateComposerState();

  const previews = {};
  for (const [k, v] of state.previewCache.entries()) {
    previews[k] = {
      title: v.title,
      uploader: v.uploader,
      thumbnail: v.thumbnail,
      duration: v.duration,
      is_short: v.is_short,
    };
  }

  try {
    const res = await apiRequest("/api/downloads", {
      method: "POST",
      body: JSON.stringify({ urls: rawUrls, quality: "best", previews }),
    });
    for (const job of res.jobs || []) {
      upsertJob(job);
    }
    const count = (res.jobs || []).length;
    if (res.invalid && res.invalid.length > 0) {
      showToast(
        `Queued ${count}. Skipped ${res.invalid.length} unrecognized link${res.invalid.length > 1 ? "s" : ""}.`,
        "warning"
      );
    } else {
      showToast(`Queued ${count} download${count > 1 ? "s" : ""}.`, "success");
    }
    el.urlInput.value = "";
    state.preview = null;
    renderPreview();
    updateComposerState();
  } catch (err) {
    showToast(err.message || "Could not start download.", "error");
  } finally {
    state.submitting = false;
    updateComposerState();
  }
}

function handleFormSubmit(event) {
  event.preventDefault();
  const { valid, invalid } = parseInputLinks(el.urlInput.value);
  if (!valid.length) {
    if (invalid.length) {
      showToast("Use a YouTube video, Shorts, or youtu.be link.", "error");
    }
    return;
  }
  enqueueUrls(valid.map((v) => v.raw));
}

function jobMatchesFilter(job) {
  if (state.filter === "active") return ACTIVE_STATUSES.has(job.status);
  if (state.filter === "done") return DONE_STATUSES.has(job.status);
  if (state.filter === "failed") return ISSUE_STATUSES.has(job.status);
  return true;
}

function createJobCard(job) {
  const card = document.createElement("article");
  card.className = "job-card";
  card.dataset.id = job.id;

  const thumb = document.createElement("div");
  thumb.className = "job-thumb";
  thumb.appendChild(ICONS.film());

  const body = document.createElement("div");
  body.className = "job-body";

  const top = document.createElement("div");
  top.className = "job-top";
  const title = document.createElement("h3");
  title.className = "job-title";
  const badge = document.createElement("span");
  badge.className = "job-badge";
  top.append(title, badge);

  const meta = document.createElement("div");
  meta.className = "job-meta";

  const track = document.createElement("div");
  track.className = "job-progress-track";
  const fill = document.createElement("div");
  fill.className = "job-progress-fill";
  track.appendChild(fill);

  const bottom = document.createElement("div");
  bottom.className = "job-bottom";
  const statusLine = document.createElement("span");
  statusLine.className = "job-status-line";
  const stats = document.createElement("span");
  stats.className = "job-stats";
  bottom.append(statusLine, stats);

  body.append(top, meta, track, bottom);

  const actions = document.createElement("div");
  actions.className = "job-actions";

  card.append(thumb, body, actions);

  const refs = {
    card,
    thumb,
    thumbUrl: null,
    title,
    badge,
    meta,
    metaKey: "",
    fill,
    statusLine,
    stats,
    actions,
    actionsKey: "",
  };
  state.domRefs.set(job.id, refs);
  patchJobCard(refs, job);
  return card;
}

function patchJobCard(refs, job) {
  refs.card.className = `job-card status-${job.status}`;
  refs.thumb.classList.toggle("is-short", Boolean(job.is_short));

  if (job.thumbnail && refs.thumbUrl !== job.thumbnail) {
    refs.thumbUrl = job.thumbnail;
    refs.thumb.innerHTML = "";
    const img = document.createElement("img");
    img.src = job.thumbnail;
    img.alt = "";
    img.referrerPolicy = "no-referrer";
    img.addEventListener("error", () => {
      if (refs.thumbUrl === job.thumbnail) {
        refs.thumb.innerHTML = "";
        refs.thumb.appendChild(ICONS.film());
      }
    });
    refs.thumb.appendChild(img);
  } else if (!job.thumbnail && refs.thumbUrl !== null) {
    refs.thumbUrl = null;
    refs.thumb.innerHTML = "";
    refs.thumb.appendChild(ICONS.film());
  }

  const displayTitle = job.title || job.url;
  refs.title.textContent = displayTitle;
  refs.title.title = displayTitle;

  refs.badge.className = `job-badge ${job.expired ? "cancelled" : job.status}`;
  refs.badge.textContent = job.expired ? "Expired" : STATUS_LABELS[job.status] || job.status;

  const metaKey = [job.uploader || "", job.quality, job.is_short, job.duration || ""].join("|");
  if (refs.metaKey !== metaKey) {
    refs.metaKey = metaKey;
    refs.meta.innerHTML = "";
    if (job.uploader) {
      const up = document.createElement("span");
      up.textContent = job.uploader;
      refs.meta.appendChild(up);
    }
    const qPill = document.createElement("span");
    qPill.className = "meta-pill";
    qPill.textContent = qualityLabel(job.quality);
    refs.meta.appendChild(qPill);
    if (job.is_short) {
      const sPill = document.createElement("span");
      sPill.className = "meta-pill meta-pill-short";
      sPill.textContent = "Short";
      refs.meta.appendChild(sPill);
    }
    const dur = formatDuration(job.duration);
    if (dur) {
      const d = document.createElement("span");
      d.textContent = dur;
      refs.meta.appendChild(d);
    }
  }

  // Progress bar
  refs.fill.className = "job-progress-fill";
  if (job.status === "resolving" || (job.status === "downloading" && !job.total_bytes && job.progress === 0)) {
    refs.fill.classList.add("indeterminate");
    refs.fill.style.width = "38%";
  } else if (job.status === "merging") {
    refs.fill.classList.add("merging");
    refs.fill.style.width = "100%";
  } else if (DONE_STATUSES.has(job.status)) {
    refs.fill.classList.add(job.expired ? "cancelled" : job.status);
    refs.fill.style.width = "100%";
  } else if (ISSUE_STATUSES.has(job.status)) {
    refs.fill.classList.add(job.status);
    refs.fill.style.width = `${Math.max(4, job.progress || 0)}%`;
  } else {
    refs.fill.style.width = `${job.status === "queued" ? 0 : Math.min(100, Math.max(0, job.progress || 0))}%`;
  }

  // Bottom line
  refs.statusLine.className = "job-status-line" + (job.status === "failed" && job.error ? " error" : "");
  if (job.status === "failed" && job.error) {
    refs.statusLine.textContent = job.error;
    refs.statusLine.title = job.error;
  } else if (job.expired) {
    refs.statusLine.textContent = job.phase_label || "Temporary file expired — click Retry to fetch again";
    refs.statusLine.title = "";
  } else if (DONE_STATUSES.has(job.status) && job.filename) {
    refs.statusLine.textContent = job.filename;
    refs.statusLine.title = job.filename;
  } else {
    refs.statusLine.textContent = job.phase_label || STATUS_LABELS[job.status] || "";
    refs.statusLine.title = "";
  }

  const statParts = [];
  if (job.status === "downloading") {
    statParts.push(`${(job.progress || 0).toFixed(1)}%`);
    if (job.total_bytes) {
      statParts.push(`${formatBytes(job.downloaded_bytes)} / ${formatBytes(job.total_bytes)}`);
    } else if (job.downloaded_bytes) {
      statParts.push(formatBytes(job.downloaded_bytes));
    }
    const spd = formatSpeed(job.speed);
    if (spd) statParts.push(spd);
    const eta = formatEta(job.eta);
    if (eta) statParts.push(eta);
  } else if (DONE_STATUSES.has(job.status) && job.total_bytes) {
    statParts.push(formatBytes(job.total_bytes));
  }
  refs.stats.textContent = statParts.join(" · ");

  // Actions
  const actionsKey = `${job.status}|${Boolean(job.file_ready)}|${Boolean(job.expired)}`;
  if (refs.actionsKey !== actionsKey) {
    refs.actionsKey = actionsKey;
    refs.actions.innerHTML = "";

    const makeAction = (iconFn, titleText, handler, extraClass = "") => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `mini-btn ${extraClass}`.trim();
      btn.title = titleText;
      btn.setAttribute("aria-label", titleText);
      btn.appendChild(iconFn());
      btn.addEventListener("click", handler);
      return btn;
    };

    if (ACTIVE_STATUSES.has(job.status)) {
      refs.actions.appendChild(
        makeAction(ICONS.close, "Cancel download", () => cancelJob(job.id), "danger")
      );
    }
    if (job.file_ready && job.download_url) {
      const saveLink = document.createElement("a");
      saveLink.href = fileDownloadUrl(job);
      saveLink.setAttribute("download", job.filename || "");
      saveLink.rel = "noopener";
      saveLink.className = "save-device-btn";
      saveLink.title = "Save to your device";
      const icon = ICONS.download();
      const label = document.createElement("span");
      label.textContent = "Save";
      saveLink.append(icon, label);
      refs.actions.appendChild(saveLink);
    }
    if (ISSUE_STATUSES.has(job.status) || job.expired) {
      refs.actions.appendChild(makeAction(ICONS.retry, "Retry download", () => retryJob(job.id)));
    }
    refs.actions.appendChild(
      makeAction(ICONS.copy, "Copy YouTube link", () => copyText(job.url, "Link copied."))
    );
    if (TERMINAL_STATUSES.has(job.status)) {
      refs.actions.appendChild(
        makeAction(ICONS.trash, "Remove from list", () => removeJob(job.id), "danger")
      );
    }
  }
}

function updateSummaryAndEmpty() {
  const all = state.jobOrder.map((id) => state.jobs.get(id)).filter(Boolean);
  const active = all.filter((j) => ACTIVE_STATUSES.has(j.status));
  const done = all.filter((j) => DONE_STATUSES.has(j.status));
  const failed = all.filter((j) => ISSUE_STATUSES.has(j.status));
  const totalSpeed = active.reduce((sum, j) => sum + (j.status === "downloading" ? j.speed || 0 : 0), 0);

  el.totalCount.textContent = String(all.length);
  el.countAll.textContent = String(all.length);
  el.countActive.textContent = String(active.length);
  el.countDone.textContent = String(done.length);
  el.countFailed.textContent = String(failed.length);

  if (totalSpeed > 0) {
    el.liveSpeed.textContent = formatSpeed(totalSpeed);
    el.liveSpeed.classList.remove("hidden");
  } else {
    el.liveSpeed.classList.add("hidden");
  }

  el.clearFinishedBtn.classList.toggle("hidden", done.length + failed.length === 0);

  const visibleCount = all.filter(jobMatchesFilter).length;
  el.emptyState.classList.toggle("hidden", visibleCount > 0);
  if (visibleCount === 0) {
    if (all.length === 0) {
      el.emptyTitle.textContent = "No downloads yet";
      el.emptyText.textContent =
        "Paste a video link above and press Download, or click Preview to check available resolutions first.";
      el.formatExamples.classList.remove("hidden");
    } else {
      el.emptyTitle.textContent = "Nothing in this view";
      el.emptyText.textContent = "Switch back to All to see your other downloads.";
      el.formatExamples.classList.add("hidden");
    }
  }
}

function renderAllJobs() {
  const fragment = document.createDocumentFragment();
  for (const id of state.jobOrder) {
    const job = state.jobs.get(id);
    if (!job || !jobMatchesFilter(job)) continue;
    let refs = state.domRefs.get(id);
    if (!refs) {
      fragment.appendChild(createJobCard(job));
    } else {
      patchJobCard(refs, job);
      fragment.appendChild(refs.card);
    }
  }
  el.jobsList.innerHTML = "";
  el.jobsList.appendChild(fragment);
  updateSummaryAndEmpty();
}

function triggerDeviceDownload(job) {
  if (!job || !job.file_ready || !job.download_url) return;
  if (state.autoDownloadedIds.has(job.id)) return;
  state.autoDownloadedIds.add(job.id);
  const link = document.createElement("a");
  link.href = fileDownloadUrl(job);
  link.setAttribute("download", job.filename || "");
  link.rel = "noopener";
  link.style.display = "none";
  document.body.appendChild(link);
  link.click();
  setTimeout(() => link.remove(), 1000);
  showToast("Ready — saving to your device. Tap Save if it didn't start.", "success");
}

function upsertJob(job, fromLiveUpdate = false) {
  const prev = state.jobs.get(job.id);
  const existed = Boolean(prev);
  state.jobs.set(job.id, job);
  if (!existed) {
    state.jobOrder.unshift(job.id);
  }
  const refs = state.domRefs.get(job.id);
  if (jobMatchesFilter(job)) {
    if (refs && refs.card.parentNode === el.jobsList) {
      patchJobCard(refs, job);
    } else {
      renderAllJobs();
    }
  } else if (refs && refs.card.parentNode === el.jobsList) {
    refs.card.remove();
  }
  updateSummaryAndEmpty();

  if (fromLiveUpdate && job.file_ready && (!prev || prev.status !== "completed")) {
    triggerDeviceDownload(job);
  }
}

function deleteJobLocal(jobId) {
  state.jobs.delete(jobId);
  state.jobOrder = state.jobOrder.filter((id) => id !== jobId);
  const refs = state.domRefs.get(jobId);
  if (refs && refs.card.parentNode) refs.card.remove();
  state.domRefs.delete(jobId);
  updateSummaryAndEmpty();
}

/* Job actions */
async function cancelJob(id) {
  try {
    const res = await apiRequest(`/api/downloads/${id}/cancel`, { method: "POST" });
    if (res.job) upsertJob(res.job);
  } catch (err) {
    showToast(err.message || "Could not cancel download.", "error");
  }
}

async function retryJob(id) {
  state.autoDownloadedIds.delete(id);
  try {
    const res = await apiRequest(`/api/downloads/${id}/retry`, { method: "POST" });
    if (res.job) upsertJob(res.job);
  } catch (err) {
    showToast(err.message || "Could not retry download.", "error");
  }
}

async function removeJob(id) {
  try {
    await apiRequest(`/api/downloads/${id}`, { method: "DELETE" });
    deleteJobLocal(id);
  } catch (err) {
    showToast(err.message || "Could not remove item.", "error");
  }
}

async function clearFinished() {
  try {
    const res = await apiRequest("/api/downloads/clear", { method: "POST" });
    for (const id of res.removed || []) deleteJobLocal(id);
    showToast("Cleared finished downloads.");
  } catch (err) {
    showToast(err.message || "Could not clear downloads.", "error");
  }
}

async function copyText(text, successMsg) {
  try {
    await navigator.clipboard.writeText(text);
    showToast(successMsg, "success");
  } catch {
    showToast("Clipboard permission denied.", "warning");
  }
}

/* Server-Sent Events */
function connectEvents() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  const eventsUrl = withSessionQuery(apiUrl("/api/events"));
  const source = new EventSource(eventsUrl, { withCredentials: true });
  state.eventSource = source;

  source.addEventListener("open", () => {
    el.connectionBanner.classList.add("hidden");
  });

  source.addEventListener("snapshot", (event) => {
    try {
      const payload = JSON.parse(event.data);
      state.jobs.clear();
      state.jobOrder = [];
      state.domRefs.clear();
      for (const job of payload.jobs || []) {
        state.jobs.set(job.id, job);
        state.jobOrder.push(job.id);
      }
      renderAllJobs();
      if (payload.env) renderEnvironment(payload.env);
    } catch {}
  });

  source.addEventListener("job_update", (event) => {
    try {
      const job = JSON.parse(event.data);
      upsertJob(job, true);
    } catch {}
  });

  source.addEventListener("job_removed", (event) => {
    try {
      const data = JSON.parse(event.data);
      if (data.id) deleteJobLocal(data.id);
    } catch {}
  });

  source.addEventListener("error", () => {
    el.connectionBanner.classList.remove("hidden");
    el.connectionBannerText.textContent = "Connection interrupted. Reconnecting…";
    if (source.readyState === EventSource.CLOSED) {
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = setTimeout(connectEvents, 2000);
    }
  });
}

/* Wire up events */
function bindEvents() {
  el.themeToggle.addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme") || "dark";
    const next = current === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    writeStorage(STORAGE_KEYS.theme, next);
  });

  el.envBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    const isHidden = el.envPanel.classList.toggle("hidden");
    el.envBtn.setAttribute("aria-expanded", String(!isHidden));
  });

  document.addEventListener("click", (event) => {
    if (!el.envPanel.classList.contains("hidden") && !event.target.closest(".env-wrapper")) {
      el.envPanel.classList.add("hidden");
      el.envBtn.setAttribute("aria-expanded", "false");
    }
  });

  el.urlInput.addEventListener("input", updateComposerState);
  el.urlInput.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      if (!el.downloadBtn.disabled) handleFormSubmit(event);
    }
  });

  el.pasteBtn.addEventListener("click", async () => {
    try {
      const text = (await navigator.clipboard.readText()).trim();
      if (!text) {
        showToast("Clipboard is empty.", "warning");
        return;
      }
      el.urlInput.value = el.urlInput.value.trim()
        ? `${el.urlInput.value.trim()}\n${text}`
        : text;
      updateComposerState();
      el.urlInput.focus();
    } catch {
      el.urlInput.focus();
      showToast("Use Ctrl+V to paste directly into the box.", "warning");
    }
  });

  el.clearInputBtn.addEventListener("click", () => {
    el.urlInput.value = "";
    state.preview = null;
    renderPreview();
    updateComposerState();
    el.urlInput.focus();
  });

  // Drag & drop links
  for (const evt of ["dragenter", "dragover"]) {
    el.composerCard.addEventListener(evt, (event) => {
      event.preventDefault();
      el.composerCard.classList.add("drag-over");
    });
  }
  for (const evt of ["dragleave", "drop"]) {
    el.composerCard.addEventListener(evt, (event) => {
      event.preventDefault();
      if (evt === "drop" || !el.composerCard.contains(event.relatedTarget)) {
        el.composerCard.classList.remove("drag-over");
      }
    });
  }
  el.composerCard.addEventListener("drop", (event) => {
    const dropped =
      event.dataTransfer.getData("text/uri-list") ||
      event.dataTransfer.getData("text/plain") ||
      "";
    if (dropped.trim()) {
      el.urlInput.value = el.urlInput.value.trim()
        ? `${el.urlInput.value.trim()}\n${dropped.trim()}`
        : dropped.trim();
      updateComposerState();
    }
  });

  el.previewBtn.addEventListener("click", handlePreview);
  el.downloadForm.addEventListener("submit", handleFormSubmit);
  el.clearFinishedBtn.addEventListener("click", clearFinished);

  for (const tab of document.querySelectorAll(".filter-tab")) {
    tab.addEventListener("click", () => {
      state.filter = tab.dataset.filter;
      for (const t of document.querySelectorAll(".filter-tab")) {
        const active = t === tab;
        t.classList.toggle("active", active);
        t.setAttribute("aria-selected", String(active));
      }
      renderAllJobs();
    });
  }
}

/* Init */
async function init() {
  bindEvents();
  updateComposerState();

  if (IS_CROSS_ORIGIN) {
    state.sessionId = readStorage(STORAGE_KEYS.session) || null;
  }

  try {
    const config = await apiRequest("/api/config");
    state.config = config;
    if (IS_CROSS_ORIGIN && config.session_id) {
      state.sessionId = config.session_id;
      writeStorage(STORAGE_KEYS.session, config.session_id);
    }
    renderEnvironment(config.env);
  } catch (err) {
    el.connectionBanner.classList.remove("hidden");
    el.connectionBannerText.textContent = API_BASE
      ? `Could not reach backend at ${API_BASE}. Check that it is running and allows this origin.`
      : "Could not reach backend server. Start it with: .venv/bin/python backend/server.py";
  }

  connectEvents();
}

init();

