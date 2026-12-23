(() => {
  const root = document.getElementById('budget-center');
  if (!root) return;
  const byId = id => document.getElementById(id);
  const make = (tag, value, className) => {
    const element = document.createElement(tag);
    if (value !== undefined) element.textContent = value;
    if (className) element.className = className;
    return element;
  };
  const time = date => {
    const parsed = new Date(date);
    return Number.isNaN(parsed.getTime()) ? date : new Intl.DateTimeFormat('pt-BR', {
      dateStyle: 'short', timeStyle: 'short', timeZone: 'America/Sao_Paulo',
    }).format(parsed);
  };
  root.querySelectorAll('time').forEach(node => { node.textContent = time(node.dateTime); });
  const reply = async response => {
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(typeof body.detail === 'string' ? body.detail : 'Não foi possível atualizar a execução.');
    }
    return response.json();
  };
  const importForm = byId('budget-import');
  if (importForm) {
    const file = byId('op380-file');
    const year = byId('op380-year');
    const message = byId('budget-file-status');
    const drop = file.closest('.budget-drop');
    const choices = [...importForm.querySelectorAll('[name=units]')];
    const submit = importForm.querySelector('[type=submit]');
    const ignored = byId('budget-ignored');
    let controller;
    const inspect = async () => {
      controller?.abort();
      choices.forEach(choice => { choice.checked = false; choice.disabled = true; });
      submit.disabled = true;
      ignored.hidden = true;
      if (!file.files.length || !year.validity.valid) {
        message.textContent = 'Selecione o arquivo e informe o exercício.';
        return;
      }
      const request = new AbortController();
      controller = request;
      const body = new FormData(importForm);
      body.set('action', 'inspect');
      message.textContent = 'Conferindo as abas da planilha…';
      try {
        const data = await reply(await fetch(importForm.action, {method:'POST', body, signal:request.signal}));
        if (request.signal.aborted) return;
        choices.forEach(choice => { choice.disabled = !data.units.includes(choice.value); });
        message.textContent = [file.files[0].name, data.year, data.domain + ': ' + data.units.join(', ')].join(' · ');
        ignored.replaceChildren(...data.ignored.map(text => make('li', text)));
        ignored.hidden = !data.ignored.length;
        submit.disabled = !data.units.length;
      } catch (error) {
        if (!request.signal.aborted) message.textContent = error.message;
      }
    };
    file.addEventListener('change', inspect);
    year.addEventListener('change', inspect);
    drop.addEventListener('dragover', event => { event.preventDefault(); drop.classList.add('is-dragging'); });
    drop.addEventListener('dragleave', () => drop.classList.remove('is-dragging'));
    drop.addEventListener('drop', event => {
      event.preventDefault();
      drop.classList.remove('is-dragging');
      const dropped = event.dataTransfer.files;
      if (dropped.length !== 1) {
        message.textContent = 'Selecione um único arquivo XLSX.';
        return;
      }
      file.files = dropped;
      inspect();
    });
    root.querySelectorAll('[data-select]').forEach(button => button.addEventListener('click', () => {
      choices.forEach(choice => { if (!choice.disabled) choice.checked = button.dataset.select === 'all'; });
    }));
    importForm.addEventListener('submit', event => {
      if (!choices.some(choice => choice.checked && !choice.disabled)) {
        event.preventDefault();
        message.textContent = 'Selecione pelo menos uma unidade.';
        const first = choices.find(choice => !choice.disabled);
        if (first) first.focus();
        return;
      }
      submit.disabled = true;
      message.textContent = 'Importando a planilha e enfileirando as consultas…';
    });
    inspect();
    return;
  }
  const raw = byId('budget-data');
  if (!raw) return;
  const data = JSON.parse(raw.textContent);
  const unitList = byId('budget-units');
  const table = byId('budget-table');
  const error = byId('budget-error');
  const retry = byId('budget-retry');
  const pageSize = 25;
  const eligible = new Set(['IMPORTADA', 'ERRO_CONSULTA', 'DIVERGENCIAS', 'SIMULACAO_EXPIRADA', 'AGUARDANDO_AGENTE']);
  const labels = {
    IMPORTADA: 'Importada', IMPEDIDA: 'Impedida', AGUARDANDO_AGENTE: 'Aguardando agente', EM_CONSULTA: 'Em consulta',
    ERRO_CONSULTA: 'Falha na consulta', SIMULADA: 'Simulada', DIVERGENCIAS: 'Com divergências', AUTORIZADA: 'Prévia confirmada',
    SIMULACAO_EXPIRADA: 'Prévia expirada', AGUARDANDO_GRAVACAO: 'Gravação autorizada',
    EM_GRAVACAO: 'Gravando', CONFIRMADA: 'Gravação conferida', NAO_CONFIRMADA: 'Gravação não confirmada',
    DIVERGENTE: 'Conferência divergente', CONFERIR: 'Conferência necessária',
  };
  const identify = unit => data.company + '/' + unit.unit + ' · Exercício ' + data.year;
  const registered = unit => (unit.notice ? 'Orçamento sem número (primeira gravação)' : 'Orçamento ' + unit.budget) +
    ' · Filial ' + unit.branch;
  let selected = '';
  let view = 'changes';
  let page = 0;
  let order = null;
  let timer;
  let polling = false;
  let bulkBusy = false;
  let revision;
  const integer = new Intl.NumberFormat('pt-BR');
  const cents = value => value === null || value === undefined ? null : BigInt(value.replace('.', ''));
  const display = n => n === null ? '—' : (n < 0n ? '−' : '') + integer.format((n < 0n ? -n : n) / 100n) +
    ',' + ((n < 0n ? -n : n) % 100n).toString().padStart(2, '0');
  const normalize = value => value.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  const scope = () => selected ? data.units.filter(unit => unit.unit === selected) : data.units;
  const label = state => labels[state] || state.replaceAll('_', ' ');
  const summed = values => values.reduce((acc, value) => acc + (value ?? 0n), 0n);
  function listUnits() {
    const buttons = [{unit: '', state: ''}, ...data.units];
    if (unitList.childElementCount !== buttons.length) {
      unitList.replaceChildren(...buttons.map(unit => {
        const button = make('button', undefined, 'budget-unit');
        button.type = 'button';
        button.dataset.unit = unit.unit;
        button.append(make('span', unit.unit || 'Consolidado'), make('small', ''));
        button.addEventListener('click', () => { selected = unit.unit; page = 0; render(); });
        return button;
      }));
    }
    buttons.forEach((unit, index) => {
      const button = unitList.children[index];
      button.setAttribute('aria-pressed', String(unit.unit === selected));
      button.lastChild.textContent = unit.unit ? label(unit.phase || unit.state) : data.units.length + ' unidades';
    });
  }
  function indicators(units) {
    const covered = units.filter(unit => unit.rows.length);
    const rows = covered.flatMap(unit => unit.rows);
    const modes = ['before', 'addition', 'after'];
    const totals = Object.fromEntries(modes.map(mode => [mode, data.months.map((_, index) =>
      summed(rows.map(row => cents(row[mode][index]))))]));
    byId('budget-indicators-title').textContent = selected
      ? 'Orçamento · ' + identify(units[0]) : 'Orçamento consolidado · ' + data.company + ' · Exercício ' + data.year;
    byId('budget-coverage').textContent = selected && units[0].budget
      ? registered(units[0])
      : covered.length + ' de ' + units.length + ' unidades com grade consultada';
    if (units.some(unit => unit.errors.length)) {
      byId('budget-coverage').textContent += ' · Há divergências fora ou dentro da grade';
    }
    modes.forEach(mode => { byId('budget-' + mode).textContent = rows.length ? 'R$ ' + display(summed(totals[mode])) : '—'; });
    const max = totals.after.reduce((current, value) => {
      const magnitude = value < 0n ? -value : value;
      return magnitude > current ? magnitude : current;
    }, 0n);
    const chart = byId('budget-chart');
    const hasNegative = totals.after.some(value => value < 0n);
    chart.classList.toggle('has-negative', hasNegative);
    chart.replaceChildren();
    if (!rows.length) {
      chart.append(make('p', 'A distribuição aparece após a consulta da grade.'));
      return;
    }
    data.months.forEach((month, index) => {
      const final = totals.after[index];
      const value = final < 0n ? -final : final;
      const figure = make('figure');
      const bar = make('div');
      const fill = make('span');
      fill.style.height = max ? (value * (hasNegative ? 50n : 100n) / max) + '%' : '0%';
      fill.classList.toggle('is-negative', final < 0n);
      figure.title = month + ' · atual R$ ' + display(totals.before[index]) + ' · acréscimo R$ ' +
        display(totals.addition[index]) + ' · final R$ ' + display(final);
      const caption = make('figcaption', month);
      caption.setAttribute('aria-label', figure.title);
      bar.append(fill);
      figure.append(bar, caption);
      chart.append(figure);
    });
  }
  function approval(units) {
    const host = byId('budget-approval-grid');
    const allButton = byId('budget-confirm-all');
    const fragment = document.createDocumentFragment();
    const pending = units.filter(unit => unit.state === 'SIMULADA' && unit.changes.length && unit.preview);
    allButton.hidden = !data.canAuthorize || pending.length === 0;
    allButton.disabled = bulkBusy;
    for (const unit of units) {
      const card = make('article', undefined, 'budget-confirm-card');
      const heading = make('div', undefined, 'budget-confirm-card-head');
      heading.append(make('strong', identify(unit)), make('span', label(unit.phase || unit.state), 'budget-confirm-status'));
      card.append(heading, make('p', integer.format(unit.changes.length) +
        (unit.changes.length === 1 ? ' acréscimo' : ' acréscimos') + (unit.budget ? ' · ' + registered(unit) : ''), 'budget-confirm-count'));
      if (unit.notice) card.append(make('p', unit.notice, 'budget-confirm-count'));
      // Sem isto, um evento ausente na grade só apareceria na aba Divergências.
      if (unit.state === 'DIVERGENCIAS') card.append(make('p', 'Bloqueada: ' + unit.errors.join(' '), 'budget-confirm-count'));
      if (data.canAuthorize && unit.state === 'SIMULADA' && unit.changes.length && unit.preview) {
        const form = make('form');
        form.method = 'post';
        form.action = data.url + '/autorizar';
        for (const [name, value] of Object.entries({csrf:data.csrf, unit:unit.unit, preview:unit.preview})) {
          const input = make('input');
          input.type = 'hidden'; input.name = name; input.value = value;
          form.append(input);
        }
        const button = make('button', 'Confirmar ' + unit.unit);
        button.type = 'submit';
        button.disabled = bulkBusy;
        form.append(button);
        card.append(form);
      }
      if (data.canWrite && (unit.state === 'AUTORIZADA' || unit.write_retry) && unit.changes.length && unit.preview) {
        const form = make('form');
        form.method = 'post';
        form.action = data.url + '/gravar';
        for (const [name, value] of Object.entries({csrf:data.csrf, unit:unit.unit, preview:unit.preview})) {
          const input = make('input');
          input.type = 'hidden'; input.name = name; input.value = value;
          form.append(input);
        }
        const instruction = make('label', 'Gravação em ' + identify(unit) + '. Para gravar no SSW, digite GRAVAR ' + unit.unit);
        const confirmation = make('input');
        confirmation.name = 'confirmacao'; confirmation.required = true;
        confirmation.autocomplete = 'off'; confirmation.pattern = 'GRAVAR ' + unit.unit;
        instruction.append(confirmation);
        const button = make('button', 'Autorizar gravação · ' + unit.unit);
        button.type = 'submit';
        form.append(instruction, button);
        card.append(form);
      }
      fragment.append(card);
    }
    host.replaceChildren(fragment);
  }
  function detail(units) {
    const matrix = view === 'matrix';
    const changes = view === 'changes';
    const issues = view === 'issues';
    const mode = byId('budget-mode').value;
    const kind = byId('budget-kind').value;
    const existing = byId('budget-existing').value;
    const search = normalize(byId('budget-search').value.trim());
    byId('budget-tools').hidden = view === 'history';
    byId('budget-mode-label').hidden = !matrix;
    byId('budget-kind-label').hidden = !issues;
    byId('budget-existing').parentElement.hidden = !changes && !matrix;
    let columns;
    let rows;
    if (matrix) {
      columns = ['Unidade', 'Evento', ...data.months, 'Total anual'];
      rows = units.flatMap(unit => unit.rows.filter(row => {
        const hasValue = row.before.some(v => v !== null && cents(v) !== 0n);
        return existing === 'all' || (existing === 'yes') === hasValue;
      }).map(row => {
        const values = row[mode].map(cents);
        return [unit.unit, row.event + ' · ' + row.description, ...values, summed(values)];
      }));
    } else if (changes) {
      columns = ['Unidade', 'Evento', 'Mês', 'Atual', 'Acréscimo', 'Final previsto'];
      rows = units.flatMap(unit => {
        const withBudget = new Set(unit.rows.filter(row =>
          row.before.some(v => v !== null && cents(v) !== 0n)).map(row => row.event));
        return unit.changes.filter(row => existing === 'all' || (existing === 'yes') === withBudget.has(row.event))
          .map(row => [unit.unit, row.event + ' · ' + row.description, row.month, cents(row.before),
            cents(row.addition), cents(row.expected)]);
      });
    } else if (issues) {
      columns = ['Unidade', 'Ocorrência', 'Detalhe'];
      rows = units.flatMap(unit => [
        ...((kind === 'all' || kind === 'error') ? unit.errors.map(text => [unit.unit, 'Impedimento', text]) : []),
        ...((kind === 'all' || kind === 'warning') ? unit.warnings.map(text => [unit.unit, 'Aviso', text]) : []),
        ...((kind === 'all' || kind === 'exclusive') ? unit.exclusive.map(row => [unit.unit, 'Só no ' + row.source,
          row.event + ' · ' + row.description + ' · ' + data.months.map((m, i) => {
            const value = row.months[i];
            return m + ' ' + (!value ? '—' : row.source === 'SSW' ? value : display(cents(value)));
          }).join(' · ')]) : []),
      ]);
    } else {
      columns = ['Unidade', 'Estado', 'Data e hora de Brasília'];
      rows = data.audit.filter(entry => !selected || entry.unit === selected)
        .map(entry => [entry.unit, label(entry.status), time(entry.occurred)]);
    }
    if (search && view !== 'history') rows = rows.filter(row => row.slice(0, issues ? 3 : 2).some(v => normalize(v).includes(search)));
    if (order) {
      rows.sort((left, right) => {
        const a = left[order.column];
        const b = right[order.column];
        if (a === b) return 0;
        if (a === null || b === null) return a === null ? 1 : -1;
        const compared = typeof a === 'bigint' ? (a > b ? 1 : -1)
          : changes && order.column === 2 ? data.months.indexOf(a) - data.months.indexOf(b)
          : a.localeCompare(b, 'pt-BR', {numeric:true});
        return compared * order.direction;
      });
    }
    const head = make('thead');
    const header = make('tr');
    columns.forEach((column, index) => {
      const cell = make('th');
      cell.scope = 'col';
      if ((matrix && index >= 2) || (changes && index >= 3)) cell.classList.add('budget-number');
      const button = make('button', column + (order?.column === index ? (order.direction > 0 ? ' ↑' : ' ↓') : ''));
      if (order?.column === index) cell.setAttribute('aria-sort', order.direction > 0 ? 'ascending' : 'descending');
      button.type = 'button';
      button.addEventListener('click', () => {
        order = {column:index, direction:order?.column === index ? -order.direction : 1};
        page = 0; detail(units);
        table.querySelectorAll('thead button')[index].focus({preventScroll:true});
      });
      cell.append(button); header.append(cell);
    });
    head.append(header);
    const body = make('tbody');
    const pages = Math.max(1, Math.ceil(rows.length / pageSize));
    page = Math.min(page, pages - 1);
    const makeRow = row => {
      const tr = make('tr');
      row.forEach(value => {
        const numeric = typeof value === 'bigint' || value === null;
        tr.append(make('td', numeric ? display(value) : value, numeric ? 'budget-number' : undefined));
      });
      return tr;
    };
    rows.slice(page * pageSize, (page + 1) * pageSize).forEach(row => body.append(makeRow(row)));
    if (!rows.length) {
      const row = makeRow(['Nenhum registro para esta visualização.']);
      row.firstChild.colSpan = columns.length;
      body.append(row);
    }
    table.replaceChildren(head, body);
    if (matrix && rows.length) {
      const foot = make('tfoot');
      foot.append(makeRow(['', 'Total dos eventos filtrados', ...columns.slice(2).map((_, i) => summed(rows.map(row => row[i + 2])))]));
      table.append(foot);
    }
    byId('budget-page').textContent = 'Página ' + (page + 1) + ' de ' + pages + ' · ' + rows.length + ' registros';
    byId('budget-prev').disabled = page === 0;
    byId('budget-next').disabled = page + 1 >= pages;
  }
  function render() {
    const active = data.units.filter(unit => unit.running).length;
    byId('budget-progress').textContent = active ? active + ' de ' + data.units.length + ' unidades em processamento.' :
      data.units.filter(unit => unit.rows.length).length + ' de ' + data.units.length + ' unidades com consulta concluída.';
    retry.hidden = !data.units.some(unit =>
      (eligible.has(unit.state) || (unit.state === 'SIMULADA' && unit.notice)) && !unit.running);
    retry.querySelector('button').disabled = Boolean(active);
    listUnits(); indicators(scope()); detail(scope()); approval(data.units); showFailures();
  }
  function showError(message) { error.hidden = !message; error.textContent = message; }
  let reported = '';
  function showFailures() {
    const reasons = new Map();
    data.units.filter(unit => unit.state === 'ERRO_CONSULTA').forEach(unit => {
      const reason = unit.errors.join(' ') || 'Consulta não concluída.';
      reasons.set(reason, [...(reasons.get(reason) || []), unit.unit]);
    });
    const message = [...reasons].map(([reason, units]) => units.join(', ') + ' · ' + reason).join(' ');
    // Sem falha de consulta, só remove o aviso que esta função exibiu.
    if (message || reported) showError(message);
    reported = message;
  }
  async function poll(force = false) {
    if (polling) return;
    polling = true;
    try {
      const states = await reply(await fetch(data.url + '/status', {cache:'no-store'}));
      const current = JSON.stringify(states);
      if (force || current !== revision) {
        if (force || revision !== undefined || states.some((s, i) => data.units[i]?.state !== s.state)) {
          Object.assign(data, await reply(await fetch(data.url + '/status?details=true', {cache:'no-store'})));
        }
        for (const unit of data.units) unit.phase = states.find(item => item.unit === unit.unit)?.phase;
        revision = current; render();
      }
      if (data.units.some(unit => unit.running)) timer = setTimeout(poll, 1500);
    } catch (err) {
      showError(err.message);
      if (data.units.some(unit => unit.running)) timer = setTimeout(poll, 4000);
    } finally {
      polling = false;
    }
  }
  retry.addEventListener('submit', async event => {
    event.preventDefault();
    retry.querySelector('button').disabled = true;
    try {
      clearTimeout(timer);
      const outcome = await reply(await fetch(retry.action, {method:'POST', body:new FormData(retry),
        headers:{Accept:'application/json'}}));
      showError(Object.entries(outcome.errors).map(([unit, issue]) => unit + ' · ' + issue).join(' '));
      await poll(true);
    } catch (err) {
      showError(err.message);
    } finally {
      retry.querySelector('button').disabled = data.units.some(unit => unit.running);
    }
  });
  byId('budget-confirm-all').addEventListener('click', async () => {
    if (bulkBusy || !data.canAuthorize) return;
    const pending = data.units.filter(unit => unit.state === 'SIMULADA' && unit.changes.length && unit.preview)
      .map(unit => ({unit:unit.unit, preview:unit.preview}));
    if (!pending.length) return;
    bulkBusy = true;
    approval(data.units);
    const status = byId('budget-approval-status');
    let completed = 0;
    try {
      for (const item of pending) {
        status.textContent = `Confirmando ${item.unit} · ${completed + 1} de ${pending.length}`;
        const body = new FormData();
        body.set('csrf', data.csrf);
        body.set('unit', item.unit);
        body.set('preview', item.preview);
        await reply(await fetch(data.url + '/autorizar', {
          method:'POST', body, headers:{Accept:'application/json'},
        }));
        completed++;
      }
      status.textContent = `${completed} ${completed === 1 ? 'prévia confirmada' : 'prévias confirmadas'}.`;
      showError('');
    } catch (err) {
      showError(`${completed} de ${pending.length} prévias confirmadas. ${err.message}`);
      status.textContent = 'Confira as unidades restantes antes de tentar novamente.';
    } finally {
      bulkBusy = false;
      await poll(true);
    }
  });
  root.querySelectorAll('[data-view]').forEach(button => button.addEventListener('click', () => {
    view = button.dataset.view; page = 0; order = null;
    root.querySelectorAll('[data-view]').forEach(item => item.setAttribute('aria-pressed', String(item === button)));
    detail(scope());
  }));
  for (const id of ['budget-search', 'budget-existing', 'budget-kind', 'budget-mode']) {
    const control = byId(id);
    control.addEventListener(id === 'budget-search' ? 'input' : 'change', () => { page = 0; detail(scope()); });
  }
  byId('budget-prev').addEventListener('click', () => { page--; detail(scope()); });
  byId('budget-next').addEventListener('click', () => { page++; detail(scope()); });
  render();
  if (data.units.some(unit => unit.running)) poll();
})();
