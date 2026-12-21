(() => {
  'use strict';

  const AGENT = '/v1/agents/agt_7c1e04…';

  // One sample release of the "Support triage" agent. Requests and fields follow the Cordin API.
  const steps = [
    {
      name: 'Draft', state: 'Draft, revision 4', tone: '',
      parts: [['verb', 'PUT'], ['', ` ${AGENT}\nIf-Match: "3"\n{ "name": "Support triage", … }\n\n`],
        ['status', '200 OK'], ['', '\nETag: "4"']],
      caption: 'Edits need the latest ETag, so two builders never overwrite each other.',
    },
    {
      name: 'Test', state: 'Draft, revision 4', tone: '',
      parts: [['verb', 'POST'], ['', ` ${AGENT}/test-chat\n{ "message": "Order 4417 arrived broken." }\n\n`],
        ['status', '200 OK'], ['', '\nevent: run_started\nevent: text_delta\nevent: text_delta\nevent: done']],
      caption: 'Test chat streams the draft\u2019s answer as it is written.',
    },
    {
      name: 'Publish', state: 'v2 building', tone: 'wait',
      parts: [['verb', 'POST'], ['', ` ${AGENT}/deployments\n{ "version": 2 }\n\n`],
        ['status', '202 Accepted'], ['', '\n{ "id": "dep_41d9a6…", "state": "building" }']],
      caption: 'Version 2 is built from a frozen copy of the draft. With approval on, it waits for an owner.',
    },
    {
      name: 'Approve', state: 'v2 promoting', tone: 'wait',
      parts: [['verb', 'POST'], ['', ` ${AGENT}/deployments/\n     dep_41d9a6…/approve\n\n`],
        ['status', '200 OK'], ['', '\n{ "version": 2, "state": "promoting" }']],
      caption: 'A second owner approves version 2, and the decision is written to the audit log.',
    },
    {
      name: 'Invoke', state: 'v2 live', tone: 'live',
      parts: [['verb', 'POST'], ['', ` ${AGENT}/invoke\nAuthorization: Bearer ck_9e2f…\n\n`],
        ['status', '200 OK'], ['', '\n{ "version": 2, "status": "succeeded",\n  "input_tokens": 1208, "output_tokens": 164 }']],
      caption: 'Apps call the live version with an API key limited to this agent.',
    },
    {
      name: 'Roll back', state: 'v1 live', tone: 'live',
      parts: [['verb', 'POST'], ['', ` ${AGENT}/rollback\n\n`],
        ['status', '200 OK'], ['', '\n{\n  "live": "dep_0b77e3…",\n  "previous": "dep_41d9a6…",\n  "candidate": null\n}']],
      caption: 'Version 1 answered again 11.6 s after the rollback, measured on a live deployment.',
    },
  ];

  const root = document.querySelector('.ts-track');
  if (root) release(root);
  const policy = document.querySelector('.policy');
  if (policy) tools(policy);

  function release(root) {
    const state = root.querySelector('[data-field=state]');
    const code = root.querySelector('[data-field=exchange] code');
    const caption = root.querySelector('[data-field=caption]');
    const list = root.querySelector('.stops');
    const buttons = [...root.querySelectorAll('[data-stop]')];
    const play = root.querySelector('[data-play]');
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');
    let at = steps.length - 1;
    let timer = 0;

    function show(i) {
      at = i;
      const step = steps[i];
      state.textContent = step.state;
      if (step.tone) state.dataset.tone = step.tone; else delete state.dataset.tone;
      code.replaceChildren(...step.parts.map(([cls, text]) => {
        if (!cls) return document.createTextNode(text);
        const span = document.createElement('span');
        span.className = cls;
        span.textContent = text;
        return span;
      }));
      caption.textContent = step.caption;
      list.style.setProperty('--at', String(i));
      buttons.forEach((b, n) => {
        if (n === i) b.setAttribute('aria-current', 'step'); else b.removeAttribute('aria-current');
        b.tabIndex = n === i ? 0 : -1;
      });
    }

    function stop() {
      clearTimeout(timer);
      timer = 0;
      play.setAttribute('aria-pressed', 'false');
      play.textContent = at === steps.length - 1 ? 'Play the release' : 'Resume';
    }

    function tick() {
      if (at >= steps.length - 1) { stop(); return; }
      show(at + 1);
      timer = setTimeout(tick, 2600);
    }

    play.addEventListener('click', () => {
      if (timer) { stop(); return; }
      if (reduced.matches) { show(steps.length - 1); stop(); return; }
      if (at >= steps.length - 1) show(0);
      play.setAttribute('aria-pressed', 'true');
      play.textContent = 'Pause';
      timer = setTimeout(tick, 2600);
    });

    buttons.forEach((b, n) => {
      b.addEventListener('click', () => { stop(); show(n); stop(); });
      b.addEventListener('keydown', (e) => {
        const move = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
        let next = null;
        if (move) next = Math.min(steps.length - 1, Math.max(0, n + move));
        if (e.key === 'Home') next = 0;
        if (e.key === 'End') next = steps.length - 1;
        if (next === null) return;
        e.preventDefault();
        stop(); show(next); stop();
        buttons[next].focus();
      });
    });

    // Stop playing when the opening leaves the screen.
    if ('IntersectionObserver' in window) {
      new IntersectionObserver((entries) => {
        if (timer && !entries[0].isIntersecting) stop();
      }).observe(root);
    }

    show(at);
  }

  function tools(policy) {
    const boxes = [...policy.querySelectorAll('.ops input')];
    const out = policy.querySelector('[data-calls]');
    const calls = [
      ['getOrder', '{ "id": "4417" }'],
      ['listOrders', '{ "status": "open" }'],
      ['refundOrder', '{ "id": "4417" }'],
    ];

    function render() {
      const allowed = new Set(boxes.filter((b) => b.checked).map((b) => b.value));
      out.replaceChildren(...calls.map(([op, args]) => {
        const li = document.createElement('li');
        const call = document.createElement('code');
        call.textContent = `${op} ${args}`;
        const verdict = document.createElement('span');
        const ok = allowed.has(op);
        verdict.className = ok ? 'ok' : 'no';
        verdict.textContent = ok ? 'Allowed' : 'Denied';
        li.append(call, verdict);
        return li;
      }));
    }

    boxes.forEach((b) => b.addEventListener('change', render));
    render();
  }
})();
