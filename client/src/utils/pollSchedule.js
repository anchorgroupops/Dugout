// Shared poll timing for the Live tab, the scoreboard, and announcer renders.
// Pure aside from the small mount registry at the bottom, so node tests can
// drive it without a browser.

export const TABLET_FAST_MS = 5000;
export const SCOREBOARD_LIVE_MS = 15000;
export const IDLE_MS = 60000;
export const BACKOFF_MAX_MS = 120000;
// A render used to be polled every 3s for as long as it was in flight.
// 10s is the fastest a tablet asks, and errors stretch that toward 30s.
export const ANNOUNCER_POLL_MS = 10000;
export const ANNOUNCER_POLL_MAX_MS = 30000;

export function pollDelay(baseMs, failures = 0, maxMs = BACKOFF_MAX_MS) {
  const base = Number(baseMs);
  const cap = Number(maxMs);
  const safeBase = Number.isFinite(base) && base > 0 ? base : (Number.isFinite(cap) && cap > 0 ? cap : BACKOFF_MAX_MS);
  const safeCap = Number.isFinite(cap) && cap > 0 ? Math.max(cap, safeBase) : safeBase;
  const n = Math.max(0, Math.min(8, Math.floor(Number(failures) || 0)));
  return Math.min(safeCap, safeBase * 2 ** n);
}

/** Null means "do not schedule" — the page is hidden. */
export function nextPollWait({ hidden = false, baseMs, failures = 0, maxMs = BACKOFF_MAX_MS } = {}) {
  if (hidden) return null;
  return pollDelay(baseMs, failures, maxMs);
}

/**
 * The Live tab renders the tablet and the scoreboard together. Only one of
 * them runs a fast poll: the tablet while a game is armed, otherwise the
 * scoreboard (15s when its game is live, 60s when it is not). Alone, the
 * fullscreen tablet keeps its 5s cadence.
 */
export function livePollBases({
  tabletMounted = false,
  scoreboardMounted = false,
  tabletArmed = false,
  scoreboardLive = false,
} = {}) {
  const both = tabletMounted && scoreboardMounted;
  if (!both) {
    return {
      tabletMs: TABLET_FAST_MS,
      scoreboardMs: scoreboardLive ? SCOREBOARD_LIVE_MS : IDLE_MS,
    };
  }
  if (tabletArmed) {
    return { tabletMs: TABLET_FAST_MS, scoreboardMs: IDLE_MS };
  }
  return {
    tabletMs: IDLE_MS,
    scoreboardMs: scoreboardLive ? SCOREBOARD_LIVE_MS : IDLE_MS,
  };
}

const mounted = { tablet: 0, scoreboard: 0 };
let tabletArmed = false;
let scoreboardLive = false;
const listeners = new Set();

function emit() {
  for (const fn of listeners) fn();
}

export function resetLivePollState() {
  mounted.tablet = 0;
  mounted.scoreboard = 0;
  tabletArmed = false;
  scoreboardLive = false;
  listeners.clear();
}

export function registerLivePoller(kind) {
  if (kind !== 'tablet' && kind !== 'scoreboard') return () => {};
  mounted[kind] += 1;
  emit();
  return () => {
    mounted[kind] = Math.max(0, mounted[kind] - 1);
    if (kind === 'tablet' && mounted.tablet === 0) tabletArmed = false;
    if (kind === 'scoreboard' && mounted.scoreboard === 0) scoreboardLive = false;
    emit();
  };
}

export function setLivePollFlags({ tabletArmed: nextArmed, scoreboardLive: nextLive } = {}) {
  let changed = false;
  if (typeof nextArmed === 'boolean' && nextArmed !== tabletArmed) {
    tabletArmed = nextArmed;
    changed = true;
  }
  if (typeof nextLive === 'boolean' && nextLive !== scoreboardLive) {
    scoreboardLive = nextLive;
    changed = true;
  }
  if (changed) emit();
}

export function currentLivePollBases() {
  return livePollBases({
    tabletMounted: mounted.tablet > 0,
    scoreboardMounted: mounted.scoreboard > 0,
    tabletArmed,
    scoreboardLive,
  });
}

export function subscribeLivePoll(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

/**
 * One timeout chain: pause while hidden, back off after a failed run, and
 * pick the delay from getBaseMs() each time so a sibling poller can slow
 * this one down without a second interval.
 * `run` resolves false or null on a network failure.
 */
export function attachPollLoop({
  getBaseMs,
  run,
  isHidden = () => false,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  maxMs = BACKOFF_MAX_MS,
  immediate = true,
} = {}) {
  let timer = null;
  let failures = 0;
  let stopped = false;
  let pending = false;

  const clear = () => {
    if (timer != null) {
      clearTimer(timer);
      timer = null;
    }
  };

  const schedule = () => {
    clear();
    if (stopped) return null;
    const wait = nextPollWait({
      hidden: isHidden(),
      baseMs: getBaseMs(),
      failures,
      maxMs,
    });
    if (wait == null) return null;
    timer = setTimer(() => { tick(); }, wait);
    return wait;
  };

  const tick = async () => {
    if (stopped || pending) return failures;
    if (isHidden()) {
      schedule();
      return failures;
    }
    pending = true;
    let ok = false;
    try {
      const result = await run();
      ok = result !== false && result != null;
    } catch {
      ok = false;
    } finally {
      pending = false;
    }
    if (stopped) return failures;
    failures = ok ? 0 : failures + 1;
    schedule();
    return failures;
  };

  if (immediate && !isHidden()) tick();
  else schedule();

  return {
    stop() {
      stopped = true;
      clear();
    },
    onVisibility() {
      if (isHidden()) {
        clear();
        return Promise.resolve(failures);
      }
      return tick();
    },
    reschedule: schedule,
    tick,
    get failures() { return failures; },
  };
}
