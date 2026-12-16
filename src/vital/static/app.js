// static/app.js — Panopto embed + pause-gated tutor chat.
//
// Gating model: chat is disabled while the video plays, while a request is in
// flight, and while a Panopto in-video quiz is on screen. The Embed API has
// no quiz event, but a displayed quiz parks the playhead at its anchor while
// paused - so instructor-declared anchor times (window.QUIZ_TIMES_MS) plus a
// small window identify it. The server enforces the same windows.
const QUIZ_LOCK_WINDOW_MS = 5000; // mirror of viewer_routes.QUIZ_LOCK_WINDOW_MS

class ChatApp {
  constructor(server, panoptoSessionId, vitalLectureId) {
    this.server = server;
    this.panoptoSessionId = panoptoSessionId;
    this.lectureId = vitalLectureId || panoptoSessionId;
    this.embedApi = null;

    this.isPlaying = false;
    this.isPending = false;
    this.inQuiz = false;
    this.quizTimesMs = Array.isArray(window.QUIZ_TIMES_MS) ? window.QUIZ_TIMES_MS : [];

    // Panopto auth fallback: onIframeReady fires only after embedded auth
    // succeeds, so a timer that outlives it means the student is stuck on a
    // login wall inside the nested iframe (Canvas > VITAL > Panopto).
    this._videoReady = false;
    this._authTimer = null;

    this.inputEl = null;
    this.sendEl = null;
    this.spinnerEl = null;
    this.logEl = null;
  }

  init() {
    // UI refs first: Embed API callbacks can fire at any moment afterwards.
    this.setupChat();
    if (this.panoptoSessionId) {
      this._authTimer = setTimeout(() => this.showAuthFallback(), 8000);
      this.loadEmbedApi();
    } else {
      // Nothing to embed; offer the direct Panopto link straight away.
      this.showAuthFallback();
    }
    this.updateChatAvailability();
  }

  loadEmbedApi() {
    const boot = () => {
      this.embedApi = new EmbedApi('player', {
        width: '100%',
        height: '100%',
        serverName: this.server.replace(/^https?:\/\//, ''),
        sessionId: this.panoptoSessionId,
        videoParams: {
          interactivity: 'none',
          showtitle: 'false'
        },
        events: {
          onIframeReady: () => {
            this._videoReady = true;
            clearTimeout(this._authTimer);
            this.hideAuthFallback();
            this.embedApi.loadVideo();
          },
          onReady: () => this.updateChatAvailability(),
          onStateChange: (s) => this.handleStateChange(s)
        }
      });
    };
    if (window.EmbedApi) boot();
    else window.onPanoptoEmbedApiReady = boot;
  }

  handleStateChange(state) {
    const PS = window.PlayerState;
    if (!PS) return;
    if (state === PS.Playing) {
      this.isPlaying = true;
    } else if (state === PS.Paused || state === PS.Ended) {
      this.isPlaying = false;
    }
    if (state === PS.Ended) this.showSurveyPrompt();
    this.inQuiz = !this.isPlaying && this._pausedAtQuizAnchor();
    this.updateChatAvailability();
  }

  _pausedAtQuizAnchor() {
    if (!this.quizTimesMs.length || !this.embedApi) return false;
    // getCurrentTime() is synchronous in this Embed API build (a cached
    // value refreshed by the iframe's state messages).
    const seconds = this.embedApi.getCurrentTime();
    if (typeof seconds !== 'number' || Number.isNaN(seconds)) return false;
    const ms = seconds * 1000;
    return this.quizTimesMs.some((anchor) => Math.abs(ms - anchor) <= QUIZ_LOCK_WINDOW_MS);
  }

  /* ── Panopto auth fallback banner ─────────────────────────────── */

  showAuthFallback() {
    if (this._videoReady || document.getElementById('authFallback')) return;
    const player = document.getElementById('player');
    if (!player) return;

    const banner = document.createElement('div');
    banner.id = 'authFallback';
    banner.className = 'auth-fallback';
    banner.append('Video not loading? You may need to sign in: ');

    if (window.PANOPTO_VIEWER_URL) {
      const link = document.createElement('a');
      link.href = window.PANOPTO_VIEWER_URL;
      link.target = '_blank';
      link.rel = 'noopener';
      link.textContent = 'open this lecture in Panopto';
      banner.append(link);
      banner.append(' (sign in there), then ');
    }

    const reload = document.createElement('button');
    reload.type = 'button';
    reload.textContent = 'reload this page';
    reload.addEventListener('click', () => location.reload());
    banner.append(reload);

    player.parentNode.insertBefore(banner, player);
  }

  hideAuthFallback() {
    const banner = document.getElementById('authFallback');
    if (banner) banner.remove();
  }

  /* ── End-of-video survey prompt ────────────────────────────────── */

  // Credit for watching is claimed through the survey, so its link stays
  // hidden until the player reports Ended. Scrubbing to the end also counts;
  // that was an accepted trade-off rather than tracking watched time.
  showSurveyPrompt() {
    const url = window.SURVEY_URL;
    const dialog = document.getElementById('surveyDialog');
    if (!url || !dialog) return;

    const headerBtn = document.getElementById('surveyBtn');
    if (headerBtn) {
      headerBtn.href = url;
      headerBtn.hidden = false; // stays available after "Not now"
    }
    if (dialog.open) return;

    const link = document.getElementById('surveyLink');
    link.href = url;
    link.onclick = () => dialog.close();
    document.getElementById('surveyLater').onclick = () => dialog.close();
    dialog.showModal();
  }

  /* ── Chat UI ───────────────────────────────────────────────────── */

  updateChatAvailability() {
    if (!this.inputEl || !this.sendEl) return;
    const disabled = this.isPlaying || this.isPending || this.inQuiz;
    this.inputEl.disabled = disabled;
    this.sendEl.disabled = disabled;
    if (this.quizNoticeEl) this.quizNoticeEl.hidden = !this.inQuiz;
  }

  setupChat() {
    this.inputEl = document.getElementById('userInput');
    this.sendEl = document.getElementById('sendBtn');
    this.spinnerEl = document.getElementById('chatSpinner');
    this.logEl = document.getElementById('chatLog');
    this.quizNoticeEl = document.getElementById('quizNotice');
    if (!this.inputEl || !this.sendEl) return;

    this.inputEl.focus();

    const sendAndRefocus = (e) => {
      e.preventDefault();
      this.sendMessage().finally(() => {
        setTimeout(() => { if (!this.inputEl.disabled) this.inputEl.focus(); }, 0);
      });
    };
    this.sendEl.addEventListener('click', sendAndRefocus);
    this.inputEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') sendAndRefocus(e);
    });
  }

  _escapeHtml(s) {
    return String(s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  _appendLog(role, text) {
    const roleLabel = role === 'user' ? 'You' : 'VITAL';
    const html = `<div class="chat-row"><strong class="role">${roleLabel}:</strong> ${this._escapeHtml(text)}</div>`;
    this.logEl.insertAdjacentHTML('beforeend', html);
    this.logEl.scrollTop = this.logEl.scrollHeight;
  }

  async sendMessage() {
    const msg = this.inputEl.value.trim();
    if (!msg || this.isPending || this.inQuiz) return;

    this.isPending = true;
    this.updateChatAvailability();
    if (this.spinnerEl) this.spinnerEl.hidden = false;

    this._appendLog('user', msg);
    this.inputEl.value = '';

    try {
      let tSeconds = null;
      try {
        if (this.embedApi && typeof this.embedApi.getCurrentTime === 'function') {
          tSeconds = await this.embedApi.getCurrentTime();
        }
      } catch (e) { /* no player position available; send without it */ }

      const res = await fetch((window.BASE || '') + '/chat', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': window.CSRF_TOKEN || ''
        },
        body: JSON.stringify({ message: msg, lecture_id: this.lectureId, t_seconds: tSeconds })
      });
      const { response } = await res.json();
      this._appendLog('bot', response || '[No response]');
    } catch {
      this._appendLog('bot', '[Error]');
    } finally {
      this.isPending = false;
      if (this.spinnerEl) this.spinnerEl.hidden = true;
      this.updateChatAvailability();
    }
  }
}

window.addEventListener('DOMContentLoaded', () => {
  const app = new ChatApp(window.SERVER, window.PANOPTO_SESSION, window.VITAL_SESSION);
  window.vitalApp = app; // console/debug handle
  app.init();
});
