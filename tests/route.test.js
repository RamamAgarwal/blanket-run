"use strict";

/* Tests for frontend/route.js: the order a volunteer visits their stops in.
   Run them with:  node --test tests/route.test.js   (Node 18 or newer, nothing to install)
   pytest runs them too, through tests/test_route.py. */

const { test } = require("node:test");
const assert = require("node:assert/strict");
const R = require("../frontend/route.js");

// ---------------------------------------------------------------- helpers

/** A flat town. Each place is [x, y] in km, and `start` is where the volunteer is. */
const town = (spots, start) => (from, to) => {
  const a = from === R.START ? start : spots[from], b = spots[to];
  return a && b ? Math.hypot(a[0] - b[0], a[1] - b[1]) : NaN;
};
const claimed = (sk, point_id, shelter_id, more = {}) =>
  ({ sk, status: "claimed", point_id, shelter_id, item: "blanket", size: "single", quantity: 5, expires_at: 5000, ...more });
const carrying = (sk, point_id, shelter_id, more = {}) => ({ ...claimed(sk, point_id, shelter_id, more), status: "picked_up" });
const leftover = (sk, point_id, from_shelter_id, more = {}) =>
  ({ sk, status: "returning", point_id, from_shelter_id, item: "blanket", size: "single", quantity: 2, ...more });
const places = (planned) => planned.order.map((stop) => stop.place);
const tasks = (planned) => planned.order.map((stop) => stop.place + ":" + stop.tasks.map((t) => `${t.task} ${t.quantity} ${t.run.sk}`).join("+"));

/** The same numbers every time, so a failure can be run again. */
function dice(seed) {
  return () => {
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** What must be true of any order, however it was found. */
function checkOrder(planned, runs) {
  const seen = places(planned);
  const wanted = new Set(runs.flatMap((run) => R.stopsFor(run).stops.map((s) => s.place)));
  assert.equal(new Set(seen).size, seen.length, "no place is visited twice");
  assert.deepEqual([...seen].sort(), [...wanted].sort(), "every place with something to do is visited, and no other");
  for (const run of runs) {
    const stops = R.stopsFor(run).stops;
    for (let i = 1; i < stops.length; i++) {
      assert.ok(seen.indexOf(stops[i - 1].place) < seen.indexOf(stops[i].place), `${run.sk} is collected before it is delivered`);
    }
  }
  const done = planned.order.flatMap((stop) => stop.tasks);
  assert.equal(done.length, runs.reduce((sum, run) => sum + R.stopsFor(run).stops.length, 0), "every task appears once");
  planned.order.forEach((stop, i) => {
    assert.equal(stop.from, i === 0 ? R.START : planned.order[i - 1].place, "each leg starts where the last one ended");
  });
  const tenths = planned.order.reduce((sum, stop) => sum + Math.round(stop.km * 10), 0);
  assert.equal(planned.total, tenths / 10, "the legs add up to the total");
}

/** The shortest total by trying every order that keeps collect before deliver. Slow and plain. */
function shortestByTryingAll(runs, km) {
  const before = new Map();
  for (const run of runs) {
    const stops = R.stopsFor(run).stops;
    stops.forEach((s, i) => {
      if (!before.has(s.place)) before.set(s.place, new Set());
      if (i > 0) before.get(s.place).add(stops[i - 1].place);
    });
  }
  const all = [...before.keys()];
  const leg = (from, to) => Math.round(km(from, to) * 10);
  let best = all.length ? Infinity : 0;
  const walk = (at, been, soFar) => {
    if (soFar >= best) return;
    if (been.size === all.length) { best = soFar; return; }
    for (const next of all) {
      if (been.has(next) || [...before.get(next)].some((p) => !been.has(p))) continue;
      been.add(next);
      walk(next, been, soFar + leg(at, next));
      been.delete(next);
    }
  };
  walk(R.START, new Set(), 0);
  return best === Infinity ? null : best / 10;
}

// ------------------------------------------------- what one run asks next

test("a claim is collected at its collection point, then delivered to its shelter", () => {
  const run = claimed("r1", "point-a", "shelter-a");
  const { stops, undecided } = R.stopsFor(run);
  assert.equal(undecided, null);
  assert.deepEqual(stops.map((s) => [s.place, s.task, s.quantity]), [["point-a", "collect", 5], ["shelter-a", "deliver", 5]]);
  assert.equal(stops[0].run, run);
});

test("a bundle already picked up only has its delivery left", () => {
  const { stops } = R.stopsFor(carrying("r1", "point-a", "shelter-a"));
  assert.deepEqual(stops.map((s) => [s.place, s.task, s.quantity]), [["shelter-a", "deliver", 5]]);
});

test("leftovers nobody else needs go back to the collection point they came from", () => {
  const { stops, undecided } = R.stopsFor(leftover("r1", "point-a", "shelter-a"));
  assert.equal(undecided, null);
  assert.deepEqual(stops.map((s) => [s.place, s.task, s.quantity]), [["point-a", "return", 2]]);
});

test("leftovers another shelter could take wait for the volunteer to choose", () => {
  const offer = { shelter_id: "shelter-b", quantity: 2 };
  assert.deepEqual(R.stopsFor(leftover("r1", "point-a", "shelter-a", { offer })), { stops: [], undecided: "leftover" });
});

test("a change of plan with another shelter on offer waits for the volunteer to choose", () => {
  const flag = { too_many: 5, offer: { shelter_id: "shelter-b", quantity: 5 } };
  assert.deepEqual(R.stopsFor(claimed("r1", "point-a", "shelter-a", { flag })), { stops: [], undecided: "change" });
  assert.deepEqual(R.stopsFor(carrying("r1", "point-a", "shelter-a", { flag })), { stops: [], undecided: "change" });
  const part = { too_many: 2, offer: { shelter_id: "shelter-b", quantity: 2 } };
  assert.equal(R.stopsFor(claimed("r1", "point-a", "shelter-a", { flag: part })).undecided, "change");
});

test("when the shelter wants fewer and nobody else wants the rest, it still gets what it wants", () => {
  const flag = { too_many: 2, offer: null };
  assert.deepEqual(R.stopsFor(claimed("r1", "point-a", "shelter-a", { flag })).stops.map((s) => [s.place, s.task, s.quantity]),
    [["point-a", "collect", 5], ["shelter-a", "deliver", 3]]);
  assert.deepEqual(R.stopsFor(carrying("r1", "point-a", "shelter-a", { flag })).stops.map((s) => [s.place, s.task, s.quantity]),
    [["shelter-a", "deliver", 3]]);
});

test("when nobody wants any of it, a claim is given up and a load in hand goes back", () => {
  const flag = { too_many: 5, offer: null };
  assert.deepEqual(R.stopsFor(claimed("r1", "point-a", "shelter-a", { flag })), { stops: [], undecided: "give-up" });
  assert.deepEqual(R.stopsFor(carrying("r1", "point-a", "shelter-a", { flag })).stops.map((s) => [s.place, s.task, s.quantity]),
    [["point-a", "return", 5]]);
  // More spare than there is: the same as nobody wanting it.
  assert.equal(R.stopsFor(claimed("r1", "point-a", "shelter-a", { flag: { too_many: 9, offer: null } })).undecided, "give-up");
});

test("a run the page does not understand gets no stops instead of a wrong one", () => {
  for (const status of ["delivered", "cancelled", "expired", "", undefined, null, 7]) {
    assert.deepEqual(R.stopsFor(claimed("r1", "point-a", "shelter-a", { status })), { stops: [], undecided: "unknown" }, String(status));
  }
  assert.equal(R.stopsFor(null).undecided, "unknown");
  assert.equal(R.stopsFor(undefined).undecided, "unknown");
  assert.equal(R.stopsFor({}).undecided, "unknown");
  assert.equal(R.stopsFor(claimed("r1", undefined, "shelter-a")).undecided, "unknown");
  assert.equal(R.stopsFor(claimed("r1", "point-a", "")).undecided, "unknown");
  assert.equal(R.stopsFor(carrying("r1", "point-a", null)).undecided, "unknown");
  assert.equal(R.stopsFor(leftover("r1", 12, "shelter-a")).undecided, "unknown");
});

// ---------------------------------------------------------------- the order

test("with nothing to carry there is an empty order and no distance", () => {
  assert.deepEqual(R.plan([], () => 1), { order: [], total: 0, exact: true, undecided: [] });
});

test("one delivery is one stop, measured from where the volunteer is", () => {
  const km = town({ "shelter-a": [3, 4] }, [0, 0]);
  const planned = R.plan([carrying("r1", "point-a", "shelter-a")], km);
  assert.deepEqual(tasks(planned), ["shelter-a:deliver 5 r1"]);
  assert.equal(planned.order[0].km, 5);
  assert.equal(planned.order[0].from, R.START);
  assert.equal(planned.total, 5);
  assert.equal(planned.exact, true);
});

test("a claim is collected first even when its shelter is the nearer place", () => {
  const km = town({ "point-a": [9, 0], "shelter-a": [1, 0] }, [0, 0]);
  const planned = R.plan([claimed("r1", "point-a", "shelter-a")], km);
  assert.deepEqual(places(planned), ["point-a", "shelter-a"]);
  assert.equal(planned.total, 17);
});

test("two deliveries go nearest first when that is the shorter way", () => {
  const km = town({ "shelter-a": [2, 0], "shelter-b": [5, 0] }, [0, 0]);
  const planned = R.plan([carrying("far", "p", "shelter-b"), carrying("near", "p", "shelter-a")], km);
  assert.deepEqual(places(planned), ["shelter-a", "shelter-b"]);
  assert.equal(planned.total, 5);
});

test("the nearest stop does not come first when going there first makes the whole way longer", () => {
  // Along one road from the start: stops 1 km east, 1.5 km west and 10 km east.
  // Nearest first is east 1, back west to -1.5, then east to 10: 1 + 2.5 + 11.5 = 15 km.
  // West first is shorter: 1.5 + 2.5 + 9 = 13 km.
  const km = town({ "shelter-a": [1, 0], "shelter-b": [-1.5, 0], "shelter-c": [10, 0] }, [0, 0]);
  const runs = [carrying("a", "p", "shelter-a"), carrying("b", "p", "shelter-b"), carrying("c", "p", "shelter-c")];
  const planned = R.plan(runs, km);
  assert.deepEqual(places(planned), ["shelter-b", "shelter-a", "shelter-c"]);
  assert.equal(planned.total, 13);
  assert.equal(planned.total, shortestByTryingAll(runs, km));
  // And when nearest first is the shortest, that is what comes out: 1.9 east, then 2 and 4 west.
  const other = town({ "shelter-east": [1.9, 0], "shelter-west": [-2, 0], "shelter-far-west": [-4, 0] }, [0, 0]);
  const runs2 = [carrying("e", "p", "shelter-east"), carrying("w", "p", "shelter-west"), carrying("fw", "p", "shelter-far-west")];
  const planned2 = R.plan(runs2, other);
  assert.deepEqual(places(planned2), ["shelter-east", "shelter-west", "shelter-far-west"]);
  assert.equal(planned2.total, 7.8);
  assert.equal(planned2.total, shortestByTryingAll(runs2, other));
});

test("bundles for the same place are one stop there, not one stop each", () => {
  const km = town({ "point-a": [1, 0], "shelter-a": [2, 0], "shelter-b": [3, 0] }, [0, 0]);
  const runs = [claimed("r1", "point-a", "shelter-a"), claimed("r2", "point-a", "shelter-a"), claimed("r3", "point-a", "shelter-b"),
    carrying("r4", "point-a", "shelter-b")];
  const planned = R.plan(runs, km);
  assert.deepEqual(tasks(planned), [
    "point-a:collect 5 r1+collect 5 r2+collect 5 r3",
    "shelter-a:deliver 5 r1+deliver 5 r2",
    "shelter-b:deliver 5 r3+deliver 5 r4",
  ]);
  assert.equal(planned.total, 3);
  checkOrder(planned, runs);
});

test("a shelter waiting for a claim is not visited until that claim is collected, even with a load for it in hand", () => {
  // The shelter is right beside the volunteer, who already carries one bundle for it.
  // A second bundle for it is still at a collection point 4 km away. One visit, after collecting.
  const km = town({ "point-a": [4, 0], "shelter-a": [0.2, 0] }, [0, 0]);
  const runs = [carrying("in-hand", "point-x", "shelter-a"), claimed("to-fetch", "point-a", "shelter-a")];
  const planned = R.plan(runs, km);
  assert.deepEqual(tasks(planned), ["point-a:collect 5 to-fetch", "shelter-a:deliver 5 in-hand+deliver 5 to-fetch"]);
  assert.equal(planned.total, 7.8);
});

test("leftovers going back and a new claim at the same collection point are one stop", () => {
  const km = town({ "point-a": [1, 1], "shelter-a": [2, 2] }, [0, 0]);
  const runs = [claimed("new", "point-a", "shelter-a"), leftover("old", "point-a", "shelter-z")];
  const planned = R.plan(runs, km);
  assert.deepEqual(tasks(planned), ["point-a:collect 5 new+return 2 old", "shelter-a:deliver 5 new"]);
});

test("starting at one of the stops costs nothing to get there, and that stop comes first", () => {
  // Collect here, a shelter 1 km west, the claim's shelter 3 km east. Here, west, east is 5 km.
  // So is west, back here, east. A volunteer standing at the stop is not sent away from it and back.
  const spots = { "point-a": [0, 0], "shelter-a": [3, 0], "shelter-b": [-1, 0] };
  const runs = [claimed("r1", "point-a", "shelter-a"), carrying("r2", "p", "shelter-b")];
  const planned = R.plan(runs, town(spots, [0, 0]));
  assert.equal(planned.order[0].place, "point-a");
  assert.equal(planned.order[0].km, 0);
  assert.deepEqual(places(planned), ["point-a", "shelter-b", "shelter-a"]);
  assert.equal(planned.total, 5);
  assert.equal(planned.total, shortestByTryingAll(runs, town(spots, [0, 0])));
});

test("of two equally short orders, the one with the nearer next stop is chosen", () => {
  // Stops at 1, 2 and -3 km along a road from the start. Going 1, 2, then -3 is 7 km.
  // Going 2 first, back to 1, then -3 is 7 km as well. The nearer stop comes first.
  const km = town({ "shelter-x": [2, 0], "shelter-y": [1, 0], "shelter-z": [-3, 0] }, [0, 0]);
  const runs = [carrying("x", "p", "shelter-x"), carrying("y", "p", "shelter-y"), carrying("z", "p", "shelter-z")];
  const planned = R.plan(runs, km);
  assert.equal(planned.total, 7);
  assert.equal(shortestByTryingAll(runs, km), 7);
  assert.deepEqual(places(planned), ["shelter-y", "shelter-x", "shelter-z"]);
  // The same rule further along the way: after the first stop, the nearer of two equal choices.
  const table = { [R.START + "|a"]: 1, [R.START + "|b"]: 9, [R.START + "|c"]: 9, "a|b": 2, "a|c": 3, "b|c": 3, "c|b": 2, "b|a": 9, "c|a": 9 };
  const three = ["a", "b", "c"].map((id) => carrying(id, "p", id));
  const second = R.plan(three, (from, to) => table[from + "|" + to]);
  assert.equal(second.total, 6); // a, b, c is 1 + 2 + 3, and a, c, b is 1 + 3 + 2
  assert.deepEqual(places(second), ["a", "b", "c"]);
});

test("places on the same spot give a route of no length, and still an order", () => {
  const spots = { "point-a": [1, 1], "shelter-a": [1, 1], "shelter-b": [1, 1] };
  const runs = [claimed("r1", "point-a", "shelter-a"), carrying("r2", "p", "shelter-b")];
  const planned = R.plan(runs, town(spots, [1, 1]));
  assert.equal(planned.total, 0);
  checkOrder(planned, runs);
});

test("a road that is longer one way than the other is measured the way it will be driven", () => {
  // From a to b is 1 km, from b to a is 9 km (a one-way system). From the start both are 5 km.
  const table = { "shelter-a|shelter-b": 1, "shelter-b|shelter-a": 9 };
  const km = (from, to) => (from === R.START ? 5 : table[from + "|" + to]);
  const runs = [carrying("r1", "p", "shelter-b"), carrying("r2", "p", "shelter-a")];
  const planned = R.plan(runs, km);
  assert.deepEqual(places(planned), ["shelter-a", "shelter-b"]);
  assert.equal(planned.total, 6);
  const other = (from, to) => (from === R.START ? 5 : table[to + "|" + from]);
  assert.deepEqual(places(R.plan(runs, other)), ["shelter-b", "shelter-a"]);
});

test("the start is only ever measured from, never to", () => {
  const asked = [];
  const km = (from, to) => { asked.push([from, to]); return 1; };
  R.plan([claimed("r1", "point-a", "shelter-a"), carrying("r2", "p", "shelter-b")], km);
  assert.ok(asked.length > 0);
  assert.ok(asked.every(([, to]) => to !== R.START));
  assert.ok(asked.every(([from, to]) => from !== to));
});

test("legs are counted in tenths of a km, so they add up to the total exactly", () => {
  const table = { [R.START + "|shelter-a"]: 0.1, "shelter-a|shelter-b": 0.2, [R.START + "|shelter-b"]: 5, "shelter-b|shelter-a": 5 };
  const planned = R.plan([carrying("r1", "p", "shelter-a"), carrying("r2", "p", "shelter-b")], (from, to) => table[from + "|" + to]);
  assert.deepEqual(planned.order.map((stop) => stop.km), [0.1, 0.2]);
  assert.equal(planned.total, 0.3); // not 0.30000000000000004
  // 1.26 km and 1.34 km both show as 1.3, and count as 1.3.
  const close = R.plan([carrying("r1", "p", "shelter-a")], () => 1.26);
  assert.equal(close.order[0].km, 1.3);
  assert.equal(R.plan([carrying("r1", "p", "shelter-a")], () => 1.34).total, 1.3);
  assert.equal(R.plan([carrying("r1", "p", "shelter-a")], () => 0.04).total, 0);
});

test("if any distance is missing there is no order at all, rather than a guess", () => {
  const runs = [claimed("r1", "point-a", "shelter-a"), carrying("r2", "p", "shelter-b")];
  for (const bad of [NaN, undefined, null, Infinity, -Infinity, -1, "3", {}, []]) {
    assert.equal(R.plan(runs, () => bad), null, "every distance is " + String(bad));
    // One bad leg among good ones.
    assert.equal(R.plan(runs, (from, to) => (from === "point-a" && to === "shelter-b" ? bad : 2)), null, "one leg is " + String(bad));
    assert.equal(R.plan(runs, (from) => (from === R.START ? bad : 2)), null, "from the start is " + String(bad));
  }
  // A place that is not on the map.
  assert.equal(R.plan(runs, town({ "point-a": [0, 0], "shelter-a": [1, 0] }, [0, 0])), null);
  // No start.
  assert.equal(R.plan(runs, town({ "point-a": [0, 0], "shelter-a": [1, 0], "shelter-b": [2, 0] }, undefined)), null);
});

test("runs waiting for a choice are left out of the order and listed", () => {
  const km = town({ "point-a": [1, 0], "shelter-a": [2, 0], "shelter-b": [3, 0] }, [0, 0]);
  const change = carrying("change", "point-a", "shelter-b", { flag: { too_many: 5, offer: { shelter_id: "shelter-a", quantity: 5 } } });
  const spare = leftover("spare", "point-a", "shelter-b", { offer: { shelter_id: "shelter-a", quantity: 2 } });
  const drop = claimed("drop", "point-a", "shelter-b", { flag: { too_many: 5, offer: null } });
  const odd = claimed("odd", "point-a", "shelter-b", { status: "delivered" });
  const plain = claimed("plain", "point-a", "shelter-a");
  const planned = R.plan([change, spare, drop, odd, plain], km);
  assert.deepEqual(tasks(planned), ["point-a:collect 5 plain", "shelter-a:deliver 5 plain"]);
  assert.deepEqual(planned.undecided.map((u) => [u.run.sk, u.why]),
    [["change", "change"], ["spare", "leftover"], ["drop", "give-up"], ["odd", "unknown"]]);

  const nothing = R.plan([change, spare, drop], km);
  assert.deepEqual(nothing.order, []);
  assert.equal(nothing.total, 0);
  assert.equal(nothing.undecided.length, 3);
  // Shelter-b is on nobody's way, so it does not need a distance.
  assert.notEqual(R.plan([change, plain], town({ "point-a": [1, 0], "shelter-a": [2, 0] }, [0, 0])), null);
});

test("a part delivery hands over only what the shelter still wants", () => {
  const km = town({ "point-a": [1, 0], "shelter-a": [2, 0] }, [0, 0]);
  const runs = [claimed("r1", "point-a", "shelter-a", { flag: { too_many: 2, offer: null } })];
  assert.deepEqual(tasks(R.plan(runs, km)), ["point-a:collect 5 r1", "shelter-a:deliver 3 r1"]);
});

test("the same runs give the same order whatever order they arrive in", () => {
  const spots = { "point-a": [1, 5], "point-b": [6, 2], "shelter-a": [3, 3], "shelter-b": [8, 8], "shelter-c": [0, 9] };
  const km = town(spots, [4, 4]);
  const runs = [claimed("r1", "point-a", "shelter-a"), claimed("r2", "point-b", "shelter-b"), carrying("r3", "p", "shelter-c"),
    leftover("r4", "point-b", "shelter-a"), claimed("r5", "point-a", "shelter-b")];
  const expected = R.plan(runs, km);
  checkOrder(expected, runs);
  const roll = dice(7);
  for (let i = 0; i < 40; i++) {
    const shuffled = runs.map((run) => [roll(), run]).sort((a, b) => a[0] - b[0]).map((pair) => pair[1]);
    const again = R.plan(shuffled, km);
    assert.deepEqual(places(again), places(expected));
    assert.equal(again.total, expected.total);
  }
});

test("when two orders are equally short, the answer is still the same every time", () => {
  // Two shelters the same distance either side: both orders are 3 km.
  const km = town({ "shelter-a": [1, 0], "shelter-b": [-1, 0] }, [0, 0]);
  const runs = [carrying("r1", "p", "shelter-a"), carrying("r2", "p", "shelter-b")];
  const first = places(R.plan(runs, km));
  for (let i = 0; i < 10; i++) assert.deepEqual(places(R.plan([...runs].reverse(), km)), first);
  assert.equal(R.plan(runs, km).total, 3);
});

test("working out an order changes nothing it was given", () => {
  const runs = [claimed("r1", "point-a", "shelter-a", { flag: { too_many: 1, offer: null } }), leftover("r2", "point-a", "shelter-a")];
  const before = JSON.stringify(runs);
  Object.freeze(runs);
  runs.forEach((run) => { Object.freeze(run); Object.freeze(run.flag); });
  R.plan(runs, town({ "point-a": [1, 0], "shelter-a": [2, 0] }, [0, 0]));
  R.inPlanOrder(runs, R.plan(runs, town({ "point-a": [1, 0], "shelter-a": [2, 0] }, [0, 0])));
  assert.equal(JSON.stringify(runs), before);
});

test("the runs contradicting each other gives no order, not an endless loop", () => {
  // Each must be collected where the other is delivered. This cannot come from the board, but must not hang.
  const runs = [claimed("r1", "x", "y"), claimed("r2", "y", "x")];
  assert.equal(R.plan(runs, () => 1), null);
  const many = [...runs];
  for (let i = 0; i < 8; i++) many.push(claimed("m" + i, "point-" + i, "shelter-" + i));
  assert.equal(many.length * 2 > R.EXACT_UP_TO, true);
  assert.equal(R.plan(many, () => 1), null);
});

test("the order is as short as any: checked against every possible order, 400 random towns", () => {
  const roll = dice(20261220);
  const pick = (list) => list[Math.floor(roll() * list.length)];
  const points = ["point-a", "point-b", "point-c"], shelters = ["shelter-a", "shelter-b", "shelter-c", "shelter-d"];
  let longest = 0, withChoice = 0;
  for (let round = 0; round < 400; round++) {
    const spots = {};
    for (const id of [...points, ...shelters]) spots[id] = [roll() * 12, roll() * 12];
    const start = [roll() * 12, roll() * 12];
    const km = town(spots, start);
    const runs = [];
    const howMany = 1 + Math.floor(roll() * 6);
    for (let i = 0; i < howMany; i++) {
      const kind = roll();
      const flag = roll() < 0.25 ? { too_many: pick([1, 2, 5]), offer: roll() < 0.4 ? { shelter_id: pick(shelters), quantity: 1 } : null } : undefined;
      if (kind < 0.45) runs.push(claimed("r" + i, pick(points), pick(shelters), { flag }));
      else if (kind < 0.8) runs.push(carrying("r" + i, pick(points), pick(shelters), { flag }));
      else runs.push(leftover("r" + i, pick(points), pick(shelters), { offer: roll() < 0.4 ? { shelter_id: pick(shelters), quantity: 1 } : undefined }));
    }
    const planned = R.plan(runs, km);
    assert.notEqual(planned, null, "round " + round);
    checkOrder(planned, runs);
    assert.equal(planned.exact, true);
    assert.equal(planned.total, shortestByTryingAll(runs, km), "round " + round + " is not the shortest");
    assert.equal(planned.undecided.length, runs.filter((run) => R.stopsFor(run).undecided).length);
    // Never longer than doing the runs one after another as they are listed.
    let at = R.START, oneByOne = 0;
    for (const run of runs) for (const s of R.stopsFor(run).stops) { if (s.place !== at) oneByOne += Math.round(km(at, s.place) * 10); at = s.place; }
    assert.ok(planned.total <= oneByOne / 10, "round " + round + " is longer than no planning at all");
    longest = Math.max(longest, planned.order.length);
    withChoice += planned.undecided.length ? 1 : 0;
  }
  assert.ok(longest >= 6, "the towns were big enough to mean something");
  assert.ok(withChoice > 50, "plenty of them had a run waiting for a choice");
});

test("the order is as short as any on one-way roads too: 200 random towns with lopsided distances", () => {
  const roll = dice(1912);
  for (let round = 0; round < 200; round++) {
    const ids = ["point-a", "point-b", "point-c", "shelter-a", "shelter-b", "shelter-c"];
    const table = {};
    for (const a of [R.START, ...ids]) for (const b of ids) if (a !== b) table[a + "|" + b] = Math.round(roll() * 150) / 10;
    const km = (from, to) => table[from + "|" + to];
    const runs = [];
    for (let i = 0; i < 1 + Math.floor(roll() * 5); i++) {
      const p = ids[Math.floor(roll() * 3)], s = ids[3 + Math.floor(roll() * 3)];
      runs.push(roll() < 0.6 ? claimed("r" + i, p, s) : roll() < 0.5 ? carrying("r" + i, p, s) : leftover("r" + i, p, s));
    }
    const planned = R.plan(runs, km);
    checkOrder(planned, runs);
    assert.equal(planned.total, shortestByTryingAll(runs, km), "round " + round);
  }
});

test("twelve places are still weighed in full, and quickly", () => {
  const roll = dice(12);
  const spots = {}, runs = [];
  for (let i = 0; i < 6; i++) {
    spots["point-" + i] = [roll() * 15, roll() * 15];
    spots["shelter-" + i] = [roll() * 15, roll() * 15];
    runs.push(claimed("r" + i, "point-" + i, "shelter-" + i));
  }
  const km = town(spots, [7, 7]);
  const began = Date.now();
  const planned = R.plan(runs, km);
  const took = Date.now() - began;
  assert.equal(planned.order.length, 12);
  assert.equal(planned.exact, true);
  checkOrder(planned, runs);
  assert.ok(took < 2000, `took ${took} ms`);
  assert.equal(planned.total, shortestByTryingAll(runs, km));
});

test("past twelve places the order is a sensible one, and says it may not be the shortest", () => {
  const roll = dice(13);
  for (const pairs of [7, 10, 20, 40]) {
    const spots = {}, runs = [];
    for (let i = 0; i < pairs; i++) {
      spots["point-" + i] = [roll() * 15, roll() * 15];
      spots["shelter-" + i] = [roll() * 15, roll() * 15];
      runs.push(claimed("r" + i, "point-" + i, "shelter-" + i));
    }
    const began = Date.now();
    const planned = R.plan(runs, town(spots, [7, 7]));
    assert.ok(Date.now() - began < 2000, `${pairs * 2} places took too long`);
    assert.equal(planned.order.length, pairs * 2);
    assert.equal(planned.exact, false);
    checkOrder(planned, runs);
    // It goes to the nearest allowed place first.
    const allowed = Object.keys(spots).filter((id) => id.startsWith("point-"));
    const nearest = Math.min(...allowed.map((id) => Math.round(town(spots, [7, 7])(R.START, id) * 10)));
    assert.equal(Math.round(planned.order[0].km * 10), nearest);
  }
});

test("thirteen places with a shared shelter keep collect before deliver", () => {
  const spots = { "shelter-hub": [0, 0] }, runs = [];
  for (let i = 0; i < 12; i++) {
    spots["point-" + i] = [10 + i, 3];
    runs.push(claimed("r" + i, "point-" + i, "shelter-hub"));
  }
  // The shared shelter is right beside the volunteer, and still comes last.
  const planned = R.plan(runs, town(spots, [0, 0.1]));
  assert.equal(planned.exact, false);
  checkOrder(planned, runs);
  assert.equal(planned.order[12].place, "shelter-hub");
});

// ------------------------------------------------------- the cards' order

test("cards follow the order of the stops, with anything needing a choice first", () => {
  const km = town({ "point-a": [5, 0], "shelter-a": [6, 0], "shelter-b": [1, 0], "shelter-c": [2, 0] }, [0, 0]);
  const fetch = claimed("fetch", "point-a", "shelter-a");
  const near = carrying("near", "p", "shelter-b");
  const next = carrying("next", "p", "shelter-c");
  const choose = leftover("choose", "point-a", "shelter-a", { offer: { shelter_id: "shelter-b", quantity: 2 } });
  const runs = [fetch, next, choose, near];
  const planned = R.plan(runs, km);
  assert.deepEqual(places(planned), ["shelter-b", "shelter-c", "point-a", "shelter-a"]);
  assert.deepEqual(R.inPlanOrder(runs, planned).map((run) => run.sk), ["choose", "near", "next", "fetch"]);
  assert.deepEqual(runs.map((run) => run.sk), ["fetch", "next", "choose", "near"], "the list given is left as it was");
  assert.deepEqual(runs.map((run) => R.nextStop(run, planned)), [2, 1, -1, 0]);
});

test("cards for the same stop stay in the order they came in", () => {
  const km = town({ "point-a": [1, 0], "shelter-a": [2, 0] }, [0, 0]);
  const runs = ["c", "a", "b"].map((sk) => claimed(sk, "point-a", "shelter-a"));
  assert.deepEqual(R.inPlanOrder(runs, R.plan(runs, km)).map((run) => run.sk), ["c", "a", "b"]);
  assert.deepEqual(R.inPlanOrder([], R.plan([], km)), []);
});

// ------------------------------------------------- one stop's list of tasks

test("bundles of the same thing at one stop are added up", () => {
  const km = town({ "point-a": [1, 0], "shelter-a": [2, 0] }, [0, 0]);
  const runs = [
    claimed("r1", "point-a", "shelter-a", { expires_at: 900 }),
    claimed("r2", "point-a", "shelter-a", { expires_at: 600 }),
    claimed("r3", "point-a", "shelter-a", { item: "jacket", size: "large", quantity: 3, expires_at: 700 }),
    leftover("r4", "point-a", "shelter-z"),
    claimed("r5", "point-a", "shelter-a", { expires_at: 800 }),
  ];
  const planned = R.plan(runs, km);
  const atPoint = R.addedUp(planned.order[0].tasks);
  assert.deepEqual(atPoint.map((g) => [g.task, g.item, g.size, g.quantity, g.runs.map((run) => run.sk).join(","), g.by]), [
    ["return", "blanket", "single", 2, "r4", null], // what is given back comes before what is picked up
    ["collect", "blanket", "single", 15, "r1,r2,r5", 600], // the first claim to run out
    ["collect", "jacket", "large", 3, "r3", 700],
  ]);
  const atShelter = R.addedUp(planned.order[1].tasks);
  assert.deepEqual(atShelter.map((g) => [g.task, g.item, g.size, g.quantity, g.by]),
    [["deliver", "blanket", "single", 15, null], ["deliver", "jacket", "large", 3, null]]);
  assert.deepEqual(R.addedUp([]), []);
});

test("a part delivery adds up only what will be handed over", () => {
  const km = town({ "shelter-a": [2, 0] }, [0, 0]);
  const runs = [carrying("r1", "p", "shelter-a", { flag: { too_many: 2, offer: null } }), carrying("r2", "p", "shelter-a")];
  const [group] = R.addedUp(R.plan(runs, km).order[0].tasks);
  assert.equal(group.quantity, 8);
  assert.equal(group.runs.length, 2);
});

// ----------------------------------------------------------- nearest first

test("places are listed nearest first, with ties and unknowns handled", () => {
  const far = { a: 3, b: 1, c: 2, d: 1 };
  assert.deepEqual(R.nearestFirst(["a", "b", "c", "d"], (id) => far[id]), ["b", "d", "c", "a"]);
  const some = { a: 3, b: NaN, c: undefined, d: 0, e: -2, f: Infinity, g: "1" };
  assert.deepEqual(R.nearestFirst(["a", "b", "c", "d", "e", "f", "g"], (id) => some[id]), ["d", "a", "b", "c", "e", "f", "g"]);
  assert.deepEqual(R.nearestFirst(["a", "b"], () => NaN), ["a", "b"]);
  assert.deepEqual(R.nearestFirst([], () => 1), []);
  const given = ["a", "b", "c", "d"];
  R.nearestFirst(given, (id) => far[id]);
  assert.deepEqual(given, ["a", "b", "c", "d"]);
});

// ----------------------------------------------------- measuring and readings

test("straight-line distance is right, both ways, and for text or numbers", () => {
  const charbagh = { lat: 26.8318, lng: 80.9213 }, hazratganj = { lat: "26.8500", lng: "80.9462" };
  const km = R.straightKm(charbagh, hazratganj);
  assert.ok(km > 3.1 && km < 3.3, String(km)); // about 3.2 km on a map
  assert.equal(R.straightKm(hazratganj, charbagh), km);
  assert.equal(R.straightKm(charbagh, charbagh), 0);
  // One degree of latitude is 111.2 km anywhere.
  assert.ok(Math.abs(R.straightKm({ lat: 26, lng: 80 }, { lat: 27, lng: 80 }) - 111.19) < 0.05);
  // Across the date line it is the short way round.
  assert.ok(R.straightKm({ lat: 0, lng: 179.5 }, { lat: 0, lng: -179.5 }) < 112);
  // Opposite sides of the world: half the way round, not an error.
  const half = R.straightKm({ lat: 0, lng: 0 }, { lat: 0, lng: 180 });
  assert.ok(Math.abs(half - 20015) < 1, String(half));
  assert.ok(Number.isFinite(R.straightKm({ lat: 90, lng: 0 }, { lat: -90, lng: 0 })));
});

test("a place without a real position has no distance", () => {
  const good = { lat: 26.85, lng: 80.94 };
  const bad = [null, undefined, {}, { lat: 26.85 }, { lng: 80.94 }, { lat: "", lng: "" }, { lat: " ", lng: "80" }, { lat: null, lng: null },
    { lat: "north", lng: "east" }, { lat: NaN, lng: 80 }, { lat: 91, lng: 80 }, { lat: -90.01, lng: 80 }, { lat: 26, lng: 180.5 },
    { lat: Infinity, lng: 0 }, { lat: true, lng: true }, { lat: [26], lng: [80] }, "26.85,80.94", 5];
  for (const place of bad) {
    assert.ok(Number.isNaN(R.straightKm(good, place)), JSON.stringify(place));
    assert.ok(Number.isNaN(R.straightKm(place, good)), JSON.stringify(place));
    assert.equal(R.position(place), null);
  }
  assert.deepEqual(R.position({ lat: "26.85", lng: 80.94, name: "x" }), { lat: 26.85, lng: 80.94 });
  assert.deepEqual(R.position({ lat: -90, lng: 180 }), { lat: -90, lng: 180 });
  assert.deepEqual(R.position({ lat: 0, lng: 0 }), { lat: 0, lng: 0 });
});

test("a reading from the browser is checked before it is believed", () => {
  const reading = (latitude, longitude, accuracy) => ({ coords: { latitude, longitude, accuracy }, timestamp: 1 });
  assert.deepEqual(R.readFix(reading(26.85, 80.94, 18)), { lat: 26.85, lng: 80.94, accuracy: 18 });
  assert.deepEqual(R.readFix(reading(-33.9, 18.4, 0)), { lat: -33.9, lng: 18.4, accuracy: 0 });
  // No accuracy given is not the same as a bad reading.
  for (const accuracy of [undefined, null, NaN, -5, Infinity, "20"]) {
    assert.deepEqual(R.readFix(reading(26.85, 80.94, accuracy)), { lat: 26.85, lng: 80.94, accuracy: null }, String(accuracy));
  }
  const unusable = [null, undefined, {}, { coords: null }, { coords: {} }, reading(NaN, 80.94, 10), reading(26.85, NaN, 10),
    reading("26.85", "80.94", 10), reading(null, null, 10), reading(91, 80, 10), reading(26, 181, 10), reading(Infinity, 0, 10),
    reading(0, 0, 10)]; // 0, 0: a device with no answer
  for (const r of unusable) assert.equal(R.readFix(r), null, JSON.stringify(r));
  assert.notEqual(R.readFix(reading(0, 80.94, 10)), null); // on the equator is fine
});

test("a reading at the same spot that turns sharp enough to name the place is news", () => {
  const spot = (accuracy) => ({ lat: 26.85, lng: 80.999, accuracy });
  const places = [{ sk: "point-gomti", lat: "26.8500", lng: "80.9990" }];
  // A first loose reading cannot say which place this is; the sharp one that follows can.
  assert.equal(R.placeAt(spot(400), places), null);
  assert.equal(R.movedOn(spot(400), spot(12)), true);
  assert.notEqual(R.placeAt(spot(12), places), null);
  assert.equal(R.movedOn(spot(12), spot(400)), true); // and the other way: it can no longer say
  // Sharper or looser on the same side of that line changes nothing on the page.
  assert.equal(R.movedOn(spot(150), spot(12)), false);
  assert.equal(R.movedOn(spot(900), spot(400)), false);
  assert.equal(R.movedOn(spot(null), spot(12)), false);
});

test("a small wobble in the reading is not a move, a real move is", () => {
  const at = (lat, lng, accuracy = 20) => ({ lat, lng, accuracy });
  const here = at(26.85, 80.94);
  assert.equal(R.movedOn(null, here), true); // the first reading always counts
  assert.equal(R.movedOn(undefined, here), true);
  assert.equal(R.movedOn(here, at(26.85, 80.94)), false);
  assert.equal(R.movedOn(here, at(26.8502, 80.94)), false); // about 22 m
  assert.equal(R.movedOn(here, at(26.8506, 80.94)), true); // about 67 m
  assert.equal(R.movedOn(here, at(26.85, 80.9406)), true); // about 60 m east
  // The same spot, but the reading has turned rough, or sharp again.
  assert.equal(R.movedOn(here, at(26.85, 80.94, 4000)), true);
  assert.equal(R.movedOn(at(26.85, 80.94, 4000), here), true);
  assert.equal(R.movedOn(at(26.85, 80.94, 4000), at(26.85, 80.94, 3000)), false);
  assert.equal(R.movedOn(at(26.85, 80.94, null), at(26.85, 80.94, 30)), false);
  assert.equal(R.rough(at(1, 1, 1000)), false);
  assert.equal(R.rough(at(1, 1, 1001)), true);
  assert.equal(R.rough(at(1, 1, null)), false);
});

test("standing at a collection point or shelter is noticed, so its measured roads can be used", () => {
  const stall = { sk: "point-hazratganj", lat: "26.8505", lng: "80.9460" };
  const shelter = { sk: "shelter-aminabad", lat: "26.8460", lng: "80.9280" };
  const places = [shelter, stall];
  const at = (lat, lng, accuracy = 20) => ({ lat, lng, accuracy });
  assert.equal(R.placeAt(at(26.8505, 80.9460), places), stall);
  assert.equal(R.placeAt(at(26.8512, 80.9463), places), stall); // about 85 m away
  assert.equal(R.placeAt(at(26.8520, 80.9460), places), null); // about 165 m away
  assert.equal(R.placeAt(at(26.8482, 80.9370), places), null); // between the two
  // A reading too loose to tell is at no place, even when it lands right on one.
  assert.equal(R.placeAt(at(26.8505, 80.9460, 200), places), stall);
  assert.equal(R.placeAt(at(26.8505, 80.9460, 201), places), null);
  assert.equal(R.placeAt(at(26.8505, 80.9460, 5000), places), null);
  assert.equal(R.placeAt(at(26.8505, 80.9460, null), places), stall); // the browser did not say
  // Two places close together: the nearer one. On the very same spot: the first listed.
  const next = { sk: "point-next-door", lat: "26.8508", lng: "80.9460" };
  assert.equal(R.placeAt(at(26.8507, 80.9460), [stall, next]), next);
  assert.equal(R.placeAt(at(26.8506, 80.9460), [next, stall]), stall);
  const twin = { sk: "point-twin", lat: "26.8505", lng: "80.9460" };
  assert.equal(R.placeAt(at(26.8505, 80.9460), [twin, stall]), twin);
  assert.equal(R.placeAt(at(26.8505, 80.9460), [stall, twin]), stall);
  // Nothing to be at, no reading, or a place with no position.
  assert.equal(R.placeAt(at(26.8505, 80.9460), []), null);
  assert.equal(R.placeAt(null, places), null);
  assert.equal(R.placeAt(at(26.8505, 80.9460), [{ sk: "nowhere" }, { sk: "blank", lat: "", lng: "" }]), null);
  assert.equal(R.placeAt(at(26.8505, 80.9460), [{ sk: "nowhere" }, stall]), stall);
});
