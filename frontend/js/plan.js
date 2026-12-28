import { el, esc } from './ui.js';

const statuses = {
  planned: '待执行', skipped: '重复项', awaiting_approval: '待审批', succeeded: '成功',
  failed: '失败', denied: '已拒绝', pending_verification: '待核验',
};
const actions = {
  write_file: '写入', replace_in_file: '替换', move_file: '移动', delete_file: '删除',
  create_directory: '新建目录', create_tool: '注册工具',
};
const decisions = { approved: '已批准', auto: '自动批准', not_executed: '未执行' };

export function planItemHtml(item, canRetry = false) {
  const action = Object.hasOwn(actions, item.tool) ? actions[item.tool] : item.tool;
  const status = Object.hasOwn(statuses, item.status) ? item.status : 'pending_verification';
  const details = [decisions[item.decision], item.attempts > 1 && ('执行 ' + item.attempts + ' 次'),
    item.evidence, canRetry && item.retryable && '可重试'].filter(Boolean);
  return '<li><div><strong>' + esc(action) + ' ' + esc(item.target) + '</strong>' +
    '<span class="plan-status ' + status + '">' + statuses[status] + '</span></div>' +
    '<p>' + esc(item.condition) + '</p>' +
    (details.length ? '<p>' + esc(details.join(' · ')) + '</p>' : '') + '</li>';
}

export function retryRequest(message, session, workspace) {
  if (!message.retryId || session.msgs.at(-1) !== message || !workspace ||
      workspace !== session.projectPath || !message.plan?.items.some((i) => i.retryable)) return null;
  return { session_id: session.id, workspace, retry_id: message.retryId };
}

export function planCard(plan, retry) {
  const card = el('details', 'task-plan');
  const items = plan.items;
  const done = items.filter((i) => i.status === 'succeeded').length;
  card.open = items.some((i) => ['failed', 'pending_verification', 'denied'].includes(i.status));
  const summary = el('summary');
  summary.textContent = '任务进度 · ' + done + '/' + items.length + ' 项成功';
  card.append(summary, el('ol', '', items.map((item) => planItemHtml(item, !!retry)).join('')));
  if (retry) {
    const btn = el('button', 'btn');
    btn.type = 'button';
    btn.textContent = '重试失败项（' + items.filter((i) => i.retryable).length + '）';
    btn.onclick = retry;
    card.appendChild(btn);
  }
  return card;
}
