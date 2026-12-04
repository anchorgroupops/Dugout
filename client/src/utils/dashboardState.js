// Which banners the dashboard shows. The copy lives here so a node test can
// lock the offline and stale states without rendering React.

export const BACKEND_OFFLINE_TEXT = 'Backend offline — live data unavailable.';
export const OFFLINE_BANNER_TEXT = 'Currently working offline. Some features like Manual Sync and Voice Update are unavailable.';
export const OFFLINE_TAG = 'OFFLINE';

export function dashboardBanners({
  error = null,
  isOnline = true,
  staleSources = [],
  freshness = null,
  loading = false,
} = {}) {
  const sources = Array.isArray(staleSources) ? staleSources.filter(Boolean) : [];
  const banners = [];
  if (error) {
    banners.push({ kind: 'backend-offline', className: 'stale-banner', text: BACKEND_OFFLINE_TEXT });
  }
  if (!isOnline) {
    banners.push({ kind: 'offline', className: 'stale-banner offline-banner', text: OFFLINE_BANNER_TEXT });
  }
  if (sources.length) {
    banners.push({
      kind: 'stale-sources',
      className: 'stale-banner',
      text: `Data may be stale: ${sources.join(', ')}`,
    });
  }
  if (!loading && freshness?.warn) {
    banners.push({
      kind: 'freshness',
      className: 'stale-banner',
      role: 'status',
      text: freshness.warning || '',
    });
  }
  return banners;
}

export function freshnessStatus({ loading = false, freshness = null, staleSources = [], isOnline = true } = {}) {
  const sources = Array.isArray(staleSources) ? staleSources.filter(Boolean) : [];
  const showingCurrent = !loading && !freshness?.warn && sources.length === 0;
  let title = 'Data is not current';
  if (loading) title = 'Checking whether this data is current';
  else if (showingCurrent) title = 'Data is current';
  else if (freshness?.warning) title = freshness.warning;
  else if (sources.length) title = `Data is stale: ${sources.join(', ')}`;
  return {
    showingCurrent,
    title,
    dot: loading ? 'checking' : showingCurrent ? 'fresh' : 'stale',
    offlineTag: !isOnline,
    offlineLabel: OFFLINE_TAG,
  };
}

export function heroStatusLine({
  team = null,
  error = null,
  isCached = false,
  freshness = null,
  loadingTimedOut = false,
  cachedAt = null,
  formatWhen = (value) => value,
} = {}) {
  if (team) {
    const offlineSuffix = (error || isCached) ? '  \u26a0 offline' : '';
    const updated = freshness?.label || 'Last updated unknown';
    return `${team.league} \u2022 ${updated}${offlineSuffix}`;
  }
  if (loadingTimedOut || error) {
    const ts = cachedAt ? formatWhen(cachedAt) : 'unknown';
    return `Offline \u2014 last updated ${ts}`;
  }
  return 'Loading...';
}
