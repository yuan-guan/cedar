import { $, el, esc } from './ui.js';

/* ── 代码安全高亮 ───────────────────────────────────────────────────── */

const CODE_RE = /("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|(#[^\n]*|\/\/[^\n]*)|\b(\d+(?:\.\d+)?)\b|\b(def|class|return|if|else|elif|for|while|import|from|as|async|await|function|const|let|var|new|try|except|catch|finally|raise|True|False|None|true|false|null|in|is|not|and|or|with|yield|export|default|public|private|static|void|int|boolean|package)\b|([A-Za-z_]\w*)(?=\s*\()/g;

function highlightLine(line) {
  if (!line) return ' ';
  let out = '', last = 0, m;
  CODE_RE.lastIndex = 0;
  while ((m = CODE_RE.exec(line)) !== null) {
    out += esc(line.slice(last, m.index));
    const cls = m[1] ? 'tok-s' : m[2] ? 'tok-c' : m[3] ? 'tok-n' : m[4] ? 'tok-k' : 'tok-f';
    out += `<span class="${cls}">${esc(m[0])}</span>`;
    last = CODE_RE.lastIndex;
    if (!m[0]) CODE_RE.lastIndex++;
  }
  out += esc(line.slice(last));
  return out || ' ';
}

export function createPreview(S, req) {
  let previewToken = 0;

  function clearPreview() {
    previewToken++;
    S.selContent = '';
    $('#pv-name').textContent = '未选择文件';
    $('#pv-mode').hidden = true;
    $('#pv-code').innerHTML = '<div class="ph">从上方文件树选择一个文件，这里显示带语法着色的只读内容。</div>';
    $('#pv-foot').textContent = 'UTF-8 · 只读预览';
  }

  function renderPreviewContent(content) {
    const code = $('#pv-code');
    code.classList.toggle('wrap', S.wrap);
    $('#pv-wrap').classList.toggle('on', S.wrap);
    code.innerHTML = '';
    if (!content) {
      code.innerHTML = '<div class="ph">这是一个空文件。</div>';
      return;
    }
    const allLines = content.split('\n');
    const maxLines = 1500;
    const frag = document.createDocumentFragment();
    allLines.slice(0, maxLines).forEach((ln, i) => {
      const row = el('div', 'l');
      row.innerHTML = `<span class="ln">${i + 1}</span><span class="tx">${highlightLine(ln)}</span>`;
      frag.appendChild(row);
    });
    code.appendChild(frag);
    code.parentElement.scrollTop = 0;
    const extra = allLines.length > maxLines ? ` · 预览前 ${maxLines} 行` : '';
    return `${allLines.length} 行 · ${new Blob([content]).size} B${extra} · 只读`;
  }

  async function preview(path) {
    const token = ++previewToken;
    $('#pv-name').textContent = path;
    $('#pv-mode').hidden = false;
    $('#pv-mode').textContent = '只读';
    $('#pv-code').innerHTML = '<div class="ph">正在读取文件…</div>';
    $('#pv-foot').textContent = '读取中…';
    try {
      const d = await req('/api/read', { path, offset: 1, limit: 0 });
      if (token !== previewToken) return;
      const content = d.content == null ? '' : String(d.content);
      S.selContent = content;
      $('#pv-foot').textContent = renderPreviewContent(content);
      const pc = $('#pv-code');
      pc.classList.remove('fade-in'); void pc.offsetWidth; pc.classList.add('fade-in');
    } catch (e) {
      if (token !== previewToken) return;
      S.selContent = '';
      $('#pv-code').innerHTML = `<div class="ph error">读取失败：${esc(e.message)}</div>`;
      $('#pv-foot').textContent = '读取失败';
    }
  }

  return { clearPreview, preview };
}
