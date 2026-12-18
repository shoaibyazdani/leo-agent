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

const UPDATE_CHECK_COPY = {
  available: ['Update available', 'Save your work before installing. LEO may restart and interrupt active chats.'],
  up_to_date: ['You’re up to date', 'You have the latest update for your selected channel.'],
  local_changes: ['Update needs attention', 'This copy has changes that aren’t in the update channel. Save those changes before switching to the update channel.'],
  check_failed: ['Couldn’t check for updates', 'Check your connection or update channel, then try again.'],
  automatic_check_off: ['Automatic checks are off', 'Choose Check again to look for updates now.'],
};

// Write highlights against the commits that introduced them. Only changes
// between the installed version and the offered update appear here.
const UPDATE_HIGHLIGHTS = {
  '956d604': ['Desktop updates you can review', 'Supported desktop builds can download installers in the background. You choose when to install.'],
  '9a2b8f2': ['Refreshed web controls', 'The message composer, command menu, and dialogs share the desktop’s glass styling.'],
  '96fbbde': ['Clearer updates in the browser', 'Approve an update from the web app and check when LEO is back online.'],
  '5d6212d': ['More reliable quitting', 'Closing the desktop app while it starts now shuts it down cleanly.'],
};

function updateHighlights(data) {
  const commits = Array.isArray(data.changes) ? data.changes : (data.message || '').split('\n')
    .map((line) => line.match(/^\s*•\s+(.+)$/)?.[1]).filter(Boolean);
  const edited = [];
  const other = [];
  for (const commit of commits) {
    const match = /^([0-9a-f]{7,64})\s+(.+)$/i.exec(commit);
    if (!match) continue;
    const note = UPDATE_HIGHLIGHTS[match[1].slice(0, 7)];
    if (note) {
      edited.push(note);
      continue;
    }
    const subject = match[2].replace(/\s+\(#\d+\)$/, '');
    const conventional = subject.match(/^(?:feat|fix|perf)(?:\([^)]+\))?!?:\s*(.+)$/i);
    const title = conventional?.[1] || (/^(?:Add|Improve|Fix|Prevent|Restore|Remove|Support)\s/i.test(subject) ? subject : '');
    if (!title || title.length > 110 || /\b(?:ci|tests?|fixtures?|workflow|release lane|lint|typecheck)\b/i.test(title)) continue;
    other.push([title[0].toUpperCase() + title.slice(1)]);
  }
  return [...new Map([...edited, ...other].map((note) => [note[0], note])).values()].slice(0, 4);
}

function updateCheckState({ state, available, message = '' }) {
  if (state) return state;
  // Older backends only provide an availability flag and the CLI report.
  if (available) return 'available';
  if (/\b[1-9]\d* ahead\)|would downgrade|History has diverged/.test(message)) return 'local_changes';
  if (message.startsWith('Already up to date')) return 'up_to_date';
  if (message.startsWith('Could not check')) return 'check_failed';
  if (message.startsWith('Automatic checks are off')) return 'automatic_check_off';
  return null;
}

function updateCheckCopy(data) {
  if (data.state === 'manual_install' || (data.install_kind && data.install_kind !== 'git')) {
    return ['Update through your installer', data.message || 'Use the same installer you used to set up LEO.'];
  }
  return UPDATE_CHECK_COPY[updateCheckState(data)]
    || ['No update ready to install', 'Check again later.'];
}

class LeoUpdates extends HTMLElement {
  constructor() {
    super();
    const root = this.attachShadow({ mode: 'open' });
    root.innerHTML = `
      <style>
        :host {
          display:inline-flex; -webkit-app-region:no-drag; app-region:no-drag;
          font:13px/1.5 system-ui;
          --update-panel:var(--color-surface-strong, var(--surface-2, #171b27));
          --update-text:var(--color-text, var(--text-primary, #f2f5ff));
          --update-muted:var(--color-text-secondary, var(--text-secondary, #b9c2d6));
          --update-line:var(--color-hairline, var(--border-strong, #929bc250));
          --update-accent:var(--color-accent, var(--accent, #cdb3ff));
          --update-on-accent:var(--color-on-accent, var(--on-accent, #151022));
          --update-hover:color-mix(in srgb, var(--update-text) 8%, transparent);
        }
        button {
          font:inherit; cursor:pointer; color:inherit; background:transparent;
          border:1px solid var(--update-line); padding:7px 12px; border-radius:10px;
        }
        button:hover, summary:hover { background:var(--update-hover); }
        :is(button, summary):focus-visible { outline:2px solid var(--update-accent); outline-offset:2px; }
        #trigger { font-size:12px; padding:3px 10px; white-space:nowrap; }
        #trigger.available {
          color:var(--update-accent);
          border-color:color-mix(in srgb, var(--update-accent) 45%, transparent);
          background:color-mix(in srgb, var(--update-accent) 12%, transparent);
        }
        .primary { background:var(--update-accent); color:var(--update-on-accent); font-weight:650; }
        .primary:hover { background:var(--update-accent); filter:brightness(1.1); }
        dialog {
          margin:auto;
          background:linear-gradient(var(--update-panel), var(--update-panel)), var(--color-bg, var(--bg-base, #171b27));
          color:var(--update-text);
          width:min(460px, calc(100% - 32px)); max-height:calc(100% - 32px);
          border:1px solid var(--update-line); border-radius:20px;
          padding:24px; box-sizing:border-box; box-shadow:0 24px 80px #05071370;
        }
        dialog::backdrop { background:#06091499; }
        header { display:flex; justify-content:space-between; align-items:center; gap:12px; }
        h2 { margin:0; font-size:14px; font-weight:600; color:var(--update-muted); }
        #close { width:32px; height:32px; padding:0; font-size:20px; line-height:1; }
        #status { margin:12px 0 18px; }
        #status:focus { outline:none; }
        h3 { margin:0; font-size:25px; line-height:1.2; letter-spacing:-.025em; }
        p { margin:8px 0 0; color:var(--update-muted); white-space:pre-wrap; overflow-wrap:anywhere; }
        #changes { margin:0 0 14px; }
        #changes h4 { margin:0; font-size:14px; }
        #changes ul { padding:0; margin:6px 0 0; list-style:none; }
        #changes li { padding:8px 0; border-bottom:1px solid var(--update-line); }
        #changes li:last-child { border-bottom:0; }
        #changes strong { font-weight:650; }
        #changes li p { margin:2px 0 0; }
        #install-note { margin:0 0 16px; font-size:12px; }
        details { margin-bottom:18px; }
        summary {
          width:fit-content; padding:5px 8px; margin-left:-8px; border-radius:8px;
          color:var(--update-muted); cursor:pointer;
        }
        pre {
          margin:6px 0 0; padding:12px; border:1px solid var(--update-line); border-radius:10px;
          max-height:min(28vh, 220px); overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere;
          font:12px/1.55 ui-monospace, monospace; color:var(--update-muted);
        }
        footer {
          display:flex; flex-wrap:wrap; align-items:center; gap:8px;
          padding-top:14px; border-top:1px solid var(--update-line);
        }
        footer:empty { display:none; }
        footer .primary { margin-inline-start:auto; }
        @media (max-width:700px) { #trigger { font-size:11px; padding:3px 6px; } }
      </style>
      <button id="trigger" type="button" aria-haspopup="dialog" aria-live="polite">Updates</button>
      <dialog aria-labelledby="title">
        <header>
          <h2 id="title">LEO updates</h2>
          <button id="close" type="button" aria-label="Close updates">×</button>
        </header>
        <section id="status" role="status" aria-atomic="true" tabindex="-1">
          <h3></h3>
          <p hidden></p>
        </section>
        <section id="changes" aria-labelledby="changes-title" hidden>
          <h4 id="changes-title">What’s new</h4>
          <ul role="list"></ul>
          <p id="no-highlights" hidden>Release notes aren’t available for this update.</p>
        </section>
        <p id="install-note" hidden></p>
        <details hidden>
          <summary>Update log</summary>
          <pre></pre>
        </details>
        <footer></footer>
      </dialog>`;
    this.trigger = root.querySelector('#trigger');
    this.dialog = root.querySelector('dialog');
    this.resultRegion = root.querySelector('#status');
    this.heading = root.querySelector('h3');
    this.message = root.querySelector('p');
    this.changes = root.querySelector('#changes');
    this.changeList = this.changes.querySelector('ul');
    this.noHighlights = root.querySelector('#no-highlights');
    this.installNote = root.querySelector('#install-note');
    this.details = root.querySelector('details');
    this.report = root.querySelector('pre');
    this.footer = root.querySelector('footer');
    root.querySelector('#close').onclick = () => this.dialog.close();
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

  show(title, { summary = '', highlights, note = '', details = '', actions = [], primary } = {}) {
    const focusedAction = this.footer.contains(this.shadowRoot.activeElement);
    this.nativeDialogKey = null;
    this.heading.textContent = title;
    this.message.textContent = summary;
    this.message.hidden = !summary;
    this.changes.hidden = !highlights;
    this.noHighlights.hidden = !highlights || highlights.length > 0;
    this.changeList.replaceChildren();
    for (const [label, description] of highlights || []) {
      const item = document.createElement('li');
      const heading = document.createElement('strong');
      heading.textContent = label;
      item.appendChild(heading);
      if (description) {
        const text = document.createElement('p');
        text.textContent = description;
        item.appendChild(text);
      }
      this.changeList.appendChild(item);
    }
    this.installNote.textContent = note;
    this.installNote.hidden = !note;
    this.details.open = false;
    this.details.hidden = !details;
    this.report.textContent = details;
    this.footer.replaceChildren();
    for (const [label, run] of [...actions, ...(primary ? [primary] : [])]) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = label;
      if (label === primary?.[0]) button.className = 'primary';
      button.onclick = run;
      this.footer.appendChild(button);
    }
    if (focusedAction) this.resultRegion.focus();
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
      this.show('Couldn’t complete the update request', {
        summary: 'Check that LEO is running, then try again.',
        details: error.message,
        actions: [['Last update', () => this.status()], ['Check again', () => this.check(true)]],
      });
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
    if (this.nativeDialogKey === dialogKey) return true;
    const release = ['Download latest release', () => this.openRelease()];
    const copy = {
      ready: ['Update ready', 'LEO ' + version + ' is ready to install. Save your work before continuing.'],
      checking: ['Checking for updates…', 'Looking for the latest official release.'],
      downloading: ['Downloading update…', 'You can keep using LEO while the download finishes.'],
      installing: ['Installer opened', 'Follow the installer’s prompts to finish the update.'],
      error: ['Couldn’t prepare the update', 'LEO will check again in the background.'],
      'retry-wait': ['Waiting to retry', 'LEO will try again. You can also download the official release.'],
      'install-error': ['Couldn’t open the installer', 'Download the official release or try again later.'],
      idle: ['Automatic checks are on', 'LEO checks for new versions and downloads them in the background.'],
    };
    const [title, summary] = copy[phase] ?? copy.idle;
    this.show(title, {
      summary: summary + ' Installed version: ' + shell.shellVersion + '.',
      actions: phase === 'installing' ? [] : [release],
      primary: phase === 'ready' ? [label, () => this.run('Waiting for confirmation…', async () => {
        await window.leo.invoke('leo:restart-to-update');
        await this.refreshNativeUpdate();
      })] : undefined,
    });
    this.nativeDialogKey = dialogKey;
    return true;
  }

  async showPackagedInstall() {
    const version = await this.installedVersion();
    this.show('Download a desktop update', {
      summary: `Installed version: ${version || 'unavailable'}. Automatic updates are not available for this installation. Download the latest official release and run its installer.`,
      primary: ['Download latest release', () => this.openRelease()],
    });
  }

  check(manual) {
    return this.run('Checking for updates…', async () => {
      const data = await this.request('/updates/check' + (manual ? '?manual=true' : ''));
      this.nativeUpdateEnabled = this.isPackagedDesktop(data);
      if (this.nativeUpdateEnabled && await this.refreshNativeUpdate()) return;
      const browser = typeof window.leo?.invoke !== 'function';
      const available = data.available && (!browser || this.isBrowserGit(data));
      this.badge(available, { browser });
      if (!manual && !this.dialog.open) return;
      if (this.nativeUpdateEnabled) {
        await this.showPackagedInstall();
        return;
      }
      const [title, summary] = updateCheckCopy(data);
      const highlights = available ? updateHighlights(data) : undefined;
      this.show(title, {
        summary: available ? '' : summary,
        highlights,
        note: available ? summary : '',
        actions: [['Last update', () => this.status()], ['Check again', () => this.check(true)]],
        primary: available ? [browser ? 'Restart to update' : 'Install update', () => this.apply(data.target, undefined, highlights)] : undefined,
      });
    });
  }

  apply(target, approvalId, highlights) {
    const browser = typeof window.leo?.invoke !== 'function';
    return this.run(approvalId ? 'Installing update…' : 'Preparing update…', async () => {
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
        this.show('Approve this update?', {
          summary: 'Install LEO update ' + target.slice(0, 12) + '?',
          highlights,
          note: 'Save your work before approving. LEO may restart and interrupt active chats.',
          actions: [['Decline update', () => this.deny(result.approval_id)]],
          primary: ['Approve and install', () => this.apply(target, result.approval_id, highlights)],
        });
        return;
      }
      const actions = [['Last update', () => this.status()]];
      if (result.updated) this.badge(false);
      if (result.restarted) {
        this.trigger.textContent = 'Restarting…';
        this.show('Restarting LEO…', { summary: 'Waiting for LEO to come back online.', details: result.message });
        await this.watchRestart(result.receipt_id, { browser });
        return;
      }
      if (!result.updated) {
        this.show('Update wasn’t installed', {
          summary: /^Update target changed/.test(result.message || '')
            ? 'A different update is now available. Check again before installing.'
            : 'Open the update log for the reason, then check again when you’re ready.',
          details: result.message,
          actions: [...actions, ['Check again', () => this.check(true)]],
        });
        return;
      }
      if (result.deps_ok === false) {
        this.show('Update needs attention', {
          summary: 'LEO couldn’t finish preparing the new version. See the update log before restarting.',
          details: result.message,
          actions,
        });
        return;
      }
      const shell = await window.leo?.invoke('leo:api-status').catch(() => null);
      this.show('Update installed', {
        summary: 'Restart the LEO service to use the new version.',
        details: result.message,
        actions,
        primary: shell && !shell.external ? ['Restart LEO', () => window.leo.invoke('leo:reload')] : undefined,
      });
    });
  }

  deny(id) {
    return this.run('Recording decision…', async () => {
      await this.request('/approvals/' + encodeURIComponent(id) + '/resolve', {
        approved: false, confirm_action: 'slash.update',
      });
      this.awaitingDecision = false;
      this.show('Update declined', { actions: [['Check again', () => this.check(true)]] });
    });
  }

  showReceipt(receipt, { waiting = false, reloadLabel } = {}) {
    const [title, summary] = !receipt.id ? ['No update history yet', 'Your next update will appear here.']
      : receipt.rolled_back ? ['Previous version restored', 'LEO is running on a previous version. See the details for the rollback result.']
      : receipt.outcome === 'running' ? ['Update in progress', 'LEO is still working on this update.']
      : receipt.outcome === 'success' ? ['Update installed', receipt.verified ? 'LEO is back online and the update was verified.' : 'See the details for the installation and restart status.']
      : ['Last update needs attention', 'Open the update log to see what happened.'];
    this.show(title, {
      summary,
      details: receipt.id ? receipt.message : '',
      actions: reloadLabel ? [] : [
        waiting ? ['Last update', () => this.status()]
          : receipt.outcome === 'running' ? ['Check restart', () => this.status()]
          : ['Check again', () => this.check(true)],
      ],
      primary: reloadLabel ? [reloadLabel, () => location.reload()] : undefined,
    });
  }

  status() {
    return this.run('Reading the last update…', async () => {
      const receipt = await this.request('/updates/status');
      const expected = this.browserRestartReceiptId;
      if (expected && receipt.id !== expected) {
        this.show('Still waiting for LEO', {
          summary: 'This restart could not be verified yet.',
          actions: [['Check restart', () => this.status()]],
        });
        return;
      }
      const verified = expected && isVerifiedRestart(receipt);
      if (expected && receipt.outcome !== 'running') this.trigger.textContent = verified ? 'Updated' : 'Review update';
      this.showReceipt(receipt, { reloadLabel: verified ? 'Reload updated page' : undefined });
    });
  }

  async watchRestart(id, { browser = false } = {}) {
    if (browser) this.browserRestartReceiptId = id || null;
    if (!id) {
      this.trigger.textContent = 'Review update';
      this.show('Restart could not be verified', {
        summary: 'LEO did not return an update receipt.',
        actions: [['Last update', () => this.status()]],
      });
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
      this.showReceipt(receipt, {
        waiting: browser && !verified,
        reloadLabel: !browser ? 'Reload app' : verified ? 'Reload updated page' : undefined,
      });
      return;
    }
    this.trigger.textContent = 'Review update';
    this.show('Still waiting for LEO', {
      summary: 'The restart hasn’t been verified. Check the last update for its current status.',
      actions: [['Last update', () => this.status()]],
    });
  }
}

customElements.define('leo-updates', LeoUpdates);
