"use strict";

/* Blanket Run: the order for a volunteer to visit their stops in, by distance.

   Nothing here touches the page, the network or the clock. It is given the runs
   and a way to measure between places, and answers with an order. That keeps it
   small enough to test without a browser: see tests/route.test.js.

   A "place" is the ID of a collection point or a shelter. START stands for
   wherever the volunteer is now. Distances are in km. They are added up in tenths
   of a km, as whole numbers, so that the legs shown add up to the total shown. */

(function (root) {
  const START = "\u0000start"; // not a possible place ID
  const EXACT_UP_TO = 12; // places. Up to here every order is weighed; past it, see nearestNext.
  const MOVED_KM = 0.05; // a move smaller than this changes nothing the page shows
  const ROUGH_M = 1000; // a reading worse than this is worth a warning
  const AT_KM = 0.15; // this close to a place, the volunteer is at it
  const AT_WITHIN_M = 200; // and only a reading at least this sharp can say so

  // ------------------------------------------------------------- measuring

  const number = (v) => (typeof v === "number" ? v : typeof v === "string" && v.trim() !== "" ? Number(v) : NaN);

  /** {lat, lng} as numbers if this is a position on Earth, otherwise null. Takes numbers or text. */
  function position(p) {
    if (!p) return null;
    const lat = number(p.lat), lng = number(p.lng);
    return Number.isFinite(lat) && Number.isFinite(lng) && Math.abs(lat) <= 90 && Math.abs(lng) <= 180 ? { lat, lng } : null;
  }

  /** Km in a straight line between two positions. NaN if either is not a position. */
  function straightKm(a, b) {
    const from = position(a), to = position(b);
    if (!from || !to) return NaN;
    const rad = (degrees) => (degrees * Math.PI) / 180;
    const s = Math.sin(rad(to.lat - from.lat) / 2) ** 2 +
      Math.cos(rad(from.lat)) * Math.cos(rad(to.lat)) * Math.sin(rad(to.lng - from.lng) / 2) ** 2;
    return 6371 * 2 * Math.asin(Math.min(1, Math.sqrt(s)));
  }

  /** A reading from the browser's location service, checked: {lat, lng, accuracy}, with
      accuracy in metres or null when the browser did not say. Null if it is not usable. */
  function readFix(reading) {
    const c = reading && reading.coords;
    if (!c || typeof c.latitude !== "number" || typeof c.longitude !== "number") return null;
    const p = position({ lat: c.latitude, lng: c.longitude });
    if (!p || (p.lat === 0 && p.lng === 0)) return null; // 0, 0 is what a device with no answer gives
    const accuracy = typeof c.accuracy === "number" && Number.isFinite(c.accuracy) && c.accuracy >= 0 ? c.accuracy : null;
    return { lat: p.lat, lng: p.lng, accuracy };
  }

  const rough = (fix) => fix.accuracy !== null && fix.accuracy > ROUGH_M;

  const loose = (fix) => fix.accuracy !== null && fix.accuracy > AT_WITHIN_M;

  /** Has the volunteer moved far enough since `last` to change what the page says? A reading at
      the same spot that has become sharp enough to name the place (or too loose to) counts too. */
  function movedOn(last, fix) {
    if (!last) return true;
    return !(straightKm(last, fix) < MOVED_KM) || rough(last) !== rough(fix) || loose(last) !== loose(fix);
  }

  /** The place the volunteer is standing at, if any: the nearest of `places` within AT_KM.
      From a place the roads have been measured, so this is worth knowing. A reading too
      loose to tell one street from the next is at no place. */
  function placeAt(fix, places) {
    if (!fix || (fix.accuracy !== null && fix.accuracy !== undefined && fix.accuracy > AT_WITHIN_M)) return null;
    let best = null, bestKm = Infinity;
    for (const p of places) {
      const d = straightKm(fix, p);
      if (d <= AT_KM && d < bestKm) { best = p; bestKm = d; }
    }
    return best;
  }

  // ------------------------------------------------------------- the stops

  /** What one run asks of its volunteer next.

      Returns {stops, undecided}. `stops` are in the order they must happen, each
      {place, task, run, quantity} with task "collect", "deliver" or "return".
      `undecided` says why a run has no stops yet: the volunteer has a choice to
      make on its card first ("change", "leftover", "give-up"), or the page does
      not know this kind of run ("unknown"). */
  function stopsFor(run) {
    const none = (why) => ({ stops: [], undecided: why });
    if (!run) return none("unknown");
    const stop = (place, task, quantity = run.quantity) => ({ place, task, run, quantity });
    const go = (...stops) => (stops.every((s) => typeof s.place === "string" && s.place) ? { stops, undecided: null } : none("unknown"));

    if (run.status === "returning") {
      // Leftovers. With another shelter on offer there is a choice to make. Without one they go back.
      return run.offer ? none("leftover") : go(stop(run.point_id, "return"));
    }
    let wanted = run.quantity;
    if (run.flag) {
      // The shelter now needs fewer. If another shelter is on offer, the volunteer chooses.
      if (run.flag.offer) return none("change");
      wanted = run.quantity - run.flag.too_many;
      if (!(wanted > 0)) {
        // Nobody wants any of it: a claim can only be given up, a load in hand goes back.
        return run.status === "picked_up" ? go(stop(run.point_id, "return")) : none("give-up");
      }
    }
    if (run.status === "picked_up") return go(stop(run.shelter_id, "deliver", wanted));
    if (run.status === "claimed") return go(stop(run.point_id, "collect"), stop(run.shelter_id, "deliver", wanted));
    return none("unknown");
  }

  // -------------------------------------------------------------- the order

  /** The order to visit every stop in, starting from START.

      `km(from, to)` measures between two places, where `from` may be START.
      Returns null if a distance it needs is not a number, or if the runs
      contradict each other so that nothing can come first. Otherwise:

        order      [{place, from, km, tasks}]: `km` is the leg that ends at this place,
                   `from` is where that leg began (START for the first)
        total      km for the whole way
        exact      true if no shorter order exists; false if this is only a good one
        undecided  [{run, why}]: runs that are not in the order yet

      A bundle is collected before it is delivered. Nothing else is fixed, and each
      place is visited once: going back to a place is never shorter. */
  function plan(runs, km) {
    const undecided = [];
    const tasksAt = new Map(); // place -> its tasks, in the order the runs were given
    const before = new Map(); // place -> the places that must be visited before it
    for (const run of runs) {
      const { stops, undecided: why } = stopsFor(run);
      if (why) undecided.push({ run, why });
      stops.forEach((s, i) => {
        if (!tasksAt.has(s.place)) { tasksAt.set(s.place, []); before.set(s.place, new Set()); }
        tasksAt.get(s.place).push(s);
        if (i > 0 && stops[i - 1].place !== s.place) before.get(s.place).add(stops[i - 1].place);
      });
    }
    const places = [...tasksAt.keys()].sort(); // a fixed order, so the same runs always give the same answer
    const n = places.length;
    const index = new Map(places.map((p, i) => [p, i]));

    // Every distance that could be needed, in tenths of a km.
    const tenths = (from, to) => {
      const d = km(from, to);
      return typeof d === "number" && Number.isFinite(d) && d >= 0 ? Math.round(d * 10) : NaN;
    };
    const fromStart = places.map((p) => tenths(START, p));
    const between = places.map((a) => places.map((b) => (a === b ? 0 : tenths(a, b))));
    if (fromStart.some(Number.isNaN) || between.some((row) => row.some(Number.isNaN))) return null;

    const first = places.map((p) => [...before.get(p)].map((q) => index.get(q)));
    const exact = n <= EXACT_UP_TO;
    const sequence = exact ? shortest(n, fromStart, between, first) : nearestNext(n, fromStart, between, first);
    if (!sequence) return null;

    let total = 0;
    const order = sequence.map((i, step) => {
      const leg = step === 0 ? fromStart[i] : between[sequence[step - 1]][i];
      total += leg;
      return { place: places[i], from: step === 0 ? START : places[sequence[step - 1]], km: leg / 10, tasks: tasksAt.get(places[i]) };
    });
    return { order, total: total / 10, exact, undecided };
  }

  /** The shortest order of all. For every set of places already visited and every place
      visited last, it works out the shortest way to finish from there, starting with the
      sets that are nearly complete. For 12 places that is about half a million sums.
      Where two orders are equally short, the one whose next stop is nearer is chosen, so
      a volunteer standing at a stop is never sent away from it and back. */
  function shortest(n, fromStart, between, first) {
    if (n === 0) return [];
    const needs = first.map((list) => list.reduce((mask, q) => mask | (1 << q), 0));
    const all = (1 << n) - 1;
    const toFinish = new Float64Array((all + 1) * n); // from (visited, last): 0 once everything is visited
    for (let seen = all - 1; seen >= 1; seen--) {
      for (let last = 0; last < n; last++) {
        if (!(seen & (1 << last))) continue;
        let best = Infinity;
        for (let next = 0; next < n; next++) {
          if (seen & (1 << next) || (needs[next] & seen) !== needs[next]) continue;
          const d = between[last][next] + toFinish[(seen | (1 << next)) * n + next];
          if (d < best) best = d;
        }
        toFinish[seen * n + last] = best;
      }
    }
    const sequence = [];
    for (let seen = 0; seen !== all;) {
      const last = sequence[sequence.length - 1];
      let best = -1, bestAll = Infinity, bestLeg = Infinity;
      for (let next = 0; next < n; next++) {
        if (seen & (1 << next) || (needs[next] & seen) !== needs[next]) continue;
        const leg = last === undefined ? fromStart[next] : between[last][next];
        const whole = leg + toFinish[(seen | (1 << next)) * n + next];
        if (whole < bestAll || (whole === bestAll && leg < bestLeg)) { best = next; bestAll = whole; bestLeg = leg; }
      }
      if (best < 0 || bestAll === Infinity) return null; // the runs contradict each other
      sequence.push(best);
      seen |= 1 << best;
    }
    return sequence;
  }

  /** For more places than can be weighed in full: always go to the nearest place that
      is allowed next. Quick and sensible, and not always the shortest. */
  function nearestNext(n, fromStart, between, first) {
    const sequence = [];
    const been = new Array(n).fill(false);
    while (sequence.length < n) {
      const last = sequence[sequence.length - 1];
      let best = -1, bestKm = Infinity;
      for (let i = 0; i < n; i++) {
        if (been[i] || !first[i].every((q) => been[q])) continue;
        const d = last === undefined ? fromStart[i] : between[last][i];
        if (d < bestKm) { best = i; bestKm = d; }
      }
      if (best < 0) return null; // the runs contradict each other
      been[best] = true;
      sequence.push(best);
    }
    return sequence;
  }

  // ------------------------------------------------------- using the order

  /** Which stop of the plan this run's next task happens at, counting from 0. -1 if it has none. */
  function nextStop(run, planned) {
    const { stops } = stopsFor(run);
    return stops.length ? planned.order.findIndex((stop) => stop.place === stops[0].place) : -1;
  }

  /** The runs in the order their cards should appear: first the ones waiting for a
      choice, then by when the plan reaches each run's next stop. Runs that tie stay
      in the order they came in. */
  function inPlanOrder(runs, planned) {
    return runs.map((run, i) => [nextStop(run, planned), i, run])
      .sort((a, b) => a[0] - b[0] || a[1] - b[1])
      .map((entry) => entry[2]);
  }

  /** A stop's tasks with bundles of the same thing added up, unloading before loading:
      [{task, item, size, quantity, runs, by}]. `by` is the earliest time a claim runs out. */
  function addedUp(tasks) {
    const groups = new Map();
    for (const t of tasks) {
      const key = [t.task, t.run.item, t.run.size].join("|");
      if (!groups.has(key)) groups.set(key, { task: t.task, item: t.run.item, size: t.run.size, quantity: 0, runs: [], by: null });
      const group = groups.get(key);
      group.quantity += t.quantity;
      group.runs.push(t.run);
      if (t.task === "collect" && typeof t.run.expires_at === "number") {
        group.by = group.by === null ? t.run.expires_at : Math.min(group.by, t.run.expires_at);
      }
    }
    const loading = (group) => (group.task === "collect" ? 1 : 0);
    return [...groups.values()].map((group, i) => [loading(group), i, group])
      .sort((a, b) => a[0] - b[0] || a[1] - b[1])
      .map((entry) => entry[2]);
  }

  /** Place IDs, nearest first. A place whose distance is not known goes last. Ties stay in the order given. */
  function nearestFirst(ids, kmFromStart) {
    const known = (d) => (typeof d === "number" && Number.isFinite(d) && d >= 0 ? d : Infinity);
    return ids.map((id, i) => [known(kmFromStart(id)), i, id])
      .sort((a, b) => (a[0] === b[0] ? a[1] - b[1] : a[0] - b[0]))
      .map((entry) => entry[2]);
  }

  const api = {
    START, EXACT_UP_TO, MOVED_KM, ROUGH_M, AT_KM, AT_WITHIN_M,
    position, straightKm, readFix, rough, movedOn, placeAt,
    stopsFor, plan, nextStop, inPlanOrder, addedUp, nearestFirst,
  };
  root.BlanketRoute = api;
  if (typeof module === "object" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
