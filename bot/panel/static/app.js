"use strict";
/* Tout texte affiché (titres, noms Discord, erreurs) passe par textContent : jamais de HTML. */

const $ = (id) => document.getElementById(id);
const wide = matchMedia("(min-width: 1400px)");
/* Même liste que NEEDS_BOT dans backend.py : ces actions passent par Discord ou par la file des demandes. */
const NEEDS_BOT = new Set(["request", "accept", "done", "reject", "remove", "stream_start", "stream_stop"]);
const TABS = ["queue", "search", "playlists", "favorites", "history", "control"];

let S = null;             // dernier état reçu
let received = 0;         // performance.now() de cet état
let fails = 0;
let tab = "queue";
let results = null;       // { q, tracks, deep, problem }
let appleQueue = null;
let playlists = [], favorites = [], revs = {};
const local = new Map();  // clé d'action → { state, until } pour les actions lancées d'ici
const drawn = new Map();  // identifiant → données déjà affichées

// ------------------------------------------------------------ petits outils
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false && k !== ""));
  return el;
}
function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg"), use = document.createElementNS(ns, "use");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}
const clockOf = (s) => (s > 0 ? `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}` : "");
const hour = (t) => new Date(t * 1000).toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
function ago(t) {
  const m = Math.floor((S.time - t) / 60);
  if (m < 1) return "à l'instant";
  if (m < 60) return `il y a ${m} min`;
  return m < 1440 ? `il y a ${Math.floor(m / 60)} h` : `il y a ${Math.floor(m / 1440)} j`;
}
const plural = (n, word) => `${n} ${word}${n > 1 ? "s" : ""}`;
const same = (a, b) => (a.title + "|" + a.artist).toLowerCase() === (b.title + "|" + b.artist).toLowerCase();

/* Même règle que operation_key() dans backend.py */
const keyOf = (act, arg) => `${act}:${arg.id ?? arg.aid ?? arg.key ?? ""}${arg.shuffle ? ":s" : ""}`;

function button(act, arg, label, opts = {}) {
  return h("button", {
    class: "btn " + (opts.class || ""), "data-act": act, "data-arg": JSON.stringify(arg || {}),
    "data-key": opts.key || keyOf(act, arg || {}), "data-confirm": opts.confirm, title: opts.title, type: "button",
    "aria-label": opts.aria, "aria-pressed": opts.pressed, role: opts.role, "aria-checked": opts.checked,
  }, opts.icon && icon(opts.icon), label && h("span", { class: "word" }, label), opts.extra);
}

/* Remplace le contenu seulement si les données ont changé : ni clignotement, ni focus perdu. */
function draw(id, data, build) {
  const sig = JSON.stringify(data);
  if (drawn.get(id) === sig) return;
  drawn.set(id, sig);
  const box = $(id), focused = box.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  box.replaceChildren(...[build()].flat().filter(Boolean));
  if (focused) box.querySelector(`[data-key="${CSS.escape(focused)}"]`)?.focus();
}

// ------------------------------------------------------------ dialogue avec le bot
async function api(path, body) {
  const opts = body === undefined
    ? {}
    : { method: "POST", headers: { "Content-Type": "application/json", "X-Radio-Panel": "1" }, body: JSON.stringify(body) };
  for (let attempt = 0; ; attempt++) {
    const r = await fetch(path, { ...opts, credentials: "same-origin", cache: "no-store" });
    const data = await r.json();
    if (r.status === 403 && data.error === "session" && attempt === 0) {
      await fetch("/", { cache: "no-store" });  // le bot a redémarré : nouveau jeton dans le cookie
      continue;
    }
    return data;
  }
}

let timer = 0;
async function refresh() {
  clearTimeout(timer);
  try {
    const s = await api("/api/state");
    if (!("now" in s)) throw new Error(s.message);
    S = s; received = performance.now(); fails = 0;
    render();
    if (revs.playlists !== s.revs.playlists) {
      playlists = (await api("/api/playlists")).playlists; revs.playlists = s.revs.playlists; render();
    }
    if (revs.favorites !== s.revs.favorites) {
      favorites = (await api("/api/favorites")).favorites; revs.favorites = s.revs.favorites; render();
    }
  } catch (e) {
    fails++;
  }
  const lost = fails >= 2;
  if ($("offline").hidden === lost) { $("offline").hidden = !lost; paint(); if (S) { lamp(); renderPower(); } else lamp(); }
  clearTimeout(timer);
  timer = setTimeout(refresh, document.hidden ? 5000 : 1000);
}

async function act(name, arg = {}, key = keyOf(name, arg), label = LABELS[name]) {
  if (local.get(key)?.state === "busy") return null;
  local.set(key, { state: "busy" });
  paint();
  const t = toast(label || "Action");
  let res;
  try {
    res = await api("/api/do/" + name, arg);
  } catch (e) {
    res = { ok: false, message: "Le bot ne répond pas. L'action n'est peut-être pas partie." };
  }
  t.end(res.ok, res.message || (res.ok ? "C'est fait." : "Échec."));
  local.set(key, { state: res.ok ? "ok" : "error" });
  setTimeout(() => { if (local.get(key)?.state !== "busy") { local.delete(key); paint(); } }, 2500);
  await refresh();
  paint();
  return res;
}
const LABELS = {
  play: "Lecture", pause: "Mise en pause", next: "Morceau suivant", volume: "Réglage du volume", search: "Recherche dans tout Apple Music",
  request: "Ajout dans la file", accept: "Ajout dans la file", done: "Validation", reject: "Refus", remove: "Retrait", mode: "Changement de mode",
  playlist: "Lancement de la playlist", favorite: "Ajout aux favoris", unfavorite: "Retrait des favoris", station: "Lancement de la station",
  station_auto: "Station automatique", power: "Interrupteur du bot", stream_start: "Démarrage de la diffusion", stream_stop: "Arrêt de la diffusion",
  apple_queue: "Lecture de la file Apple Music", reload: "Rechargement",
};

function toast(label) {
  const text = h("p", {}, label + "…"), close = h("button", { "aria-label": "Fermer", type: "button" }, icon("cross"));
  const dot = h("span", { class: "dot" }), el = h("div", { class: "toast busy" }, dot, text, close);
  const t0 = performance.now();
  const tick = setInterval(() => {
    const s = Math.round((performance.now() - t0) / 1000);
    if (s >= 2) text.textContent = `${label}… ${s} s`;
  }, 1000);
  close.onclick = () => el.remove();
  $("toasts").append(el);
  while ($("toasts").children.length > 4) $("toasts").firstChild.remove();
  return {
    end(ok, message) {
      clearInterval(tick);
      el.className = "toast"; dot.className = "dot " + (ok ? "ok" : "bad");
      text.textContent = message;
      setTimeout(() => el.remove(), ok ? 4500 : 12000);
    },
  };
}

/* Pose sur chaque bouton l'état de son action : en cours (d'ici ou d'ailleurs), réussie, ratée. */
function paint() {
  const running = new Set((S?.ops || []).filter((o) => o.status === "running").map((o) => o.key));
  const lost = fails >= 2, off = S && S.power.phase !== "on";
  for (const b of document.querySelectorAll("[data-key], [data-act]")) {
    const key = b.dataset.key || b.dataset.act + ":";
    const state = running.has(key) ? "busy" : local.get(key)?.state || "";
    if (state) b.dataset.state = state; else delete b.dataset.state;
    const asleep = off && NEEDS_BOT.has(b.dataset.act);
    if (asleep) b.title = S.power.enabled ? "Possible dès que le bot sera connecté" : "Réactive le bot pour t'en servir";
    else if (b.title && NEEDS_BOT.has(b.dataset.act)) b.title = "";
    b.disabled = lost || state === "busy" || asleep || b.hasAttribute("data-off");
    if (state === "busy") b.setAttribute("aria-busy", "true"); else b.removeAttribute("aria-busy");
  }
}

// ------------------------------------------------------------ interrupteur
function renderPower() {
  const p = S.power, lost = fails >= 2, el = $("power");
  const going = local.get("power:")?.state === "busy" ? goal : p.phase === "starting" ? true : p.phase === "stopping" ? false : null;
  const text = lost ? "Bot : état inconnu" : going !== null ? (going ? "Activation…" : "Désactivation…")
    : p.phase === "on" ? "Bot activé" : p.phase === "off" ? "Bot désactivé" : "Bot en attente";
  if ($("powertext").textContent !== text) $("powertext").textContent = text;
  el.setAttribute("aria-checked", String(going ?? p.enabled));
  el.toggleAttribute("data-off", going !== null);
  el.classList.toggle("going", going !== null && !lost);
  el.classList.toggle("waiting", going === null && p.phase === "retry");
  el.title = going !== null ? "" : p.enabled ? "Désactiver le bot sur Discord" : "Activer le bot sur Discord";
  const note = $("powernote");
  note.hidden = lost || going !== null || p.phase === "on";
  note.classList.toggle("warn", p.phase === "retry");
  const words = p.phase === "retry"
    ? `${p.problem} ${p.retry_in === null ? "Le bot attend sa réponse" : p.retry_in > 0 ? `Nouvel essai dans ${p.retry_in} s` : "Nouvel essai en cours"}. Apple Music marche toujours d'ici.`
    : "Le bot est hors ligne sur Discord : ni diffusion, ni commandes, ni annonces. Les demandes attendent son retour, et Apple Music se pilote toujours d'ici.";
  if (note.textContent !== words) note.textContent = words;
  if ($("ask").open) {
    if (p.phase !== "on") $("ask").close(); else askText();
  }
}

let goal = false;  // sens de la bascule lancée d'ici
let heard = 0;     // auditeurs annoncés par le bot si la page ne les connaissait pas encore
function askText() {
  const n = S.listeners || heard;
  $("asktext").textContent = `${plural(n, "personne")} ${n > 1 ? "écoutent" : "écoute"} en ce moment${S.stream.active ? ". Le son s'arrêtera tout de suite pour " + (n > 1 ? "elles" : "elle") : ""}. La musique continue sur ce PC.`;
}
async function flip(on, confirmed) {
  goal = on;
  const done = act("power", { on, confirmed }, "power:", on ? "Activation du bot" : "Désactivation du bot");
  render();
  const res = await done;
  render();
  if (res?.data?.confirm) ask(res.data.confirm);
}
function ask(n) { heard = n; askText(); $("ask").showModal(); }

// ------------------------------------------------------------ platine
function lamp() {
  const el = $("lamp"), n = S?.now, off = fails >= 2 || !S;
  const sound = S?.health.sound.level, live = !off && n?.playing && sound === "ok";
  el.className = "lamp" + (live ? " on" : "");
  el.textContent = off ? "Hors ligne" : live ? "À l'antenne" : n?.playing ? (sound === "bad" ? "Son coupé ?" : "Pas diffusé") : n ? "En pause" : "Rien ne joue";
}

function renderDeck() {
  const n = S.now;
  $("title").textContent = n ? n.title : "Rien ne joue";
  $("title").title = n ? n.title : "";
  $("artist").textContent = n ? n.artist : "Lance une playlist ou une station.";
  $("album").textContent = n ? n.album : "";
  $("by").textContent = n?.by ? `Demandé par ${n.by}` : "";
  document.title = n ? `${n.playing ? "" : "(pause) "}${n.title} · Radio Creep` : "Radio Creep";

  const img = $("cover"), src = n?.cover || "";
  if (img.dataset.src !== src) {
    img.dataset.src = src;
    if (src) img.src = src; else { img.hidden = true; $("nocover").hidden = false; tint(null); }
  }
  const b = $("toggle"), action = n?.playing ? "pause" : "play";
  if (b.dataset.act !== action) {
    b.dataset.act = action;
    b.querySelector("use").setAttribute("href", "#i-" + action);
    b.title = action === "pause" ? "Pause (Espace)" : "Lecture (Espace)";
    b.setAttribute("aria-label", action === "pause" ? "Pause" : "Lecture");
  }
  $("next").toggleAttribute("data-off", !n);
  $("fav").dataset.arg = JSON.stringify({ title: n?.title });
  $("fav").toggleAttribute("data-off", !n || n.favorite);
  $("fav").classList.toggle("starred", !!n?.favorite);
  $("fav").title = n?.favorite ? "Dans tes favoris" : "Ajouter aux favoris (F)";

  const minutes = n?.duration > 0 ? n.duration / 60 : 0;
  draw("scale", [minutes], () => {
    const step = minutes > 40 ? 10 : minutes > 12 ? 5 : 1, out = [];
    for (let m = 0; m < minutes - step * 0.25; m += step) {
      const s = h("span", {}, String(m)); s.style.left = (m / minutes) * 100 + "%"; out.push(s);
    }
    $("dial").style.setProperty("--tick", minutes ? `${100 / (minutes / step) / 6}%` : "12px");
    return out;
  });

  const vol = $("volume");
  if (document.activeElement !== vol || !vol.dataset.moving) {
    if (S.volume !== null && local.get("volume:")?.state !== "busy") vol.value = S.volume;
    $("volnum").textContent = S.volume === null ? "?" : S.volume;
  }
  vol.classList.toggle("unknown", S.volume === null);
  $("volread").hidden = S.volume !== null;

  const st = S.stream, on = st.active && st.level !== null;
  $("vu").classList.toggle("off", !on);
  const db = on ? st.level : -60;
  $("vuneedle").style.transform = `rotate(${Math.max(-52, Math.min(52, -52 + ((db + 40) / 40) * 104))}deg)`;
  $("vutext").textContent = on ? (db <= -60 ? "silence" : `${Math.round(db)} dB`.replace("-", "−")) : "non mesuré";
  $("busy").textContent = S.busy ? `Apple Music : ${S.busy.label}…` : "";
}

function tickDial() {
  const n = S?.now;
  let pos = 0, part = 0;
  if (n) {
    pos = n.position + (n.playing && fails < 2 ? (performance.now() - received) / 1000 : 0);
    if (n.duration > 0) { pos = Math.min(pos, n.duration); part = pos / n.duration; }
  }
  $("pos").textContent = clockOf(pos) || "0:00";
  $("dur").textContent = n ? clockOf(n.duration) : "";
  $("needle").style.left = part * 100 + "%";
  $("lit").style.clipPath = `inset(0 ${100 - part * 100}% 0 0)`;
  $("dial").setAttribute("aria-valuemax", Math.round(n?.duration || 0));
  $("dial").setAttribute("aria-valuenow", Math.round(pos));
  $("clock").textContent = new Date().toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
}

/* Teinte dominante de la pochette, en OKLCH. Une pochette grise donne une interface presque neutre. */
function tint(img) {
  let hue = 75, chroma = 0.13;
  if (img) {
    try {
      const c = document.createElement("canvas"); c.width = c.height = 40;
      const g = c.getContext("2d", { willReadFrequently: true });
      g.drawImage(img, 0, 0, 40, 40);
      const d = g.getImageData(0, 0, 40, 40).data, bins = Array.from({ length: 24 }, () => [0, 0, 0]);
      const lin = (v) => ((v /= 255) <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
      for (let i = 0; i < d.length; i += 4) {
        const r = lin(d[i]), v = lin(d[i + 1]), b = lin(d[i + 2]);
        const l = Math.cbrt(0.4122 * r + 0.5363 * v + 0.0515 * b), m = Math.cbrt(0.2119 * r + 0.6807 * v + 0.1074 * b), s = Math.cbrt(0.0883 * r + 0.2817 * v + 0.6300 * b);
        const A = 1.978 * l - 2.4286 * m + 0.4506 * s, B = 0.0259 * l + 0.7828 * m - 0.8087 * s, C = Math.hypot(A, B);
        if (C < 0.03) continue;
        const bin = bins[Math.floor(((Math.atan2(B, A) / Math.PI + 1) * 12) % 24)];
        bin[0] += C; bin[1] += A * C; bin[2] += B * C;
      }
      const best = bins.reduce((a, b) => (b[0] > a[0] ? b : a));
      const weight = best[0] / 1600;  // surface × force de la couleur
      hue = best[0] ? (Math.atan2(best[2], best[1]) * 180) / Math.PI : 75;
      chroma = weight < 0.0015 ? 0.02 : Math.min(0.145, 0.07 + weight * 4);
    } catch (e) { /* image illisible : couleurs par défaut */ }
  }
  document.documentElement.style.setProperty("--h", ((hue + 360) % 360).toFixed(1));
  document.documentElement.style.setProperty("--c", chroma.toFixed(3));
}

// ------------------------------------------------------------ listes
function art(t) {
  const blank = () => h("div", { class: "art", "aria-hidden": "true" }, (t.title.match(/[\p{L}\p{N}]/u) || ["♪"])[0].toUpperCase());
  if (!t.art) return blank();
  const img = h("img", { class: "art", src: t.art, alt: "", loading: "lazy", referrerpolicy: "no-referrer" });
  img.addEventListener("error", () => img.replaceWith(blank()));
  return img;
}
const sep = (...parts) => parts.filter(Boolean).join(" · ");
function row(t, lines, actions, cls = "") {
  return h("div", { class: "row " + cls }, art(t),
    h("div", { class: "what" }, h("p", { class: "t", title: t.title }, t.title), ...lines),
    h("div", { class: "do" }, ...actions));
}
const small = (text, cls = "s") => h("p", { class: cls, title: text }, text);
const inQueue = (t) => S.queue.some((r) => same(r, t));
const added = () => h("span", { class: "done" }, icon("check"), "Dans la file");
function addButton(arg, t) {
  const key = keyOf("request", arg);
  return inQueue(t) && local.get(key)?.state !== "busy" ? added() : button("request", arg, "Ajouter", { icon: "plus", class: "small", aria: `Ajouter ${t.title} à la file` });
}

function renderQueue() {
  const modes = { auto: "Auto", approve: "Avec accord", manual: "Manuel" };
  draw("mode", S.mode, () => Object.entries(modes).map(([m, label]) =>
    button("mode", { mode: m }, label, { class: "small", key: "mode:" + m, pressed: String(S.mode === m) })));
  $("modehelp").textContent = {
    auto: "Les demandes Discord entrent toutes seules dans la file.",
    approve: "Chaque demande Discord attend ton accord.",
    manual: "Le bot n'ajoute rien de lui-même. « Accepter » lui demande de le faire quand même.",
  }[S.mode] || "";
  if (S.power.phase !== "on") $("modehelp").textContent = "Le bot n'est pas en ligne : les demandes restent là et attendent son retour.";
  const waiting = S.queue.filter((r) => r.status === "pending"), going = S.queue.filter((r) => r.status !== "pending");
  $("pending").hidden = !waiting.length;
  $("pending").textContent = waiting.length;
  draw("queue", [S.queue, S.mode, Math.floor(S.time / 60)], () => {
    if (!S.queue.length) return h("p", { class: "empty" }, "Aucune demande. Celles de Discord arrivent ici, et tu peux ajouter un morceau toi-même depuis Chercher.");
    const out = [];
    if (waiting.length) out.push(h("h3", { class: "group" }, `À valider (${waiting.length})`));
    for (const r of waiting) {
      out.push(row(r, [
        small(r.artist), small(sep(r.by && "par " + r.by, ago(r.at), clockOf(r.duration))), r.note && small("Dernier essai raté : " + r.note, "note"),
      ], [
        button("accept", { id: r.id }, r.note ? "Réessayer" : "Accepter", { class: "small solid", icon: "check", aria: `Accepter ${r.title}` }),
        (r.note || S.mode === "manual") && button("done", { id: r.id }, "Déjà ajouté", { class: "small", title: "Tu l'as mis toi-même dans Apple Music" }),
        button("reject", { id: r.id }, "Refuser", { class: "small", aria: `Refuser ${r.title}` }),
      ].filter(Boolean)));
    }
    if (going.length) out.push(h("h3", { class: "group" }, "Dans la file"));
    going.forEach((r, i) => {
      const where = r.pushing ? "le bot l'ajoute dans Apple Music…" : r.status !== "queued" ? `position ${i + 1}` : r.byhand ? "ajouté à la main" : "passe juste après";
      out.push(row(r, [small(r.artist), h("p", { class: "s" }, h("span", { class: "tag" }, where), " · " + sep(r.by && "par " + r.by, clockOf(r.duration)))],
        [button("remove", { id: r.id }, "Retirer", { class: "small", aria: `Retirer ${r.title}` })]));
    });
    return out;
  });
  draw("applequeue", [appleQueue], () => {
    if (!appleQueue) return h("p", { class: "hint" }, "Lue seulement à ta demande : le bot doit ouvrir le panneau File de l'appli.");
    if (!appleQueue.items.length) return h("p", { class: "hint" }, "Rien à suivre : la station automatique prendra le relais si elle est activée.");
    return [h("p", { class: "hint" }, `Lue à ${hour(appleQueue.at)}.`), ...appleQueue.items.map((t) =>
      h("div", { class: "row plain" }, h("div", { class: "what" }, h("p", { class: "t" }, t.title), small(t.artist)), h("span", { class: "len" }, t.duration)))];
  });
}

const SOURCE = { file: "fichier de la radio", catalog: "Apple Music", library: "ta bibliothèque Apple Music" };
function renderSearch() {
  const q = $("q").value.trim();
  const queued = S.queue.map((r) => r.title + r.artist);
  $("deep").toggleAttribute("data-off", q.length < 2);
  let info = "Les fichiers de la radio s'affichent pendant que tu tapes. Entrée cherche aussi dans tout Apple Music.";
  if (local.get("search:")?.state === "busy") info = "Recherche dans l'appli Apple Music, environ 3 secondes…";
  else if (results?.deep) info = sep(`${plural(results.tracks.length, "résultat")} dans tes fichiers et tout Apple Music`, results.problem);
  else if (results) info = `${plural(results.tracks.length, "résultat")} dans tes fichiers. Entrée pour chercher dans tout Apple Music.`;
  if (S.power.phase !== "on") info += (/[.…]$/.test(info) ? " " : ". ") + "Pour ajouter un morceau, il faut que le bot soit en ligne.";
  $("searchinfo").textContent = info;
  draw("results", [results, queued, results ? 0 : favorites, [...local].filter(([k]) => k.startsWith("request:"))], () => {
    if (!results) return favorites.length ? [h("h3", { class: "group" }, "Tes favoris, à portée de clic"),
      ...favorites.slice(0, 8).map((t) => row(t, [small(sep(t.artist, t.album))], [addButton({ key: t.key }, t)], "compact"))] : null;
    if (!results.tracks.length) return h("p", { class: "empty" }, results.deep ? "Rien trouvé. Essaie avec l'artiste, ou colle le lien du morceau." : "Pas dans tes fichiers.");
    return results.tracks.map((t) => row(t, [small(sep(t.artist, t.album)), small(sep(SOURCE[t.source], t.explicit && "explicite", clockOf(t.duration)))],
      [addButton({ id: t.id }, t)], "compact"));
  });
}

function renderLists() {
  const f = $("plfilter").value.trim().toLowerCase();
  const queued = S.queue.map((r) => r.title + r.artist);
  draw("playlists", [playlists, f, S.library.playlists], () => {
    const shown = playlists.filter((p) => p.path.toLowerCase().includes(f));
    if (!playlists.length) return h("div", { class: "empty" }, h("p", {}, "La liste n'a pas encore été lue. Apple Music doit être ouvert."), button("reload", {}, "Recharger", { class: "small" }));
    if (!shown.length) return h("p", { class: "empty" }, "Aucune playlist de ce nom.");
    return shown.map((p) => h("div", { class: "row plain" + (!f && p.path !== p.name ? " child" : "") },
      h("div", { class: "what" }, h("p", { class: "t", title: p.path }, p.name), (p.folder || (f && p.path !== p.name)) && small(p.folder ? "dossier" : p.path)),
      h("div", { class: "do" },
        button("playlist", { aid: p.aid, shuffle: true }, "", { icon: "shuffle", class: "icon", title: "Lancer en aléatoire", aria: `Lancer ${p.name} en aléatoire` }),
        button("playlist", { aid: p.aid }, "", { icon: "play", class: "icon", title: "Lancer", aria: `Lancer ${p.name}` }))));
  });
  draw("favorites", [favorites, queued], () => favorites.length
    ? favorites.map((t) => row(t, [small(sep(t.artist, t.album))], [
      addButton({ key: t.key }, t),
      button("unfavorite", { key: t.key }, "", { icon: "cross", class: "icon small", title: "Retirer des favoris", aria: `Retirer ${t.title} des favoris` }),
    ], "compact"))
    : h("p", { class: "empty" }, "Aucun favori. L'étoile sous la pochette ajoute le morceau en cours."));
  draw("history", [S.history, queued, Math.floor(S.time / 60)], () => S.history.length
    ? S.history.map((t) => row(t, [small(t.artist), small(sep(hour(t.at), ago(t.at), t.by && "demandé par " + t.by))], [addButton({ key: t.key }, t)], "compact"))
    : h("p", { class: "empty" }, "Les morceaux apparaîtront ici au fur et à mesure."));
}

const NAMES = { discord: "Discord", apple: "Apple Music", sound: "Son" };
function renderControl() {
  draw("health", S.health, () => Object.entries(NAMES).map(([k, name]) =>
    h("span", { title: `${name} : ${S.health[k].text}` }, h("i", { class: "dot " + S.health[k].level }), h("span", { class: "name" }, name))));
  const off = S.power.phase !== "on";
  const st = S.stream, data = [off, st.active, st.connected, st.channel, st.encrypted, st.error, st.radio_account, S.station, S.health, S.library, S.ops, S.problems, S.started, !!S.now];
  draw("control", data, () => {
    const health = h("div", { class: "block" }, Object.entries(NAMES).map(([k, name]) => h("div", { class: "line" },
      h("div", {}, h("p", { class: "state" }, h("i", { class: "dot " + S.health[k].level }), h("b", {}, name), S.health[k].text), S.health[k].hint && h("p", { class: "hint" }, S.health[k].hint)))));
    const doubled = !st.active && st.radio_account;
    const stream = h("div", { class: "block line" },
      h("div", {}, h("h3", {}, "Diffusion par le bot"), h("p", { class: "hint" },
        off ? "Reprendra dans le même salon au retour du bot, si elle était en marche." : st.active ? `${st.connected ? "En direct" : "Connexion"} dans ${st.channel}. ${st.error}` : doubled
          ? "Arrêtée : RADIO CREEP diffuse par Chrome. Démarrer maintenant doublerait le son."
          : "Arrêtée.")),
      st.active
        ? button("stream_stop", {}, "Arrêter", { class: "danger", confirm: "Couper le son du salon ?" })
        : button("stream_start", {}, "Démarrer", { class: "solid", confirm: doubled ? "Doubler le son ?" : null }));
    const station = h("div", { class: "block" },
      h("div", { class: "line" }, h("div", {}, h("h3", {}, "Station"), h("p", { class: "hint" }, "Musique sans fin, dans le style du morceau en cours." + (S.station.seed ? ` Dernière : ${S.station.seed}.` : ""))),
        button("station", {}, "Lancer maintenant")),
      h("div", { class: "line" }, h("div", {}, h("h3", {}, "Station automatique"), h("p", { class: "hint" }, "Prend le relais quand la file d'Apple Music est finie." + (off ? " En pause tant que le bot n'est pas en ligne." : ""))),
        button("station_auto", { on: !S.station.auto }, "", { class: "switch", role: "switch", checked: String(S.station.auto), aria: "Station automatique", extra: h("i") })));
    const library = h("div", { class: "block line" }, h("div", {}, h("h3", {}, "Bibliothèque"), h("p", { class: "hint" }, `${plural(S.library.tracks, "fichier")}, ${plural(S.library.playlists, "playlist")}. À recharger après un ajout de musique.`)), button("reload", {}, "Recharger"));
    const ops = h("div", { class: "block" }, h("h3", {}, "Dernières actions"), S.ops.length
      ? h("ul", { class: "log" }, S.ops.map((o) => h("li", {}, h("time", {}, hour(o.started)), h("span", { class: o.status }, o.status === "running" ? o.label + "…" : sep(o.label, o.message)))))
      : h("p", { class: "hint" }, "Rien encore depuis cette fenêtre."));
    const problems = h("div", { class: "block" }, h("h3", {}, "Derniers problèmes"), S.problems.length
      ? h("ul", { class: "log" }, S.problems.map((p) => h("li", {}, h("time", {}, hour(p.at)), h("span", {}, h("span", { class: p.level }, p.level === "error" ? "Erreur : " : "Attention : "), p.text, p.count > 1 && ` (${p.count} fois)`))))
      : h("p", { class: "hint" }, "Aucun depuis le démarrage."), h("p", { class: "hint" }, `Programme démarré ${ago(S.started)}. Détail complet dans logs\\bot.log.`));
    const keys = h("div", { class: "block" }, h("h3", {}, "Raccourcis"), h("div", { class: "keys" },
      ...[["Espace", "lecture ou pause"], ["Maj + N", "morceau suivant"], ["/", "chercher"], ["F", "ajouter le morceau aux favoris"], ["1 à 6", "changer de rubrique"]].flatMap(([k, t]) => [h("kbd", {}, k), h("span", {}, t)])));
    return [health, stream, station, library, ops, problems, keys];
  });
}

function render() {
  if (!S) return;
  $("demo").hidden = !S.demo;
  draw("listeners", S.listeners, () => S.listeners === null ? null : [String(S.listeners), h("span", { class: "word" }, S.listeners > 1 ? " auditeurs" : " auditeur")]);
  $("listeners").title = "Auditeurs dans le salon";
  lamp(); renderPower(); renderDeck(); renderQueue(); renderSearch(); renderLists(); renderControl(); tickDial(); paint();
}

function go(name, focus) {
  tab = name;
  const shown = wide.matches && name === "queue" ? "search" : name;  // en grand, la file a sa colonne
  document.body.dataset.tab = shown;
  for (const b of document.querySelectorAll(".tabs [data-goto]")) {
    if (b.dataset.goto === shown) { b.setAttribute("aria-current", "true"); b.scrollIntoView({ block: "nearest", inline: "nearest" }); } else b.removeAttribute("aria-current");
  }
  if (focus) $("q").focus();
}

// ------------------------------------------------------------ gestes
document.addEventListener("click", async (e) => {
  const go_ = e.target.closest("[data-goto]");
  if (go_) return go(go_.dataset.goto);
  if (e.target.closest("#power") && !$("power").disabled) {
    if (S.power.enabled && S.listeners > 0) return ask(S.listeners);
    return flip(!S.power.enabled, false);
  }
  const b = e.target.closest("[data-act]");
  if (!b || b.disabled) return;
  if (b.dataset.confirm && !b.classList.contains("sure")) {  // action lourde : un second clic
    const label = b.querySelector(".word"), before = label.textContent;
    b.classList.add("sure"); label.textContent = b.dataset.confirm;
    setTimeout(() => { b.classList.remove("sure"); label.textContent = before; }, 4000);
    return;
  }
  const res = await act(b.dataset.act, JSON.parse(b.dataset.arg || "{}"), b.dataset.key || b.dataset.act + ":");
  if (b.dataset.act === "apple_queue" && res?.ok) { appleQueue = { at: Date.now() / 1000, items: res.data }; render(); }
});

let typing = 0;
$("q").addEventListener("input", () => {
  clearTimeout(typing);
  const q = $("q").value.trim();
  if (q.length < 2) { results = null; render(); return; }
  typing = setTimeout(async () => {
    try {
      const r = await api("/api/search?q=" + encodeURIComponent(q));
      if ($("q").value.trim() === q) { results = { q, tracks: r.tracks, deep: false }; render(); }
    } catch (e) { /* le bandeau « hors ligne » s'en charge */ }
  }, 180);
});
$("searchform").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearTimeout(typing);
  const q = $("q").value.trim();
  if (q.length < 2) return;
  const p = act("search", { q }, "search:");
  render();
  const res = await p;
  if (res?.ok && $("q").value.trim() === q) results = { q, tracks: res.data.tracks, deep: true, problem: res.data.problem };
  render();
});
$("plfilter").addEventListener("input", render);

const vol = $("volume");
vol.addEventListener("input", () => { vol.dataset.moving = "1"; $("volnum").textContent = vol.value; });
vol.addEventListener("change", async () => { await act("volume", { value: Number(vol.value) }, "volume:"); delete vol.dataset.moving; render(); });

$("cover").addEventListener("load", () => { $("cover").hidden = false; $("nocover").hidden = true; tint($("cover")); });
$("cover").addEventListener("error", () => { $("cover").hidden = true; $("nocover").hidden = false; $("cover").dataset.src = ""; });

document.addEventListener("keydown", (e) => {
  if (e.ctrlKey || e.altKey || e.metaKey || e.repeat || $("ask").open) return;
  const field = e.target.closest("input");
  if (field) { if (e.key === "Escape") field.blur(); return; }
  if (e.key === "/") { e.preventDefault(); go("search", true); return; }
  if (e.key >= "1" && e.key <= "6") { go(TABS[e.key - 1]); return; }
  if (e.key === " " && !e.target.closest("button")) { e.preventDefault(); if (S?.now) $("toggle").click(); return; }
  if (e.key === "N" && e.shiftKey) $("next").click();
  if (e.key === "f") $("fav").click();
});
$("askno").addEventListener("click", () => $("ask").close());
$("askyes").addEventListener("click", () => { $("ask").close(); flip(false, true); });
$("ask").addEventListener("click", (e) => { if (e.target === $("ask")) $("ask").close(); });  // clic à côté : on garde
wide.addEventListener("change", () => go(tab));
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

go("queue");
setInterval(tickDial, 500);
refresh();
