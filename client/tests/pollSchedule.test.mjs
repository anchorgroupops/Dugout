import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  ANNOUNCER_POLL_MAX_MS,
  ANNOUNCER_POLL_MS,
  BACKOFF_MAX_MS,
  IDLE_MS,
  SCOREBOARD_LIVE_MS,
  TABLET_FAST_MS,
  attachPollLoop,
  currentLivePollBases,
  livePollBases,
  nextPollWait,
  pollDelay,
  registerLivePoller,
  resetLivePollState,
  setLivePollFlags,
} from '../src/utils/pollSchedule.js';

test('backoff doubles and then stops at the cap', () => {
  assert.equal(pollDelay(TABLET_FAST_MS, 0), 5000);
  assert.equal(pollDelay(TABLET_FAST_MS, 1), 10000);
  assert.equal(pollDelay(TABLET_FAST_MS, 2), 20000);
  assert.equal(pollDelay(TABLET_FAST_MS, 6), BACKOFF_MAX_MS);
  assert.equal(pollDelay(IDLE_MS, 3), BACKOFF_MAX_MS);
});

test('a hidden page does not schedule a poll', () => {
  assert.equal(nextPollWait({ hidden: true, baseMs: TABLET_FAST_MS, failures: 0 }), null);
  assert.equal(nextPollWait({ hidden: false, baseMs: TABLET_FAST_MS, failures: 2 }), 20000);
});

test('the Live tab runs only one fast poller', () => {
  const alone = livePollBases({ tabletMounted: true, tabletArmed: false });
  assert.equal(alone.tabletMs, TABLET_FAST_MS);

  const idleTogether = livePollBases({
    tabletMounted: true, scoreboardMounted: true, tabletArmed: false, scoreboardLive: false,
  });
  assert.equal(idleTogether.tabletMs, IDLE_MS);
  assert.equal(idleTogether.scoreboardMs, IDLE_MS);

  const boardLive = livePollBases({
    tabletMounted: true, scoreboardMounted: true, tabletArmed: false, scoreboardLive: true,
  });
  assert.equal(boardLive.tabletMs, IDLE_MS);
  assert.equal(boardLive.scoreboardMs, SCOREBOARD_LIVE_MS);

  const armed = livePollBases({
    tabletMounted: true, scoreboardMounted: true, tabletArmed: true, scoreboardLive: true,
  });
  assert.equal(armed.tabletMs, TABLET_FAST_MS);
  assert.equal(armed.scoreboardMs, IDLE_MS);
  assert.ok(armed.scoreboardMs !== SCOREBOARD_LIVE_MS);
});

test('mounting both pollers hands the fast slot to whichever game is active', () => {
  resetLivePollState();
  const dropTablet = registerLivePoller('tablet');
  const dropBoard = registerLivePoller('scoreboard');
  assert.equal(currentLivePollBases().tabletMs, IDLE_MS);
  assert.equal(currentLivePollBases().scoreboardMs, IDLE_MS);

  setLivePollFlags({ scoreboardLive: true });
  assert.equal(currentLivePollBases().scoreboardMs, SCOREBOARD_LIVE_MS);
  assert.equal(currentLivePollBases().tabletMs, IDLE_MS);

  setLivePollFlags({ tabletArmed: true });
  assert.equal(currentLivePollBases().tabletMs, TABLET_FAST_MS);
  assert.equal(currentLivePollBases().scoreboardMs, IDLE_MS);

  dropTablet();
  assert.equal(currentLivePollBases().scoreboardMs, SCOREBOARD_LIVE_MS);
  dropBoard();
  resetLivePollState();
});

test('announcer render polls no faster than 10s and backs off toward 30s', () => {
  assert.ok(ANNOUNCER_POLL_MS >= 10000);
  assert.equal(pollDelay(ANNOUNCER_POLL_MS, 0, ANNOUNCER_POLL_MAX_MS), ANNOUNCER_POLL_MS);
  assert.equal(pollDelay(ANNOUNCER_POLL_MS, 1, ANNOUNCER_POLL_MAX_MS), 20000);
  assert.equal(pollDelay(ANNOUNCER_POLL_MS, 4, ANNOUNCER_POLL_MAX_MS), ANNOUNCER_POLL_MAX_MS);
  assert.equal(nextPollWait({
    hidden: true, baseMs: ANNOUNCER_POLL_MS, failures: 0, maxMs: ANNOUNCER_POLL_MAX_MS,
  }), null);
});

const flush = async () => {
  await Promise.resolve();
  await Promise.resolve();
};

test('a loop pauses while hidden, fetches on return, and backs off after errors', async () => {
  let hidden = false;
  let outcome = false;
  const timers = [];
  const live = () => timers.filter(t => !t.cleared);
  const loop = attachPollLoop({
    getBaseMs: () => TABLET_FAST_MS,
    run: async () => outcome,
    isHidden: () => hidden,
    immediate: true,
    setTimer: (_fn, ms) => {
      const id = timers.length;
      timers.push({ ms, id, cleared: false });
      return id;
    },
    clearTimer: (id) => { timers[id].cleared = true; },
  });
  await flush();
  assert.equal(live().length, 1);
  assert.equal(live()[0].ms, 10000);

  outcome = true;
  hidden = true;
  await loop.onVisibility();
  assert.equal(live().length, 0);

  hidden = false;
  await loop.onVisibility();
  assert.equal(live().length, 1);
  assert.equal(live()[0].ms, TABLET_FAST_MS);
  loop.stop();
  assert.equal(live().length, 0);
});

test('a thrown fetch stretches the next wait, and a new base replaces it', async () => {
  let base = TABLET_FAST_MS;
  const timers = [];
  const live = () => timers.filter(t => !t.cleared);
  const loop = attachPollLoop({
    getBaseMs: () => base,
    run: async () => { throw new Error('offline'); },
    immediate: true,
    setTimer: (_fn, ms) => {
      const id = timers.length;
      timers.push({ ms, cleared: false });
      return id;
    },
    clearTimer: (id) => { timers[id].cleared = true; },
  });
  await flush();
  assert.equal(live().at(-1).ms, 10000);
  base = IDLE_MS;
  loop.reschedule();
  assert.equal(live().length, 1);
  assert.equal(live()[0].ms, pollDelay(IDLE_MS, 1));
  loop.stop();
  assert.equal(live().length, 0);
});

test('the Live tab and the announcer share this loop', () => {
  const read = (rel) => readFileSync(new URL(rel, import.meta.url), 'utf8');
  const tablet = read('../src/components/live-tablet/DugoutTablet.jsx');
  const board = read('../src/components/Scoreboard.jsx');
  const announcer = read('../src/components/Announcer.jsx');
  assert.match(tablet, /registerLivePoller\('tablet'\)/);
  assert.match(board, /registerLivePoller\('scoreboard'\)/);
  assert.match(announcer, /ANNOUNCER_POLL_MS/);
  for (const src of [tablet, board, announcer]) assert.match(src, /attachPollLoop/);
  assert.doesNotMatch(tablet, /setInterval\(load/);
  assert.doesNotMatch(board, /setInterval\(fetchScoreboard/);
  assert.doesNotMatch(announcer, /setInterval\(\(\) => \{ if \(document\.visibilityState/);
});
