/* Cordin AI landing page. Everything here is illustration: nothing calls an API.

   One animation loop drives the page. Layout is measured only when it changes, and each
   frame writes transforms and opacity, so scrolling stays smooth. */
(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const clamp = (value, low = 0, high = 1) => Math.max(low, Math.min(high, value));
  const ease = (t) => t * t * (3 - 2 * t);
  const span = (value, from, to) => ease(clamp((value - from) / (to - from)));
  const mix = (a, b, t) => a + (b - a) * t;
  const restart = (element, name) => {
    element.classList.remove(name);
    void element.offsetWidth;
    element.classList.add(name);
  };

  const view = { width: innerWidth, height: innerHeight };
  const pointer = { x: innerWidth / 2, y: innerHeight * 0.4 };
  let scroll = scrollY;

  // Position in the document, ignoring scrolling.
  const spot = (element) => {
    const box = element.getBoundingClientRect();
    return { x: box.left, y: box.top + scrollY, w: box.width, h: box.height };
  };

  /* ------------------------------------------------------------ the mascot */
  const mascots = [];
  const makeMascot = (holder, pose = "idle") => {
    holder.innerHTML = `<div class="m-body">
      <img class="p-idle" src="img/mascot-idle-eyes.webp" alt="">
      <img class="p-yes" src="img/mascot-yes-eyes.webp" alt="">
      <img class="p-stop" src="img/mascot-stop-eyes.webp" alt="">
      <i class="pupil el"></i><i class="pupil er"></i><i class="lid el"></i><i class="lid er"></i>
    </div>`;
    holder.dataset.pose = pose;
    const pupils = $$(".pupil", holder);
    const eyes = { x: 0, y: 0 };
    let box = null;
    let timer = null;
    const mascot = {
      holder,
      visible: false,
      // `at` is where the holder stands on screen this frame, for scenes that move it.
      look(at) {
        const b = at ?? (box && { x: box.x, y: box.y - scroll, w: box.w });
        if (!b) return;
        const dx = pointer.x - (b.x + b.w / 2);
        const dy = pointer.y - (b.y + b.w * 0.41);
        const far = Math.min(b.w * 0.016, Math.hypot(dx, dy) / 30);
        const angle = Math.atan2(dy, dx);
        eyes.x += (Math.cos(angle) * far - eyes.x) * 0.16;
        eyes.y += (Math.sin(angle) * far - eyes.y) * 0.16;
        const move = `translate3d(${eyes.x.toFixed(2)}px, ${eyes.y.toFixed(2)}px, 0)`;
        pupils[0].style.transform = move;
        pupils[1].style.transform = move;
      },
      pose(name) {
        if (holder.dataset.pose === name) return;
        holder.dataset.pose = name;
        holder.classList.toggle("stop", name === "stop"); // the raised hand faces left
        holder.classList.remove("hop", "shake");
        if (name !== "idle") restart(holder, name === "yes" ? "hop" : "shake");
      },
      flash(name, ms = 1300) {
        this.pose(name);
        clearTimeout(timer);
        timer = setTimeout(() => this.pose("idle"), ms);
      },
      measure() {
        box = spot(holder);
      },
    };
    new IntersectionObserver((entries) => (mascot.visible = entries[0].isIntersecting)).observe(holder);
    mascots.push(mascot);
    return mascot;
  };
  const blink = () => {
    for (const m of mascots) {
      if (!m.visible) continue;
      m.holder.classList.add("blink");
      setTimeout(() => m.holder.classList.remove("blink"), 140);
    }
    setTimeout(blink, 2400 + Math.random() * 3400);
  };

  /* ------------------------------------------------------------ yarn */
  const makeYarn = (canvas) => {
    const paint = canvas.getContext("2d");
    let ratio = 1;
    return {
      size(width, height) {
        ratio = Math.min(devicePixelRatio || 1, 2);
        canvas.width = width * ratio;
        canvas.height = height * ratio;
      },
      clear() {
        paint.setTransform(ratio, 0, 0, ratio, 0, 0);
        paint.clearRect(0, 0, canvas.width, canvas.height);
      },
      // A twisted woollen thread along a curve, drawn as far as `reach` (0 to 1).
      strand(from, to, sag, reach) {
        const bend = { x: (from.x + to.x) / 2, y: (from.y + to.y) / 2 + sag };
        const at = (t) => ({
          x: (1 - t) ** 2 * from.x + 2 * (1 - t) * t * bend.x + t * t * to.x,
          y: (1 - t) ** 2 * from.y + 2 * (1 - t) * t * bend.y + t * t * to.y,
        });
        const length = Math.hypot(to.x - from.x, to.y - from.y) + Math.abs(sag) * 0.6;
        const steps = Math.max(12, Math.round((length * reach) / 7));
        const points = Array.from({ length: steps + 1 }, (_, i) => at((i / steps) * reach));
        const line = (width, colour, dy = 0) => {
          paint.beginPath();
          points.forEach((p, i) => (i ? paint.lineTo(p.x, p.y + dy) : paint.moveTo(p.x, p.y + dy)));
          paint.lineWidth = width;
          paint.strokeStyle = colour;
          paint.stroke();
        };
        paint.lineCap = "round";
        paint.lineJoin = "round";
        line(10, "rgba(60, 30, 20, 0.16)", 7);
        line(10, "#e8603f");
        line(6.5, "#ff8765", -0.8);
        paint.lineWidth = 2.2;
        for (let i = 1; i < points.length - 1; i += 1) {
          const dx = points[i + 1].x - points[i - 1].x;
          const dy = points[i + 1].y - points[i - 1].y;
          const unit = Math.hypot(dx, dy) || 1;
          const along = { x: dx / unit, y: dy / unit };
          for (const [shift, colour] of [[0, "rgba(176, 52, 22, 0.55)"], [2.8, "rgba(255, 214, 196, 0.75)"]]) {
            const x = points[i].x + along.x * shift;
            const y = points[i].y + along.y * shift;
            paint.strokeStyle = colour;
            paint.beginPath();
            paint.moveTo(x - along.x * 2.4 + along.y * 4, y - along.y * 2.4 - along.x * 4);
            paint.lineTo(x + along.x * 2.4 - along.y * 4, y + along.y * 2.4 + along.x * 4);
            paint.stroke();
          }
        }
        const tip = points[points.length - 1];
        this.bead(tip.x, tip.y, 7.5);
        return at;
      },
      bead(x, y, radius) {
        const wood = paint.createRadialGradient(x - radius * 0.35, y - radius * 0.4, 1, x, y, radius);
        wood.addColorStop(0, "#ffe6bd");
        wood.addColorStop(1, "#c98a45");
        paint.fillStyle = wood;
        paint.beginPath();
        paint.arc(x, y, radius, 0, Math.PI * 2);
        paint.fill();
      },
    };
  };
  // Where the mascot's yarn hands are, as parts of its picture.
  const HANDS = { left: [0.1, 0.61], right: [0.91, 0.61] };

  /* ------------------------------------------------------------ morning: the opening */
  const hero = (() => {
    const section = $("[data-hero]");
    const valley = $("[data-valley]");
    const copy = $("[data-copy]");
    const clouds = $$(".cloud", section);
    const land = $("[data-land]");
    const say = $("[data-say-out]");
    const mascot = makeMascot($('[data-mascot="hero"]'));
    const yarn = makeYarn($("[data-yarn]", valley));
    const trail = $("[data-trail]", valley);
    const tags = $$(".tag", valley);
    const tools = $$("[data-tool]").map((button, index) => ({
      button, index, allowed: button.dataset.tool === "ok", value: 0, v: 0, goal: 0, sent: 0,
    }));
    let size = null;
    let path = [];
    let chosen = -20000;
    let reacting = null;

    const measure = () => {
      const home = spot(valley);
      yarn.size(home.w, home.h);
      const local = (element) => {
        const b = spot(element);
        return { x: b.x - home.x, y: b.y - home.y, w: b.w, h: b.h };
      };
      const body = local(mascot.holder);
      for (const tool of tools) {
        const card = local(tool.button);
        const centre = card.x + card.w / 2;
        const side = centre < body.x + body.w / 2 ? "left" : "right";
        const [hx, hy] = HANDS[side];
        const above = Math.abs(centre - body.x - body.w / 2) < body.w / 3;
        tool.from = { x: body.x + body.w * hx, y: body.y + body.h * hy };
        tool.to = above
          ? { x: centre, y: card.y + card.h - 6 }
          : { x: side === "left" ? card.x + card.w - 8 : card.x + 8, y: card.y + card.h / 2 };
      }
      size = { width: home.w, height: home.h, narrow: view.width <= 820 };
      const line = $("path", trail);
      const length = line.getTotalLength();
      const sx = trail.clientWidth / 1200;
      const sy = trail.clientHeight / 220;
      path = Array.from({ length: 241 }, (_, i) => {
        const p = line.getPointAtLength((length * i) / 240);
        return { x: p.x * sx, y: p.y * sy };
      });
    };

    const react = (name) => mascot.flash(name);
    const call = (tool) => {
      say.textContent = tool.button.dataset.say;
      const wait = still ? 0 : tool.allowed ? 700 : 460;
      tool.goal = tool.allowed ? 1 : 0.92;
      if (tool.allowed) tool.sent = performance.now();
      setTimeout(() => {
        if (!tool.allowed) tool.goal = 0;
        restart(tool.button, tool.allowed ? "yes" : "nope");
        setTimeout(() => tool.button.classList.remove("yes", "nope"), 900);
      }, wait);
      clearTimeout(reacting);
      reacting = setTimeout(() => react(tool.allowed ? "yes" : "stop"), wait);
    };
    for (const tool of tools) {
      const choose = () => {
        chosen = performance.now();
        call(tool);
      };
      tool.button.addEventListener("click", choose);
      tool.button.addEventListener("pointerenter", (event) => event.pointerType === "mouse" && choose());
    }

    let turn = 0;
    const demo = () => {
      if (!document.hidden && scroll < view.height * 0.6 && performance.now() - chosen > 9000) {
        call(tools[turn % tools.length]);
        turn += 1;
      }
      setTimeout(demo, 2800);
    };

    const frame = (time) => {
      if (!size || scroll > spot0 + size.height + view.height) return;
      // Things further away move less.
      const s = Math.min(scroll, view.height);
      copy.style.transform = `translate3d(0, ${s * 0.16}px, 0)`;
      copy.style.opacity = 1 - clamp(s / (view.height * 0.75));
      clouds.forEach((cloud, i) => (cloud.style.translate = `0 ${s * (0.28 + i * 0.08)}px`));
      land.style.transform = `translate3d(0, ${s * -0.03}px, 0)`;

      yarn.clear();
      for (const tool of tools) {
        if (still) {
          tool.value = tool.allowed ? 1 : 0;
        } else {
          tool.v = (tool.v + (tool.goal - tool.value) * 0.055) * 0.8;
          tool.value += tool.v;
        }
        const reach = clamp(tool.value);
        if (reach < 0.03) continue;
        const slack = size.narrow ? 16 : 50;
        const sag = slack + (still ? 0 : Math.sin(time / 900 + tool.index * 1.7) * slack * 0.16);
        const at = yarn.strand(tool.from, tool.to, sag * reach, reach);
        const gone = (time - tool.sent - 260) / 700;
        if (tool.sent && gone > 0 && gone < 1) {
          const p = at(gone);
          yarn.bead(p.x, p.y, 10);
        }
      }
      if (!size.narrow && path.length) {
        tags.forEach((tag, i) => {
          const gone = (time / 26000 + i / tags.length) % 1;
          const at = gone * 240;
          const k = Math.floor(at);
          const a = path[k];
          const b = path[Math.min(240, k + 1)];
          tag.style.transform = `translate3d(${mix(a.x, b.x, at - k) - 34}px, ${mix(a.y, b.y, at - k) - 11}px, 0) rotate(${Math.sin(time / 520 + i * 2) * 8}deg)`;
          tag.style.opacity = gone < 0.04 || gone > 0.96 ? 0 : 1;
        });
      }
    };
    let spot0 = 0;
    return {
      measure() {
        spot0 = spot(section).y;
        measure();
        if (still) frame(0);
      },
      frame,
      start() {
        tools.filter((t) => t.allowed).forEach((tool, i) => setTimeout(() => (tool.goal = 1), 700 + i * 260));
        setTimeout(demo, 3200);
      },
    };
  })();

  /* ------------------------------------------------------------ pinned scenes share this */
  const pinned = (section) => {
    let top = 0;
    let room = 1;
    return {
      measure() {
        top = spot(section).y;
        room = section.offsetHeight - $("[data-stage]", section).clientHeight;
      },
      // 0 to 1 while pinned, or null when the scene is out of sight.
      progress() {
        if (scroll + view.height < top || scroll > top + room + view.height) return null;
        return clamp((scroll - top) / room);
      },
      get onScreen() {
        return scroll - top; // negative while the scene is still coming up
      },
      at: (p) => top + room * p,
    };
  };

  /* ------------------------------------------------------------ late morning: the gate */
  const gate = (() => {
    const section = $("[data-gate]");
    const pin = pinned(section);
    const stage = $("[data-stage]", section);
    const land = $("[data-bg]", section);
    const post = $("[data-post]", section);
    const arm = $("[data-arm]", section);
    const card = $("[data-card]", section);
    const shadow = $("[data-shadow]", section);
    const caption = $("[data-caption]", section);
    const dots = $$("[data-dot]", section);
    const guard = makeMascot($('[data-mascot="guard"]', section));
    const heading = $("h2", section);

    const calls = [
      { name: "getOrder", from: "Your API", allowed: true,
        ask: "The agent asks to call getOrder.",
        answer: "Allowed. getOrder is on this version’s list and the gateway’s policy permits it." },
      { name: "refundOrder", from: "Your API", allowed: false,
        ask: "Now it asks to call refundOrder.",
        answer: "Refused. This version was published without refundOrder, so the agent is not offered it, and the policy stops a direct call." },
      { name: "listRepositoryIssues", from: "GitHub, as Asha", allowed: true,
        ask: "Asha asks about the issues in a repository.",
        answer: "Allowed, as Asha. The call uses the GitHub account she connected herself." },
    ];
    // Where the path is in the 2172 x 724 picture.
    const PICTURE = { width: 2172, height: 724, pathTop: 500, pathLow: 592 };
    const LIFT = 68;
    let at = null;
    let shown = -1;
    let text = "";
    let cardSize = { w: 160, h: 70 };

    const layout = () => {
      const width = stage.clientWidth;
      const height = stage.clientHeight;
      const scale = Math.max((width + 60) / PICTURE.width, height / PICTURE.height);
      const top = height - PICTURE.height * scale;
      Object.assign(land.style, {
        width: `${PICTURE.width * scale}px`, height: `${PICTURE.height * scale}px`,
        left: `${(width - PICTURE.width * scale) / 2}px`, top: `${top}px`, bottom: "auto",
      });
      const phone = width < 700;
      const postHeight = phone ? clamp(height * 0.15, 96, 140) : clamp(height * 0.24, 130, 230);
      // The shaded picture has a small empty edge around the post.
      const k = postHeight / 543;
      const postWidth = 260 * k;
      const base = Math.min(top + PICTURE.pathLow * scale, height - 62);
      const postX = width * (phone ? 0.62 : 0.57);
      const pivot = { x: postX, y: base - postHeight * 0.7 };
      const clear = heading.offsetTop + heading.offsetHeight + 130;
      const room = (pivot.y - clear) / Math.sin((LIFT * Math.PI) / 180);
      const length = Math.max(86, Math.min(width * (phone ? 0.23 : 0.22), 300, room));
      const a = length / 640;
      // The mascot stands below the longest caption.
      const said = caption.textContent;
      caption.textContent = calls.reduce((long, c) => (c.answer.length > long.length ? c.answer : long), "");
      const headBottom = caption.parentElement.offsetHeight;
      caption.textContent = said;
      const foot = phone ? base - postHeight + 10 : Math.min(top + (PICTURE.pathTop + 12) * scale, base - 20);
      const size = Math.max(90, Math.min(height * 0.34, width * (phone ? 0.42 : 0.24), (foot - headBottom - 4) / 1.005));

      Object.assign(post.style, { width: `${288 * k}px`, height: `${571 * k}px`, left: `${postX - postWidth / 2 - 14 * k}px`, top: `${base - postHeight - 14 * k}px` });
      Object.assign(arm.style, {
        width: `${668 * a}px`, height: `${102 * a}px`,
        left: `${pivot.x - 603 * a - 14 * a}px`, top: `${pivot.y - 51 * a}px`,
        transformOrigin: `${617 * a}px ${51 * a}px`,
      });
      Object.assign(guard.holder.style, {
        width: `${size}px`,
        left: `${Math.min(postX + postWidth * 0.4, width - size - 4)}px`,
        top: `${foot - size * 1.005}px`,
      });
      at = { width, height, pivot, tip: pivot.x - length, base };
      shown = -1;
    };

    const draw = (progress) => {
      const each = progress * calls.length;
      const index = Math.min(calls.length - 1, Math.floor(each));
      const t = clamp(each - index);
      const call = calls[index];
      if (index !== shown) {
        shown = index;
        $("b", card).textContent = call.name.replace("Issues", "\u200bIssues");
        $("small", card).textContent = call.from;
        dots.forEach((dot, i) => dot.classList.toggle("on", i === index));
        cardSize = { w: card.offsetWidth, h: card.offsetHeight };
      }
      const stop = Math.max(8, at.tip - cardSize.w - 8);
      const walk = span(t, 0, 0.32);
      const decided = t > 0.42;
      let x = mix(index === 0 ? Math.max(6, stop - at.width * 0.3) : -cardSize.w - 20, stop, walk);
      let y = at.pivot.y - cardSize.h / 2 - (walk < 1 ? Math.abs(Math.sin(walk * Math.PI * 4)) * 16 : 0);
      let tilt = walk < 1 ? Math.sin(walk * Math.PI * 4) * 4 : 0;
      let lift = 0;
      let faded = 1;
      if (call.allowed) {
        lift = LIFT * (span(t, 0.42, 0.56) - span(t, 0.9, 1));
        const go = span(t, 0.56, 0.93);
        x = mix(x, at.width + 30, go);
        if (go > 0 && go < 1) {
          y -= Math.abs(Math.sin(go * Math.PI * 4)) * 16;
          tilt = Math.sin(go * Math.PI * 4) * 4;
        }
      } else {
        x += Math.sin(span(t, 0.42, 0.5) * Math.PI) * 12;
        lift = -Math.sin(span(t, 0.42, 0.56) * Math.PI * 3) * 3;
        const back = span(t, 0.55, 0.72);
        x -= back * Math.min(130, stop * 0.7);
        y -= Math.sin(back * Math.PI) * 70;
        tilt -= back * 16;
        const fall = clamp((t - 0.72) / 0.26);
        y += fall * fall * (at.height - at.pivot.y + 90);
        tilt -= fall * 60;
        faded = 1 - span(t, 0.9, 0.98);
      }
      arm.style.transform = `rotate(${lift}deg)`;
      card.style.transform = `translate3d(${x}px, ${y}px, 0) rotate(${tilt}deg)`;
      card.style.opacity = faded;
      card.style.setProperty("--untilt", `${-tilt}deg`);
      card.dataset.state = decided ? (call.allowed ? "yes" : "no") : "";
      shadow.style.transform = `translate3d(${x + cardSize.w / 2}px, ${at.base - 14}px, 0)`;
      shadow.style.opacity = faded * clamp(1 - (at.base - y - cardSize.h) / 260, 0, 0.55);
      guard.pose(decided && t < 0.94 ? (call.allowed ? "yes" : "stop") : "idle");
      const next = decided ? call.answer : call.ask;
      if (next !== text) {
        text = next;
        caption.textContent = next;
        caption.dataset.state = decided ? (call.allowed ? "yes" : "no") : "";
        caption.animate([{ opacity: 0, transform: "translateY(12px) scale(.96)" }, { opacity: 1, transform: "none" }],
          { duration: 380, easing: "cubic-bezier(.3, 1.6, .5, 1)" });
      }
      land.style.transform = `translate3d(${(0.5 - progress) * 40}px, 0, 0)`;
      section.classList.toggle("started", progress > 0.02);
    };

    return {
      measure() {
        if (still) return;
        section.classList.add("live");
        pin.measure();
        layout();
      },
      frame() {
        const p = pin.progress();
        if (p !== null) draw(p);
      },
    };
  })();

  /* ------------------------------------------------------------ noon: the road */
  const walk = (() => {
    const section = $("[data-walk]");
    const pin = pinned(section);
    const stage = $("[data-stage]", section);
    const road = $("[data-road]", section);
    const stations = $$("[data-station]", section);
    const dots = $$("[data-dot]", section);
    const badges = [$("[data-v1]", section), $("[data-v2]", section)];
    const walker = makeMascot($('[data-mascot="walker"]', section));
    const clouds = $$("[data-drift]", section);
    const STATES = [["live", "draft"], ["live", "testing"], ["live", "waiting"], ["previous", "live"], ["live", "previous"]];
    let at = null;
    let on = -1;
    let last = 0;

    return {
      measure() {
        if (still) return;
        section.classList.add("live");
        pin.measure();
        const width = stage.clientWidth;
        const phone = width < 700;
        const gap = phone ? width * 0.92 : Math.max(width * 0.5, 520);
        const first = phone ? width * 0.55 : width * 0.62;
        stations.forEach((s, i) => (s.style.left = `${first + i * gap}px`));
        road.style.width = `${first + gap * (stations.length - 1) + width}px`;
        const box = walker.holder.offsetWidth;
        at = { width, gap, x: phone ? width * 0.02 : width * 0.62 - 190 - box, size: box, top: walker.holder.offsetTop };
        walker.holder.style.left = `${at.x}px`;
        at.clouds = clouds.map((cloud) => ({ cloud, w: cloud.offsetWidth }));
        on = -1;
      },
      frame() {
        const p = pin.progress();
        if (p === null || !at) return;
        const steps = stations.length - 1;
        // Hold at each station, then walk on.
        const each = p * steps;
        const i = Math.min(steps - 1, Math.floor(each));
        const place = i + span(each - i, 0.18, 0.82);
        const camera = place * at.gap;
        road.style.transform = `translate3d(${-camera}px, 0, 0)`;
        at.clouds.forEach(({ cloud, w }) => {
          const track = at.width + w + 80;
          const start = Number(cloud.dataset.drift) * at.width;
          const x = ((((start - camera * 0.14 + w) % track) + track) % track) - w;
          cloud.style.translate = `${x}px 0`;
        });
        const moving = Math.abs(camera - last) > 0.4;
        last = camera;
        const step = (camera / 46) % Math.PI;
        const hop = moving ? Math.abs(Math.sin(step)) * 20 : 0;
        const lean = moving ? Math.sin(camera / 46) * 4 : 0;
        walker.holder.style.transform = `translate3d(0, ${-hop}px, 0) rotate(${lean}deg)`;
        const near = Math.round(place);
        walker.pose(Math.abs(place - near) < 0.02 && (near === 3) ? "yes" : "idle");
        if (near !== on) {
          on = near;
          stations.forEach((s, k) => s.classList.toggle("on", k === near));
          dots.forEach((dot, k) => dot.classList.toggle("on", k === near));
          badges.forEach((badge, k) => {
            badge.textContent = STATES[near][k];
            badge.classList.toggle("live", STATES[near][k] === "live");
            badge.animate([{ transform: "scale(.6)" }, { transform: "none" }], { duration: 380, easing: "cubic-bezier(.3, 2, .5, 1)" });
          });
          if (near !== 3) restart(walker.holder, "hop");
        }
        walker.look({ x: at.x, y: at.top - Math.min(0, pin.onScreen), w: at.size });
      },
    };
  })();

  /* ------------------------------------------------------------ afternoon: the hub */
  const hub = (() => {
    const section = $("[data-hub-scene]");
    const home = $("[data-hub]", section);
    const plugs = $$("[data-plug]", section);
    const mascot = makeMascot($('[data-mascot="hub"]', section));
    const yarn = makeYarn($("[data-yarn]", home));
    let at = null;
    let complete = false;
    const linked = plugs.map(() => false);

    return {
      measure() {
        const area = spot(home);
        yarn.size(area.w, area.h);
        const body = spot(mascot.holder);
        at = {
          top: area.y, height: area.h, wide: view.width > 980,
          lines: plugs.map((plug) => {
            const b = spot(plug);
            // Measured without the reveal's offset.
            const lift = plug.classList.contains("wait") ? 44 : 0;
            const left = b.x + b.w / 2 < body.x + body.w / 2;
            const [hx, hy] = HANDS[left ? "left" : "right"];
            return {
              from: { x: body.x - area.x + body.w * hx, y: body.y - area.y + body.h * hy },
              to: { x: (left ? b.x + b.w - 4 : b.x + 4) - area.x, y: b.y - area.y - lift + b.h / 2 },
            };
          }),
        };
      },
      frame(time) {
        if (!at || !at.wide) return;
        if (scroll + view.height < at.top || scroll > at.top + at.height) return;
        const p = still ? 1 : clamp((scroll + view.height - at.top - 140) / (view.height * 0.75));
        yarn.clear();
        let all = true;
        at.lines.forEach((line, i) => {
          const reach = still ? 1 : span(p, 0.1 + i * 0.18, 0.4 + i * 0.18);
          if (reach < 0.02) {
            all = false;
            return;
          }
          yarn.strand(line.from, line.to, 44 + (still ? 0 : Math.sin(time / 900 + i * 1.6) * 7), reach);
          const done = reach > 0.98;
          if (done && !linked[i]) restart(plugs[i], "linked");
          linked[i] = done;
          all = all && done;
        });
        if (all && !complete && !still) restart(mascot.holder, "hop");
        complete = all;
      },
    };
  })();

  makeMascot($('[data-mascot="closing"]'), "yes");
  const friend = makeMascot($('[data-mascot="own"]'));
  const watcher = makeMascot($('[data-mascot="watcher"]'));

  /* ------------------------------------------------------------ small things */
  const nav = $("[data-nav]");
  let solid = false;

  // Buttons lean toward the pointer.
  for (const button of $$("[data-magnet]")) {
    button.addEventListener("pointermove", (event) => {
      if (event.pointerType !== "mouse" || still) return;
      const box = button.getBoundingClientRect();
      button.style.setProperty("--mx", `${(event.clientX - box.left - box.width / 2) * 0.16}px`);
      button.style.setProperty("--my", `${(event.clientY - box.top - box.height / 2) * 0.3}px`);
    });
    button.addEventListener("pointerleave", () => {
      button.style.removeProperty("--mx");
      button.style.removeProperty("--my");
    });
  }

  const answer = $("[data-ask-out]");
  $$("[data-who]").forEach((button) => button.addEventListener("click", () => {
    $$("[data-who]").forEach((b) => b.setAttribute("aria-pressed", String(b === button)));
    friend.flash("yes");
    answer.textContent = button.dataset.who === "a"
      ? "Asha connects her own GitHub. When Asha asks, the agent reads it as Asha."
      : "Ben connects Ben’s GitHub, for Ben. Asha’s stays untouched.";
    answer.animate([{ transform: "translateY(-10px) scale(.96)", opacity: 0.2 }, { transform: "none", opacity: 1 }],
      { duration: 420, easing: "cubic-bezier(.3, 1.7, .5, 1)" });
  }));

  // Lines of the code sample, one element each.
  const code = $("[data-code]");
  code.innerHTML = code.innerHTML.split("\n").map((line) => `<span class="ln">${line}</span>`).join("");

  if (!still) {
    const reveal = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        entry.target.classList.remove("wait");
        reveal.unobserve(entry.target);
      }
    }, { rootMargin: "0px 0px -10% 0px" });
    for (const element of $$("[data-reveal]")) {
      if (element.getBoundingClientRect().top > innerHeight) {
        element.classList.add("wait");
        reveal.observe(element);
      }
    }
    // The chat and the request arrive line by line.
    for (const [box, lines, gap] of [[$("[data-run]"), $$("[data-run] > p"), 760], [$(".window"), $$(".ln"), 110]]) {
      box.classList.add("wait");
      const seen = new IntersectionObserver((entries) => {
        if (!entries[0].isIntersecting) return;
        seen.disconnect();
        lines.forEach((line, i) => setTimeout(() => {
          line.classList.add("in");
          if (line.dataset.react) watcher.flash(line.dataset.react, 1600);
        }, i * gap));
      }, { threshold: 0.45 });
      seen.observe(box);
    }
  }

  /* ------------------------------------------------------------ measuring and the loop */
  const scenes = [hero, gate, walk, hub];
  const measure = () => {
    view.width = document.documentElement.clientWidth;
    view.height = innerHeight;
    scroll = scrollY;
    scenes.forEach((scene) => scene.measure());
    mascots.forEach((m) => m.measure());
  };

  let lenis = null;
  if (!still && window.Lenis) {
    lenis = new window.Lenis({ lerp: 0.085, wheelMultiplier: 0.95, anchors: true });
  }
  addEventListener("pointermove", (event) => {
    if (event.pointerType !== "mouse") return;
    pointer.x = event.clientX;
    pointer.y = event.clientY;
  }, { passive: true });

  const frame = (time) => {
    lenis?.raf(time);
    scroll = lenis ? lenis.animatedScroll : scrollY;
    if ((scroll > 40) !== solid) {
      solid = scroll > 40;
      nav.classList.toggle("solid", solid);
    }
    scenes.forEach((scene) => scene.frame(time));
    for (const m of mascots) {
      if (m.visible && m.holder.dataset.mascot !== "walker") m.look();
    }
    requestAnimationFrame(frame);
  };

  let waiting = null;
  const later = () => {
    clearTimeout(waiting);
    waiting = setTimeout(measure, 160);
  };
  addEventListener("resize", later);
  addEventListener("load", later);
  document.fonts?.ready.then(later);
  new ResizeObserver(later).observe(document.body);

  measure();
  // Decode the pictures before they are needed, so none stalls a frame later.
  $$("img").forEach((image) => image.decode?.().catch(() => {}));

  if (still) {
    addEventListener("scroll", () => {
      scroll = scrollY;
      nav.classList.toggle("solid", scroll > 40);
      hero.frame(0);
      hub.frame(0);
    }, { passive: true });
    hub.frame(0);
  } else {
    hero.start();
    setTimeout(blink, 2000);
    requestAnimationFrame(frame);
  }
})();
