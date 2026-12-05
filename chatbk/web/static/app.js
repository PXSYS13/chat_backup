/* ==========================================================================
   Чат БК — клиентская логика (чистый ES2022, 0 внешних библиотек, 100% офлайн)
   ========================================================================== */

(() => {
  "use strict";

  // --- Константы и палитра ---
  const PAGE_SIZE = 100;
  const OVERSCAN = 14;
  const DEFAULT_ROW_HEIGHT = 86;
  const BLOCK_SIZE = 256;
  const MAX_DOM_HEIGHT = 12_000_000;
  const MAX_CACHED_ITEMS = 4000;

  const AUTHOR_COLORS = [
    "#2563eb", "#0891b2", "#059669", "#7c3aed",
    "#db2777", "#d97706", "#dc2626", "#4f46e5",
    "#0d9488", "#9333ea", "#ea580c", "#16a34a",
  ];

  const MONTHS_RU_GEN = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
  ];

  const MONTHS_RU_SHORT = [
    "янв", "фев", "мар", "апр", "май", "июн",
    "июл", "авг", "сен", "окт", "ноя", "дек",
  ];

  // --- Состояние приложения ---
  const state = {
    status: null,
    chats: [],
    rawChats: [],
    activeTargetId: null,
    activeChat: null,
    searchOpen: false,
    searchScope: "current", // "current" | "all"
    searchFilterType: "",
    searchOffset: 0,
    searchTotal: 0,
    searchAbort: null,
    importPollingTimer: null,
    dragDepth: 0,
    mergeSelectedIds: new Set(),
    mergeAuthors: [],
    phoneStatus: null,
    phonePollTimer: null,
    phoneCountdownTimer: null,
    phoneExpiresIn: 0,
    phoneLastQrSvg: null,
    phoneLastInterfacesKey: "",
    phoneHandledUploads: new Set(),
    phoneBusy: false,
    phoneWasActive: false,
  };

  // --- Быстрый доступ к DOM ---
  const $ = (id) => document.getElementById(id);

  // --- Вспомогательные функции ---
  function escapeHtml(str) {
    if (str == null) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function hashString(str) {
    let h = 2166136261;
    const s = String(str || "");
    for (let i = 0; i < s.length; i++) {
      h ^= s.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return h >>> 0;
  }

  function colorForName(name) {
    return AUTHOR_COLORS[hashString(name || "?") % AUTHOR_COLORS.length];
  }

  function initialsForTitle(title) {
    const clean = String(title || "?").trim();
    if (!clean) return "?";
    const words = clean.split(/\s+/).filter(Boolean);
    if (words.length >= 2) {
      return (Array.from(words[0])[0] + Array.from(words[1])[0]).toUpperCase();
    }
    return Array.from(clean).slice(0, 2).join("").toUpperCase();
  }

  function formatNumber(n) {
    return Number(n || 0).toLocaleString("ru-RU");
  }

  function formatFileSize(bytes) {
    const b = Number(bytes || 0);
    if (!b || b <= 0) return "";
    if (b < 1024) return `${b} Б`;
    if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} КБ`;
    if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} МБ`;
    return `${(b / (1024 * 1024 * 1024)).toFixed(2)} ГБ`;
  }

  function formatDuration(sec) {
    if (sec == null || Number.isNaN(Number(sec))) return "";
    const total = Math.max(0, Math.round(Number(sec)));
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function tsToDate(tsUtc) {
    return new Date(Number(tsUtc || 0) * 1000);
  }

  function dateKey(tsUtc) {
    const d = tsToDate(tsUtc);
    return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`;
  }

  function formatDateSeparator(tsUtc) {
    const d = tsToDate(tsUtc);
    const now = new Date();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const target = new Date(d.getFullYear(), d.getMonth(), d.getDate());
    const diffDays = Math.round((today - target) / 86400000);
    if (diffDays === 0) return "Сегодня";
    if (diffDays === 1) return "Вчера";
    return `${d.getDate()} ${MONTHS_RU_GEN[d.getMonth()]} ${d.getFullYear()}`;
  }

  function formatTimeHM(tsUtc) {
    const d = tsToDate(tsUtc);
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  }

  function formatFullDateTime(tsUtc) {
    const d = tsToDate(tsUtc);
    const dd = String(d.getDate()).padStart(2, "0");
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    return `${dd}.${mm}.${d.getFullYear()} ${formatTimeHM(tsUtc)}`;
  }

  function formatSidebarDate(tsUtc) {
    if (!tsUtc) return "";
    const d = tsToDate(tsUtc);
    const now = new Date();
    if (
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate()
    ) {
      return formatTimeHM(tsUtc);
    }
    if (d.getFullYear() === now.getFullYear()) {
      return `${d.getDate()} ${MONTHS_RU_SHORT[d.getMonth()]}`;
    }
    return `${String(d.getDate()).padStart(2, "0")}.${String(d.getMonth() + 1).padStart(2, "0")}.${d.getFullYear()}`;
  }

  function encodeMediaUrl(storedRelpath) {
    const parts = String(storedRelpath || "")
      .replace(/\\/g, "/")
      .split("/")
      .filter(Boolean)
      .map((p) => encodeURIComponent(p));
    return "/media/" + parts.join("/");
  }

  function normalizeRu(str) {
    return String(str || "").toLowerCase().replace(/ё/g, "е").trim();
  }

  function safeHref(url) {
    const u = String(url || "").trim();
    if (!u) return null;
    if (/^(https?:\/\/|mailto:|tel:)/i.test(u)) return u;
    if (/^www\./i.test(u)) return "https://" + u;
    return null;
  }

  function showToast(text, kind = "info") {
    const container = $("toast-container");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = text;
    container.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s ease";
      setTimeout(() => el.remove(), 260);
    }, 3600);
  }

  async function apiJson(url, options = {}) {
    const res = await fetch(url, options);
    let data = null;
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) {
      data = await res.json();
    } else {
      const txt = await res.text();
      data = { error: txt || `HTTP ${res.status}` };
    }
    if (!res.ok) {
      const err = new Error(data?.error || `Ошибка сервера (${res.status})`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  // --- Переключатель темы ---
  function initTheme() {
    const saved = localStorage.getItem("chatbk_theme");
    const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    applyTheme(saved || (prefersDark ? "dark" : "light"));
    $("btn-theme").addEventListener("click", () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      applyTheme(next);
      localStorage.setItem("chatbk_theme", next);
    });
  }

  function applyTheme(theme) {
    const t = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", t);
    $("icon-sun").classList.toggle("hidden", t !== "dark");
    $("icon-moon").classList.toggle("hidden", t === "dark");
  }

  // --- Модальные окна ---
  function openModal(id) {
    $(id).classList.remove("hidden");
  }

  function closeModal(id) {
    $(id).classList.add("hidden");
  }

  function closeAllModals() {
    document.querySelectorAll(".modal").forEach((m) => m.classList.add("hidden"));
  }

  function initModals() {
    document.addEventListener("click", (e) => {
      const target = e.target.closest("[data-close-modal]");
      if (target) {
        closeModal(target.getAttribute("data-close-modal"));
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        const open = document.querySelector(".modal:not(.hidden)");
        if (open) {
          open.classList.add("hidden");
        } else if (state.searchOpen) {
          setSearchDrawerOpen(false);
        }
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        openSearchDrawer("all");
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "f" && state.activeTargetId) {
        e.preventDefault();
        openSearchDrawer("current");
      }
    });
  }

  // --- Форматирование текста с сущностями (entities) ---
  function linkifyPlainText(text) {
    const urlRe = /(https?:\/\/[^\s<>()]+|www\.[^\s<>()]+)/gi;
    let out = "";
    let last = 0;
    let match;
    while ((match = urlRe.exec(text)) !== null) {
      if (match.index > last) {
        out += escapeHtml(text.slice(last, match.index));
      }
      const raw = match[0];
      const href = safeHref(raw);
      if (href) {
        out += `<a class="msg-link" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${escapeHtml(raw)}</a>`;
      } else {
        out += escapeHtml(raw);
      }
      last = match.index + raw.length;
    }
    if (last < text.length) {
      out += escapeHtml(text.slice(last));
    }
    return out;
  }

  function wrapEntityHtml(type, innerHtml, extra) {
    const ex = extra || {};
    switch (type) {
      case "bold":
        return `<strong>${innerHtml}</strong>`;
      case "italic":
        return `<em>${innerHtml}</em>`;
      case "underline":
        return `<u>${innerHtml}</u>`;
      case "strikethrough":
        return `<s>${innerHtml}</s>`;
      case "code":
        return `<code class="inline-code">${innerHtml}</code>`;
      case "pre": {
        const lang = ex.language ? `<span class="code-lang">${escapeHtml(ex.language)}</span>` : "";
        return `<pre class="code-block">${lang}<code>${innerHtml}</code></pre>`;
      }
      case "blockquote":
        return `<blockquote class="msg-blockquote">${innerHtml}</blockquote>`;
      case "spoiler":
        return `<span class="msg-spoiler" title="Нажмите, чтобы показать скрытый текст">${innerHtml}</span>`;
      case "text_link": {
        const href = safeHref(ex.href || ex.url);
        return href
          ? `<a class="msg-link" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${innerHtml}</a>`
          : innerHtml;
      }
      case "link": {
        const href = safeHref(ex.href || ex.url || innerHtml.replace(/<[^>]+>/g, ""));
        return href
          ? `<a class="msg-link" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${innerHtml}</a>`
          : innerHtml;
      }
      case "email":
        return `<a class="msg-link" href="mailto:${escapeHtml(innerHtml)}">${innerHtml}</a>`;
      case "phone":
        return `<a class="msg-link" href="tel:${escapeHtml(innerHtml)}">${innerHtml}</a>`;
      case "mention":
      case "mention_name":
        return `<span class="msg-mention">${innerHtml}</span>`;
      case "hashtag":
      case "cashtag":
      case "bot_command":
        return `<span class="msg-hashtag">${innerHtml}</span>`;
      default:
        return innerHtml;
    }
  }

  function renderFormattedText(text, entities) {
    if (!text) return "";
    if (!Array.isArray(entities) || entities.length === 0) {
      return linkifyPlainText(text);
    }

    // Индексация по code points (совпадает со строками Python)
    const chars = Array.from(text);
    const totalLen = chars.length;

    const valid = entities
      .filter((e) => e && typeof e.offset === "number" && typeof e.length === "number" && e.length > 0)
      .map((e) => ({
        type: e.type,
        start: Math.max(0, Math.min(totalLen, e.offset)),
        end: Math.max(0, Math.min(totalLen, e.offset + e.length)),
        extra: e.extra || {},
      }))
      .filter((e) => e.end > e.start)
      .sort((a, b) => a.start - b.start || b.end - a.end);

    if (valid.length === 0) {
      return linkifyPlainText(text);
    }

    // Разбиваем текст по граничным точкам и оборачиваем каждый сегмент активными тегами
    const pointsSet = new Set([0, totalLen]);
    for (const ent of valid) {
      pointsSet.add(ent.start);
      pointsSet.add(ent.end);
    }
    const points = Array.from(pointsSet).sort((a, b) => a - b);

    let html = "";
    for (let i = 0; i < points.length - 1; i++) {
      const a = points[i];
      const b = points[i + 1];
      if (b <= a) continue;
      const chunkText = chars.slice(a, b).join("");
      const active = valid.filter((e) => e.start <= a && e.end >= b);
      let piece = escapeHtml(chunkText);
      // Применяем обёртки от внутренней к внешней
      for (let j = active.length - 1; j >= 0; j--) {
        const ent = active[j];
        if (ent.type === "link" && !ent.extra.href) {
          piece = wrapEntityHtml("link", piece, { href: chunkText });
        } else {
          piece = wrapEntityHtml(ent.type, piece, ent.extra);
        }
      }
      html += piece;
    }
    return html;
  }

  // --- Подсветка совпадений поиска (регистронезависимо + ё = е) ---
  function highlightSearchSnippet(text, terms) {
    const raw = String(text || "");
    if (!Array.isArray(terms) || terms.length === 0) {
      return escapeHtml(raw);
    }
    const patterns = terms
      .map((t) => String(t || "").trim())
      .filter(Boolean)
      .map((t) =>
        t
          .replace(/[.*+?^${}()|[\]\\]/g, "\\$&")
          .replace(/[её]/gi, "[её]")
      );
    if (patterns.length === 0) return escapeHtml(raw);

    const re = new RegExp(`(${patterns.join("|")})`, "gi");
    let out = "";
    let last = 0;
    let m;
    while ((m = re.exec(raw)) !== null) {
      if (m.index > last) {
        out += escapeHtml(raw.slice(last, m.index));
      }
      out += `<mark>${escapeHtml(m[0])}</mark>`;
      last = m.index + m[0].length;
      if (m[0].length === 0) break;
    }
    if (last < raw.length) {
      out += escapeHtml(raw.slice(last));
    }
    return out;
  }

  // --- Бейджи источников ---
  function renderSourceBadges(sources, kind, compact = false) {
    const list = Array.isArray(sources) ? sources : [sources].filter(Boolean);
    if (compact && kind === "group") {
      const label = list.length >= 2
        ? list.map((s) => (s === "whatsapp" ? "WA" : s === "telegram" ? "TG" : s.toUpperCase())).join("+")
        : "Склеенный";
      return `<span class="badge badge-merged" title="Склеенный чат (${escapeHtml(label)})">${escapeHtml(label)}</span>`;
    }
    let html = "";
    if (kind === "group") {
      html += `<span class="badge badge-merged">Склеенный</span>`;
    }
    for (const s of list) {
      if (s === "whatsapp") html += `<span class="badge badge-wa">WA</span>`;
      else if (s === "telegram") html += `<span class="badge badge-tg">TG</span>`;
    }
    return html;
  }

  function renderMicroSourceBadge(source) {
    if (source === "whatsapp") return `<span class="badge badge-wa badge-micro">WA</span>`;
    if (source === "telegram") return `<span class="badge badge-tg badge-micro">TG</span>`;
    return "";
  }

  // --- Рендер медиа и спецкарточек ---
  function renderMediaItem(item, msgExtra) {
    if (!item) return "";
    const missing = Boolean(item.missing) || !item.stored_relpath;
    if (missing) {
      const reason = String(item.missing_reason || "").trim();
      const fname = item.filename ? ` (${item.filename})` : "";
      let label = "Медиа не экспортировано";
      if (reason && !reason.toLowerCase().includes("медиа не экспортировано")) {
        label = `Медиа не экспортировано — ${reason}`;
      }
      return `
        <div class="media-missing-badge">
          <svg viewBox="0 0 20 20" width="15" height="15" fill="none" aria-hidden="true">
            <circle cx="10" cy="10" r="8" stroke="currentColor" stroke-width="1.6"/>
            <path d="M10 6v4.8M10 13.8h.01" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>
          </svg>
          <span>${escapeHtml(label)}${escapeHtml(fname)}</span>
        </div>
      `;
    }

    const url = encodeMediaUrl(item.stored_relpath);
    const fname = item.filename || "файл";
    const kind = (item.kind || "document").toLowerCase();

    if (kind === "photo") {
      return `<img class="media-photo" loading="lazy" src="${escapeHtml(url)}" alt="${escapeHtml(fname)}" data-lightbox-src="${escapeHtml(url)}" data-lightbox-caption="${escapeHtml(fname)}">`;
    }

    if (kind === "video") {
      return `<video class="media-video" controls preload="none" src="${escapeHtml(url)}"></video>`;
    }

    if (kind === "round_video") {
      const dur = formatDuration(item.duration_sec);
      return `
        <div class="media-round-wrap" data-round-video="1" title="Нажмите для воспроизведения кружка">
          <video class="media-round-video" playsinline preload="none" src="${escapeHtml(url)}"></video>
          <div class="media-round-play" aria-hidden="true">
            <svg viewBox="0 0 36 36" width="40" height="40" fill="none">
              <circle cx="18" cy="18" r="17" fill="rgba(15,23,42,0.55)"/>
              <polygon points="14,11 26,18 14,25" fill="#fff"/>
            </svg>
          </div>
          ${dur ? `<span class="media-round-badge">${escapeHtml(dur)}</span>` : `<span class="media-round-badge">Кружок</span>`}
        </div>
      `;
    }

    if (kind === "voice" || kind === "audio") {
      const dur = formatDuration(item.duration_sec);
      const label = kind === "voice" ? "Голосовое сообщение" : fname;
      return `
        <div class="media-voice-card">
          <div class="media-voice-icon" aria-hidden="true">
            <svg viewBox="0 0 20 20" width="17" height="17" fill="none">
              <rect x="7" y="3" width="6" height="9" rx="3" stroke="currentColor" stroke-width="1.6"/>
              <path d="M4.5 10a5.5 5.5 0 0 0 11 0M10 15.5V18" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>
            </svg>
          </div>
          <div class="media-voice-body">
            <div class="media-voice-meta">
              <span>${escapeHtml(label)}</span>
              <span>${escapeHtml(dur || formatFileSize(item.size_bytes))}</span>
            </div>
            <audio class="media-audio" controls preload="none" src="${escapeHtml(url)}"></audio>
          </div>
        </div>
      `;
    }

    if (kind === "sticker") {
      const lower = fname.toLowerCase();
      if (lower.endsWith(".webm") || lower.endsWith(".mp4")) {
        return `<video class="media-sticker-img" autoplay loop muted playsinline src="${escapeHtml(url)}"></video>`;
      }
      if (lower.endsWith(".tgs")) {
        const emoji = msgExtra?.sticker_emoji || "✨";
        return `<div class="media-sticker-fallback"><span>${escapeHtml(emoji)}</span><span>Анимированный стикер (${escapeHtml(fname)})</span></div>`;
      }
      return `<img class="media-sticker-img" loading="lazy" src="${escapeHtml(url)}" alt="${escapeHtml(fname)}">`;
    }

    // Документ / контакт / прочее
    const sizeLabel = formatFileSize(item.size_bytes);
    return `
      <a class="media-doc-card" href="${escapeHtml(url)}" download="${escapeHtml(fname)}">
        <div class="media-doc-ico" aria-hidden="true">
          <svg viewBox="0 0 20 20" width="18" height="18" fill="none">
            <path d="M5 3.5A1.5 1.5 0 0 1 6.5 2h4.9L15 5.6V16.5A1.5 1.5 0 0 1 13.5 18h-7A1.5 1.5 0 0 1 5 16.5v-13z" stroke="currentColor" stroke-width="1.6"/>
            <path d="M11 2v4h4" stroke="currentColor" stroke-width="1.6"/>
          </svg>
        </div>
        <div class="media-doc-info">
          <div class="media-doc-name">${escapeHtml(fname)}</div>
          <div class="media-doc-size">${escapeHtml(sizeLabel || "Скачать файл")}</div>
        </div>
      </a>
    `;
  }

  function renderSpecialCard(msg) {
    const extra = msg.extra || {};
    const type = msg.type;

    if (type === "poll" && extra.poll) {
      const poll = extra.poll;
      const question = poll.question || "Опрос";
      const answers = Array.isArray(poll.answers || poll.options) ? (poll.answers || poll.options) : [];
      const totalVoters =
        Number(poll.total_voters) ||
        answers.reduce((acc, a) => acc + Number(a.voters ?? a.votes ?? 0), 0);

      const optsHtml = answers
        .map((opt) => {
          const text = typeof opt === "string" ? opt : (opt.text || opt.label || "");
          const votes = typeof opt === "object" ? Number(opt.voters ?? opt.votes ?? 0) : 0;
          const pct = totalVoters > 0 ? Math.round((votes / totalVoters) * 100) : 0;
          return `
            <div class="poll-option">
              <div class="poll-option-head">
                <span>${escapeHtml(text)}</span>
                <span>${votes > 0 ? `${votes} (${pct}%)` : ""}</span>
              </div>
              <div class="poll-bar-bg"><div class="poll-bar-fill" style="width:${pct}%"></div></div>
            </div>
          `;
        })
        .join("");

      return `
        <div class="poll-card">
          <div class="poll-title">📊 ${escapeHtml(question)}</div>
          ${optsHtml}
          <div class="poll-footer">Всего голосов: ${formatNumber(totalVoters)}${poll.closed ? " • Опрос завершён" : ""}</div>
        </div>
      `;
    }

    if (type === "location") {
      const loc = extra.location || {};
      const lat = loc.latitude ?? loc.lat;
      const lon = loc.longitude ?? loc.lon ?? loc.lng;
      const coords = lat != null && lon != null ? `${lat}, ${lon}` : (loc.label || loc.url || "Геолокация");
      const title = loc.title || loc.address || "Геолокация";
      return `
        <div class="location-card">
          <div class="card-ico-circle" aria-hidden="true">
            <svg viewBox="0 0 20 20" width="18" height="18" fill="none">
              <path d="M10 18s6-5.2 6-10a6 6 0 1 0-12 0c0 4.8 6 10 6 10z" stroke="currentColor" stroke-width="1.6"/>
              <circle cx="10" cy="8" r="2.2" stroke="currentColor" stroke-width="1.6"/>
            </svg>
          </div>
          <div>
            <div class="card-title">${escapeHtml(title)}</div>
            <div class="card-sub">${escapeHtml(coords)}</div>
          </div>
        </div>
      `;
    }

    if (type === "contact") {
      const c = extra.contact || {};
      const fullName = [c.first_name, c.last_name].filter(Boolean).join(" ") || c.name || "Контакт";
      const phone = c.phone_number || c.phone || "";
      return `
        <div class="contact-card">
          <div class="card-ico-circle" aria-hidden="true">
            <svg viewBox="0 0 20 20" width="18" height="18" fill="none">
              <circle cx="10" cy="7" r="3.2" stroke="currentColor" stroke-width="1.6"/>
              <path d="M4 17a6 6 0 0 1 12 0" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>
            </svg>
          </div>
          <div>
            <div class="card-title">${escapeHtml(fullName)}</div>
            ${phone ? `<div class="card-sub">${escapeHtml(phone)}</div>` : ""}
          </div>
        </div>
      `;
    }

    return "";
  }

  function renderMessageElement(msg, prevMsg, isMerged, highlightMsgId) {
    const wrapper = document.createElement("div");

    // Разделитель дат
    const showDateSep = !prevMsg || dateKey(prevMsg.timestamp_utc) !== dateKey(msg.timestamp_utc);
    if (showDateSep) {
      const sep = document.createElement("div");
      sep.className = "date-separator";
      sep.innerHTML = `<span>${escapeHtml(formatDateSeparator(msg.timestamp_utc))}</span>`;
      wrapper.appendChild(sep);
    }

    const type = msg.type || "text";
    if (type === "system" || type === "call") {
      const sys = document.createElement("div");
      sys.className = "msg-system-wrap";
      const icon = type === "call" ? "📞 " : "";
      const txt = msg.text || (type === "call" ? "Звонок" : "Системное событие");
      sys.innerHTML = `<div class="msg-system-pill">${icon}${escapeHtml(txt)} • ${escapeHtml(formatTimeHM(msg.timestamp_utc))}</div>`;
      wrapper.appendChild(sys);
      return wrapper;
    }

    if (type === "deleted") {
      const del = document.createElement("div");
      del.className = "msg-system-wrap";
      const authorPart = msg.author ? `${msg.author}: ` : "";
      const txt = msg.text || "Сообщение удалено";
      del.innerHTML = `<div class="msg-system-pill msg-deleted-pill">${escapeHtml(authorPart + txt)} • ${escapeHtml(formatTimeHM(msg.timestamp_utc))}</div>`;
      wrapper.appendChild(del);
      return wrapper;
    }

    const row = document.createElement("div");
    row.className = "msg-row";

    const bubble = document.createElement("div");
    bubble.className = "msg-bubble";
    bubble.dataset.msgId = String(msg.id);
    if (highlightMsgId != null && Number(msg.id) === Number(highlightMsgId)) {
      bubble.classList.add("msg-highlight");
    }

    let inner = "";

    // Заголовок автора + микробейдж источника в склеенном чате
    const authorName = msg.author || "Без имени";
    const authorColor = colorForName(authorName);
    inner += `
      <div class="msg-header">
        <span class="msg-author" style="color:${authorColor}">${escapeHtml(authorName)}</span>
        ${isMerged ? renderMicroSourceBadge(msg.source) : ""}
      </div>
    `;

    // Пересланное сообщение
    if (msg.forwarded_from) {
      inner += `<div class="msg-forwarded">↪ Переслано от ${escapeHtml(msg.forwarded_from)}</div>`;
    }

    // Цитата ответа (кликабельная!)
    if (msg.reply_preview) {
      const rp = msg.reply_preview;
      const previewTxt = rp.text || "[Медиа]";
      inner += `
        <div class="msg-reply" data-jump-msg-id="${escapeHtml(rp.id)}" title="Перейти к исходному сообщению">
          <span class="msg-reply-author">${escapeHtml(rp.author || "Сообщение")}</span>
          <span class="msg-reply-text">${escapeHtml(previewTxt)}</span>
        </div>
      `;
    } else if (msg.reply_to) {
      inner += `
        <div class="msg-reply">
          <span class="msg-reply-author">Ответ на сообщение #${escapeHtml(msg.reply_to)}</span>
        </div>
      `;
    }

    // Спецкарточки (опрос, геолокация, контакт)
    inner += renderSpecialCard(msg);

    // Медиа-вложения
    if (Array.isArray(msg.media) && msg.media.length > 0) {
      inner += `<div class="msg-media-list">${msg.media.map((m) => renderMediaItem(m, msg.extra)).join("")}</div>`;
    }

    // Текст сообщения с сущностями
    if (msg.text) {
      inner += `<div class="msg-text">${renderFormattedText(msg.text, msg.entities)}</div>`;
    }

    // Реакции
    if (Array.isArray(msg.reactions) && msg.reactions.length > 0) {
      const chips = msg.reactions
        .map((r) => {
          const title = Array.isArray(r.authors) && r.authors.length ? r.authors.join(", ") : "";
          return `<span class="reaction-chip" title="${escapeHtml(title)}"><span>${escapeHtml(r.emoji)}</span><span>${r.count || 1}</span></span>`;
        })
        .join("");
      inner += `<div class="msg-reactions">${chips}</div>`;
    }

    // Время + «изменено»
    const editedHtml = msg.edited ? `<span class="msg-edited">изменено</span>` : "";
    const fullTip = formatFullDateTime(msg.timestamp_utc) + (msg.source_tz ? ` (${msg.source_tz})` : "");
    inner += `
      <div class="msg-footer" title="${escapeHtml(fullTip)}">
        ${editedHtml}
        <span>${escapeHtml(formatTimeHM(msg.timestamp_utc))}</span>
      </div>
    `;

    bubble.innerHTML = inner;
    row.appendChild(bubble);
    wrapper.appendChild(row);
    return wrapper;
  }

  // ==========================================================================
  // ВИРТУАЛЬНЫЙ СКРОЛЛ ЛЕНТЫ (поддержка 500 000+ сообщений без лагов)
  // ==========================================================================

  class VirtualTimeline {
    constructor(viewportEl, spacerEl, itemsEl, floatingDateEl, scrollBottomBtn) {
      this.viewport = viewportEl;
      this.spacer = spacerEl;
      this.itemsEl = itemsEl;
      this.floatingDate = floatingDateEl;
      this.scrollBottomBtn = scrollBottomBtn;

      this.targetId = null;
      this.isMerged = false;
      this.total = 0;
      this.generation = 0;

      this.items = new Map(); // index -> Message
      this.heights = new Map(); // index -> measured px
      this.blockSums = new Float64Array(0);
      this.totalHeight = 0;
      this.inFlightStarts = new Set();
      this.mounted = new Map(); // index -> { el, key }

      this.highlightMsgId = null;
      this.highlightTimer = null;
      this.floatingDateTimer = null;
      this.pinnedToBottom = false;
      this.rafId = null;

      this._bindEvents();
    }

    _bindEvents() {
      this.viewport.addEventListener("scroll", () => {
        const distBottom = this._distanceFromBottom();
        this.pinnedToBottom = distBottom < 24;
        this.scrollBottomBtn.classList.toggle("hidden", distBottom < 320 || this.total === 0);
        this._flashFloatingDate();
        this.scheduleRender();
      });

      this.scrollBottomBtn.addEventListener("click", () => {
        this.scrollToBottom();
      });

      // Перемер высоты после подгрузки картинок
      this.itemsEl.addEventListener(
        "load",
        (e) => {
          if (e.target && e.target.tagName === "IMG") {
            this.scheduleRender();
          }
        },
        true
      );

      // Делегированные клики по спойлерам, ответам, фото-лайтбоксу и кружкам
      this.itemsEl.addEventListener("click", (e) => {
        const spoiler = e.target.closest(".msg-spoiler");
        if (spoiler) {
          spoiler.classList.toggle("revealed");
          return;
        }
        const reply = e.target.closest(".msg-reply[data-jump-msg-id]");
        if (reply && this.targetId) {
          const jumpId = Number(reply.getAttribute("data-jump-msg-id"));
          if (jumpId) {
            this.jumpToMessage(this.targetId, jumpId);
          }
          return;
        }
        const photo = e.target.closest(".media-photo[data-lightbox-src]");
        if (photo) {
          openLightbox(photo.getAttribute("data-lightbox-src"), photo.getAttribute("data-lightbox-caption"));
          return;
        }
        const roundWrap = e.target.closest("[data-round-video]");
        if (roundWrap) {
          const video = roundWrap.querySelector("video");
          if (video) {
            if (video.paused) {
              video.play().catch(() => {});
              roundWrap.classList.add("playing");
            } else {
              video.pause();
              roundWrap.classList.remove("playing");
            }
            video.onended = () => roundWrap.classList.remove("playing");
          }
        }
      });

      window.addEventListener("resize", () => this.scheduleRender());
    }

    _initBlocks(total) {
      this.total = total;
      const numBlocks = Math.ceil(total / BLOCK_SIZE);
      this.blockSums = new Float64Array(numBlocks);
      for (let b = 0; b < numBlocks; b++) {
        const count = Math.min(BLOCK_SIZE, total - b * BLOCK_SIZE);
        this.blockSums[b] = count * DEFAULT_ROW_HEIGHT;
      }
      this.heights.clear();
      this.totalHeight = total * DEFAULT_ROW_HEIGHT;
      this._updateSpacerHeight();
    }

    _getRowHeight(index) {
      return this.heights.get(index) ?? DEFAULT_ROW_HEIGHT;
    }

    _setRowHeight(index, newH) {
      const clamped = Math.max(28, Math.round(newH));
      const oldH = this._getRowHeight(index);
      if (clamped === oldH) return 0;
      const delta = clamped - oldH;
      this.heights.set(index, clamped);
      const b = index >> 8;
      if (b < this.blockSums.length) {
        this.blockSums[b] += delta;
      }
      this.totalHeight += delta;
      return delta;
    }

    _getOffsetForIndex(index) {
      const clamped = Math.max(0, Math.min(this.total, index));
      const fullBlocks = clamped >> 8;
      let sum = 0;
      for (let b = 0; b < fullBlocks; b++) {
        sum += this.blockSums[b];
      }
      const start = fullBlocks << 8;
      for (let i = start; i < clamped; i++) {
        sum += this._getRowHeight(i);
      }
      return sum;
    }

    _findIndexAtOffset(offsetY) {
      if (this.total === 0 || offsetY <= 0) return 0;
      if (offsetY >= this.totalHeight) return Math.max(0, this.total - 1);
      let acc = 0;
      let b = 0;
      while (b < this.blockSums.length && acc + this.blockSums[b] <= offsetY) {
        acc += this.blockSums[b];
        b++;
      }
      let idx = b << 8;
      const limit = Math.min(this.total, idx + BLOCK_SIZE);
      while (idx < limit) {
        const h = this._getRowHeight(idx);
        if (acc + h > offsetY) return idx;
        acc += h;
        idx++;
      }
      return Math.max(0, this.total - 1);
    }

    _domHeight() {
      return Math.min(this.totalHeight, MAX_DOM_HEIGHT);
    }

    _updateSpacerHeight() {
      this.spacer.style.height = `${Math.max(0, Math.round(this._domHeight()))}px`;
    }

    _logicalScrollTop() {
      const vh = this.viewport.clientHeight || 600;
      const domH = this._domHeight();
      if (this.totalHeight <= MAX_DOM_HEIGHT) {
        return this.viewport.scrollTop;
      }
      const maxDomScroll = Math.max(1, domH - vh);
      const maxLogicalScroll = Math.max(0, this.totalHeight - vh);
      return (this.viewport.scrollTop / maxDomScroll) * maxLogicalScroll;
    }

    _setLogicalScrollTop(logicalTop) {
      const vh = this.viewport.clientHeight || 600;
      const maxLogical = Math.max(0, this.totalHeight - vh);
      const clamped = Math.max(0, Math.min(maxLogical, logicalTop));
      if (this.totalHeight <= MAX_DOM_HEIGHT) {
        this.viewport.scrollTop = clamped;
      } else {
        const maxDom = Math.max(0, this._domHeight() - vh);
        this.viewport.scrollTop = maxLogical > 0 ? (clamped / maxLogical) * maxDom : 0;
      }
    }

    _distanceFromBottom() {
      const vh = this.viewport.clientHeight || 600;
      return Math.max(0, this._domHeight() - vh - this.viewport.scrollTop);
    }

    clear() {
      this.generation++;
      this.targetId = null;
      this.total = 0;
      this.items.clear();
      this.heights.clear();
      this.inFlightStarts.clear();
      this.mounted.clear();
      this.itemsEl.innerHTML = "";
      this.spacer.style.height = "0px";
      this.floatingDate.classList.add("hidden");
      this.scrollBottomBtn.classList.add("hidden");
    }

    async loadChat(targetId, chatMeta, aroundMsgId = null) {
      const gen = ++this.generation;
      this.targetId = targetId;
      this.isMerged = chatMeta?.kind === "group";
      this.items.clear();
      this.inFlightStarts.clear();
      this.mounted.clear();
      this.itemsEl.innerHTML = "";
      this.floatingDate.classList.add("hidden");
      this.highlightMsgId = aroundMsgId;

      if (aroundMsgId != null) {
        await this._fetchAround(targetId, aroundMsgId, gen);
        return;
      }

      const approxTotal = Number(chatMeta?.message_count || 0);
      const initialOffset = Math.max(0, approxTotal - PAGE_SIZE);
      try {
        const res = await apiJson(
          `/api/chats/${encodeURIComponent(targetId)}/messages?offset=${initialOffset}&limit=${PAGE_SIZE}`
        );
        if (gen !== this.generation) return;
        this._initBlocks(Number(res.total || 0));
        this._storeBatch(Number(res.offset || 0), res.messages || []);

        // Если реальный total оказался больше, догружаем самую последнюю страницу
        if (this.total > Number(res.offset || 0) + (res.messages || []).length) {
          const tailOffset = Math.max(0, this.total - PAGE_SIZE);
          const tailRes = await apiJson(
            `/api/chats/${encodeURIComponent(targetId)}/messages?offset=${tailOffset}&limit=${PAGE_SIZE}`
          );
          if (gen !== this.generation) return;
          this._storeBatch(Number(tailRes.offset || 0), tailRes.messages || []);
        }

        if (this.total === 0) {
          this.itemsEl.innerHTML = `<div class="chat-list-empty">В этом чате пока нет сообщений.</div>`;
          return;
        }

        this.pinnedToBottom = true;
        this._setLogicalScrollTop(this.totalHeight);
        this.renderNow();
        // Второй проход после измерения фактических высот закрепляет низ ровно
        this._setLogicalScrollTop(this.totalHeight);
        this.renderNow();
      } catch (err) {
        if (gen === this.generation) {
          showToast(err.message || "Не удалось загрузить сообщения", "error");
        }
      }
    }

    async jumpToMessage(targetId, msgId) {
      if (this.targetId !== targetId) {
        const chat = state.chats.find((c) => c.target_id === targetId);
        if (chat) {
          selectChat(targetId, { aroundMsgId: msgId });
          return;
        }
      }
      const gen = ++this.generation;
      this.highlightMsgId = msgId;
      this.pinnedToBottom = false;
      await this._fetchAround(targetId, msgId, gen);
    }

    async _fetchAround(targetId, msgId, gen) {
      try {
        const res = await apiJson(
          `/api/chats/${encodeURIComponent(targetId)}/messages?around=${encodeURIComponent(msgId)}&limit=${PAGE_SIZE}`
        );
        if (gen !== this.generation) return;
        const total = Number(res.total || 0);
        if (this.total !== total) {
          this._initBlocks(total);
        }
        const batchOffset = Number(res.offset || 0);
        this._storeBatch(batchOffset, res.messages || []);
        const hi = res.highlight_index != null ? batchOffset + Number(res.highlight_index) : batchOffset;

        this.mounted.clear();
        this.itemsEl.innerHTML = "";

        const targetOffset = Math.max(0, this._getOffsetForIndex(hi) - (this.viewport.clientHeight || 600) * 0.35);
        this._setLogicalScrollTop(targetOffset);
        this.renderNow();
        // Уточняем позицию после измерения реальных высот
        const refinedOffset = Math.max(0, this._getOffsetForIndex(hi) - (this.viewport.clientHeight || 600) * 0.35);
        this._setLogicalScrollTop(refinedOffset);
        this.renderNow();

        clearTimeout(this.highlightTimer);
        this.highlightTimer = setTimeout(() => {
          this.highlightMsgId = null;
          this.itemsEl.querySelectorAll(".msg-highlight").forEach((el) => el.classList.remove("msg-highlight"));
        }, 3200);
      } catch (err) {
        if (gen === this.generation) {
          showToast(err.message || "Не удалось перейти к сообщению", "error");
        }
      }
    }

    scrollToBottom() {
      this.pinnedToBottom = true;
      this._setLogicalScrollTop(this.totalHeight);
      this.renderNow();
    }

    _storeBatch(offset, messages) {
      for (let i = 0; i < messages.length; i++) {
        this.items.set(offset + i, messages[i]);
      }
      this._evictIfTooMany();
    }

    _evictIfTooMany() {
      if (this.items.size <= MAX_CACHED_ITEMS) return;
      const centerIdx = this._findIndexAtOffset(this._logicalScrollTop() + (this.viewport.clientHeight || 600) / 2);
      const keys = Array.from(this.items.keys()).sort((a, b) => Math.abs(b - centerIdx) - Math.abs(a - centerIdx));
      const toDrop = this.items.size - MAX_CACHED_ITEMS;
      for (let i = 0; i < toDrop; i++) {
        this.items.delete(keys[i]);
      }
    }

    _ensurePagesForRange(startIdx, endIdx) {
      if (!this.targetId || this.total === 0) return;
      const gen = this.generation;
      const missingPageStarts = new Set();

      // Проверяем также индекс startIdx - 1 для точного разделителя дат
      const checkStart = Math.max(0, startIdx - 1);
      for (let idx = checkStart; idx <= endIdx; idx++) {
        if (!this.items.has(idx)) {
          const pageStart = Math.floor(idx / PAGE_SIZE) * PAGE_SIZE;
          if (!this.inFlightStarts.has(pageStart)) {
            missingPageStarts.add(pageStart);
          }
        }
      }

      for (const pageStart of missingPageStarts) {
        this.inFlightStarts.add(pageStart);
        apiJson(
          `/api/chats/${encodeURIComponent(this.targetId)}/messages?offset=${pageStart}&limit=${PAGE_SIZE}`
        )
          .then((res) => {
            if (gen !== this.generation) return;
            this._storeBatch(Number(res.offset || pageStart), res.messages || []);
            this.scheduleRender();
          })
          .catch(() => {})
          .finally(() => {
            this.inFlightStarts.delete(pageStart);
          });
      }
    }

    scheduleRender() {
      if (this.rafId != null) return;
      this.rafId = requestAnimationFrame(() => {
        this.rafId = null;
        this.renderNow();
      });
    }

    renderNow() {
      if (this.total === 0) return;
      const vh = this.viewport.clientHeight || 600;
      const logicalTop = this._logicalScrollTop();
      const firstVis = this._findIndexAtOffset(logicalTop);
      const lastVis = this._findIndexAtOffset(logicalTop + vh);

      const startIdx = Math.max(0, firstVis - OVERSCAN);
      const endIdx = Math.min(this.total - 1, lastVis + OVERSCAN);

      this._ensurePagesForRange(startIdx, endIdx);

      // Удаляем DOM-узлы за пределами окна [startIdx..endIdx]
      for (const [idx, entry] of this.mounted.entries()) {
        if (idx < startIdx || idx > endIdx) {
          entry.el.remove();
          this.mounted.delete(idx);
        }
      }

      const scaled = this.totalHeight > MAX_DOM_HEIGHT;
      const domScrollTop = this.viewport.scrollTop;
      let deltaAboveViewport = 0;

      for (let idx = startIdx; idx <= endIdx; idx++) {
        const msg = this.items.get(idx);
        const prevMsg = idx > 0 ? this.items.get(idx - 1) : null;
        const renderKey = msg
          ? `${msg.id}|${prevMsg ? dateKey(prevMsg.timestamp_utc) : "none"}|${this.highlightMsgId === msg.id ? 1 : 0}`
          : "skeleton";

        let entry = this.mounted.get(idx);
        if (!entry || entry.key !== renderKey) {
          if (entry) {
            entry.el.remove();
          }
          const rowEl = document.createElement("div");
          rowEl.className = "vrow";
          rowEl.dataset.vindex = String(idx);
          if (msg) {
            rowEl.appendChild(renderMessageElement(msg, prevMsg, this.isMerged, this.highlightMsgId));
          } else {
            rowEl.innerHTML = `<div class="msg-skeleton"></div>`;
          }
          this.itemsEl.appendChild(rowEl);
          entry = { el: rowEl, key: renderKey };
          this.mounted.set(idx, entry);
        }

        // Измеряем фактическую высоту загруженного сообщения
        if (msg) {
          const measured = entry.el.offsetHeight;
          if (measured > 0) {
            const delta = this._setRowHeight(idx, measured);
            if (delta !== 0 && idx < firstVis) {
              deltaAboveViewport += delta;
            }
          }
        }
      }

      this._updateSpacerHeight();

      // Компенсируем смещение скролла, если изменилась высота строк выше видимой области
      if (this.pinnedToBottom) {
        this._setLogicalScrollTop(this.totalHeight);
      } else if (deltaAboveViewport !== 0 && !scaled) {
        this.viewport.scrollTop += deltaAboveViewport;
      }

      // Расставляем точные вертикальные координаты для всех смонтированных узлов
      const updatedLogicalTop = this._logicalScrollTop();
      const updatedDomScrollTop = this.viewport.scrollTop;
      const isScaledNow = this.totalHeight > MAX_DOM_HEIGHT;

      for (const [idx, entry] of this.mounted.entries()) {
        const logicalY = this._getOffsetForIndex(idx);
        const visualY = isScaledNow ? updatedDomScrollTop + (logicalY - updatedLogicalTop) : logicalY;
        entry.el.style.transform = `translateY(${Math.round(visualY)}px)`;
      }

      // Обновляем плавающий заголовок даты (показывается при прокрутке и мягко скрывается в покое)
      const topMsg = this.items.get(firstVis);
      if (topMsg) {
        this.floatingDate.textContent = formatDateSeparator(topMsg.timestamp_utc);
      } else {
        this.floatingDate.classList.add("hidden");
      }
    }

    _flashFloatingDate() {
      if (this.total === 0) return;
      this.floatingDate.classList.remove("hidden");
      clearTimeout(this.floatingDateTimer);
      this.floatingDateTimer = setTimeout(() => {
        this.floatingDate.classList.add("hidden");
      }, 1100);
    }
  }

  let timeline = null;

  // ==========================================================================
  // ЗАГРУЗКА СТАТУСА И СПИСКА ЧАТОВ
  // ==========================================================================

  async function refreshAll(preferredTargetId = null) {
    try {
      const [statusData, chatsData] = await Promise.all([
        apiJson("/api/status"),
        apiJson("/api/chats"),
      ]);
      state.status = statusData;
      state.chats = chatsData.chats || [];
      state.rawChats = chatsData.raw_chats || [];

      renderSidebarFooter();
      renderChatList();
      renderImportsHistory();

      const nextTarget =
        preferredTargetId && state.chats.some((c) => c.target_id === preferredTargetId)
          ? preferredTargetId
          : state.activeTargetId && state.chats.some((c) => c.target_id === state.activeTargetId)
            ? state.activeTargetId
            : state.chats.length > 0
              ? state.chats[0].target_id
              : null;

      if (nextTarget) {
        if (nextTarget !== state.activeTargetId || preferredTargetId) {
          await selectChat(nextTarget);
        } else {
          // Обновим заголовок активного чата (число сообщений могло вырасти после импорта)
          state.activeChat = state.chats.find((c) => c.target_id === nextTarget) || null;
          renderChatHeader();
        }
      } else {
        state.activeTargetId = null;
        state.activeChat = null;
        timeline.clear();
        $("chat-view").classList.add("hidden");
        $("welcome-view").classList.remove("hidden");
      }
    } catch (err) {
      showToast(err.message || "Не удалось подключиться к локальному серверу", "error");
    }
  }

  function renderSidebarFooter() {
    if (!state.status) return;
    const st = state.status.stats || {};
    $("sidebar-stats-line").textContent =
      `Чатов: ${formatNumber(st.chats_count)} • Сообщений: ${formatNumber(st.messages_count)} • Медиа: ${formatNumber(st.media_count)}`;
    const dirEl = $("sidebar-datadir");
    dirEl.textContent = state.status.data_dir || "";
    dirEl.title = `Папка хранилища: ${state.status.data_dir || ""}`;
  }

  function renderChatList() {
    const container = $("chat-list");
    const filter = normalizeRu($("chat-filter-input").value);
    const filtered = state.chats.filter((c) => !filter || normalizeRu(c.title).includes(filter));

    if (filtered.length === 0) {
      container.innerHTML =
        state.chats.length === 0
          ? `<div class="chat-list-empty">Пока нет импортированных чатов.<br>Перетащите сюда архив WhatsApp или Telegram.</div>`
          : `<div class="chat-list-empty">Ни один чат не найден по запросу «${escapeHtml($("chat-filter-input").value)}».</div>`;
      return;
    }

    container.innerHTML = filtered
      .map((chat) => {
        const activeCls = chat.target_id === state.activeTargetId ? "active" : "";
        const color = colorForName(chat.title);
        const init = initialsForTitle(chat.title);
        const badges = renderSourceBadges(chat.sources, chat.kind, true);
        const preview = chat.last_preview || "Нет текстового превью";
        return `
          <div class="chat-item ${activeCls}" role="option" aria-selected="${activeCls ? "true" : "false"}" data-target-id="${escapeHtml(chat.target_id)}">
            <div class="avatar avatar-sm" style="background:${color}">${escapeHtml(init)}</div>
            <div class="chat-item-body">
              <div class="chat-item-top">
                <div class="chat-item-title-wrap">
                  <span class="chat-item-title">${escapeHtml(chat.title)}</span>
                  ${badges}
                </div>
                <span class="chat-item-date">${escapeHtml(formatSidebarDate(chat.last_timestamp_utc))}</span>
              </div>
              <div class="chat-item-bottom">
                <span class="chat-item-preview">${escapeHtml(preview)}</span>
                <span class="chat-item-count">${formatNumber(chat.message_count)}</span>
              </div>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function renderChatHeader() {
    const chat = state.activeChat;
    if (!chat) return;
    const avatar = $("active-chat-avatar");
    avatar.textContent = initialsForTitle(chat.title);
    avatar.style.background = colorForName(chat.title);
    $("active-chat-title").textContent = chat.title;
    $("active-chat-badges").innerHTML = renderSourceBadges(chat.sources, chat.kind);

    const parts = [`${formatNumber(chat.message_count)} сообщ.`];
    if (chat.kind === "group") {
      parts.push(`объединено чатов: ${(chat.member_chat_ids || []).length}`);
    }
    $("active-chat-subtitle").textContent = parts.join(" • ");
    $("btn-chat-unmerge").classList.toggle("hidden", chat.kind !== "group");
  }

  async function selectChat(targetId, opts = {}) {
    const chat = state.chats.find((c) => c.target_id === targetId);
    if (!chat) return;
    state.activeTargetId = targetId;
    state.activeChat = chat;

    $("welcome-view").classList.add("hidden");
    $("chat-view").classList.remove("hidden");
    renderChatHeader();
    renderChatList();

    if (state.searchOpen && state.searchScope === "current") {
      loadSearchAuthors();
    }

    await timeline.loadChat(targetId, chat, opts.aroundMsgId ?? null);
  }

  // ==========================================================================
  // ИМПОРТ (DRAG-AND-DROP ФАЙЛОВ/ПАПОК + ПУТЬ НА ДИСКЕ + ПРОГРЕСС + ГАЙДЫ)
  // ==========================================================================

  function openImportModal(tab = "main", highlightGuideKey = null) {
    openModal("modal-import");
    switchImportTab(tab);
    if (highlightGuideKey) {
      highlightGuideCard(highlightGuideKey);
    }
  }

  function switchImportTab(tab) {
    const tabs = ["main", "guide", "history"];
    for (const t of tabs) {
      $(`tab-import-${t}`).classList.toggle("active", t === tab);
      $(`import-pane-${t}`).classList.toggle("hidden", t !== tab);
    }
    if (tab === "history") {
      renderImportsHistory();
    }
  }

  function highlightGuideCard(guideKey) {
    document.querySelectorAll(".guide-card").forEach((card) => {
      const match = guideKey && card.getAttribute("data-guide-card") === guideKey;
      card.classList.toggle("highlighted", Boolean(match));
      if (match) {
        card.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    });
  }

  function renderImportsHistory() {
    const container = $("imports-history-list");
    const list = state.status?.imports || [];
    if (list.length === 0) {
      container.innerHTML = `<div class="muted-note">История импортов пока пуста.</div>`;
      return;
    }
    container.innerHTML = list
      .map((item) => {
        const badge = renderSourceBadges([item.source], "chat");
        return `
          <div class="history-item">
            <div>
              <div>${badge} <strong>${escapeHtml(item.input_name || "Импорт")}</strong></div>
              <div class="muted-note">
                Чатов: ${formatNumber(item.chats_count)} • Добавлено: ${formatNumber(item.added_messages)} • Дублей пропущено: ${formatNumber(item.skipped_duplicates)} • Медиа: ${formatNumber(item.media_saved)}
              </div>
            </div>
            <span class="chat-item-date">${escapeHtml(String(item.imported_at || "").slice(0, 16).replace("T", " "))}</span>
          </div>
        `;
      })
      .join("");
  }

  // Рекурсивное чтение перетащенных файлов и целых папок (Chrome/Edge/Firefox)
  async function collectDroppedEntries(dataTransfer) {
    const results = [];
    const items = Array.from(dataTransfer.items || []);

    async function readDirectoryAll(dirEntry, prefix) {
      const reader = dirEntry.createReader();
      while (true) {
        const batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
        if (!batch || batch.length === 0) break;
        for (const entry of batch) {
          await walkEntry(entry, prefix ? `${prefix}/${dirEntry.name}` : dirEntry.name);
        }
      }
    }

    async function walkEntry(entry, prefix) {
      if (entry.isFile) {
        const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
        const relPath = prefix ? `${prefix}/${entry.name}` : entry.name;
        results.push({ file, relPath });
      } else if (entry.isDirectory) {
        await readDirectoryAll(entry, prefix);
      }
    }

    const entries = items
      .map((item) => (typeof item.webkitGetAsEntry === "function" ? item.webkitGetAsEntry() : null))
      .filter(Boolean);

    if (entries.length > 0) {
      for (const entry of entries) {
        await walkEntry(entry, "");
      }
      return results;
    }

    for (const file of Array.from(dataTransfer.files || [])) {
      results.push({ file, relPath: file.webkitRelativePath || file.name });
    }
    return results;
  }

  function resetImportFeedback() {
    $("import-progress-box").classList.add("hidden");
    $("import-result-box").classList.add("hidden");
    $("import-error-box").classList.add("hidden");
    clearTimeout(state.importPollingTimer);
  }

  async function uploadEntriesForImport(entries) {
    if (!entries || entries.length === 0) return;
    openImportModal("main");
    resetImportFeedback();

    const progressBox = $("import-progress-box");
    const bar = $("import-progress-bar");
    progressBox.classList.remove("hidden");
    bar.classList.add("indeterminate");
    $("import-progress-stage").textContent = "Передача файлов...";
    $("import-progress-count").textContent = `Файлов: ${entries.length}`;
    $("import-progress-msg").textContent = "Потоковая запись на локальный сервер...";

    const fd = new FormData();
    const hint = $("import-source-hint").value;
    if (hint) fd.append("source_hint", hint);
    for (const { file, relPath } of entries) {
      fd.append("paths", relPath || file.name);
      fd.append("files", file, file.name);
    }

    try {
      const res = await apiJson("/api/import/upload", { method: "POST", body: fd });
      pollImportJob(res.job_id);
    } catch (err) {
      showImportError(err.message || "Не удалось загрузить файлы", err.data?.guide_key || "general");
    }
  }

  async function importFromLocalPath() {
    const pathVal = $("input-local-path").value.trim();
    if (!pathVal) {
      showToast("Укажите путь к файлу или папке на диске", "error");
      return;
    }
    resetImportFeedback();
    $("import-progress-box").classList.remove("hidden");
    $("import-progress-bar").classList.add("indeterminate");
    $("import-progress-stage").textContent = "Запуск импорта...";
    $("import-progress-count").textContent = "";
    $("import-progress-msg").textContent = `Чтение ${pathVal}`;

    try {
      const res = await apiJson("/api/import/path", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          path: pathVal,
          source_hint: $("import-source-hint").value || null,
        }),
      });
      pollImportJob(res.job_id);
    } catch (err) {
      showImportError(err.message || "Не удалось импортировать указанный путь", err.data?.guide_key || "general");
    }
  }

  function pollImportJob(jobId) {
    clearTimeout(state.importPollingTimer);
    const stageLabels = {
      starting: "Подготовка...",
      detect: "Определение формата...",
      parse: "Чтение сообщений...",
      parsing: "Чтение сообщений...",
      import: "Сохранение в архив...",
      importing: "Сохранение в архив...",
      media: "Обработка медиа...",
      done: "Завершено",
      error: "Ошибка импорта",
    };

    const tick = async () => {
      try {
        const st = await apiJson(`/api/import/status/${encodeURIComponent(jobId)}`);
        const bar = $("import-progress-bar");
        $("import-progress-stage").textContent = stageLabels[st.stage] || st.stage || "Импорт...";
        $("import-progress-msg").textContent = st.message || "";

        if (st.total && Number(st.total) > 0) {
          const pct = Math.max(2, Math.min(100, Math.round((Number(st.current || 0) / Number(st.total)) * 100)));
          bar.classList.remove("indeterminate");
          bar.style.width = `${pct}%`;
          $("import-progress-count").textContent = `${formatNumber(st.current)} / ${formatNumber(st.total)} (${pct}%)`;
        } else {
          bar.classList.add("indeterminate");
          $("import-progress-count").textContent = st.current ? `Обработано: ${formatNumber(st.current)}` : "";
        }

        if (st.done) {
          if (st.error) {
            showImportError(st.error, st.guide_key || "general");
            return;
          }
          bar.classList.remove("indeterminate");
          bar.style.width = "100%";
          showImportSuccess(st.result || {}, st.message);
          const firstId = Array.isArray(st.result?.chat_ids) && st.result.chat_ids.length > 0
            ? `c:${st.result.chat_ids[0]}`
            : null;
          await refreshAll(firstId);
          return;
        }
        state.importPollingTimer = setTimeout(tick, 320);
      } catch (err) {
        showImportError(err.message || "Потеряна связь с задачей импорта", "general");
      }
    };
    tick();
  }

  function showImportSuccess(result, summaryMessage) {
    const box = $("import-result-box");
    const added = formatNumber(result.added ?? 0);
    const dups = formatNumber(result.duplicates ?? 0);
    const media = formatNumber(result.media_saved ?? 0);
    const chatsN = formatNumber(result.chats ?? 0);
    const warnings = Array.isArray(result.warnings) ? result.warnings : [];

    const warnHtml =
      warnings.length > 0
        ? `<details class="mt-12"><summary>Предупреждения (${warnings.length})</summary><ul>${warnings
            .slice(0, 20)
            .map((w) => `<li>${escapeHtml(typeof w === "string" ? w : w.message || JSON.stringify(w))}</li>`)
            .join("")}</ul></details>`
        : "";

    box.innerHTML = `
      <div><strong>${escapeHtml(summaryMessage || `Добавлено ${added} сообщений, пропущено ${dups} дублей`)}</strong></div>
      <div class="muted-note">Чатов: ${chatsN} • Новых сообщений: ${added} • Пропущено дублей: ${dups} • Сохранено медиа: ${media}</div>
      ${warnHtml}
      <div class="mt-12">
        <button id="btn-import-done-close" class="btn btn-primary btn-sm" type="button">Перейти к чатам</button>
      </div>
    `;
    box.classList.remove("hidden");
    const closeBtn = $("btn-import-done-close");
    if (closeBtn) {
      closeBtn.addEventListener("click", () => closeModal("modal-import"));
    }
    showToast(`Импорт завершён: +${added} сообщений`, "success");
  }

  function showImportError(message, guideKey) {
    $("import-progress-box").classList.add("hidden");
    const box = $("import-error-box");
    const guideBtnLabel =
      guideKey === "whatsapp"
        ? "Показать инструкцию для WhatsApp"
        : guideKey === "telegram"
          ? "Показать инструкцию для Telegram"
          : "Показать инструкцию по экспорту";

    box.innerHTML = `
      <div class="import-error-title">Не удалось распознать экспорт</div>
      <div>${escapeHtml(message)}</div>
      <div class="mt-12">
        <button id="btn-error-open-guide" class="btn btn-soft btn-sm" type="button">${escapeHtml(guideBtnLabel)}</button>
      </div>
    `;
    box.classList.remove("hidden");
    const btn = $("btn-error-open-guide");
    if (btn) {
      btn.addEventListener("click", () => {
        switchImportTab("guide");
        highlightGuideCard(guideKey);
      });
    }
  }

  function initDragAndDrop() {
    const overlay = $("drop-overlay");

    window.addEventListener("dragenter", (e) => {
      if (!e.dataTransfer || !Array.from(e.dataTransfer.types || []).includes("Files")) return;
      e.preventDefault();
      state.dragDepth++;
      overlay.classList.remove("hidden");
    });

    window.addEventListener("dragover", (e) => {
      if (!e.dataTransfer || !Array.from(e.dataTransfer.types || []).includes("Files")) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
    });

    window.addEventListener("dragleave", (e) => {
      if (state.dragDepth > 0) {
        state.dragDepth--;
        if (state.dragDepth === 0) {
          overlay.classList.add("hidden");
        }
      }
    });

    window.addEventListener("drop", async (e) => {
      e.preventDefault();
      state.dragDepth = 0;
      overlay.classList.add("hidden");
      if (!e.dataTransfer) return;
      const entries = await collectDroppedEntries(e.dataTransfer);
      if (entries.length > 0) {
        uploadEntriesForImport(entries);
      }
    });

    const dz = $("import-dropzone");
    dz.addEventListener("dragover", (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", () => dz.classList.remove("dragover"));

    $("input-import-files").addEventListener("change", (e) => {
      const files = Array.from(e.target.files || []).map((f) => ({ file: f, relPath: f.name }));
      e.target.value = "";
      uploadEntriesForImport(files);
    });

    $("input-import-folder").addEventListener("change", (e) => {
      const files = Array.from(e.target.files || []).map((f) => ({
        file: f,
        relPath: f.webkitRelativePath || f.name,
      }));
      e.target.value = "";
      uploadEntriesForImport(files);
    });

    $("btn-import-local-path").addEventListener("click", importFromLocalPath);
    $("input-local-path").addEventListener("keydown", (e) => {
      if (e.key === "Enter") importFromLocalPath();
    });

    $("tab-import-main").addEventListener("click", () => switchImportTab("main"));
    $("tab-import-guide").addEventListener("click", () => switchImportTab("guide"));
    $("tab-import-history").addEventListener("click", () => switchImportTab("history"));
  }

  // ==========================================================================
  // ПОИСК (ПАНЕЛЬ СПРАВА + ФИЛЬТРЫ + ПОДСВЕТКА + ПЕРЕХОД В КОНТЕКСТ)
  // ==========================================================================

  function setSearchDrawerOpen(open) {
    state.searchOpen = open;
    $("search-drawer").classList.toggle("hidden", !open);
  }

  function openSearchDrawer(scope = "current") {
    const effectiveScope = scope === "current" && state.activeTargetId ? "current" : "all";
    state.searchScope = effectiveScope;
    $("scope-current").classList.toggle("active", effectiveScope === "current");
    $("scope-all").classList.toggle("active", effectiveScope === "all");
    $("scope-current").disabled = !state.activeTargetId;

    setSearchDrawerOpen(true);
    loadSearchAuthors();
    $("search-query-input").focus();
  }

  async function loadSearchAuthors() {
    const select = $("search-author-select");
    const prev = select.value;
    try {
      const url =
        state.searchScope === "current" && state.activeTargetId
          ? `/api/chats/${encodeURIComponent(state.activeTargetId)}/authors`
          : "/api/authors";
      const data = await apiJson(url);
      const counts = new Map();
      for (const a of data.authors || []) {
        const name = a.canonical_author || a.author;
        if (!name) continue;
        counts.set(name, (counts.get(name) || 0) + Number(a.count || 0));
      }
      const opts = [`<option value="">Все авторы</option>`];
      for (const [name, cnt] of counts.entries()) {
        opts.push(`<option value="${escapeHtml(name)}">${escapeHtml(name)} (${formatNumber(cnt)})</option>`);
      }
      select.innerHTML = opts.join("");
      if (counts.has(prev)) select.value = prev;
    } catch {
      select.innerHTML = `<option value="">Все авторы</option>`;
    }
  }

  async function runSearch(append = false) {
    if (state.searchAbort) {
      state.searchAbort.abort();
    }
    const ctrl = new AbortController();
    state.searchAbort = ctrl;

    const q = $("search-query-input").value.trim();
    const author = $("search-author-select").value;
    const dateFrom = $("search-date-from").value;
    const dateTo = $("search-date-to").value;
    const type = state.searchFilterType;
    const targetId = state.searchScope === "current" ? state.activeTargetId : null;

    if (!append) {
      state.searchOffset = 0;
    }

    const params = new URLSearchParams();
    if (q) params.set("q", q);
    if (targetId) params.set("target_id", targetId);
    if (author) params.set("author", author);
    if (dateFrom) params.set("date_from", dateFrom);
    if (dateTo) params.set("date_to", dateTo);
    if (type) params.set("type", type);
    params.set("offset", String(state.searchOffset));
    params.set("limit", "40");

    $("search-meta").textContent = "Поиск...";
    try {
      const res = await apiJson(`/api/search?${params.toString()}`, { signal: ctrl.signal });
      state.searchTotal = Number(res.total || 0);
      const items = res.items || [];
      const container = $("search-results");

      if (!append) {
        container.innerHTML = "";
      }

      $("search-meta").textContent = `Найдено сообщений: ${formatNumber(state.searchTotal)}`;

      if (items.length === 0 && !append) {
        container.innerHTML = `<div class="chat-list-empty">По вашему запросу ничего не найдено.</div>`;
      } else {
        const frag = document.createDocumentFragment();
        for (const item of items) {
          const card = document.createElement("div");
          card.className = "search-result-item";
          const terms = item.match_terms && item.match_terms.length ? item.match_terms : (q ? q.split(/\s+/) : []);
          const snippetHtml = highlightSearchSnippet(item.snippet || item.text || "[Медиа]", terms);
          card.innerHTML = `
            <div class="sr-head">
              <div class="sr-chat">${renderMicroSourceBadge(item.source)} <span>${escapeHtml(item.chat_title || "")}</span></div>
              <span class="sr-date">${escapeHtml(formatFullDateTime(item.timestamp_utc))}</span>
            </div>
            <div class="sr-author">${escapeHtml(item.author || "Система")}</div>
            <div class="sr-snippet">${snippetHtml}</div>
          `;
          card.addEventListener("click", () => {
            timeline.jumpToMessage(item.target_id, item.msg_id);
          });
          frag.appendChild(card);
        }
        container.appendChild(frag);
      }

      state.searchOffset += items.length;
      $("search-more-wrap").classList.toggle("hidden", state.searchOffset >= state.searchTotal);
    } catch (err) {
      if (err.name === "AbortError") return;
      $("search-meta").textContent = err.message || "Ошибка поиска";
    }
  }

  function initSearch() {
    let debounceTimer = null;
    const triggerDebounced = () => {
      clearTimeout(debounceTimer);
      debounceTimer = setTimeout(() => runSearch(false), 260);
    };

    $("btn-close-search").addEventListener("click", () => setSearchDrawerOpen(false));
    $("btn-chat-search").addEventListener("click", () => openSearchDrawer("current"));
    $("btn-global-search").addEventListener("click", () => openSearchDrawer("all"));
    $("btn-run-search").addEventListener("click", () => runSearch(false));
    $("search-query-input").addEventListener("input", triggerDebounced);
    $("search-query-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") runSearch(false);
    });
    $("search-author-select").addEventListener("change", () => runSearch(false));
    $("search-date-from").addEventListener("change", () => runSearch(false));
    $("search-date-to").addEventListener("change", () => runSearch(false));
    $("btn-search-more").addEventListener("click", () => runSearch(true));

    $("scope-current").addEventListener("click", () => {
      if (!state.activeTargetId) return;
      state.searchScope = "current";
      $("scope-current").classList.add("active");
      $("scope-all").classList.remove("active");
      loadSearchAuthors().then(() => runSearch(false));
    });

    $("scope-all").addEventListener("click", () => {
      state.searchScope = "all";
      $("scope-all").classList.add("active");
      $("scope-current").classList.remove("active");
      loadSearchAuthors().then(() => runSearch(false));
    });

    $("search-type-pills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill[data-type]");
      if (!btn) return;
      state.searchFilterType = btn.getAttribute("data-type") || "";
      $("search-type-pills").querySelectorAll(".pill").forEach((p) => p.classList.toggle("active", p === btn));
      runSearch(false);
    });
  }

  // ==========================================================================
  // СКЛЕЙКА ЧАТОВ (ПРЕДЛОЖЕНИЯ + СОПОСТАВЛЕНИЕ АВТОРОВ + РАЗЪЕДИНЕНИЕ)
  // ==========================================================================

  async function openMergeModal() {
    openModal("modal-merge");
    state.mergeSelectedIds.clear();
    $("merge-title-input").value = "";
    $("merge-authors-section").classList.add("hidden");
    $("btn-submit-merge").disabled = true;

    renderMergeChatsList();
    renderExistingMergedGroups();

    const sugBox = $("merge-suggestions");
    sugBox.innerHTML = `<div class="muted-note">Поиск похожих чатов...</div>`;
    try {
      const data = await apiJson("/api/merge/suggestions");
      const suggestions = data.suggestions || [];
      if (suggestions.length === 0) {
        sugBox.innerHTML = `<div class="muted-note">Автоматических совпадений пока нет — вы можете выбрать любые 2+ чата вручную ниже.</div>`;
      } else {
        sugBox.innerHTML = "";
        for (const sug of suggestions) {
          const card = document.createElement("div");
          card.className = "suggestion-card";
          const pct = Math.round(Number(sug.score || 0) * 100);
          const chatNames = (sug.chats || [])
            .map((c) => `${c.source === "whatsapp" ? "WA" : "TG"}: ${c.title}`)
            .join(" + ");
          card.innerHTML = `
            <div class="suggestion-info">
              <div class="suggestion-title">${escapeHtml(sug.suggested_title)} (${pct}%)</div>
              <div class="suggestion-sub">${escapeHtml(chatNames)} • ${escapeHtml(sug.reason || "Похожие названия/участники")}</div>
            </div>
            <button class="btn btn-primary btn-sm" type="button">Выбрать</button>
          `;
          card.querySelector("button").addEventListener("click", () => applyMergeSuggestion(sug));
          sugBox.appendChild(card);
        }
      }
    } catch (err) {
      sugBox.innerHTML = `<div class="muted-note">${escapeHtml(err.message)}</div>`;
    }
  }

  function applyMergeSuggestion(sug) {
    state.mergeSelectedIds = new Set((sug.chat_ids || []).map(Number));
    $("merge-title-input").value = sug.suggested_title || "";
    renderMergeChatsList();
    updateMergeSelection();
  }

  function renderMergeChatsList() {
    const container = $("merge-chats-list");
    const raw = state.rawChats || [];
    if (raw.length === 0) {
      container.innerHTML = `<div class="muted-note">Сначала импортируйте хотя бы два чата.</div>`;
      return;
    }
    container.innerHTML = raw
      .map((c) => {
        const checked = state.mergeSelectedIds.has(Number(c.id)) ? "checked" : "";
        const mergedNote = c.merged_group_id ? " (в группе)" : "";
        return `
          <label class="merge-chat-check">
            <input type="checkbox" value="${c.id}" ${checked}>
            ${renderMicroSourceBadge(c.source)}
            <span>${escapeHtml(c.title)}${escapeHtml(mergedNote)}</span>
          </label>
        `;
      })
      .join("");

    container.querySelectorAll("input[type='checkbox']").forEach((cb) => {
      cb.addEventListener("change", () => {
        const id = Number(cb.value);
        if (cb.checked) state.mergeSelectedIds.add(id);
        else state.mergeSelectedIds.delete(id);
        updateMergeSelection();
      });
    });
  }

  async function updateMergeSelection() {
    const ids = Array.from(state.mergeSelectedIds);
    const titleInput = $("merge-title-input");
    if (ids.length >= 2 && !titleInput.value.trim()) {
      const first = state.rawChats.find((c) => Number(c.id) === ids[0]);
      if (first) titleInput.value = first.title;
    }
    $("btn-submit-merge").disabled = ids.length < 2;

    const section = $("merge-authors-section");
    if (ids.length < 2) {
      section.classList.add("hidden");
      return;
    }

    try {
      const lists = await Promise.all(
        ids.map((id) => apiJson(`/api/chats/${encodeURIComponent(`c:${id}`)}/authors`))
      );
      const rows = [];
      const seenKey = new Set();
      const allNames = new Set();
      const normMap = new Map();

      for (const res of lists) {
        for (const a of res.authors || []) {
          if (!a.author) continue;
          const key = `${a.source}|${a.author}`;
          if (seenKey.has(key)) continue;
          seenKey.add(key);
          allNames.add(a.author);
          const norm = normalizeRu(a.author);
          if (!normMap.has(norm)) normMap.set(norm, a.author);
          rows.push({
            source: a.source,
            original_author: a.author,
            count: a.count || 0,
            canonical_author: normMap.get(norm) || a.author,
          });
        }
      }

      state.mergeAuthors = rows;
      $("merge-author-datalist").innerHTML = Array.from(allNames)
        .map((n) => `<option value="${escapeHtml(n)}"></option>`)
        .join("");

      const tbody = $("merge-authors-tbody");
      tbody.innerHTML = rows
        .map(
          (r, idx) => `
            <tr>
              <td>${renderMicroSourceBadge(r.source)}</td>
              <td>${escapeHtml(r.original_author)}</td>
              <td>${formatNumber(r.count)}</td>
              <td>
                <input type="text" list="merge-author-datalist" data-author-row="${idx}" value="${escapeHtml(r.canonical_author)}">
              </td>
            </tr>
          `
        )
        .join("");

      tbody.querySelectorAll("input[data-author-row]").forEach((inp) => {
        inp.addEventListener("input", () => {
          const i = Number(inp.getAttribute("data-author-row"));
          if (state.mergeAuthors[i]) {
            state.mergeAuthors[i].canonical_author = inp.value;
          }
        });
      });

      section.classList.toggle("hidden", rows.length === 0);
    } catch {
      section.classList.add("hidden");
    }
  }

  function renderExistingMergedGroups() {
    const container = $("merge-existing-groups");
    const groups = state.chats.filter((c) => c.kind === "group");
    if (groups.length === 0) {
      container.innerHTML = `<div class="muted-note">Пока нет объединённых чатов.</div>`;
      return;
    }
    container.innerHTML = "";
    for (const g of groups) {
      const row = document.createElement("div");
      row.className = "merged-group-row";
      row.innerHTML = `
        <div>
          <strong>${escapeHtml(g.title)}</strong> ${renderSourceBadges(g.sources, "group")}
          <div class="muted-note">Сообщений: ${formatNumber(g.message_count)} • Чатов в группе: ${(g.member_chat_ids || []).length}</div>
        </div>
        <button class="btn btn-danger-soft btn-sm" type="button">Разъединить</button>
      `;
      row.querySelector("button").addEventListener("click", () => handleUnmergeGroup(g.id, g.title));
      container.appendChild(row);
    }
  }

  async function submitMerge() {
    const chatIds = Array.from(state.mergeSelectedIds);
    const title = $("merge-title-input").value.trim();
    if (chatIds.length < 2) {
      showToast("Выберите минимум два чата", "error");
      return;
    }
    if (!title) {
      showToast("Введите название объединённого чата", "error");
      return;
    }
    const authorMapping = state.mergeAuthors
      .filter((r) => r.canonical_author && r.canonical_author.trim())
      .map((r) => ({
        source: r.source,
        original_author: r.original_author,
        canonical_author: r.canonical_author.trim(),
      }));

    try {
      const res = await apiJson("/api/merge", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chat_ids: chatIds, title, author_mapping: authorMapping }),
      });
      closeModal("modal-merge");
      showToast(`Чат «${title}» успешно объединён`, "success");
      await refreshAll(res.target_id);
    } catch (err) {
      showToast(err.message || "Не удалось объединить чаты", "error");
    }
  }

  async function handleUnmergeGroup(groupId, title) {
    if (!confirm(`Разъединить объединённый чат «${title}» обратно на исходные чаты?`)) return;
    try {
      await apiJson(`/api/merge/${encodeURIComponent(groupId)}`, { method: "DELETE" });
      showToast("Чаты разъединены", "success");
      await refreshAll();
      if (!$("modal-merge").classList.contains("hidden")) {
        openMergeModal();
      }
    } catch (err) {
      showToast(err.message || "Не удалось разъединить группу", "error");
    }
  }

  // ==========================================================================
  // СТАТИСТИКА (SVG-ГРАФИКИ БЕЗ ВНЕШНИХ БИБЛИОТЕК)
  // ==========================================================================

  function buildHorizontalBarSvg(items, labelKey, valueKey) {
    if (!items || items.length === 0) return `<div class="muted-note">Нет данных</div>`;
    const top = items.slice(0, 10);
    const maxVal = Math.max(1, ...top.map((i) => Number(i[valueKey] || 0)));
    const rowH = 28;
    const h = top.length * rowH + 10;
    const rows = top
      .map((item, idx) => {
        const y = idx * rowH + 6;
        const val = Number(item[valueKey] || 0);
        const w = Math.max(4, Math.round((val / maxVal) * 320));
        const label = String(item[labelKey] || "—").slice(0, 24);
        const color = colorForName(label);
        return `
          <text x="4" y="${y + 15}" class="svg-text-sm">${escapeHtml(label)}</text>
          <rect x="170" y="${y + 3}" width="${w}" height="16" rx="5" fill="${color}" opacity="0.88"/>
          <text x="${176 + w}" y="${y + 15}" class="svg-text-xs">${formatNumber(val)}</text>
        `;
      })
      .join("");
    return `<svg class="stats-svg" viewBox="0 0 560 ${h}" fill="none">${rows}</svg>`;
  }

  function buildVerticalBarsSvg(entries, height = 140) {
    if (!entries || entries.length === 0) return `<div class="muted-note">Нет данных</div>`;
    const w = 560;
    const padX = 14;
    const padBottom = 22;
    const plotH = height - padBottom - 12;
    const maxVal = Math.max(1, ...entries.map((e) => Number(e.value || 0)));
    const step = (w - padX * 2) / entries.length;
    const barW = Math.max(2, step - 2);

    const bars = entries
      .map((e, i) => {
        const v = Number(e.value || 0);
        const bh = Math.max(1, Math.round((v / maxVal) * plotH));
        const x = padX + i * step;
        const y = 10 + (plotH - bh);
        const showTick = entries.length <= 24 ? (i % 3 === 0 || i === entries.length - 1) : (i === 0 || i === Math.floor(entries.length / 2) || i === entries.length - 1);
        const tick = showTick
          ? `<text x="${x + barW / 2}" y="${height - 5}" text-anchor="middle" class="svg-text-xs">${escapeHtml(e.label)}</text>`
          : "";
        return `
          <rect x="${x.toFixed(1)}" y="${y}" width="${barW.toFixed(1)}" height="${bh}" rx="2" fill="var(--accent)" opacity="0.85">
            <title>${escapeHtml(e.label)}: ${formatNumber(v)}</title>
          </rect>
          ${tick}
        `;
      })
      .join("");
    return `<svg class="stats-svg" viewBox="0 0 ${w} ${height}" fill="none">${bars}</svg>`;
  }

  async function openStatsModal() {
    if (!state.activeTargetId) return;
    openModal("modal-stats");
    const body = $("stats-modal-body");
    $("stats-modal-title").textContent = `Статистика: ${state.activeChat?.title || ""}`;
    body.innerHTML = `<div class="muted-note">Подсчёт статистики...</div>`;

    try {
      const st = await apiJson(`/api/chats/${encodeURIComponent(state.activeTargetId)}/stats`);

      const totalMsgs = st.total_messages ?? st.messages_count ?? 0;
      const mediaKindsSum = st.by_media_kind && typeof st.by_media_kind === "object"
        ? Object.values(st.by_media_kind).reduce((acc, v) => acc + Number(v || 0), 0)
        : 0;
      const totalMedia = st.media_count ?? st.total_media ?? mediaKindsSum;
      const activeDays = st.active_days ?? (Array.isArray(st.by_day) ? st.by_day.length : 0);
      const dateSpan = st.first_date && st.last_date
        ? `<div class="muted-note">Период переписки: ${escapeHtml(String(st.first_date).slice(0, 10))} — ${escapeHtml(String(st.last_date).slice(0, 10))}</div>`
        : "";
      const authorsRaw = st.by_author || st.authors || [];
      const authorsList = Array.isArray(authorsRaw)
        ? authorsRaw.map((a) => ({ name: a.author || a.name, count: a.count ?? a.messages ?? 0 }))
        : Object.entries(authorsRaw).map(([name, count]) => ({ name, count }));

      const dailyRaw = st.by_day || st.daily || st.activity_by_day || [];
      const dailyEntries = Array.isArray(dailyRaw)
        ? dailyRaw.slice(-60).map((d) => ({ label: d.date || d.day || "", value: d.count ?? d.messages ?? 0 }))
        : Object.entries(dailyRaw)
            .slice(-60)
            .map(([label, value]) => ({ label, value }));

      const hourlyRaw = st.by_hour || st.hourly || st.activity_by_hour || [];
      let hourlyEntries = [];
      if (Array.isArray(hourlyRaw)) {
        hourlyEntries = hourlyRaw.map((v, idx) =>
          typeof v === "object"
            ? { label: String(v.hour ?? idx).padStart(2, "0"), value: v.count ?? v.messages ?? 0 }
            : { label: String(idx).padStart(2, "0"), value: Number(v || 0) }
        );
      } else if (hourlyRaw && typeof hourlyRaw === "object") {
        hourlyEntries = Array.from({ length: 24 }, (_, h) => ({
          label: String(h).padStart(2, "0"),
          value: Number(hourlyRaw[h] ?? hourlyRaw[String(h)] ?? 0),
        }));
      }

      const wordsRaw = st.top_words || [];
      const wordsHtml =
        wordsRaw.length > 0
          ? `<div class="word-cloud">${wordsRaw
              .slice(0, 30)
              .map((w) => {
                const word = Array.isArray(w) ? w[0] : (w.word || w.term || "");
                const cnt = Array.isArray(w) ? w[1] : (w.count || 0);
                return `<span class="word-pill">${escapeHtml(word)}<span>${formatNumber(cnt)}</span></span>`;
              })
              .join("")}</div>`
          : `<div class="muted-note">Недостаточно текста для подсчёта частых слов.</div>`;

      body.innerHTML = `
        ${dateSpan}
        <div class="stats-kpis">
          <div class="kpi-tile"><div class="kpi-val">${formatNumber(totalMsgs)}</div><div class="kpi-label">Всего сообщений</div></div>
          <div class="kpi-tile"><div class="kpi-val">${formatNumber(authorsList.length)}</div><div class="kpi-label">Участников</div></div>
          <div class="kpi-tile"><div class="kpi-val">${formatNumber(totalMedia)}</div><div class="kpi-label">Медиафайлов</div></div>
          <div class="kpi-tile"><div class="kpi-val">${formatNumber(activeDays)}</div><div class="kpi-label">Дней переписки</div></div>
        </div>
        <div class="stats-chart-card">
          <h4>Сообщения по авторам</h4>
          ${buildHorizontalBarSvg(authorsList, "name", "count")}
        </div>
        <div class="stats-chart-card">
          <h4>Активность по дням (последние 60 активных дней)</h4>
          ${buildVerticalBarsSvg(dailyEntries)}
        </div>
        <div class="stats-chart-card">
          <h4>Активность по часам суток (00–23)</h4>
          ${buildVerticalBarsSvg(hourlyEntries)}
        </div>
        <div class="stats-chart-card">
          <h4>Частые слова</h4>
          ${wordsHtml}
        </div>
      `;
    } catch (err) {
      body.innerHTML = `
        <div class="export-status ${err.status === 501 ? "" : "error"}">
          ${escapeHtml(err.message || "Не удалось загрузить статистику.")}
        </div>
      `;
    }
  }

  // ==========================================================================
  // ЭКСПОРТ (ПОРТАТИВНЫЙ ОФЛАЙН-АРХИВ + PDF / TXT / CSV)
  // ==========================================================================

  function openExportModal(preferCurrent = false) {
    openModal("modal-export");
    $("export-portable-status").classList.add("hidden");
    $("export-single-status").classList.add("hidden");

    const hasActive = Boolean(state.activeTargetId && state.activeChat);
    $("export-scope-current-wrap").classList.toggle("hidden", !hasActive);
    $("export-single-section").classList.toggle("hidden", !hasActive);
    $("export-current-chat-name").textContent = state.activeChat?.title || "—";

    const scopeVal = preferCurrent && hasActive ? "current" : "all";
    const radio = document.querySelector(`input[name="export-scope"][value="${scopeVal}"]`);
    if (radio) radio.checked = true;
  }

  async function runPortableExport() {
    const statusEl = $("export-portable-status");
    const btn = $("btn-export-portable");
    const scope = document.querySelector('input[name="export-scope"]:checked')?.value || "all";
    const outputDir = $("export-output-dir").value.trim() || null;
    const targetIds = scope === "current" && state.activeTargetId ? [state.activeTargetId] : null;

    btn.disabled = true;
    statusEl.className = "export-status";
    statusEl.textContent = "Формирование портативного офлайн-архива...";
    statusEl.classList.remove("hidden");

    try {
      const res = await apiJson("/api/export/portable", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          target_ids: targetIds,
          as_zip: !outputDir,
          output_dir: outputDir,
        }),
      });
      statusEl.className = "export-status ok";
      if (res.download_url) {
        statusEl.innerHTML = `Архив готов! <a class="msg-link" href="${escapeHtml(res.download_url)}" download="${escapeHtml(res.filename || "archive.zip")}">Скачать ${escapeHtml(res.filename || "archive.zip")}</a>`;
        const a = document.createElement("a");
        a.href = res.download_url;
        a.download = res.filename || "archive.zip";
        document.body.appendChild(a);
        a.click();
        a.remove();
      } else {
        statusEl.textContent = `Портативный архив сохранён: ${res.path || outputDir}`;
      }
      showToast("Портативный архив создан", "success");
    } catch (err) {
      statusEl.className = "export-status error";
      statusEl.textContent = err.message || "Не удалось создать архив";
    } finally {
      btn.disabled = false;
    }
  }

  async function runSingleChatExport(format) {
    if (!state.activeTargetId) return;
    const statusEl = $("export-single-status");
    statusEl.className = "export-status";
    statusEl.textContent = `Подготовка файла ${format.toUpperCase()}...`;
    statusEl.classList.remove("hidden");

    const url = `/api/export/chat/${encodeURIComponent(state.activeTargetId)}?format=${encodeURIComponent(format)}`;
    try {
      const res = await fetch(url);
      if (!res.ok) {
        let msg = `Ошибка экспорта (${res.status})`;
        try {
          const data = await res.json();
          if (data?.error) msg = data.error;
        } catch {}
        statusEl.className = "export-status error";
        statusEl.textContent = msg;
        return;
      }
      const blob = await res.blob();
      const blobUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = blobUrl;
      a.download = `${state.activeChat?.title || "chat"}.${format}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(blobUrl), 10000);
      statusEl.className = "export-status ok";
      statusEl.textContent = `Файл ${format.toUpperCase()} готов и сохранён.`;
    } catch (err) {
      statusEl.className = "export-status error";
      statusEl.textContent = err.message || "Ошибка при скачивании файла";
    }
  }

  // --- Lightbox ---
  function openLightbox(src, caption) {
    $("lightbox-img").src = src;
    $("lightbox-caption").textContent = caption || "Изображение";
    const dl = $("lightbox-download");
    dl.href = src;
    dl.setAttribute("download", caption || "image");
    openModal("modal-lightbox");
  }

  // ==========================================================================
  // ЗАГРУЗКА С ТЕЛЕФОНА ПО WI-FI (QR-КОД И ЖИВОЙ СТАТУС)
  // ==========================================================================

  function formatCountdownMMSS(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds || 0)));
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  function renderPhoneQrSvg(svgText) {
    const container = $("phone-qr-container");
    const raw = typeof svgText === "string" ? svgText.trim() : "";
    if (!raw || !raw.startsWith("<svg")) {
      state.phoneLastQrSvg = null;
      container.innerHTML = `<div class="phone-qr-placeholder">Нажмите «Включить приём», чтобы показать QR-код</div>`;
      return;
    }
    if (raw === state.phoneLastQrSvg && container.querySelector("svg")) {
      return;
    }
    try {
      const parsed = new DOMParser().parseFromString(raw, "image/svg+xml");
      const svgEl = parsed.documentElement;
      if (
        !svgEl ||
        svgEl.tagName.toLowerCase() !== "svg" ||
        parsed.querySelector("parsererror") ||
        parsed.querySelector("script")
      ) {
        state.phoneLastQrSvg = null;
        container.innerHTML = `<div class="phone-qr-placeholder">Не удалось отобразить QR-код</div>`;
        return;
      }
      container.replaceChildren(document.importNode(svgEl, true));
      state.phoneLastQrSvg = raw;
    } catch {
      state.phoneLastQrSvg = null;
      container.innerHTML = `<div class="phone-qr-placeholder">Не удалось отобразить QR-код</div>`;
    }
  }

  function updatePhoneCountdownUi() {
    const mmss = formatCountdownMMSS(state.phoneExpiresIn);
    $("phone-countdown").textContent = `Осталось ${mmss}`;
    $("phone-pill-text").textContent = `Приём с телефона активен • ${mmss}`;
  }

  function stopPhoneTimers() {
    clearTimeout(state.phonePollTimer);
    state.phonePollTimer = null;
    clearInterval(state.phoneCountdownTimer);
    state.phoneCountdownTimer = null;
  }

  function schedulePhonePolling() {
    clearTimeout(state.phonePollTimer);
    if (!state.phoneStatus?.active) return;
    const modalOpen = !$("modal-phone").classList.contains("hidden");
    const delay = modalOpen ? 1200 : 2500;
    state.phonePollTimer = setTimeout(() => {
      pollPhoneStatus(false);
    }, delay);
  }

  function ensurePhoneTimers(active) {
    if (!active) {
      stopPhoneTimers();
      return;
    }
    if (!state.phoneCountdownTimer) {
      state.phoneCountdownTimer = setInterval(() => {
        if (state.phoneExpiresIn > 0) {
          state.phoneExpiresIn -= 1;
          updatePhoneCountdownUi();
        }
      }, 1000);
    }
    schedulePhonePolling();
  }

  function renderPhoneInterfaces(interfaces, selectedIp, active) {
    const select = $("phone-ip-select");
    const list = Array.isArray(interfaces) ? interfaces : [];
    const listKey = list
      .map((i) => `${i.ip}|${i.interface || ""}|${Boolean(i.is_virtual)}|${Boolean(i.is_preferred)}`)
      .join(";;");

    if (listKey !== state.phoneLastInterfacesKey || select.options.length === 0) {
      if (list.length === 0) {
        select.innerHTML = selectedIp
          ? `<option value="${escapeHtml(selectedIp)}">${escapeHtml(selectedIp)} — Текущий адрес</option>`
          : `<option value="">Сетевые интерфейсы не найдены</option>`;
      } else {
        select.innerHTML = list
          .map((iface) => {
            const ip = String(iface.ip || "");
            const name = String(iface.interface || "Локальная сеть");
            const virt = iface.is_virtual ? " (виртуальная сеть)" : "";
            const pref = iface.is_preferred ? " • основной" : "";
            return `<option value="${escapeHtml(ip)}">${escapeHtml(`${ip} — ${name}${virt}${pref}`)}</option>`;
          })
          .join("");
      }
      state.phoneLastInterfacesKey = listKey;
    }

    if (selectedIp && select !== document.activeElement) {
      const hasOption = Array.from(select.options).some((opt) => opt.value === selectedIp);
      if (hasOption) {
        select.value = selectedIp;
      }
    }
    select.disabled = !active || list.length === 0;
  }

  function renderPhoneUploads(uploads) {
    const list = Array.isArray(uploads) ? uploads : [];
    $("phone-uploads-count").textContent = String(list.length);
    const container = $("phone-uploads-list");

    if (list.length === 0) {
      container.innerHTML = `
        <div class="phone-uploads-empty">
          Пока нет переданных файлов. Откройте ссылку на телефоне и выберите архив <code>.zip</code> или файлы экспорта.
        </div>
      `;
      return;
    }

    const stageLabels = {
      uploading: "Передача по Wi-Fi",
      receiving: "Передача по Wi-Fi",
      queued: "В очереди на импорт",
      starting: "Подготовка импорта",
      detect: "Определение формата",
      parse: "Чтение сообщений",
      parsing: "Чтение сообщений",
      import: "Сохранение в архив",
      importing: "Сохранение в архив",
      media: "Обработка медиа",
      done: "Готово",
      error: "Ошибка",
    };

    container.innerHTML = list
      .map((u) => {
        const doneOk = Boolean(u.done) && !u.error;
        const hasErr = Boolean(u.error);
        const cardCls = doneOk ? "done" : hasErr ? "error" : "";
        const recv = Number(u.received_bytes || 0);
        const total = Number(u.total_bytes || 0);
        const pct = Math.max(
          0,
          Math.min(100, Math.round(Number(u.percent ?? (total > 0 ? (recv / total) * 100 : 0))))
        );
        const stageText = stageLabels[u.stage] || u.stage || "Обработка";
        const transferText =
          total > 0
            ? `${formatFileSize(recv) || "0 Б"} / ${formatFileSize(total)} (${pct}%)`
            : `${pct}%`;
        const metaText = doneOk ? "Импортировано" : hasErr ? "Ошибка" : `${stageText} • ${transferText}`;

        const isImportingStage =
          !u.done &&
          !hasErr &&
          ["starting", "detect", "parse", "parsing", "import", "importing", "media"].includes(String(u.stage || ""));

        const progressHtml = !u.done && !hasErr
          ? `
            <div class="progress-track">
              <div class="progress-bar ${isImportingStage ? "indeterminate" : ""}" style="width:${pct}%"></div>
            </div>
          `
          : "";

        let summaryHtml = "";
        if (doneOk && u.result && typeof u.result === "object") {
          const added = formatNumber(u.result.added ?? 0);
          const dups = formatNumber(u.result.duplicates ?? 0);
          const chatsN = formatNumber(u.result.chats ?? 0);
          const mediaN = formatNumber(u.result.media_saved ?? 0);
          summaryHtml = `<div class="phone-upload-summary">Чатов: ${chatsN} • Добавлено: ${added} • Дублей пропущено: ${dups} • Медиа: ${mediaN}</div>`;
        }

        const msgText = hasErr ? u.error : (u.message || "");
        return `
          <div class="phone-upload-card ${cardCls}">
            <div class="phone-upload-top">
              <span class="phone-upload-name">${escapeHtml(u.filename || "Экспорт с телефона")}</span>
              <span class="phone-upload-meta">${escapeHtml(metaText)}</span>
            </div>
            ${progressHtml}
            ${msgText ? `<div class="phone-upload-msg">${escapeHtml(msgText)}</div>` : ""}
            ${summaryHtml}
          </div>
        `;
      })
      .join("");
  }

  async function applyPhoneStatus(st, options = {}) {
    if (!st || typeof st !== "object") return;
    const silent = Boolean(options.silent);
    const prevActive = state.phoneWasActive;
    const active = Boolean(st.active);

    state.phoneStatus = st;
    state.phoneWasActive = active;
    state.phoneExpiresIn = active ? Math.max(0, Number(st.expires_in_sec || 0)) : 0;

    // Статус-бейдж и таймер
    const badge = $("phone-status-badge");
    badge.classList.toggle("active", active);
    badge.classList.toggle("inactive", !active);
    $("phone-status-label").textContent = active ? "Приём активен" : "Приём остановлен";
    $("phone-countdown").classList.toggle("hidden", !active);
    $("phone-active-pill").classList.toggle("hidden", !active);

    const toggleBtn = $("btn-phone-toggle");
    if (active) {
      toggleBtn.textContent = "Остановить приём";
      toggleBtn.classList.remove("btn-primary");
      toggleBtn.classList.add("btn-danger-soft");
    } else {
      toggleBtn.textContent = "Включить приём";
      toggleBtn.classList.remove("btn-danger-soft");
      toggleBtn.classList.add("btn-primary");
    }

    // QR и URL
    renderPhoneQrSvg(active ? st.qr_svg : null);
    $("phone-qr-caption").textContent = active
      ? "Наведите камеру телефона на QR-код"
      : "Приём остановлен — включите для получения нового QR-кода";

    const urlInput = $("phone-url-input");
    urlInput.value = active && st.url ? st.url : "";
    $("btn-phone-copy").disabled = !(active && st.url);

    // Сетевые интерфейсы и список загрузок
    renderPhoneInterfaces(st.interfaces, st.ip, active);
    renderPhoneUploads(st.uploads);
    updatePhoneCountdownUi();
    ensurePhoneTimers(active);

    // Если сессия истекла сама по таймеру
    if (!silent && prevActive && !active && !options.manualStop) {
      showToast("Время приёма с телефона истекло — приём автоматически остановлен", "info");
    }

    // Обработка новых завершённых загрузок -> обновляем список чатов и показываем тост
    let shouldRefresh = false;
    let firstTargetId = null;
    for (const u of Array.isArray(st.uploads) ? st.uploads : []) {
      if (!u || !u.upload_id || !u.done) continue;
      if (state.phoneHandledUploads.has(u.upload_id)) continue;
      state.phoneHandledUploads.add(u.upload_id);
      if (silent) continue;
      if (u.error) {
        showToast(`Ошибка приёма «${u.filename || "файл"}»: ${u.error}`, "error");
      } else {
        const added = formatNumber(u.result?.added ?? 0);
        showToast(`Принято с телефона «${u.filename || "экспорт"}»: +${added} сообщений`, "success");
        shouldRefresh = true;
        if (!state.activeTargetId && Array.isArray(u.result?.chat_ids) && u.result.chat_ids.length > 0) {
          firstTargetId = `c:${u.result.chat_ids[0]}`;
        }
      }
    }

    if (shouldRefresh) {
      await loadChats(firstTargetId);
    }
  }

  // Псевдоним для явного обновления списка чатов и статистики
  async function loadChats(preferredTargetId = null) {
    return refreshAll(preferredTargetId);
  }

  async function pollPhoneStatus(silent = false) {
    try {
      const st = await apiJson("/api/phone/status");
      await applyPhoneStatus(st, { silent });
    } catch {
      if (!silent) {
        stopPhoneTimers();
      }
    }
  }

  async function startPhoneTransfer(ip = null) {
    if (state.phoneBusy) return;
    state.phoneBusy = true;
    const toggleBtn = $("btn-phone-toggle");
    toggleBtn.disabled = true;
    try {
      const payload = ip ? { ip } : {};
      const st = await apiJson("/api/phone/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toggleBtn.disabled = false;
      await applyPhoneStatus(st);
    } catch (err) {
      showToast(err.message || "Не удалось запустить приём с телефона", "error");
    } finally {
      state.phoneBusy = false;
      toggleBtn.disabled = false;
    }
  }

  async function stopPhoneTransfer() {
    if (state.phoneBusy) return;
    state.phoneBusy = true;
    const toggleBtn = $("btn-phone-toggle");
    toggleBtn.disabled = true;
    try {
      const st = await apiJson("/api/phone/stop", { method: "POST" });
      await applyPhoneStatus(st, { manualStop: true });
      showToast("Приём с телефона остановлен", "info");
    } catch (err) {
      showToast(err.message || "Не удалось остановить приём с телефона", "error");
    } finally {
      state.phoneBusy = false;
      toggleBtn.disabled = false;
    }
  }

  async function selectPhoneIp(ip) {
    if (!ip) return;
    const select = $("phone-ip-select");
    select.disabled = true;
    try {
      const st = await apiJson("/api/phone/select-ip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ip }),
      });
      state.phoneLastInterfacesKey = "";
      await applyPhoneStatus(st);
      showToast(`Выбран IP-адрес: ${ip}`, "info");
    } catch (err) {
      showToast(err.message || "Не удалось сменить сетевой интерфейс", "error");
    } finally {
      select.disabled = !state.phoneStatus?.active;
    }
  }

  async function openPhoneModal() {
    openModal("modal-phone");
    if (state.phoneStatus?.active) {
      await pollPhoneStatus(false);
    } else {
      await startPhoneTransfer();
    }
  }

  async function copyPhoneUrl() {
    const url = $("phone-url-input").value.trim();
    if (!url) return;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(url);
      } else {
        const inp = $("phone-url-input");
        inp.focus();
        inp.select();
        document.execCommand("copy");
      }
      showToast("Ссылка скопирована в буфер обмена", "success");
    } catch {
      const inp = $("phone-url-input");
      inp.focus();
      inp.select();
      showToast("Выделите и скопируйте ссылку вручную (Ctrl+C)", "info");
    }
  }

  function initPhoneTransfer() {
    $("btn-open-phone").addEventListener("click", openPhoneModal);
    $("btn-welcome-phone").addEventListener("click", openPhoneModal);
    $("btn-import-open-phone").addEventListener("click", () => {
      closeModal("modal-import");
      openPhoneModal();
    });
    $("btn-phone-pill-open").addEventListener("click", openPhoneModal);
    $("btn-phone-pill-stop").addEventListener("click", stopPhoneTransfer);

    $("btn-phone-toggle").addEventListener("click", () => {
      if (state.phoneStatus?.active) {
        stopPhoneTransfer();
      } else {
        startPhoneTransfer();
      }
    });

    $("btn-phone-copy").addEventListener("click", copyPhoneUrl);
    $("phone-url-input").addEventListener("click", (e) => {
      e.target.select();
    });
    $("phone-ip-select").addEventListener("change", (e) => {
      const ip = e.target.value;
      if (ip && ip !== state.phoneStatus?.ip) {
        selectPhoneIp(ip);
      }
    });

    // Проверяем, не активен ли уже приём на локальном сервере
    pollPhoneStatus(true);
  }

  // ==========================================================================
  // ИНИЦИАЛИЗАЦИЯ
  // ==========================================================================

  function init() {
    initTheme();
    initModals();
    initDragAndDrop();
    initSearch();
    initPhoneTransfer();

    timeline = new VirtualTimeline(
      $("timeline-viewport"),
      $("timeline-spacer"),
      $("timeline-items"),
      $("floating-date"),
      $("btn-scroll-bottom")
    );

    // События левой панели
    $("chat-filter-input").addEventListener("input", renderChatList);
    $("chat-list").addEventListener("click", (e) => {
      const item = e.target.closest(".chat-item[data-target-id]");
      if (item) {
        selectChat(item.getAttribute("data-target-id"));
      }
    });

    // Основные кнопки
    $("btn-open-import").addEventListener("click", () => openImportModal("main"));
    $("btn-welcome-import").addEventListener("click", () => openImportModal("main"));
    $("btn-open-guide").addEventListener("click", () => openImportModal("guide"));
    $("btn-welcome-guide").addEventListener("click", () => openImportModal("guide"));
    $("btn-open-merge").addEventListener("click", openMergeModal);
    $("btn-submit-merge").addEventListener("click", submitMerge);
    $("btn-open-export").addEventListener("click", () => openExportModal(false));
    $("btn-chat-export").addEventListener("click", () => openExportModal(true));
    $("btn-chat-stats").addEventListener("click", openStatsModal);
    $("btn-chat-unmerge").addEventListener("click", () => {
      if (state.activeChat?.kind === "group") {
        handleUnmergeGroup(state.activeChat.id, state.activeChat.title);
      }
    });

    $("btn-export-portable").addEventListener("click", runPortableExport);
    document.querySelectorAll(".format-card[data-export-format]").forEach((btn) => {
      btn.addEventListener("click", () => runSingleChatExport(btn.getAttribute("data-export-format")));
    });

    refreshAll();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
