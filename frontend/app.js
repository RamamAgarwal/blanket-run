"use strict";

/* Blanket Run, the web page. No build step and no libraries.
   It asks the API for the board every few seconds and draws one screen from it.
   All rules live in the API; this page only explains them. The board is public.
   To change anything you sign in, and the API checks the token you get.

   A tab is signed in as one profile at a time: a volunteer, a shelter or a
   collection point. It shows that profile's dashboard and has no way into the
   other two. The API refuses them as well, so this is not only for show. */

const REFRESH_MS = 4000;
// One dashboard for each kind of profile. The key is also the name the sign-in is kept under.
const DASHBOARDS = { run: "My run", shelter: "My shelter", point: "My collection point" };
const SCREENS = { board: "Board", signin: "Sign in", ...DASHBOARDS };

const state = {
  board: null,
  screen: "board",
  // Who this tab is signed in as: {id, name, token} under one of the three keys, the rest null.
  me: { run: recall("run"), shelter: recall("shelter"), point: recall("point"), organiser: null },
  form: {}, // what you have typed or chosen, kept while the page redraws
  notice: null,
  busy: false,
  offline: false,
  confirmReset: false,
};

// ------------------------------------------------------------------ helpers

/** h("p.quiet", {title: "x"}, "text", child) makes an element. Text is always safe. */
function h(spec, ...children) {
  const [tag, ...classes] = spec.split(".");
  const node = document.createElement(tag);
  if (classes.length) node.className = classes.join(" ");
  const first = children[0];
  if (first && typeof first === "object" && !Array.isArray(first) && !(first instanceof Node)) {
    for (const [key, value] of Object.entries(children.shift())) {
      if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (key === "style") node.style.cssText = value;
      else if (key === "value" || key === "disabled" || key === "selected") node[key] = value;
      else if (value !== null && value !== undefined && value !== false) node.setAttribute(key, value);
    }
  }
  node.append(...children.flat(3).filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

// Kept per tab, so two tabs can be two different volunteers. The token is all that
// is kept: a PIN is forgotten as soon as it has been sent.
function recall(key) {
  try { return JSON.parse(sessionStorage.getItem("blanket-run-who-" + key)); } catch { return null; }
}
function remember(key, who) {
  state.me[key] = who;
  if (key === "organiser") return; // asked for every time, never stored
  try {
    if (who) sessionStorage.setItem("blanket-run-who-" + key, JSON.stringify(who));
    else sessionStorage.removeItem("blanket-run-who-" + key);
  } catch { /* private mode */ }
}

/** Which profile this tab is signed in as: "run", "shelter", "point", or null. */
const profile = () => Object.keys(DASHBOARDS).find((key) => state.me[key]) ?? null;

/** The screen this tab may show when `wanted` is asked for. */
function allowed(wanted) {
  if (!SCREENS[wanted] || wanted === "board") return "board";
  const mine = profile();
  if (mine) return mine; // signed in: your own dashboard, whatever was asked for
  if (DASHBOARDS[wanted]) state.form.as = wanted; // signed out: a dashboard's address leads to its sign-in form
  return "signin";
}

/** Move to a screen from code rather than from a link. A message on show stays on show. */
function go(wanted) {
  state.screen = allowed(wanted);
  history.replaceState(null, "", "#" + state.screen);
  draw();
  scrollTo(0, 0);
}

/** Forget this tab's sign-in and show the form for the same kind of profile. */
function signOut(key) {
  remember(key, null);
  state.form.as = key;
  if (state.screen !== "board") go("signin");
}

const byId = (list, id) => list.find((x) => x.sk === id);
const point = (id) => byId(state.board.points, id);
const shelter = (id) => byId(state.board.shelters, id);
const time = (seconds) =>
  new Date(seconds * 1000).toLocaleTimeString("en-IN", { hour: "numeric", minute: "2-digit" });

function kind(item, size, quantity = 0) {
  const names = state.board.catalogue[item];
  return `${size} ${quantity === 1 ? names.one : names.many}`;
}
const count = (quantity, item, size) => `${quantity} ${kind(item, size, quantity)}`;
const sentence = (text) => text[0].toUpperCase() + text.slice(1);

function straightKm(a, b) {
  const rad = (d) => (d * Math.PI) / 180;
  const [la1, lo1, la2, lo2] = [a.lat, a.lng, b.lat, b.lng].map((v) => rad(Number(v)));
  const s = Math.sin((la2 - la1) / 2) ** 2 + Math.cos(la1) * Math.cos(la2) * Math.sin((lo2 - lo1) / 2) ** 2;
  return 6371 * 2 * Math.asin(Math.sqrt(s));
}

/** How far from a to b: by road when that has been measured, otherwise a straight line. */
function far(a, b) {
  const road = state.board.roads[a.sk + "|" + b.sk];
  const km = road ?? straightKm(a, b);
  return { km, text: `${km.toFixed(1)} km ${how(road !== undefined)}` };
}
const how = (byRoad) => (byRoad ? "by road" : "in a straight line");

// ------------------------------------------------------------ talking to the API

let newestRefresh = 0;
let lastDrawn = "";

async function refresh({ force = false } = {}) {
  const mine = ++newestRefresh;
  try {
    const answer = await fetch(API_BASE + "/board", { signal: AbortSignal.timeout(12000) });
    if (!answer.ok) throw new Error("board " + answer.status);
    const board = await answer.json();
    if (mine !== newestRefresh) return; // a newer answer is already on its way
    state.board = board;
    state.offline = false;
  } catch {
    if (mine !== newestRefresh) return;
    state.offline = true;
  }
  drawNav();
  // Redraw only when something changed, and never under a finger or an open list.
  const { now, ...rest } = state.board || {};
  const picture = JSON.stringify([rest, Math.floor(now / 60)]);
  const editing = document.activeElement?.matches("main select, main input, #foot input");
  if (force || (picture !== lastDrawn && !editing && !pointerDown)) {
    lastDrawn = picture;
    drawMain();
  }
  drawAlerts();
}

let pointerDown = false;
addEventListener("pointerdown", () => { pointerDown = true; });
for (const end of ["pointerup", "pointercancel"]) addEventListener(end, () => setTimeout(() => { pointerDown = false; }, 50));

function newRequestId() {
  // Not crypto.randomUUID: phones only allow that over https, and local testing is http.
  return [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/* Every tap gets a request ID. If the network drops, the same ID is sent again, so
   the API can tell "the same tap, repeated" from "a second tap" and never acts twice.
   The ID is only thrown away once the API has given a definite answer. */
const unanswered = new Map();

/* Once a tap is answered, the button under your finger may belong to something else.
   After a claim it is the next bundle like it. A second tap this soon was meant for
   the first one, so it is ignored. */
const STRAY_TAP_MS = 600;
let answeredAt = -Infinity;

/** Send one change. `as` says which sign-in it is made with: "run", "shelter", "point" or "organiser". */
async function act(path, body, as) {
  if (state.busy || performance.now() - answeredAt < STRAY_TAP_MS || !state.me[as]) return null;
  const tap = as + path + JSON.stringify(body);
  if (!unanswered.has(tap)) unanswered.set(tap, newRequestId());
  state.busy = true;
  state.notice = null;
  draw();
  let result = null;
  for (let attempt = 0; attempt < 3 && !result; attempt++) {
    if (attempt) await new Promise((done) => setTimeout(done, 700 * attempt));
    try {
      const answer = await fetch(API_BASE + path, {
        method: "POST",
        headers: { "content-type": "application/json", authorization: "Bearer " + state.me[as].token },
        body: JSON.stringify({ ...body, request_id: unanswered.get(tap) }),
        signal: AbortSignal.timeout(15000),
      });
      if (answer.status >= 500 || answer.status === 429) continue;
      result = { ok: answer.ok, status: answer.status, ...(await answer.json()) };
      unanswered.delete(tap);
    } catch { /* no connection: go round again with the same request ID */ }
  }
  state.busy = false;
  if (result?.status === 401) {
    // The sign-in ran out, or was never good.
    if (DASHBOARDS[as]) signOut(as);
    else remember(as, null);
    state.notice = { kind: "no", text: "Your sign-in has run out. Please sign in again." };
  } else {
    state.notice = result
      ? { kind: result.ok && result.holds !== false ? "yes" : "no", text: sentence(result.message), offer: result.next_best }
      : { kind: "no", text: "We could not reach the board, so we do not know if that worked. Tap again: it will not count twice." };
  }
  await refresh({ force: true });
  answeredAt = performance.now();
  return result;
}

/** Sign in or sign up. The PIN goes straight to the API and is not kept here afterwards. */
async function signIn(key, path, body) {
  if (state.busy) return null;
  state.busy = true;
  state.notice = null;
  draw();
  let result = null;
  try {
    const answer = await fetch(API_BASE + path, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(15000),
    });
    result = { ok: answer.ok, ...(await answer.json()) };
  } catch { /* no connection */ }
  for (const typed of Object.keys(state.form)) if (typed.startsWith("pin-")) delete state.form[typed];
  if (result?.ok && result.token) {
    remember(key, { id: result.account_id, name: result.name, token: result.token });
    state.notice = key === "organiser" ? null : { kind: "yes", text: sentence(result.message) };
    // A place that has just signed up is not on the board this page holds, so fetch it again.
    if (key === "shelter" || key === "point") await refresh();
    for (const typed of ["name-", "area-", "joining-"]) delete state.form[typed + key];
  } else {
    state.notice = { kind: "no", text: result?.message ? sentence(result.message) : "We could not reach the board. Check your connection and try again." };
  }
  state.busy = false;
  if (DASHBOARDS[key] && state.me[key]) go(key); // straight to your own dashboard
  else draw();
  return result;
}

// ------------------------------------------------------------------ drawing

function draw() {
  state.screen = allowed(state.screen); // in case the sign-in changed since the screen was opened
  drawNav();
  drawMain();
  drawAlerts();
}

function drawMain() {
  if (!state.board) {
    if (state.offline) main().replaceChildren(h("p", "The board is not answering. This page will keep trying."));
    return;
  }
  const focused = document.activeElement?.id;
  const screens = { board: boardScreen, signin: signInScreen, run: runScreen, shelter: shelterScreen, point: pointScreen };
  main().replaceChildren(...screens[state.screen]().filter(Boolean));
  if (focused) document.getElementById(focused)?.focus({ preventScroll: true });
  drawFoot();
}
const main = () => document.getElementById("main");

const myRuns = () => state.board?.runs.filter((r) => r.volunteer_id === state.me.run?.id) ?? [];
const myFlagged = () => (state.me.run ? myRuns().filter((r) => r.flag) : []);

/** Can any part of this be seen? Anything behind the messages at the top cannot.
    Counting it that way also stops a message flickering when it moves the page. */
function onScreen(node) {
  const box = node?.getBoundingClientRect();
  return Boolean(box) && box.bottom > document.getElementById("alerts").offsetHeight && box.top < innerHeight;
}

/** Bring a run's card into view, just below any message at the top. */
function showRun(id) {
  const card = document.getElementById("run-card-" + id);
  if (!card) return;
  card.style.scrollMarginTop = document.getElementById("alerts").offsetHeight + "px";
  card.scrollIntoView({ block: "start" });
}

function drawNav() {
  // The board, and then either your own dashboard or the way to sign in. Never the other profiles' dashboards.
  const shown = ["board", profile() ?? "signin"];
  document.getElementById("nav").replaceChildren(
    ...shown.map((id) =>
      h("a", { href: "#" + id, "aria-current": state.screen === id ? "page" : null },
        h("span", SCREENS[id], id === "run" && myFlagged().length > 0 && h("span.dot", { role: "img", "aria-label": "needs your attention" })))),
  );
  document.title = (myFlagged().length ? "(!) " : "") + SCREENS[state.screen] + " · Blanket Run";
}

let alertsDrawn = "";
function drawAlerts() {
  // On My run the card itself says this, so only repeat it when the card is out of sight.
  const flagged = myFlagged().filter((r) =>
    state.screen !== "run" || !onScreen(document.querySelector(`#run-card-${r.sk} .change`)));
  const picture = JSON.stringify([state.offline, state.notice, state.busy, flagged]);
  if (picture === alertsDrawn) return; // so screen readers do not hear it twice
  alertsDrawn = picture;
  const { notice } = state;
  document.getElementById("alerts").replaceChildren(
    ...[
      state.offline && state.board &&
        h("div.notice.warn", h("p", `No connection. This is the board as it was at ${time(state.board.now)}.`)),
      flagged.length > 0 &&
        h("div.notice.warn", h("p", "A shelter changed its request while you were on the way."),
          button("See your run", () => {
            if (state.screen !== "run") location.hash = "run";
            else { drawMain(); showRun(flagged[0].sk); drawAlerts(); }
          })),
      notice &&
        h(`div.notice.${notice.kind}`,
          h("p", notice.text, notice.offer &&
            ` Next best: ${notice.offer.label}${notice.offer.quantity < notice.offer.of ? ` out of a bundle of ${notice.offer.of}` : ""}` +
            ` at ${notice.offer.point_name}, for ${notice.offer.shelter_name}.`),
          h("div.row",
            notice.offer && state.screen === "run" &&
              button("Claim this one instead", () => claim(notice.offer.bundle_id, notice.offer.shelter_id, notice.offer.quantity), "main"),
            button("Close", () => { state.notice = null; drawAlerts(); }, "plain"))),
    ].filter(Boolean),
  );
}

function drawFoot() {
  const foot = document.getElementById("foot");
  const credit = Object.keys(state.board.roads).length > 0 &&
    h("p.quiet", "Road distances: OSRM, from map data © OpenStreetMap contributors.");
  if (!state.board.demo_mode) return foot.replaceChildren(...[credit].filter(Boolean));
  // Only the organiser can wipe the data, and is asked for the PIN every time.
  const reset = async () => {
    const who = await signIn("organiser", "/login", { account_id: "organiser", pin: state.form["pin-organiser"] ?? "" });
    if (!who?.ok) return;
    state.confirmReset = false;
    state.form = {};
    const done = await act("/demo/reset", {}, "organiser");
    remember("organiser", null);
    if (done?.ok && profile()) signOut(profile()); // a reset signs everybody out, this tab included
  };
  foot.replaceChildren(...[
    h("p.quiet", "Demo with made-up people and places."),
    credit,
    state.confirmReset
      ? h("div.row",
          textBox("pin-organiser", "Organiser PIN", { type: "password", onkeydown: (e) => { if (e.key === "Enter") reset(); } }),
          button("Wipe everything and start again", reset, "", { id: "reset-go" }),
          button("Keep it", () => { state.confirmReset = false; delete state.form["pin-organiser"]; drawFoot(); }, "plain"))
      : button("Reset sample data", () => { state.confirmReset = true; drawFoot(); }, "plain", { id: "reset" }),
  ].filter(Boolean));
}

// ------------------------------------------------------------- shared pieces

function button(text, work, look = "", extra = {}) {
  return h("button" + (look && "." + look), { type: "button", onclick: work, disabled: state.busy, ...extra }, text);
}

/** A list to choose from. options: [[value, text]] */
function chooser(id, label, options, value, onpick, empty) {
  return h("label", label,
    h("select", { id, disabled: state.busy, onchange: (e) => { const v = e.target.value; e.target.blur(); onpick(v); } },
      empty && h("option", { value: "", selected: !value }, empty),
      options.map(([v, text]) => h("option", { value: v, selected: v === value }, text))));
}

/** A box to type in. What is typed is kept in state.form, so a redraw does not lose it. */
function textBox(id, label, extra = {}) {
  return h("label", { for: id }, label,
    h("input", { id, type: "text", autocomplete: "off", autocapitalize: "words", value: state.form[id] ?? "", disabled: state.busy,
      oninput: (e) => { state.form[id] = e.target.value; }, ...extra }));
}

/** The one way in. You choose which kind of profile you are, and get that profile's form. */
function signInScreen() {
  const { shelters, points } = state.board;
  const as = DASHBOARDS[state.form.as] ? state.form.as : "run";
  const kinds = { run: "Volunteer", shelter: "Shelter", point: "Collection point" };
  const forms = {
    run: () => signInForm("run", {
      title: "Who is carrying?",
      lead: "Sign in to claim a bundle. Your PIN means nobody else can claim, deliver or cancel in your name.",
      join: { path: "/volunteers", offer: "New volunteer? Sign up" },
    }),
    shelter: () => signInForm("shelter", {
      title: "Which shelter are you?", placeLabel: "Your shelter",
      places: shelters.map((x) => [x.sk, `${x.name}, ${x.area}`]),
      lead: "Sign in to say what you need. Only your shelter can change its own numbers.",
      join: {
        path: "/shelters", offer: "New shelter? Sign up", title: "Add your shelter", nameLabel: "Name of the shelter",
        lead: "Give the shelter's name and the part of town it is in. Once it is on the board you say what it needs.",
      },
    }),
    point: () => signInForm("point", {
      title: "Which collection point are you?", placeLabel: "Your collection point",
      places: points.map((x) => [x.sk, `${x.name}, ${x.area}`]),
      lead: "Sign in to add donations. Only your collection point can add to its own stock.",
      join: {
        path: "/points", offer: "New collection point? Sign up", title: "Add your collection point", nameLabel: "Name of the collection point",
        lead: "Give its name and the part of town it is in. Once it is on the board you add what has been donated there.",
      },
    }),
  };
  return [
    h("div.panel",
      h("h1", "Sign in"),
      h("p", "Volunteers, shelters and collection points each have their own dashboard. You see only yours."),
      h("div.row", { role: "group", "aria-label": "Who are you?" },
        Object.entries(kinds).map(([key, name]) =>
          button(name, () => { state.form.as = key; state.notice = null; draw(); }, "", { id: "as-" + key, "aria-pressed": String(key === as) })))),
    forms[as](),
  ];
}

/** The form for one kind of profile, to sign in or to sign up. A volunteer types a name.
    A shelter or collection point is chosen from `places` to sign in, and to sign up gives
    its name and its part of town. `join` says where a sign-up is sent and how to word it. */
function signInForm(key, { title, lead, places, placeLabel, join }) {
  const { demo, join_code_needed: needsCode } = state.board;
  const areas = state.board.areas ?? [];
  const canJoin = !places || areas.length > 0;
  const nobodyYet = places?.length === 0 && canJoin; // nothing to sign in to, so go straight to signing up
  const joining = canJoin && (nobodyYet || Boolean(state.form["joining-" + key]));
  const place = places && (places.some(([id]) => id === state.form["place-" + key]) ? state.form["place-" + key] : places[0]?.[0]);
  const area = areas.includes(state.form["area-" + key]) ? state.form["area-" + key] : areas[0];
  const send = () => {
    const pin = state.form["pin-" + key] ?? "";
    const name = state.form["name-" + key] ?? "";
    if (joining) return signIn(key, join.path, { name, pin, ...(places && { area }), join_code: state.form["code-" + key] ?? "" });
    return signIn(key, "/login", places ? { account_id: place, pin } : { name, pin });
  };
  const onkeydown = (e) => { if (e.key === "Enter") send(); };
  const adding = joining && places; // a new place, as against a new volunteer
  return h("section.panel.signin",
    h("h2", adding ? join.title : title),
    h("p", adding ? join.lead : lead),
    places && !joining
      ? chooser("place-" + key, placeLabel, places, place, (v) => { state.form["place-" + key] = v; drawMain(); })
      : textBox("name-" + key, adding ? join.nameLabel : "Your name", { maxlength: adding ? 40 : 30, onkeydown }),
    adding && chooser("area-" + key, "Part of town", areas.map((a) => [a, a]), area, (v) => { state.form["area-" + key] = v; drawMain(); }),
    textBox("pin-" + key, joining ? "Choose a PIN of 4 to 12 digits" : "PIN",
      { type: "password", inputmode: "numeric", maxlength: 12, autocapitalize: "off", onkeydown }),
    joining && needsCode && textBox("code-" + key, "Join code from the organiser", { autocapitalize: "off", onkeydown }),
    h("div.row",
      button(joining ? "Sign up" : "Sign in", send, "main", { id: "signin-" + key }),
      canJoin && !nobodyYet && button(joining ? "I already have a PIN" : join.offer,
        () => { state.form["joining-" + key] = !joining; state.notice = null; draw(); }, "plain", { id: "join-" + key })),
    demo && !adding && h("p.quiet", places
      ? `Demo: the PIN for every sample place is ${demo.pin}.`
      : `Demo: sign in as ${demo.volunteers.join(", ")}. The PIN for every sample person is ${demo.pin}.`));
}

const signedIn = (key) => h("p.quiet", `Signed in as ${state.me[key].name}. `,
  button("Sign out", () => { state.notice = null; signOut(key); draw(); }, "plain", { id: "signout-" + key }));

/** A whole-number box with minus and plus. Redraws so hints beside it stay right. */
function numberBox(id, label, fallback, { min, max, step = 1 }) {
  const value = state.form[id] ?? fallback;
  const set = (v) => { state.form[id] = v; drawMain(); };
  const move = (by) => set(Math.min(max, Math.max(min, (Number(value) || 0) + by)));
  return h("label", { for: id }, label,
    h("div.stepper",
      button("−", () => move(-step), "", { "aria-label": `${step} fewer`, id: id + "-less" }),
      h("input", { id, type: "number", inputmode: "numeric", min, max, step: 1, value, disabled: state.busy, oninput: (e) => set(e.target.value) }),
      button("+", () => move(step), "", { "aria-label": `${step} more`, id: id + "-more" })));
}
const whole = (value, min, max) => /^\d+$/.test(String(value)) && Number(value) >= min && Number(value) <= max;

/** Bundles that are alike, shown as one line: same place, same thing, same number. */
function alike(bundles) {
  const groups = new Map();
  for (const b of bundles) {
    const key = [b.point_id, b.item, b.size, b.quantity].join("|");
    groups.set(key, [...(groups.get(key) || []), b]);
  }
  return [...groups.values()].sort((a, b) =>
    a[0].item.localeCompare(b[0].item) || a[0].size.localeCompare(b[0].size) || b[0].quantity - a[0].quantity);
}
const ready = () => state.board.bundles.filter((b) => b.status === "available");
const onTheWay = (need) =>
  state.board.runs.filter((r) => r.need === need.sk).reduce((sum, r) => sum + r.quantity, 0);

const tag = (id) => h("span.tag", { title: "Written on the bundle's label" }, "Tag " + id);

// ------------------------------------------------------------- screen: Board

function boardScreen() {
  const { points, shelters, runs, events } = state.board;
  return [
    h("div.panel",
      h("h1", "Warm things, carried to where they are needed tonight"),
      h("p", "Donated blankets and jackets wait at collection points. Shelters say what they need. Volunteers claim a bundle and carry it over."),
      state.board.demo_mode && !state.board.demo &&
        h("p.quiet", "The sample night has not been loaded. The organiser can load it with Reset sample data at the bottom of this page."),
      h("div.roles",
        [["run", "I can carry a bundle", "Claim one and take it to a shelter"],
         ["shelter", "I run a shelter", "Say what you need, or change it"],
         ["point", "I have donations", "Add them at a collection point"]]
          .filter(([key]) => !profile() || key === profile()) // signed in: only your own way in
          .map(([key, title, what]) => h("a", { href: "#" + key }, h("b", title), h("span.quiet", what))))),
    stockSum(),
    h("div.columns.three",
      h("section.panel", h("h2", "Ready to collect"),
        points.length === 0 && h("div.place", h("p.quiet", "No collection points yet.")),
        points.map((p) => {
          const groups = alike(ready().filter((b) => b.point_id === p.sk));
          return h("div.place", h("header", h("h3", p.name), h("span.quiet", p.area)),
            groups.length
              ? h("ul.lines", groups.map((g) => h("li", h("div.split",
                  h("span", sentence(kind(g[0].item, g[0].size))),
                  h("b.number", g.length === 1 ? `1 bundle of ${g[0].quantity}` : `${g.length} bundles of ${g[0].quantity}`)))))
              : h("p.quiet", "Nothing in stock here."));
        })),
      h("section.panel", h("h2", "What shelters need"),
        shelters.length === 0 && h("div.place", h("p.quiet", "No shelters yet.")),
        shelters.map(shelterNeeds)),
      h("section.panel", h("h2", "On the road"),
        h("div.place", runs.length
          ? h("ul.lines", byRider(runs).map((theirs) => {
              // Each rider is named once. Bundles making the same trip are added up into one line.
              const trips = sameTrip(theirs);
              const changed = (trip) => trip[0].flag && h("span.quiet", "The shelter needs less now. Waiting for the volunteer to choose.");
              return h("li",
                h("div.split", h("b", theirs[0].volunteer_name),
                  h("span.quiet", trips.length === 1 ? tripStatus(trips[0]) : `${theirs.length} bundles`)),
                trips.length === 1
                  ? [h("span", tripText(trips[0])), changed(trips[0])]
                  : h("ul.trips", trips.map((trip) =>
                      h("li", h("span", tripText(trip)), h("span.quiet", sentence(tripStatus(trip))), changed(trip)))));
            }))
          : h("p.quiet", "Nobody is carrying anything right now.")),
        h("h2", "Latest"),
        h("div.place", events.length
          ? h("ul.lines", events.slice(0, 8).map((e) => h("li", h("span", h("b", e.who), " ", e.text), h("span.quiet.number", time(e.at)))))
          : h("p.quiet", "Nothing has happened yet.")))),
  ];
}

/** Runs gathered by who is carrying them, in the order given: [[run, run], [run]]. */
function byRider(runs) {
  const riders = new Map();
  for (const r of runs) riders.set(r.volunteer_id, [...(riders.get(r.volunteer_id) || []), r]);
  return [...riders.values()];
}

/** One rider's runs, gathered where they are the same trip: same thing, same places, same stage. */
function sameTrip(runs) {
  const trips = new Map();
  for (const r of runs) {
    const key = [r.status, r.item, r.size, r.point_id, r.shelter_id, r.from_shelter_id, Boolean(r.flag)].join("|");
    trips.set(key, [...(trips.get(key) || []), r]);
  }
  return [...trips.values()];
}

function tripText(trip) {
  const [r] = trip;
  const total = trip.reduce((sum, x) => sum + x.quantity, 0);
  const what = sentence(count(total, r.item, r.size)) + (trip.length > 1 ? ` in ${trip.length} bundles` : "");
  return r.status === "returning"
    ? `${what} left over from ${shelter(r.from_shelter_id).name}, still with the volunteer`
    : `${what} from ${point(r.point_id).name} to ${shelter(r.shelter_id).name}`;
}

function tripStatus(trip) {
  const [r] = trip;
  if (r.status === "claimed") return `must pick up by ${time(Math.min(...trip.map((x) => x.expires_at)))}`; // the first to run out
  if (r.status === "returning") return "left over";
  const times = trip.map((x) => x.picked_up_at).filter(Boolean);
  if (!times.length) return "picked up";
  const [first, last] = [time(Math.min(...times)), time(Math.max(...times))];
  return first === last ? `picked up at ${first}` : `picked up from ${first} to ${last}`;
}

function stockSum() {
  const t = state.board.totals;
  const part = (n, label, colour) => h("div", { style: `--k: var(--${colour})` }, h("b.number", String(n)), h("span", label));
  return h("section.sum", { "aria-label": "Stock count" },
    h("div.equation",
      part(t.donated, "donated", "ink"), h("i", "="),
      part(t.in_stock, "in stock", "stock"), h("i", "+"),
      part(t.on_the_road, "on the road", "road"), h("i", "+"),
      part(t.delivered, "delivered", "done")),
    h("div.blanket", { "aria-hidden": "true" },
      h("div.fill-stock", { style: `flex: ${t.in_stock} 0 0` }),
      h("div.fill-road", { style: `flex: ${t.on_the_road} 0 0` }),
      h("div.fill-done", { style: `flex: ${t.delivered} 0 0` })),
    t.holds ? h("p.verdict", "Every item is accounted for.")
      : t.holds === null ? h("p.verdict", "Counting again: a lot is moving right now.")
      : h("p.verdict.bad", `These do not add up: ${t.in_stock + t.on_the_road + t.delivered} counted, ${t.donated} donated. Please tell the organisers.`));
}

function needSummary(n) {
  const coming = onTheWay(n);
  return `${n.needed} wanted, ${n.delivered} delivered, ${coming} on the way`;
}

function shelterNeeds(s) {
  const needs = state.board.needs.filter((n) => n.shelter_id === s.sk);
  return h("div.place", h("header", h("h3", s.name), h("span.quiet", s.area)),
    needs.length
      ? h("ul.lines", needs.map((n) => h("li",
          h("div.split", h("span", sentence(kind(n.item, n.size))), needStatus(n)),
          needBar(n),
          h("span.quiet.number", needSummary(n)))))
      : h("p.quiet", "No requests yet."));
}

function needStatus(n) {
  if (n.still_needed > 0) return h("b.number", `${n.still_needed} more needed`);
  if (n.still_needed === 0) return h("span", "Covered");
  return h("b.number", onTheWay(n) ? `${-n.still_needed} too many coming` : `${-n.still_needed} more than asked`);
}

function needBar(n) {
  return h("div.bar", { "aria-hidden": "true" },
    h("div.fill-done", { style: `flex: ${n.delivered} 0 0` }),
    h("div.fill-road", { style: `flex: ${onTheWay(n)} 0 0` }),
    h("div", { style: `flex: ${Math.max(0, n.still_needed)} 0 0` }));
}

// ------------------------------------------------------------ screen: My run

/* The page always says how many it means to take. If the bundle or the need changed
   since the screen was drawn, the API refuses and does not guess. */
async function claim(bundle_id, shelter_id, quantity) {
  const result = await act("/runs", { bundle_id, shelter_id, quantity }, "run");
  if (result?.ok || result?.error === "ALREADY_YOURS") showRun(result.run_id);
}

function runScreen() {
  const me = state.me.run;
  const runs = myRuns();
  return [
    h("div.panel",
      h("h1", runs.length ? `Your run, ${me.name}` : `Choose a bundle, ${me.name}`),
      signedIn("run")),
    ...runs.map(runCard),
    h("section.panel",
      runs.length > 0 && h("h2", "Carry another bundle"),
      h("p.quiet", `A claim holds the bundle for ${state.board.claim_minutes} minutes. If you have not picked it up by then, someone else can take it.`),
      state.board.points.map((p) => claimList(p, me))),
  ];
}

function claimList(p, me) {
  const groups = alike(ready().filter((b) => b.point_id === p.sk));
  if (!groups.length) return null;
  return h("div.place", h("header", h("h3", p.name), h("span.quiet", p.area)),
    h("ul.lines", groups.map((group) => {
      const b = group[0];
      const id = ["to", p.sk, b.item, b.size, b.quantity].join("-");
      // Shelters that can take the whole bundle come first, then the nearest. A shelter
      // that needs fewer gets only that many, and the rest of the bundle stays in stock.
      const places = state.board.needs.filter((n) => n.item === b.item && n.size === b.size && n.still_needed > 0)
        .map((n) => ({ ...n, place: shelter(n.shelter_id), ...far(p, shelter(n.shelter_id)), take: Math.min(b.quantity, n.still_needed) }))
        .sort((x, y) => y.take - x.take || x.km - y.km);
      const chosen = places.find((n) => n.shelter_id === state.form[id]) || places[0];
      const part = chosen && chosen.take < b.quantity;
      return h("li", h("div.pick",
        h("div", h("b", sentence(count(b.quantity, b.item, b.size))),
          h("div.row", tag(b.sk), group.length > 1 && h("span.quiet", `${group.length - 1} more like this`)),
          chosen && h("p.quiet", `${chosen.place.name} needs ${chosen.still_needed} more.` +
            (part ? ` Take ${chosen.take} and leave the other ${b.quantity - chosen.take} here.` : ""))),
        chosen
          ? chooser(id, "Take it to", places.map((n) => [n.shelter_id,
              `${n.place.name}, ${n.text}` + (n.take < b.quantity ? `, needs only ${n.take}` : "")]),
              chosen.shelter_id, (v) => { state.form[id] = v; drawMain(); })
          : h("p.quiet", "No shelter needs these right now."),
        chosen && button(part ? `Claim ${chosen.take} of ${b.quantity}` : "Claim", () => claim(b.sk, chosen.shelter_id, chosen.take), "main", {
          disabled: state.busy || !me, id: "claim-" + id,
          "aria-label": `Claim ${count(chosen.take, b.item, b.size)} at ${p.name}`,
        })));
    })));
}

const sendFor = (r) => (what, extra = {}) =>
  act(`/runs/${r.sk}/${what}`, { version: r.version, ...extra }, "run");

function runCard(r) {
  if (r.status === "returning") return leftoverCard(r);
  const from = point(r.point_id), to = shelter(r.shelter_id);
  const picked = r.status === "picked_up";
  const minutes = Math.max(0, Math.ceil((r.expires_at - state.board.now) / 60));
  const send = sendFor(r);
  const boxId = "hand-" + r.sk;
  // If the shelter now wants only some of this load, start the box at that number.
  const wanted = r.flag && r.flag.too_many < r.quantity ? r.quantity - r.flag.too_many : r.quantity;
  const handed = state.form[boxId] ?? wanted;
  const fine = whole(handed, 1, r.quantity);
  const deliver = async () => {
    const result = await send("deliver", { quantity: Number(handed) });
    if (result?.left_over_run_id) showRun(result.left_over_run_id);
  };
  return h("section.run", { id: "run-card-" + r.sk },
    h("div.split", h("h2", sentence(count(r.quantity, r.item, r.size))), tag(r.bundle_id)),
    h("ol.steps", { style: "list-style: none; margin: 0; padding: 0" },
      h("li.past", picked ? {} : { "aria-current": "step" }, "Claimed"),
      h(picked ? "li.past" : "li", picked ? { "aria-current": "step" } : {}, "Picked up"),
      h("li", "Delivered")),
    r.flag && changeOfPlan(r, to, send),
    h("div.route",
      h("div", h("p.quiet", "Collect from"), h("h3", from.name), h("p", from.area)),
      h("div", h("p.quiet", `Take to, ${far(from, to).text} from the collection point`), h("h3", to.name), h("p", to.area))),
    picked
      ? h("div.panel",
          h("div.row",
            numberBox(boxId, "How many did you hand over?", wanted, { min: 1, max: r.quantity }),
            button("Mark delivered", deliver, "main", { disabled: state.busy || !fine, id: "deliver-" + r.sk })),
          !fine ? h("p.quiet", `Enter a number from 1 to ${r.quantity}.`)
            : Number(handed) < r.quantity && h("p.quiet", `You will still have the other ${r.quantity - handed}. Next you can take ${r.quantity - handed === 1 ? "it" : "them"} to another shelter, or back to ${from.name}.`),
          h("div", button(`I brought it all back to ${from.name}`, () => send("cancel"), "plain", { id: "back-" + r.sk })))
      : h("div.panel",
          h("p", `Pick it up by ${time(r.expires_at)}, ${minutes} ${minutes === 1 ? "minute" : "minutes"} from now.`),
          r.left_tag && h("p", `Take ${r.quantity} out of the bundle tagged ${r.bundle_id}. Leave the other ${r.left_quantity} there and write ${r.left_tag} on them.`),
          h("div.row",
            button("I have picked it up", () => send("pickup"), "main", { id: "pickup-" + r.sk }),
            button("Give up this claim", () => send("cancel"), "plain", { id: "giveup-" + r.sk }))));
}

/** What is left after a delivery. It is still with the volunteer, so it is not in stock. */
function leftoverCard(r) {
  const from = point(r.point_id), last = shelter(r.from_shelter_id);
  const send = sendFor(r);
  const { offer } = r;
  const them = r.quantity === 1 ? "it" : "them";
  const onward = async () => {
    const result = await send("reroute", { shelter_id: offer.shelter_id, quantity: offer.quantity });
    if (result?.ok) showRun(result.moved_run_id);
  };
  return h("section.run", { id: "run-card-" + r.sk },
    h("div.split", h("h2", `${sentence(count(r.quantity, r.item, r.size))} left over`), tag(r.bundle_id)),
    h("p", `${last.name} did not take ${r.quantity === 1 ? "this" : "these"}, so you still have ${them}. ` +
      `${r.quantity === 1 ? "It counts" : "They count"} as on the road until you hand ${them} in.`),
    h("div.panel",
      offer
        ? [h("p", h("b", offer.shelter_name), ` in ${offer.area} still needs ${offer.still_needed}. It is ${offer.km} km ${how(offer.by_road)} from ${last.name}.`),
           h("div.row", button(offer.quantity < r.quantity ? `Take ${offer.quantity} to ${offer.shelter_name}` : `Take ${them} to ${offer.shelter_name}`,
             onward, "main", { id: "onward-" + r.sk }))]
        : h("p.quiet", `No other shelter needs ${kind(r.item, r.size)} right now.`),
      h("p.quiet", `${offer ? "Or take" : "Take"} ${them} back to ${from.name} and write ${r.bundle_id} on the label.`),
      h("div", button(`I brought ${them} back to ${from.name}`, () => send("cancel"), offer ? "plain" : "main", { id: "return-" + r.sk }))));
}

function changeOfPlan(r, to, send) {
  const need = byId(state.board.needs, r.need);
  const { offer, too_many } = r.flag;
  const what = kind(r.item, r.size);
  const keep = r.quantity - too_many; // how many the first shelter still wants from this load
  const nowhere = too_many - (offer ? offer.quantity : 0); // spare, and nobody else needs them yet
  const move = async () => {
    const result = await send("reroute", { shelter_id: offer.shelter_id, quantity: offer.quantity });
    if (result?.ok) showRun(result.moved_run_id);
  };
  return h("div.change", { role: "alert" },
    h("h3", "Change of plan"),
    h("p", `${to.name} now wants ${count(need.needed, r.item, r.size)}` +
      (need.previous_needed > need.needed ? ` instead of ${need.previous_needed}` : "") +
      `. ${too_many === r.quantity ? "Your bundle is" : `${too_many} of your ${r.quantity} ${too_many === 1 ? "is" : "are"}`} no longer needed there.`),
    offer
      ? [h("p", h("b", offer.shelter_name), ` in ${offer.area} still needs ${offer.still_needed}. It is ${offer.km} km ${how(offer.by_road)} from ${to.name}.`),
         offer.quantity < r.quantity && h("p", `Take ${offer.quantity} there.` +
           (keep ? ` The other ${keep} still ${keep === 1 ? "goes" : "go"} to ${to.name}.` : "") +
           (nowhere > 0 ? ` Nobody needs the last ${nowhere} yet.` : "")),
         h("div.row", button(offer.quantity < r.quantity ? `Take ${offer.quantity} to ${offer.shelter_name}` : `Go to ${offer.shelter_name} instead`,
           move, "main", { id: "reroute-" + r.sk }))]
      : h("p", `No other shelter needs ${what} right now. ` +
          (keep ? `${to.name} still wants ${keep} of them. ` : "") +
          (r.status === "picked_up" ? "Hand over what they will take, and bring the rest back."
            : keep ? `You can still go: hand over ${keep} and bring the rest back.` : "You can give up this claim.")));
}

/** For a sign-in whose shelter or collection point is no longer on the board. */
const gone = (key) => h("div.panel", h("h1", "This place is no longer on the board"), signedIn(key));

// ----------------------------------------------------------- screen: Shelter

function shelterScreen() {
  const { needs, catalogue } = state.board;
  const s = shelter(state.me.shelter.id);
  if (!s) return [gone("shelter")];
  const heading = h("div.panel",
    h("h1", s.name),
    signedIn("shelter"),
    h("p", "Keep these numbers right and volunteers will follow them. If you need less, lower the total: anyone already on the way is sent somewhere else."));

  const mine = needs.filter((n) => n.shelter_id === s.sk);
  const kinds = Object.entries(catalogue).flatMap(([item, c]) => c.sizes.map((size) => [item, size]));
  const unasked = kinds.filter(([item, size]) => !mine.some((n) => n.item === item && n.size === size));
  const save = async (item, size, needed, id) => {
    const result = await act("/needs", { item, size, needed }, "shelter");
    if (!result?.ok) return;
    delete state.form[id];
    const names = result.flagged.map((f) => f.volunteer_name);
    if (names.length) state.notice = { kind: "yes", text: `Saved. ${names.join(" and ")} will be told, because more is on the way than you need now.` };
    draw();
  };

  const newKey = unasked.some((k) => k.join("|") === state.form.newKind) ? state.form.newKind : unasked[0]?.join("|");
  return [
    heading,
    h("section.panel", h("h2", "What you have asked for"),
      mine.length ? mine.map((n) => needEditor(n, save)) : h("p.quiet", "Nothing yet. Add your first request below.")),
    newKey && h("section.panel", h("h2", "Ask for something else"),
      h("div.place", h("div.row",
        chooser("new-kind", "Item", unasked.map(([item, size]) => [`${item}|${size}`, sentence(kind(item, size))]), newKey,
          (v) => { state.form.newKind = v; drawMain(); }),
        numberBox("new-need", "How many", 5, { min: 1, max: 1000, step: 5 }),
        button("Ask", () => save(...newKey.split("|"), Number(state.form["new-need"] ?? 5), "new-need"), "main",
          { id: "ask", disabled: state.busy || !whole(state.form["new-need"] ?? 5, 1, 1000) })))),
  ];
}

function needEditor(n, save) {
  const id = "need-" + n.sk;
  const typed = state.form[id] ?? n.needed;
  const ok = whole(typed, n.delivered, 1000);
  const changed = String(typed) !== String(n.needed);
  const coming = onTheWay(n);
  const extra = n.delivered + coming - Number(typed);
  return h("div.place",
    h("div.split", h("h3", sentence(kind(n.item, n.size))), needStatus(n)),
    needBar(n),
    h("p.quiet.number", needSummary(n)),
    h("div.row",
      numberBox(id, "Total you want, including delivered", n.needed, { min: n.delivered, max: 1000, step: 5 }),
      button("Save", () => save(n.item, n.size, Number(typed), id), "main", { id: "save-" + n.sk, disabled: state.busy || !changed || !ok })),
    !ok ? h("p.quiet", n.delivered ? `Enter ${n.delivered} or more. ${n.delivered} have already arrived.` : "Enter a whole number, up to 1000.")
      : changed && coming > 0 && extra > 0 && h("p.quiet", `${coming} are on the way, so ${Math.min(extra, coming)} will be sent elsewhere.`));
}

/** Runs listed under the rider carrying them, one line for each, since each bundle has its own tag. */
function riderList(runs, line) {
  return h("ul.lines", byRider(runs).map((theirs) => h("li",
    h("div.split", h("b", theirs[0].volunteer_name), theirs.length > 1 && h("span.quiet", `${theirs.length} bundles`)),
    h("ul.trips", theirs.map((r) => h("li", line(r)))))));
}

// -------------------------------------------------- screen: Collection point

function pointScreen() {
  const { catalogue, bundle_size: five, max_donation: most, runs } = state.board;
  const p = point(state.me.point.id);
  if (!p) return [gone("point")];
  const heading = h("div.panel", h("h1", p.name), signedIn("point"));

  const kinds = Object.entries(catalogue).flatMap(([item, c]) => c.sizes.map((size) => `${item}|${size}`));
  const chosen = state.form.giveKind || kinds[0];
  const [item, size] = chosen.split("|");
  const typed = state.form.give ?? 10;
  const ok = whole(typed, 1, most);
  const full = Math.floor(typed / five), rest = typed % five;
  const packs = [full && `${full} ${full === 1 ? "bundle" : "bundles"} of ${five}`, rest && `1 bundle of ${rest}`].filter(Boolean).join(" and ");
  const add = async () => {
    const result = await act("/donations", { item, size, quantity: Number(typed) }, "point");
    if (!result?.ok) return;
    delete state.form.give;
    state.notice = { kind: "yes", text: `${sentence(result.message)} Write these tags on them: ${result.bundle_ids.join(", ")}.` };
    draw();
  };

  const here = ready().filter((b) => b.point_id === p.sk);
  const waiting = runs.filter((r) => r.point_id === p.sk && r.status === "claimed");
  const comingBack = runs.filter((r) => r.point_id === p.sk && r.status === "returning");
  return [
    heading,
    h("section.panel", h("h2", "Add a donation"),
      h("div.place",
        h("div.row",
          chooser("give-kind", "Item", kinds.map((k) => [k, sentence(kind(...k.split("|")))]), chosen, (v) => { state.form.giveKind = v; drawMain(); }),
          numberBox("give", "How many", 10, { min: 1, max: most, step: 5 }),
          button("Add to stock", add, "main", { id: "add", disabled: state.busy || !ok })),
        h("p.quiet", ok ? `Pack them as ${packs}, so one person can carry each.` : `Enter a whole number from 1 to ${most}.`))),
    h("div.columns",
      h("section.panel", h("h2", "Hand over to"),
        h("div.place", waiting.length
          ? riderList(waiting, (r) => [
              h("div.split", h("span", `${sentence(count(r.quantity, r.item, r.size))}, coming before ${time(r.expires_at)}`), tag(r.bundle_id)),
              r.left_tag && h("span.quiet", `Only ${r.quantity} out of this bundle. Write ${r.left_tag} on the other ${r.left_quantity} and keep them.`)])
          : h("p.quiet", "No volunteer is on the way to you right now.")),
        comingBack.length > 0 && [h("h2", "May come back"),
          h("div.place", riderList(comingBack, (r) =>
            h("div.split", h("span", `${sentence(count(r.quantity, r.item, r.size))} left over from a delivery`), tag(r.bundle_id))))]),
      h("section.panel", h("h2", "In stock here"),
        h("div.place", here.length
          ? h("ul.lines", alike(here).map((g) => h("li", h("div.split", h("span", sentence(kind(g[0].item, g[0].size))),
              h("b.number", `${g.length} × ${g[0].quantity}`)), h("div.row", g.map((b) => tag(b.sk))))))
          : h("p.quiet", "Nothing in stock. Add a donation above."))),
    ),
    h("section.panel", h("h2", "Check the count"),
      h("p.quiet", "The board adds up what is live right now. This goes back through every donation and every bundle since the start and adds them all again."),
      h("div", button("Recount every record", () => act("/recount", {}, "point"), "", { id: "recount" }))),
  ];
}

// -------------------------------------------------------------------- start

function openScreen() {
  const wanted = location.hash.slice(1);
  if (wanted === "main") return; // the skip link
  state.screen = allowed(wanted);
  state.notice = null;
  if (profile() && DASHBOARDS[wanted] && wanted !== state.screen) {
    state.notice = { kind: "no", text: `You are signed in as ${state.me[profile()].name}. Sign out first to use another profile.` };
  }
  if (wanted && wanted !== state.screen) history.replaceState(null, "", "#" + state.screen);
  draw();
  scrollTo(0, 0);
}
// A tab from before profiles were kept apart may hold more than one sign-in. Keep the first.
Object.keys(DASHBOARDS).filter((key) => state.me[key]).slice(1).forEach((key) => remember(key, null));
addEventListener("hashchange", openScreen);
addEventListener("scroll", () => { if (state.board) drawAlerts(); }, { passive: true });
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
setInterval(() => { if (!document.hidden && !state.busy) refresh(); }, REFRESH_MS);
openScreen();
refresh({ force: true });
