/**
 * Privacy-aware Comelit camera card.
 *
 * Positive intervals request one still through Home Assistant's camera proxy.
 * Zero embeds the normal live camera card. Work pauses whenever this element
 * or its browser tab is not visible.
 */
/** Mount the conversation only inside a visible, native modal dialog. */
class ComelitIntercomDialog extends HTMLElement {
  constructor() {
    super();
    this._open = false;
    this._generation = 0;
    this._card = null;
    this.attachShadow({mode: "open"});
  }
  set hass(value) {
    this._hass = value;
    if (this._card) this._card.hass = value;
  }
  async open(config, autoView, startCall = false) {
    this._open = true;
    const generation = ++this._generation;
    this.shadowRoot.innerHTML = `
      <style>
        :host { font-family:var(--primary-font-family,system-ui); }
        dialog { --comelit-source-ratio:1.6666667; --comelit-sidebar-width:320px;
          --comelit-desktop-video-height:min(calc(92dvh - 58px),calc((96vw - var(--comelit-sidebar-width) - 2px) / var(--comelit-source-ratio)));
          box-sizing:border-box; width:calc(var(--comelit-desktop-video-height) * var(--comelit-source-ratio) + var(--comelit-sidebar-width) + 2px);
          max-width:96vw; max-height:92dvh; padding:0; margin:auto;
          overflow:hidden; border:1px solid var(--divider-color,#ffffff25); border-radius:24px;
          background:var(--card-background-color,#101927); color:var(--primary-text-color,#fff); box-shadow:0 24px 90px #0007; }
        dialog::backdrop { background:#0009; backdrop-filter:blur(8px); }
        header { position:sticky; top:0; z-index:5; display:flex; align-items:center; justify-content:space-between;
          box-sizing:border-box; height:56px; min-height:56px; padding:4px 12px 4px 20px; background:var(--card-background-color,#101927); border-bottom:1px solid var(--divider-color,#ffffff18); }
        #content { height:var(--comelit-desktop-video-height); min-height:0; }
        h2 { margin:0; font-size:18px; font-weight:500; }
        #close { border:0; background:transparent; color:inherit; width:44px; height:44px; border-radius:50%; cursor:pointer; }
        #close:focus-visible { outline:3px solid var(--primary-color,#72b7ff); }
        @media(max-width:700px) { dialog { width:100dvw; height:100dvh; max-height:100dvh; margin:0; border:0; border-radius:0;
          overflow:auto; padding-bottom:env(safe-area-inset-bottom); } header { height:auto; padding-top:env(safe-area-inset-top); } #content { height:auto; } }
      </style>
      <dialog aria-labelledby="title"><header><h2 id="title"></h2><button id="close" aria-label="Close videoporter" autofocus><ha-icon icon="mdi:close"></ha-icon></button></header><div id="content"></div></dialog>`;
    const modal = this.shadowRoot.querySelector("dialog");
    this.shadowRoot.getElementById("title").textContent = config.title || "Videoporter";
    this.shadowRoot.getElementById("close").addEventListener("click", () => this.close());
    modal.addEventListener("cancel", event => { event.preventDefault(); this.close(); });
    modal.addEventListener("close", () => this.close());
    modal.addEventListener("click", event => { if (event.target === modal && (event.clientX < modal.getBoundingClientRect().left || event.clientX > modal.getBoundingClientRect().right || event.clientY < modal.getBoundingClientRect().top || event.clientY > modal.getBoundingClientRect().bottom)) this.close(); });
    modal.showModal();
    await customElements.whenDefined("comelit-doorbell-card");
    if (!this._open || generation !== this._generation || !this.isConnected) return;
    const card = document.createElement("comelit-doorbell-card");
    this._card = card;
    card.setConfig({...config, type:"custom:comelit-doorbell-card"});
    card.style.setProperty("--comelit-console-display", "grid");
    card.setAttribute("popup", "");
    card.style.setProperty("--comelit-console-columns", "minmax(0,1fr) 320px");
    card.addEventListener("comelit-video-ratio", event => {
      const ratio = event.detail?.ratio;
      if (Number.isFinite(ratio) && ratio >= 0.25 && ratio <= 4) {
        modal.style.setProperty("--comelit-source-ratio", String(ratio));
      }
    });
    card.style.setProperty("--comelit-heading-display", "none");
    card.style.setProperty("--comelit-card-radius", "0px");
    card.style.setProperty("--comelit-card-border", "none");
    card.hass = this._hass;
    this.shadowRoot.getElementById("content").appendChild(card);
    // The modal is visible before a scoped notification may request speech.
    const answerRequested = !autoView && !startCall && !!card._notificationRequest;
    if (autoView || startCall) card._consumeNotificationRequest();
    await card._pollHealth();
    if (!this._open || generation !== this._generation) return;
    if (startCall) {
      if (!card._occupied || card._owned) await card._answer();
    } else if (!answerRequested && (autoView || card._health?.ring_pending)) await card._view();
  }
  close(restoreRoute = true) {
    if (!this._open) return;
    this._open = false;
    ++this._generation;
    if (this._card) {
      this._card._leave();
      this._card.remove();
      this._card = null;
    }
    this.shadowRoot.querySelector("dialog")?.close();
    this.dispatchEvent(new CustomEvent("comelit-dialog-closed", {detail:{restoreRoute}, bubbles:true, composed:true}));
    this.remove();
  }
  disconnectedCallback() { this.close(false); }
}
if (!customElements.get("comelit-intercom-dialog")) customElements.define("comelit-intercom-dialog", ComelitIntercomDialog);

class ComelitIntercomCard extends HTMLElement {
  constructor() {
    super();
    this._hass = null;
    this._config = null;
    this._connected = false;
    this._visible = false;
    this._timer = null;
    this._captureController = null;
    this._lastStillAt = null;
    this._objectUrl = null;
    this._liveCard = null;
    this._liveCardPromise = null;
    this._policyGeneration = 0;
    this._observer = null;
    this._visibilityHandler = null;
    this._dialog = null;
    this._openingPopup = false;
    this._ignorePopupRoute = false;
    this._pushedPopupRoute = false;
    this.attachShadow({ mode: "open" });
  }

  setConfig(config) {
    const cameraEntity = config.camera_entity || config.entity;
    if (!cameraEntity || !cameraEntity.startsWith("camera.")) {
      throw new Error("camera_entity must be a Home Assistant camera entity");
    }
    if (config.popup && (!/^#[a-zA-Z0-9_-]+$/.test(config.popup.hash || "") ||
        !config.popup.path?.startsWith("/") || config.popup.path.startsWith("//") ||
        !config.popup.doorbell_entity || !config.popup.config_entry_id)) {
      throw new Error("popup requires a view path, hash, doorbell_entity and config_entry_id");
    }
    if (this._config) this._pause();
    this._config = {
      ...config,
      camera_entity: cameraEntity,
      preview_switch:
        config.preview_switch || "switch.comelit_intercom_automatic_still_previews",
      preview_interval:
        config.preview_interval || "number.comelit_intercom_still_preview_interval",
    };
    this._render();
    this._applyPolicy();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._liveCard) this._liveCard.hass = hass;
    if (this._dialog) this._dialog.hass = hass;
    this._updateFooter();
    this._checkPopupRoute();
    this._applyPolicy();
  }

  connectedCallback() {
    this._connected = true;
    this._observer = new IntersectionObserver((entries) => {
      this._visible = Boolean(entries[0]?.isIntersecting);
      this._applyPolicy();
    });
    this._observer.observe(this);
    this._visibilityHandler = () => {
      if (document.visibilityState !== "visible") this._dialog?.close();
      this._applyPolicy();
    };
    this._routeHandler = () => this._checkPopupRoute();
    for (const event of ["location-changed", "popstate", "hashchange"]) window.addEventListener(event, this._routeHandler);
    this._checkPopupRoute();
    document.addEventListener("visibilitychange", this._visibilityHandler);
    this._applyPolicy();
  }

  disconnectedCallback() {
    this._connected = false;
    this._visible = false;
    this._dialog?.close(false);
    for (const event of ["location-changed", "popstate", "hashchange"]) window.removeEventListener(event, this._routeHandler);
    this._observer?.disconnect();
    this._observer = null;
    document.removeEventListener("visibilitychange", this._visibilityHandler);
    this._visibilityHandler = null;
    this._pause();
    this._revokeObjectUrl();
  }

  getCardSize() {
    return 4;
  }

  static getStubConfig() {
    return {
      type: "custom:comelit-intercom-card",
      camera_entity: "camera.comelit_intercom_live_feed",
      preview_switch: "switch.comelit_intercom_automatic_still_previews",
      preview_interval: "number.comelit_intercom_still_preview_interval",
    };
  }

  _render() {
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card { position:relative; overflow:hidden; }
        [hidden] { display:none !important; }
        .footer { position:absolute; inset-inline:0; bottom:0; padding:4px 8px; min-height:52px;
          box-sizing:content-box; display:flex; align-items:center; justify-content:space-between;
          background:var(--ha-picture-card-background-color,rgba(0,0,0,0.3)); cursor:pointer; }
        .footer-title { margin-inline-start:8px; max-width:calc(100% - 76px); white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
          color:var(--ha-picture-card-text-color,white); font-weight:var(--ha-font-weight-medium,500);
          font-size:var(--ha-font-size-l,16px); line-height:var(--ha-line-height-expanded,1.6); }
        .call-wrapper { position:absolute; inset-inline-end:8px; top:50%; transform:translateY(-50%);
          box-sizing:content-box; display:flex; flex-direction:column; width:44px; padding-inline-start:8px;
          border-inline-start:1px solid rgba(158,158,158,0.3); }
        #call-button { --ha-icon-button-size:40px; --ha-color-on-disabled-quiet:currentColor; color:#9e9e9e; }
        #call-button ha-icon { --mdc-icon-size:24px; color:inherit; }
        .frame {
          position: relative;
          width: 100%;
          aspect-ratio: 5 / 3;
          overflow: hidden;
          background: #111;
          cursor: pointer;
        }
        .still, .live-slot {
          position: absolute;
          inset: 0;
          width: 100%;
          height: 100%;
        }
        .still {
          display: flex;
          align-items: center;
          justify-content: center;
          color: rgba(255, 255, 255, 0.82);
        }
        .still img {
          position: absolute;
          inset: 0;
          width: 100%;
          height: 100%;
          object-fit: cover;
        }
        .camera-icon {
          width: 56px;
          height: 56px;
          fill: currentColor;
          opacity: 0.72;
        }
        .badge {
          position: absolute;
          z-index: 3;
          left: 9px;
          top: 9px;
          padding: 4px 8px;
          border-radius: 4px;
          color: white;
          background: rgba(0, 0, 0, 0.66);
          font-size: 12px;
          line-height: 1.25;
          pointer-events: none;
        }
        .live-slot { display: none; }
        .live-slot > * { width: 100%; height: 100%; }
        .live-dot::before {
          content: "";
          display: inline-block;
          width: 7px;
          height: 7px;
          margin-right: 6px;
          border-radius: 50%;
          background: #f44336;
        }
      </style>
      <ha-card>
        <div class="frame" id="frame" title="Open live video">
          <div class="still" id="still">
            <svg class="camera-icon" viewBox="0 0 24 24" aria-hidden="true">
              <path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2m0 2v12h16V6H4m4 2a2 2 0 1 1 0 4 2 2 0 0 1 0-4m-2 8 3-3 2 2 3-3 4 4H6Z"/>
            </svg>
            <img id="image" alt="Comelit intercom preview" hidden />
          </div>
          <div class="live-slot" id="live-slot"></div>
          <div class="badge" id="badge">Automatic previews off</div>
        </div>
        <div class="footer" id="footer" hidden>
          <div class="footer-title" id="footer-title"></div>
          <div class="call-wrapper"><ha-icon-button id="call-button"><ha-icon icon="mdi:phone"></ha-icon></ha-icon-button></div>
        </div>
      </ha-card>
    `;
    const call = this.shadowRoot.getElementById("call-button");
    call.label = "Talk to or answer the intercom";
    call.title = "Talk to entrance";
    call.addEventListener("click", event => {
      event.stopPropagation();
      this._openControls(false, true, true);
    });
    this.shadowRoot.getElementById("footer").addEventListener("click", () => this._openControls(true, true));
    this._updateFooter();
    const frame = this.shadowRoot.getElementById("frame");
    frame.setAttribute("role", "button");
    frame.setAttribute("tabindex", "0");
    frame.setAttribute("aria-label", this._config.popup ? "Open videoporter controls" : "Open live video");
    frame.addEventListener("keydown", event => {
      if (["Enter", " "].includes(event.key)) { event.preventDefault(); frame.click(); }
    });
    this.shadowRoot.getElementById("live-slot").inert = !!this._config.popup;
    frame.addEventListener("click", event => {
      if (this._config.popup) event.stopPropagation();
      if (this._config.popup) this._openControls(true, true);
      else this.dispatchEvent(new CustomEvent("hass-more-info", {
        bubbles: true, composed: true, detail: {entityId:this._config.camera_entity},
      }));
    }, !!this._config.popup);
  }

  _updateFooter() {
    const footer = this.shadowRoot.getElementById("footer");
    if (!footer) return;
    footer.hidden = !this._config?.popup;
    this.shadowRoot.getElementById("footer-title").textContent = this._config?.title ||
      this._hass?.states?.[this._config?.camera_entity]?.attributes?.friendly_name || "Videoporter";
  }

  _checkPopupRoute() {
    if (!this._connected || !this._hass || !this._config?.popup || !window.location?.href) return;
    const url = new URL(window.location.href);
    const matches = url.hash === this._config.popup.hash && url.pathname === this._config.popup.path;
    if (!matches) {
      this._ignorePopupRoute = false;
      this._dialog?.close(false);
    } else if (!this._ignorePopupRoute && document.visibilityState === "visible") {
      this._openControls(false, false);
    }
  }

  async _openControls(autoView, pushRoute, startCall = false) {
    if (!this._connected || !this._hass || this._openingPopup || this._dialog) return;
    const popup = this._config.popup;
    if (!popup) return;
    const existing = window.comelitActiveDialog;
    if (existing?.isConnected) {
      existing.hass = this._hass;
      return;
    }
    this._openingPopup = true;
    this._ignorePopupRoute = false;
    this._pause();
    if (pushRoute) {
      const url = new URL(window.location.href);
      if (url.searchParams.get("comelit_entry") === popup.config_entry_id) {
        url.searchParams.delete("comelit_entry");
        url.searchParams.delete("comelit_answer");
        window.history.replaceState(window.history.state, "", url);
      }
      url.hash = popup.hash;
      window.history.pushState({...window.history.state, comelitPopup:popup.hash}, "", url);
      this._pushedPopupRoute = true;
      window.dispatchEvent(new CustomEvent("location-changed", {detail:{replace:false}}));
    }
    const dialog = document.createElement("comelit-intercom-dialog");
    this._dialog = dialog;
    window.comelitActiveDialog = dialog;
    dialog.hass = this._hass;
    dialog.addEventListener("comelit-dialog-closed", event => this._closedControls(dialog, event.detail.restoreRoute));
    this.shadowRoot.appendChild(dialog);
    try {
      await dialog.open({...popup, camera_entity:this._config.camera_entity}, autoView, startCall);
    } catch (error) {
      dialog.close();
      console.warn("Comelit controls could not open", error?.message);
    } finally { this._openingPopup = false; this._applyPolicy(); }
  }

  _closedControls(dialog, restoreRoute) {
    if (this._dialog !== dialog) return;
    this._dialog = null;
    if (window.comelitActiveDialog === dialog) window.comelitActiveDialog = null;
    const url = new URL(window.location.href);
    if (restoreRoute && url.hash === this._config.popup.hash && url.pathname === this._config.popup.path) {
      this._ignorePopupRoute = true;
      if (this._pushedPopupRoute && window.history.state?.comelitPopup === this._config.popup.hash) {
        window.history.back();
      } else {
        url.hash = "";
        if (url.searchParams.get("comelit_entry") === this._config.popup.config_entry_id) {
          url.searchParams.delete("comelit_entry");
          url.searchParams.delete("comelit_answer");
        }
        window.history.replaceState(window.history.state, "", url);
        this._ignorePopupRoute = false;
        window.dispatchEvent(new CustomEvent("location-changed", {detail:{replace:false}}));
      }
    }
    this._pushedPopupRoute = false;
    this._applyPolicy();
  }

  _settings() {
    const switchState = this._hass?.states[this._config?.preview_switch];
    const numberState = this._hass?.states[this._config?.preview_interval];
    const interval = Number.parseFloat(numberState?.state);
    return {
      enabled: switchState?.state === "on",
      interval: Number.isFinite(interval) ? interval : null,
    };
  }

  _isVisible() {
    return this._connected && this._visible && document.visibilityState === "visible";
  }

  _applyPolicy() {
    if (!this._hass || !this._config || !this.shadowRoot.firstElementChild) return;
    if (this._dialog || this._openingPopup) { this._pause(); return; }
    const { enabled, interval } = this._settings();

    if (!this._isVisible()) {
      this._pause();
      return;
    }
    if (!enabled) {
      this._pause();
      this._showStill();
      if (this._lastStillAt) this._updateStillBadge();
      else this._setBadge("Automatic previews off");
      return;
    }
    if (interval === null) {
      this._pause();
      this._showStill();
      if (this._lastStillAt) this._updateStillBadge();
      else this._setBadge("Preview interval unavailable");
      return;
    }
    if (interval === 0) {
      this._clearTimer();
      this._abortCapture();
      this._showLive();
      return;
    }

    this._removeLiveCard();
    this._showStill();
    if (!this._timer && !this._captureController) {
      const elapsed = this._lastStillAt ? Date.now() - this._lastStillAt.getTime() : Infinity;
      const delay = Math.max(0, interval * 60_000 - elapsed);
      this._scheduleCapture(delay);
    }
    this._updateStillBadge();
  }

  _scheduleCapture(delay) {
    this._clearTimer();
    this._timer = window.setTimeout(() => {
      this._timer = null;
      this._captureStill();
    }, Math.max(100, delay));
  }

  async _captureStill() {
    const { enabled, interval } = this._settings();
    if (!this._isVisible() || !enabled || interval === null || interval <= 0) return;
    const cameraState = this._hass.states[this._config.camera_entity];
    const token = cameraState?.attributes?.access_token;
    if (!token) {
      this._setBadge("Camera unavailable");
      this._scheduleCapture(interval * 60_000);
      return;
    }

    const generation = this._policyGeneration;
    const controller = new AbortController();
    this._captureController = controller;
    if (!this._lastStillAt) this._setBadge("Taking preview…");
    try {
      const entity = encodeURIComponent(this._config.camera_entity);
      const url = `/api/camera_proxy/${entity}?token=${encodeURIComponent(token)}&t=${Date.now()}`;
      const response = await fetch(url, {
        cache: "no-store",
        credentials: "same-origin",
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const blob = await response.blob();
      const current = this._settings();
      if (
        generation !== this._policyGeneration ||
        !this._isVisible() ||
        !current.enabled ||
        current.interval === null ||
        current.interval <= 0
      ) return;

      this._revokeObjectUrl();
      this._objectUrl = URL.createObjectURL(blob);
      const image = this.shadowRoot.getElementById("image");
      image.src = this._objectUrl;
      image.hidden = false;
      this._lastStillAt = new Date();
      this._updateStillBadge();
    } catch (error) {
      if (error.name !== "AbortError") {
        console.warn("Comelit still preview failed", error);
        if (this._lastStillAt) this._updateStillBadge();
        else this._setBadge("Preview failed");
      }
    } finally {
      if (this._captureController === controller) {
        this._captureController = null;
      }
      const current = this._settings();
      if (
        generation === this._policyGeneration &&
        this._isVisible() &&
        current.enabled &&
        current.interval > 0
      ) {
        this._scheduleCapture(current.interval * 60_000);
      }
    }
  }

  async _showLive() {
    if (this._liveCard || this._liveCardPromise) return;
    const generation = this._policyGeneration;
    this._showStill();
    this._setBadge("Starting live…");
    const liveCardPromise = (async () => {
      const helpers = await window.loadCardHelpers();
      const settings = this._settings();
      if (
        generation !== this._policyGeneration ||
        !this._isVisible() ||
        !settings.enabled ||
        settings.interval !== 0
      ) return;
      const card = await helpers.createCardElement({
        type: "picture-entity",
        entity: this._config.camera_entity,
        camera_view: "live",
        show_name: false,
        show_state: false,
        tap_action: { action: "none" },
        hold_action: { action: "none" },
      });
      const current = this._settings();
      if (
        generation !== this._policyGeneration ||
        !this._isVisible() ||
        !current.enabled ||
        current.interval !== 0
      ) return;
      card.hass = this._hass;
      this._liveCard = card;
      const slot = this.shadowRoot.getElementById("live-slot");
      slot.replaceChildren(card);
      slot.style.display = "block";
      this.shadowRoot.getElementById("still").style.display = "none";
      this._setBadge("Live", true);
    })();
    this._liveCardPromise = liveCardPromise;
    try {
      await liveCardPromise;
    } catch (error) {
      console.warn("Comelit live preview failed", error);
      this._setBadge("Live preview failed");
    } finally {
      if (this._liveCardPromise === liveCardPromise) {
        this._liveCardPromise = null;
        if (generation !== this._policyGeneration && this._isVisible()) this._applyPolicy();
      }
    }
  }

  _showStill() {
    const still = this.shadowRoot.getElementById("still");
    if (still) still.style.display = "flex";
    const slot = this.shadowRoot.getElementById("live-slot");
    if (slot) slot.style.display = "none";
  }

  _removeLiveCard() {
    if (this._liveCard || this._liveCardPromise) this._policyGeneration += 1;
    this._liveCard?.remove();
    this._liveCard = null;
    const slot = this.shadowRoot.getElementById("live-slot");
    if (slot) slot.replaceChildren();
  }

  _pause() {
    this._policyGeneration += 1;
    this._clearTimer();
    this._abortCapture();
    this._removeLiveCard();
    this._showStill();
  }

  _clearTimer() {
    if (this._timer !== null) {
      window.clearTimeout(this._timer);
      this._timer = null;
    }
  }

  _abortCapture() {
    this._captureController?.abort();
    this._captureController = null;
  }

  _updateStillBadge() {
    if (!this._lastStillAt) {
      this._setBadge("Waiting for preview…");
      return;
    }
    const time = this._lastStillAt.toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
    this._setBadge(time);
    this.shadowRoot.getElementById("badge").title = this._lastStillAt.toLocaleString();
  }

  _setBadge(text, live = false) {
    const badge = this.shadowRoot.getElementById("badge");
    if (!badge) return;
    badge.textContent = text;
    badge.classList.toggle("live-dot", live);
  }

  _revokeObjectUrl() {
    if (!this._objectUrl) return;
    URL.revokeObjectURL(this._objectUrl);
    this._objectUrl = null;
  }
}

if (!customElements.get("comelit-intercom-card")) {
  customElements.define("comelit-intercom-card", ComelitIntercomCard);
}

window.customCards = window.customCards || [];
window.customCards.push({
  type: "comelit-intercom-card",
  name: "Comelit Intercom Camera",
  description: "Privacy-aware timestamped previews with click-to-live video.",
});
