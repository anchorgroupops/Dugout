// Roster hydration for the dashboard. The API answer wins. A miss falls
// through to the bundled /data snapshot, then to the copy saved on the
// tablet. The source flag is what the stale banner trusts.

import { fromServiceWorkerCache, teamDataOrigin } from './dataFreshness.js';

export const TEAM_STATIC_URL = '/data/sharks/team.json';

function unusable(team) {
  return !team || (typeof team === 'object' && !team.roster);
}

export async function hydrateTeam({
  apiRes = null,
  fetchStatic,
  readLocal,
  fromCache = fromServiceWorkerCache,
} = {}) {
  let team = null;
  if (apiRes?.ok) {
    try { team = await apiRes.json(); } catch { team = null; }
  }
  let usedStatic = false;
  let usedLocal = false;
  if (unusable(team)) {
    try {
      const staticRes = await fetchStatic(TEAM_STATIC_URL);
      if (staticRes?.ok) {
        team = await staticRes.json();
        usedStatic = true;
      }
    } catch { /* snapshot missing or unreadable; try the saved copy */ }
    if (!team) {
      try {
        const parsed = readLocal?.();
        if (parsed?.team) {
          team = parsed.team;
          usedLocal = true;
        }
      } catch { /* storage disabled */ }
    }
  }
  const fromServiceWorker = Boolean(fromCache(apiRes));
  const liveOk = !usedStatic && !usedLocal && Boolean(apiRes?.ok && team?.roster);
  return {
    team: team ?? null,
    usedStatic,
    usedLocal,
    fromServiceWorker,
    origin: teamDataOrigin({ liveOk, fromServiceWorker, usedStatic, usedLocal }),
  };
}
