// 每块可以只含半个 UTF-8 字符，也可以含多个事件。冒号开头的心跳无需分发。
export async function readEvents(stream, onEvent) {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  function dispatch(block) {
    const lines = block.split(/\r?\n/)
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice(5).replace(/^ /, ''));
    if (!lines.length) return;
    let event;
    try { event = JSON.parse(lines.join('\n')); } catch { return; }
    onEvent(event);
  }
  try {
    while (true) {
      const { value, done } = await reader.read();
      buf += decoder.decode(value, { stream: !done });
      const blocks = buf.split(/\r?\n\r?\n/);
      buf = blocks.pop();
      for (const block of blocks) dispatch(block);
      if (done) {
        if (buf.trim()) dispatch(buf);
        break;
      }
    }
  } catch (error) {
    await reader.cancel().catch(() => {});
    throw error;
  } finally {
    reader.releaseLock();
  }
}

export function createApi(state, getToken, onExpired, fetchImpl = fetch) {
  async function request(path, body, method, onEvent, signal) {
    const { user, ws } = state;
    const token = getToken();
    const auth = path.startsWith('/api/auth/');
    const scoped = !auth && !path.startsWith('/api/workspace') && !path.startsWith('/api/sessions/');
    const headers = {};
    if (token && path.startsWith('/api/') && path !== '/api/auth/login' && path !== '/api/auth/register') {
      headers.Authorization = 'Bearer ' + token;
    }
    if (ws && scoped) headers['X-Cedar-Workspace'] = encodeURIComponent(ws);
    const options = { method: method || (body === undefined ? 'GET' : 'POST'), headers, signal };
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }

    function checkContext() {
      if (!auth && (user !== state.user || token !== getToken() || (scoped && ws !== state.ws))) {
        throw new Error('账号或工作目录已切换，已丢弃旧响应');
      }
    }

    const response = await fetchImpl(path, options);
    if (response.ok && onEvent) {
      return readEvents(response.body, (event) => {
        checkContext();
        onEvent(event);
      });
    }
    let data;
    try { data = await response.json(); } catch { /* 非 JSON 响应 */ }
    checkContext();
    if (!response.ok) {
      if (response.status === 401 && !auth) onExpired();
      const msg = data?.detail || data?.message || 'HTTP ' + response.status;
      const error = new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
      error.status = response.status;
      error.payload = data;
      throw error;
    }
    return data || {};
  }

  return {
    req: (path, body, method) => request(path, body, method),
    streamChat: (body, onEvent, signal) => request('/api/chat/stream', body, 'POST', onEvent, signal),
  };
}
