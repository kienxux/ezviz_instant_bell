/*
 * Talk card for EZVIZ HP7 / CP7 Video Intercom: answer the door from Home Assistant.
 *
 *   type: custom:ezviz-talk-card
 *   title: Door                         # optional
 *   serial: BE0000001-BE0000002         # optional when there is one door station
 *   camera_entity: camera.door_live     # optional: the live picture above the buttons
 *   show_unlock: true                   # Open door button, default true
 *
 * The visitor log card shows the same Answer row (its option `talk: false`
 * hides it).
 *   duck: true                          # turn the door's sound down while you speak
 *                                       # (your own echo from the door), default true
 *   play_sound: true                    # play the door station's sound; false when you
 *                                       # listen through the live video instead
 *
 * Needs pyezvizapi 3.1 or later on the Home Assistant side. The microphone only
 * works when Home Assistant is opened over HTTPS (or on localhost): browsers
 * give no microphone to plain-HTTP pages. Without it the card still lets you
 * hear the door station.
 */
const DOMAIN = "ezviz_instant_bell";
const RATE = 16000; // what Home Assistant expects and sends: 16 kHz mono PCM16
const CHUNK = 1600; // 100 ms of microphone audio per message
const MAX_AHEAD = 0.5; // seconds of door audio queued before old audio is dropped
const LEAD = 0.15; // seconds of door audio kept queued against network jitter
// The talk channel of the door station is quiet (about -40 dBFS on a CPD5);
// it is raised towards TARGET, by at most MAX_GAIN, and a limiter catches peaks.
const TARGET = 0.1;
const MAX_GAIN = 30;
// Ducking: while you speak, and for DUCK_HOLD seconds after (your voice comes
// back from the door's microphone about a network round trip later), the
// door's sound is turned down to DUCK_LEVEL and the automatic gain stops
// learning, so it does not raise your own echo.
const SPEAK_RMS = 0.02; // microphone loudness that counts as speaking (about -34 dBFS)
const DUCK_HOLD = 1.2;
const DUCK_LEVEL = 0.15;

// Texts by language (the language of Home Assistant); missing keys fall back to English.
const TEXTS = {
  en: {
    idle: "Not connected", connecting: "Calling the door station…", renewing: "Renewing the call…",
    talking: "Connected", ended: "Call ended",
    library: "Talk needs pyezvizapi 3.1 or later in Home Assistant (a newer Home Assistant release ships it).",
    pyav: "Talk needs PyAV (the av package) in Home Assistant.",
    answer: "Answer", hang_up: "Hang up", mute: "Mute", unmute: "Unmute", open_door: "Open door",
    confirm_door: "Open the door?", door: "Door", no_door: "No door station found (check `serial`).",
    not_available: "Talk is not available", start_failed: "Could not start the call", call_failed: "The call failed",
    no_mic_http: "Microphone off: open Home Assistant over HTTPS to talk. You can still listen.",
    no_mic: "Microphone off: {reason}. You can still listen.",
    no_sound_back: "The door station sends no sound back in this call; you can still be heard.",
    need_serial: "Set `serial` on the card to use the open button", open_failed: "Could not open",
  },
  fr: {
    idle: "Non connecté", connecting: "Appel de la platine…", renewing: "Renouvellement de l'appel…",
    talking: "Connecté", ended: "Appel terminé",
    library: "L'interphonie demande pyezvizapi 3.1 ou plus récent dans Home Assistant (une version plus récente de Home Assistant l'apporte).",
    pyav: "L'interphonie demande PyAV (le paquet av) dans Home Assistant.",
    answer: "Répondre", hang_up: "Raccrocher", mute: "Couper le micro", unmute: "Réactiver le micro", open_door: "Ouvrir la porte",
    confirm_door: "Ouvrir la porte ?", door: "Porte", no_door: "Aucune platine trouvée (vérifiez `serial`).",
    not_available: "L'interphonie n'est pas disponible", start_failed: "Impossible de démarrer l'appel", call_failed: "L'appel a échoué",
    no_mic_http: "Micro coupé : ouvrez Home Assistant en HTTPS pour parler. Vous pouvez quand même écouter.",
    no_mic: "Micro coupé : {reason}. Vous pouvez quand même écouter.",
    no_sound_back: "La platine n'envoie pas de son pendant cet appel ; on vous entend quand même.",
    need_serial: "Indiquez `serial` sur la carte pour utiliser le bouton d'ouverture", open_failed: "Ouverture impossible",
  },
  de: {
    idle: "Nicht verbunden", connecting: "Türstation wird angerufen…", renewing: "Gespräch wird erneuert…",
    talking: "Verbunden", ended: "Gespräch beendet",
    library: "Sprechen braucht pyezvizapi 3.1 oder neuer in Home Assistant (eine neuere Home-Assistant-Version bringt es mit).",
    pyav: "Sprechen braucht PyAV (das Paket av) in Home Assistant.",
    answer: "Annehmen", hang_up: "Auflegen", mute: "Stumm", unmute: "Mikrofon an", open_door: "Tür öffnen",
    confirm_door: "Tür öffnen?", door: "Tür", no_door: "Keine Türstation gefunden (`serial` prüfen).",
    not_available: "Sprechen ist nicht verfügbar", start_failed: "Das Gespräch konnte nicht beginnen", call_failed: "Das Gespräch ist fehlgeschlagen",
    no_mic_http: "Mikrofon aus: Home Assistant über HTTPS öffnen, um zu sprechen. Zuhören geht trotzdem.",
    no_mic: "Mikrofon aus: {reason}. Zuhören geht trotzdem.",
    no_sound_back: "Die Türstation sendet in diesem Gespräch keinen Ton; Sie sind trotzdem zu hören.",
    need_serial: "`serial` in der Karte angeben, um den Öffnen-Knopf zu nutzen", open_failed: "Öffnen fehlgeschlagen",
  },
};

function language(hass) {
  const lang = ((hass && ((hass.locale && hass.locale.language) || hass.language)) || "en").toLowerCase();
  return TEXTS[lang] ? lang : TEXTS[lang.split("-")[0]] ? lang.split("-")[0] : "en";
}

const css = `
  :host { display: block; }
  ha-card { overflow: hidden; }
  .head { display: flex; align-items: center; padding: 12px 16px 4px; }
  .head h2 { flex: 1; margin: 0; font-size: 1.2em; font-weight: 500; }
  .bar { display: flex; gap: 8px; padding: 8px 16px 12px; flex-wrap: wrap; align-items: center; }
  button { font: inherit; cursor: pointer; border: 1px solid var(--divider-color); border-radius: 18px;
    background: transparent; color: var(--primary-text-color); padding: 6px 16px; }
  button.go { background: var(--success-color, #43a047); color: #fff; border-color: transparent; }
  button.stop { background: var(--error-color, #db4437); color: #fff; border-color: transparent; }
  button.on { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: transparent; }
  button:disabled { opacity: .5; cursor: default; }
  .status { flex: 1; min-width: 8em; font-size: .9em; color: var(--secondary-text-color); }
  .msg { padding: 0 16px 12px; font-size: .85em; color: var(--secondary-text-color); }
  .msg.err { color: var(--error-color, #db4437); }
  .level { height: 4px; margin: 0 16px 8px; background: var(--secondary-background-color); border-radius: 2px; overflow: hidden; }
  .level div { height: 100%; width: 0; background: var(--success-color, #43a047); transition: width .1s; }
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

// Runs in the audio thread: hands the microphone samples to the page.
const WORKLET = `
class EzvizMic extends AudioWorkletProcessor {
  process(inputs) {
    const input = inputs[0];
    if (input && input[0] && input[0].length) this.port.postMessage(input[0].slice(0));
    return true;
  }
}
registerProcessor("ezviz-mic", EzvizMic);
`;

function toBase64(int16) {
  const bytes = new Uint8Array(int16.buffer, int16.byteOffset, int16.byteLength);
  let text = "";
  for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(text);
}

function fromBase64(text) {
  const raw = atob(text);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  return new Int16Array(bytes.buffer, 0, bytes.length >> 1);
}

class EzvizTalkCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._state = "idle";
    this._lang = "en";
    this._error = "";
    this._note = "";
    this._muted = false;
    this._unsub = null;
    this._talkId = null;
    this._ctx = null;
    this._stream = null;
    this._node = null;
    this._source = null;
    this._playAt = 0;
    this._carry = 0; // resampler position between microphone blocks
    this._out = new Int16Array(CHUNK);
    this._outLen = 0;
    this._info = null;
    this._camera = null;
  }

  setConfig(config) {
    this._config = { show_unlock: true, ...config };
    this._camera = null;
    this._render();
  }

  getCardSize() { return this._config && this._config.camera_entity ? 6 : 2; }

  static getStubConfig() { return {}; }

  _t(key, values = {}) {
    const own = this._config && this._config.labels && this._config.labels[key];
    const text = own || (TEXTS[this._lang] && TEXTS[this._lang][key]) || TEXTS.en[key] || key;
    return text.replace(/\{(\w+)\}/g, (_m, name) => String(values[name] ?? ""));
  }

  set hass(hass) {
    this._hass = hass;
    const lang = language(hass);
    if (lang !== this._lang) { this._lang = lang; this._render(); }
    if (this._camera) this._camera.hass = hass;
    if (!this._info) this._loadInfo();
  }

  disconnectedCallback() {
    // Inside the visitor log card this element is taken out and put back on
    // every redraw: only a card that stays out hangs up.
    setTimeout(() => { if (!this.isConnected) this._hangUp(); }, 0);
  }

  async _loadInfo() {
    this._info = { loading: true };
    try {
      const msg = { type: `${DOMAIN}/talk/info` };
      if (this._config.serial) msg.serial = this._config.serial;
      this._info = await this._hass.callWS(msg);
      if (!this._info.doors.length) this._error = this._t("no_door");
    } catch (err) {
      this._info = { doors: [], unavailable: null };
      this._error = (err && err.message) || this._t("not_available");
    }
    this._render();
  }

  async _answer() {
    if (this._unsub) return;
    this._error = "";
    this._note = "";
    this._state = "connecting";
    this._render();
    // Both need the click: browsers start audio only after a user action.
    this._ctx = new AudioContext();
    this._playAt = 0;
    this._env = 0;
    this._gainValue = 1;
    this._gain = this._ctx.createGain();
    const limiter = this._ctx.createDynamicsCompressor();
    limiter.threshold.value = -6;
    limiter.knee.value = 0;
    limiter.ratio.value = 20;
    limiter.attack.value = 0.003;
    limiter.release.value = 0.15;
    this._gain.connect(limiter);
    limiter.connect(this._ctx.destination);
    await this._ctx.resume();
    this._startMic(); // runs alongside; the call works without a microphone too
    try {
      const msg = { type: `${DOMAIN}/talk/start` };
      if (this._config.serial) msg.serial = this._config.serial;
      if (this._config.play_sound === false) msg.sound = false;
      this._unsub = await this._hass.connection.subscribeMessage((event) => this._onEvent(event), msg);
    } catch (err) {
      this._error = (err && err.message) || this._t("start_failed");
      this._hangUp();
    }
  }

  async _startMic() {
    if (!window.isSecureContext || !navigator.mediaDevices) {
      this._note = this._t("no_mic_http");
      this._render();
      return;
    }
    try {
      this._stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      if (!this._ctx) { this._stopMic(); return; } // hung up meanwhile
      const url = URL.createObjectURL(new Blob([WORKLET], { type: "application/javascript" }));
      await this._ctx.audioWorklet.addModule(url);
      URL.revokeObjectURL(url);
      if (!this._ctx) { this._stopMic(); return; }
      this._source = this._ctx.createMediaStreamSource(this._stream);
      this._node = new AudioWorkletNode(this._ctx, "ezviz-mic");
      this._node.port.onmessage = (e) => this._onMic(e.data);
      this._source.connect(this._node);
      this._render();
    } catch (err) {
      this._note = this._t("no_mic", { reason: (err && err.message) || err });
      this._stopMic();
      this._render();
    }
  }

  _stopMic() {
    if (this._source) this._source.disconnect();
    if (this._node) this._node.port.onmessage = null;
    if (this._stream) this._stream.getTracks().forEach((t) => t.stop());
    this._source = this._node = this._stream = null;
  }

  // Resample a block of the context's rate to 16 kHz and send it in 100 ms chunks.
  _onMic(block) {
    if (!this._ctx || this._talkId === null || this._state !== "talking") return;
    const step = this._ctx.sampleRate / RATE;
    let peak = 0;
    let energy = 0;
    for (let i = 0; i < block.length; i++) energy += block[i] * block[i];
    // Smoothed loudness: the audio thread hands over blocks of a few milliseconds.
    this._micLevel = 0.8 * (this._micLevel || 0) + 0.2 * Math.sqrt(energy / Math.max(1, block.length));
    if (!this._muted && this._micLevel > SPEAK_RMS) this._speakingUntil = this._ctx.currentTime + DUCK_HOLD;
    let pos = this._carry;
    for (; pos < block.length - 1; pos += step) {
      const i = Math.floor(pos);
      const frac = pos - i;
      let v = this._muted ? 0 : block[i] + (block[i + 1] - block[i]) * frac;
      v = Math.max(-1, Math.min(1, v));
      peak = Math.max(peak, Math.abs(v));
      this._out[this._outLen++] = v < 0 ? v * 0x8000 : v * 0x7fff;
      if (this._outLen === CHUNK) {
        this._hass.connection.sendMessage({ type: `${DOMAIN}/talk/audio`, talk_id: this._talkId, data: toBase64(this._out) });
        this._outLen = 0;
      }
    }
    this._carry = pos - (block.length - 1);
    const level = this.shadowRoot.querySelector(".level div");
    if (level) level.style.width = `${Math.round(Math.min(1, peak * 2) * 100)}%`;
  }

  _onEvent(event) {
    if (event.talk_id !== undefined) this._talkId = event.talk_id;
    if (event.audio) { this._play(event.audio); return; }
    if (event.stats) { this._stats = event.stats; this._showStats(); return; }
    if (event.state) {
      if (event.state === "error") {
        this._error = event.detail || this._t("call_failed");
        this._hangUp();
        return;
      }
      if (event.state === "ended") { this._hangUp(); return; }
      this._state = event.state;
      this._detail = event.detail || "";
      if (event.receive === false && event.state === "talking") {
        this._note = this._t("no_sound_back");
      }
      this._render();
    }
  }

  // A small line under the buttons: what reaches Home Assistant and what comes back.
  _showStats() {
    const line = this.shadowRoot.querySelector(".stats");
    const st = this._stats;
    if (!line || !st) return;
    const kb = (n) => `${Math.round(n / 1024)} kB`;
    const level = (p) => (p > 300 ? "sound" : "silence");
    line.textContent = `You → door: ${kb(st.mic_bytes)} (${level(st.mic_peak)}), ${st.units_out} sent · ` +
      `Door → you: ${st.units_in} received, ${kb(st.sound_bytes)} (${level(st.sound_peak)}), played ${this._played || 0}, gain ×${Math.round(this._gainValue || 1)}${this._ducking ? " (turned down while you speak)" : ""}`;
  }

  _play(text) {
    if (!this._ctx) return;
    const pcm = fromBase64(text);
    if (!pcm.length) return;
    const buffer = this._ctx.createBuffer(1, pcm.length, RATE);
    const data = buffer.getChannelData(0);
    let sum = 0;
    for (let i = 0; i < pcm.length; i++) { data[i] = pcm[i] / 0x8000; sum += data[i] * data[i]; }
    const now = this._ctx.currentTime;
    // Automatic gain: follow the loudness (fast up, slow down) and aim at TARGET.
    const rms = Math.sqrt(sum / pcm.length);
    this._ducking = this._config.duck !== false && now < (this._speakingUntil || 0);
    if (this._ducking) {
      // Your own voice is coming back: turn it down fast, and keep the gain as it was.
      this._gain.gain.setTargetAtTime(this._gainValue * DUCK_LEVEL, now, 0.03);
    } else {
      this._env = Math.max(rms, this._env * 0.98);
      this._gainValue = Math.min(MAX_GAIN, Math.max(1, TARGET / Math.max(this._env, 1e-4)));
      this._gain.gain.setTargetAtTime(this._gainValue, now, 0.2);
    }
    if (this._playAt < now + 0.02 || this._playAt > now + MAX_AHEAD) this._playAt = now + LEAD;
    const node = this._ctx.createBufferSource();
    node.buffer = buffer;
    node.connect(this._gain);
    node.start(this._playAt);
    this._played = (this._played || 0) + 1;
    this._playAt += buffer.duration;
  }

  _hangUp() {
    this._speakingUntil = 0;
    this._micLevel = 0;
    this._ducking = false;
    const unsub = this._unsub;
    this._unsub = null;
    if (unsub) unsub().catch(() => {});
    this._stopMic();
    if (this._ctx) this._ctx.close().catch(() => {});
    this._ctx = null;
    this._talkId = null;
    this._stats = null;
    this._played = 0;
    this._outLen = 0;
    this._carry = 0;
    this._state = this._error ? "idle" : this._state === "idle" ? "idle" : "ended";
    this._render();
  }

  async _open() {
    const doors = (this._info && this._info.doors) || [];
    const serial = this._config.serial || (doors.length === 1 ? doors[0].serial : "");
    if (!serial) { this._error = this._t("need_serial"); this._render(); return; }
    if (!window.confirm(this._t("confirm_door"))) return;
    try {
      await this._hass.callService(DOMAIN, "unlock_door", { serial });
    } catch (err) {
      this._error = (err && err.message) || this._t("open_failed");
      this._render();
    }
  }

  async _cameraCard() {
    if (this._camera || !this._config.camera_entity || !window.loadCardHelpers) return this._camera;
    const helpers = await window.loadCardHelpers();
    this._camera = helpers.createCardElement({
      type: "picture-entity", entity: this._config.camera_entity, camera_view: "live",
      show_name: false, show_state: false,
    });
    if (this._hass) this._camera.hass = this._hass;
    this._render();
    return this._camera;
  }

  _render() {
    const root = this.shadowRoot;
    if (!this._config) return;
    const embedded = !!this._config.embedded;
    const unavailableHere = this._info && this._info.unavailable;
    if (embedded && (!this._info || this._info.loading || unavailableHere || !this._info.doors.length)) {
      root.replaceChildren(); // inside the visitor log card: no talk row when talk cannot work
      return;
    }
    const card = el(embedded ? "div" : "ha-card");
    if (this._config.camera_entity) {
      if (this._camera) card.append(this._camera);
      else this._cameraCard();
    }
    const name = this._config.title
      || (this._info && this._info.doors && this._info.doors.length === 1 ? this._info.doors[0].name : this._t("door"));
    if (!embedded) card.append(el("div", { class: "head" }, el("h2", { textContent: name })));

    const unavailable = this._info && this._info.unavailable;
    const active = this._unsub !== null || this._state === "connecting";
    const bar = el("div", { class: "bar" });
    if (!active) {
      bar.append(el("button", { class: "go", textContent: this._t("answer"), disabled: !!unavailable || !this._info || this._info.loading,
        onclick: () => this._answer() }));
    } else {
      bar.append(el("button", { class: "stop", textContent: this._t("hang_up"), onclick: () => this._hangUp() }));
      bar.append(el("button", { class: this._muted ? "on" : "", textContent: this._muted ? this._t("unmute") : this._t("mute"),
        disabled: !this._stream, onclick: () => { this._muted = !this._muted; this._render(); } }));
    }
    if (this._config.show_unlock !== false) {
      bar.append(el("button", { textContent: this._t("open_door"), onclick: () => this._open() }));
    }
    const status = this._t(this._state);
    bar.append(el("span", { class: "status", textContent: this._state === "talking" && this._detail ? `${status} (${this._detail})` : status }));
    card.append(bar);
    if (active && this._stream) card.append(el("div", { class: "level" }, el("div")));
    if (active) { card.append(el("div", { class: "msg stats" })); }
    if (unavailable) card.append(el("div", { class: "msg err", textContent: this._t(unavailable) }));
    if (this._error) card.append(el("div", { class: "msg err", textContent: this._error }));
    if (this._note) card.append(el("div", { class: "msg", textContent: this._note }));
    root.replaceChildren(el("style", { textContent: css }), card);
    this._showStats();
  }
}

if (!customElements.get("ezviz-talk-card")) {
  customElements.define("ezviz-talk-card", EzvizTalkCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "ezviz-talk-card",
    name: "EZVIZ talk",
    description: "Answer the door station: talk through the browser's microphone and hear the visitor.",
  });
}
