import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { CACHE_HEADER, assessFreshness } from '../src/utils/dataFreshness.js';
import { TEAM_STATIC_URL, hydrateTeam } from '../src/utils/hydrateTeam.js';
import {
  BACKEND_OFFLINE_TEXT,
  OFFLINE_BANNER_TEXT,
  OFFLINE_TAG,
  dashboardBanners,
  freshnessStatus,
  heroStatusLine,
} from '../src/utils/dashboardState.js';
import { walkupPlaybackUrl } from '../src/utils/announcerPicks.js';

const NOW = Date.parse('2026-06-14T18:00:00-04:00');
const RECENT = '2026-06-14T16:00:00-04:00';
const YT = 'dQw4w9WgXcQ';

function jsonRes(body, { ok = true, status = 200, headers = {} } = {}) {
  return {
    ok,
    status,
    headers: { get: (name) => headers[name.toLowerCase()] ?? headers[name] ?? null },
    json: async () => body,
  };
}

const apiRoster = { team_name: 'The Sharks', league: 'PCLL', roster: [{ name: 'Ada' }], last_updated: RECENT };
const staticRoster = { team_name: 'Snapshot', league: 'PCLL', roster: [{ name: 'Bea' }], last_updated: RECENT };
const savedRoster = { team_name: 'Saved', league: 'PCLL', roster: [{ name: 'Cara' }], last_updated: RECENT };

test('a live roster is used and the snapshot and saved copy are not touched', async () => {
  const calls = [];
  const loaded = await hydrateTeam({
    apiRes: jsonRes(apiRoster),
    fetchStatic: async (url) => { calls.push(url); return jsonRes(staticRoster); },
    readLocal: () => { calls.push('local'); return { team: savedRoster }; },
  });
  assert.deepEqual(calls, []);
  assert.equal(loaded.team.team_name, 'The Sharks');
  assert.equal(loaded.origin, 'live');
  assert.equal(loaded.usedStatic, false);
  assert.equal(loaded.usedLocal, false);
});

test('a failed API falls through to /data, and that source is flagged static', async () => {
  const calls = [];
  const loaded = await hydrateTeam({
    apiRes: jsonRes({ error: 'down' }, { ok: false, status: 503 }),
    fetchStatic: async (url) => { calls.push(url); return jsonRes(staticRoster); },
    readLocal: () => { calls.push('local'); return { team: savedRoster }; },
  });
  assert.deepEqual(calls, [TEAM_STATIC_URL]);
  assert.equal(TEAM_STATIC_URL, '/data/sharks/team.json');
  assert.equal(loaded.team.team_name, 'Snapshot');
  assert.equal(loaded.origin, 'static');
  assert.equal(loaded.usedLocal, false);
});

test('an API body with no roster is not treated as live', async () => {
  const loaded = await hydrateTeam({
    apiRes: jsonRes({ team_name: 'The Sharks' }),
    fetchStatic: async () => jsonRes(staticRoster),
    readLocal: () => { throw new Error('saved copy should stay unread'); },
  });
  assert.equal(loaded.origin, 'static');
  assert.equal(loaded.team.team_name, 'Snapshot');
});

test('a service-worker copy of a live response is flagged as the tablet cache', async () => {
  const loaded = await hydrateTeam({
    apiRes: jsonRes(apiRoster, { headers: { [CACHE_HEADER.toLowerCase()]: '1' } }),
    fetchStatic: async () => { throw new Error('snapshot should stay unread'); },
    readLocal: () => { throw new Error('saved copy should stay unread'); },
  });
  assert.equal(loaded.origin, 'service-worker');
  assert.equal(loaded.fromServiceWorker, true);
  assert.equal(loaded.team.team_name, 'The Sharks');
});

test('when the API and the snapshot both miss, the saved roster is the source', async () => {
  const calls = [];
  const loaded = await hydrateTeam({
    apiRes: null,
    fetchStatic: async (url) => { calls.push(url); return jsonRes(null, { ok: false, status: 404 }); },
    readLocal: () => { calls.push('local'); return { team: savedRoster }; },
  });
  assert.deepEqual(calls, [TEAM_STATIC_URL, 'local']);
  assert.equal(loaded.team.team_name, 'Saved');
  assert.equal(loaded.origin, 'local');
});

test('a snapshot that parses to nothing still gives way to the saved roster', async () => {
  const loaded = await hydrateTeam({
    apiRes: null,
    fetchStatic: async () => ({ ok: true, json: async () => null }),
    readLocal: () => ({ team: savedRoster }),
  });
  assert.equal(loaded.origin, 'local');
  assert.equal(loaded.team.team_name, 'Saved');
});

test('nothing available is flagged missing', async () => {
  const loaded = await hydrateTeam({
    apiRes: null,
    fetchStatic: async () => { throw new Error('offline'); },
    readLocal: () => null,
  });
  assert.equal(loaded.team, null);
  assert.equal(loaded.origin, 'missing');
});

test('the dashboard shows the backend-offline, offline, and stale banners', () => {
  const fresh = assessFreshness({
    origin: 'live', contentUpdatedAt: RECENT, now: NOW, syncOk: true, swotOk: true, gameDayStale: false,
  });
  const stale = assessFreshness({
    origin: 'static', contentUpdatedAt: RECENT, now: NOW, syncOk: true, swotOk: true, gameDayStale: false,
  });
  const quiet = dashboardBanners({ freshness: fresh, isOnline: true });
  assert.deepEqual(quiet, []);

  const banners = dashboardBanners({
    error: 'network',
    isOnline: false,
    staleSources: ['team.json', 'swot'],
    freshness: stale,
    loading: false,
  });
  assert.deepEqual(banners.map(b => b.kind), ['backend-offline', 'offline', 'stale-sources', 'freshness']);
  assert.equal(banners[0].text, BACKEND_OFFLINE_TEXT);
  assert.equal(banners[1].className, 'stale-banner offline-banner');
  assert.equal(banners[1].text, OFFLINE_BANNER_TEXT);
  assert.equal(banners[2].text, 'Data may be stale: team.json, swot');
  assert.match(banners[3].text, /bundled snapshot/);
  assert.equal(banners[3].role, 'status');

  const whileLoading = dashboardBanners({ freshness: stale, loading: true, staleSources: ['team.json'] });
  assert.deepEqual(whileLoading.map(b => b.kind), ['stale-sources']);
});

test('the status dot and the hero line follow the same offline and stale rules', () => {
  const fresh = assessFreshness({
    origin: 'live', contentUpdatedAt: RECENT, now: NOW, syncOk: true, swotOk: true, gameDayStale: false,
  });
  const current = freshnessStatus({ loading: false, freshness: fresh, isOnline: true });
  assert.equal(current.showingCurrent, true);
  assert.equal(current.dot, 'fresh');
  assert.equal(current.title, 'Data is current');
  assert.equal(current.offlineTag, false);

  const checking = freshnessStatus({ loading: true, freshness: fresh, isOnline: false });
  assert.equal(checking.dot, 'checking');
  assert.equal(checking.title, 'Checking whether this data is current');
  assert.equal(checking.offlineTag, true);
  assert.equal(checking.offlineLabel, OFFLINE_TAG);

  const staleSources = freshnessStatus({ loading: false, freshness: fresh, staleSources: ['schedule'], isOnline: true });
  assert.equal(staleSources.showingCurrent, false);
  assert.equal(staleSources.dot, 'stale');
  assert.equal(staleSources.title, 'Data is stale: schedule');

  const saved = assessFreshness({
    origin: 'local', contentUpdatedAt: RECENT, now: NOW, syncOk: true, swotOk: true, gameDayStale: false,
  });
  assert.match(heroStatusLine({
    team: { league: 'PCLL' }, error: null, isCached: true, freshness: saved,
  }), /PCLL • Last updated .+ offline/);
  assert.equal(heroStatusLine({
    team: null, error: 'down', cachedAt: RECENT, formatWhen: () => 'Jun 14',
  }), 'Offline — last updated Jun 14');
  assert.equal(heroStatusLine({ team: null }), 'Loading...');
});

test('walk-up playback resolves a video id to the gated mp3', () => {
  assert.equal(walkupPlaybackUrl(YT), `/audio/walkup/${YT}.mp3`);
  assert.equal(walkupPlaybackUrl(`/audio/walkup/${YT}.mp3`), `/audio/walkup/${YT}.mp3`);
  assert.equal(walkupPlaybackUrl(`https://www.youtube.com/watch?v=${YT}`), `/audio/walkup/${YT}.mp3`);
  assert.equal(walkupPlaybackUrl(`https://youtu.be/${YT}`), `/audio/walkup/${YT}.mp3`);
  assert.equal(walkupPlaybackUrl(`https://www.youtube.com/shorts/${YT}`), `/audio/walkup/${YT}.mp3`);
  assert.equal(walkupPlaybackUrl('/audio/music/07-jane/walk-up-hook.mp3'), '/audio/music/07-jane/walk-up-hook.mp3');
  assert.equal(walkupPlaybackUrl('https://cdn.example.com/song.mp3'), 'https://cdn.example.com/song.mp3');
  assert.equal(walkupPlaybackUrl('/audio/walkup/../secret.mp3'), '');
  assert.equal(walkupPlaybackUrl(''), '');
});

test('the dashboard and the announcer use these contracts', () => {
  const app = readFileSync(new URL('../src/App.jsx', import.meta.url), 'utf8');
  const announcer = readFileSync(new URL('../src/components/Announcer.jsx', import.meta.url), 'utf8');
  assert.match(app, /hydrateTeam\(/);
  assert.match(app, /dashboardBanners\(/);
  assert.match(app, /heroStatusLine\(/);
  assert.match(announcer, /walkupPlaybackUrl\(/);
});
