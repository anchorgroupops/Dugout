import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  CACHE_HEADER,
  assessFreshness,
  fromServiceWorkerCache,
  teamDataOrigin,
} from '../src/utils/dataFreshness.js';

const NOW = Date.parse('2026-06-14T18:00:00-04:00');
const RECENT = '2026-06-14T06:00:00-04:00'; // 12h, inside the game-day window
const OLD = '2026-06-13T12:00:00-04:00'; // 30h

const fresh = (overrides = {}) => assessFreshness({
  origin: 'live',
  contentUpdatedAt: RECENT,
  now: NOW,
  syncOk: true,
  swotOk: true,
  gameDayStale: false,
  ...overrides,
});

test('a live fetch inside the window looks current', () => {
  const state = fresh();
  assert.equal(state.warn, false);
  assert.equal(state.label, 'Last updated 12 hrs ago');
  assert.equal(state.warning, '');
});

test('service worker, bundled snapshot, and saved roster each warn', () => {
  for (const origin of ['service-worker', 'static', 'local']) {
    const state = fresh({ origin });
    assert.equal(state.warn, true, origin);
    assert.equal(state.fromCache, true);
  }
  assert.match(fresh({ origin: 'service-worker' }).warning, /tablet cache/);
  assert.match(fresh({ origin: 'static' }).warning, /bundled snapshot/);
  assert.match(fresh({ origin: 'local' }).warning, /saved on this tablet/);
});

test('a successful cache fallback for an empty fetch is not hidden', () => {
  const state = fresh({ preservedKeys: ['schedule'] });
  assert.equal(state.warn, true);
  assert.match(state.warning, /schedule/);
});

test('part of a live payload from the service worker still warns', () => {
  const state = fresh({ serviceWorkerHit: true });
  assert.equal(state.origin, 'live');
  assert.equal(state.warn, true);
  assert.match(state.warning, /tablet cache/);
});

test('data older than the game-day window warns, and the server flag wins', () => {
  const older = fresh({ contentUpdatedAt: OLD, gameDayStale: null });
  assert.equal(older.olderThanThreshold, true);
  assert.match(older.warning, /older than 24 hours/);
  assert.equal(older.label, 'Last updated 1 day ago');

  const serverSaysStale = fresh({ gameDayStale: true });
  assert.equal(serverSaysStale.warn, true);
  const serverSaysFresh = assessFreshness({
    origin: 'live',
    contentUpdatedAt: OLD,
    now: NOW,
    syncOk: true,
    swotOk: true,
    gameDayStale: false,
  });
  assert.equal(serverSaysFresh.olderThanThreshold, false);
  assert.equal(serverSaysFresh.warn, false);
});

test('a missing change time does not look current', () => {
  const state = fresh({ contentUpdatedAt: null, gameDayStale: null });
  assert.equal(state.label, 'Last updated unknown');
  assert.equal(state.warn, true);
  assert.match(state.warning, /No GameChanger change time/);
});

test('a failed sync or SWOT run warns even when the files look new', () => {
  assert.match(fresh({ syncOk: false }).warning, /last sync failed/);
  assert.match(fresh({ swotOk: false }).warning, /last SWOT run failed/);
  assert.equal(fresh({ syncOk: null, swotOk: null }).warn, false);
});

test('the service worker plugin inlines the same cache header', () => {
  const vite = readFileSync(new URL('../vite.config.js', import.meta.url), 'utf8');
  assert.match(vite, new RegExp(`headers\\.set\\('${CACHE_HEADER}', '1'\\)`));
});

test('the cache header marks a service-worker response', () => {
  const hit = new Response('{}', { headers: { [CACHE_HEADER]: '1' } });
  const miss = new Response('{}');
  assert.equal(fromServiceWorkerCache(hit), true);
  assert.equal(fromServiceWorkerCache(miss), false);
  assert.equal(fromServiceWorkerCache(null), false);
});

test('origin prefers the fallback the tablet actually used', () => {
  assert.equal(teamDataOrigin({ liveOk: true, fromServiceWorker: true, usedLocal: true }), 'local');
  assert.equal(teamDataOrigin({ liveOk: true, usedStatic: true }), 'static');
  assert.equal(teamDataOrigin({ liveOk: true, fromServiceWorker: true }), 'service-worker');
  assert.equal(teamDataOrigin({ liveOk: true }), 'live');
  assert.equal(teamDataOrigin({}), 'missing');
});
