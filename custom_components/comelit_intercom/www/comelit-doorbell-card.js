/** Comelit intercom console. Microphone capture follows an explicit Talk/Answer choice. */
class ComelitDoorbellCard extends HTMLElement {
  constructor() {
    super();
    this._hass = null;
    this._config = null;
    this._state = "idle";
    this._lastEventTs = null;
    this._healthRingId = null;
    this._dismissedEventTs = null;
    this._pc = null;
    this._unsub = null;
    this._micStream = null;
    this._micAvailable = false;
    this._micWanted = false;
    this._micError = "Microphone starts only when you choose Talk or Answer";
    this._speakerMuted = false;
    this._playbackBlocked = false;
    this._connectionGeneration = 0;
    this._operationGeneration = 0;
    this._starting = false;
    this._busy = false;
    this._retryTimer = null;
    this._retryCount = 0;
    this._mediaStream = null;
    this._sessionId = null;
    this._candQueue = [];
    this._pollTimer = null;
    this._polling = false;
    this._connected = false;
    this._observedActive = false;
    this._callStartedAt = null;
    this._health = null;
    this._audioStalled = false;
    this._status = "Idle";
    this._clientId = globalThis.crypto?.randomUUID?.() ?? `console-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    this._owned = false;
    this._occupied = false;
    this._notificationRequest = null;
    this._doorBusy = new Set();
    this._previewUrl = null;
    this._appMicSession = null;
    this._appMicExternal = null;
    this._appMicStarting = false;
    this._appMicGeneration = 0;
    this._appMicError = "";
    this.attachShadow({ mode: "open" });
  }

  setConfig(config) {
    if (!config.camera_entity || !config.doorbell_entity) throw new Error("camera_entity and doorbell_entity are required");
    if (this._config) this._finishLocal("Configuration changed", "idle");
    this._config = config;
    this._readNotificationRequest();
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const camera = hass.states?.[this._config?.camera_entity];
    if (camera?.state === "streaming" && this._participating()) this._observedActive = true;
    else if (camera?.state === "idle" && this._observedActive) {
      this._finishLocal("Session ended", "ended");
    }
    this._checkDoorbellState();
    this._updateView();
  }

  connectedCallback() {
    this._connected = true;
    this._onLocationChanged = () => {
      if (!this.isConnected || !this._isVisible()) this._leave();
      else { this._readNotificationRequest(); this._pollHealth(); }
    };
    this._onVisibilityChanged = () => { if (document.hidden) this._leave(); else this._pollHealth(); };
    this._onAppStreamStopped = (event) => {
      if (event.detail?.session_id !== this._appMicSession) return;
      this._appMicSession = null;
      this._micWanted = false;
      this._appMicError = this._appMicrophoneError(event.detail);
      this._updateView();
    };
    window.addEventListener("location-changed", this._onLocationChanged);
    window.addEventListener("webrtc-stream-stopped", this._onAppStreamStopped);
    document.addEventListener("visibilitychange", this._onVisibilityChanged);
    this._scheduleHealth();
    this._readNotificationRequest();
  }

  disconnectedCallback() {
    this._connected = false;
    window.removeEventListener("location-changed", this._onLocationChanged);
    window.removeEventListener("webrtc-stream-stopped", this._onAppStreamStopped);
    document.removeEventListener("visibilitychange", this._onVisibilityChanged);
    clearTimeout(this._pollTimer);
    this._pollTimer = null;
    this._leave();
  }

  _participating() {
    return ["connecting", "viewing", "ringing", "answered"].includes(this._state) && !!(this._pc || this._starting || this._busy);
  }

  _leave() {
    this._consumeNotificationRequest();
    const active = this._owned;
    if (this._state === "ringing") this._dismissedEventTs = this._lastEventTs;
    this._finishLocal("Idle", "idle");
    if (active) this._callStop().catch(() => {});
  }

  getCardSize() { return 9; }
  getGridOptions() { return { columns: "full", rows: "auto", min_columns: 6 }; }
  static getStubConfig() {
    return {
      type: "custom:comelit-doorbell-card",
      camera_entity: "camera.comelit_intercom_live_feed",
      doorbell_entity: "event.comelit_intercom_doorbell",
      image_entity: "image.comelit_intercom_last_ring_snapshot",
    };
  }

  _checkDoorbellState() {
    const event = this._hass?.states?.[this._config?.doorbell_entity];
    if (!event || event.state === this._lastEventTs) return;
    const initial = this._lastEventTs === null;
    this._lastEventTs = event.state;
    if (event.attributes?.event_type !== "ring" || !Number.isFinite(Date.parse(event.state))) return;
    // Initial/restored events are checked against server-monotonic health.
    // Live state changes must not be discarded because the Mac clock differs.
    if (initial) return;
    this._dismissedEventTs = null;
    this._incomingRing();
  }

  _syncRingHealth(health) {
    const live = health?.ring_pending && health.ring_id && Number.isFinite(health.ring_age) && health.ring_age >= 0 && health.ring_age <= 30;
    if (live) {
      if (health.ring_id !== this._healthRingId) {
        this._healthRingId = health.ring_id;
        if (this._state !== "ringing" && this._dismissedEventTs !== this._lastEventTs) {
          this._incomingRing();
        }
      }
    } else if (this._state === "ringing") {
      this._finishLocal("Ring ended", "ended");
    }
  }

  _incomingRing() {
    ++this._operationGeneration;
    this._busy = false;
    this._owned = false;
    this._occupied = false;
    this._micWanted = false;
    this._micStream?.getTracks().forEach((track) => track.stop());
    this._micStream = null;
    this._stopAppMicrophone();
    this._state = "ringing";
    this._setStatus("Incoming call — choose Answer");
    this._updateView();
  }

  _conversation(action, fields = {}) {
    return this._hass.callWS({type: "comelit_intercom/conversation", entity_id: this._config.camera_entity,
      client_id: this._clientId, action, ...fields});
  }

  async _view() {
    if (this._busy) return;
    this._consumeNotificationRequest();
    const operation = ++this._operationGeneration;
    const wasRinging = this._state === "ringing";
    this._busy = true;
    this._state = "connecting";
    this._retryCount = 0;
    this._setStatus("Starting video…");
    try {
      // The camera offer owns receive-only startup and last-viewer cleanup.
      // A standalone Start button leaves an unowned call if this closes early.
      if (operation !== this._operationGeneration) return;
      this._state = wasRinging ? "ringing" : "viewing";
      this._teardownWebrtc(true);
      await this._startWebrtc();
    } catch (error) {
      if (operation === this._operationGeneration) this._finishLocal(`Video failed: ${error.message}`, "failed");
    } finally {
      if (operation === this._operationGeneration) { this._busy = false; this._updateView(); }
    }
  }

  async _answer(expectedRing = undefined) {
    if (this._busy) return;
    if (this._needsSecureMicrophone()) {
      this._setStatus("Open the secure intercom below to use your microphone.");
      this._updateView();
      return;
    }
    this._consumeNotificationRequest();
    const operation = ++this._operationGeneration;
    const previous = this._state;
    this._busy = true;
    this._state = "connecting";
    this._retryCount = 0;
    this._setStatus(previous === "ringing" ? "Answering…" : "Starting conversation…");
    try {
      const status = await this._conversation("status");
      const ring = expectedRing === undefined ? status.ring_id ?? null : expectedRing;
      await this._conversation("answer", {ring_id: ring, native_microphone: !navigator.mediaDevices?.getUserMedia && !!this._appMicrophone()});
      this._owned = true;
      this._occupied = true;
      if (operation !== this._operationGeneration) { this._callStop().catch(() => {}); return; }
      this._state = "answered";
      this._callStartedAt = Date.now();
      this._micWanted = true;
      this._teardownWebrtc();
      await this._startWebrtc();
    } catch (error) {
      if (operation !== this._operationGeneration) return;
      this._setMicEnabled(false);
      if (!this._owned && this._pc && ["viewing", "ringing"].includes(previous)) {
        this._state = previous;
      } else {
        this._teardownWebrtc();
        this._state = previous === "ringing" ? "ringing" : "failed";
      }
      this._setStatus(`Answer failed: ${error.message}`);
    } finally {
      if (operation === this._operationGeneration) { this._busy = false; this._updateView(); }
    }
  }

  _finishLocal(message, state = "ended") {
    ++this._operationGeneration;
    this._busy = false;
    this._micWanted = false;
    this._teardownWebrtc();
    this._observedActive = false;
    this._callStartedAt = null;
    this._audioStalled = false;
    this._state = state;
    this._setStatus(message);
    this._updateView();
  }

  async _dismiss() {
    this._consumeNotificationRequest();
    const passiveRing = this._state === "ringing" && !this._owned;
    if (passiveRing) this._dismissedEventTs = this._lastEventTs;
    this._finishLocal(passiveRing ? "Dismissed here — other stations can still answer" : "Ending session…", "idle");
    if (passiveRing) return;
    try { await this._callStop(); this._setStatus("Session ended"); }
    catch (error) { this._setStatus(`Stop failed: ${error.message}`); }
  }

  async _callStop() {
    if (!this._owned) return;
    this._owned = false;
    await this._conversation("end");
  }

  async _reset() {
    this._consumeNotificationRequest();
    this._finishLocal("Resetting connection…", "idle");
    this._busy = true;
    this._updateView();
    try {
      await this._hass.callService("comelit_intercom", "reset_connection", this._serviceData());
      this._setStatus("Connection reset — ready for a new ring");
    } catch (error) { this._setStatus(`Reset failed: ${error.message}`); }
    finally { this._busy = false; this._updateView(); }
  }

  _serviceData() {
    return this._config.config_entry_id ? { config_entry_id: this._config.config_entry_id } : {};
  }

  async _openDoor(door) {
    if (this._busy || this._doorBusy.has(door.entity)) return;
    this._doorBusy.add(door.entity);
    this._updateView();
    try {
      const entity = door.entity;
      const domain = entity.split(".")[0];
      if (!["lock", "button"].includes(domain)) throw new Error("Door must be a lock or button entity");
      await this._hass.callService(domain, domain === "lock" ? "open" : "press", { entity_id: entity });
      this._setStatus(`${door.name}: command accepted — verify the door physically`);
    } catch (error) { this._setStatus(`Door command failed: ${error.message}`); }
    finally { this._doorBusy.delete(door.entity); this._updateView(); }
  }

  _readNotificationRequest() {
    if (!window.location?.href) return;
    const url = new URL(window.location.href);
    const ring = url.searchParams.get("comelit_answer");
    if (ring && ring.length < 64 && Number.isFinite(Date.parse(ring)) &&
        url.searchParams.get("comelit_entry") === this._config?.config_entry_id) {
      this._notificationRequest = ring;
    }
  }

  _consumeNotificationRequest() {
    const ring = this._notificationRequest;
    this._notificationRequest = null;
    if (!ring || !window.location?.href) return false;
    const url = new URL(window.location.href);
    // Only one card/document consumes this explicit notification action.
    if (url.searchParams.get("comelit_answer") !== ring ||
        url.searchParams.get("comelit_entry") !== this._config?.config_entry_id) return false;
    url.searchParams.delete("comelit_answer");
    url.searchParams.delete("comelit_entry");
    window.history.replaceState(window.history.state, "", url);
    return true;
  }

  async _answerNotification(health) {
    if (!this._notificationRequest || this._busy || !this._connected || document.hidden || !this._isVisible()) return;
    const event = this._hass?.states?.[this._config.doorbell_entity];
    if (!event || !Number.isFinite(Date.parse(event.state))) return;
    const matching = event.attributes?.event_type === "ring" && event.state === this._notificationRequest && health?.ring_pending &&
      health.ring_id && Number.isFinite(health.ring_age) && health.ring_age <= 30 && health.ring_age >= 0;
    if (matching && this._needsSecureMicrophone()) {
      this._setStatus("Open the secure intercom below to answer with your microphone.");
      return;
    }
    if (!this._consumeNotificationRequest()) return;
    if (!matching) {
      this._setStatus("That call has ended. Choose Talk to start a new conversation.");
      return;
    }
    await this._answer(health.ring_id);
  }

  _needsSecureMicrophone() {
    return !navigator.mediaDevices?.getUserMedia && !this._appMicrophone() && !!this._secureUrl();
  }

  _appMicrophone() {
    const external = this._hass?.auth?.external;
    return external?.config?.webrtc?.hasCameraMicrophoneStream &&
      typeof external.sendMessage === "function" && typeof external.fireMessage === "function" ? external : null;
  }

  _appMicrophoneError(error) {
    return ({
      microphone_denied: "Microphone permission denied — allow Home Assistant in iPhone Settings.",
      server_unavailable: "The app cannot reach Home Assistant. Unmute to retry when connected.",
      signaling_failed: "Phone microphone connection failed. Unmute to retry.",
      connection_failed: "Phone microphone connection lost. Unmute to retry.",
      timeout: "Phone microphone connection timed out. Unmute to retry.",
      interrupted: "Phone microphone stopped when the app was interrupted.",
    })[error?.code] || "Phone microphone unavailable. Check the HA app and microphone permission.";
  }

  async _startAppMicrophone() {
    const external = this._appMicrophone();
    if (!external || this._appMicStarting || this._appMicSession || !this._micWanted ||
        this._state !== "answered" || !this._connected || document.hidden) return;
    const generation = ++this._appMicGeneration;
    this._appMicStarting = true;
    this._appMicError = "";
    this._updateView();
    try {
      const { session_id: session } = await external.sendMessage({
        type: "webrtc/stream/start",
        payload: { stream_type: "microphone", entity_id: this._config.camera_entity },
      });
      if (typeof session !== "string" || !session) throw new Error("Missing app microphone session");
      // The app may finish permission/signaling after End, Mute or navigation.
      if (generation !== this._appMicGeneration || !this._micWanted ||
          this._state !== "answered" || !this._connected || document.hidden) {
        external.fireMessage({ type: "webrtc/stream/stop", payload: { session_id: session } });
        return;
      }
      this._appMicSession = session;
      this._appMicExternal = external;
    } catch (error) {
      if (generation !== this._appMicGeneration) return;
      this._micWanted = false;
      this._appMicError = this._appMicrophoneError(error);
    } finally {
      if (generation === this._appMicGeneration) {
        this._appMicStarting = false;
        this._updateView();
      }
    }
  }

  _stopAppMicrophone() {
    ++this._appMicGeneration;
    this._appMicStarting = false;
    const session = this._appMicSession;
    const external = this._appMicExternal;
    this._appMicSession = null;
    this._appMicExternal = null;
    if (session && external) {
      try { external.fireMessage({ type: "webrtc/stream/stop", payload: { session_id: session } }); }
      catch { this._appMicError = "Phone microphone stop failed. End the call to release the connection."; }
    }
  }

  _secureUrl() {
    if (!this._config?.secure_url) return null;
    try {
      const url = new URL(this._config.secure_url);
      if (url.protocol !== "https:") return null;
      if (this._notificationRequest) {
        url.searchParams.set("comelit_answer", this._notificationRequest);
        url.searchParams.set("comelit_entry", this._config.config_entry_id);
      }
      return url.href;
    } catch { return null; }
  }

  _scheduleHealth() {
    clearTimeout(this._pollTimer);
    if (!this._connected) return;
    this._pollTimer = setTimeout(() => { this._pollTimer = null; this._pollHealth(); }, 2000);
  }

  async _pollHealth() {
    if (this._polling || !this._connected) return;
    this._polling = true;
    const operation = this._operationGeneration;
    const wasBusy = this._busy;
    try {
      const health = await this._conversation("status");
      const result = {response: health};
      if (!this._connected) return;
      this._health = result.response;
      if (operation === this._operationGeneration && this._busy && this._health?.answering) {
        this._setStatus(this._health.manual_reopen_wait > 0
          ? `Waiting for entrance to release · ${Math.ceil(this._health.manual_reopen_wait)} s`
          : "Connecting to entrance…");
      }
      this._occupied = !!this._health?.occupied;
      if (operation === this._operationGeneration && this._owned && !this._health?.owned_by_you) {
        this._owned = false;
        this._setMicEnabled(false);
        this._micStream?.getTracks().forEach((track) => track.stop());
        this._state = this._health?.ring_pending ? "ringing" : this._pc ? "viewing" : "ended";
        this._setStatus("Conversation ended or answered elsewhere");
      }
      if (this._occupied && !this._owned && !this._busy) {
        if (this._state === "ringing") this._state = this._pc ? "viewing" : "idle";
        this._setStatus("Answered on another device — viewing only");
      }
      if (operation === this._operationGeneration) {
        if (this._health?.session_active && this._participating()) this._observedActive = true;
        else if (this._observedActive) this._finishLocal("Session ended", "ended");
      }
      if (operation === this._operationGeneration && !wasBusy && !this._busy) {
        this._syncRingHealth(this._health);
        await this._answerNotification(this._health);
      }
      const missingAudio = this._state === "answered" && this._callStartedAt && Date.now() - this._callStartedAt > 15000 && this._health?.audio_packets === 0;
      if (operation === this._operationGeneration) this._audioStalled = !!this._health?.session_active && (this._health.audio_age > 10 || !!missingAudio);
      if (operation === this._operationGeneration && this._audioStalled) {
        if (this._state === "answered") this._setMicEnabled(false);
        this._setStatus("Entrance audio stalled. Microphone muted; end the call and reconnect.");
      } else if (this._status.startsWith("Entrance audio stalled")) this._setStatus("");
      this._updateView();
    } catch (error) {
      this._health = null;
      if (this._observedActive) this._finishLocal("Session status unavailable — reconnect before talking", "failed");
    } finally { this._polling = false; this._scheduleHealth(); }
  }

  async _startWebrtc() {
    if (this._pc || this._starting) return;
    const entityId = this._config?.camera_entity;
    if (!entityId || !this._hass) return;
    this._starting = true;
    const generation = ++this._connectionGeneration;
    this._setStatus("Connecting…");

    try {
      // ICE config from HA — includes Nabu Casa TURN when cloud is active.
      let rtcConfig = {};
      try {
        const cc = await this._hass.connection.sendMessagePromise({
          type: "camera/webrtc/get_client_config",
          entity_id: entityId,
        });
        rtcConfig = cc?.configuration ?? {};
      } catch (err) {
        // Older HA or transient error — proceed with defaults.
      }
      if (generation !== this._connectionGeneration) return;

      const pc = new RTCPeerConnection(rtcConfig);
      this._pc = pc;

      pc.addTransceiver("video", { direction: "recvonly" });

      // Secure browsers capture a track here. The Companion app can supply
      // a separate native microphone stream on an internal HTTP connection.
      this._micAvailable = false;
      this._micError = "Microphone requires HTTPS (local TLS or remote URL)";
      let audioTransceiver;
      if (this._state === "answered" && navigator.mediaDevices?.getUserMedia) {
        try {
          const micStream = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
          });
          if (generation !== this._connectionGeneration) {
            micStream.getTracks().forEach((t) => t.stop());
            return;
          }
          this._micStream = micStream;
          const track = this._micStream.getAudioTracks()[0];
          track.enabled = this._state === "answered" && this._micWanted;
          audioTransceiver = pc.addTransceiver(track, { direction: "sendrecv" });
          this._micAvailable = true;
        } catch (err) {
          if (generation !== this._connectionGeneration) return;
          // Permission denied / no device — listen-only.
          this._micError = err?.name === "NotAllowedError"
            ? "Microphone permission denied — allow it in your browser"
            : "Microphone unavailable — check the input device";
          audioTransceiver = pc.addTransceiver("audio", { direction: "recvonly" });
        }
      } else {
        audioTransceiver = pc.addTransceiver("audio", { direction: "recvonly" });
        if (this._state === "answered" && this._appMicrophone()) this._micAvailable = true;
      }
      // The RTSP backchannel accepts G.711 only. Avoid negotiating Opus
      // for the microphone: go2rtc relays codecs without transcoding them.
      const codecs = globalThis.RTCRtpSender?.getCapabilities?.("audio")?.codecs ?? [];
      const g711 = codecs.filter((c) =>
        ["audio/pcma", "audio/pcmu"].includes(c.mimeType.toLowerCase())
      ).sort((a, b) => Number(b.mimeType.toLowerCase() === "audio/pcma") - Number(a.mimeType.toLowerCase() === "audio/pcma"));
      if (g711.length && audioTransceiver.setCodecPreferences) {
        audioTransceiver.setCodecPreferences(g711);
      }
      this._updateMicChip();

      const video = this.shadowRoot.getElementById("stream");
      this._mediaStream = new MediaStream();
      pc.ontrack = (ev) => {
        if (!video) return;
        // go2rtc answers don't always carry stream (msid) associations —
        // accumulate tracks into our own MediaStream when ev.streams is empty.
        const stream = ev.streams[0] ?? this._mediaStream;
        if (!ev.streams[0]) this._mediaStream.addTrack(ev.track);
        if (video.srcObject !== stream) {
          video.srcObject = stream;
        }
        video.muted = this._speakerMuted;
        this._playVideo(video);
        this._setStatus("");
      };

      pc.onconnectionstatechange = () => {
        if (this._pc !== pc) return;
        console.info("comelit-doorbell: connectionState", pc.connectionState);
        this._updateView();
        if (["failed", "closed"].includes(pc.connectionState)) {
          this._scheduleRetry();
        }
      };
      pc.oniceconnectionstatechange = () => {
        if (this._pc !== pc) return;
        console.info("comelit-doorbell: iceConnectionState", pc.iceConnectionState);
        if (["checking", "disconnected", "failed"].includes(pc.iceConnectionState)) {
          this._setStatus(`ICE: ${pc.iceConnectionState}`);
        } else if (["connected", "completed"].includes(pc.iceConnectionState)) {
          this._setStatus("");
        }
      };

      // Mirror ha-web-rtc-player: early candidates are appended into the
      // offer SDP; later ones trickle via camera/webrtc/candidate once the
      // session id arrives.
      this._sessionId = null;
      this._candQueue = [];
      const earlyCandidates = [];
      let offerSent = false;
      pc.onicecandidate = (ev) => {
        if (!ev.candidate?.candidate) return;
        if (!offerSent) {
          earlyCandidates.push(ev.candidate.candidate);
        } else {
          this._sendCandidate(ev.candidate);
        }
      };

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      // Give the browser a beat to gather host candidates for the offer SDP.
      await new Promise((resolve) => setTimeout(resolve, 500));
      if (generation !== this._connectionGeneration) return;
      const inline = earlyCandidates.map((c) => `a=${c}\r\n`).join("");
      const offerSdp = pc.localDescription.sdp + inline + `a=x-comelit-client:${this._clientId}\r\n`;
      offerSent = true;
      console.info("comelit-doorbell: sending offer,", earlyCandidates.length, "inline candidates");

      const unsub = await this._hass.connection.subscribeMessage(
        (msg) => { if (generation === this._connectionGeneration) this._onSignal(msg); },
        {
          type: "camera/webrtc/offer",
          entity_id: entityId,
          offer: offerSdp,
        }
      );
      if (generation !== this._connectionGeneration) unsub();
      else {
        this._unsub = unsub;
        if (!navigator.mediaDevices?.getUserMedia && this._micAvailable && this._micWanted) this._startAppMicrophone();
      }
    } catch (err) {
      if (generation !== this._connectionGeneration) return;
      this._setStatus(`Stream error: ${err?.message ?? err}`);
      this._scheduleRetry();
    } finally {
      if (generation === this._connectionGeneration) this._starting = false;
    }
  }

  _onSignal(msg) {
    const pc = this._pc;
    if (!pc) return;
    if (msg.type === "session") {
      this._sessionId = msg.session_id;
      const queued = this._candQueue.splice(0);
      queued.forEach((c) => this._sendCandidate(c));
    } else if (msg.type === "answer") {
      console.info("comelit-doorbell: answer received");
      pc.setRemoteDescription({ type: "answer", sdp: msg.answer }).catch(
        (err) => { if (this._pc === pc) this._finishLocal(`Stream error: ${err?.message ?? err}`, "failed"); }
      );
    } else if (msg.type === "candidate" && msg.candidate) {
      const c = msg.candidate;
      const init =
        typeof c === "string"
          ? { candidate: c, sdpMid: "0" }
          : {
              candidate: c.candidate,
              sdpMid: c.sdpMid ?? "0",
              sdpMLineIndex: c.sdpMLineIndex ?? 0,
            };
      pc.addIceCandidate(init).catch((err) =>
        console.warn("comelit-doorbell: addIceCandidate failed", err)
      );
    } else if (msg.type === "error") {
      this._setStatus(`Stream error: ${msg.message ?? msg.code}`);
      this._scheduleRetry();
    }
  }

  _sendCandidate(candidate) {
    if (!this._sessionId) {
      this._candQueue.push(candidate);
      return;
    }
    this._hass.connection
      .sendMessagePromise({
        type: "camera/webrtc/candidate",
        entity_id: this._config.camera_entity,
        session_id: this._sessionId,
        candidate: {
          candidate: candidate.candidate,
          sdpMid: candidate.sdpMid,
          sdpMLineIndex: candidate.sdpMLineIndex,
        },
      })
      .catch(() => {});
  }

  _scheduleRetry() {
    this._teardownWebrtc();
    if (["idle", "ended", "failed"].includes(this._state)) return;
    if (++this._retryCount > 2) {
      this._finishLocal("Connection failed — press View or Talk to retry", "failed");
      return;
    }
    this._retryTimer = setTimeout(() => {
      this._retryTimer = null;
      if (!["idle", "ended", "failed"].includes(this._state)) this._startWebrtc();
    }, 2000);
  }

  _teardownWebrtc(keepPicture = false) {
    this._stopAppMicrophone();
    ++this._connectionGeneration;
    this._starting = false;
    if (this._retryTimer) {
      clearTimeout(this._retryTimer);
      this._retryTimer = null;
    }
    if (this._unsub) {
      try {
        this._unsub();
      } catch (err) {
        /* connection may be gone */
      }
      this._unsub = null;
    }
    if (this._micStream) {
      this._micStream.getTracks().forEach((t) => t.stop());
      this._micStream = null;
    }
    if (this._pc) {
      const pc = this._pc;
      this._pc = null;
      pc.onconnectionstatechange = null;
      pc.oniceconnectionstatechange = null;
      pc.ontrack = null;
      pc.onicecandidate = null;
      try { pc.close(); } catch (err) { /* already closed */ }
    }
    const video = this.shadowRoot?.getElementById("stream");
    if (video && !keepPicture) video.srcObject = null;
    this._mediaStream = null;
    this._sessionId = null;
    this._candQueue = [];
    this._micAvailable = false;
  }

  _setMicEnabled(enabled) {
    this._micWanted = enabled;
    this._micStream?.getAudioTracks().forEach((track) => { track.enabled = enabled; });
    if (!enabled) this._stopAppMicrophone();
    else if (!navigator.mediaDevices?.getUserMedia && this._appMicrophone()) this._startAppMicrophone();
    this._updateView();
  }
  _micEnabled() { return !!this._appMicSession || !!this._micStream?.getAudioTracks().some((track) => track.enabled); }
  _toggleMic() { if (this._state === "answered" && this._micAvailable && !this._audioStalled) this._setMicEnabled(!this._micWanted); }
  _updateMicChip() {
    const chip = this.shadowRoot.getElementById("mic-chip");
    if (!chip) return;
    const on = this._micEnabled() || (this._appMicStarting && this._micWanted);
    this._actionLabel("mic-chip", on ? "Mute my mic" : "Unmute my mic", on ? "mdi:microphone" : "mdi:microphone-off");
    chip.disabled = this._state !== "answered" || !this._micAvailable || this._audioStalled;
    chip.setAttribute("aria-pressed", String(on));
    chip.title = this._audioStalled ? "Source audio stalled — End and reconnect" : this._micAvailable ? "Control what you send to the entrance" : this._micError;
  }
  _reportVideoRatio() {
    const video = this.shadowRoot.getElementById("stream");
    const image = this.shadowRoot.getElementById("ring-image");
    const width = video.srcObject ? video.videoWidth : image.naturalWidth;
    const height = video.srcObject ? video.videoHeight : image.naturalHeight;
    if (!width || !height) return;
    const ratio = width / height;
    if (Number.isFinite(ratio) && ratio >= 0.25 && ratio <= 4) {
      this.style.setProperty("--comelit-video-ratio", String(ratio));
      this.dispatchEvent(new CustomEvent("comelit-video-ratio", {detail:{ratio}, bubbles:true, composed:true}));
    }
  }
  _playVideo(video) {
    const generation = this._connectionGeneration;
    video.play().then(() => {
      if (generation !== this._connectionGeneration) return;
      this._playbackBlocked = false;
      this._updateView();
    }).catch(() => {
      if (generation !== this._connectionGeneration) return;
      this._playbackBlocked = true;
      this._setStatus("Browser blocked playback — choose Enable entrance sound");
      this._updateView();
    });
  }
  _toggleSpeaker() {
    this._speakerMuted = this._playbackBlocked ? false : !this._speakerMuted;
    const video = this.shadowRoot.getElementById("stream");
    if (video) { video.muted = this._speakerMuted; this._playVideo(video); }
    this._updateView();
  }
  _setStatus(text) { this._status = text; const node = this.shadowRoot.getElementById("status"); if (node) node.textContent = text; }
  _actionLabel(id, text, icon) {
    this.shadowRoot.getElementById(`${id}-label`).textContent = text;
    this.shadowRoot.getElementById(`${id}-icon`).setAttribute("icon", icon);
    this.shadowRoot.getElementById(id).setAttribute("aria-label", text);
  }
  _updateView() {
    const root = this.shadowRoot;
    const state = root.getElementById("state");
    if (!state) return;
    const negotiating = this._busy || this._starting || (this._pc && ["new", "connecting"].includes(this._pc.connectionState));
    state.textContent = negotiating ? "Connecting" : ({answered:"In conversation", viewing:"Viewing", ringing:"Incoming call", ended:"Ended", failed:"Failed", idle:"Idle"}[this._state] || this._state);
    state.setAttribute("data-state", this._state);
    this._actionLabel("stop-btn", this._state === "ringing" ? "Dismiss here" : this._owned ? "End call" : "Close view", this._state === "ringing" ? "mdi:phone-missed" : "mdi:phone-hangup");
    root.getElementById("stop-btn").disabled = !this._busy && !this._pc && ["idle", "ended"].includes(this._state);
    const talk = root.getElementById("answer-btn");
    this._actionLabel("answer-btn", this._state === "ringing" ? "Answer call" : "Talk to entrance", this._state === "ringing" ? "mdi:phone-incoming" : "mdi:phone");
    talk.disabled = this._busy || this._state === "answered" || (this._occupied && !this._owned);
    root.getElementById("view-btn").disabled = this._busy || !!this._pc || ["viewing", "answered"].includes(this._state);

    const speaker = root.getElementById("speaker-btn");
    this._actionLabel("speaker-btn", this._playbackBlocked ? "Enable entrance sound" : this._speakerMuted ? "Unmute entrance sound" : "Mute entrance sound", this._speakerMuted ? "mdi:volume-off" : "mdi:volume-high");
    speaker.disabled = !this._pc;
    speaker.setAttribute("aria-pressed", String(!this._speakerMuted));
    this._updateMicChip();
    const health = this._health;
    root.getElementById("mic-status").textContent = this._state !== "answered" ? "" : this._appMicStarting ? "Connecting phone microphone…" : this._appMicError || (!this._micAvailable ? this._micError : "");
    const preview = this._hass?.states?.[this._config.image_entity];
    const imageAt = Date.parse(preview?.state);
    const eventAt = Date.parse(this._lastEventTs);
    const currentPreview = Number.isFinite(imageAt) && (this._state !== "ringing" || imageAt >= eventAt);
    const image = root.getElementById("ring-image");
    const picture = currentPreview ? preview?.attributes?.entity_picture : null;
    const previewUrl = picture ? `${picture}${picture.includes("?") ? "&" : "?"}v=${encodeURIComponent(preview.state)}` : null;
    if (previewUrl && previewUrl !== this._previewUrl) { image.src = previewUrl; this._previewUrl = previewUrl; }
    const live = !!root.getElementById("stream").srcObject;
    image.hidden = live || !previewUrl;
    root.getElementById("empty-video").hidden = live || !!previewUrl;
    root.getElementById("preview-time").textContent = live ? "LIVE" : previewUrl ? `Ring snapshot · ${new Date(imageAt).toLocaleString()}` : "";
    root.getElementById("connection").textContent = health?.connected ? "Connected" : "Checking connection";
    const secure = root.getElementById("secure-link");
    secure.hidden = !this._needsSecureMicrophone();
    if (!secure.hidden) secure.href = this._secureUrl();
    for (const [i, door] of (this._config.doors || []).entries()) {
      const button = root.getElementById(`door-${i}`);
      if (button) button.disabled = this._busy || this._doorBusy.has(door.entity);
    }
  }
  _isVisible() { const rect = this.getBoundingClientRect(); return rect.width > 0 || rect.height > 0; }
  _render() {
    this.shadowRoot.innerHTML = `
      <style>
        :host { display:block; max-width:1000px; margin:0 auto; --ink:#f4f6fb; --dim:#9caabe; }
        * { box-sizing:border-box; } [hidden] { display:none !important; }
        ha-card { display:var(--comelit-console-display,block); grid-template-columns:var(--comelit-console-columns,1fr); overflow:hidden; border:var(--comelit-card-border,1px solid #ffffff20); border-radius:var(--comelit-card-radius,24px); background:#101927; color:var(--ink); box-shadow:0 12px 40px #0003; }
        :host([popup]) { max-width:none; height:100%; margin:0; }
        :host([popup]) ha-card { height:100%; min-height:0; }
        :host([popup]) .panel { min-height:0; overflow:auto; display:flex; flex-direction:column; padding:18px; }
        :host([popup]) .section-label { margin-top:auto; padding-top:18px; }
        .video { min-width:0; min-height:0; position:relative; aspect-ratio:var(--comelit-video-ratio,16/9); background:#070c13; isolation:isolate; }
        video,#ring-image { position:absolute; inset:0; width:100%; height:100%; object-fit:contain; }
        #ring-image { z-index:1; } #empty-video { position:absolute; inset:0; display:grid; place-content:center; justify-items:center; gap:12px; color:#72839b; }
        #empty-video ha-icon { --mdc-icon-size:58px; opacity:.65; }
        .video-top { position:absolute; z-index:2; top:16px; left:16px; right:16px; display:flex; justify-content:space-between; align-items:center; gap:8px; }
        #state { padding:7px 12px; border:1px solid #ffffff24; border-radius:30px; background:#080e18c9; color:white; font-size:13px; font-weight:600; backdrop-filter:blur(10px); }
        #state[data-state=ringing] { background:#17372e; color:#81efb6; border-color:#52d69570; }
        #state[data-state=answered] { background:#124b3b; color:#b5ffda; }
        #preview-time { position:absolute; z-index:2; bottom:12px; left:16px; background:#080e18c9; padding:5px 9px; border-radius:6px; color:#e7edf5; font-size:11px; }
        #preview-time:empty { display:none; }
        .panel { padding:22px; } .heading { display:var(--comelit-heading-display,flex); justify-content:space-between; align-items:center; gap:12px; margin-bottom:8px; }
        h2 { font-size:21px; margin:0; font-weight:600; letter-spacing:-.4px; } #connection { font-size:11px; color:var(--dim); }
        #status { min-height:1.5em; color:#c0ccdc; font-size:13px; line-height:1.5; margin-bottom:16px; }
        .controls,.audio-controls,.doors { display:grid; gap:10px; margin:12px 0; } .controls { grid-template-columns:1fr 1.5fr 1fr; } .audio-controls,.doors { grid-template-columns:repeat(2,minmax(0,1fr)); }
        button,a { -webkit-tap-highlight-color:transparent; touch-action:manipulation; }
        button { min-height:66px; padding:12px 10px; border:1px solid #ffffff24; border-radius:16px; background:#1b283b; color:var(--ink); font:inherit; font-size:13px; font-weight:500; cursor:pointer; display:flex; align-items:center; justify-content:center; gap:9px; transition:background .15s,transform .15s; }
        button ha-icon { --mdc-icon-size:24px; flex:none; } .controls button { flex-direction:column; gap:6px; min-height:84px; }
        button:active:not(:disabled) { transform:scale(.97); } button:focus-visible,a:focus-visible { outline:3px solid #72b7ff; outline-offset:3px; }
        button:disabled { opacity:.35; cursor:default; } #answer-btn { background:#42c797; border-color:#7be5bc; color:#06291e; font-weight:700; }
        #stop-btn { background:#452332; border-color:#9c4a6470; color:#ffb5c4; }
        .audio-controls button[aria-pressed=true] { border-color:#74b7ff60; background:#19324e; color:#bfdeff; }
        .doors button { background:#2e2b26; border-color:#f0bb7045; color:#f8d49f; min-height:62px; }
        .section-label { color:var(--dim); text-transform:uppercase; font-size:10px; letter-spacing:1.5px; margin-top:22px; }
        #mic-status { font-size:12px; color:var(--dim); line-height:1.7; } #mic-status:empty { display:none; }
        #secure-link { display:block; color:#b5ddff; padding:14px; border:1px solid #72b7ff; border-radius:12px; margin:12px 0; text-align:center; text-decoration:none; }
        @media(max-width:700px) { :host([popup]), :host([popup]) ha-card { height:auto; } :host([popup]) .panel { display:block; overflow:visible; padding:18px 14px max(18px,env(safe-area-inset-bottom)); } :host([popup]) .section-label { margin-top:22px; padding-top:0; } ha-card { display:block; border-radius:var(--comelit-card-radius,20px); } .video { aspect-ratio:var(--comelit-video-ratio,4/3); } .panel { padding:18px 14px max(18px,env(safe-area-inset-bottom)); } h2 { font-size:20px; } button { font-size:12px; } .controls { grid-template-columns:1fr 1.5fr 1fr; gap:8px; } .audio-controls button { flex-direction:column; gap:7px; min-height:76px; } }
        @media(prefers-reduced-motion:reduce) { button { transition:none; } }
      </style>
      <ha-card>
        <div class="video"><video id="stream" autoplay playsinline muted></video><img id="ring-image" alt="Snapshot from the last doorbell ring" hidden><div id="empty-video"><ha-icon icon="mdi:video-intercom"></ha-icon><span>Ready for your next visitor</span></div><div class="video-top"><span id="state" role="status">Idle</span></div><span id="preview-time"></span></div>
        <div class="panel">
          <div class="heading"><h2>Door intercom</h2><span id="connection">Checking connection</span></div>
          <div id="status" role="status" aria-live="polite">Idle — choose View or Talk</div>
          <a id="secure-link" target="_blank" rel="noopener" hidden>Open secure intercom</a>
          <div class="controls">
            <button id="view-btn"><ha-icon icon="mdi:video-outline"></ha-icon><span>Live view</span></button>
            <button id="answer-btn"><ha-icon id="answer-btn-icon" icon="mdi:phone"></ha-icon><span id="answer-btn-label">Talk to entrance</span></button>
            <button id="stop-btn"><ha-icon id="stop-btn-icon" icon="mdi:phone-hangup"></ha-icon><span id="stop-btn-label">End call</span></button>
          </div>
          <div class="audio-controls">
            <button id="mic-chip" disabled><ha-icon id="mic-chip-icon" icon="mdi:microphone-off"></ha-icon><span id="mic-chip-label">Unmute my mic</span></button>
            <button id="speaker-btn"><ha-icon id="speaker-btn-icon" icon="mdi:volume-high"></ha-icon><span id="speaker-btn-label">Mute entrance sound</span></button>
          </div>
          <div id="mic-status"></div><div class="section-label">Door access</div><div class="doors" id="doors"></div>
        </div>
      </ha-card>`;
    const video = this.shadowRoot.getElementById("stream");
    for (const event of ["loadedmetadata", "resize"]) video.addEventListener(event, () => this._reportVideoRatio());
    this.shadowRoot.getElementById("ring-image").addEventListener("load", () => this._reportVideoRatio());
    for (const [id, handler] of [["view-btn",()=>this._view()], ["answer-btn",()=>this._answer()], ["stop-btn",()=>this._dismiss()], ["mic-chip",()=>this._toggleMic()], ["speaker-btn",()=>this._toggleSpeaker()]]) {
      this.shadowRoot.getElementById(id).addEventListener("click", handler);
    }
    const doors = this.shadowRoot.getElementById("doors");
    for (const [i, door] of (this._config.doors || []).entries()) {
      const button = document.createElement("button");
      button.id = `door-${i}`;
      button.textContent = `Open ${door.name}`;
      const icon = document.createElement("ha-icon");
      icon.setAttribute("icon", "mdi:door-open");
      button.prepend(icon);
      button.addEventListener("click", () => this._openDoor(door));
      doors.append(button);
    }
    this._updateView();
  }
}
if (!customElements.get("comelit-doorbell-card")) customElements.define("comelit-doorbell-card", ComelitDoorbellCard);
window.customCards = window.customCards || [];
window.customCards.push({type:"comelit-doorbell-card",name:"Comelit intercom console",description:"Live view, on-demand conversation, independent audio controls and door controls."});
