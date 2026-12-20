// Shared by the desktop renderer and web dashboard. Only Apply changes the default.
window.openLeoModelPicker = function (catalog, current, apply) {
  if (document.querySelector('dialog.leo-picker')) return;
  const dialog = document.createElement('dialog');
  dialog.className = 'leo-picker';
  dialog.setAttribute('aria-labelledby', 'leo-picker-title');
  dialog.innerHTML = `
    <header><strong id="leo-picker-title">Choose model</strong>
      <button type="button" aria-label="Close">×</button></header>
    <input type="search" autofocus aria-label="Search models and providers" placeholder="Search models or providers…" autocomplete="off">
    <section aria-label="Available models"></section>
    <footer><span>Default for all chats and channels</span><button type="button" disabled>Set default</button></footer>`;
  const input = dialog.querySelector('input');
  const list = dialog.querySelector('section');
  const submit = dialog.querySelector('footer button');
  const footer = dialog.querySelector('footer span');
  const hint = footer.textContent;
  const applyLabel = submit.textContent;
  const models = catalog.filter(m => m.name && m.model && m.enabled !== false)
    .sort((a, b) => Number(b.name === current) - Number(a.name === current)
      || a.model.localeCompare(b.model, undefined, { numeric: true }));
  let selected = current;
  let saving = false;
  function select(name) {
    footer.textContent = hint;
    submit.textContent = applyLabel;
    selected = name;
    for (const row of list.querySelectorAll('button')) {
      row.setAttribute('aria-pressed', String(row.dataset.provider === selected));
    }
    submit.disabled = !selected || selected === current;
  }
  function render() {
    const terms = input.value.toLowerCase().trim().split(/\s+/);
    list.replaceChildren();
    for (const { name, model, provider } of models) {
      const detail = [provider, name !== model && name].filter(Boolean).join(' · ');
      const text = (model + ' ' + detail).toLowerCase();
      if (!terms.every(term => text.includes(term))) continue;
      const row = document.createElement('button');
      row.type = 'button';
      row.dataset.provider = name;
      row.innerHTML = '<span></span><small></small><b></b>';
      row.querySelector('span').textContent = model;
      row.querySelector('small').textContent = detail;
      row.querySelector('b').textContent = name === current ? 'Current' : '✓';
      row.addEventListener('click', () => {
        select(name);
        if (!submit.disabled) submit.focus();
      });
      list.append(row);
    }
    if (!list.childElementCount) list.textContent = models.length ? 'No matches. Try a shorter search.' : 'No enabled models. Configure one in Models.';
    select(current);
    list.scrollTop = 0;
  }
  input.addEventListener('input', render);
  dialog.addEventListener('keydown', event => {
    event.stopPropagation();
    if (event.isComposing || saving) return;
    if (event.target === input && event.key === 'Enter') {
      event.preventDefault();
      const first = list.querySelector('button');
      if (first) { first.click(); (submit.disabled ? first : submit).focus(); }
    }
    if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    const rows = [...list.querySelectorAll('button')];
    const index = rows.indexOf(document.activeElement);
    if (event.key === 'ArrowDown') (rows[index + 1] || input).focus();
    else (index < 0 ? rows.at(-1) : rows[index - 1] || input)?.focus();
  });
  submit.onclick = async () => {
    if (saving || !selected || selected === current) return;
    saving = true;
    submit.disabled = true;
    submit.textContent = 'Saving…';
    list.inert = true;
    input.disabled = true;
    try {
      await apply(selected);
      dialog.close();
    } catch (error) {
      footer.textContent = error.message || 'Could not switch models.';
      submit.textContent = 'Retry';
      submit.disabled = input.disabled = list.inert = false;
    } finally { saving = false; }
  };
  dialog.querySelector('header button').onclick = () => dialog.close();
  dialog.onclick = event => {
    if (event.target !== dialog) return;
    const bounds = dialog.getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right ||
        event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close();
  };
  dialog.onclose = () => dialog.remove();
  document.body.append(dialog);
  render();
  dialog.showModal();
};
