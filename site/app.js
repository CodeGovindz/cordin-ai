// Page demos. Every control here changes the illustration in the browser only; nothing calls an API.
(() => {
  'use strict';

  const AGENT = '/v1/agents/agt_7c1e04…';

  // Build code from [kind, text] parts: 'b' request line, 'i' status, 'c' comment, '' plain.
  function render(code, parts) {
    code.replaceChildren(...parts.map(([kind, text]) => {
      if (!kind) return document.createTextNode(text);
      const el = document.createElement(kind === 'c' ? 'span' : kind);
      if (kind === 'c') el.className = 'c';
      el.textContent = text;
      return el;
    }));
  }

  /* D. Lifecycle */
  const life = document.querySelector('[data-life]');
  if (life) {
    const buttons = [...life.querySelectorAll('[data-step]')];
    const code = life.querySelector('[data-life-code] code');
    const note = life.querySelector('[data-life-note]');
    const approval = life.querySelector('[data-approval]');
    const approveNote = life.querySelector('[data-approve-note]');
    const cells = Object.fromEntries([...life.querySelectorAll('[data-s]')].map((el) => [el.dataset.s, el]));
    let at = 0;

    const before = { draft: 'revision 4', v2: 'not created', live: 'v1 · slot_a', previous: 'none' };
    const promoted = { draft: 'revision 4', v2: 'live · slot_b', live: 'v2 · slot_b', previous: 'v1 · slot_a' };

    function step(i, on) {
      switch (i) {
        case 0: return {
          parts: [['b', 'PUT'], ['', ` ${AGENT}\nIf-Match: "3"\n{ "name": "Support triage", "tools": [ … ], … }\n\n`],
            ['i', '200 OK'], ['', '\nETag: "4"']],
          note: 'Every edit needs the latest ETag, so two builders never overwrite each other. The draft is now at revision 4.',
          states: { ...before, draft: 'revision 4' }, changed: ['draft'],
        };
        case 1: return {
          parts: [['b', 'POST'], ['', ` ${AGENT}/test-chat\n{ "message": "Order 4417 arrived broken." }\n\n`],
            ['i', '200 OK'], ['', '  text/event-stream\nevent: run_started\nevent: text_delta\nevent: usage\nevent: done']],
          note: on
            ? 'The draft streams its answer. Draft runs have no tools; with approval on, the built version can be tested with its tools before anyone approves it.'
            : 'The draft streams its answer. Draft runs have no tools.',
          states: before, changed: [],
        };
        case 2: return {
          parts: [['c', '# Freeze revision 4 into version 2, then deploy it\n'],
            ['b', 'POST'], ['', ` ${AGENT}/versions\nIf-Match: "4"\n`], ['i', '201 Created'], ['', '  { "number": 2, … }\n\n'],
            ['b', 'POST'], ['', ` ${AGENT}/deployments\n{ "version": 2 }\n`], ['i', '202 Accepted'], ['', '  { "state": "building", … }']],
          note: on
            ? 'Version 2 is frozen and built. It then waits in awaiting_approval and cannot be invoked yet.'
            : 'Version 2 is frozen and built. Approval is off, so the publisher is recorded as the approver and it is promoted once built.',
          states: on ? { ...before, v2: 'awaiting_approval' } : promoted,
          changed: on ? ['v2'] : ['v2', 'live', 'previous'],
        };
        case 3: return on ? {
          parts: [['b', 'POST'], ['', ` ${AGENT}/deployments/dep_41d9a6…/approve\n\n`],
            ['i', '200 OK'], ['', '\n{ "version": 2, "state": "promoting", "self_approved": false, … }']],
          note: 'An owner other than the publisher approves. Version 2 is built onto the free slot and goes live. The audit log records who did each step.',
          states: promoted, changed: ['v2', 'live', 'previous'],
        } : {
          parts: [['c', '# No request: this workspace does not require approval.\n# The publisher was recorded as the approver.']],
          note: 'Skipped. Approval is a workspace setting, off by default, and needs at least two owners to turn on.',
          states: promoted, changed: [],
        };
        case 4: return {
          parts: [['b', 'POST'], ['', ` ${AGENT}/invoke\nAuthorization: Bearer ck_…\n{ "message": "Order 4417 arrived broken." }\n\n`],
            ['i', '200 OK'], ['', '\n{ "version": 2, "status": "succeeded", … }']],
          note: 'Invoke runs the live deployment, for any member or an API key. Keys are stored as SHA-256 hashes, limited to listed agents and expire after 90 days by default.',
          states: promoted, changed: [],
        };
        default: return {
          parts: [['b', 'POST'], ['', ` ${AGENT}/rollback\n\n`],
            ['i', '200 OK'], ['', '\n{ "live": "dep_0b77e3…", "previous": "dep_41d9a6…", "candidate": null }']],
          note: 'live and previous swap. Nothing is rebuilt and no new approval is needed, so a builder can roll back during an incident.',
          states: { draft: 'revision 4', v2: 'previous · slot_b', live: 'v1 · slot_a', previous: 'v2 · slot_b' },
          changed: ['v2', 'live', 'previous'],
        };
      }
    }

    function show(i) {
      at = i;
      const on = approval.checked;
      const s = step(i, on);
      render(code, s.parts);
      note.textContent = s.note;
      for (const [key, el] of Object.entries(cells)) {
        el.textContent = s.states[key];
        el.classList.toggle('changed', s.changed.includes(key));
      }
      approveNote.textContent = on ? 'A second owner signs off' : 'Skipped: approval is off';
      buttons.forEach((b, n) => {
        b.classList.toggle('done', n < i);
        b.classList.toggle('skipped', n === 3 && !on);
        if (n === i) b.setAttribute('aria-current', 'step'); else b.removeAttribute('aria-current');
        b.tabIndex = n === i ? 0 : -1;
      });
    }

    buttons.forEach((b, n) => {
      b.addEventListener('click', () => show(n));
      b.addEventListener('keydown', (e) => {
        const move = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
        let next = null;
        if (move) next = Math.min(buttons.length - 1, Math.max(0, n + move));
        if (e.key === 'Home') next = 0;
        if (e.key === 'End') next = buttons.length - 1;
        if (next === null) return;
        e.preventDefault();
        show(next);
        buttons[next].focus();
      });
    });
    approval.addEventListener('change', () => show(at));
    show(0);
  }

  /* E. Anatomy: parts or sealed */
  const stack = document.querySelector('[data-stack]');
  if (stack) {
    const views = [...stack.querySelectorAll('[data-view]')];
    const layers = stack.querySelector('.layers');
    const setView = (view) => {
      stack.dataset.state = view;
      views.forEach((v) => v.setAttribute('aria-pressed', String(v.dataset.view === view)));
    };

    // On wide screens with motion allowed, the parts close up as the stack scrolls from
    // 75% to 30% of the viewport height. Nothing is pinned. A press on either button
    // hands control to the visitor for good.
    const wide = matchMedia('(min-width: 1025px) and (min-height: 700px)');
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');
    let manual = false;
    let frame = 0;

    function clear() {
      layers.style.removeProperty('--gap');
      layers.style.removeProperty('--shift');
      stack.removeAttribute('data-scrub');
    }
    function scrub() {
      frame = 0;
      if (manual || !wide.matches || reduced.matches) { clear(); return; }
      const top = layers.getBoundingClientRect().top;
      const h = window.innerHeight;
      const p = Math.min(1, Math.max(0, (h * 0.75 - top) / (h * 0.45)));
      stack.setAttribute('data-scrub', '');
      layers.style.setProperty('--gap', `${(22 * (1 - p)).toFixed(2)}px`);
      layers.style.setProperty('--shift', `${(26 * (1 - p)).toFixed(2)}px`);
      const view = p >= 0.98 ? 'sealed' : 'parts';
      if (stack.dataset.state !== view) setView(view);
    }
    const request = () => { if (!frame) frame = requestAnimationFrame(scrub); };

    views.forEach((b) => b.addEventListener('click', () => {
      manual = true;
      clear();
      setView(b.dataset.view);
    }));
    window.addEventListener('scroll', request, { passive: true });
    window.addEventListener('resize', request);
    wide.addEventListener('change', request);
    reduced.addEventListener('change', request);
    request();
  }

  /* E. Policy review: the statement follows the chosen operations (compiler format) */
  const review = document.querySelector('[data-review]');
  if (review) {
    const boxes = [...review.querySelectorAll('input[type=checkbox]')];
    const cedar = review.querySelector('[data-cedar]');
    const verdicts = review.querySelector('[data-verdicts]');
    const TARGET = 'r3f9a1c2d4e';
    const samples = { getOrder: '{ "id": "4417" }', listOrders: '{ "status": "open" }', refundOrder: '{ "id": "4417" }' };

    function update() {
      const ops = boxes.filter((b) => b.checked).map((b) => b.value).sort();
      if (ops.length === 0) {
        render(cedar, [['c', '// No operations: the version gets no permit,\n// so the gateway denies every call it makes.']]);
      } else {
        const actions = ops.map((op, n) => `    AgentCore::Action::"${TARGET}___${op}"${n < ops.length - 1 ? ',' : ''}`).join('\n');
        render(cedar, [['', 'permit(\n  principal == AgentCore::IamEntity::"arn:aws:sts::…:assumed-role/cordin-dev-agent-7c1e04b2…",\n  action in [\n'],
          ['', actions], ['', '\n  ],\n  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:…:gateway/cordin-dev-tools-…"\n);']]);
      }
      verdicts.replaceChildren(...Object.keys(samples).map((op) => {
        const li = document.createElement('li');
        const call = document.createElement('code');
        call.textContent = `${op} ${samples[op]}`;
        const v = document.createElement('span');
        const ok = ops.includes(op);
        v.className = ok ? 'ok' : 'no';
        v.textContent = ok ? 'Allowed' : 'Denied';
        li.append(call, v);
        return li;
      }));
    }
    boxes.forEach((b) => b.addEventListener('change', update));
    update();
  }

  /* G. Rollback drawing */
  const rb = document.querySelector('[data-rollback]');
  if (rb) {
    const btn = rb.querySelector('[data-rollback-btn]');
    const slotA = rb.querySelector('[data-slot="a"]');
    const slotB = rb.querySelector('[data-slot="b"]');
    const stateA = rb.querySelector('[data-slot-state="a"]');
    const stateB = rb.querySelector('[data-slot-state="b"]');
    function paint(swapped) {
      rb.toggleAttribute('data-swapped', swapped);
      slotA.classList.toggle('is-live', swapped);
      slotB.classList.toggle('is-live', !swapped);
      stateA.textContent = swapped ? 'live' : 'previous';
      stateB.textContent = swapped ? 'previous' : 'live';
      btn.setAttribute('aria-pressed', String(swapped));
      btn.textContent = swapped ? 'Swap back' : 'Show the swap';
    }
    btn.addEventListener('click', () => paint(btn.getAttribute('aria-pressed') !== 'true'));
    paint(false);
  }

  /* I. API tabs */
  const tablist = document.querySelector('[role=tablist]');
  if (tablist) {
    const tabs = [...tablist.querySelectorAll('[role=tab]')];
    function select(tab, focus) {
      tabs.forEach((t) => {
        const on = t === tab;
        t.setAttribute('aria-selected', String(on));
        t.tabIndex = on ? 0 : -1;
        document.getElementById(t.getAttribute('aria-controls')).hidden = !on;
      });
      if (focus) tab.focus();
    }
    tabs.forEach((t, n) => {
      t.addEventListener('click', () => select(t, false));
      t.addEventListener('keydown', (e) => {
        let next = null;
        if (e.key === 'ArrowRight') next = (n + 1) % tabs.length;
        if (e.key === 'ArrowLeft') next = (n - 1 + tabs.length) % tabs.length;
        if (e.key === 'Home') next = 0;
        if (e.key === 'End') next = tabs.length - 1;
        if (next === null) return;
        e.preventDefault();
        select(tabs[next], true);
      });
    });
  }
})();
