import { el, esc, icon } from './ui.js';

const APPROVAL_MODE_META = {
  write:   { tag: 'WRITE',   label: '整文件覆盖',           cls: 'write' },
  append:  { tag: 'APPEND',  label: '追加到文件末尾',       cls: 'append' },
  replace: { tag: 'REPLACE', label: '局部替换',             cls: 'replace' },
  move:    { tag: 'MOVE',    label: '移动 / 重命名',        cls: 'move' },
  delete:  { tag: 'DELETE',  label: '删除文件 · 已备份可恢复', cls: 'delete' },
  mkdir:   { tag: 'MKDIR',   label: '新建文件夹',           cls: 'move' },
  tool:    { tag: 'TOOL',    label: '自造新工具',           cls: 'move' },
  custom:  { tag: 'CUSTOM',  label: '运行自定义工具',       cls: 'move' },
};
function modeMeta(it) { return APPROVAL_MODE_META[it.mode] || APPROVAL_MODE_META.write; }
export function approvalMetaText(it, withSize = true) {
  const meta = modeMeta(it);
  if (it.mode === 'move') return meta.label + (it.overwrite ? ' · 覆盖同名文件' : '');
  if (it.mode === 'replace') {
    const lines = String(it.old_text || '').split('\n').length;
    return `${meta.label} · 原 ${lines} 行${it.replace_all ? ' · 替换全部匹配项' : ''}`;
  }
  if (it.mode === 'mkdir') return meta.label;
  if (it.mode === 'custom' || it.mode === 'tool') {
    if (!it.plugin_version) return '插件信息无效，请拒绝并重新发起';
    const action = it.mode === 'custom' ? '隔离运行' : it.proposal?.overwrite ? '升级插件' : '注册插件';
    return [action, it.mode === 'custom' ? it.tool : it.path, 'v' + it.plugin_version,
      '入口 ' + it.entry, it.timeout + ' 秒', it.enabled === false && '保持停用'].filter(Boolean).join(' · ');
  }
  const c = String(it.content || '');
  return `${meta.label} · ${c.length} 字符 · ${c ? c.split('\n').length : 0} 行`;
}
export function approvalPreviewHtml(it, maxLen = 900) {
  if (it.mode === 'mkdir') {
    return `<pre class="mv-pre">+ 新建目录：${esc(it.path || '')}/</pre>`;
  }
  if (it.mode === 'tool' || it.mode === 'custom') {
    if (!it.permissions || it.permissions.network !== false) {
      return '<pre>' + esc(it.invalid || '缺少有效的权限声明') + '</pre>';
    }
    const files = it.permissions.read.map((path) => JSON.stringify(path)).join('\n') || '无';
    const label = it.mode === 'custom' ? '调用参数' : '参数定义';
    const args = it.mode === 'custom' ? it.content : JSON.stringify(it.parameters, null, 2);
    return '<pre>外部网络禁用 · 不写回宿主文件\n授权复制的文件\n' + esc(files) + '</pre>' +
      '<pre>' + label + '\n' + esc(args) + '</pre><pre>Python\n' + esc(it.code || it.content || '') + '</pre>';
  }
  if (it.mode === 'move') {
    return `<pre class="mv-pre">${esc(it.path || '')}\n→  ${esc(it.dst || '')}</pre>`;
  }
  if (it.mode === 'replace') {
    const o = String(it.old_text || '').slice(0, maxLen);
    const n = String(it.content || '').slice(0, maxLen);
    return `<div class="diff-pair">` +
      `<pre class="diff-pre del">- ${esc(o).replace(/\n/g, '\n- ')}</pre>` +
      `<pre class="diff-pre add">+ ${esc(n).replace(/\n/g, '\n+ ')}</pre></div>`;
  }
  const c = String(it.content || '');
  return c ? `<pre>${esc(c.slice(0, maxLen))}${c.length > maxLen ? '\n…' : ''}</pre>` : '';
}

export function approvalCard(m, decide, saveStore) {
  const ap = m.approval;
  const card = el('div', 'approve');
  const chosen = ap.picked || {};
  ap.items.forEach((it) => { if (chosen[it.tool_call_id] === undefined) chosen[it.tool_call_id] = true; });
  ap.picked = chosen;

  const head = el('div', 'ah');
  const hasOnlyTool = ap.items.length && ap.items.every((it) => it.mode === 'tool');
  const hasToolMix = ap.items.some((it) => it.mode === 'tool') && !hasOnlyTool;
  const gateTag = hasOnlyTool ? '批准后才注册工具' : (hasToolMix ? '未执行 · 待审批' : '未落盘 · 工作区内');
  head.innerHTML =
    `<span class="ah-ic">${icon('shield')}</span>` +
    `<span>${ap.items.length} 项变更等待审批</span>` +
    `<span class="sp"></span>` +
    `<span class="gate-tag">${gateTag}</span>`;
  card.appendChild(head);

  ap.items.forEach((it) => {
    const row = el('div', 'ai');
    const cb = el('div', 'cbx' + (chosen[it.tool_call_id] ? ' on' : ''), icon('check'));
    cb.setAttribute('role', 'checkbox');
    cb.tabIndex = 0;
    cb.setAttribute('aria-checked', chosen[it.tool_call_id] ? 'true' : 'false');

    const toggle = () => {
      const on = !ap.picked[it.tool_call_id];
      ap.picked[it.tool_call_id] = on;
      cb.classList.toggle('on', on);
      cb.setAttribute('aria-checked', String(on));
      syncApprovalFoot(card, ap);
      saveStore();
    };
    cb.addEventListener('click', toggle);
    cb.addEventListener('keydown', (e) => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); toggle(); } });

    const body = el('div');
    const meta = modeMeta(it);
    body.innerHTML =
      `<div class="fn">${esc(it.path)}</div>` +
      `<div class="meta">${esc(approvalMetaText(it))}</div>` +
      approvalPreviewHtml(it, 900);

    const chip = el('span', 'mode-tag mt-' + meta.cls, meta.tag);
    row.append(cb, body, chip);
    card.appendChild(row);
  });

  const foot = el('div', 'af');
  foot.innerHTML =
    `<span class="hint mono"></span>` +
    `<span class="sp"></span>` +
    `<button class="btn" type="button" data-act="deny">全部拒绝</button>` +
    `<button class="btn" type="button" data-act="all">全部允许</button>` +
    `<button class="btn write" type="button" data-act="go">执行选中</button>`;
  foot.querySelector('[data-act="deny"]').onclick = () => decide(m, null, 'deny');
  foot.querySelector('[data-act="all"]').onclick = () => decide(m, null, 'all');
  foot.querySelector('[data-act="go"]').onclick = () => decide(m, ap.picked, 'pick');
  card.appendChild(foot);
  syncApprovalFoot(card, ap);
  return card;
}

function syncApprovalFoot(card, ap) {
  const n = ap.items.filter((x) => ap.picked[x.tool_call_id]).length;
  card.querySelector('.af .hint').textContent = `已选 ${n}/${ap.items.length} 项`;
  card.querySelector('.af .btn.write').disabled = n === 0;
}

// 只更新当前审批卡对应的步骤。恢复失败时允许用户重试原审批。
export function beginDecision(m, picked, kind, sessionId, workspace) {
  const ap = m.approval;
  const body = { session_id: ap.sid || sessionId, workspace, approval_id: ap.approvalId };
  const allowed = Object.fromEntries(ap.items.map(({ tool_call_id: id }) => [
    id, kind === 'all' || (kind === 'pick' && picked?.[id] === true),
  ]));
  if (kind === 'deny') body.deny = true;
  else if (kind === 'all') body.approve = true;
  else body.decisions = allowed;

  const pending = (m.steps || []).filter((step) => step.state === 'wait');
  const wasClosed = m.traceClosed;
  pending.forEach((step, index) => {
    step.tcId ||= ap.items[index]?.tool_call_id;
    step.state = allowed[step.tcId] === true ? 'run' : 'deny';
  });
  ap.done = true;
  m.traceClosed = true;
  return {
    body,
    finish(steps = []) {
      for (const step of pending) {
        if (step.state !== 'run') continue;
        const actual = steps.find((result) => result.tcId === step.tcId);
        step.state = actual?.state || 'err';
      }
    },
    rollback() {
      ap.done = false;
      m.traceClosed = wasClosed;
      for (const step of pending) step.state = 'wait';
    },
  };
}
