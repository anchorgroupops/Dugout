// How the tablet decides it is allowed to look current.
// The header name matches the Workbox plugin in vite.config.js.

export const CACHE_HEADER = 'X-Dugout-From-Cache';
// Same window as GAME_DAY_STALE_HOURS in tools/sync_daemon.py. /api/health
// sends game_day_stale_hours and that value wins when the request lands.
export const GAME_DAY_STALE_HOURS = 24;

export function fromServiceWorkerCache(res) {
  if (!res || typeof res.headers?.get !== 'function') return false;
  return res.headers.get(CACHE_HEADER) === '1';
}

/**
 * Where the roster on screen came from.
 * A live 200 that the service worker served from its cache is not live.
 */
export function teamDataOrigin({ liveOk = false, fromServiceWorker = false, usedStatic = false, usedLocal = false } = {}) {
  if (usedLocal) return 'local';
  if (usedStatic) return 'static';
  if (fromServiceWorker && liveOk) return 'service-worker';
  if (liveOk) return 'live';
  return 'missing';
}

export function relativePhrase(dateStr, now = Date.now()) {
  if (!dateStr) return '';
  const then = Date.parse(dateStr);
  if (Number.isNaN(then)) return '';
  const sec = Math.floor((now - then) / 1000);
  if (sec < 60) return 'just now';
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min} min ago`;
  const hrs = Math.floor(min / 60);
  if (hrs < 24) return `${hrs} hr${hrs > 1 ? 's' : ''} ago`;
  const days = Math.floor(hrs / 24);
  if (days < 7) return `${days} day${days > 1 ? 's' : ''} ago`;
  return new Date(then).toLocaleString('en-US', { timeZone: 'America/New_York' });
}

export function lastUpdatedLabel(dateStr, now = Date.now()) {
  const phrase = relativePhrase(dateStr, now);
  return phrase ? `Last updated ${phrase}` : 'Last updated unknown';
}

export function assessFreshness({
  origin = 'missing',
  serviceWorkerHit = false,
  preservedKeys = [],
  contentUpdatedAt = null,
  now = Date.now(),
  thresholdHours = GAME_DAY_STALE_HOURS,
  syncOk = null,
  swotOk = null,
  gameDayStale = null,
} = {}) {
  const keys = Array.isArray(preservedKeys) ? preservedKeys.filter(Boolean) : [];
  const fromCache = origin === 'local' || origin === 'static' || origin === 'service-worker' || serviceWorkerHit;
  let ageHours = null;
  let olderThanThreshold = false;
  const parsed = contentUpdatedAt ? Date.parse(contentUpdatedAt) : NaN;
  if (!Number.isNaN(parsed)) ageHours = (now - parsed) / 36e5;
  if (typeof gameDayStale === 'boolean') {
    olderThanThreshold = gameDayStale;
  } else if (contentUpdatedAt == null || Number.isNaN(parsed)) {
    olderThanThreshold = true;
  } else {
    olderThanThreshold = ageHours > thresholdHours;
  }
  const syncFailed = syncOk === false;
  const swotFailed = swotOk === false;
  const preserved = keys.length > 0;
  const warn = fromCache || preserved || olderThanThreshold || syncFailed || swotFailed;
  const state = {
    origin,
    serviceWorkerHit: Boolean(serviceWorkerHit),
    preservedKeys: keys,
    contentUpdatedAt: contentUpdatedAt || null,
    ageHours,
    olderThanThreshold,
    fromCache,
    preserved,
    syncFailed,
    swotFailed,
    warn,
    thresholdHours,
    label: lastUpdatedLabel(contentUpdatedAt, now),
  };
  state.warning = freshnessWarning(state);
  return state;
}

export function freshnessWarning(state) {
  const bits = [];
  if (state.origin === 'service-worker') bits.push('This copy came from the tablet cache.');
  else if (state.origin === 'static') bits.push('This copy came from the bundled snapshot.');
  else if (state.origin === 'local') bits.push('This copy came from data saved on this tablet.');
  else if (state.serviceWorkerHit) bits.push('Part of this data came from the tablet cache.');
  if (state.preserved) {
    bits.push(`Saved ${state.preservedKeys.join(', ')} is standing in for an empty fetch.`);
  }
  if (state.olderThanThreshold) {
    bits.push(state.contentUpdatedAt
      ? `GameChanger data is older than ${state.thresholdHours} hours.`
      : 'No GameChanger change time is available.');
  }
  if (state.syncFailed) bits.push('The last sync failed.');
  if (state.swotFailed) bits.push('The last SWOT run failed.');
  if (!bits.length && state.warn) bits.push('Data may not be current.');
  return bits.join(' ');
}
