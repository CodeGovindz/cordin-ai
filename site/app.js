// Page demos. Every control changes this page only; nothing here calls the Cordin API.
(() => {
  'use strict';
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const el = (tag, cls, txt) => { const n = document.createElement(tag); if (cls) n.className = cls; if (txt != null) n.textContent = txt; return n; };
  const press = (buttons, active) => buttons.forEach((b) => b.setAttribute('aria-pressed', String(b === active)));
  function codeParts(code, parts) {
    code.replaceChildren(...parts.map(([k, v]) => (k ? el(k, null, v) : document.createTextNode(v))));
  }
  function roving(buttons, show) {
    buttons.forEach((b, n) => {
      b.addEventListener('click', () => show(n));
      b.addEventListener('keydown', (e) => {
        const move = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[e.key];
        let next = move ? Math.min(buttons.length - 1, Math.max(0, n + move)) : null;
        if (e.key === 'Home') next = 0;
        if (e.key === 'End') next = buttons.length - 1;
        if (next === null) return;
        e.preventDefault(); show(next); buttons[next].focus();
      });
    });
  }

  /* 01 Execution pipeline with a decision inspector */
  const trace = document.querySelector('[data-trace]');
  if (trace) {
    const spans = [
      { title: 'Invoke the live version', facts: [['decided by', 'Cordin API'], ['request', 'POST /v1/agents/agt_7c1e…/invoke'], ['caller', 'API key ck_9e2f…, scoped to this agent']],
        note: 'API keys are stored as SHA-256 hashes, limited to the agents they list, and expire.' },
      { title: 'Reserve the budget first', facts: [['decided by', 'Cordin API'], ['meters', 'workspace and key'], ['method', 'reserve, then settle']],
        note: 'Every run is budget-checked before it starts. Unknown usage is charged at the full reservation.' },
      { title: 'Resolve the version', facts: [['decided by', 'routing pointer'], ['live', 'dep_41d9… · version 2 · slot_b'], ['previous', 'dep_0b77… · version 1 · slot_a']],
        note: 'The pointer names one built deployment, and a published version never changes.' },
      { title: 'Select the identity', facts: [['runtime token', 'machine token (API key run)'], ['shared tools', 'signed as role cordin-dev-agent-7c1e…'], ['personal tools', 'none in version 2']],
        note: 'A version with personal tools needs a member. An API key run of it is refused with 409 user_tools_need_a_member.' },
      { title: 'Offer only the version\u2019s tools', facts: [['decided by', 'version 2 allowedTools'], ['offered', 'getOrder, listOrders'], ['excluded', 'refundOrder']],
        note: 'Exclusion is not a denial event: the agent never sees refundOrder, so it cannot ask for it.' },
      { title: 'Check each call with Cedar', facts: [['decided by', 'tool gateway · Cedar'], ['policy', 'cordin_dev_7c1e…_v2'], ['default', 'deny when no permit matches']],
        note: 'One permit per published version, for that version\u2019s role, naming exactly its operations.' },
      { title: 'getOrder is allowed', facts: [['decided by', 'tool gateway · Cedar'], ['principal', 'assumed-role/cordin-dev-agent-7c1e…'], ['action', 'r3f9a1c2d4e___getOrder']],
        note: 'Offered by allowedTools and named by the version\u2019s permit. The gateway then calls the Orders API with the team key; the agent never sees the key.' },
      { title: 'refundOrder is excluded', facts: [['decided by', 'version 2 allowedTools'], ['offered', 'no'], ['reaches Cedar', 'no: the agent never sees it']],
        note: 'This is the normal path for an operation outside the version. Nothing is called, so nothing is denied.' },
      { title: 'Direct call to refundOrder', facts: [['decided by', 'tool gateway · Cedar'], ['principal', 'assumed-role/cordin-dev-agent-7c1e…'], ['action', 'r3f9a1c2d4e___refundOrder']],
        note: 'Version 2 never offered refundOrder. A call that skips allowedTools still meets Cedar, and with no matching permit the gateway denies it.' },
    ];
    const buttons = [...trace.querySelectorAll('[data-span]')];
    const q = (k) => trace.querySelector(`[data-i="${k}"]`);
    const inspector = trace.querySelector('[data-inspector]');
    const home = trace.querySelector('.pipe-out');
    const phone = matchMedia('(max-width: 760px)');
    let current = 8;
    // On phones the inspector opens under the selected stage; on wider screens it stays docked.
    function place() {
      if (phone.matches) buttons[current].closest('li').append(inspector);
      else if (inspector.parentElement !== home) home.append(inspector);
    }
    phone.addEventListener('change', place);
    function show(i) {
      current = i;
      const s = spans[i];
      q('title').textContent = s.title;
      q('facts').replaceChildren(...s.facts.map(([k, v]) => { const d = el('div'); d.append(el('dt', null, k), el('dd', null, v)); return d; }));
      q('note').textContent = s.note;
      buttons.forEach((b, n) => { if (n === i) b.setAttribute('aria-current', 'true'); else b.removeAttribute('aria-current'); b.tabIndex = n === i ? 0 : -1; });
      place();
    }
    roving(buttons, show);
    show(8);
  }

  /* 03 Authorization: two gates per cell */
  const matrix = document.querySelector('[data-matrix]');
  if (matrix) {
    const grid = matrix.querySelector('.grid');
    const cells = [...matrix.querySelectorAll('[data-cell]')];
    const verBtns = [...matrix.querySelectorAll('[data-ver]')];
    const dCell = matrix.querySelector('[data-d="cell"]');
    const dPath = matrix.querySelector('[data-d="path"]');
    const dNote = matrix.querySelector('[data-d="note"]');
    const personal = new Set(['getAuthenticatedUser', 'listRepositoryIssues']);
    const offered = { 1: new Set(['getOrder']), 2: new Set(['getOrder', 'listOrders']), 3: new Set(['getOrder', 'listOrders', 'getAuthenticatedUser', 'listRepositoryIssues']) };
    const gate = (name, out, cls, why) => { const li = el('li', cls); li.append(el('span', 'g-name', name), el('span', 'g-out', out), el('span', 'g-why', why)); return li; };
    function decide(op, v) {
      const on = offered[v].has(op);
      if (personal.has(op)) return on
        ? { path: [gate('allowedTools', 'Offered', 'is-ok', `Version ${v} selects ${op} on the per-user gateway.`), gate('Cedar · per-user gateway', 'Permit', 'is-ok', 'Accepts only tokens exchanged for the member running the agent.')],
            note: 'Runs read-only as that member, after the member consents. API key runs of this version are refused.' }
        : { path: [gate('allowedTools', 'Not offered', '', `Version ${v} has no personal tools.`), gate('Per-user gateway', 'No route', '', 'The version gets no user gateway entry, so it has no exchanged token to call with.')],
            note: 'Here the version boundary is allowedTools. The per-user gateway\u2019s Cedar policy checks the token, not the version.' };
      return on
        ? { path: [gate('allowedTools', 'Offered', 'is-ok', `Version ${v} lists ${op}.`), gate('Cedar · tool gateway', 'Permit', 'is-ok', `cordin_dev_7c1e…_v${v} names this action for the agent\u2019s role.`)],
            note: 'Both gates agree, so the call goes through with the team key.' }
        : { path: [gate('allowedTools', 'Not offered', '', `The agent never sees ${op}.`), gate('Cedar · direct call', 'Deny', 'is-no', 'No permit for this role names the action.')],
            note: `Both gates keep ${op} out of version ${v}.` };
    }
    for (const c of cells) {
      const [op, v] = c.dataset.cell.split('|');
      const on = offered[v].has(op);
      c.textContent = on ? 'allow' : 'not offered';
      c.classList.toggle('is-allow', on);
      c.setAttribute('aria-label', `version ${v}, ${op}: ${on ? 'allow' : 'not offered'}`);
    }
    // On phones the two gates open in a row under the tapped operation; on wider screens they stay docked.
    const gates = matrix.querySelector('[data-decision]');
    const phone = matchMedia('(max-width: 760px)');
    const slot = el('tr', 'g-row'); const slotCell = el('td'); slotCell.colSpan = 4; slot.append(slotCell);
    let picked = null;
    function place() {
      if (phone.matches && picked) { picked.closest('tr').after(slot); slotCell.append(gates); }
      else if (gates.parentElement !== matrix) { matrix.append(gates); slot.remove(); }
    }
    phone.addEventListener('change', place);
    function pick(cell) {
      picked = cell;
      const [op, v] = cell.dataset.cell.split('|');
      const d = decide(op, Number(v));
      dCell.textContent = `v${v} · ${op}`;
      dPath.replaceChildren(...d.path);
      dPath.querySelectorAll('.g-out').forEach((o) => { if (o.textContent === 'Deny') o.classList.add('no'); if (o.textContent === 'Offered' || o.textContent === 'Permit') o.classList.add('ok'); });
      dNote.textContent = d.note;
      cells.forEach((c) => c.setAttribute('aria-pressed', String(c === cell)));
      place();
    }
    cells.forEach((c) => c.addEventListener('click', () => pick(c)));
    verBtns.forEach((b) => b.addEventListener('click', () => {
      press(verBtns, b);
      grid.dataset.show = b.dataset.ver;
      const cur = cells.find((c) => c.getAttribute('aria-pressed') === 'true');
      const op = cur ? cur.dataset.cell.split('|')[0] : 'refundOrder';
      const next = cells.find((c) => c.dataset.cell === `${op}|${b.dataset.ver}`);
      if (next) pick(next);
    }));
    pick(cells.find((c) => c.dataset.cell === 'refundOrder|2'));
  }

  /* 04 Version anatomy: plates drop onto the stack as the held stage scrolls */
  const anatomy = document.querySelector('[data-anatomy]');
  if (anatomy) {
    const iso = anatomy.querySelector('.iso');
    const plates = [...anatomy.querySelectorAll('.plate')];
    const parts = [...anatomy.querySelectorAll('[data-part]')];
    const wide = matchMedia('(min-width: 1025px) and (min-height: 700px)');
    let frame = 0;
    function set(p) {
      iso.style.setProperty('--p', p.toFixed(3));
      const current = p >= 1 ? -1 : Math.min(5, Math.floor(p * 6));
      parts.forEach((li, i) => li.classList.toggle('on', p >= 1 || i <= current));
      plates.forEach((pl) => pl.classList.toggle('on', Number(pl.style.getPropertyValue('--i')) === current));
      anatomy.toggleAttribute('data-sealed', p >= 1);
    }
    function update() {
      frame = 0;
      const held = wide.matches && !reduced.matches;
      anatomy.toggleAttribute('data-held', held);
      if (!held) { set(1); return; }
      const r = anatomy.getBoundingClientRect();
      const travel = r.height - innerHeight;
      const lead = innerHeight * 0.55;
      set(travel > 0 ? Math.min(1, Math.max(0, (lead - r.top) / (lead + travel * 0.7))) : 1);
    }
    const request = () => { if (!frame) frame = requestAnimationFrame(update); };
    addEventListener('scroll', request, { passive: true });
    addEventListener('resize', request);
    wide.addEventListener('change', request);
    reduced.addEventListener('change', request);
    update();
  }

  /* 05 Identity paths and consent ownership */
  const identity = document.querySelector('[data-identity]');
  if (identity) {
    const laneBtns = [...identity.querySelectorAll('[data-lane-btn]')];
    laneBtns.forEach((b) => b.addEventListener('click', () => { identity.dataset.lane = b.dataset.laneBtn; press(laneBtns, b); }));
    const out = identity.querySelector('[data-consent-out]');
    const openBtns = [...identity.querySelectorAll('[data-opener-btn]')];
    function opener(who) {
      out.replaceChildren(who === 'a'
        ? el('b', 'ok', 'Connected') : el('b', 'no', 'Refused'),
        who === 'a' ? 'GitHub is linked to member A only.' : 'The link belongs to member A. Nothing is stored for member B.');
    }
    openBtns.forEach((b) => b.addEventListener('click', () => { press(openBtns, b); opener(b.dataset.openerBtn); }));
    opener('a');
  }

  /* 06 Release timeline */
  const tl = document.querySelector('[data-timeline]');
  if (tl) {
    const AG = '/v1/agents/agt_7c1e04…';
    const heads = [...tl.querySelectorAll('.tl-head [data-t]')];
    const cellsAt = (t) => [...tl.querySelectorAll(`.tl-row:not(.tl-head) [data-t="${t}"]`)];
    const approval = tl.querySelector('[data-tl-approval]');
    const next = tl.querySelector('[data-tl-next]');
    const stepText = tl.querySelector('[data-tl="step"]');
    const code = tl.querySelector('[data-tl="code"] code');
    const steps = [
      { text: 'Version 1 is live on slot_a.', code: [['s', '# live → dep_0b77e3… (version 1)']] },
      { text: 'Version 2 is built from the frozen version on a test endpoint. Version 1 keeps serving.', code: [['b', 'POST'], ['', ` ${AG}/deployments\n{ "version": 2 }\n\n`], ['i', '202 Accepted'], ['', '\n{ "state": "building", … }']] },
      { text: 'Built and testable, not invokable. An owner other than the publisher must approve.', code: [['b', 'POST'], ['', ` ${AG}/deployments/dep_41d9a6…/approve\n\n`], ['i', '200 OK'], ['', '\n{ "state": "promoting", "self_approved": false, … }']] },
      { text: 'Version 2 is built onto slot_b, the slot that isn\u2019t live.', code: [['s', '# state: promoting\n# version 1 still answers every invoke']] },
      { text: 'The pointer moves to slot_b. Version 1 stays built as previous.', code: [['s', '# live → dep_41d9a6… · previous → dep_0b77e3…']] },
      { text: 'Rolled back: live and previous swap. Nothing is rebuilt and no new approval is needed.', code: [['b', 'POST'], ['', ` ${AG}/rollback\n\n`], ['i', '200 OK'], ['', '\n{ "live": "dep_0b77e3…", "previous": "dep_41d9a6…" }']] },
    ];
    let at = 0;
    const order = () => (approval.checked ? [0, 1, 2, 3, 4, 5] : [0, 1, 3, 4, 5]);
    function show(t) {
      at = t;
      const s = steps[t];
      stepText.textContent = !approval.checked && t === 3 ? 'Approval is off, so the publisher is recorded as the approver. Version 2 is built onto slot_b.' : s.text;
      codeParts(code, !approval.checked && t === 3 ? [['s', '# No approve call: require_approval is off\n# state: promoting']] : s.code);
      heads.forEach((h, n) => {
        h.classList.toggle('now', n === t); h.classList.toggle('past', n < t);
        if (n === t) h.setAttribute('aria-current', 'step'); else h.removeAttribute('aria-current');
      });
      for (let n = 0; n < 6; n++) cellsAt(n).forEach((c) => { c.classList.toggle('future', n > t); c.classList.toggle('now', n === t && !c.classList.contains('empty')); });
      stepText.dataset.state = `Step ${order().indexOf(t) + 1} of ${order().length} · ${heads[t].textContent}`;
      tl.toggleAttribute('data-noapproval', !approval.checked);
      tl.dataset.win = String(Math.max(0, Math.min(3, t - 1)));
      const o = order();
      const last = o.indexOf(t) === o.length - 1;
      next.textContent = last ? 'Start over' : t === 4 ? 'Roll back' : 'Next step';
    }
    next.addEventListener('click', () => { const o = order(); const k = o.indexOf(at); show(o[(k + 1) % o.length]); });
    heads.forEach((h, n) => h.addEventListener('click', () => { if (n === 2 && !approval.checked) return; show(n); }));
    approval.addEventListener('change', () => show(at === 2 && !approval.checked ? 3 : at));
    show(0);
  }

  /* 08 API tabs */
  const tablist = document.querySelector('[role=tablist]');
  if (tablist) {
    const tabs = [...tablist.querySelectorAll('[role=tab]')];
    function select(tab, focus) {
      tabs.forEach((t) => { const on = t === tab; t.setAttribute('aria-selected', String(on)); t.tabIndex = on ? 0 : -1; document.getElementById(t.getAttribute('aria-controls')).hidden = !on; });
      if (focus) tab.focus();
    }
    tabs.forEach((t, n) => {
      t.addEventListener('click', () => select(t, false));
      t.addEventListener('keydown', (e) => {
        const map = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 };
        let k = e.key in map ? (n + map[e.key] + tabs.length) % tabs.length : null;
        if (e.key === 'Home') k = 0;
        if (e.key === 'End') k = tabs.length - 1;
        if (k === null) return;
        e.preventDefault(); select(tabs[k], true);
      });
    });
  }
})();
