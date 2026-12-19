'use strict';

const headline = document.querySelector('#headline');
const status = document.querySelector('#status');
const recovery = document.querySelector('#recovery');
const retry = document.querySelector('#retry');
const details = document.querySelector('#details');
const reason = document.querySelector('#reason');

function showState(mode, diagnostic) {
  const starting = mode === 'starting';
  document.body.dataset.mode = mode;
  headline.firstChild.textContent = starting ? 'Opening ' : 'Couldn’t open ';
  status.textContent = starting
    ? (diagnostic || 'Connecting to your workspace…')
    : 'Your workspace is unavailable right now.';
  recovery.hidden = starting;
  details.hidden = starting || !diagnostic;
  details.open = false;
  reason.textContent = diagnostic || '';
  retry.disabled = starting;
}

window.leo?.onEvent(({ type, mode, message }) => {
  if (type === 'startup-state' && ['starting', 'offline', 'degraded'].includes(mode)) {
    showState(mode, message);
  }
});

retry.addEventListener('click', async () => {
  showState('starting');
  try {
    const health = await window.leo.invoke('leo:reload');
    if (!health.ok) showState(health.mode, health.reason);
  } catch {
    showState('offline');
  }
});
