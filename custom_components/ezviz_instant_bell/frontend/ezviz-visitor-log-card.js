/*
 * Visitor log card for EZVIZ HP7 / CP7 Video Intercom.
 *
 *   type: custom:ezviz-visitor-log-card
 *   title: Door              # optional
 *   serial: BE0000001-BE0000002   # optional, all door stations when left out
 *   days: 2                  # 0-7, default 1; 0 shows no list (live picture, talk and buttons only)
 *   day_picker: true         # with days > 1: D, D-1, ... chips to show one day at a time, default false
 *   camera_entity: camera.door_live   # optional: the live picture at the top
 *   show_unlock: true        # show the open button(s), default true
 *   unlock: door             # door | gate | both (which buttons), default door
 *   event_entity: event.tor_doorbell   # optional: reload the moment it changes
 *   ack_entity: input_datetime.door_log_read   # optional: a Read button that stores "read up to now" (#39)
 *   unread_only: true        # with ack_entity: show only what came after it, default false
 *   talk: true               # the Answer row to talk with the door station, default true
 *                            # (shown only when Home Assistant can talk: pyezvizapi 3.1+)
 *   play_sound: true         # play the door station's sound during a call, default true
 *   duck: true               # turn the door's sound down while you speak, default true
 *
 * The labels follow the language of Home Assistant (English, French, German;
 * English for the others). Any of them can be set with `labels:`, e.g.
 *   labels: { day: "Auj.", read: "Vu", answer: "Décrocher" }
 * (the keys are those of TEXTS below and of the talk card).
 *
 * Everything the cloud sends is put on the page as text, never as HTML.
 */
const DOMAIN = "ezviz_instant_bell";

// The talk card lives next to this file; this file is the one registered as a
// dashboard resource, so it brings the talk card along (same version query).
import(new URL(`./ezviz-talk-card.js${new URL(import.meta.url).search}`, import.meta.url).href)
  .catch((err) => console.warn("EZVIZ talk card could not be loaded", err));
const pad = (n) => String(n).padStart(2, "0");
const REFRESH_MS = 60000;
const KIND_KEYS = ["all", "ring", "unlock", "motion", "other"];

// Card texts by language; {x} is filled in. Missing keys fall back to English.
const TEXTS = {
  en: {
    title: "Visitors", all: "All", ring: "Rings", unlock: "Unlocks", motion: "Motion", other: "Other",
    badge_ring: "Ring", badge_unlock: "Unlock", badge_motion: "Motion", badge_other: "Other",
    open_door: "Open door", open_gate: "Open gate", confirm_door: "Open the door?", confirm_gate: "Open the gate?",
    refresh: "Refresh", unread: "Unread", every: "All", read: "Read", read_at: "Read at {time}",
    read_tip: "Mark everything up to now as read", unread_tip: "Show only what came after the last Read, or everything",
    today: "Today", yesterday: "Yesterday", unknown_day: "Unknown day", day: "D", day_n: "D-{n}",
    nothing_new: "Nothing new since the last Read.", nothing: "Nothing in this period.", loading: "Loading…",
    video: "{n} s video", close: "Close", partial: "Some days could not be read from EZVIZ.",
    need_serial: "Set `serial` on the card to use the open button", open_failed: "Could not open",
    load_failed: "Could not load the log", read_failed: "Could not mark the log as read",
  },
  fr: {
    title: "Visiteurs", all: "Tous", ring: "Sonneries", unlock: "Ouvertures", motion: "Mouvements", other: "Autres",
    badge_ring: "Sonnerie", badge_unlock: "Ouverture", badge_motion: "Mouvement", badge_other: "Autre",
    open_door: "Ouvrir la porte", open_gate: "Ouvrir le portail", confirm_door: "Ouvrir la porte ?", confirm_gate: "Ouvrir le portail ?",
    refresh: "Actualiser", unread: "Non lus", every: "Tous", read: "Lu", read_at: "Lu à {time}",
    read_tip: "Tout marquer comme lu jusqu'à maintenant", unread_tip: "Afficher seulement ce qui est arrivé après le dernier « Lu », ou tout",
    today: "Aujourd'hui", yesterday: "Hier", unknown_day: "Jour inconnu", day: "J", day_n: "J-{n}",
    nothing_new: "Rien de nouveau depuis le dernier « Lu ».", nothing: "Rien sur cette période.", loading: "Chargement…",
    video: "vidéo de {n} s", close: "Fermer", partial: "Certains jours n'ont pas pu être lus chez EZVIZ.",
    need_serial: "Indiquez `serial` sur la carte pour utiliser le bouton d'ouverture", open_failed: "Ouverture impossible",
    load_failed: "Impossible de charger le journal", read_failed: "Impossible de marquer le journal comme lu",
  },
  de: {
    title: "Besucher", all: "Alle", ring: "Klingeln", unlock: "Öffnungen", motion: "Bewegung", other: "Sonstiges",
    badge_ring: "Klingeln", badge_unlock: "Geöffnet", badge_motion: "Bewegung", badge_other: "Sonstiges",
    open_door: "Tür öffnen", open_gate: "Tor öffnen", confirm_door: "Tür öffnen?", confirm_gate: "Tor öffnen?",
    refresh: "Aktualisieren", unread: "Ungelesen", every: "Alle", read: "Gelesen", read_at: "Gelesen um {time}",
    read_tip: "Alles bis jetzt als gelesen markieren", unread_tip: "Nur zeigen, was nach dem letzten „Gelesen“ kam, oder alles",
    today: "Heute", yesterday: "Gestern", unknown_day: "Unbekannter Tag", day: "T", day_n: "T-{n}",
    nothing_new: "Nichts Neues seit dem letzten „Gelesen“.", nothing: "Nichts in diesem Zeitraum.", loading: "Lädt…",
    video: "{n} s Video", close: "Schließen", partial: "Manche Tage konnten nicht von EZVIZ gelesen werden.",
    need_serial: "`serial` in der Karte angeben, um den Öffnen-Knopf zu nutzen", open_failed: "Öffnen fehlgeschlagen",
    load_failed: "Das Protokoll konnte nicht geladen werden", read_failed: "Konnte nicht als gelesen markiert werden",
  },
};

function language(hass) {
  const lang = ((hass && ((hass.locale && hass.locale.language) || hass.language)) || "en").toLowerCase();
  return TEXTS[lang] ? lang : TEXTS[lang.split("-")[0]] ? lang.split("-")[0] : "en";
}

const css = `
  :host { display: block; }
  ha-card { overflow: hidden; }
  .head { display: flex; align-items: center; gap: 8px; padding: 12px 16px 4px; }
  .head h2 { flex: 1; margin: 0; font-size: 1.2em; font-weight: 500; }
  button { font: inherit; cursor: pointer; border: 1px solid var(--divider-color); border-radius: 16px;
    background: transparent; color: var(--primary-text-color); padding: 4px 12px; }
  button.on { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: transparent; }
  button.open { background: var(--error-color, #db4437); color: #fff; border-color: transparent; }
  button:disabled { opacity: .5; cursor: default; }
  .chips { display: flex; gap: 6px; padding: 4px 16px 8px; flex-wrap: wrap; align-items: center; }
  .chips .read { font-size: .85em; color: var(--secondary-text-color); }
  .row.unread .t::after { content: " •"; color: var(--primary-color); }
  .day { padding: 8px 16px 2px; font-size: .85em; color: var(--secondary-text-color); text-transform: uppercase; }
  .row { display: flex; gap: 12px; align-items: center; padding: 8px 16px; cursor: pointer; }
  .row:hover { background: var(--secondary-background-color); }
  .thumb { width: 84px; height: 56px; border-radius: 6px; object-fit: cover; flex: none;
    background: var(--secondary-background-color); }
  .meta { flex: 1; min-width: 0; }
  .meta .t { font-weight: 500; }
  .meta .s { font-size: .85em; color: var(--secondary-text-color);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .badge { font-size: .75em; padding: 1px 8px; border-radius: 10px; flex: none;
    background: var(--secondary-background-color); color: var(--secondary-text-color); }
  .badge.ring { background: var(--warning-color, #ffa600); color: #000; }
  .badge.unlock { background: var(--success-color, #43a047); color: #fff; }
  .badge.motion { background: var(--info-color, #039be5); color: #fff; }
  .days { display: flex; gap: 6px; padding: 0 16px 8px; flex-wrap: wrap; }
  .msg { padding: 16px; color: var(--secondary-text-color); }
  .msg.err { color: var(--error-color, #db4437); }
  .overlay { position: fixed; inset: 0; z-index: 9; background: rgba(0,0,0,.8); display: flex;
    flex-direction: column; align-items: center; justify-content: center; gap: 12px; padding: 16px; }
  .overlay img, .overlay video { max-width: 100%; max-height: 70vh; border-radius: 8px; background: #000; }
  .overlay .cap { color: #fff; }
  .overlay .bar { display: flex; gap: 8px; }
  .overlay button { color: #fff; border-color: #fff; }
`;

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node[key] = value;
  }
  for (const child of children) node.append(child);
  return node;
}

class EzvizVisitorLogCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._items = [];
    this._filter = "all";
    this._error = "";
    this._loaded = false;
    this._watched = undefined;
    this._busy = false;
    this._timer = null;
    this._overlay = null;
    this._stale = false;
    this._day = 0; // the day shown with day_picker: 0 = today, 1 = yesterday ...
    this._camera = null;
    this._lang = "en";
  }

  _t(key, values = {}) {
    const own = this._config && this._config.labels && this._config.labels[key];
    const text = own || (TEXTS[this._lang] && TEXTS[this._lang][key]) || TEXTS.en[key] || key;
    return text.replace(/\{(\w+)\}/g, (_m, name) => String(values[name] ?? ""));
  }

  setConfig(config) {
    const days = Number(config.days ?? 1);
    if (!Number.isInteger(days) || days < 0 || days > 7) throw new Error("days must be 0 to 7");
    this._config = { show_unlock: true, unlock: "door", unread_only: false, ...config, days };
    this._unreadOnly = !!(this._config.ack_entity && this._config.unread_only);
    this._day = 0;
    if (this._camera && this._cameraFor !== this._config.camera_entity) this._camera = null;
    this._loaded = false;
    this._render();
  }

  getCardSize() { return 6; }

  static getStubConfig() { return { days: 1 }; }

  set hass(hass) {
    this._hass = hass;
    if (this._talk) this._talk.hass = hass;
    if (this._camera) this._camera.hass = hass;
    const lang = language(hass);
    if (lang !== this._lang) { this._lang = lang; if (!this._overlay) this._render(); }
    const entity = this._config && this._config.event_entity;
    const seen = entity && hass.states[entity] ? hass.states[entity].last_changed : undefined;
    const ack = this._ackTime();
    if (ack !== this._ackShown) { this._ackShown = ack; if (this._loaded && !this._overlay) this._render(); }
    if (!this._loaded) this._load();
    else if (entity && seen !== this._watched) this._load();
    this._watched = seen;
  }

  connectedCallback() {
    this._timer = setInterval(() => this._hass && this._load(), REFRESH_MS);
  }

  disconnectedCallback() {
    clearInterval(this._timer);
    this._timer = null;
  }

  async _load() {
    if (this._busy || !this._hass || !this._config) return;
    if (!this._config.days) { this._loaded = true; return; } // no list: nothing to fetch
    this._busy = true;
    this._loaded = true;
    try {
      const msg = { type: `${DOMAIN}/visitor_log`, days: this._config.days };
      if (this._config.serial) msg.serial = this._config.serial;
      const answer = await this._hass.callWS(msg);
      this._items = answer.items;
      this._partial = answer.partial;
      this._doors = answer.doors;
      this._error = "";
    } catch (err) {
      this._error = (err && err.message) || this._t("load_failed");
    } finally {
      this._busy = false;
      // Redrawing would throw away a video that is playing; do it when it is closed.
      if (this._overlay) this._stale = true;
      else this._render();
    }
  }

  // When the log was last marked read (ms since 1970), from the input_datetime helper; 0 when never.
  _ackTime() {
    const entity = this._config && this._config.ack_entity;
    const state = entity && this._hass && this._hass.states[entity];
    if (!state || ["unknown", "unavailable", ""].includes(state.state)) return 0;
    if (typeof state.attributes.timestamp === "number" && state.attributes.has_date) return state.attributes.timestamp * 1000;
    const parsed = Date.parse(state.state.replace(" ", "T"));
    return Number.isNaN(parsed) ? 0 : parsed;
  }

  async _markRead() {
    const now = new Date();
    const datetime = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())} ` +
      `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
    try {
      await this._hass.callService("input_datetime", "set_datetime", { entity_id: this._config.ack_entity, datetime });
    } catch (err) {
      this._error = (err && err.message) || this._t("read_failed");
      this._render();
    }
  }

  _unread(item) {
    const ack = this._ackTime();
    return !ack || !item.time || new Date(item.time).getTime() > ack;
  }

  async _open(what) {
    const serial = this._config.serial || (this._doors && this._doors.length === 1 ? this._doors[0].serial : "");
    if (!serial) { this._error = this._t("need_serial"); this._render(); return; }
    if (!window.confirm(this._t(`confirm_${what}`))) return;
    try {
      await this._hass.callService(DOMAIN, `unlock_${what}`, { serial });
    } catch (err) {
      this._error = (err && err.message) || this._t("open_failed");
      this._render();
    }
  }

  _show(item) {
    const bar = el("div", { class: "bar" });
    const close = () => {
      overlay.remove();
      this._overlay = null;
      if (this._stale) { this._stale = false; this._render(); }
    };
    bar.append(el("button", { textContent: this._t("close"), onclick: close }));
    const overlay = el("div", { class: "overlay", onclick: (e) => { if (e.target === overlay) close(); } });
    if (item.clip) {
      overlay.append(el("video", { src: item.clip, controls: true, autoplay: true, poster: item.picture || "" }));
    } else if (item.picture) {
      overlay.append(el("img", { src: item.picture, alt: "" }));
    }
    overlay.append(el("div", { class: "cap" }, this._when(item.time) + "  " + (item.title || "")), bar);
    this._overlay = overlay;
    this.shadowRoot.append(overlay);
  }

  _when(iso) {
    if (!iso) return "--:--";
    return new Date(iso).toLocaleTimeString(this._lang, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  _dayLabel(iso) {
    if (!iso) return this._t("unknown_day");
    const back = this._daysBack(iso);
    if (back === 0) return this._t("today");
    if (back === 1) return this._t("yesterday");
    return new Date(iso).toLocaleDateString(this._lang, { weekday: "short", day: "numeric", month: "short" });
  }

  // How many days before today (local time) something happened: 0 today, 1 yesterday ...
  _daysBack(iso) {
    const day = new Date(iso);
    const start = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    return Math.round((start(new Date()) - start(day)) / 86400000);
  }

  // The live picture at the top: Home Assistant's own picture-entity card, kept across redraws.
  _cameraRow() {
    const entity = this._config.camera_entity;
    if (!entity) return null;
    if (!this._camera && !this._cameraLoading && window.loadCardHelpers) {
      this._cameraLoading = true;
      window.loadCardHelpers().then((helpers) => {
        this._camera = helpers.createCardElement({
          type: "picture-entity", entity, camera_view: "live", show_name: false, show_state: false,
        });
        this._cameraFor = entity;
        if (this._hass) this._camera.hass = this._hass;
        this._cameraLoading = false;
        if (!this._overlay) this._render();
      }).catch(() => { this._cameraLoading = false; });
    }
    return this._camera;
  }

  // The Answer row: the talk card in its embedded form, kept across redraws so
  // a refresh of the list does not end a call.
  _talkRow() {
    if (!this._talk) {
      if (!customElements.get("ezviz-talk-card")) {
        customElements.whenDefined("ezviz-talk-card").then(() => this._render());
        return null;
      }
      this._talk = document.createElement("ezviz-talk-card");
    }
    const serial = this._config.serial || "";
    const key = `${serial}|${this._config.play_sound}|${this._config.duck}|${JSON.stringify(this._config.labels || {})}`;
    if (this._talkKey !== key) {
      this._talkKey = key;
      const config = { embedded: true, show_unlock: false, play_sound: this._config.play_sound !== false,
        duck: this._config.duck !== false };
      if (this._config.labels) config.labels = this._config.labels; // the same labels: map serves both
      if (serial) config.serial = serial;
      this._talk.setConfig(config);
    }
    if (this._hass) this._talk.hass = this._hass;
    return this._talk;
  }

  _render() {
    const root = this.shadowRoot;
    root.replaceChildren(el("style", { textContent: css }));
    if (!this._config) return;
    const card = el("ha-card");
    const camera = this._cameraRow();
    if (camera) card.append(camera);
    const head = el("div", { class: "head" }, el("h2", { textContent: this._config.title || this._t("title") }));
    const unlock = this._config.show_unlock === false ? "none" : this._config.unlock || "door";
    if (unlock === "door" || unlock === "both") {
      head.append(el("button", { class: "open", textContent: this._t("open_door"), onclick: () => this._open("door") }));
    }
    if (unlock === "gate" || unlock === "both") {
      head.append(el("button", { class: "open", textContent: this._t("open_gate"), onclick: () => this._open("gate") }));
    }
    if (this._config.days) {
      head.append(el("button", { textContent: "↻", title: this._t("refresh"), disabled: this._busy, onclick: () => this._load() }));
    }
    card.append(head);
    if (this._config.talk !== false) {
      const talk = this._talkRow();
      if (talk) card.append(talk);
    }
    if (!this._config.days) { root.append(card); return; } // days: 0, no list

    // D, D-1 ... : one day at a time. Today keeps the unread-first view; an older day shows everything.
    const picking = this._config.day_picker && this._config.days > 1;
    if (picking) {
      const days = el("div", { class: "days" });
      for (let n = 0; n < this._config.days; n++) {
        days.append(el("button", { class: n === this._day ? "on" : "", textContent: n ? this._t("day_n", { n }) : this._t("day"),
          onclick: () => {
            this._day = n;
            this._unreadOnly = n === 0 && !!(this._config.ack_entity && this._config.unread_only);
            this._render();
          } }));
      }
      card.append(days);
    }

    const chips = el("div", { class: "chips" });
    for (const key of KIND_KEYS) {
      chips.append(el("button", { class: key === this._filter ? "on" : "", textContent: this._t(key),
        onclick: () => { this._filter = key; this._render(); } }));
    }
    if (this._config.ack_entity) {
      const ack = this._ackTime();
      chips.append(el("span", { style: "flex:1" }));
      chips.append(el("button", { class: this._unreadOnly ? "on" : "", textContent: this._unreadOnly ? this._t("unread") : this._t("every"),
        title: this._t("unread_tip"),
        onclick: () => { this._unreadOnly = !this._unreadOnly; this._render(); } }));
      chips.append(el("button", { textContent: this._t("read"), title: this._t("read_tip"), onclick: () => this._markRead() }));
      if (ack) {
        const at = new Date(ack);
        const label = at.toDateString() === new Date().toDateString()
          ? at.toLocaleTimeString(this._lang, { hour: "2-digit", minute: "2-digit" })
          : at.toLocaleString(this._lang, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
        chips.append(el("span", { class: "read", textContent: this._t("read_at", { time: label }) }));
      }
    }
    card.append(chips);

    if (this._error) card.append(el("div", { class: "msg err", textContent: this._error }));
    const shown = this._items.filter((i) => (this._filter === "all" || i.kind === this._filter)
      && (!this._unreadOnly || this._unread(i))
      && (!picking || (i.time && this._daysBack(i.time) === this._day)));
    if (!this._error && !shown.length) {
      const empty = this._unreadOnly ? this._t("nothing_new") : this._t("nothing");
      card.append(el("div", { class: "msg", textContent: this._loaded && !this._busy ? empty : this._t("loading") }));
    }
    let lastDay = "";
    for (const item of shown) {
      const label = this._dayLabel(item.time);
      if (!picking && label !== lastDay) { card.append(el("div", { class: "day", textContent: label })); lastDay = label; }
      const playable = item.clip || item.picture;
      const thumb = item.picture
        ? el("img", { class: "thumb", src: item.picture, loading: "lazy", alt: "" })
        : el("div", { class: "thumb" });
      const sub = [item.title, item.clip_seconds ? this._t("video", { n: item.clip_seconds }) : ""].filter(Boolean).join(" · ");
      const row = el("div", { class: this._config.ack_entity && this._unread(item) ? "row unread" : "row", onclick: () => playable && this._show(item) },
        thumb,
        el("div", { class: "meta" }, el("div", { class: "t", textContent: this._when(item.time) }), el("div", { class: "s", textContent: sub })),
        el("span", { class: `badge ${item.kind}`, textContent: this._t(`badge_${item.kind}`) }));
      card.append(row);
    }
    if (this._partial) card.append(el("div", { class: "msg", textContent: this._t("partial") }));
    root.append(card);
  }
}

if (!customElements.get("ezviz-visitor-log-card")) {
  customElements.define("ezviz-visitor-log-card", EzvizVisitorLogCard);
}
window.customCards = window.customCards || [];
window.customCards.push({
  type: "ezviz-visitor-log-card",
  name: "EZVIZ visitor log",
  description: "Rings, unlocks and motion with their pictures and recordings; Open door, talk and the live picture.",
});
