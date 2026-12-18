// Shared by the dashboard and Electron. Only a human click can start an install.
const RELEASE_URL = 'https://github.com/shoaibyazdani/leo-agent/releases/latest';
const RESTART_POLL_MS = 2000;
// The default server health verification is 120s, plus restart scheduling.
// Hosts can configure longer windows; Last update can pick up a late receipt.
const BROWSER_RESTART_POLL_ATTEMPTS = 70;
const DESKTOP_RESTART_POLL_ATTEMPTS = 45;

function isVerifiedRestart(receipt) {
  return receipt.outcome === 'success' && receipt.verified === true && !receipt.rolled_back;
}

class LeoUpdates extends HTMLElement {
  constructor() {
    super();
    const root = this.attachShadow({ mode: 'open' });
    root.innerHTML = `
      <style>
        :host { display:inline-flex; -webkit-app-region:no-drag; font:13px/1.5 system-ui; }
        button { font:inherit; cursor:pointer; color:inherit; background:transparent;
          border:1px solid #9395ad55; padding:5px 11px; border-radius:16px; }
        button:hover { background:#989fc42a; }
        button:disabled { opacity:.6; cursor:wait; }
        #trigger { font-size:12px; padding:3px 10px; white-space:nowrap; }
        #trigger.available, .primary { background:#b8dcff; color:#10182d; font-weight:600; }
        dialog { margin:auto; background:#171b27; color:#f2f5ff; width:min(430px, 82vw);
          border:1px solid #929bc250; border-radius:18px; padding:22px; box-sizing:border-box; }
        dialog::backdrop { background:#06091499; }
        h2 { margin:0; font-size:18px; }
        p { white-space:pre-wrap; overflow-wrap:anywhere; max-height:48vh; overflow:auto; }
        footer { display:flex; flex-wrap:wrap; gap:8px; justify-content:flex-end; }
        @media(max-width:700px) { #trigger { font-size:11px; padding:3px 6px; } }
      </style>
      <button id="trigger" type="button" aria-haspopup="dialog" aria-live="polite">Updates</button>
      <dialog aria-labelledby="title">
        <h2 id="title">LEO updates</h2>
        <p role="status"></p>
        <footer></footer>
      </dialog>`;
    this.trigger = root.querySelector('#trigger');
    this.dialog = root.querySelector('dialog');
    this.message = root.querySelector('p');
    this.footer = root.querySelector('footer');
    this.trigger.onclick = () => {
      this.dialog.showModal();
      if (!this.busy && !this.footer.childElementCount) {
        if (this.browserRestartReceiptId && !this.awaitingDecision) this.status();
        else this.check(true);
      }
    };
    this.dialog.onclose = () => {
      if (!this.busy && !this.awaitingDecision) this.footer.replaceChildren();
    };
  }

  connectedCallback() {
    this.check(false);
    this.timer = setInterval(() => {
      if (!document.hidden && !this.dialog.open && !this.awaitingDecision) this.check(false);
    }, 300000);
    if (window.leo?.invoke) this.nativeTimer = setInterval(() => {
      if (this.nativeUpdateEnabled && !document.hidden && !this.busy && !this.awaitingDecision) {
        void this.refreshNativeUpdate();
      }
    }, 5000);
  }

  disconnectedCallback() { clearInterval(this.timer); clearInterval(this.nativeTimer); }

  async request(path, body = {}) {
    const headers = { 'Content-Type': 'application/json', 'X-Leo-Update': '1' };
    const token = sessionStorage.getItem('leo_api_token');
    if (token) headers.Authorization = 'Bearer ' + token;
    const response = await fetch(path, { method: 'POST', headers, body: JSON.stringify(body) });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Update request failed.');
    return data;
  }

  show(message, actions = []) {
    this.nativeDialogKey = null;
    this.message.textContent = message;
    this.footer.replaceChildren();
    for (const [label, run] of [['Close', () => this.dialog.close()], ...actions]) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = label;
      if (label !== 'Close') button.className = 'primary';
      button.onclick = run;
      this.footer.appendChild(button);
    }
  }

  badge(available, { browser = false } = {}) {
    this.trigger.classList.toggle('available', available);
    this.trigger.textContent = available ? (browser ? 'Update ready' : 'Update available') : 'Updates';
  }

  isBrowserGit(data) {
    return data.install_kind === 'git' && typeof window.leo?.invoke !== 'function';
  }

  async run(message, operation) {
    if (this.busy) return;
    this.busy = true;
    this.show(message);
    try {
      await operation();
    } catch (error) {
      this.awaitingDecision = false;
      this.show(error.message || 'Could not reach LEO.', [
        ['Check again', () => this.check(true)], ['Last update', () => this.status()],
      ]);
    } finally {
      this.busy = false;
    }
  }

  // The Electron shell reports the installed desktop version; a plain
  // browser has no shell, so the backend version is the fallback.
  async installedVersion() {
    const bridge = window.leo;
    if (bridge && typeof bridge.invoke === 'function') {
      try {
        const shell = await bridge.invoke('leo:api-status');
        if (shell && shell.shellVersion) return shell.shellVersion;
      } catch { /* fall through to /health */ }
    }
    try {
      const response = await fetch('/health');
      if (response.ok) {
        const health = await response.json();
        if (health && health.version) return health.version;
      }
    } catch { /* version is supplementary */ }
    return null;
  }

  // A packaged desktop install is frozen or unknown to the installer
  // detector AND runs inside the Electron shell. Git checkouts keep the
  // checkout update flow even in the desktop app.
  isPackagedDesktop(data) {
    const bridge = window.leo;
    const inShell = Boolean(bridge && typeof bridge.invoke === 'function');
    return inShell && (data.install_kind === 'standalone' || data.install_kind === 'unknown');
  }

  openRelease() {
    window.open(RELEASE_URL, '_blank', 'noopener');
  }

  async refreshNativeUpdate() {
    let shell;
    try { shell = await window.leo?.invoke('leo:api-status'); } catch { return false; }
    if (!this.nativeUpdateEnabled || !shell?.packagedUpdate || this.awaitingDecision) return false;
    const { phase, version, action } = shell.packagedUpdate;
    const label = action === 'restart-to-update' ? 'Restart to update' : 'Open installer';
    if (phase === 'unavailable') return false;
    this.badge(phase === 'ready' || phase === 'downloading');
    if (phase === 'ready') this.trigger.textContent = label;
    if (phase === 'downloading') this.trigger.textContent = 'Downloading update…';
    if (phase === 'installing') this.trigger.textContent = 'Opening installer…';
    if (!this.dialog.open && !this.busy) return true;
    const dialogKey = JSON.stringify([phase, version, action, shell.shellVersion]);
    if (this.nativeDialogKey === dialogKey && this.footer.childElementCount) return true;
    const release = ['Download latest release', () => this.openRelease()];
    const titles = {
      ready: 'LEO ' + version + ' matches the official release inventory. Open the installer to finish the update.',
      checking: 'LEO is checking the official release feed.',
      downloading: 'LEO is downloading an update in the background.',
      installing: 'Finish the update in the installer. It does not complete automatically.',
      error: 'The update could not be downloaded or verified. LEO will check again in the background.',
      'retry-wait': 'LEO is waiting before trying this installer again. You can download it from the official release instead.',
      'install-error': 'The downloaded installer could not be opened. Use the official release or try again later.',
      idle: 'LEO checks for updates and downloads them in the background. Quitting never installs them.',
    };
    const actions = phase === 'ready'
      ? [[label, () => this.run('Waiting for confirmation…', async () => {
          await window.leo.invoke('leo:restart-to-update');
          await this.refreshNativeUpdate();
        })]] : [];
    if (phase !== 'installing') actions.push(release);
    this.show('Installed version: ' + shell.shellVersion + '.\n\n' + (titles[phase] ?? titles.idle), actions);
    this.nativeDialogKey = dialogKey;
    return true;
  }

  async showPackagedInstall() {
    const version = await this.installedVersion();
    this.show(
      `Installed version: ${version || 'unavailable'}.\n\n`
      + 'LEO Desktop is updated by installing a new official release. '
      + 'Download the latest release and run its installer; your data stays in place.\n\n'
      + 'Automatic updates are not available for this installation.',
      [['Download latest release', () => this.openRelease()]],
    );
  }

  check(manual) {
    return this.run('Checking for updates…', async () => {
      const data = await this.request('/updates/check' + (manual ? '?manual=true' : ''));
      this.nativeUpdateEnabled = this.isPackagedDesktop(data);
      if (this.nativeUpdateEnabled && await this.refreshNativeUpdate()) return;
      const browser = typeof window.leo?.invoke !== 'function';
      const available = data.available && (!browser || this.isBrowserGit(data));
      this.badge(available, { browser });
      if (!manual && !this.dialog.open) {
        this.footer.replaceChildren();
        return;
      }
      if (this.isPackagedDesktop(data)) {
        await this.showPackagedInstall();
        return;
      }
      const actions = [['Last update', () => this.status()], ['Check again', () => this.check(true)]];
      const details = data.message || 'Update information unavailable.';
      if (browser && available) {
        actions.push(['Restart to update', () => this.apply(data.target)]);
        this.show(details + '\n\nThe update is ready on the LEO host. Nothing is installed until you continue. Save your work first; restarting the service can interrupt active chats.', actions);
        return;
      }
      if (available) actions.push(['Install update', () => this.apply(data.target)]);
      this.show(available ? details + '\n\nSave your work first. Restarting can interrupt active chats.' : details, actions);
    });
  }

  apply(target, approvalId) {
    const browser = typeof window.leo?.invoke !== 'function';
    return this.run('Installing update…', async () => {
      if (browser) this.browserRestartReceiptId = null;
      if (approvalId) {
        await this.request('/approvals/' + encodeURIComponent(approvalId) + '/resolve', {
          approved: true, confirm_action: 'slash.update',
        });
        this.awaitingDecision = false;
      }
      const result = await this.request('/updates/apply', { target, approval_id: approvalId });
      if (result.approval_id) {
        this.awaitingDecision = true;
        const confirmation = browser
          ? ' on the LEO host and restart the service if supported?'
          : ' and restart LEO?';
        this.show('Approval required for slash.update\nInstall commit ' + target + confirmation, [
          ['Deny', () => this.deny(result.approval_id)],
          ['Approve and install', () => this.apply(target, result.approval_id)],
        ]);
        return;
      }
      const actions = [['Last update', () => this.status()]];
      if (result.updated) this.badge(false);
      if (result.updated && result.deps_ok !== false && !result.restarted && window.leo?.invoke) {
        const shell = await window.leo.invoke('leo:api-status');
        if (!shell.external) actions.push(['Restart LEO', () => window.leo.invoke('leo:reload')]);
      }
      let message = result.message;
      if (result.updated && !result.restarted && result.deps_ok !== false) {
        const handoff = 'Restart the LEO service to load the new version.';
        message = browser && message ? message + '\n\n' + handoff : 'Update installed. ' + handoff;
      }
      this.show(message, actions);
      if (result.restarted) {
        this.trigger.textContent = 'Restarting…';
        await this.watchRestart(result.receipt_id, { browser });
      }
    });
  }

  deny(id) {
    return this.run('Recording decision…', async () => {
      await this.request('/approvals/' + encodeURIComponent(id) + '/resolve', {
        approved: false, confirm_action: 'slash.update',
      });
      this.awaitingDecision = false;
      this.show('Update declined.');
    });
  }

  status() {
    return this.run('Reading the last update…', async () => {
      const result = await this.request('/updates/status');
      const actions = [['Check again', () => this.check(true)]];
      const expected = this.browserRestartReceiptId;
      if (expected && result.id !== expected) {
        this.show('This restart could not be verified yet.', [...actions, ['Check restart', () => this.status()]]);
        return;
      }
      if (expected && result.outcome === 'running') {
        this.show(result.message, [...actions, ['Check restart', () => this.status()]]);
        return;
      }
      if (expected) {
        const verified = isVerifiedRestart(result);
        this.trigger.textContent = verified ? 'Updated' : 'Review update';
        if (verified) actions.push(['Reload updated page', () => location.reload()]);
      }
      this.show(result.message, actions);
    });
  }

  async watchRestart(id, { browser = false } = {}) {
    if (browser) this.browserRestartReceiptId = id || null;
    if (!id) {
      this.trigger.textContent = 'Review update';
      this.show('The restart did not return a verification receipt.', [['Last update', () => this.status()]]);
      return;
    }
    const attempts = browser ? BROWSER_RESTART_POLL_ATTEMPTS : DESKTOP_RESTART_POLL_ATTEMPTS;
    for (let attempt = 0; attempt < attempts; attempt++) {
      await new Promise((resolve) => setTimeout(resolve, RESTART_POLL_MS));
      let receipt;
      try { receipt = await this.request('/updates/status'); }
      catch { continue; }
      if (receipt.id !== id || receipt.outcome === 'running') continue;
      const verified = isVerifiedRestart(receipt);
      this.trigger.textContent = verified ? 'Updated' : 'Review update';
      const actions = !browser || verified
        ? [[browser ? 'Reload updated page' : 'Reload', () => location.reload()]]
        : [['Last update', () => this.status()]];
      this.show(receipt.message, actions);
      return;
    }
    this.trigger.textContent = 'Review update';
    this.show('Restart could not be verified yet.', [['Last update', () => this.status()]]);
  }
}

customElements.define('leo-updates', LeoUpdates);
