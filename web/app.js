/* Bug Repair Agent 前端：会话列表 / 对话 / 上下文占用 / 成本 */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const app = $('app');
  const input = $('input');
  const sendBtn = $('sendBtn');
  const messagesEl = $('messages');
  const threadEl = $('thread');
  const convList = $('convList');
  const expandBtn = $('expandBtn');
  const panel = $('panel');
  const panelBody = $('panelBody');
  const ctxPill = $('ctxPill');
  const ctxText = $('ctxText');
  const toastEl = $('toast');
  const workspaceTree = $('workspaceTree');
  const convSectionTitle = $('convSectionTitle');
  const browseModal = $('browseModal');
  const browseRootsEl = $('browseRoots');
  const browsePathEl = $('browsePath');
  const browseList = $('browseList');
  const browseManual = $('browseManual');
  const fileModal = $('fileModal');
  const fileRootLabel = $('fileRootLabel');
  const fileList = $('fileList');
  const filePreviewHead = $('filePreviewHead');
  const filePreviewBody = $('filePreviewBody');
  const fileSearch = $('fileSearch');
  const runStatus = $('runStatus');
  const runDot = $('runDot');
  const runActivity = $('runActivity');
  const runTimer = $('runTimer');
  const runStop = $('runStop');
  const runResume = $('runResume');
  const runDismiss = $('runDismiss');
  const runEvents = $('runEvents');
  const workspaceBtn = $('workspaceBtn');
  const workspaceLabel = $('workspaceLabel');

  const BUG_SVG = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="12" cy="13.2" rx="5.4" ry="6.4"></ellipse><path d="M12 7v12.4"></path><path d="M6.7 9.6 3.6 8.1M6.5 13.1H3.2M6.8 16.6 3.9 18.1M17.3 9.6l3.1-1.5M17.5 13.1h3.3M17.2 16.6l2.9 1.5"></path><path d="M9.6 5.6 8.1 3.3M14.4 5.6l1.5-2.3"></path></svg>`;

  const CATEGORY_LABELS = {
    system_prompt: '系统提示词',
    system_tools: '系统工具',
    mcp_tools: 'MCP 工具',
    mcp_instructions: 'MCP 说明',
    deferred_mcp_tools: '延迟 MCP 工具',
    deferred_system_tools: '延迟系统工具',
    agents: '子代理',
    memory_files: '记忆文件',
    skills: '技能',
    slash_commands: '斜杠命令',
    messages: '对话消息',
    autocompact_buffer: '自动压缩预留',
    compact_buffer: '输出预留',
    free_space: '剩余空间',
  };

  const METHOD_LABELS = { exact_count: '精确', api_usage: '锚点', local_estimate: '估算', config: '配置' };
  const VISIBLE_ALWAYS = ['messages', 'autocompact_buffer', 'compact_buffer', 'free_space'];

  const MODE_ORDER = ['default', 'acceptEdits', 'plan', 'dontAsk', 'auto', 'bypassPermissions'];
  const MODE_LABELS = {
    default: '标准模式',
    acceptEdits: '工作区内修改',
    plan: '计划模式',
    dontAsk: '不询问',
    auto: '自动判定',
    bypassPermissions: '跳过权限',
  };
  const MODE_HINTS = {
    default: '每次写入与命令都需要批准',
    acceptEdits: '工作目录内的编辑自动通过',
    plan: '只读：拒绝一切修改',
    dontAsk: '未预批准的调用直接拒绝',
    auto: '分类器判定；不可用时拒绝',
    bypassPermissions: '不推荐，需启动开关',
  };

  const state = {
    sessionId: null,
    sessions: [],
    messages: [],
    usage: null,
    cost: null,
    workspace: null,
    workspaces: [],
    activeWorkspaceId: null,
    capabilities: null,
    approvals: [],
    pollTimer: null,
    progressTimer: null,
    runClock: null,
    runSnapshot: null,
    sending: false,
    counting: false,
    expanded: false,
    panelOpen: false,
    browsePath: null,
    browseParent: null,
    filePath: '',
    fileParent: '',
    fileEntries: [],
  };

  /* ---------------------------------------------------------------- 工具 */

  function escapeHtml(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }

  function fmt(n) {
    if (n == null || Number.isNaN(Number(n))) return '—';
    return Number(n).toLocaleString('zh-CN');
  }

  function fmtWindow(n) {
    if (n == null) return '未知';
    if (n >= 1_000_000) return `${Math.round((n / 1_000_000) * 10) / 10}M`;
    if (n >= 1_000) return `${Math.round(n / 1000)}K`;
    return String(n);
  }

  function money(v) {
    if (v == null) return '—';
    const n = Number(v);
    if (!Number.isFinite(n)) return '—';
    if (n === 0) return '¥0';
    const s = n.toFixed(6).replace(/0+$/, '').replace(/\.$/, '');
    return '¥' + s;
  }

  function relTime(iso) {
    const t = new Date(iso).getTime();
    if (!Number.isFinite(t)) return '';
    const diff = Math.max(0, Date.now() - t) / 1000;
    if (diff < 60) return '刚刚';
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小时`;
    if (diff < 86400 * 30) return `${Math.floor(diff / 86400)} 天`;
    if (diff < 86400 * 365) return `${Math.floor(diff / 86400 / 30)} 个月`;
    return `${Math.floor(diff / 86400 / 365)} 年`;
  }

  function toast(message) {
    toastEl.textContent = message;
    toastEl.hidden = false;
    requestAnimationFrame(() => toastEl.classList.add('is-show'));
    clearTimeout(toast._t);
    toast._t = setTimeout(() => {
      toastEl.classList.remove('is-show');
      setTimeout(() => { toastEl.hidden = true; }, 200);
    }, 2600);
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { 'Content-Type': 'application/json' },
      ...options,
    });
    if (!res.ok) {
      let detail = '';
      try {
        const data = await res.json();
        const info = data && data.detail;
        detail = typeof info === 'string'
          ? info
          : (info && (info.message || info.error_code)) || '';
      } catch (_) {
        try { detail = (await res.text()).slice(0, 240); } catch (__) { /* ignore */ }
      }
      throw new Error(`HTTP ${res.status}${detail ? ' · ' + detail : ''}`);
    }
    return res.json();
  }

  /* ---------------------------------------------------------------- Markdown */

  function inlineFmt(s) {
    return s
      .replace(/`([^`]+)`/g, '<code>$1</code>')
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noreferrer noopener">$1</a>');
  }

  function blocksToHtml(segment) {
    const lines = segment.replace(/\r\n/g, '\n').split('\n');
    const out = [];
    let para = [];
    let list = null;

    const flushPara = () => {
      if (para.length) { out.push(`<p>${inlineFmt(para.join('<br>'))}</p>`); para = []; }
    };
    const flushList = () => {
      if (list) {
        out.push(`<${list.tag}>${list.items.map((i) => `<li>${inlineFmt(i)}</li>`).join('')}</${list.tag}>`);
        list = null;
      }
    };

    for (const raw of lines) {
      const line = raw.trimEnd();
      if (!line.trim()) { flushPara(); flushList(); continue; }

      let m = line.match(/^(#{1,4})\s+(.*)$/);
      if (m) {
        flushPara(); flushList();
        const level = Math.min(m[1].length, 3);
        out.push(`<h${level}>${inlineFmt(m[2])}</h${level}>`);
        continue;
      }
      if (/^(-{3,}|\*{3,})$/.test(line.trim())) { flushPara(); flushList(); out.push('<hr>'); continue; }

      m = line.match(/^[-*+]\s+(.*)$/);
      if (m) {
        flushPara();
        if (!list || list.tag !== 'ul') { flushList(); list = { tag: 'ul', items: [] }; }
        list.items.push(m[1]);
        continue;
      }
      m = line.match(/^\d+[.)]\s+(.*)$/);
      if (m) {
        flushPara();
        if (!list || list.tag !== 'ol') { flushList(); list = { tag: 'ol', items: [] }; }
        list.items.push(m[1]);
        continue;
      }
      m = line.match(/^&gt;\s?(.*)$/);
      if (m) { flushPara(); flushList(); out.push(`<blockquote>${inlineFmt(m[1])}</blockquote>`); continue; }

      if (list) { list.items[list.items.length - 1] += ' ' + line; continue; }
      para.push(line);
    }
    flushPara();
    flushList();
    return out.join('');
  }

  function mdToHtml(src) {
    const chunks = String(src == null ? '' : src).split(/```/);
    let html = '';
    chunks.forEach((chunk, index) => {
      if (index % 2 === 1) {
        const m = chunk.match(/^([\w+-]*)\r?\n([\s\S]*)$/);
        const code = m ? m[2] : chunk;
        html += `<pre><code>${escapeHtml(code.replace(/\s+$/, ''))}</code></pre>`;
      } else {
        html += blocksToHtml(escapeHtml(chunk));
      }
    });
    return html;
  }

  /* ---------------------------------------------------------------- 渲染：工作区 */

  function activeWorkspace() {
    return state.workspaces.find((item) => item.id === state.activeWorkspaceId) || null;
  }

  function updateWorkspaceLabel() {
    const workspace = activeWorkspace();
    workspaceLabel.textContent = workspace ? (workspace.title || workspace.path) : '未分组';
    workspaceBtn.title = workspace
      ? `${workspace.path}\n点击切换工作区`
      : '当前没有工作区，点击选择';
    workspaceBtn.classList.toggle('is-muted', !workspace);
  }

  function renderWorkspaceTree() {
    updateWorkspaceLabel();
    workspaceTree.innerHTML = '';
    if (!state.workspaces.length) {
      const empty = document.createElement('div');
      empty.className = 'tree-empty';
      empty.textContent = '还没有工作区';
      workspaceTree.appendChild(empty);
      return;
    }
    state.workspaces.forEach((workspace) => {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'tree-item' + (workspace.id === state.activeWorkspaceId ? ' is-active' : '');
      item.dataset.workspaceId = workspace.id;
      item.title = `${workspace.path}\n${workspace.status === 'ok' ? '目录可用' : '目录缺失'}`;

      const icon = document.createElement('span');
      icon.className = 'tree-icon';
      icon.textContent = workspace.status === 'ok' ? '▸' : '!';
      const label = document.createElement('span');
      label.className = 'tree-label';
      label.textContent = workspace.title || workspace.path;
      const count = document.createElement('span');
      count.className = 'tree-count';
      count.textContent = String((workspace.session_ids || []).length);
      item.append(icon, label, count);
      workspaceTree.appendChild(item);
    });
  }

  async function loadWorkspaces() {
    try {
      const data = await api('/workspaces');
      state.workspaces = data.workspaces || [];
      const exists = state.workspaces.some((item) => item.id === state.activeWorkspaceId);
      if (!exists) {
        state.activeWorkspaceId = data.default_workspace_id
          || (state.workspaces[0] && state.workspaces[0].id)
          || null;
      }
      renderWorkspaceTree();
    } catch (err) {
      console.warn('load workspaces failed', err);
    }
  }

  async function selectWorkspace(workspaceId) {
    const previous = state.activeWorkspaceId;
    state.activeWorkspaceId = workspaceId || null;
    if (previous !== state.activeWorkspaceId && !state.sending && !state.messages.length) {
      // 空白页切工作区：丢弃上一个工作区里尚未发送的空会话身份
      state.sessionId = null;
      state.usage = null;
      state.cost = null;
      state.workspace = null;
      renderStatus();
    }
    renderWorkspaceTree();
    const workspace = activeWorkspace();
    convSectionTitle.textContent = workspace ? workspace.title : '全部会话';
    await loadSessions();
  }

  /* ---------------------------------------------------------------- 渲染：会话 */

  function renderSessions() {
    convList.innerHTML = '';
    const limit = 9;
    const items = state.expanded ? state.sessions : state.sessions.slice(0, limit);

    if (!state.sessions.length) {
      const li = document.createElement('li');
      li.className = 'empty-tip';
      li.textContent = '还没有会话，发一条消息开始';
      convList.appendChild(li);
    }

    items.forEach((session) => {
      const li = document.createElement('li');
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'conv' + (session.session_id === state.sessionId ? ' is-active' : '');
      btn.dataset.id = session.session_id;
      btn.title = session.title || '未命名会话';

      const title = document.createElement('span');
      title.className = 'conv-title';
      title.textContent = session.title || '未命名会话';

      const time = document.createElement('span');
      time.className = 'conv-time';
      time.textContent = relTime(session.updated_at);

      btn.append(title, time);
      li.appendChild(btn);
      convList.appendChild(li);
    });

    const rest = state.sessions.length - limit;
    if (state.expanded) {
      expandBtn.hidden = false;
      expandBtn.textContent = '收起';
    } else if (rest > 0) {
      expandBtn.hidden = false;
      expandBtn.textContent = `展开其余 ${rest} 个会话`;
    } else {
      expandBtn.hidden = true;
    }
  }

  async function loadSessions() {
    try {
      const data = state.activeWorkspaceId
        ? await api(`/sessions?workspace_id=${encodeURIComponent(state.activeWorkspaceId)}`)
        : await api('/sessions');
      state.sessions = data.sessions || [];
      const workspace = activeWorkspace();
      convSectionTitle.textContent = workspace ? workspace.title : '全部会话';
      renderSessions();
    } catch (err) {
      console.warn('load sessions failed', err);
    }
  }

  /* ---------------------------------------------------------------- 渲染：消息 */

  function contentToText(content) {
    if (typeof content === 'string') return content;
    if (Array.isArray(content)) {
      return content.map((block) => {
        if (typeof block === 'string') return block;
        if (block && typeof block === 'object') {
          if (block.type === 'text') return block.text || '';
          return `[${block.type || 'block'}]`;
        }
        return '';
      }).filter(Boolean).join('\n');
    }
    if (content == null) return '';
    return String(content);
  }

  function toolCallNode(call) {
    const box = document.createElement('div');
    box.className = 'tool-call';
    const label = document.createElement('div');
    label.className = 'tool-label';
    label.textContent = `调用工具 ${(call && call.name) || '未知'}`;
    const block = document.createElement('div');
    block.className = 'tool-block';
    block.textContent = JSON.stringify((call && call.args) || {}, null, 2);
    block.addEventListener('click', () => block.classList.toggle('is-open'));
    box.append(label, block);
    return box;
  }

  // callNames：tool_call_id → 工具名，给没有自带 name 的结果行兜底
  function messageNode(message, callNames) {
    const names = callNames || new Map();
    if (message.role === 'human') {
      const wrap = document.createElement('div');
      wrap.className = 'msg user';
      const bubble = document.createElement('div');
      bubble.className = 'bubble';
      bubble.textContent = contentToText(message.content);
      wrap.appendChild(bubble);
      return wrap;
    }

    if (message.role === 'tool') {
      const wrap = document.createElement('div');
      wrap.className = 'msg tool';
      const mark = document.createElement('div');
      mark.className = 'mark';
      mark.innerHTML = BUG_SVG;
      const body = document.createElement('div');
      body.className = 'body';
      const label = document.createElement('div');
      label.className = 'tool-label';
      const toolName = message.name || names.get(message.toolCallId) || '';
      label.textContent = toolName ? `工具返回 · ${toolName}` : '工具返回';
      const block = document.createElement('div');
      block.className = 'tool-block';
      block.textContent = contentToText(message.content);
      block.addEventListener('click', () => block.classList.toggle('is-open'));
      body.append(label, block);
      wrap.append(mark, body);
      return wrap;
    }

    if (message.role === 'error') {
      const wrap = document.createElement('div');
      wrap.className = 'msg error';
      const bubble = document.createElement('div');
      bubble.className = 'bubble';
      bubble.textContent = contentToText(message.content);
      wrap.appendChild(bubble);
      return wrap;
    }

    // 模型调工具的那一轮正文为空：要靠工具调用卡片把"做了什么"显示出来。
    // 既没正文也没调用的消息（如中断残留）不留一行空图标。
    const text = contentToText(message.content).trim();
    const calls = message.toolCalls || [];
    if (!text && !calls.length) return null;

    const wrap = document.createElement('div');
    wrap.className = 'msg assistant';
    const mark = document.createElement('div');
    mark.className = 'mark';
    mark.innerHTML = BUG_SVG;
    const body = document.createElement('div');
    body.className = 'body';
    if (text) body.innerHTML = mdToHtml(text);
    calls.forEach((call) => body.appendChild(toolCallNode(call)));
    wrap.append(mark, body);
    return wrap;
  }

  function renderMessages() {
    messagesEl.innerHTML = '';
    // 先登记全部调用的工具名，结果行可能排在调用的后面
    const callNames = new Map();
    state.messages.forEach((message) => {
      (message.toolCalls || []).forEach((call) => {
        if (call && call.id && call.name) callNames.set(call.id, call.name);
      });
    });
    state.messages.forEach((message) => {
      const node = messageNode(message, callNames);
      if (node) messagesEl.appendChild(node);
    });
  }

  function showTyping() {
    const wrap = document.createElement('div');
    wrap.className = 'msg assistant';
    wrap.id = 'typing';
    const mark = document.createElement('div');
    mark.className = 'mark';
    mark.innerHTML = BUG_SVG;
    const body = document.createElement('div');
    body.className = 'body';
    body.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
    wrap.append(mark, body);
    messagesEl.appendChild(wrap);
    scrollToBottom();
  }

  function hideTyping() {
    const el = $('typing');
    if (el) el.remove();
  }

  function scrollToBottom() {
    requestAnimationFrame(() => { threadEl.scrollTop = threadEl.scrollHeight; });
  }

  function setEmpty(isEmpty) {
    app.classList.toggle('is-empty', isEmpty);
  }

  /* ---------------------------------------------------------------- 数据 */

  async function loadHistory(sessionId) {
    const data = await api(`/history/${encodeURIComponent(sessionId)}`);
    state.messages = (data.messages || [])
      .filter((m) => m.role !== 'system')
      .map((m) => ({
        role: m.role,
        content: contentToText(m.content),
        // 工具调用与来源工具名要留住：这是中间步骤在界面上唯一的来源
        toolCalls: Array.isArray(m.tool_calls) ? m.tool_calls : [],
        name: m.name || '',
        toolCallId: m.tool_call_id || '',
      }));
    renderMessages();
    setEmpty(state.messages.length === 0);
    if (state.messages.length) scrollToBottom();
  }

  async function refreshUsage(exact = false) {
    if (!state.sessionId) return;
    const sessionId = encodeURIComponent(state.sessionId);
    const data = exact
      ? await api(`/context/${sessionId}/count`, { method: 'POST' })
      : await api(`/context/${sessionId}`);
    state.usage = data;
    renderStatus();
    if (state.panelOpen) renderPanel();
  }

  async function refreshCost() {
    if (!state.sessionId) return;
    try {
      state.cost = await api(`/cost/${encodeURIComponent(state.sessionId)}`);
      if (state.panelOpen) renderPanel();
    } catch (err) {
      console.warn('load cost failed', err);
    }
  }

  async function refreshWorkspace() {
    if (!state.sessionId) return;
    try {
      state.workspace = await api(`/workspace/${encodeURIComponent(state.sessionId)}`);
      updateModeLabels();
      if (state.panelOpen) renderPanel();
    } catch (err) {
      console.warn('load workspace failed', err);
    }
  }

  async function loadCapabilities() {
    try {
      state.capabilities = await api('/workspace/capabilities');
    } catch (err) {
      console.warn('load capabilities failed', err);
    }
  }

  /* ---------------------------------------------------------------- 审批卡片 */

  function approvalCard(item) {
    const suggestions = item.suggestions || [];
    const canAlways = suggestions.length > 0;
    const rule = canAlways
      ? `<div class="approval-rule">总是允许将写入规则 <code>${escapeHtml(suggestions[0])}</code>（仅本会话）</div>`
      : '<div class="approval-rule">该请求无法生成安全规则，"总是允许"不可用</div>';
    return `<div class="approval" data-id="${escapeHtml(item.id)}">
      <div class="approval-head">
        <span class="approval-badge">需要授权</span>
        <b>${escapeHtml(item.tool_name)}</b>
        <span class="approval-reason">${escapeHtml(item.reason || '')}</span>
      </div>
      <div class="approval-msg">${escapeHtml(item.message || '')}</div>
      <pre class="approval-input">${escapeHtml(item.input_summary || '')}</pre>
      ${rule}
      <div class="approval-actions">
        <button type="button" class="pbtn primary" data-decision="allow_once">允许一次</button>
        <button type="button" class="pbtn" data-decision="allow_always" ${canAlways ? '' : 'disabled'}>总是允许</button>
        <button type="button" class="pbtn" data-decision="deny_once">拒绝</button>
        <button type="button" class="pbtn danger" data-decision="deny_always">总是拒绝</button>
      </div>
    </div>`;
  }

  function renderApprovals() {
    const host = $('approvals');
    if (!host) return;
    const items = state.approvals || [];
    host.hidden = items.length === 0;
    host.innerHTML = items.map(approvalCard).join('');
  }

  async function pollApprovals() {
    if (!state.sessionId) return;
    try {
      const data = await api(`/approvals/${encodeURIComponent(state.sessionId)}/pending`);
      state.approvals = data.approvals || [];
      renderApprovals();
    } catch (err) {
      // 审批通道不可用时不影响对话本身
    }
  }

  function startApprovalPolling() {
    stopApprovalPolling();
    pollApprovals();
    state.pollTimer = setInterval(pollApprovals, 800);
  }

  function stopApprovalPolling() {
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = null;
    state.approvals = [];
    renderApprovals();
  }

  async function decideApproval(id, decision) {
    if (!state.sessionId) return;
    try {
      await api(
        `/approvals/${encodeURIComponent(state.sessionId)}/${encodeURIComponent(id)}/decide`,
        { method: 'POST', body: JSON.stringify({ decision }) },
      );
      state.approvals = state.approvals.filter((item) => item.id !== id);
      renderApprovals();
      toast(decision.startsWith('allow') ? '已允许' : '已拒绝');
    } catch (err) {
      toast(`裁决失败：${err.message}`);
      pollApprovals();
    }
  }

  /* ---------------------------------------------------------------- 运行进度 / 中断 */

  function fmtElapsed(ms) {
    const total = Math.max(0, Math.floor(Number(ms || 0) / 1000));
    if (total < 60) return `${total}s`;
    const minutes = Math.floor(total / 60);
    const seconds = total % 60;
    if (minutes < 60) return `${minutes}m ${seconds}s`;
    return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
  }

  function runElapsedMs() {
    const snap = state.runSnapshot;
    if (!snap || !snap.started_at) return 0;
    const end = snap.finished_at ? snap.finished_at * 1000 : Date.now();
    return Math.max(0, end - snap.started_at * 1000);
  }

  function renderRunStatus() {
    const snap = state.runSnapshot;
    const active = !!(snap && (snap.running || snap.stopping));
    const busy = state.sending || active;
    const canResume = !!(snap && snap.can_resume && !busy);
    if (!busy && !canResume) {
      runStatus.hidden = true;
      stopRunClock();
      return;
    }
    runStatus.hidden = false;
    runStatus.classList.toggle('is-running', busy);
    runStatus.classList.toggle('is-done', !busy);
    runDot.className = 'run-dot' + (busy ? ' is-running' : ' is-done');

    let activity;
    if (snap && (snap.running || snap.stopping)) activity = snap.activity || '正在思考';
    else if (busy) activity = '正在启动…';
    else activity = '已停止 · 可继续';
    runActivity.textContent = activity;
    runTimer.textContent = fmtElapsed(runElapsedMs());

    const stoppable = !!(snap && (snap.running || snap.stopping));
    runStop.hidden = !stoppable;
    runStop.disabled = !!(snap && snap.stopping);
    runResume.hidden = !canResume;
    runDismiss.hidden = !canResume;

    runEvents.innerHTML = '';
    const events = (snap && snap.events) || [];
    events.slice(-6).forEach((event) => {
      const li = document.createElement('li');
      li.className = `run-event run-event-${event.kind || 'info'}`;
      const label = document.createElement('span');
      label.className = 'run-event-label';
      label.textContent = event.label || '';
      const detail = document.createElement('span');
      detail.className = 'run-event-detail';
      detail.textContent = event.detail || '';
      const time = document.createElement('span');
      time.className = 'run-event-time';
      time.textContent = event.duration_ms != null ? `${event.duration_ms}ms` : '';
      li.append(label, detail, time);
      runEvents.appendChild(li);
    });

    if (busy) startRunClock();
    else stopRunClock();
  }

  async function pollProgress() {
    const sessionId = state.sessionId;
    if (!sessionId) return;
    try {
      const data = await api(`/chat/${encodeURIComponent(sessionId)}/progress`);
      if (sessionId !== state.sessionId) return;
      state.runSnapshot = data;
      renderRunStatus();
    } catch (err) {
      // 进度是 best-effort：接口暂不可用不影响对话
    }
  }

  function startProgressPolling() {
    stopProgressPolling();
    pollProgress();
    state.progressTimer = setInterval(pollProgress, 700);
  }

  function stopProgressPolling() {
    if (state.progressTimer) clearInterval(state.progressTimer);
    state.progressTimer = null;
  }

  function startRunClock() {
    if (state.runClock) return;
    state.runClock = setInterval(() => {
      if (!runStatus.hidden) renderRunStatus();
    }, 1000);
  }

  function stopRunClock() {
    if (state.runClock) clearInterval(state.runClock);
    state.runClock = null;
  }

  async function stopRun() {
    const sessionId = state.sessionId;
    if (!sessionId) return;
    runStop.disabled = true;
    runActivity.textContent = '正在停止…';
    try {
      await api(`/chat/${encodeURIComponent(sessionId)}/stop`, { method: 'POST' });
      toast('正在停止当前回复…');
    } catch (err) {
      toast(`停止失败：${err.message}`);
      runStop.disabled = false;
    }
    pollProgress();
  }

  async function resumeRun() {
    if (!state.sessionId || state.sending) return;
    const sessionId = state.sessionId;
    state.sending = true;
    state.runSnapshot = null;
    updateSend();
    showTyping();
    startProgressPolling();
    startApprovalPolling();
    try {
      await api(`/chat/${encodeURIComponent(sessionId)}/resume`, { method: 'POST' });
      hideTyping();
      await loadHistory(sessionId);
      await Promise.all([
        refreshUsage().catch(() => {}),
        refreshCost(),
        refreshWorkspace().catch(() => {}),
        loadSessions(),
        loadWorkspaces(),
      ]);
    } catch (err) {
      hideTyping();
      state.messages.push({ role: 'error', content: `续跑失败：${err.message}` });
      renderMessages();
      scrollToBottom();
    } finally {
      stopApprovalPolling();
      state.sending = false;
      updateSend();
      await pollProgress();
      if (state.runSnapshot && state.runSnapshot.running) startProgressPolling();
      input.focus();
    }
  }

  /* ---------------------------------------------------------------- 权限模式 */

  function updateModeLabels() {
    const mode = (state.workspace && state.workspace.permissions && state.workspace.permissions.mode) || 'acceptEdits';
    const label = MODE_LABELS[mode] || mode;
    document.querySelectorAll('.mode-label').forEach((node) => { node.textContent = label; });
  }

  function closeModeMenu() {
    const menu = $('modeMenu');
    if (menu) menu.remove();
  }

  function openModeMenu(anchor) {
    closeModeMenu();
    closeWorkspaceMenu();
    const menu = document.createElement('div');
    menu.className = 'mode-menu';
    menu.id = 'modeMenu';
    const current = (state.workspace && state.workspace.permissions && state.workspace.permissions.mode) || 'acceptEdits';
    const bypassAllowed = !!(state.capabilities && state.capabilities.bypass_allowed);

    MODE_ORDER.forEach((mode) => {
      const locked = mode === 'bypassPermissions' && !bypassAllowed;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'mode-item' + (mode === current ? ' is-active' : '');
      btn.disabled = locked;
      const name = document.createElement('span');
      name.textContent = MODE_LABELS[mode];
      const hint = document.createElement('small');
      hint.textContent = locked
        ? '需用 --dangerously-skip-permissions 启动'
        : MODE_HINTS[mode];
      btn.append(name, hint);
      btn.addEventListener('click', () => {
        closeModeMenu();
        setMode(mode);
      });
      menu.appendChild(btn);
    });

    document.body.appendChild(menu);
    const rect = anchor.getBoundingClientRect();
    const width = 280;
    menu.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))}px`;
    menu.style.top = `${Math.min(rect.bottom + 6, window.innerHeight - menu.offsetHeight - 8)}px`;
  }

  function closeWorkspaceMenu() {
    const menu = $('workspaceMenu');
    if (menu) menu.remove();
  }

  function openWorkspaceMenu(anchor) {
    closeWorkspaceMenu();
    closeModeMenu();
    const menu = document.createElement('div');
    menu.className = 'mode-menu';
    menu.id = 'workspaceMenu';
    menu.style.width = '300px';

    const title = document.createElement('div');
    title.className = 'mode-menu-title';
    title.textContent = '切换工作区';
    menu.appendChild(title);

    if (!state.workspaces.length) {
      const empty = document.createElement('div');
      empty.className = 'mode-menu-empty';
      empty.textContent = '还没有工作区';
      menu.appendChild(empty);
    }

    state.workspaces.forEach((workspace) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'mode-item' + (workspace.id === state.activeWorkspaceId ? ' is-active' : '');
      const name = document.createElement('span');
      name.textContent = workspace.title || workspace.path;
      const hint = document.createElement('small');
      hint.textContent = workspace.path;
      btn.append(name, hint);
      btn.addEventListener('click', () => {
        closeWorkspaceMenu();
        if (workspace.id !== state.activeWorkspaceId) selectWorkspace(workspace.id);
      });
      menu.appendChild(btn);
    });

    const divider = document.createElement('div');
    divider.className = 'mode-menu-divider';
    const create = document.createElement('button');
    create.type = 'button';
    create.className = 'mode-item';
    const createName = document.createElement('span');
    createName.textContent = '＋ 新建工作区';
    const createHint = document.createElement('small');
    createHint.textContent = '选择一个目录并加入工作区';
    create.append(createName, createHint);
    create.addEventListener('click', () => {
      closeWorkspaceMenu();
      openBrowse();
    });
    menu.append(divider, create);

    document.body.appendChild(menu);
    const rect = anchor.getBoundingClientRect();
    const width = 300;
    menu.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))}px`;
    menu.style.top = `${Math.min(rect.bottom + 6, window.innerHeight - menu.offsetHeight - 8)}px`;
  }

  async function setMode(mode) {
    if (!state.sessionId) return;
    const current = state.workspace && state.workspace.permissions && state.workspace.permissions.mode;
    if (mode === current) return;
    try {
      state.workspace = await api(
        `/workspace/${encodeURIComponent(state.sessionId)}/permissions`,
        { method: 'POST', body: JSON.stringify({ mode }) },
      );
      updateModeLabels();
      if (state.panelOpen) renderPanel();
      toast(`权限模式：${MODE_LABELS[mode] || mode}`);
      refreshWorkspace();
    } catch (err) {
      toast(`切换模式失败：${err.message}`);
    }
  }

  /* ---------------------------------------------------------------- 渲染：工作空间 */

  const TRUST_LABELS = { trusted: '可信', untrusted: '不可信', unknown: '未知' };

  function shortPath(value) {
    if (!value) return '—';
    const parts = String(value).split(/[\\/]/).filter(Boolean);
    return parts.length <= 2 ? String(value) : '…/' + parts.slice(-2).join('/');
  }

  function workspaceSection() {
    const ws = state.workspace;
    if (!ws) return '';
    const additional = (ws.additional_directories || []).map((item) => item.canonicalPath);
    const roots = (ws.roots || [])
      .map((root, index) => {
        const label = index === 0 ? 'cwd' : '追加';
        const remove = index === 0
          ? ''
          : `<button class="ws-x" data-action="rm-dir" data-path="${escapeHtml(root)}">移除</button>`;
        return `<div class="ws-root">
          <span class="ws-tag">${label}</span>
          <code title="${escapeHtml(root)}">${escapeHtml(root)}</code>${remove}
        </div>`;
      })
      .join('');
    const sandbox = ws.sandbox || {};
    const hint = additional.length ? '' : '<div class="note">工作目录外的路径需要先添加为工作目录。</div>';
    const rules = ws.rules || {};
    const ruleCounts = `user ${rules.user || 0} · project ${rules.project || 0} · local ${rules.local || 0} · cli ${rules.cli || 0} · session ${rules.session || 0}`;
    const rulesPath = (state.capabilities && state.capabilities.user_rules_path)
      || '~/.bug_repair_agent/permissions.json';

    const writable = (ws.writable_roots || [])
      .map((root) => `<div class="ws-root"><span class="ws-tag">写根</span><code title="${escapeHtml(root)}">${escapeHtml(root)}</code></div>`)
      .join('');
    return `<div class="panel-section">
      <h3>工作空间 <em>${ws.restricted ? 'restricted' : escapeHtml(ws.permissions.mode)}</em></h3>
      <div class="kv"><span>所属工作区</span><b>${escapeHtml(ws.workspace_title || '未分组')}</b></div>
      <div class="kv"><span>工作区状态</span><b>${escapeHtml(ws.workspace_status || 'ungrouped')}</b></div>
      ${roots}
      ${writable}
      <div class="ws-add">
        <input id="wsPath" type="text" spellcheck="false" placeholder="添加工作目录，如 D:/Projects/Shared">
        <button class="pbtn" data-action="add-dir">添加</button>
      </div>
      ${hint}
      <div class="panel-actions" style="margin:8px 0">
        <button class="pbtn" data-action="open-files">浏览文件</button>
        <button class="pbtn" data-action="open-browse">添加工作区</button>
      </div>
      <label class="ws-toggle">
        <input type="checkbox" id="wsRestricted" ${ws.restricted ? 'checked' : ''}>
        <span>只允许在工作目录内读写</span>
      </label>
      <div class="kv"><span>有效工作目录</span><b title="${escapeHtml(ws.cwd)}">${escapeHtml(shortPath(ws.cwd))}</b></div>
      <div class="kv"><span>原始项目</span><b title="${escapeHtml(ws.original_cwd)}">${escapeHtml(shortPath(ws.original_cwd))}</b></div>
      <div class="kv"><span>项目信任</span><b>${TRUST_LABELS[ws.trust_status] || ws.trust_status}</b></div>
      <div class="kv"><span>沙箱模式</span><b>${escapeHtml(ws.sandbox_mode || 'workspace-write')}</b></div>
      <div class="kv"><span>系统沙箱</span><b>${sandbox.available ? '已启用' : '未启用（应用层防护）'}</b></div>
      <div class="kv"><span>权限模式</span><b>${escapeHtml(MODE_LABELS[ws.permissions.mode] || ws.permissions.mode)}</b></div>
      <div class="kv"><span>规则条数</span><b>${escapeHtml(ruleCounts)}</b></div>
      <div class="note">规则只读展示（user / project / local / cli / session）。改规则请编辑
        <code>${escapeHtml(rulesPath)}</code> 或项目 <code>.bug_repair_agent/settings.json</code>。</div>
    </div>`;
  }

  /* ---------------------------------------------------------------- 渲染：状态条 */

  function renderStatus() {
    const usage = state.usage;
    ctxPill.classList.remove('is-exact', 'is-warn', 'is-over');
    if (!usage) {
      ctxText.textContent = '上下文 —';
      return;
    }
    const pct = usage.percentage;
    const total = usage.total_tokens || 0;
    const win = usage.raw_max_tokens;

    let classes = [];
    if (usage.over_limit) classes.push('is-over');
    else if (pct != null && pct >= 85) classes.push('is-warn');
    else if (usage.is_total_estimated === false) classes.push('is-exact');
    if (classes.length) ctxPill.classList.add(...classes);

    const tail = usage.is_total_estimated ? '估算' : (usage.count_method === 'count_tokens' ? '精确' : '锚点');
    ctxText.textContent = `上下文 ${fmt(total)} / ${fmtWindow(win)} · ${pct == null ? '—' : pct.toFixed(1)}% · ${tail}`;
  }

  /* ---------------------------------------------------------------- 渲染：面板 */

  const NO_BAR = ['free_space', 'autocompact_buffer', 'compact_buffer'];

  function catRow(cat, maxTokens) {
    const tokens = cat.tokens || 0;
    const isFree = NO_BAR.includes(cat.name);
    const width = isFree ? 0 : Math.max(2, Math.round((tokens / Math.max(maxTokens, 1)) * 100));
    const tag = METHOD_LABELS[cat.method] || '';
    const tagClass = cat.method === 'exact_count' ? 'exact' : (cat.method === 'api_usage' ? 'anchor' : '');
    return `<div class="cat${isFree ? ' is-free' : ''}" title="${CATEGORY_LABELS[cat.name] || cat.name}：${fmt(tokens)} tokens">
      <span class="cat-name">${CATEGORY_LABELS[cat.name] || cat.name}</span>
      <span class="cat-track"><i style="width:${width}%"></i></span>
      <span class="cat-num">${fmt(tokens)}</span>
      <span class="cat-tag ${tagClass}">${tag}</span>
    </div>`;
  }

  const COUNT_METHODS = {
    count_tokens: 'CountTokens（免费）',
    fallback: 'max_tokens=1 降级（计费）',
    http: 'HTTP CountTokens',
    local_estimate: '未启用精确计数',
  };

  function countMethodLabel(usage) {
    const base = COUNT_METHODS[usage.count_method] || usage.count_method || '—';
    return usage.count_requests ? `${base} · ${usage.count_requests} 次` : base;
  }

  function renderPanel() {
    const usage = state.usage;
    if (!usage) {
      panelBody.innerHTML =
        workspaceSection() ||
        '<div class="panel-empty">发送一条消息后，这里显示上下文占用与成本</div>';
      return;
    }

    const win = usage.raw_max_tokens;
    const pct = usage.percentage;
    const total = usage.total_tokens || 0;
    const barWidth = Math.min(100, Math.max(0, pct == null ? 0 : pct));
    const barClass = usage.over_limit ? ' is-over' : (pct != null && pct >= 85 ? ' is-warn' : '');

    const cats = (usage.categories || []).filter((c) => (c.tokens || 0) > 0 || VISIBLE_ALWAYS.includes(c.name));
    // 预留/空闲类不参与缩放，否则内容类别的条会全部趋近 0
    const maxTokens = cats
      .filter((c) => !NO_BAR.includes(c.name))
      .reduce((m, c) => Math.max(m, c.tokens || 0), 1);
    const anchor = usage.anchor;

    const cost = state.cost;
    const totals = cost ? cost.totals : null;
    const kinds = cost ? cost.by_kind : null;

    panelBody.innerHTML = `
      <div class="usage-hero">
        <div class="big">${fmt(total)}<small>/ ${fmtWindow(win)}</small></div>
        <div class="sub">${pct == null ? '未知窗口' : pct.toFixed(2) + '% 已用'} · 可用 ${fmt(usage.available)} · 预留 ${fmt(usage.buffer)}</div>
        <div class="bar${barClass}"><span style="width:${barWidth}%"></span></div>
      </div>
      <div class="panel-actions">
        <button class="pbtn" data-action="refresh">刷新</button>
        <button class="pbtn primary" data-action="exact" ${state.counting ? 'disabled' : ''}>
          ${state.counting ? '计数中…' : '精确计数'}
        </button>
      </div>

      ${workspaceSection()}

      <div class="panel-section">
        <h3>分类账本 <em>${usage.count_method === 'count_tokens' || usage.count_method === 'fallback' || usage.count_method === 'http' ? '精确计数' : (usage.is_total_estimated ? '含本地估算' : 'API 锚点')}</em></h3>
        ${cats.map((c) => catRow(c, maxTokens)).join('')}
      </div>

      <div class="panel-section">
        <h3>锚点</h3>
        ${anchor ? `<div class="kv"><span>位置</span><b>第 ${anchor.message_index} 条消息</b></div>
          <div class="kv"><span>输入 tokens</span><b>${fmt(anchor.input_tokens)}</b></div>
          <div class="kv"><span>缓存命中</span><b>${fmt(anchor.cache_read)}</b></div>
          <div class="kv"><span>来源</span><b>${anchor.source === 'callback' ? '回调实时采集' : '从消息反推'}</b></div>`
        : '<div class="kv"><span>暂无锚点</span><b>全量本地估算</b></div>'}
        <div class="kv"><span>计数方式</span><b>${countMethodLabel(usage)}</b></div>
        ${usage.count_method && usage.count_method !== 'local_estimate'
          ? '<div class="note" style="margin-top:8px">精确计数开启后，总量与 messages 以 CountTokens 结果为准，锚点仅作参考。</div>'
          : ''}
      </div>

      <div class="panel-section">
        <h3>计费 <em>只认 API Usage</em></h3>
        ${totals && totals.requests > 0 ? `
          <div class="kv"><span>请求次数</span><b>${fmt(totals.requests)}</b></div>
          <div class="kv"><span>输入（未命中）</span><b>${fmt(totals.input_uncached_tokens)}</b></div>
          <div class="kv"><span>缓存读取</span><b>${fmt(totals.cache_read_tokens)}</b></div>
          <div class="kv"><span>输出</span><b>${fmt(totals.output_tokens)}</b></div>
          <div class="kv"><span>会话</span><b>${fmt(kinds?.chat?.requests)} 对话 / ${fmt(kinds?.count_tokens?.requests)} 计数</b></div>
          <div class="kv total"><span>累计成本</span><b>${money(totals.cost)}</b></div>
        ` : '<div class="panel-empty">本会话暂无计费记录<br><span style="font-size:10.5px">Token 统计接入后开始累计</span></div>'}
      </div>

      <div class="note">
        上下文占用与计费是两套独立统计：估算值只用于判断窗口是否够用，
        永远不会进入成本账本；精确计数优先走免费的 CountTokens。
      </div>
    `;
  }

  function setPanel(open) {
    state.panelOpen = open;
    app.classList.toggle('panel-open', open);
    panel.classList.toggle('is-open', open);
    panel.setAttribute('aria-hidden', open ? 'false' : 'true');
    if (open) renderPanel();
  }

  /* ---------------------------------------------------------------- 工作区目录选择 */

  async function openBrowse() {
    browseModal.hidden = false;
    await loadBrowse(null);
  }

  function closeBrowse() {
    browseModal.hidden = true;
  }

  function renderBrowseRoots(data) {
    browseRootsEl.innerHTML = '';
    const items = [...(data.roots || []), ...(data.shortcuts || [])];
    const seen = new Set();
    items.forEach((item) => {
      if (!item || !item.path || seen.has(item.path)) return;
      seen.add(item.path);
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'browse-chip';
      chip.textContent = item.name;
      chip.title = item.path;
      chip.dataset.path = item.path;
      browseRootsEl.appendChild(chip);
    });
  }

  async function loadBrowse(path) {
    try {
      const data = path
        ? await api(`/fs/list?path=${encodeURIComponent(path)}`)
        : await api('/fs/list');
      state.browsePath = data.path || null;
      state.browseParent = data.parent || null;
      browsePathEl.textContent = data.path || '选择一个根目录或快捷入口';
      browsePathEl.title = data.path || '';
      renderBrowseRoots(data);
      browseList.innerHTML = '';
      (data.directories || []).forEach((item) => {
        const li = document.createElement('li');
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'browse-item';
        btn.dataset.path = item.path;
        btn.textContent = item.name;
        if (item.hidden) btn.classList.add('is-hidden-dir');
        li.appendChild(btn);
        browseList.appendChild(li);
      });
      if (!(data.directories || []).length) {
        const li = document.createElement('li');
        li.className = 'browse-empty';
        li.textContent = data.path ? '没有子目录' : '从上方选择根目录';
        browseList.appendChild(li);
      }
    } catch (err) {
      toast(`读取目录失败：${err.message}`);
    }
  }

  async function useBrowsePath() {
    if (!state.browsePath) {
      toast('请先选择一个目录');
      return;
    }
    try {
      const created = await api('/workspaces', {
        method: 'POST',
        body: JSON.stringify({ path: state.browsePath }),
      });
      closeBrowse();
      await loadWorkspaces();
      await selectWorkspace(created.id);
      toast(`工作区：${created.title}`);
    } catch (err) {
      toast(`创建工作区失败：${err.message}`);
    }
  }

  /* ---------------------------------------------------------------- 文件浏览 / 预览 */

  function fileParentPath(path) {
    const parts = String(path || '').split('/').filter(Boolean);
    parts.pop();
    return parts.join('/');
  }

  async function openFiles(path = '') {
    if (!state.sessionId) {
      toast('先创建一个会话');
      return;
    }
    fileModal.hidden = false;
    await loadFiles(path);
  }

  function closeFiles() {
    fileModal.hidden = true;
  }

  async function loadFiles(path) {
    const sessionId = encodeURIComponent(state.sessionId);
    try {
      const data = await api(
        `/workspace/${sessionId}/files?path=${encodeURIComponent(path || '')}`,
      );
      state.filePath = data.path || '';
      state.fileParent = fileParentPath(data.path || '');
      state.fileEntries = data.entries || [];
      fileRootLabel.textContent = data.workspace_root || '';
      fileList.innerHTML = '';
      state.fileEntries.forEach((entry) => {
        const li = document.createElement('li');
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'file-item' + (entry.type === 'directory' ? ' is-dir' : '');
        btn.dataset.filePath = entry.path;
        btn.dataset.fileType = entry.type;
        const name = document.createElement('span');
        name.textContent = entry.type === 'directory' ? `▸ ${entry.name}` : entry.name;
        const meta = document.createElement('span');
        meta.className = 'file-meta';
        meta.textContent = entry.type === 'directory' ? '' : `${fmt(entry.size)} B`;
        btn.append(name, meta);
        li.appendChild(btn);
        fileList.appendChild(li);
      });
      if (!state.fileEntries.length) {
        const li = document.createElement('li');
        li.className = 'browse-empty';
        li.textContent = '空目录';
        fileList.appendChild(li);
      }
      if (path) {
        filePreviewHead.textContent = data.path;
        filePreviewBody.textContent = '';
      }
    } catch (err) {
      toast(`读取文件列表失败：${err.message}`);
    }
  }

  async function previewFile(path) {
    const sessionId = encodeURIComponent(state.sessionId);
    try {
      const data = await api(
        `/workspace/${sessionId}/files/read?path=${encodeURIComponent(path)}`,
      );
      filePreviewHead.innerHTML = `<span>${escapeHtml(data.path)}</span>
        <a class="pbtn" href="/workspace/${sessionId}/files/download?path=${encodeURIComponent(path)}">下载</a>`;
      filePreviewBody.textContent = (data.lines || []).join('\n') || '（空文件）';
      if (data.truncated) filePreviewBody.textContent += '\n\n[预览已截断]';
    } catch (err) {
      toast(`读取文件失败：${err.message}`);
    }
  }

  async function searchFiles() {
    const query = fileSearch.value.trim();
    if (!query) return;
    const sessionId = encodeURIComponent(state.sessionId);
    try {
      const data = await api(
        `/workspace/${sessionId}/files/search?query=${encodeURIComponent(query)}`,
      );
      filePreviewHead.textContent = `搜索 “${query}”：${data.count} 条`;
      filePreviewBody.textContent = (data.results || [])
        .map((item) => `${item.path}:${item.line}\n  ${item.text}`)
        .join('\n\n') || '没有匹配';
    } catch (err) {
      toast(`搜索失败：${err.message}`);
    }
  }

  /* ---------------------------------------------------------------- 交互 */

  function resizeInput() {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 200) + 'px';
  }

  function updateSend() {
    sendBtn.disabled = state.sending || !input.value.trim();
  }

  async function ensureSession() {
    if (state.sessionId) return state.sessionId;
    const body = state.activeWorkspaceId
      ? { workspace_id: state.activeWorkspaceId }
      : {};
    const created = await api('/sessions', {
      method: 'POST',
      body: JSON.stringify(body),
    });
    state.sessionId = created.session_id;
    return state.sessionId;
  }

  function newChat() {
    if (state.sending) {
      toast('请先停止当前回复');
      return;
    }
    // 会话身份延迟到第一条消息再创建：只点"新会话"不产生空会话，也不占用工作区计数
    state.sessionId = null;
    state.messages = [];
    state.usage = null;
    state.cost = null;
    state.workspace = null;
    state.approvals = [];
    state.runSnapshot = null;
    stopProgressPolling();
    stopRunClock();
    renderRunStatus();
    renderApprovals();
    updateModeLabels();
    setPanel(false);
    renderMessages();
    setEmpty(true);
    renderStatus();
    renderSessions();
    input.value = '';
    resizeInput();
    updateSend();
    input.focus();
  }

  async function selectSession(sessionId) {
    if (state.sending) {
      toast('请先停止当前回复');
      renderSessions();
      return;
    }
    if (!sessionId || sessionId === state.sessionId) {
      renderSessions();
      return;
    }
    const summary = state.sessions.find((item) => item.session_id === sessionId);
    if (summary && summary.workspace_id && summary.workspace_id !== state.activeWorkspaceId) {
      state.activeWorkspaceId = summary.workspace_id;
      renderWorkspaceTree();
    }
    state.sessionId = sessionId;
    state.usage = null;
    state.cost = null;
    state.workspace = null;
    state.runSnapshot = null;
    stopProgressPolling();
    stopRunClock();
    renderRunStatus();
    renderSessions();
    renderStatus();
    messagesEl.innerHTML = '';
    try {
      await loadHistory(sessionId);
      await Promise.all([
        refreshUsage().catch(() => {}),
        refreshCost(),
        refreshWorkspace().catch(() => {}),
        pollProgress(),
      ]);
      if (state.runSnapshot && state.runSnapshot.running) startProgressPolling();
    } catch (err) {
      toast(`读取会话失败：${err.message}`);
    }
  }

  async function send() {
    const text = input.value.trim();
    if (!text || state.sending) return;
    let sessionId;
    try {
      sessionId = await ensureSession();
    } catch (err) {
      toast(`创建会话失败：${err.message}`);
      return;
    }

    state.sending = true;
    state.runSnapshot = null;
    updateSend();
    state.messages.push({ role: 'human', content: text });
    setEmpty(false);
    messagesEl.appendChild(messageNode(state.messages[state.messages.length - 1], new Map()));
    input.value = '';
    resizeInput();
    updateSend();
    showTyping();
    startProgressPolling();
    startApprovalPolling();

    try {
      const data = await api('/chat', {
        method: 'POST',
        body: JSON.stringify({ session_id: sessionId, message: text }),
      });
      hideTyping();
      await loadHistory(sessionId);
      await Promise.all([
        refreshUsage().catch(() => {}),
        refreshCost(),
        refreshWorkspace().catch(() => {}),
        loadSessions(),
        loadWorkspaces(),
      ]);
      if (!state.messages.length && data.reply) {
        state.messages.push({ role: 'ai', content: data.reply });
        renderMessages();
        setEmpty(false);
      }
    } catch (err) {
      hideTyping();
      state.messages.push({ role: 'error', content: `请求失败：${err.message}` });
      renderMessages();
      scrollToBottom();
    } finally {
      stopApprovalPolling();
      stopProgressPolling();
      state.sending = false;
      updateSend();
      await pollProgress();
      if (state.runSnapshot && state.runSnapshot.running) startProgressPolling();
      if (state.runSnapshot && state.runSnapshot.status === 'cancelled') {
        toast('已停止当前回复');
      }
      input.focus();
    }
  }

  /* ---------------------------------------------------------------- 绑定 */

  $('newSession').addEventListener('click', newChat);
  runStop.addEventListener('click', stopRun);
  runResume.addEventListener('click', resumeRun);
  runDismiss.addEventListener('click', () => {
    state.runSnapshot = null;
    renderRunStatus();
  });
  $('togglePanel').addEventListener('click', () => setPanel(!state.panelOpen));
  $('openPanel').addEventListener('click', () => setPanel(true));
  $('closePanel').addEventListener('click', () => setPanel(false));
  $('modelChip').addEventListener('click', () => setPanel(true));
  $('modeBtn').addEventListener('click', (event) => {
    event.stopPropagation();
    openModeMenu(event.currentTarget);
  });
  $('modeChip').addEventListener('click', (event) => {
    event.stopPropagation();
    openModeMenu(event.currentTarget);
  });
  workspaceBtn.addEventListener('click', (event) => {
    event.stopPropagation();
    openWorkspaceMenu(event.currentTarget);
  });
  document.addEventListener('click', (event) => {
    if (!event.target.closest('#modeMenu')) closeModeMenu();
    if (!event.target.closest('#workspaceMenu')) closeWorkspaceMenu();
  });
  $('approvals').addEventListener('click', (event) => {
    const btn = event.target.closest('[data-decision]');
    const card = event.target.closest('.approval');
    if (!btn || !card || btn.disabled) return;
    decideApproval(card.dataset.id, btn.dataset.decision);
  });
  ctxPill.addEventListener('click', () => setPanel(true));

  $('composer').addEventListener('submit', (event) => {
    event.preventDefault();
    send();
  });

  input.addEventListener('input', () => {
    resizeInput();
    updateSend();
  });

  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      send();
    }
  });

  convList.addEventListener('click', (event) => {
    const btn = event.target.closest('.conv');
    if (btn && btn.dataset.id) selectSession(btn.dataset.id);
  });

  expandBtn.addEventListener('click', () => {
    state.expanded = !state.expanded;
    renderSessions();
  });

  panelBody.addEventListener('click', async (event) => {
    const btn = event.target.closest('[data-action]');
    if (!btn) return;
    const session = state.sessionId ? encodeURIComponent(state.sessionId) : '';
    if (btn.dataset.action === 'add-dir') {
      const field = panelBody.querySelector('#wsPath');
      const value = field ? field.value.trim() : '';
      if (!value || !session) return;
      try {
        state.workspace = await api(`/workspace/${session}/directories`, {
          method: 'POST',
          body: JSON.stringify({ path: value }),
        });
        renderPanel();
        toast('已添加工作目录');
      } catch (err) {
        toast(`添加失败：${err.message}`);
      }
      return;
    }
    if (btn.dataset.action === 'rm-dir') {
      const value = btn.dataset.path || '';
      if (!session) return;
      try {
        state.workspace = await api(
          `/workspace/${session}/directories?path=${encodeURIComponent(value)}`,
          { method: 'DELETE' },
        );
        renderPanel();
        toast('已移除工作目录');
      } catch (err) {
        toast(`移除失败：${err.message}`);
      }
      return;
    }
    if (btn.dataset.action === 'refresh') {
      try {
        await Promise.all([refreshUsage(), refreshCost(), refreshWorkspace()]);
        toast('已刷新');
      } catch (err) {
        toast(`刷新失败：${err.message}`);
      }
      return;
    }
    if (btn.dataset.action === 'open-files') {
      openFiles('');
      return;
    }
    if (btn.dataset.action === 'open-browse') {
      openBrowse();
      return;
    }
    if (btn.dataset.action === 'exact') {
      if (state.counting) return;
      state.counting = true;
      renderPanel();
      try {
        await refreshUsage(true);
        await refreshCost();
        toast('精确计数完成');
      } catch (err) {
        toast(`精确计数失败：${err.message}`);
      } finally {
        state.counting = false;
        renderPanel();
      }
    }
  });

  panelBody.addEventListener('change', async (event) => {
    const box = event.target.closest('#wsRestricted');
    if (!box || !state.sessionId) return;
    try {
      state.workspace = await api(
        `/workspace/${encodeURIComponent(state.sessionId)}/permissions`,
        { method: 'POST', body: JSON.stringify({ restricted: box.checked }) },
      );
      renderPanel();
      toast(box.checked ? '已开启 restricted' : '已关闭 restricted');
    } catch (err) {
      toast(`设置失败：${err.message}`);
    }
  });

  panelBody.addEventListener('keydown', (event) => {
    const field = event.target.closest('#wsPath');
    if (!field || event.key !== 'Enter' || event.isComposing) return;
    event.preventDefault();
    const button = panelBody.querySelector('[data-action="add-dir"]');
    if (button) button.click();
  });

  workspaceTree.addEventListener('click', (event) => {
    const item = event.target.closest('[data-workspace-id]');
    if (item && item.dataset.workspaceId) selectWorkspace(item.dataset.workspaceId);
  });
  $('newWorkspace').addEventListener('click', openBrowse);
  $('closeBrowse').addEventListener('click', closeBrowse);
  browseRootsEl.addEventListener('click', (event) => {
    const chip = event.target.closest('[data-path]');
    if (chip && chip.dataset.path) loadBrowse(chip.dataset.path);
  });
  browseList.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-path]');
    if (btn && btn.dataset.path) loadBrowse(btn.dataset.path);
  });
  $('browseUp').addEventListener('click', () => {
    if (state.browseParent) loadBrowse(state.browseParent);
  });
  $('browseUse').addEventListener('click', useBrowsePath);
  browseManual.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      const value = browseManual.value.trim();
      if (value) loadBrowse(value);
    }
  });

  $('closeFiles').addEventListener('click', closeFiles);
  $('fileUp').addEventListener('click', () => {
    if (state.filePath) loadFiles(state.fileParent);
  });
  $('fileSearchBtn').addEventListener('click', searchFiles);
  fileSearch.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      searchFiles();
    }
  });
  fileList.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-file-path]');
    if (!btn) return;
    if (btn.dataset.fileType === 'directory') loadFiles(btn.dataset.filePath);
    else previewFile(btn.dataset.filePath);
  });

  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    if (!browseModal.hidden) closeBrowse();
    else if (!fileModal.hidden) closeFiles();
    else if ($('workspaceMenu')) closeWorkspaceMenu();
    else if (state.panelOpen) setPanel(false);
  });

  /* ---------------------------------------------------------------- 启动 */

  async function boot() {
    const params = new URLSearchParams(window.location.search);
    const initial = params.get('session');
    await Promise.all([loadWorkspaces(), loadCapabilities()]);
    await loadSessions();
    if (initial) {
      state.sessionId = null;
      await selectSession(initial);
    } else {
      await newChat();
    }
    if (params.get('panel') === '1') setPanel(true);
  }

  boot();
})();
