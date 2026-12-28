import { uid } from './ui.js';

const LS_KEY = 'trail.store.v1';
const NAV_KEY = 'cedar.nav.v1';

export function createState(storage = localStorage) {
  return {
    store: { sessions: [], cur: null },
    ws: null,
    tree: null,
    files: 0,
    open: new Set(),
    sel: null,
    selContent: '',
    wrap: storage.getItem('trace.wrap') === '1',
    kb: null,
    pending: null,
    busy: false,
    filter: '',
    cmdIdx: 0,
    cmdItems: [],
    user: null,
    booted: false,
    booting: null,
    animateAll: true,
    msgIds: new Set(),
    stepPrev: new Map(),
    stepChangedAt: new Map(),
    gateTimer: null,
    nav: { paths: [], expanded: {}, recentOpen: true },
    busySid: null,
    perm: 'ask',
  };
}

export function createSessions(S, req, storage = localStorage) {
  function userKey(key) {
    return key + '.u' + S.user.id;
  }

  function loadNav() {
    try {
      const d = JSON.parse(storage.getItem(userKey(NAV_KEY)) || 'null');
      if (d && Array.isArray(d.paths)) {
        return {
          paths: d.paths.filter((p) => typeof p === 'string' && p),
          expanded: (d.expanded && typeof d.expanded === 'object') ? d.expanded : {},
          recentOpen: d.recentOpen !== false,
        };
      }
    } catch (e) { /* 忽略损坏数据 */ }
    return { paths: [], expanded: {}, recentOpen: true };
  }
  function saveNav() {
    try { storage.setItem(userKey(NAV_KEY), JSON.stringify(S.nav)); } catch (e) { /* 忽略配额异常 */ }
  }
  function registerProject(path) {
    if (!path) return;
    let dirty = false;
    if (!S.nav.paths.includes(path)) { S.nav.paths.unshift(path); dirty = true; }
    if (S.nav.expanded[path] === undefined) { S.nav.expanded[path] = true; dirty = true; }
    if (dirty) saveNav();
  }

  function storeKey() {
    return S.user ? LS_KEY + '.u' + S.user.id : LS_KEY;
  }

  let syncTimer = null;
  function syncSessionsToCedarDisk() {
    if (!S.user || !Array.isArray(S.store.sessions)) return;
    const groups = {};
    for (const s of S.store.sessions) {
      const p = s.projectPath || S.ws;
      if (!p) continue;
      (groups[p] = groups[p] || []).push(s);
    }
    if (!Object.keys(groups).length) return;
    req('/api/sessions/sync', { groups }).catch(() => { /* 本地落盘失败不影响聊天 */ });
  }
  function scheduleCedarDiskSync() {
    if (!S.user) return;
    clearTimeout(syncTimer);
    syncTimer = setTimeout(syncSessionsToCedarDisk, 500);
  }

  function saveStore() {
    try { storage.setItem(storeKey(), JSON.stringify(S.store)); } catch (e) { /* 忽略配额异常 */ }
    scheduleCedarDiskSync();
  }

  function loadStore() {
    S.store = { sessions: [], cur: null };
    try {
      const key = storeKey();
      // 历史无账号键仅供首个本地账号迁移。
      const rawText = storage.getItem(key) || (S.user?.id === 1 ? storage.getItem(LS_KEY) : null);
      const raw = JSON.parse(rawText || 'null');
      if (raw && Array.isArray(raw.sessions)) S.store = raw;
    } catch (e) { /* 忽略损坏数据 */ }
    if (!S.store.sessions.length) S.store.sessions.push(newSession());
    if (!S.store.sessions.some((s) => s.id === S.store.cur)) S.store.cur = S.store.sessions[0].id;
  }

  function newSession() {
    return { id: uid(), title: '新会话', at: Date.now(), projectPath: S.ws || null, msgs: [] };
  }

  function cur() {
    return S.store.sessions.find((s) => s.id === S.store.cur) || S.store.sessions[0];
  }

  function cancelDiskSync() {
    clearTimeout(syncTimer);
  }

  return {
    userKey, loadNav, saveNav, registerProject, loadStore, saveStore,
    newSession, cur, scheduleCedarDiskSync, cancelDiskSync,
  };
}
