import { $, $$, el, toast } from './ui.js';

function renderKb(st) {
  const oldPbarW = $$('#idx-bars .pbar i').map((x) => x.style.width);
  const line = $('#kb-line');
  const bar = $('#kb-bar');
  const fill = $('#kb-fill');
  const note = $('#kb-note');

  if (!st) {
    line.textContent = '— 片段';
    $('#bar-index').textContent = '索引未建立';
    return;
  }

  const total = st.total_chunks != null ? st.total_chunks : (st.chunks_indexed || 0);
  const done = st.chunks_done != null ? st.chunks_done : total;

  if (st.status === 'running') {
    line.textContent = `${done}/${total}`;
    bar.hidden = false;
    fill.style.width = (total ? Math.round((done / total) * 100) : 6) + '%';
    note.hidden = false;
    note.classList.remove('bad');
    note.textContent = st.current_file ? `处理中：${st.current_file}` : (st.message || '正在后台重建…');
  } else if (st.status === 'error') {
    line.textContent = '索引异常';
    bar.hidden = true;
    note.hidden = false;
    note.classList.add('bad');
    note.textContent = st.message || '重建失败，请稍后重试';
  } else if (st.status === 'done') {
    line.textContent = `${total} 片段`;
    bar.hidden = true;
    note.hidden = true;
  } else {
    line.textContent = total ? `${total} 片段` : '未建立';
    bar.hidden = true;
    note.hidden = !st.message;
    note.textContent = st.message || '';
  }

  $('#idx-chunks').textContent = total;
  $('#idx-files').textContent = st.files_done || st.total_files || 0;
  $('#idx-bars').innerHTML = '';
  const mk = (label, a, b) => {
    const w = el('div', 'pbar-row');
    const pct = b ? Math.min(100, Math.round((a / b) * 100)) : 0;
    w.innerHTML =
      `<div class="pl"><span>${label}</span><span class="mono">${a} / ${b || 0} (${pct}%)</span></div>` +
      `<div class="pbar"><i style="width:${pct}%"></i></div>`;
    return w;
  };
  $('#idx-bars').append(mk('文件扫描进度', st.files_done || 0, st.total_files || 0));
  $('#idx-bars').append(mk('片段向量化进度', done, total));
  if (oldPbarW.length && oldPbarW.some(Boolean)) {
    $$('#idx-bars .pbar i').forEach((barEl, i) => {
      const from = oldPbarW[i];
      const to = barEl.style.width;
      if (from && from !== to) barEl.animate([{ width: from }, { width: to }], { duration: 460, easing: 'cubic-bezier(.22,1,.36,1)' });
    });
  }
  $('#idx-when').textContent =
    st.status === 'running' ? '正在后台重建' :
    st.status === 'done' ? '索引已就绪' :
    st.status === 'error' ? '上次构建失败' : '尚未建立';
  $('#bar-index').textContent = total ? `索引 ${total} 片段` : '索引未建立';
}

// 轮询串行执行。切换工作区或重建索引时，使旧定时器和在途响应一起失效。
export function createKnowledgeBase(S, req, render = renderKb) {
  let generation = 0;
  let timer;

  function stopKbPoll() {
    generation++;
    clearTimeout(timer);
  }

  function update(st) {
    S.kb = st;
    render(st);
    if (st?.status === 'running') timer = setTimeout(() => pollKb(false), 1600);
  }

  async function pollKb(initial) {
    stopKbPoll();
    const current = generation;
    try {
      const st = await req('/api/kb/progress');
      if (current === generation) update(st);
    } catch {
      if (initial && current === generation) update(null);
    }
  }

  async function rebuildKb() {
    stopKbPoll();
    const current = generation;
    const btns = [$('#kb-btn'), $('#idx-rebuild')];
    btns.forEach((b) => { b.disabled = true; });
    try {
      const d = await req('/api/kb/rebuild', {});
      if (current !== generation) return;
      const st = await req('/api/kb/progress');
      if (current !== generation) return;
      update(st);
      if (d.message) {
        const note = $('#kb-note');
        note.hidden = false;
        note.classList.remove('bad');
        note.textContent = d.message;
      }
      toast(d.started_new === false ? '索引任务已在后台运行' : '知识库重建已在后台启动');
    } catch (e) {
      if (current !== generation) return;
      const note = $('#kb-note');
      note.hidden = false;
      note.classList.add('bad');
      note.textContent = '重建失败：' + e.message;
      toast('索引重建失败：' + e.message, 'err', 4000);
    } finally {
      btns.forEach((b) => { b.disabled = false; });
    }
  }

  return { pollKb, rebuildKb, stopKbPoll };
}
