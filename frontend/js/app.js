/* ==========================================================================
   Cedar · 本地文件 Agent —— Console UI 2.0
   接口契约保持兼容：/api/chat /api/workspace* /api/files /api/read /api/delete /api/kb/*
   默认写入须经过人工审批；审批续跑复用 /api/chat（decisions / approve / deny）
   ========================================================================== */
import { $, $$, uid, hhmmss, relTime, esc, icon, el, baseName, copyText, toast } from './ui.js';
import { createApi } from './api.js';
import { planCard, retryRequest } from './plan.js';
import { createSessions, createState } from './sessions.js';
import { approvalCard, approvalMetaText, approvalPreviewHtml, beginDecision } from './approval.js';
import { createPreview } from './preview.js';
import { createKnowledgeBase } from './kb.js';

const inputEl = $('#chat-input');
const appEl = $('#app');
const blankEl = document.getElementById('blank');
const composerEl = document.querySelector('.stage .composer');
let authToken = localStorage.getItem('trace.authToken') || '';
let lastExpiryAt = 0;

const S = createState();
const { req, streamChat } = createApi(S, () => authToken, handleAuthExpired);
const {
  userKey, loadNav, saveNav, registerProject, loadStore, saveStore,
  newSession, cur, scheduleCedarDiskSync, cancelDiskSync,
} = createSessions(S, req);
const { clearPreview, preview } = createPreview(S, req);
const { pollKb, rebuildKb, stopKbPoll } = createKnowledgeBase(S, req);

function handleAuthExpired() {
  const hadUser = !!S.user;
  clearAuthToken();
  showAuthGate(hadUser ? '登录状态已过期，请重新登录' : '');
  if (hadUser && Date.now() - lastExpiryAt > 2500) {
    lastExpiryAt = Date.now();
    toast('登录状态已失效，请重新登录', 'err', 3600);
  }
}

function clearAuthToken() {
  authToken = '';
  try { localStorage.removeItem('trace.authToken'); } catch (e) {}
}

let confirmResolve = null;

function askConfirm({ title, text, okText = '确认删除' }) {
  return new Promise((resolve) => {
    if (confirmResolve) confirmResolve(false);
    confirmResolve = resolve;
    $('#confirm-title').textContent = title || '确认操作';
    $('#confirm-text').textContent = text || '';
    $('#confirm-ok').textContent = okText;
    $('#confirm-layer').hidden = false;
    setTimeout(() => $('#confirm-cancel').focus(), 0);
  });
}

function closeConfirm(val) {
  $('#confirm-layer').hidden = true;
  const fn = confirmResolve;
  confirmResolve = null;
  if (fn) fn(!!val);
}

$('#confirm-cancel').addEventListener('click', () => closeConfirm(false));
$('#confirm-ok').addEventListener('click', () => closeConfirm(true));
$('[data-close-layer="confirm"]').addEventListener('click', () => closeConfirm(false));

/* ── 轻量安全 Markdown（先转义，不注入原始 HTML） ───────────────────── */

function inlineMd(s) {
  return esc(s)
    .replace(/`([^`\n]+)`/g, '<code class="md-inline">$1</code>')
    .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
}

function renderRich(raw) {
  const parts = String(raw || '').split('```');
  return parts.map((seg, idx) => {
    if (idx % 2 === 1) {
      const clean = seg.replace(/^(?:python|py|javascript|js|typescript|ts|json|bash|sh|shell|html|css|sql|java|go|rust|text|plaintext|yaml|yml)\n/i, '').replace(/\n$/, '');
      return `<pre><code>${esc(clean)}</code></pre>`;
    }
    const out = [];
    let buf = [];
    let listType = null;
    let listItems = [];

    const flushP = () => {
      if (buf.length) { out.push(`<p>${buf.map(inlineMd).join('<br>')}</p>`); buf = []; }
    };
    const flushList = () => {
      if (listItems.length) {
        out.push(`<${listType}>${listItems.map((x) => `<li>${inlineMd(x)}</li>`).join('')}</${listType}>`);
        listItems = [];
      }
      listType = null;
    };

    seg.split('\n').forEach((line) => {
      const t = line.trim();
      if (!t) { flushP(); flushList(); return; }
      const h = t.match(/^#{1,4}\s+(.+)$/);
      const ul = line.match(/^\s*[-*•]\s+(.+)$/);
      const ol = line.match(/^\s*\d+[.、]\s+(.+)$/);
      if (h) { flushP(); flushList(); out.push(`<h4>${inlineMd(h[1])}</h4>`); return; }
      if (ul || ol) {
        flushP();
        const type = ul ? 'ul' : 'ol';
        if (listType && listType !== type) flushList();
        listType = type;
        listItems.push((ul || ol)[1]);
        return;
      }
      flushList();
      buf.push(line);
    });
    flushP(); flushList();
    return out.join('');
  }).join('');
}

function bumpText(node, val) {
  if (!node) return;
  const s = String(val);
  if (node.textContent !== s) {
    node.textContent = s;
    if (node.animate) node.animate([{ transform: 'scale(1.2)', opacity: .55 }, { transform: 'scale(1)', opacity: 1 }], { duration: 260, easing: 'cubic-bezier(.22,1,.36,1)' });
  }
}

function closeDrawers() {
  document.body.classList.remove('rail-open', 'insp-open');
}

function newChat() {
  const s = newSession();
  S.store.sessions.unshift(s);
  S.store.cur = s.id;
  S.pending = null;
  S.animateAll = true;
  S.msgIds = new Set();
  saveStore();
  renderSessions();
  renderHead();
  renderStream();
  renderChanges();
  closeDrawers();
  inputEl.focus();
}

/* ── 会话列表与顶栏 ─────────────────────────────────────────────────── */

function renderSessions() {
  const box = $('#sessions');
  const q = ($('#sess-q').value || '').trim().toLowerCase();
  const match = (s) => !q || (s.title || '').toLowerCase().includes(q);
  const byAt = (a, b) => (b.at || 0) - (a.at || 0);
  const effPath = (s) => s.projectPath || S.ws || null;
  box.innerHTML = '';

  const buildRow = (s, icName) => {
    const row = el('div', 'p-sess' + (s.id === S.store.cur ? ' on' : ''));
    row.setAttribute('role', 'button');
    row.tabIndex = 0;
    row.title = s.title || '新会话';
    const running = S.busy && (s.id === S.store.cur || s.id === S.busySid);
    row.innerHTML =
      `<span class="ps-ico">${icon(icName)}</span>` +
      `<span class="t">${esc(s.title || '新会话')}</span>` +
      (running ? '<span class="row-spin" aria-label="正在执行"></span>' : '') +
      `<button class="x" title="删除会话" aria-label="删除会话">${icon('x')}</button>`;

    const go = () => {
      const doOpen = () => {
        if (s.id !== S.store.cur) {
          S.store.cur = s.id;
          S.pending = null;
          S.animateAll = true;
          S.msgIds = new Set();
          saveStore();
          renderSessions();
          renderHead();
          renderStream();
          renderChanges();
          syncPendingFromStore();
        }
        closeDrawers();
      };
      const targetPath = s.projectPath;
      if (targetPath && S.ws && targetPath !== S.ws) {
        if (S.busy) { toast('当前有任务执行中，完成后再切换项目对话', 'err'); return; }
        applyWsPath(targetPath, { silent: true }).then((ok) => { if (ok) doOpen(); });
        return;
      }
      doOpen();
    };
    row.addEventListener('click', go);
    row.addEventListener('keydown', (e) => {
      if (e.target.closest('button')) return;
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); }
    });
    row.querySelector('.x').addEventListener('click', (e) => {
      e.stopPropagation();
      deleteSession(s.id);
    });
    return row;
  };

  // 项目文件夹分组（当前工作区置顶，其余按添加顺序）
  const projPaths = S.ws ? [S.ws, ...S.nav.paths.filter((p) => p !== S.ws)] : S.nav.paths.slice();

  projPaths.forEach((path) => {
    const isCur = path === S.ws;
    const items = S.store.sessions.filter((s) => effPath(s) === path).sort(byAt).filter(match);
    if (q && !items.length) return;
    const isOpen = q ? true : (S.nav.expanded[path] === undefined ? isCur : !!S.nav.expanded[path]);

    const itemWrap = el('div', 'proj-item' + (isOpen ? ' open' : '') + (isCur ? ' cur' : ''));
    const pr = el('div', 'proj-row');
    pr.setAttribute('role', 'button');
    pr.tabIndex = 0;
    pr.title = path + (isCur ? '\n当前工作目录（点击收起/展开）' : '\n点击展开并设为当前工作目录');
    pr.innerHTML =
      `<span class="p-ic">${icon(isOpen ? 'folderopen' : 'folder')}</span>` +
      `<span class="p-name">${esc(baseName(path) || path)}</span>` +
      (!isCur ?
        `<span class="p-hover">` +
          `<button class="ph-btn p-rm" type="button" title="从项目列表移除（不删除文件）" aria-label="从项目列表移除">${icon('x')}</button>` +
        `</span>` : '') +
      `<span class="p-chev">${icon('caretright')}</span>` +
      `<button class="p-add-chat" type="button" title="在此项目下新建对话" aria-label="在此项目下新建对话">${icon('plus')}</button>`;

    const toggleProject = () => {
      if (isCur) {
        S.nav.expanded[path] = !isOpen;
        saveNav();
        renderSessions();
        return;
      }
      if (isOpen) {
        S.nav.expanded[path] = false;
        saveNav();
        renderSessions();
        return;
      }
      S.nav.expanded[path] = true;
      saveNav();
      renderSessions();
      if (!S.busy) applyWsPath(path, { silent: false });
      else toast('任务执行中，暂不切换工作目录');
    };
    pr.addEventListener('click', (e) => { if (!e.target.closest('button')) toggleProject(); });
    pr.addEventListener('keydown', (e) => {
      if (e.target !== pr) return;
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggleProject(); }
    });

    if (!isCur) {
      pr.querySelector('.p-rm').addEventListener('click', (e) => {
        e.stopPropagation();
        S.nav.paths = S.nav.paths.filter((x) => x !== path);
        delete S.nav.expanded[path];
        saveNav();
        renderSessions();
      });
    }
    pr.querySelector('.p-add-chat').addEventListener('click', (e) => {
      e.stopPropagation();
      enterHome('chat', path);
    });
    itemWrap.appendChild(pr);

    if (isOpen) {
      const kids = el('div', 'proj-children');
      items.forEach((s) => kids.appendChild(buildRow(s, 'term')));
      if (!items.length) kids.appendChild(el('div', 'proj-empty', '暂无对话，点项目右侧 + 新建'));
      itemWrap.appendChild(kids);
    }
    box.appendChild(itemWrap);
  });

  // 最近 ›（独立列出全部最近历史，与项目下展开的历史同时显示、互不去重）
  const recentItems = S.store.sessions.slice().sort(byAt).filter(match);
  const rOpen = q ? true : S.nav.recentOpen;
  const rSec = el('div', 'recent-sec' + (rOpen ? ' open' : ''));
  const rHead = el('div', 'recent-head');
  rHead.setAttribute('role', 'button');
  rHead.tabIndex = 0;
  rHead.setAttribute('aria-expanded', String(rOpen));
  rHead.innerHTML =
    `<span>最近</span><span class="r-chev">${icon('caretright')}</span>` +
    `<span class="sec-count mono" id="sess-count">${S.store.sessions.length}</span>`;
  const toggleRecent = () => {
    S.nav.recentOpen = !S.nav.recentOpen;
    saveNav();
    renderSessions();
  };
  rHead.addEventListener('click', toggleRecent);
  rHead.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggleRecent(); } });
  rSec.appendChild(rHead);

  if (rOpen) {
    const rl = el('div', 'recent-list');
    recentItems.forEach((s) => rl.appendChild(buildRow(s, 'file')));
    if (!recentItems.length) rl.appendChild(el('div', 'proj-empty', q ? '没有匹配的会话' : '暂无最近对话'));
    rSec.appendChild(rl);
  }
  box.appendChild(rSec);
}

function deleteSession(id) {
  const i = S.store.sessions.findIndex((x) => x.id === id);
  if (i < 0) return;
  S.store.sessions.splice(i, 1);
  if (!S.store.sessions.length) S.store.sessions.push(newSession());
  if (S.store.cur === id) S.store.cur = S.store.sessions[0].id;
  S.pending = null;
  saveStore();
  renderSessions();
  renderHead();
  renderStream();
  renderChanges();
  toast('会话已删除');
}

function sessionDisplayTitle(s) {
  const t = (s && s.title || '').replace(/\s+/g, ' ').trim();
  return t || '新会话';
}

function renderHead() {
  const s = cur();
  $('#sess-title').textContent = sessionDisplayTitle(s);
  $('#sess-id').textContent = s.id.slice(0, 8);
}

/* ── 消息流、轨迹与审批卡 ───────────────────────────────────────────── */

function pushMsg(m) {
  const s = cur();
  if (!m.time) m.time = hhmmss();
  s.msgs.push(m);
  const isDefaultTitle = !s.title || s.title === '新会话' || s.title === '新工作任务';
  if (m.role === 'u' && isDefaultTitle) {
    s.title = m.text.replace(/\s+/g, ' ').trim().slice(0, 28) || '新会话';
  }
  s.at = Date.now();
  saveStore();
  renderSessions();
}

function renderStats() {
  const s = cur();
  let calls = 0, wait = 0, block = 0;
  s.msgs.forEach((m) => {
    (m.steps || []).forEach((st) => {
      calls++;
      if (st.state === 'deny') block++;
    });
    if (m.approval && !m.approval.done) wait += m.approval.items.length;
  });
  bumpText($('#stat-calls'), calls);
  bumpText($('#stat-wait'), wait);
  bumpText($('#stat-block'), block);

  const btn = $('#open-batch');
  btn.style.visibility = wait > 0 ? 'visible' : 'hidden';
  if (wait > 0) btn.innerHTML = `${icon('warn')}审批 ${wait} 项`;
}

function stepRow(st) {
  const map = { wait: 'clock', write: 'git', ok: 'check', deny: 'x', run: 'refresh', err: 'warn' };
  const label = { wait: '待确认', write: '已写入', ok: '完成', deny: '已拒绝', run: '执行中', err: '失败' };
  const stKey = st.state || 'ok';
  const row = el('div', 'step ' + stKey);
  row.innerHTML =
    `<span class="sic">${icon(map[stKey] || 'check')}</span>` +
    `<span class="t" title="${esc(st.tool)}">${esc(st.tool || 'write_file')}</span>` +
    `<span class="d" title="${esc(st.desc)}">${esc(st.desc)}</span>` +
    `<span class="st">${label[stKey] || '完成'}</span>` +
    `<span class="tm">${esc(st.time || '')}</span>`;
  return row;
}

function buildThinkEl(m) {
  const card = el('div', 'think' + (m.thinkCollapsed ? ' closed' : '') + (m.streaming ? ' live' : ''));
  const hd = el('button', 'th-hd');
  hd.type = 'button';
  const title = m.streaming
    ? (m.text ? '正在生成回答…' : (m.status || '思考中…'))
    : '思考过程';
  const meta = m.thinkMs ? `用时 ${(m.thinkMs / 1000).toFixed(1)}s` : (m.thinking ? `${m.thinking.length} 字` : '');
  hd.innerHTML =
    `<span class="th-ic">${icon('sparkle')}</span>` +
    `<span class="th-title">${esc(title)}</span>` +
    (meta ? `<span class="th-meta">${esc(meta)}</span>` : '') +
    `<span class="chev">${icon('caretdown')}</span>`;
  const body = el('div', 'th-bd');
  const inner = el('div', 'th-in');
  const txt = el('div', 'th-txt' + (!m.thinking ? ' placeholder' : ''));
  txt.textContent = m.thinking || '正在加载本地模型、规划下一步行动…';
  inner.appendChild(txt);
  body.appendChild(inner);
  hd.addEventListener('click', () => {
    m.thinkCollapsed = !m.thinkCollapsed;
    card.classList.toggle('closed', m.thinkCollapsed);
    saveStore();
  });
  card.append(hd, body);
  return card;
}

function sealThinkSegments(m) {
  (m.timeline || []).forEach((sg) => {
    if ((sg.kind === 'round' || sg.kind === 'think') && !sg.sealed) {
      sg.sealed = true;
      sg.live = false;
      sg.collapsed = true;
      if (sg._start) sg.ms = Math.max(50, Date.now() - sg._start);
    }
  });
}

function ensureRoundSeg(m) {
  if (!Array.isArray(m.timeline)) m.timeline = [];
  const last = m.timeline[m.timeline.length - 1];
  if (last && last.kind === 'round' && !last.sealed) return last;
  const seg = {
    kind: 'round', text: '', steps: [],
    collapsed: false, sealed: false, ms: null, _start: Date.now(),
  };
  m.timeline.push(seg);
  return seg;
}

function pushStepToTimeline(m, st) {
  const seg = ensureRoundSeg(m);
  if (!seg.steps.some((x) => x === st || (st.tcId && x.tcId === st.tcId))) seg.steps.push(st);
}

function cleanupTimeline(m, keepOpen) {
  sealThinkSegments(m);
  if (Array.isArray(m.timeline)) {
    m.timeline = m.timeline.filter((sg) => {
      if (sg.kind === 'round') return !!sg.text.trim() || !!(sg.steps && sg.steps.length);
      if (sg.kind === 'think') return !!sg.text.trim();
      return !!(sg.steps && sg.steps.length);
    });
    if (keepOpen) {
      for (let i = m.timeline.length - 1; i >= 0; i--) {
        if (m.timeline[i].kind === 'round') { m.timeline[i].collapsed = false; break; }
      }
    }
  }
}

function buildRoundSegEl(seg, m) {
  const live = !!(m.streaming && !seg.sealed);
  const nSteps = (seg.steps || []).length;
  const card = el('div', 'think round-think' + (seg.collapsed ? ' closed' : '') + (live ? ' live' : ''));
  const hd = el('button', 'th-hd');
  hd.type = 'button';
  const title = live ? '思考中' : '思考过程';
  const meta = live
    ? [seg.text ? `${seg.text.length} 字` : '', nSteps ? `${nSteps} 个工具` : ''].filter(Boolean).join(' · ')
    : [seg.ms ? `${(seg.ms / 1000).toFixed(1)}s` : '', `${seg.text.length} 字`, nSteps ? `${nSteps} 个工具` : ''].filter(Boolean).join(' · ');
  hd.innerHTML =
    `<span class="th-ic">${icon('sparkle')}</span>` +
    `<span class="th-title">${esc(title)}</span>` +
    (meta ? `<span class="th-meta">${esc(meta)}</span>` : '') +
    `<span class="chev">${icon('caretdown')}</span>`;
  const body = el('div', 'th-bd');
  const inner = el('div', 'th-in');
  if (seg.text || live) {
    const txt = el('div', 'th-txt' + (!seg.text ? ' placeholder' : ''));
    if (seg.text) txt.textContent = seg.text;
    else txt.innerHTML = '<span>正在加载本地模型、规划下一步行动…</span><span class="dots th-dots"><i></i><i></i><i></i></span>';
    inner.appendChild(txt);
  }
  if (nSteps) {
    const tbox = el('div', 'th-tools');
    seg.steps.forEach((st) => tbox.appendChild(stepRow(st)));
    inner.appendChild(tbox);
  }
  body.appendChild(inner);
  hd.addEventListener('click', () => {
    seg.collapsed = !seg.collapsed;
    card.classList.toggle('closed', seg.collapsed);
    saveStore();
  });
  card.append(hd, body);
  return card;
}

// 兼容历史消息里的旧分段格式
function buildThinkSegEl(seg, m, isLast) {
  const live = !!(m.streaming && !seg.sealed && isLast);
  const card = el('div', 'think' + (seg.collapsed ? ' closed' : '') + (live ? ' live' : ''));
  const hd = el('button', 'th-hd');
  hd.type = 'button';
  const title = live ? '思考中' : '思考过程';
  const meta = live
    ? (seg.text ? `${seg.text.length} 字` : '')
    : `${seg.ms ? (seg.ms / 1000).toFixed(1) + 's · ' : ''}${seg.text.length} 字`;
  hd.innerHTML =
    `<span class="th-ic">${icon('sparkle')}</span>` +
    `<span class="th-title">${esc(title)}</span>` +
    (meta ? `<span class="th-meta">${esc(meta)}</span>` : '') +
    `<span class="chev">${icon('caretdown')}</span>`;
  const body = el('div', 'th-bd');
  const inner = el('div', 'th-in');
  const txt = el('div', 'th-txt' + (!seg.text ? ' placeholder' : ''));
  txt.textContent = seg.text || '正在分析上下文并规划下一步行动…';
  inner.appendChild(txt);
  body.appendChild(inner);
  hd.addEventListener('click', () => {
    seg.collapsed = !seg.collapsed;
    card.classList.toggle('closed', seg.collapsed);
    saveStore();
  });
  card.append(hd, body);
  return card;
}

function buildThinkLoadingEl(m) {
  const card = el('div', 'think live loading');
  card.innerHTML =
    `<div class="th-hd" style="cursor:default">` +
      `<span class="th-ic">${icon('sparkle')}</span>` +
      `<span class="th-title">思考中</span>` +
      `<span class="chev">${icon('caretdown')}</span>` +
    `</div>` +
    `<div class="th-bd"><div class="th-in"><div class="th-txt placeholder">` +
      `<span>正在加载本地模型、规划下一步行动…</span>` +
      `<span class="dots th-dots"><i></i><i></i><i></i></span>` +
    `</div></div></div>`;
  return card;
}

function buildTraceEl(m) {
  const t = el('div', 'trace' + (m.traceClosed ? ' closed' : '') + (m.incomplete ? ' incomplete' : ''));
  const doneCount = m.steps.filter((x) => x.state === 'ok' || x.state === 'write').length;
  const failCount = m.steps.filter((x) => x.state === 'err' || x.state === 'deny').length;
  const runCount = m.steps.filter((x) => x.state === 'run').length;
  const hd = el('button', 'hd');
  hd.type = 'button';
  const incompleteBadge = m.incomplete ? `<span class="incomplete-badge">${icon('warn')}未完全完成</span>` : '';
  hd.innerHTML =
    `<span class="t-ic">${icon('term')}</span><span>工具调用轨迹</span>` + incompleteBadge +
    `<span class="meta">${m.steps.length} 步${doneCount ? ` · ${doneCount} 完成` : ''}` +
    `${failCount ? ` · <em class="meta-err">${failCount} 未成功</em>` : ''}${runCount ? ` · ${runCount} 执行中` : ''}</span>` +
    `<span class="chev">${icon('caretdown')}</span>`;
  const tb = el('div', 'trace-body');
  const inner = el('div', 'trace-inner');
  m.steps.forEach((st, j) => {
    const r = stepRow(st);
    const key = m.id + ':' + j + ':' + (st.tool || '');
    const state = st.state || 'ok';
    const prev = S.stepPrev.get(key);
    if (prev && prev !== state) S.stepChangedAt.set(key, Date.now());
    S.stepPrev.set(key, state);
    if (Date.now() - (S.stepChangedAt.get(key) || 0) < 1200) r.classList.add('changed');
    inner.appendChild(r);
  });
  tb.appendChild(inner);
  hd.addEventListener('click', () => {
    m.traceClosed = !m.traceClosed;
    t.classList.toggle('closed', m.traceClosed);
    if (!m.streaming) saveStore();
  });
  t.append(hd, tb);
  return t;
}

function buildMsgEl(m, doAll) {
  const fresh = !S.msgIds.has(m.id);
  S.msgIds.add(m.id);
  const isU = m.role === 'u';
  const wrap = el('div', 'msg ' + (isU ? 'u' : 'a') + ((fresh || doAll) ? ' enter' : ''));
  wrap.dataset.mid = m.id;
  const who = el('div', 'who');
  who.innerHTML = isU
    ? `<span>你</span>${m.time ? `<span class="msg-time">${esc(m.time)}</span>` : ''}`
    : `<span class="avatar">${icon('sparkle')}</span><span>Cedar</span>${m.time ? `<span class="msg-time">${esc(m.time)}</span>` : ''}`;

  wrap.appendChild(who);

  const useTl = !isU && Array.isArray(m.timeline);
  if (useTl) {
    m.timeline.forEach((seg, idx) => {
      const isLast = idx === m.timeline.length - 1;
      if (seg.kind === 'round') {
        wrap.appendChild(buildRoundSegEl(seg, m));
      } else if (seg.kind === 'think') {
        if (!seg.text.trim() && !(m.streaming && !seg.sealed && isLast)) return;
        wrap.appendChild(buildThinkSegEl(seg, m, isLast));
      } else if (seg.kind === 'tools' && seg.steps && seg.steps.length) {
        const tbox = el('div', 'tl-tools');
        seg.steps.forEach((st) => tbox.appendChild(stepRow(st)));
        wrap.appendChild(tbox);
      }
    });
    const lastSeg = m.timeline[m.timeline.length - 1];
    const hasLiveThinkTail = !!(lastSeg && (lastSeg.kind === 'round' || lastSeg.kind === 'think') && !lastSeg.sealed);
    if (m.streaming && !hasLiveThinkTail && !m.text) wrap.appendChild(buildThinkLoadingEl(m));
  } else if (!isU && (m.thinking || m.streaming)) {
    wrap.appendChild(buildThinkEl(m));
  }

  if (m.text) {
    const b = el('div', 'bub' + (m.err ? ' err' : ''));
    if (isU || m.err) b.textContent = m.text;
    else b.innerHTML = renderRich(m.text) + (m.streaming ? '<span class="stream-cursor"></span>' : '');
    wrap.appendChild(b);
  }

  if (!isU && m.plan?.items?.length && !m.approval?.done) {
    const retry = retryRequest(m, cur(), S.ws) ? () => retryFailed(m) : null;
    wrap.appendChild(planCard(m.plan, retry));
  }

  if (useTl && m.incomplete) {
    const inc = el('div', 'tl-incomplete', `${icon('warn')}<span>任务未完全完成 · 请以实际工具轨迹和文件状态为准</span>`);
    wrap.appendChild(inc);
  }
  if (!useTl && m.steps && m.steps.length) wrap.appendChild(buildTraceEl(m));

  if (m.approval && !m.approval.done) wrap.appendChild(approvalCard(m, decide, saveStore));

  const denied = (m.steps || []).filter((x) => x.state === 'deny');
  if (denied.length) {
    const blk = el('div', 'blocked');
    blk.innerHTML = `<b>${icon('shield')}已拦截 ${denied.length} 处写入</b>` +
      `拒绝的项没有落盘，原文件保持不变。拒绝结果已回传给 Agent，可以继续对话调整方案。`;
    wrap.appendChild(blk);
  }
  if (isU && m.text) {
    const uFoot = el('div', 'u-msg-actions');
    const ucp = el('button', 'u-copy-btn', icon('copy'));
    ucp.type = 'button';
    ucp.title = '复制这条输入';
    ucp.setAttribute('aria-label', '复制这条输入');
    ucp.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (await copyText(m.text)) {
        ucp.classList.add('done');
        ucp.innerHTML = icon('check');
        toast('输入内容已复制到剪贴板');
        setTimeout(() => { if (ucp.isConnected) { ucp.classList.remove('done'); ucp.innerHTML = icon('copy'); } }, 1500);
      }
    });
    uFoot.appendChild(ucp);
    wrap.appendChild(uFoot);
  }
  if (!isU && m.text && !m.err) {
    const foot = el('div', 'msg-actions');
    const cp = el('button', 'copy-msg', `${icon('copy')}<span>复制</span>`);
    cp.type = 'button';
    cp.title = '复制回复内容';
    cp.addEventListener('click', async () => {
      if (await copyText(m.text)) {
        cp.classList.add('done');
        cp.innerHTML = `${icon('copy')}<span>已复制</span>`;
        toast('回复已复制到剪贴板');
        setTimeout(() => { if (cp.isConnected) { cp.classList.remove('done'); cp.innerHTML = `${icon('copy')}<span>复制</span>`; } }, 1500);
      }
    });
    foot.appendChild(cp);
    wrap.appendChild(foot);
  }
  return wrap;
}

let livePaintTimer = null;
function paintLive(session, m, immediate) {
  const run = () => {
    livePaintTimer = null;
    if (cur().id !== session.id) return;
    const box = $('#stream');
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 160;
    const old = box.querySelector(`[data-mid="${m.id}"]`);
    const next = buildMsgEl(m, false);
    if (old) old.replaceWith(next); else box.appendChild(next);
    if (nearBottom) box.scrollTop = box.scrollHeight;
    renderStats();
  };
  if (immediate) {
    if (livePaintTimer) { clearTimeout(livePaintTimer); livePaintTimer = null; }
    run();
    return;
  }
  if (!livePaintTimer) livePaintTimer = setTimeout(run, 45);
}

function renderStream() {
  const box = $('#stream');
  const s = cur();
  const doAll = S.animateAll;
  const homeEl = $('#home-stage');
  const composerDock = $('#composer-dock');
  const homeSlot = $('#home-composer-slot');
  if (!s.msgs.length) {
    box.innerHTML = '';
    box.appendChild(blankEl);
    blankEl.hidden = true;
    box.hidden = true;
    if (homeEl && homeSlot && composerEl) {
      homeEl.hidden = false;
      if (composerEl.parentElement !== homeSlot) homeSlot.appendChild(composerEl);
    }
    document.body.classList.add('home-mode');
    closeProjPillMenu();
    closePermMenu();
    syncPermUI();
    inputEl.placeholder = S.homeIntent === 'task' ? '描述你的工作目标，Cedar 将拆解并执行…' : '和 Cedar 聊聊你想做的事…';
    syncProjPill();
    autoGrow();
    renderStats();
    S.animateAll = false;
    return;
  }
  if (homeEl) homeEl.hidden = true;
  box.hidden = false;
  document.body.classList.remove('home-mode');
  closeProjPillMenu();
  closePermMenu();
  syncPermUI();
  if (composerDock && composerEl && composerEl.parentElement !== composerDock) composerDock.appendChild(composerEl);
  inputEl.placeholder = '描述你想让 Agent 完成的任务…  @ 文件路径可直接作为上下文';
  blankEl.hidden = true;
  box.innerHTML = '';
  box.appendChild(blankEl);
  s.msgs.forEach((m) => box.appendChild(buildMsgEl(m, doAll)));

  if (S.busy && !s.msgs.some((x) => x.streaming)) {
    const t = el('div', 'msg a');
    t.innerHTML = `<div class="who"><span class="avatar">${icon('sparkle')}</span>Cedar</div><div class="typing"><span>正在推理与调用 MCP 工具</span><span class="dots"><i></i><i></i><i></i></span></div>`;
    box.appendChild(t);
  }

  S.animateAll = false;
  box.scrollTop = box.scrollHeight;
  renderStats();
}

/* ── 对话与审批续跑 ─────────────────────────────────────────────────── */

function syncSendBtn() {
  const btn = $('#chat-send');
  if (!btn) return;
  if (S.busy) {
    btn.disabled = false;
    btn.classList.add('is-stop');
    btn.innerHTML = `<svg class="ic" viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor"/></svg><span>停止</span>`;
    btn.title = '停止当前任务';
  } else {
    btn.disabled = !(inputEl.value || '').trim();
    btn.classList.remove('is-stop');
    btn.innerHTML = `<span>发送</span><svg class="ic"><use href="#i-arrowright"/></svg>`;
    btn.title = '发送（Enter）';
  }
}

function setBusy(v) {
  S.busy = v;
  S.busySid = v ? S.store.cur : null;
  renderSessions();
  inputEl.disabled = v;
  syncSendBtn();
}

function noteErr(e) {
  const raw = e.message || String(e);
  let text = raw;
  if (/quota|403/i.test(raw)) {
    text = '模型拒绝调用：' + raw + '\n\n请检查 .env 中 LLM_API_KEY 的额度与「仅用免费额度」开关，再重发这一句。';
  } else if (/401|unauthorized/i.test(raw)) {
    text = '模型鉴权失败：' + raw + '\n\n请检查 .env 中的 LLM_API_KEY 是否有效。';
  }
  pushMsg({ id: uid(), role: 'a', text: '请求失败：' + text, err: true });
  renderStream();
  toast('请求失败：' + raw.slice(0, 80), 'err', 4200);
}

let activeAbort = null;

async function runStreamTurn(body, session) {
  const m = {
    id: uid(), role: 'a', text: '', steps: [], thinking: '', timeline: [],
    thinkCollapsed: false, traceClosed: false, streaming: true,
    status: '正在连接本地模型…', thinkStart: Date.now(), time: hhmmss(),
  };
  session.msgs.push(m);
  session.at = Date.now();
  saveStore();
  renderSessions();
  if (cur().id === session.id) renderStream();
  setBusy(true);

  const ctrl = new AbortController();
  activeAbort = ctrl;
  let doneEv = null;
  let errEv = null;

  try {
    await streamChat(body.message ? { ...body, perm: S.perm } : body, (ev) => {
      switch (ev.type) {
        case 'status':
          m.status = ev.label || m.status;
          if (ev.label && /第\s*\d+\s*轮/.test(ev.label)) {
            sealThinkSegments(m);
            ensureRoundSeg(m);
          }
          break;
        case 'think_delta': {
          const seg = ensureRoundSeg(m);
          seg.text += (ev.delta || '');
          break;
        }
        case 'think_note':
          if (ev.text) {
            const seg = ensureRoundSeg(m);
            const sep = seg.text && !seg.text.endsWith('\n') ? '\n' : '';
            seg.text += sep + ev.text;
          }
          break;
        case 'tool_start': {
          let st = m.steps.find((s) => s.tcId && s.tcId === ev.id);
          if (!st) {
            st = { tcId: ev.id, tool: ev.tool, desc: ev.desc || '', state: 'run', time: hhmmss() };
            m.steps.push(st);
          } else {
            st.state = 'run';
            if (ev.desc) st.desc = ev.desc;
          }
          pushStepToTimeline(m, st);
          break;
        }
        case 'tool_end': {
          let st = m.steps.find((s) => s.tcId && s.tcId === ev.id);
          if (!st) st = [...m.steps].reverse().find((s) => s.state === 'run' && s.tool === ev.tool);
          if (st) st.state = ev.state || 'ok';
          break;
        }
        case 'answer_delta':
          m.text = (m.text || '') + (ev.delta || '');
          break;
        case 'answer':
          m.text = ev.text || '';
          break;
        case 'done':
          doneEv = ev;
          break;
        case 'error':
          errEv = ev;
          break;
      }
      paintLive(session, m, ev.type === 'done');
    }, ctrl.signal);

    if (errEv) throw new Error(errEv.detail || '模型流式输出失败');
    if (!doneEv) throw new Error('流式连接提前结束，未收到完整结果');

    m.streaming = false;
    m.thinkMs = Date.now() - m.thinkStart;
    m.thinkCollapsed = true;
    m.traceClosed = true;

    m.plan = doneEv.plan;
    m.retryId = doneEv.retry_id;
    const execSteps = Array.isArray(doneEv.steps)
      ? doneEv.steps.map((st) => ({
          tcId: st.tcId, tool: st.tool || 'tool', desc: st.desc || '',
          state: st.state || 'ok', time: st.time || hhmmss(),
        }))
      : m.steps.filter((s) => s.state !== 'wait');

    // 原地校准已有步骤对象，保证 m.timeline 中持有的引用同步更新
    execSteps.forEach((est) => {
      let st = (est.tcId && m.steps.find((x) => x.tcId === est.tcId)) || null;
      if (!st && !est.tcId) st = m.steps.find((x) => x.tool === est.tool && x.state === 'run');
      if (st) {
        st.state = est.state;
        if (est.desc) st.desc = est.desc;
        if (est.time) st.time = est.time;
      } else {
        st = { ...est };
        m.steps.push(st);
        pushStepToTimeline(m, st);
      }
    });

    if (doneEv.need_approval && doneEv.action && Array.isArray(doneEv.action.writes)) {
      const items = doneEv.action.writes;
      const writeSteps = items.map((w) => ({
        tcId: w.tool_call_id,
        tool: w.tool || (w.mode === 'append' ? 'append_file' : 'write_file'),
        desc: w.path,
        state: 'wait',
        time: hhmmss(),
      }));
      writeSteps.forEach((ws) => {
        const dup = m.steps.find((x) => x.tcId === ws.tcId);
        if (dup) { dup.state = 'wait'; pushStepToTimeline(m, dup); }
        else { m.steps.push(ws); pushStepToTimeline(m, ws); }
      });
      m.approval = { items, approvalId: doneEv.action.approval_id, done: false, picked: {}, sid: body.session_id, ws: (doneEv.action && doneEv.action.workspace) || session.projectPath || S.ws };
      S.pending = m.approval;
      m._keepLastThinkOpen = true;
    } else {
      if (doneEv.reply) m.text = doneEv.reply;
      m.incomplete = !!doneEv.incomplete;
      S.pending = null;
    }
    cleanupTimeline(m, !!m._keepLastThinkOpen);
    m._keepLastThinkOpen = false;
    saveStore();
    renderSessions();
    if (cur().id === session.id) {
      renderStream();
      renderChanges();
    }
    if (m.approval && cur().id === session.id) {
      toast(`${m.approval.items.length} 项变更已暂停，请在对话框内确认`);
      setTimeout(() => {
        const cards = $$('.msg .approve');
        const last = cards[cards.length - 1];
        if (last) last.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }, 120);
    }
    return m;
  } catch (e) {
    m.streaming = false;
    if (m.thinking || (m.timeline && m.timeline.length)) m.thinkMs = Date.now() - m.thinkStart;
    cleanupTimeline(m);
    if (e && e.name === 'AbortError') {
      m.text = (m.text || '') + (m.text ? '\n\n' : '') + '（已手动停止生成）';
      m.traceClosed = true;
      saveStore();
      if (cur().id === session.id) renderStream();
      toast('已停止本次生成');
      return;
    }
    if (!m.text && !(m.steps || []).length) {
      session.msgs = session.msgs.filter((x) => x.id !== m.id);
      saveStore();
    }
    throw e;
  } finally {
    if (activeAbort === ctrl) activeAbort = null;
    m.streaming = false;
    setBusy(false);
    if (cur().id === session.id) renderStream();
  }
}

async function send(text) {
  if (!S.user) { showAuthGate(); return; }
  const msg = (text != null ? text : inputEl.value).trim();
  if (!msg || S.busy) return;

  if (!S.ws) { toast('请先选择工作目录', 'err'); return; }
  if (cur().projectPath && cur().projectPath !== S.ws && cur().msgs.length) newChat();
  const session = cur();
  if (session.msgs.some((m) => m.approval && !m.approval.done)) {
    toast('请先处理待审批操作，或新建会话');
    return;
  }
  pushMsg({ id: uid(), role: 'u', text: msg });
  session.projectPath = S.ws;
  if (text == null) {
    inputEl.value = '';
    autoGrow();
  }
  syncSendBtn();
  renderSessions();
  renderHead();
  renderStream();

  try {
    await runStreamTurn({ message: msg, session_id: session.id }, session);
  } catch (e) {
    noteErr(e);
  } finally {
    setBusy(false);
    renderStream();
    refreshFiles();
    refreshGitStatus();
  }
}

async function retryFailed(m) {
  if (S.busy) return;
  const session = cur();
  const body = retryRequest(m, session, S.ws);
  if (!body) return;
  try {
    await runStreamTurn(body, session);
  } catch (error) {
    toast(error.message, 'err');
  } finally {
    await refreshFiles();
    if (S.sel) preview(S.sel);
    refreshGitStatus();
  }
}

async function decide(m, picked, kind) {
  if (S.busy || !m?.approval || m.approval.done) return;
  const ap = m.approval;
  const ownerSession = S.store.sessions.find((s) => s.msgs && s.msgs.includes(m))
    || S.store.sessions.find((s) => s.id === ap.sid)
    || cur();
  const apWs = ap.ws || ownerSession.projectPath || S.ws;
  if (apWs && S.ws && apWs !== S.ws) {
    toast(`跨项目审批已拦截：该变更属于「${baseName(apWs)}」，请先切回该项目再审批`, 'err');
    renderChanges();
    return;
  }
  const decision = beginDecision(m, picked, kind, ownerSession.id, apWs);
  const { body } = decision;
  const session = S.store.sessions.find((s) => s.id === body.session_id) || cur();
  S.pending = null;
  saveStore();
  setBusy(true);
  renderStream();
  renderChanges();
  closeModal();

  try {
    const turn = await runStreamTurn(body, session);
    decision.finish(turn?.steps);
    saveStore();
  } catch (e) {
    decision.rollback();
    S.pending = ap;
    saveStore();
    noteErr(e);
    renderChanges();
  } finally {
    setBusy(false);
    renderStream();
    await refreshFiles();
    if (S.sel) preview(S.sel);
    refreshGitStatus();
  }
}

function syncPendingFromStore() {
  const s = cur();
  const m = [...s.msgs].reverse().find((x) => x.approval && !x.approval.done);
  S.pending = m ? m.approval : null;
  renderStats();
  renderChanges();
}

/* ── 输入区事件 ─────────────────────────────────────────────────────── */

function autoGrow() {
  inputEl.style.height = 'auto';
  inputEl.style.height = Math.min(inputEl.scrollHeight, 190) + 'px';
}

inputEl.addEventListener('input', () => { autoGrow(); syncSendBtn(); });
inputEl.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    send();
  }
});
$('#chat-send').addEventListener('click', () => {
  if (S.busy) {
    if (activeAbort) activeAbort.abort();
    const b = $('#chat-send');
    b.disabled = true;
    const sp = b.querySelector('span');
    if (sp) sp.textContent = '停止中…';
    return;
  }
  send();
});
$('#new-chat').addEventListener('click', (e) => { e.stopPropagation(); enterHome('chat'); });
$('#new-task').addEventListener('click', (e) => { e.stopPropagation(); enterHome('task'); });

/* 居中首页：复用一个空会话作为落地页；项目胶囊在首页输入框内切换工作项目 */
function closeProjPillMenu() {
  const m = $('#proj-pill-menu');
  if (m) m.hidden = true;
  const p = $('#proj-pill');
  if (p) p.setAttribute('aria-expanded', 'false');
}

/* 变更权限：始终询问（ask）/ 帮我批准（auto），在输入框底部选择并持久化 */
function closePermMenu() {
  const m = $('#perm-menu');
  if (m) m.hidden = true;
  const b = $('#perm-pill');
  if (b) b.setAttribute('aria-expanded', 'false');
}

function syncPermUI() {
  const auto = S.perm === 'auto';
  $('#bar-perm').textContent = auto ? '内置文件操作自动批准' : '变更前询问';
  const label = $('#perm-pill-label');
  if (label) label.textContent = auto ? '帮我批准' : '始终询问';
  const btn = $('#perm-pill');
  if (btn) btn.classList.toggle('auto', auto);
  const hintSpan = document.querySelector('.composer .hint span');
  if (hintSpan) hintSpan.textContent = auto ? '内置文件操作自动执行 · 删除前备份' : '默认逐项确认文件变更';
}

function selectPerm(mode) {
  S.perm = mode === 'auto' ? 'auto' : 'ask';
  try { localStorage.setItem(userKey('cedar.perm'), S.perm); } catch (e) {}
  syncPermUI();
  closePermMenu();
  toast(S.perm === 'auto' ? '变更权限已切换为「帮我批准」：后续任务的内置文件操作将自动执行' : '变更权限已切换为「始终询问」：每次变更前都会先征求你确认');
  inputEl.focus();
}

function togglePermMenu() {
  const menu = $('#perm-menu');
  if (!menu) return;
  if (!menu.hidden) { closePermMenu(); return; }
  menu.innerHTML = '';
  const opts = [
    { key: 'ask', icon: 'shield', title: '始终询问', desc: '每次修改、替换、移动、删除文件都需要你逐项确认' },
    { key: 'auto', icon: 'sparkle', title: '帮我批准', desc: '自动批准内置文件操作，删除前备份。自定义工具仍需人工确认' },
  ];
  opts.forEach((o) => {
    const b = el('button', 'perm-item' + (S.perm === o.key ? ' on' : ''));
    b.type = 'button';
    b.innerHTML =
      `<span class="pi-ic">${icon(o.icon)}</span>` +
      `<span class="pi-txt"><b>${esc(o.title)}</b><small>${esc(o.desc)}</small></span>` +
      (S.perm === o.key ? `<span class="pi-check">${icon('check')}</span>` : '');
    b.addEventListener('click', (e) => {
      e.stopPropagation();
      selectPerm(o.key);
    });
    menu.appendChild(b);
  });
  menu.hidden = false;
  $('#perm-pill').setAttribute('aria-expanded', 'true');
}

$('#perm-pill').addEventListener('click', (e) => { e.stopPropagation(); togglePermMenu(); });
document.addEventListener('click', (e) => {
  const menu = $('#perm-menu');
  if (menu && !menu.hidden && !e.target.closest('#perm-wrap')) closePermMenu();
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closePermMenu(); });

function syncProjPill() {
  const label = $('#proj-pill-label');
  if (!label) return;
  const p = S.ws || cur().projectPath || '';
  label.textContent = p ? (baseName(p) || p) : '选择项目';
  const btn = $('#proj-pill');
  if (btn) btn.title = p ? `当前项目：${p}（点击更换）` : '选择要工作的项目';
}

async function enterHome(mode = 'chat', projectPath = null) {
  if (S.busy) { toast('当前有任务执行中，请等待完成后再新建', 'err'); return; }
  closeProjPillMenu();
  closeBottomPops();
  closeDrawers();
  if (projectPath && projectPath !== S.ws) {
    const ok = await applyWsPath(projectPath, { silent: true });
    if (!ok) return;
  }
  S.homeIntent = mode;
  let s = S.store.sessions.find((x) => !x.msgs || !x.msgs.length);
  if (!s) { s = newSession(); S.store.sessions.unshift(s); }
  S.store.cur = s.id;
  s.projectPath = S.ws;
  s.title = mode === 'task' ? '新工作任务' : '新会话';
  S.pending = null;
  S.animateAll = true;
  S.msgIds = new Set();
  saveStore();
  renderSessions();
  renderHead();
  renderStream();
  inputEl.focus();
}

function toggleProjPillMenu() {
  const menu = $('#proj-pill-menu');
  if (!menu) return;
  if (!menu.hidden) { closeProjPillMenu(); return; }
  menu.innerHTML = '';
  const paths = S.ws ? [S.ws, ...S.nav.paths.filter((p) => p !== S.ws)] : S.nav.paths.slice();
  paths.forEach((path) => {
    const b = el('button', 'ppm-item' + (path === S.ws ? ' on' : ''));
    b.type = 'button';
    b.title = path;
    b.innerHTML =
      `${icon('folder')}<span class="n">${esc(baseName(path) || path)}</span>` +
      (path === S.ws ? icon('check') : '');
    b.addEventListener('click', async (e) => {
      e.stopPropagation();
      closeProjPillMenu();
      if (path !== S.ws) {
        if (S.busy) { toast('当前有任务执行中，暂不切换项目', 'err'); return; }
        const ok = await applyWsPath(path, { silent: true });
        if (!ok) return;
      }
      if (cur() && !(cur().msgs && cur().msgs.length)) {
        cur().projectPath = S.ws;
        saveStore();
      }
      renderSessions();
      syncProjPill();
      inputEl.focus();
    });
    menu.appendChild(b);
  });
  menu.appendChild(el('div', 'ppm-sep'));
  const more = el('button', 'ppm-item ppm-more');
  more.type = 'button';
  more.innerHTML = `${icon('folderopen')}<span class="n">选择其他本地目录…</span>`;
  more.addEventListener('click', async (e) => {
    e.stopPropagation();
    closeProjPillMenu();
    if (S.busy) { toast('当前有任务执行中，暂不切换项目', 'err'); return; }
    const picked = await pickWs({ silent: true });
    if (!picked) return;
    if (cur() && !(cur().msgs && cur().msgs.length)) {
      cur().projectPath = picked;
      saveStore();
    }
    renderSessions();
    syncProjPill();
    inputEl.focus();
  });
  menu.appendChild(more);

  menu.hidden = false;
  $('#proj-pill').setAttribute('aria-expanded', 'true');
}

$('#proj-pill').addEventListener('click', (e) => { e.stopPropagation(); toggleProjPillMenu(); });
document.addEventListener('click', (e) => {
  const menu = $('#proj-pill-menu');
  if (menu && !menu.hidden && !e.target.closest('#proj-pill-wrap')) closeProjPillMenu();
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeProjPillMenu(); });
$('#nav-kb').addEventListener('click', () => {
  toggleInspector(true);
  switchTab('index');
  setTimeout(moveTabGlider, 60);
  closeDrawers();
});
$('#rail-search-toggle').addEventListener('click', () => {
  const box = $('#rail-search');
  const willShow = box.hidden;
  box.hidden = !willShow;
  $('#rail-search-toggle').setAttribute('aria-expanded', String(willShow));
  $('#rail-search-toggle').classList.toggle('on', willShow);
  if (willShow) $('#sess-q').focus();
  else if ($('#sess-q').value) { $('#sess-q').value = ''; renderSessions(); }
});

function setAccountPop(open) {
  const pop = $('#account-pop');
  if (!pop) return;
  if (open) setSettingsPop(false);
  pop.hidden = !open;
  $('#u-profile').setAttribute('aria-expanded', String(open));
  $('#u-profile').classList.toggle('on', open);
}

function setSettingsPop(open) {
  const pop = $('#settings-pop');
  if (!pop) return;
  if (open) {
    setAccountPop(false);
    // 每次重新打开都是干净菜单：手动输入与状态提示默认收起
    const mw = $('#ws-manual-wrap');
    mw.hidden = true;
    $('#ws-manual-toggle').classList.remove('on');
    $('#ws-manual-toggle').setAttribute('aria-expanded', 'false');
    const st = $('#ws-status');
    st.hidden = true; st.textContent = ''; st.classList.remove('bad');
  }
  pop.hidden = !open;
  $('#user-menu-btn').setAttribute('aria-expanded', String(open));
  $('#user-menu-btn').classList.toggle('on', open);
}

function closeBottomPops() {
  setAccountPop(false);
  setSettingsPop(false);
}

$('#u-profile').addEventListener('click', (e) => {
  e.stopPropagation();
  setAccountPop($('#account-pop').hidden);
});
$('#user-menu-btn').addEventListener('click', (e) => {
  e.stopPropagation();
  setSettingsPop($('#settings-pop').hidden);
});
document.addEventListener('click', (e) => {
  const inPop = e.target.closest('#account-pop') || e.target.closest('#settings-pop');
  const inTrig = e.target.closest('#u-profile') || e.target.closest('#user-menu-btn');
  if (!inPop && !inTrig) closeBottomPops();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') closeBottomPops();
});
$('#menu-theme').addEventListener('click', () => { setAccountPop(false); toggleTheme(); });
$('#menu-pick-ws').addEventListener('click', () => { setAccountPop(false); pickWs(); });
$('#pop-kb-rebuild').addEventListener('click', () => { setSettingsPop(false); rebuildKb(); });
$('#ws-pick').addEventListener('click', () => setSettingsPop(false));
$('#sess-q').addEventListener('input', renderSessions);

document.addEventListener('click', (e) => {
  const sug = e.target.closest('[data-sug]');
  if (sug) { send(sug.dataset.sug); return; }
  const fill = e.target.closest('[data-fill]');
  if (fill) {
    inputEl.value = fill.dataset.fill;
    autoGrow();
    syncSendBtn();
    inputEl.focus();
    inputEl.setSelectionRange(inputEl.value.length, inputEl.value.length);
  }
});

$('#copy-sess').addEventListener('click', async () => {
  if (await copyText(cur().id)) toast('会话 ID 已复制');
});

/* ── 工作区 ─────────────────────────────────────────────────────────── */

function renderWs() {
  const full = S.ws || '未设置（点「切换目录」）';
  const pathEl = $('#ws-path');
  pathEl.textContent = full;
  pathEl.title = S.ws || '';
  const bw = blankEl.querySelector('#blank-ws');
  const bws = blankEl.querySelector('#blank-ws-short');
  if (bw) bw.textContent = S.ws || '所选工作目录';
  if (bws) bws.textContent = S.ws ? baseName(S.ws) : '未设置工作区';

  const lock = $('#ws-lock');
  lock.title = S.ws ? '内置文件操作限定在所选工作目录' : '尚未选择工作区';
  lock.classList.toggle('off', !S.ws);
  lock.innerHTML = S.ws
    ? `${icon('lock')}目录已选`
    : `${icon('warn')}未选择`;
  $('#bar-ws').textContent = S.ws || '工作区未就绪';
  $('#bar-ws').parentElement.classList.toggle('ok', !!S.ws);
  $('#bar-ws').parentElement.classList.toggle('bad', !S.ws);

  if (S.ws) {
    registerProject(S.ws);
    let changed = false;
    S.store.sessions.forEach((s) => { if (!s.projectPath) { s.projectPath = S.ws; changed = true; } });
    if (changed) saveStore();
  }
  // 首次加载会话时工作区尚未就绪，目录切换后也要重新判断重试资格。
  if (cur().msgs.at(-1)?.retryId) renderStream();
  renderSessions();
  renderChanges();
  refreshGitStatus();
  syncProjPill();
  scheduleCedarDiskSync();
}

async function loadWs() {
  try {
    const d = await req('/api/workspace');
    S.ws = d.workspace || null;
  } catch (e) { S.ws = null; }
  renderWs();
}

async function pickWs(opts = {}) {
  if (S.busy) { toast('当前任务结束后再切换工作目录'); return null; }
  const st = $('#ws-status');
  st.hidden = false;
  st.classList.remove('bad');
  st.textContent = '正在打开系统目录选择框…';
  try {
    const d = await req('/api/workspace/pick', {});
    if (d.cancelled) { st.hidden = true; st.textContent = ''; return null; }
    if (d.error) {
      st.classList.add('bad');
      st.textContent = d.message || '系统选择框不可用，请改用手动路径输入';
      openManualWs();
      $('#ws-input').focus();
      return null;
    }
    stopKbPoll();
    S.ws = d.workspace || S.ws;
    S.sel = null;
    S.tree = null;
    renderTree();
    clearPreview();
    st.textContent = '已切换到新工作目录';
    renderWs();
    await refreshFiles();
    await pollKb(true);
    if (!opts.silent) toast('工作目录已切换');
    return S.ws;
  } catch (e) {
    st.classList.add('bad');
    st.textContent = '切换失败：' + e.message;
    toast('切换工作目录失败', 'err');
    return null;
  }
}

async function setWs() {
  return applyWsPath(($('#ws-input').value || '').trim());
}

async function applyWsPath(p, opts = {}) {
  const st = $('#ws-status');
  if (!p) { $('#ws-input').focus(); return false; }
  if (S.busy && p !== S.ws) { toast('当前有任务执行中，完成后再切换工作目录', 'err'); return false; }
  st.hidden = false;
  st.classList.remove('bad');
  st.textContent = '正在应用工作目录…';
  try {
    const d = await req('/api/workspace/set', { path: p });
    stopKbPoll();
    S.ws = d.workspace || p;
    S.sel = null;
    S.tree = null;
    renderTree();
    clearPreview();
    S.nav.expanded[S.ws] = true;
    registerProject(S.ws);
    st.textContent = '工作目录已生效';
    $('#ws-input').value = '';
    renderWs();
    await Promise.all([refreshFiles(), pollKb(true)]);
    if (!opts.silent) toast('已切换到项目：' + (baseName(S.ws) || S.ws));
    return true;
  } catch (e) {
    st.classList.add('bad');
    st.textContent = '设置失败：' + e.message;
    toast('设置失败：' + e.message, 'err');
    return false;
  }
}

function openManualWs() {
  setSettingsPop(true);
  $('#ws-manual-wrap').hidden = false;
  $('#ws-manual-toggle').classList.add('on');
  $('#ws-manual-toggle').setAttribute('aria-expanded', 'true');
}

$('#ws-pick').addEventListener('click', pickWs);
$('#proj-add').addEventListener('click', pickWs);
$('#ws-set').addEventListener('click', setWs);
$('#ws-manual-toggle').addEventListener('click', () => {
  const w = $('#ws-manual-wrap');
  w.hidden = !w.hidden;
  $('#ws-manual-toggle').classList.toggle('on', !w.hidden);
  $('#ws-manual-toggle').setAttribute('aria-expanded', String(!w.hidden));
  if (!w.hidden) $('#ws-input').focus();
});
$('#ws-input').addEventListener('keydown', (e) => { if (e.key === 'Enter') setWs(); });

/* ── 文件树 ─────────────────────────────────────────────────────────── */

async function refreshFiles() {
  const ws = S.ws;
  const user = S.user;
  const btn = $('#refresh-files');
  btn.classList.add('spin');
  try {
    const d = await req('/api/files');
    if (S.ws !== ws || S.user !== user) return;
    S.tree = d.tree || null;
    S.files = countFiles(S.tree);
  } catch (e) {
    if (S.ws !== ws || S.user !== user) return;
    S.tree = null;
    S.files = 0;
  } finally {
    btn.classList.remove('spin');
  }
  renderTree();
  renderBarFiles();
}

function countFiles(nodes) {
  if (!nodes) return 0;
  return nodes.reduce((n, x) => n + (x.type === 'file' ? 1 : countFiles(x.children)), 0);
}

function renderBarFiles() {
  const t = S.ws ? `${S.files} 个文件` : '— 个文件';
  $('#bar-files').textContent = t;
  $('#tree-cnt').textContent = S.files ? `${S.files} 个文件` : '— 个文件';
  const rn = $('#tree-root .root-name');
  if (rn) rn.textContent = S.ws ? baseName(S.ws) : '工作区';
}

function matchNode(n, q) {
  if (!q) return true;
  const name = (n.name || '').toLowerCase();
  const path = (n.path || '').toLowerCase();
  if (name.includes(q) || path.includes(q)) return true;
  return !!(n.children && n.children.some((c) => matchNode(c, q)));
}

function renderTree() {
  const box = $('#tree');
  const q = ($('#tree-q').value || '').trim().toLowerCase();
  S.filter = q;
  box.innerHTML = '';

  const head = el('div', 'tree-h');
  head.id = 'tree-root';
  head.title = S.ws || '工作区';
  head.innerHTML = `${icon('folderopen')}<span class="root-name">${esc(S.ws ? baseName(S.ws) : '工作区')}</span>`;
  box.appendChild(head);

  if (!S.tree) {
    box.appendChild(el('div', 'tree-empty', S.ws ? '目录为空，或暂时无法读取' : '选择工作目录后显示文件'));
    return;
  }

  const walk = (nodes, lv) => {
    nodes.filter((n) => matchNode(n, q)).forEach((n) => {
      box.appendChild(treeRow(n, lv));
      if (n.type === 'directory' && (q ? true : S.open.has(n.path)) && n.children) walk(n.children, lv + 1);
    });
  };
  walk(S.tree, 0);

  if (!box.querySelector('.tr')) {
    box.appendChild(el('div', 'tree-empty', `没有匹配「${esc(q)}」的文件`));
  }
}

function treeRow(n, lv) {
  const owner = S.user, workspace = S.ws;
  const isDir = n.type === 'directory';
  const open = S.open.has(n.path);
  const ext = (n.name.split('.').pop() || '').toLowerCase();
  const extCls = ['py', 'pyw'].includes(ext) ? ' ft-py' : ['md', 'markdown'].includes(ext) ? ' ft-md' : ext === 'json' ? ' ft-json' : '';
  const row = el('div', 'tr lv' + Math.min(lv, 3) + (isDir ? ' dir' : '') + (S.sel === n.path ? ' on' : '') + extCls);
  row.style.setProperty('--lv', Math.min(lv, 12));
  row.setAttribute('role', 'button');
  row.tabIndex = 0;
  row.title = n.path;
  row.innerHTML =
    `<span class="car${isDir ? '' : ' dummy'}">${isDir ? icon(open ? 'caretdown' : 'caretright') : ''}</span>` +
    `<span class="fi">${icon(isDir ? (open ? 'folderopen' : 'folder') : 'file')}</span>` +
    `<span class="nm">${esc(n.name)}</span>` +
    (isDir ? '<span></span>' : `<button class="del" title="删除文件" aria-label="删除 ${esc(n.name)}">${icon('trash')}</button>`);

  row.addEventListener('click', (e) => {
    if (e.target.closest('.del')) return;
    if (isDir) {
      if (open) S.open.delete(n.path); else S.open.add(n.path);
      renderTree();
    } else {
      S.sel = n.path;
      renderTree();
      preview(n.path);
    }
  });
  row.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); row.click(); }
  });

  const del = row.querySelector('.del');
  if (del) {
    del.addEventListener('click', async (e) => {
      e.stopPropagation();
      const yes = await askConfirm({ title: '删除文件', text: `确定删除「${n.path}」吗？将先备份到 Cedar 回收目录，再移除原文件。` });
      if (!yes || S.ws !== workspace || S.user !== owner) return;
      try {
        const result = await req('/api/delete', { path: n.path });
        if (S.sel === n.path) { S.sel = null; clearPreview(); }
        await refreshFiles();
        toast(`已删除 ${n.name}，备份位置 ${result.backup_path}`, 'ok', 5500);
      } catch (err) {
        toast('删除失败：' + err.message, 'err', 4200);
      }
    });
  }
  return row;
}

$('#tree-q').addEventListener('input', renderTree);
$('#refresh-files').addEventListener('click', refreshFiles);

$('#pv-locate').addEventListener('click', () => {
  if (!S.sel) { toast('请先在文件树中选择一个文件'); return; }
  const parts = S.sel.split('/');
  let acc = '';
  parts.slice(0, -1).forEach((p) => { acc = acc ? acc + '/' + p : p; S.open.add(acc); });
  renderTree();
  const on = $('#tree .tr.on');
  if (on) on.scrollIntoView({ block: 'nearest' });
});

$('#pv-wrap').addEventListener('click', () => {
  S.wrap = !S.wrap;
  localStorage.setItem('trace.wrap', S.wrap ? '1' : '0');
  $('#pv-code').classList.toggle('wrap', S.wrap);
  $('#pv-wrap').classList.toggle('on', S.wrap);
});

$('#pv-copy').addEventListener('click', async () => {
  if (!S.selContent) { toast('暂无可复制的文件内容'); return; }
  if (await copyText(S.selContent)) toast('文件内容已复制');
});

function syncScrim() {
  const on = $('#modal').classList.contains('on') || $('#preview').classList.contains('expanded');
  $('#scrim').classList.toggle('on', on);
}

function closePreviewExpanded() {
  $('#preview').classList.remove('expanded');
  $('#pv-expand use').setAttribute('href', '#i-expand');
  syncScrim();
}

$('#pv-expand').addEventListener('click', () => {
  const p = $('#preview');
  const on = p.classList.toggle('expanded');
  $('#pv-expand use').setAttribute('href', on ? '#i-compress' : '#i-expand');
  syncScrim();
});

/* ── 检查器页签、抽屉与宽度拖拽 ─────────────────────────────────────── */

function switchTab(name) {
  $$('.tabs button').forEach((x) => {
    const on = x.dataset.tab === name;
    x.classList.toggle('on', on);
    x.setAttribute('aria-selected', String(on));
  });
  $$('.pane').forEach((p) => p.classList.toggle('on', p.dataset.pane === name));
  moveTabGlider();
  if (name === 'changes') refreshGitStatus();
}

function moveTabGlider() {
  const on = $('.tabs button.on');
  const g = $('.tabs .tab-glider');
  if (!on || !g) return;
  g.style.width = on.offsetWidth + 'px';
  g.style.transform = `translateX(${on.offsetLeft}px)`;
}

$$('.tabs button').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)));

function toggleInspector(force) {
  if (window.innerWidth <= 1100) {
    const open = force !== undefined ? force : !document.body.classList.contains('insp-open');
    document.body.classList.toggle('insp-open', open);
    if (open) document.body.classList.remove('rail-open');
    return;
  }
  const collapsed = force === undefined
    ? !appEl.classList.contains('insp-collapsed')
    : !force;
  appEl.classList.toggle('insp-collapsed', collapsed);
  try { localStorage.setItem('trace.inspCollapsed', collapsed ? '1' : '0'); } catch (e) {}
}

function toggleRail(forceOpen) {
  const isOpen = window.innerWidth <= 1100
    ? document.body.classList.contains('rail-open')
    : !appEl.classList.contains('rail-collapsed');
  const next = forceOpen !== undefined ? !!forceOpen : !isOpen;
  if (window.innerWidth <= 1100) {
    document.body.classList.toggle('rail-open', next);
    if (next) document.body.classList.remove('insp-open');
  } else {
    appEl.classList.toggle('rail-collapsed', !next);
    $('#nav-toggle').classList.toggle('force-show', !next);
  }
}

$('#toggle-insp').addEventListener('click', () => toggleInspector());
$('#close-insp').addEventListener('click', () => toggleInspector(false));
$('#nav-toggle').addEventListener('click', () => toggleRail());
$('#rail-close').addEventListener('click', () => {
  if (window.innerWidth <= 1100) document.body.classList.remove('rail-open');
  else {
    appEl.classList.add('rail-collapsed');
    $('#nav-toggle').classList.add('force-show');
  }
});
$('#drawer-scrim').addEventListener('click', closeDrawers);

window.addEventListener('resize', () => { if (window.innerWidth > 1100) closeDrawers(); moveTabGlider(); });

(function initInspectorResize() {
  try {
    const saved = Number(localStorage.getItem('trace.inspW'));
    if (saved >= 320 && saved <= 620) appEl.style.setProperty('--insp-w', saved + 'px');
    if (localStorage.getItem('trace.inspCollapsed') === '1') appEl.classList.add('insp-collapsed');
  } catch (e) {}

  const handle = $('#insp-resizer');
  handle.addEventListener('pointerdown', (e) => {
    if (window.innerWidth <= 1100 || appEl.classList.contains('insp-collapsed')) return;
    e.preventDefault();
    const startX = e.clientX;
    const startW = $('#insp').getBoundingClientRect().width;
    document.body.classList.add('resizing-insp');
    handle.setPointerCapture(e.pointerId);

    const move = (ev) => {
      const maxW = Math.min(620, window.innerWidth - 540);
      const w = Math.round(Math.max(320, Math.min(maxW, startW + (startX - ev.clientX))));
      appEl.style.setProperty('--insp-w', w + 'px');
    };
    const up = () => {
      document.body.classList.remove('resizing-insp');
      handle.removeEventListener('pointermove', move);
      handle.removeEventListener('pointerup', up);
      const w = Math.round($('#insp').getBoundingClientRect().width);
      try { localStorage.setItem('trace.inspW', String(w)); } catch (err) {}
    };
    handle.addEventListener('pointermove', move);
    handle.addEventListener('pointerup', up);
  });
})();

/* ── 变更面板与批量审批弹窗 ─────────────────────────────────────────── */

function sessionProjPath(s) {
  return (s && s.projectPath) || S.ws || null;
}
function currentProjectSessions() {
  return S.store.sessions.filter((s) => sessionProjPath(s) === S.ws);
}
function getProjectPendingEntries() {
  const out = [];
  for (const s of currentProjectSessions()) {
    for (const m of (s.msgs || [])) {
      if (m.approval && !m.approval.done) out.push({ session: s, m });
    }
  }
  out.sort((a, b) => (a.session.id === S.store.cur ? -1 : 0) - (b.session.id === S.store.cur ? -1 : 0));
  return out;
}

/* ── 右栏「变更」= 当前项目的 Git 分支与代码增删统计 ───────────────────── */

let gitSeq = 0;
let gitCache = { ws: null, loading: false, data: null, err: null, diffs: {} };

async function refreshGitStatus(opts = {}) {
  const mySeq = ++gitSeq;
  const reqWs = S.ws;
  if (gitCache.ws !== reqWs) {
    gitCache = { ws: reqWs, loading: false, data: null, err: null, diffs: {} };
  }
  gitCache.loading = true;
  gitCache.err = null;
  renderChanges();
  try {
    const d = await req('/api/git/status');
    if (mySeq !== gitSeq || reqWs !== S.ws) return; // 过期响应丢弃，绝不覆盖新项目
    if (d && d.workspace === S.ws) {
      gitCache.data = d;
      gitCache.ws = d.workspace;
    }
  } catch (e) {
    if (mySeq === gitSeq) gitCache.err = e.message || String(e);
  } finally {
    if (mySeq === gitSeq) {
      gitCache.loading = false;
      renderChanges();
    }
  }
}

function diffLineHtml(line) {
  if (line.startsWith('diff --git ') || line.startsWith('index ') || line.startsWith('new file mode') || line.startsWith('deleted file mode')) return '';
  if (line.startsWith('+++') || line.startsWith('---')) return `<div class="dl-meta">${esc(line)}</div>`;
  if (line.startsWith('@@')) return `<div class="dl-hunk">${esc(line)}</div>`;
  if (line.startsWith('+')) return `<div class="dl-add">${esc(line)}</div>`;
  if (line.startsWith('-')) return `<div class="dl-del">${esc(line)}</div>`;
  return `<div class="dl-ctx">${esc(line) || ' '}</div>`;
}

async function toggleGitDiff(path, wrap) {
  const diffBox = wrap.querySelector('.git-diff');
  const isHidden = diffBox.hidden;
  if (!isHidden) {
    diffBox.hidden = true;
    wrap.classList.remove('open');
    return;
  }
  diffBox.hidden = false;
  wrap.classList.add('open');
  if (gitCache.diffs[path]) {
    diffBox.innerHTML = gitCache.diffs[path];
    return;
  }
  diffBox.innerHTML = `<div class="git-dif-load">${icon('refresh')} 正在加载 diff…</div>`;
  try {
    const r = await req('/api/git/diff', { path });
    const body = String(r.diff || '');
    let html = body.trim() ? body.split('\n').map(diffLineHtml).join('') : '<div class="git-dif-empty">无文本行级差异（可能是二进制或空文件）</div>';
    if (r.truncated) html += '<div class="git-dif-more">差异过长，仅显示前 1500 行，可在终端运行 git diff 查看完整内容</div>';
    gitCache.diffs[path] = `<div class="gd-inner">${html}</div>`;
    if (diffBox.isConnected && !diffBox.hidden) diffBox.innerHTML = gitCache.diffs[path];
  } catch (e) {
    const errHtml = `<div class="git-dif-more">diff 读取失败：${esc(e.message || e)}</div>`;
    gitCache.diffs[path] = errHtml;
    if (diffBox.isConnected) diffBox.innerHTML = errHtml;
  }
}

async function initWorkspaceGit() {
  const btn = $('#git-init-btn');
  if (btn) { btn.disabled = true; btn.textContent = '正在初始化…'; }
  try {
    await req('/api/git/init', {});
    toast('已初始化 Git 仓库，现在开始统计代码变更');
    await refreshGitStatus();
  } catch (e) {
    toast('Git 初始化失败：' + (e.message || e), 'err');
    if (btn) { btn.disabled = false; btn.textContent = '初始化 Git 仓库'; }
  }
}

function gitStatusMeta(code) {
  switch (code) {
    case '??': return { label: 'A', cls: 'add', tip: '新文件（未跟踪）' };
    case 'A': return { label: 'A', cls: 'add', tip: '新增文件' };
    case 'D': return { label: 'D', cls: 'del', tip: '已删除' };
    case 'R': return { label: 'R', cls: 'ren', tip: '重命名' };
    case 'U': return { label: 'U', cls: 'del', tip: '合并冲突' };
    default: return { label: 'M', cls: 'mod', tip: '已修改' };
  }
}

function renderChanges() {
  const box = $('#chg');
  if (!box) return;
  box.innerHTML = '';
  $('#chg-foot').hidden = true;
  const titleEl = $('#chg-title');
  const subEl = $('#chg-sub');
  if (titleEl) titleEl.textContent = '代码变更';
  if (subEl) subEl.textContent = S.ws ? `当前项目：${baseName(S.ws) || S.ws}` : '未设置工作目录';

  const valid = gitCache.data && gitCache.ws === S.ws;
  const d = valid ? gitCache.data : null;
  $('#chg-count').hidden = !(d && d.is_git && d.files.length > 0);
  if (d && d.is_git) $('#chg-count').textContent = d.files.length;

  if (!d) {
    box.appendChild(el('div', 'chg-none', gitCache.loading || S.ws
      ? `${icon('refresh')} 正在读取 Git 状态…`
      : '工作目录未就绪'));
    return;
  }

  if (!d.is_git) {
    const card = el('div', 'git-nogit');
    card.innerHTML =
      `<div class="gn-ic">${icon('git')}</div>` +
      `<b>当前项目不是 Git 仓库</b>` +
      `<p>代码变更通过 Git 统计：当前分支、修改了哪些文件、每个文件 +几行 / -几行。</p>` +
      `<p class="gn-sub">点击下方按钮在此项目初始化 Git 仓库（只生成 .git 目录，不改动代码文件），然后提交一次初始版本即可追踪后续变更。</p>` +
      `<button class="btn write" id="git-init-btn" type="button">初始化 Git 仓库</button>`;
    box.appendChild(card);
    $('#git-init-btn').addEventListener('click', initWorkspaceGit);
    return;
  }

  const hero = el('div', 'git-hero');
  hero.innerHTML =
    `<div class="gh-br">${icon('git')}<b class="git-branch-name" title="${esc(d.branch)}">${esc(d.branch)}</b>` +
    (d.detached ? '<span class="gh-det">detached</span>' : '') +
    `<span class="sp"></span>` +
    `<button class="git-rf" id="git-rf" type="button" title="刷新 Git 状态">${icon('refresh')}</button></div>` +
    `<div class="gh-stats"><span>${d.files.length} 个文件变更</span>` +
    `<span class="gh-nums"><b class="git-add">+${d.total_added}</b><b class="git-del">-${d.total_deleted}</b></span></div>`;
  box.appendChild(hero);
  $('#git-rf').addEventListener('click', () => {
    gitCache.diffs = {};
    refreshGitStatus();
  });

  const list = el('div', 'git-list');
  if (!d.files.length) {
    list.appendChild(el('div', 'chg-none', '工作区干净，没有未提交的代码变更。<br>当 Agent 修改、新增或删除项目里的文件后，这里会实时显示行数增减与 diff。'));
  } else {
    d.files.forEach((f) => {
      const meta = gitStatusMeta(f.status);
      const lastSlash = f.path.lastIndexOf('/');
      const dir = lastSlash > -1 ? f.path.slice(0, lastSlash + 1) : '';
      const name = lastSlash > -1 ? f.path.slice(lastSlash + 1) : f.path;
      const wrap = el('div', 'git-fwrap');
      const row = el('button', 'git-file');
      row.type = 'button';
      row.title = `${meta.tip}：${f.path}（点击查看 diff）`;
      row.innerHTML =
        `<span class="gf-tag ${meta.cls}" title="${meta.tip}">${meta.label}</span>` +
        `<span class="gf-names"><span class="gf-dir">${esc(dir)}</span><span class="gf-base">${esc(name)}</span></span>` +
        `<span class="gf-nums">${f.binary ? '<span class="gf-bin">二进制</span>' : `<b class="git-add">+${f.added}</b><b class="git-del">-${f.deleted}</b>`}${icon('caretright')}</span>`;
      const diffBox = el('div', 'git-diff');
      diffBox.hidden = true;
      row.addEventListener('click', () => toggleGitDiff(f.path, wrap));
      wrap.append(row, diffBox);
      list.appendChild(wrap);
    });
  }
  box.appendChild(list);
}

// 兼容旧弹窗入口（右栏不展示审批，审批仅在对话框里）
$('#chg-open').addEventListener('click', () => {
  const e0 = getProjectPendingEntries()[0];
  if (e0) openModal(e0.m);
});
$('#chg-deny').addEventListener('click', () => {
  const e0 = getProjectPendingEntries()[0];
  if (e0) decide(e0.m, null, 'deny');
});

const modal = $('#modal');
const scrim = $('#scrim');
let modalCtx = null;

function openModal(targetM) {
  if (!(targetM && targetM.approval)) targetM = null;
  let m = targetM || getProjectPendingEntries()[0]?.m || null;
  if (!m || !m.approval || m.approval.done) return;
  modalCtx = { m, picked: {} };
  const ap = m.approval;
  ap.items.forEach((it) => { modalCtx.picked[it.tool_call_id] = true; });

  const body = $('#m-body');
  body.innerHTML = '';
  ap.items.forEach((it, i) => {
    const row = el('div', 'm-item');
    const cb = el('div', 'cbx on', icon('check'));
    cb.setAttribute('role', 'checkbox');
    cb.tabIndex = 0;
    cb.setAttribute('aria-checked', 'true');
    const toggle = () => {
      const on = !modalCtx.picked[it.tool_call_id];
      modalCtx.picked[it.tool_call_id] = on;
      cb.classList.toggle('on', on);
      cb.setAttribute('aria-checked', String(on));
      syncModalHint();
    };
    cb.addEventListener('click', toggle);
    cb.addEventListener('keydown', (e) => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); cb.click(); } });

    const info = el('div');
    info.innerHTML =
      `<div class="fn">${esc(it.path)}</div>` +
      `<div class="meta">${esc(approvalMetaText(it, false))}</div>` +
      approvalPreviewHtml(it, 700);
    const idx = el('span', 'idx', String(i + 1).padStart(2, '0'));
    row.append(cb, info, idx);
    body.appendChild(row);
  });

  $('#m-title').textContent = `变更审批 · ${ap.items.length} 项`;
  syncModalHint();
  modal.classList.add('on');
  syncScrim();
  setTimeout(() => $('#m-ok').focus(), 0);
}

function syncModalHint() {
  const n = Object.values(modalCtx ? modalCtx.picked : {}).filter(Boolean).length;
  const total = modalCtx ? modalCtx.m.approval.items.length : 0;
  $('#m-hint').textContent = `已选 ${n}/${total} 项`;
  $('#m-ok').disabled = n === 0;
}

function closeModal() {
  modal.classList.remove('on');
  modalCtx = null;
  syncScrim();
}

$('#m-ok').addEventListener('click', () => {
  if (!modalCtx) return;
  const { m, picked } = modalCtx;
  decide(m, picked, 'pick');
});
$('#m-deny').addEventListener('click', () => {
  if (!modalCtx) return;
  decide(modalCtx.m, null, 'deny');
});
$('#m-close').addEventListener('click', closeModal);
scrim.addEventListener('click', () => {
  if (modal.classList.contains('on')) closeModal();
  else closePreviewExpanded();
});
$('#open-batch').addEventListener('click', openModal);

/* ── 主题切换 ───────────────────────────────────────────────────────── */

function applyTheme(theme, persist = true) {
  const t = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.dataset.theme = t;
  if (persist) { try { localStorage.setItem('trace.theme', t); } catch (e) {} }
  const isDark = t === 'dark';
  $('#theme-toggle use').setAttribute('href', isDark ? '#i-sun' : '#i-moon');
  $('#theme-label').textContent = isDark ? '浅色模式' : '深色模式';
  $('#theme-toggle').title = isDark ? '当前深色 · 点击切换浅色' : '当前浅色 · 点击切换深色';
  const mt = $('#menu-theme-text');
  if (mt) mt.textContent = isDark ? '切换为浅色模式' : '切换为深色模式';
  const mi = $('#menu-theme-ic use');
  if (mi) mi.setAttribute('href', isDark ? '#i-sun' : '#i-moon');
}

function toggleTheme() {
  const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  if (document.startViewTransition && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
    document.startViewTransition(() => applyTheme(next));
  } else {
    applyTheme(next);
  }
  toast(next === 'dark' ? '已切换为深色模式' : '已切换为浅色模式');
}
$('#theme-toggle').addEventListener('click', toggleTheme);

/* ── 命令面板（⌘K / Ctrl+K） ────────────────────────────────────────── */

const COMMANDS = [
  { id: 'new', title: '新建对话', hint: '回到居中首页开始新会话', ic: 'plus', run: () => enterHome('chat') },
  { id: 'pick-ws', title: '切换工作目录', hint: '打开系统原生目录选择框', ic: 'folderopen', run: () => { toggleRail(true); setTimeout(pickWs, 120); } },
  { id: 'manual-ws', title: '手动输入工作目录', hint: '适用于无 GUI 或远程环境', ic: 'code', run: () => { toggleRail(true); openManualWs(); setTimeout(() => $('#ws-input').focus(), 80); } },
  { id: 'kb', title: '重建知识库索引', hint: '后台异步构建向量与 BM25 索引', ic: 'db', run: rebuildKb },
  { id: 'files-refresh', title: '刷新文件树', hint: '重新读取当前工作区文件列表', ic: 'refresh', run: refreshFiles },
  { id: 'files-filter', title: '筛选工作区文件', hint: '打开文件页签并聚焦筛选框', ic: 'search', run: () => { switchTab('files'); toggleInspector(true); setTimeout(() => $('#tree-q').focus(), 80); } },
  { id: 'theme', title: '切换深色 / 浅色主题', hint: '自动记忆你的外观偏好', ic: 'moon', run: toggleTheme },
  { id: 'insp', title: '折叠或展开检查器', hint: '释放中间对话区域的宽度', ic: 'panel', run: () => toggleInspector() },
  { id: 'rail', title: '折叠或展开会话侧栏', hint: '桌面端调整左侧栏可见性', ic: 'panel', run: () => toggleRail() },
  { id: 'logout', title: '退出登录', hint: '注销当前账号令牌并返回登录页', ic: 'signout', run: () => doLogout() },
];

function openCmdk() {
  closeDrawers();
  $('#cmdk-layer').hidden = false;
  const inp = $('#cmdk-input');
  inp.value = '';
  S.cmdIdx = 0;
  renderCmdk('');
  setTimeout(() => inp.focus(), 0);
}

function closeCmdk() {
  $('#cmdk-layer').hidden = true;
}

function renderCmdk(q) {
  const query = (q || '').trim().toLowerCase();
  const list = COMMANDS.filter((c) => !query || `${c.title} ${c.hint} ${c.id}`.toLowerCase().includes(query));
  S.cmdItems = list;
  S.cmdIdx = Math.min(S.cmdIdx, Math.max(0, list.length - 1));
  const box = $('#cmdk-list');
  box.innerHTML = '';
  if (!list.length) {
    box.innerHTML = '<div class="empty-note" style="color:var(--ink-3)">没有匹配的命令</div>';
    return;
  }
  list.forEach((c, i) => {
    const b = el('button', 'cmd-item' + (i === S.cmdIdx ? ' on' : ''), `${icon(c.ic)}<span>${esc(c.title)}</span><small>${esc(c.hint)}</small>`);
    b.type = 'button';
    b.addEventListener('mouseenter', () => { S.cmdIdx = i; updateCmdkActive(); });
    b.addEventListener('click', () => runCmd(c));
    box.appendChild(b);
  });
}

function updateCmdkActive() {
  $$('#cmdk-list .cmd-item').forEach((n, i) => n.classList.toggle('on', i === S.cmdIdx));
}

function runCmd(c) {
  closeCmdk();
  if (c && c.run) c.run();
}

$('#open-cmdk').addEventListener('click', openCmdk);
$('[data-close-layer="cmdk"]').addEventListener('click', closeCmdk);
$('#cmdk-input').addEventListener('input', (e) => { S.cmdIdx = 0; renderCmdk(e.target.value); });
$('#cmdk-input').addEventListener('keydown', (e) => {
  if (e.key === 'ArrowDown') { e.preventDefault(); S.cmdIdx = Math.min(S.cmdItems.length - 1, S.cmdIdx + 1); updateCmdkActive(); }
  else if (e.key === 'ArrowUp') { e.preventDefault(); S.cmdIdx = Math.max(0, S.cmdIdx - 1); updateCmdkActive(); }
  else if (e.key === 'Enter') { e.preventDefault(); runCmd(S.cmdItems[S.cmdIdx]); }
});

document.addEventListener('keydown', (e) => {
  if ((e.metaKey || e.ctrlKey) && (e.key || '').toLowerCase() === 'k') {
    e.preventDefault();
    if ($('#cmdk-layer').hidden) openCmdk(); else closeCmdk();
    return;
  }
  if (e.key !== 'Escape') return;
  if (!$('#cmdk-layer').hidden) { closeCmdk(); return; }
  if (!$('#confirm-layer').hidden) { closeConfirm(false); return; }
  if (modal.classList.contains('on')) { closeModal(); return; }
  if ($('#preview').classList.contains('expanded')) { closePreviewExpanded(); return; }
  closeDrawers();
});

$('#kb-btn').addEventListener('click', rebuildKb);
$('#idx-rebuild').addEventListener('click', rebuildKb);

/* ── 登录 / 注册门禁与账号会话 ─────────────────────────────────────────── */

let authMode = 'login';
let authSubmitting = false;

function setAuthMode(mode) {
  authMode = mode === 'register' ? 'register' : 'login';
  const reg = authMode === 'register';
  $('#auth-tabs').dataset.mode = authMode;
  $$('#auth-tabs [data-amode]').forEach((b) => {
    const on = b.dataset.amode === authMode;
    b.classList.toggle('on', on);
    b.setAttribute('aria-selected', String(on));
  });
  $('#auth-extra').classList.toggle('open', reg);
  $('#auth-eyebrow').textContent = reg ? 'CREATE LOCAL ACCOUNT' : 'WELCOME BACK';
  $('#auth-title').textContent = reg ? '创建你的本地账号' : '登录 Cedar 工作台';
  $('#auth-sub').textContent = reg ? '注册即自动登录，账号数据仅保存在这台机器上。' : '使用你的本地账号，继续未完成的文件任务。';
  $('#auth-submit-label').textContent = reg ? '注册并进入工作台' : '登录并进入';
  const pw = $('#auth-password');
  pw.setAttribute('autocomplete', reg ? 'new-password' : 'current-password');
  const head = $('#auth-head');
  head.classList.remove('swap'); void head.offsetWidth; head.classList.add('swap');
  hideAuthError();
}

function hideAuthError() {
  const box = $('#auth-err');
  box.hidden = true;
  box.classList.remove('shake');
  box.textContent = '';
}

function showAuthError(msg, info = false) {
  const box = $('#auth-err');
  box.textContent = msg;
  box.hidden = false;
  box.classList.toggle('info', !!info);
  box.classList.remove('shake'); void box.offsetWidth;
  if (!info) box.classList.add('shake');
}

function updateStrength() {
  const v = $('#auth-password').value || '';
  let lv = 0, label = '密码强度';
  if (v) {
    let score = 0;
    if (v.length >= 6) score++;
    if (v.length >= 10) score++;
    if (/[a-z]/.test(v) && /[A-Z]/.test(v)) score++;
    if (/\d/.test(v) || /[^A-Za-z0-9]/.test(v)) score++;
    lv = score <= 2 ? 1 : score <= 3 ? 2 : 3;
    label = lv === 1 ? '强度较弱' : lv === 2 ? '强度中等' : '强度较强';
  }
  $('#pw-strength').dataset.lv = String(lv);
  $('#pws-label').textContent = label;
}

function showAuthGate(message) {
  if (S.gateTimer) { clearTimeout(S.gateTimer); S.gateTimer = null; }
  stopKbPoll();
  closeModal();
  closeCmdk();
  if (confirmResolve) closeConfirm(false);
  closeDrawers();
  S.pending = null;

  $('#auth-password').value = '';
  $('#auth-password2').value = '';
  $('#auth-password').type = 'password';
  $('#auth-pw-toggle').innerHTML = icon('eye');
  updateStrength();

  const savedName = localStorage.getItem('trace.lastUsername') || '';
  if (savedName && !$('#auth-username').value) $('#auth-username').value = savedName;
  setAuthMode(authMode || 'login');

  const gate = $('#auth-gate');
  gate.classList.remove('leaving');
  gate.hidden = false;
  $('#u-name').textContent = '未登录';
  $('#u-ava').textContent = '—';
  if (message) showAuthError(message, true);
  setTimeout(() => {
    if (!gate.hidden) {
      const target = $('#auth-username').value ? $('#auth-password') : $('#auth-username');
      target.focus();
    }
  }, 380);
}

function startWorkspaceBoot(opts = {}) {
  if (S.booting) return S.booting;
  S.animateAll = true;
  loadStore();
  S.homeIntent = 'chat';
  if (opts.freshLogin) {
    // 仅在用户主动提交登录 / 注册时落到居中首页；刷新恢复令牌时保留当前会话
    let homeSess = S.store.sessions.find((s) => !s.msgs || !s.msgs.length);
    if (!homeSess) { homeSess = newSession(); S.store.sessions.unshift(homeSess); }
    S.store.cur = homeSess.id;
    saveStore();
  }
  renderSessions();
  renderHead();
  renderStream();
  clearPreview();
  $('#pv-code').classList.toggle('wrap', S.wrap);
  $('#pv-wrap').classList.toggle('on', S.wrap);
  renderChanges();
  renderWs();
  autoGrow();
  syncSendBtn();
  moveTabGlider();
  S.booted = true;

  const bootUserId = S.user ? S.user.id : null;
  S.booting = loadWs().then(() => Promise.all([refreshFiles(), pollKb(true)]))
    .then(() => {
      if (!S.user || S.user.id !== bootUserId) return;
      renderBarFiles(); syncPendingFromStore();
    })
    .catch(() => {})
    .finally(() => { S.booting = null; });
  return S.booting;
}

async function enterApp(user, opts = {}) {
  S.user = user;
  S.ws = null;
  S.tree = null;
  S.sel = null;
  S.nav = loadNav();
  renderTree();
  S.perm = 'ask';
  try { if (localStorage.getItem(userKey('cedar.perm')) === 'auto') S.perm = 'auto'; } catch (e) {}
  S.msgIds = new Set();
  S.stepPrev = new Map();
  try {
    localStorage.setItem('trace.lastUsername', user.username);
    localStorage.setItem('trace.authToken', authToken);
  } catch (e) {}

  const initial = (user.username || 'U').trim().slice(0, 1).toUpperCase();
  $('#u-ava').textContent = initial;
  $('#u-name').textContent = user.username;
  $('#u-name').title = user.username;

  const gate = $('#auth-gate');
  if (S.gateTimer) { clearTimeout(S.gateTimer); S.gateTimer = null; }
  if (!gate.hidden) {
    gate.classList.add('leaving');
    S.gateTimer = setTimeout(() => {
      if (!S.user) return;
      gate.hidden = true; gate.classList.remove('leaving'); S.gateTimer = null;
    }, 330);
  }
  await startWorkspaceBoot(opts);
  inputEl.focus();
}

async function doLogout() {
  closeBottomPops();
  if (S.busy) { toast('请先停止当前任务再退出'); return; }
  const btn = $('#logout-btn');
  btn.disabled = true;
  try { if (authToken) await req('/api/auth/logout', {}); } catch (e) { /* 令牌可能已失效 */ }
  clearAuthToken();
  S.user = null;
  S.ws = null;
  cancelDiskSync();
  S.booted = false;
  S.booting = null;
  btn.disabled = false;
  showAuthGate();
  toast('已安全退出当前账号', 'ok');
}

$('#auth-tabs [data-amode="login"]').addEventListener('click', () => setAuthMode('login'));
$('#auth-tabs [data-amode="register"]').addEventListener('click', () => setAuthMode('register'));
$('#auth-pw-toggle').addEventListener('click', () => {
  const pw = $('#auth-password');
  const show = pw.type === 'password';
  pw.type = show ? 'text' : 'password';
  $('#auth-pw-toggle').innerHTML = icon(show ? 'eyeclosed' : 'eye');
  pw.focus();
});
$('#auth-password').addEventListener('input', updateStrength);
$('#auth-username').addEventListener('input', hideAuthError);
$('#auth-password').addEventListener('input', hideAuthError);
$('#auth-password2').addEventListener('input', hideAuthError);

$('#logout-btn').addEventListener('click', doLogout);

$('#auth-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  if (authSubmitting) return;
  const username = ($('#auth-username').value || '').trim();
  const password = $('#auth-password').value || '';
  const confirmPw = $('#auth-password2').value || '';

  if (!username || username.length < 2) { showAuthError('用户名至少需要 2 个字符'); $('#auth-username').focus(); return; }
  if (password.length < 6) { showAuthError('密码长度至少 6 位'); $('#auth-password').focus(); return; }
  if (authMode === 'register' && password !== confirmPw) { showAuthError('两次输入的密码不一致'); $('#auth-password2').focus(); return; }

  authSubmitting = true;
  const btn = $('#auth-submit');
  const lbl = $('#auth-submit-label');
  btn.disabled = true;
  btn.classList.add('loading');
  lbl.textContent = authMode === 'login' ? '正在验证身份…' : '正在创建账号…';
  hideAuthError();

  try {
    const endpoint = authMode === 'register' ? '/api/auth/register' : '/api/auth/login';
    const d = await req(endpoint, { username, password });
    authToken = d.token;
    localStorage.setItem('trace.lastUsername', d.user.username);
    lbl.textContent = '验证通过，正在进入…';
    await enterApp(d.user, { freshLogin: true });
    toast(authMode === 'register' ? `欢迎加入 Cedar，${d.user.username}` : `欢迎回来，${d.user.username}`);
    $('#auth-form').reset();
    updateStrength();
  } catch (err) {
    showAuthError(err.message || '网络请求失败，请稍后重试');
  } finally {
    authSubmitting = false;
    btn.disabled = false;
    btn.classList.remove('loading');
    lbl.textContent = authMode === 'register' ? '注册并进入工作台' : '登录并进入';
  }
});

/* ── 启动：默认深色主题，先校验登录态再加载工作区 ─────────────────────── */

(async function boot() {
  applyTheme(document.documentElement.dataset.theme || 'dark', false);
  setAuthMode('login');
  moveTabGlider();

  // 同步暴露 UI 控制句柄，便于调试与自动化测试
  window.__TRACE_UI__ = { switchTab, preview, openModal, openCmdk, applyTheme, state: S, logout: doLogout, setAuthMode };

  if (authToken) {
    try {
      const d = await req('/api/auth/me');
      await enterApp(d.user);
      return;
    } catch (err) {
      clearAuthToken();
      showAuthGate(err.status === 401 ? '登录已过期，请重新登录' : '暂时无法连接本地服务，请稍后重试');
      return;
    }
  }
  showAuthGate();
})();
