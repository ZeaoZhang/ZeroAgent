window.process = window.process || { platform: navigator.platform.toLowerCase().includes('mac') ? 'darwin' : 'win32' };
// ZeroAgent Desktop — Renderer Logic
// Handles UI state, sessions, streaming, slash commands.

'use strict';

// ─── State ────────────────────────────────────────────────────────────────
const state = {
  sessions: new Map(),      // localSessionId -> { id, bridgeSessionId, title, messages: [], cwd, config, diagnostics, groupId, modelOverride, tokenUsage }
  activeId: null,
  bridgeReady: false,
  defaultConfig: { theme: 'auto', llmNo: 0, workspaceDir: '' },
  modelProfiles: [],
  channelStatuses: [],
  channelConfig: { channelId: null, snapshot: null },
  wechatLogin: { sessionId: null, timer: null },
  channelActionIds: new Set(),
  slashCommands: [],
  restartingBridge: false,
  bridgeNoticeMessage: null,
  runtimeBySessionId: new Map(),
  sessionGroups: new Map(),  // groupId -> { name, sessionIds: [], collapsed: false }
  activeAgents: new Map(),   // sessionId -> [agent]
  leftDrawerCollapsed: localStorage.getItem('leftDrawerCollapsed') === 'true',
  rightDrawerCollapsed: true,
};
const sessionDeletionPromises = new Map();
const agentRefreshTokens = new Map();
const pendingAttachments = [];

// Helper: get config/diagnostics for the active session (or defaults)
function getActiveConfig() {
  const sess = state.sessions.get(state.activeId);
  return sess ? sess.config : state.defaultConfig;
}
function getActiveDiagnostics() {
  const sess = state.sessions.get(state.activeId);
  if (!sess) return [];
  if (!Array.isArray(sess.diagnostics)) sess.diagnostics = [];
  return sess.diagnostics;
}

// ─── DOM refs ─────────────────────────────────────────────────────────────
const $ = (id) => document.getElementById(id);
let messagesEl, inputEl, sendBtn, sessionListEl, sessionTitleEl, statusBadge, statusText;
let errorBanner, commandPaletteEl, leftDrawer, rightDrawer, agentList;
let modelStatus, currentModelEl, tokenUsageEl, modelPickerModal, modelList;
let channelSettingsModal, channelListEl, channelSettingsBtn;
let memorySettingsModal, memorySettingsBtn, memoryProfileInput, memorySettingsError;
let memorySettingsSaveBtn;
let memoryPreferencesListEl, memoryPreferenceScopeEl, memoryPreferenceProjectEl;
let memoryPreferenceTaskEl, memoryPreferenceKeyEl, memoryPreferenceValueEl;
let memoryPreferenceAddBtn;
let memoryPreferences = [];
// Guards against writing a stale (or failed) load back over the real profile.
let memoryProfileLoadId = 0;
let memoryProfileRevision = '';
let channelConfigModal, channelConfigTitle, channelConfigForm, channelConfigError;
let wechatQrPanel, wechatQrImage, wechatQrStatus;
let diagnosticsLogEl, diagnosticsPanel;


// ─── Diagnostics ─────────────────────────────────────────────────────────
const MAX_DIAGNOSTICS = 200;

function diagnosticText(payload) {
  if (payload == null) return '';
  if (typeof payload === 'string') return payload;
  if (payload instanceof Error) return payload.stack || payload.message;
  try {
    return JSON.stringify(payload);
  } catch (_) {
    return String(payload);
  }
}

function rawErrorText(error) {
  if (error == null) return '';
  if (typeof error === 'string') return error;
  const candidates = [
    error.message,
    error.data?.error,
    error.data?.message,
    error.error,
  ];
  for (const candidate of candidates) {
    if (candidate == null || candidate === '') continue;
    if (typeof candidate === 'string') return candidate;
    try { return JSON.stringify(candidate); } catch (_) { return String(candidate); }
  }
  return String(error);
}

function cleanErrorMessage(text) {
  const cleaned = String(text || '')
    .replace(/\*{0,2}LLM Running \(Turn \d+\) \.\.\.\*{0,2}/gi, '')
    .trim();
  return cleaned || '请求失败，详情请查看诊断信息。';
}

function formatRequestError(error, operation = '请求') {
  const raw = rawErrorText(error);
  const status = Number(error?.status || error?.data?.status || 0);
  const serverError = String(error?.data?.error || '').trim();
  if (/timeout|timed out|超时|gateway timeout/i.test(raw) || status === 408 || status === 504) {
    return `${operation}超时，请稍后重试。`;
  }
  if (
    /failed to fetch|network|connection refused|connection reset|econnreset|enotfound|socket|websocket/i.test(raw)
  ) {
    return `${operation}失败：无法连接 ZeroAgent 服务，请检查 bridge 是否运行或网络连接。`;
  }
  if (status >= 500) {
    // Only claim a model outage when the server did not explain itself.
    if (serverError) return `${operation}失败：${serverError}`;
    return `${operation}失败：服务端错误（HTTP ${status}），详情见诊断信息。`;
  }
  if (status === 401 || status === 403) {
    return `${operation}失败：认证未通过，请检查 API 配置。`;
  }
  return `${operation}失败，请稍后重试。`;
}

function addDiagnostic(level, message, payload) {
  const ts = new Date().toISOString();
  const detail = diagnosticText(payload);
  const diags = getActiveDiagnostics();
  diags.push({ ts, level, message, detail });
  if (diags.length > MAX_DIAGNOSTICS) diags.shift();
  renderDiagnostics();
}

function formatDiagnostics() {
  const diags = getActiveDiagnostics();
  if (diags.length === 0) return 'No diagnostics yet.';
  return diags.map((entry) => {
    const suffix = entry.detail ? `\n  ${entry.detail}` : '';
    return `[${entry.ts}] ${entry.level.toUpperCase()} ${entry.message}${suffix}`;
  }).join('\n');
}

function renderDiagnostics() {
  if (diagnosticsLogEl) {
    diagnosticsLogEl.textContent = formatDiagnostics();
  }
}

function openDiagnostics() {
  renderDiagnostics();
  diagnosticsPanel.classList.remove('hidden');
}

function closeDiagnostics() {
  diagnosticsPanel.classList.add('hidden');
}

async function copyDiagnostics() {
  const text = formatDiagnostics();
  try {
    await navigator.clipboard.writeText(text);
    addDiagnostic('info', 'Diagnostics copied to clipboard');
  } catch (err) {
    addDiagnostic('error', 'Failed to copy diagnostics', err);
    showError('Failed to copy diagnostics: ' + (err.message || err), null, null, { skipDiagnostic: true });
  }
}

function clearDiagnostics() {
  const sess = state.sessions.get(state.activeId);
  if (sess) sess.diagnostics = [];
  renderDiagnostics();
}

// ─── Markdown ─────────────────────────────────────────────────────────────
if (typeof marked !== 'undefined') {
  marked.setOptions({
    gfm: true,
    breaks: true,
    mangle: false,
    headerIds: false
  });
}

const ALLOWED_URI_RE = /^(https?:|mailto:|tel:|#|\/)/i;
const LOCAL_IMAGE_ROOTS = new Set(['users', 'home', 'tmp', 'private', 'var', 'volumes', 'mnt', 'media', 'root', 'workspace']);

function localImagePathFromSource(source) {
  let value = String(source || '').trim();
  if (!value || !/\.(?:png|jpe?g|gif|webp|bmp|avif)$/i.test(value)) return '';

  if (/^file:/i.test(value)) {
    try {
      const fileUrl = new URL(value);
      if (fileUrl.hostname && fileUrl.hostname !== 'localhost') return '';
      value = decodeURIComponent(fileUrl.pathname);
      if (window.zeroAgent?.platform === 'win32' && /^\/[a-z]:\//i.test(value)) {
        value = value.slice(1);
      }
    } catch (_) {
      return '';
    }
  } else if (/^[a-z]:[\\/]/i.test(value)) {
    value = value.replaceAll('\\', '/');
  } else {
    if (/^(?:https?:|data:|blob:|\/\/)/i.test(value) || /^[a-z][a-z\d+.-]*:/i.test(value)) return '';
    try { value = decodeURIComponent(value); } catch (_) { /* Keep literal percent characters. */ }
  }

  if (value.startsWith('/')) {
    const firstPathPart = value.split('/')[1].toLowerCase();
    if (!/^[a-z]:$/i.test(firstPathPart) && !LOCAL_IMAGE_ROOTS.has(firstPathPart)) return '';
  }
  return value.replace(/^\.\//, '');
}

function createLocalImagePreview(filePath) {
  const sessionImageUrl = window.zeroAgent?.sessionImageUrl;
  const session = state.sessions.get(state.activeId);
  const bridgeSessionId = session?.bridgeSessionId || session?.id || state.activeId;
  const imageUrl = sessionImageUrl?.(bridgeSessionId, filePath);
  if (!imageUrl) return null;
  const image = document.createElement('img');
  image.className = 'assistant-local-image-preview';
  image.alt = filePath.split(/[\\/]/).pop() || 'Image preview';
  image.loading = 'lazy';
  image.src = imageUrl;
  image.addEventListener('error', () => image.remove(), { once: true });
  return image;
}

function normalizeOutputFileRef(filePath, cwd = '') {
  const value = String(filePath || '').trim().replaceAll('\\', '/');
  if (!value) return '';
  const root = String(cwd || '').trim().replaceAll('\\', '/').replace(/\/$/, '');
  const isWindowsAbsolute = /^[a-z]:\//i.test(value);
  const isAbsolute = value.startsWith('/') || isWindowsAbsolute;
  const combined = isAbsolute || !root ? value : `${root}/${value}`;
  const prefix = combined.startsWith('/')
    ? '/'
    : (combined.match(/^[a-z]:/i)?.[0] || '');
  const parts = combined.slice(prefix.length).split('/');
  const normalized = [];
  for (const part of parts) {
    if (!part || part === '.') continue;
    if (part === '..') {
      if (normalized.length) normalized.pop();
      else if (!prefix) normalized.push(part);
      continue;
    }
    normalized.push(part);
  }
  return `${prefix}${prefix && prefix !== '/' ? '/' : ''}${normalized.join('/')}` || (prefix || value);
}

function isRelativeOutputFileRef(filePath) {
  const value = String(filePath || '').trim().replaceAll('\\', '/');
  return Boolean(value)
    && !value.startsWith('/')
    && !/^[a-z]:/i.test(value)
    && !/^[a-z][a-z\d+.-]*:/i.test(value)
    && !value.split('/').includes('..');
}

function extractOutputFileRefs(text, cwd = '') {
  const source = String(text || '');
  // LLM Running transcripts contain internal tool traces and repeated path mentions.
  // Only the latest plain assistant segment is the user-facing answer.
  const segments = splitStructuredSegments(source);
  const finalAnswer = [...segments].reverse().find((segment) => segment.kind === 'agent_message_chunk');
  const referenceSource = finalAnswer ? finalAnswer.text : source;
  const refs = [...referenceSource.matchAll(/\[FILE:([^\]\r\n]+)\]/g)]
    .map((match) => match[1].trim())
    .filter(isRelativeOutputFileRef);
  return [...new Set(refs.map((ref) => normalizeOutputFileRef(ref, cwd)).filter(Boolean))];
}

function stripLocalOutputImageEmbeds(text) {
  return String(text || '')
    .replace(/!\[([^\]]*)\]\(<?([^\s)>]+)>?(?:\s+[^)]*)?\)/g, (markup, _alt, source) => {
      const value = String(source || '').trim();
      if (!/\.(?:png|jpe?g|gif|webp|bmp|avif)$/i.test(value)
          || /^(?:https?:|data:|blob:|\/\/)/i.test(value)) {
        return markup;
      }
      return '';
    })
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n');
}

function appendOutputFileLinks(container, filePaths) {
  const fileUrl = window.zeroAgent?.sessionFileUrl;
  const session = state.sessions.get(state.activeId);
  const bridgeSessionId = session?.bridgeSessionId || session?.id || state.activeId;
  if (typeof fileUrl !== 'function' || !bridgeSessionId || !filePaths.length) return false;

  const list = document.createElement('div');
  list.className = 'assistant-output-files';
  for (const filePath of [...new Set(filePaths)]) {
    const url = fileUrl(bridgeSessionId, filePath);
    if (!url) continue;
    const item = document.createElement('div');
    item.className = 'assistant-output-file';
    if (/\.(?:png|jpe?g|gif|webp|bmp|avif)$/i.test(filePath)) {
      const preview = createLocalImagePreview(filePath);
      if (preview) item.appendChild(preview);
    }
    const link = document.createElement('a');
    link.href = url;
    link.download = filePath.split(/[\\/]/).pop() || 'Generated file';
    link.textContent = `📎 ${link.download}`;
    link.className = 'assistant-output-file-link';
    link.rel = 'noopener noreferrer';
    item.appendChild(link);
    list.appendChild(item);
  }
  if (!list.children.length) return false;
  container.appendChild(list);
  return true;
}

function protectMarkdownMath(text) {
  const source = String(text || '');
  const formulas = [];
  let prefix = 'ZAMATHPLACEHOLDER';
  while (source.includes(prefix)) prefix += 'X';
  let protectedText = '';
  let index = 0;
  let fence = null;
  let inlineTicks = 0;

  while (index < source.length) {
    if (index === 0 || source[index - 1] === '\n') {
      const lineEnd = source.indexOf('\n', index);
      const line = source.slice(index, lineEnd < 0 ? source.length : lineEnd);
      const marker = line.match(/^[ \t]{0,3}(`{3,}|~{3,})/);
      if (marker && (!fence || (marker[1][0] === fence[0] && marker[1].length >= fence.length))) {
        fence = fence ? null : marker[1];
        protectedText += line;
        if (lineEnd >= 0) protectedText += '\n';
        index = lineEnd < 0 ? source.length : lineEnd + 1;
        continue;
      }
    }
    if (fence) {
      protectedText += source[index++];
      continue;
    }
    if (source[index] === '`') {
      const ticks = source.slice(index).match(/^`+/)[0];
      if (!inlineTicks) inlineTicks = ticks.length;
      else if (inlineTicks === ticks.length) inlineTicks = 0;
      protectedText += ticks;
      index += ticks.length;
      continue;
    }
    if (inlineTicks) {
      protectedText += source[index++];
      continue;
    }
    if (source[index] === '\\' && (source[index + 1] === '\\' || source[index + 1] === '$')) {
      protectedText += source.slice(index, index + 2);
      index += 2;
      continue;
    }

    const opener = source.startsWith('\\[', index) ? ['\\[', '\\]', true]
      : source.startsWith('\\(', index) ? ['\\(', '\\)', false]
      : source.startsWith('$$', index) ? ['$$', '$$', true]
      : source[index] === '$' && !/\s/.test(source[index + 1] || '') ? ['$', '$', false]
      : null;
    if (opener) {
      const [left, right, display] = opener;
      let close = source.indexOf(right, index + left.length);
      if (!display && close >= 0 && source.slice(index + left.length, close).includes('\n')) close = -1;
      if (close > index + left.length) {
        const expression = source.slice(index + left.length, close);
        if (!/\s$/.test(expression) || left !== '$') {
          const token = `${prefix}${formulas.length}END`;
          formulas.push({ token, expression, display, source: source.slice(index, close + right.length) });
          protectedText += token;
          index = close + right.length;
          continue;
        }
      }
    }
    protectedText += source[index++];
  }
  return { text: protectedText, formulas };
}

function renderMarkdown(text) {
  if (typeof marked === 'undefined') {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
  }
  try {
    const math = typeof katex === 'undefined' ? { text, formulas: [] } : protectMarkdownMath(text);
    let html = marked.parse(math.text);
    for (const formula of math.formulas) {
      let rendered;
      try {
        rendered = katex.renderToString(formula.expression, {
          displayMode: formula.display,
          throwOnError: false,
          trust: false,
        });
      } catch (_) {
        rendered = escapeHtml(formula.source);
      }
      html = html.replace(formula.token, rendered);
    }
    return sanitizeMarkdown(html);
  } catch (e) {
    return escapeHtml(text);
  }
}

function sanitizeMarkdown(html) {
  const template = document.createElement('template');
  template.innerHTML = String(html);
  const blockedTags = new Set(['SCRIPT', 'STYLE', 'IFRAME', 'OBJECT', 'EMBED', 'LINK', 'META', 'BASE', 'FORM', 'INPUT', 'BUTTON']);
  const walker = document.createTreeWalker(template.content, NodeFilter.SHOW_ELEMENT);
  const removals = [];
  while (walker.nextNode()) {
    const el = walker.currentNode;
    if (blockedTags.has(el.tagName)) {
      removals.push(el);
      continue;
    }
    if (el.tagName === 'IMG') {
      const localPath = localImagePathFromSource(el.getAttribute('src'));
      if (localPath) {
        removals.push(el);
        continue;
      }
    }
    for (const attr of Array.from(el.attributes)) {
      const name = attr.name.toLowerCase();
      const value = attr.value.trim();
      if (name.startsWith('on') || name === 'srcdoc') {
        el.removeAttribute(attr.name);
        continue;
      }
      if ((name === 'href' || name === 'src' || name === 'xlink:href') && value && !ALLOWED_URI_RE.test(value)) {
        el.removeAttribute(attr.name);
      }
    }
    if (el.tagName === 'A') {
      el.setAttribute('rel', 'noopener noreferrer');
      el.setAttribute('target', '_blank');
    }
  }
  for (const el of removals) el.remove();
  wrapMarkdownTables(template.content);
  return template.innerHTML;
}

// A wide GFM table must scroll inside its own box, never widen the message
// list (which would give the whole transcript a horizontal scrollbar).
function wrapMarkdownTables(root) {
  for (const table of Array.from(root.querySelectorAll('table'))) {
    const parent = table.parentElement;
    if (parent && parent.classList.contains('md-table-wrap')) continue;
    const wrap = document.createElement('div');
    wrap.className = 'md-table-wrap';
    parent ? parent.insertBefore(wrap, table) : root.appendChild(wrap);
    wrap.appendChild(table);
  }
}


function detectStructuredKind(line) {
  const trimmed = String(line || '').trim();
  const genericTool = trimmed.match(/^TURN\s+\d+\s*:\s*TOOL:\s*`?([^`\s]+)`?\s*(?:ARGS?:)?\s*$/i);
  if (genericTool) return { kind: 'TOOL_CALL', rest: trimmed };
  const m = trimmed.match(/^(TOOL_RECALL|TOOL_REQUEST|TOOL_RESPONSE|COWORK|TUNR|TURN|ACTION|OBSERVATION|THOUGHT|TOOL)[\s:_-]*(.*)$/i);
  if (m) return { kind: m[1].toUpperCase(), rest: (m[2] || '').trim() };

  // ZeroAgent's bridge currently streams tool calls/results as plain
  // assistant text, not as ACP `tool_call` notifications. Recognize the real
  // XML-ish markers so streamed code_run/file_read/etc. blocks are folded.
  if (/^<function_calls\b[^>]*>/i.test(trimmed) || /^<invoke\b[^>]*\bname=["'][^"']+["'][^>]*>/i.test(trimmed)) {
    return { kind: 'TOOL_CALL', rest: trimmed };
  }
  if (/^<function_results\b[^>]*>/i.test(trimmed) || /^<result\b[^>]*>/i.test(trimmed)) {
    return { kind: 'TOOL_RESULT', rest: trimmed };
  }
  return null;
}

function isStructuredClosingLine(line, kind, textSoFar) {
  const trimmed = String(line || '').trim();
  const block = String(textSoFar || '');
  if (kind === 'TOOL_CALL') {
    if (/^<\/function_calls>$/i.test(trimmed)) return true;
    // Single-invoke streams may omit the <function_calls> wrapper.
    return /^<\/invoke>$/i.test(trimmed) && !/^\s*<function_calls\b/im.test(block);
  }
  if (kind === 'TOOL_RESULT') {
    if (/^<\/function_results>$/i.test(trimmed)) return true;
    // Single-result streams may omit the <function_results> wrapper.
    return /^<\/result>$/i.test(trimmed) && !/^\s*<function_results\b/im.test(block);
  }
  return false;
}

function compactTurnSummary(text, fallback = '', maxLen = 96) {
  const value = String(text || fallback || '').replace(/\s+/g, ' ').trim();
  if (!value) return fallback || '';
  return value.length > maxLen ? value.slice(0, maxLen) + '...' : value;
}

function decodeXmlEntities(text) {
  const template = document.createElement('textarea');
  template.innerHTML = String(text || '');
  return template.value;
}

function extractTagAttribute(text, tag, attr) {
  const tagName = String(tag || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const attrName = String(attr || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const re = new RegExp('<' + tagName + '\\b[^>]*\\b' + attrName + '=["\\\']([^"\\\']+)["\\\'][^>]*>', 'i');
  const match = String(text || '').match(re);
  return match ? decodeXmlEntities(match[1]).trim() : '';
}

function firstUsefulArgValue(args) {
  if (!args || typeof args !== 'object' || Array.isArray(args)) return '';
  const keys = [
    'path', 'file_path', 'filepath', 'filename', 'target_file', 'target',
    'cwd', 'cmd', 'command', 'query', 'url', 'pattern', 'note', 'goal',
    'prompt', 'message', 'task', 'seed',
  ];
  for (const key of keys) {
    const value = args[key];
    if (typeof value === 'string' && value.trim()) return `${key}: ${value.trim()}`;
  }
  const first = Object.entries(args).find(([, value]) => typeof value === 'string' && value.trim());
  return first ? `${first[0]}: ${first[1].trim()}` : '';
}

function parseToolArgs(text) {
  const decoded = decodeXmlEntities(String(text || '').trim());
  if (!decoded) return { raw: '' };
  try {
    return { raw: decoded, value: JSON.parse(decoded) };
  } catch (_) {
    const jsonMatch = decoded.match(/\{[\s\S]*\}|\[[\s\S]*\]/);
    if (jsonMatch) {
      try {
        return { raw: decoded, value: JSON.parse(jsonMatch[0]) };
      } catch (_) {}
    }
  }
  return { raw: decoded };
}

function summarizeToolCall(text) {
  const raw = String(text || '');
  const generic = raw.match(/^TURN\s+\d+\s*:\s*TOOL:\s*`?([^`\s]+)`?\s*ARGS?:\s*$/im);
  const toolName = (generic ? generic[1] : '') || extractTagAttribute(raw, 'invoke', 'name') || 'tool';
  const paramText = generic ? '' : (extractTagBody(raw, 'parameter') || extractTagBody(raw, 'arguments') || extractTagBody(raw, 'args'));
  const parsed = parseToolArgs(paramText);
  const args = parsed.value && typeof parsed.value === 'object' ? parsed.value : null;
  const argHint = args ? firstUsefulArgValue(args) : compactTurnSummary(parsed.raw, '', 56);
  const normalized = toolName.toLowerCase().replace(/[-\s]+/g, '_');

  let action = `调用工具 ${toolName}`;
  if (/(^|_)file_(read|view)$|^(read|view)(_file)?$/.test(normalized)) action = '读取文件';
  else if (/(^|_)file_(write|patch|edit)$|^(write|edit|patch)(_file)?$/.test(normalized)) action = '修改文件';
  else if (/(^|_)(code_run|run_command|shell|bash|exec|terminal)$/.test(normalized)) action = '运行命令';
  else if (normalized.includes('web_scan')) action = '扫描浏览器页面';
  else if (normalized.includes('web_execute_js')) action = '执行浏览器 JS';
  else if (normalized.includes('ask_user')) action = '询问用户';
  else if (normalized.includes('update_working_checkpoint')) action = '更新工作记忆';
  else if (normalized.includes('start_long_term_update')) action = '提炼长期记忆';
  else if (normalized.includes('search')) action = '搜索信息';
  else if (normalized.includes('browser')) action = '操作浏览器';

  return compactTurnSummary(argHint ? `${action}: ${argHint}` : action);
}

function summarizeToolResult(text) {
  const raw = decodeXmlEntities(String(text || ''));
  const status = extractTagAttribute(raw, 'result', 'status') || extractTagAttribute(raw, 'result', 'state');
  if (/error|fail/i.test(status)) return '工具返回失败';
  if (/success|ok|done/i.test(status)) return '工具返回成功';
  const body = extractTagBody(raw, 'result') || raw.replace(/<\/?function_results[^>]*>/gi, '').trim();
  const firstLine = body.split(/\r?\n/).map(line => line.trim()).find(Boolean);
  return compactTurnSummary(firstLine ? `工具返回: ${firstLine}` : '工具返回结果');
}

function summarizeStructuredLine(kind, text) {
  const raw = String(text || '');
  const firstLine = raw.split(/\r?\n/).map(line => line.trim()).find(Boolean) || '';
  const match = firstLine.match(/^(TOOL_RECALL|TOOL_REQUEST|TOOL_RESPONSE|COWORK|TUNR|TURN|ACTION|OBSERVATION|THOUGHT|TOOL)[\s:_-]*(.*)$/i);
  if (match && match[2]) return compactTurnSummary(match[2], kind);
  return compactTurnSummary(firstLine.replace(/^#+\s*/, ''), kind);
}

function summarizeLLMRunningTurn(text) {
  const raw = String(text || '');
  const withoutMarker = raw.replace(/\**LLM Running \(Turn\s+\d+\) \.\.\.\**/i, '').trim();
  const toolCall = withoutMarker.match(/<function_calls\b[\s\S]*?<\/function_calls>|<invoke\b[^>]*\bname=["'][^"']+["'][\s\S]*?<\/invoke>/i);
  if (toolCall) return summarizeToolCall(toolCall[0]);
  const toolResult = withoutMarker.match(/<function_results\b[\s\S]*?<\/function_results>|<result\b[\s\S]*?<\/result>/i);
  if (toolResult) return summarizeToolResult(toolResult[0]);
  const structured = withoutMarker
    .split(/\r?\n/)
    .map(line => line.trim())
    .find(line => line && !/^\**LLM Running \(Turn\s+\d+\) \.\.\.\**$/i.test(line));
  return compactTurnSummary(structured, '本轮暂无可提取纪要');
}

function summarizeStructuredBlock(kind, text) {
  const raw = String(text || '');
  // Prefer model-authored summaries, then derive a terse action summary.
  const summaryMatch = raw.match(/<summary>\s*([\s\S]*?)\s*<\/summary>/i);
  if (summaryMatch) {
    const line = summaryMatch[1].trim().split('\n')[0] || kind;
    return compactTurnSummary(line, kind);
  }
  if (kind === 'TOOL_CALL') return summarizeToolCall(raw);
  if (kind === 'TOOL_RESULT') return summarizeToolResult(raw);
  if (kind === 'LLM_RUNNING') {
    return summarizeLLMRunningTurn(raw);
  }
  return summarizeStructuredLine(kind, raw) || kind;
}

const LLM_RUNNING_MARKER_RE = /(\**LLM Running \(Turn \d+\) \.\.\.\**)/g;

function splitLLMRunningSegments(raw) {
  const placeholders = [];
  const protect = value => {
    placeholders.push(value);
    return `\u0000PH${placeholders.length - 1}\u0000`;
  };
  let safe = String(raw || '').replace(/`{4,}[\s\S]*?`{4,}/g, protect);
  safe = safe.replace(/`{4,}[^`][\s\S]*$/g, protect);
  const restore = value => String(value || '').replace(/\u0000PH(\d+)\u0000/g, (_, i) => placeholders[Number(i)] || '');
  const parts = safe.split(LLM_RUNNING_MARKER_RE).map(restore);
  if (parts.length < 4) return null;
  const segments = [];
  if (parts[0] && parts[0].trim()) segments.push({ kind: 'agent_message_chunk', text: parts[0].trimEnd() });
  const turns = [];
  for (let i = 1; i < parts.length; i += 2) {
    turns.push({ marker: parts[i] || '', content: parts[i + 1] || '' });
  }
  turns.forEach((turn, idx) => {
    const text = `${turn.marker}${turn.content}`.trimEnd();
    if (!text) return;
    // Historical/intermediate LLM Running turns are folded;
    // the latest turn remains plain so final answers are not hidden by default.
    segments.push({ kind: idx < turns.length - 1 ? 'LLM_RUNNING' : 'agent_message_chunk', text });
  });
  return segments.length ? segments : null;
}

function splitStructuredSegments(text) {
  const raw = String(text || '');
  const llmSegments = splitLLMRunningSegments(raw);
  if (llmSegments) return llmSegments;
  const lines = raw.split(/\r?\n/);
  const segments = [];
  let buf = [];
  let kind = 'agent_message_chunk';
  let inFence = false;
  const flush = () => {
    if (!buf.length) return;
    segments.push({ kind, text: buf.join('\n').trimEnd() });
    buf = [];
  };
  for (const line of lines) {
    const fence = /^\s*```/.test(line);
    const hit = !inFence ? detectStructuredKind(line) : null;
    if (hit && hit.kind !== kind) {
      flush();
      kind = hit.kind;
      buf.push(line);
    } else {
      buf.push(line);
    }
    if (!inFence && kind !== 'agent_message_chunk' && isStructuredClosingLine(line, kind, buf.join('\n'))) {
      flush();
      kind = 'agent_message_chunk';
    }
    if (fence) inFence = !inFence;
  }
  flush();
  return segments.length ? segments : [{ kind: 'agent_message_chunk', text: raw }];
}

function hasUnfencedStructuredMarker(text) {
  let inFence = false;
  for (const line of String(text || '').split(/\r?\n/)) {
    const fence = /^\s*```/.test(line);
    if (!inFence && detectStructuredKind(line)) return true;
    if (fence) inFence = !inFence;
  }
  return false;
}

function shouldFoldSegment(kind, text) {
  return kind !== 'agent_message_chunk';
}

function getNowMs() {
  if (typeof performance !== 'undefined' && typeof performance.now === 'function') return Math.round(performance.now());
  return Date.now();
}

function formatDuration(ms) {
  const value = Number(ms);
  if (!Number.isFinite(value) || value < 0) return '';
  if (value < 1000) return `${Math.max(1, Math.round(value))}ms`;
  if (value < 60000) return `${(value / 1000).toFixed(value < 10000 ? 1 : 0)}s`;
  const minutes = Math.floor(value / 60000);
  const seconds = Math.round((value % 60000) / 1000);
  return `${minutes}m ${seconds}s`;
}

function formatTaskElapsed(ms, ended) {
  const totalSeconds = Math.max(0, Math.floor(Number(ms) / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const parts = [];
  if (hours) parts.push(`${hours}h`);
  if (hours || minutes) parts.push(`${minutes}min`);
  parts.push(`${seconds}s`);
  const elapsed = parts.join(' ');
  if (ended) return `Done ✓ ${elapsed}`;
  const spinner = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏';
  const frame = spinner[Math.floor(Date.now() / 1000) % spinner.length];
  return `${frame} ${elapsed}`;
}

function getSessionRuntime(sess) {
  if (!sess) return null;
  const sessionId = sess.id;
  let runtime = state.runtimeBySessionId.get(sessionId);
  if (!runtime) {
    runtime = {
      busy: false,
      currentTurnEl: null,
      lastMessageType: null,
      taskStartedAt: 0,
      taskTimerId: null,
      pendingAssistantMessages: [],
      pendingFormalAssistantMessages: [],
      seenBridgeMessageIds: new Set(),
      queuedPromptIds: new Set(),
      cancelledQueueIds: new Set(),
      activatedQueueIds: new Set(),
      turnSequence: 0,
      activeTurnToken: 0,
      activePromptUserId: 0,
    };
    state.runtimeBySessionId.set(sessionId, runtime);
  }
  return runtime;
}

function beginAssistantTurn(runtime) {
  runtime.turnSequence = Number(runtime.turnSequence || 0) + 1;
  runtime.activeTurnToken = runtime.turnSequence;
  runtime.activePromptUserId = 0;
  return runtime.activeTurnToken;

}

function busyStatusLabel(runtime, fallback = 'Thinking…') {
  const queued = runtime?.queuedPromptIds?.size || 0;
  return queued ? `${fallback} · ${queued} queued` : fallback;
}

function ensureActiveTurn(runtime) {
  if (!runtime.activeTurnToken) beginAssistantTurn(runtime);
  return runtime.activeTurnToken;
}

function pendingEntryMatches(entry, messageId, runtime) {
  const message = entry?.message;
  if (!message || message.role !== 'assistant' || Number(message.id || 0)) return false;
  const id = Number(messageId || 0);
  const entryToken = Number(entry.turnToken || 0);
  const activeToken = Number(runtime.activeTurnToken || 0);
  const entryUserId = Number(entry.userMessageId || 0);
  const nextUserId = Number(entry.nextUserMessageId || 0);
  const activeUserId = Number(runtime.activePromptUserId || 0);
  if (!id || (entryUserId && id <= entryUserId) || (nextUserId && id >= nextUserId)) return false;
  if (entryToken && activeToken && entryToken !== activeToken) {
    return !!entryUserId || !!nextUserId;
  }
  if (entryUserId && activeUserId && entryUserId !== activeUserId && id >= activeUserId) return false;
  return true;
}

function formalEntryMatchesDraft(entry, draft, draftToken, runtime, allowAdditional = false) {
  const candidate = entry?.message || entry;
  if (!candidate || candidate.role !== 'assistant') return false;
  if (Number(entry.turnToken || draftToken) !== Number(draftToken)) return false;
  const candidateId = Number(candidate.id || 0);
  const draftBridgeId = Number(draft.bridgeMessageId || 0);
  if (!candidateId) return false;
  const draftUserId = Number(draft.userMessageId || runtime.activePromptUserId || 0);
  const entryUserId = Number(entry.userMessageId || 0);
  const nextUserId = Number(entry.nextUserMessageId || 0);
  if (draftBridgeId && candidateId !== draftBridgeId) {
    if (!allowAdditional || !draft.primaryFormalId || candidateId < draftBridgeId) return false;
    const hasOlderPending = runtime.pendingAssistantMessages.some((pendingEntry) => (
      Number(pendingEntry.turnToken || 0) !== Number(draftToken)
    ));
    if (hasOlderPending || (draftUserId && entryUserId && entryUserId !== draftUserId)) return false;
    return !nextUserId || candidateId < nextUserId;
  }
  if (!draftUserId) {
    const hasOlderPending = runtime.pendingAssistantMessages.some((pendingEntry) => (
      Number(pendingEntry.turnToken || 0) !== Number(draftToken)
    ));
    return !hasOlderPending;
  }
  if (entryUserId && entryUserId !== draftUserId) return false;
  return candidateId > draftUserId && (!nextUserId || candidateId < nextUserId);
}

function reconcilePendingFormalMessages(sess) {
  const runtime = getSessionRuntime(sess);
  const remaining = [];
  let reconciled = false;
  for (const entry of runtime.pendingFormalAssistantMessages || []) {
    const candidate = entry.message || entry;
    const pendingIndex = runtime.pendingAssistantMessages.findIndex((pendingEntry) => (
      pendingEntryMatches(pendingEntry, candidate.id, runtime)
    ));
    if (pendingIndex === -1) {
      remaining.push(entry);
      continue;
    }
    const pending = runtime.pendingAssistantMessages.splice(pendingIndex, 1)[0].message;
    pending.id = Number(candidate.id || 0);
    if (candidate.content) pending.content = candidate.content;
    if (candidate.segments) pending.segments = candidate.segments;
    runtime.seenBridgeMessageIds.add(pending.id);
    runtime.lastPolledMessageId = Math.max(Number(runtime.lastPolledMessageId || 0), pending.id);
    reconciled = true;
  }
  runtime.pendingFormalAssistantMessages = remaining;
  if (reconciled && isActiveSession(sess)) renderMessages();
}

function getActiveSessionRuntime() {
  const sess = state.sessions.get(state.activeId);
  return sess ? getSessionRuntime(sess) : null;
}

function findSessionByBridgeId(bridgeSessionId) {
  if (!bridgeSessionId) return state.sessions.get(state.activeId) || null;
  for (const sess of state.sessions.values()) {
    if (sess.bridgeSessionId === bridgeSessionId || sess.id === bridgeSessionId) return sess;
  }
  return null;
}

function isActiveSession(sess) {
  return !!sess && sess.id === state.activeId;
}

function withSessionDom(sess, fn) {
  if (isActiveSession(sess)) return fn();
  return null;
}

function updateTaskRuntimeBadges(now = getNowMs()) {
  const badges = document.querySelectorAll('.task-elapsed[data-started-at]');
  badges.forEach((badge) => {
    const startedAt = Number(badge.dataset.startedAt || 0);
    if (startedAt) badge.textContent = formatTaskElapsed(now - startedAt);
  });
}

function clearTaskTimer(sess) {
  const runtime = sess ? getSessionRuntime(sess) : getActiveSessionRuntime();
  if (runtime?.taskTimerId) {
    clearInterval(runtime.taskTimerId);
    runtime.taskTimerId = null;
  }
}

function startTaskTimer(sess, startedAt = getNowMs()) {
  const runtime = getSessionRuntime(sess);
  clearTaskTimer(sess);
  runtime.taskStartedAt = Number(startedAt) || getNowMs();
  if (isActiveSession(sess)) updateTaskRuntimeBadges(runtime.taskStartedAt);
  runtime.taskTimerId = setInterval(() => {
    if (isActiveSession(sess)) updateTaskRuntimeBadges();
  }, 1000);
}

function stopTaskTimer(sess) {
  const runtime = getSessionRuntime(sess);
  if (isActiveSession(sess)) {
    // Freeze the live badge: converting it to "Done ✓ …" stops the ticking
    // that used to continue after a stop or a finished turn.
    document.querySelectorAll('.task-elapsed[data-started-at]').forEach((badge) => {
      const startedAt = Number(badge.dataset.startedAt || 0);
      if (!startedAt) return;
      badge.textContent = formatTaskElapsed(getNowMs() - startedAt, true);
      badge.removeAttribute('data-started-at');
      badge.setAttribute('data-ended', '1');
    });
  }
  clearTaskTimer(sess);
  if (runtime) runtime.taskStartedAt = 0;
}

function taskElapsedBadge(startedAt, endedAt) {
  const start = Number(startedAt || 0);
  if (!start) return '';
  const end = Number(endedAt || 0);
  const now = end || getNowMs();
  const ended = !!end;
  const liveAttr = ended ? 'data-ended="1"' : `data-started-at="${escapeHtml(String(start))}"`;
  return `<span class="task-elapsed" ${liveAttr}>${escapeHtml(formatTaskElapsed(now - start, ended))}</span>`;
}

function ensureAssistantTaskElapsed(wrap, startedAt, endedAt) {
  if (!wrap) return null;
  const html = taskElapsedBadge(startedAt, endedAt);
  let badge = wrap.querySelector(':scope > .task-elapsed');
  if (!html) {
    badge?.remove();
    return null;
  }
  if (!badge) {
    wrap.insertAdjacentHTML('afterbegin', html);
    badge = wrap.querySelector(':scope > .task-elapsed');
  } else {
    const holder = document.createElement('div');
    holder.innerHTML = html;
    badge.replaceWith(holder.firstElementChild);
    badge = wrap.querySelector(':scope > .task-elapsed');
  }
  return badge;
}

function turnLabelForSegment(seg, index) {
  const summary = summarizeStructuredBlock(seg.kind, seg.text);
  if (seg.kind === 'LLM_RUNNING') return summary || `Turn ${index + 1}`;
  if (seg.kind === 'TOOL_CALL') return 'Tool';
  if (seg.kind === 'TOOL_RESULT') return 'Result';
  return summary || seg.kind || `Turn ${index + 1}`;
}

function nextTurnIndexForWrap(wrap) {
  const current = Number(wrap?.dataset?.turnIndex || 0) || 0;
  const next = current + 1;
  if (wrap) wrap.dataset.turnIndex = String(next);
  return next;
}

function turnHeaderLabel(index, label) {
  return `Turn ${index} : ${label || 'response'}`;
}

// The runner numbers its own turns ("LLM Running (Turn 41) ...", "TURN 41:").
// Those numbers survive a checkpoint resume inside the model transcript, so when
// a segment carries one, it wins over the local fold counter.
function explicitTurnIndex(text) {
  const raw = String(text || '');
  const match = raw.match(/LLM Running \(Turn\s+(\d+)\)/i)
    || raw.match(/^\s*TURN\s+(\d+)\s*:/im);
  if (!match) return 0;
  const value = Number(match[1] || match[2] || 0);
  return value > 0 ? value : 0;
}

function groupIntoTurns(segments, options = {}) {
  let foldIndex = Number(options.startIndex || 0) || 0;
  return (segments || []).map((seg) => {
    if (!shouldFoldSegment(seg.kind, seg.text)) return { type: 'plain', segment: seg };
    const explicit = explicitTurnIndex(seg.text);
    foldIndex = Math.max(foldIndex + 1, explicit);
    const index = foldIndex;
    return {
      type: 'turn',
      index,
      label: turnLabelForSegment(seg, index - 1),
      segment: seg
    };
  });
}

// Turn numbers run per user round, not per assistant bubble. A hot restart
// splits one round across several bubbles (partial flushed, then continuation),
// so a bubble must start counting where the previous one stopped instead of
// restarting at Turn 1.
function assistantTurnStartIndex(sess, msg = null) {
  if (!sess || !Array.isArray(sess.messages)) return 0;
  let limit = sess.messages.length;
  if (msg) {
    const index = sess.messages.indexOf(msg);
    if (index >= 0) limit = index;
  }
  let start = 0;
  for (let i = limit - 1; i >= 0; i--) {
    const prev = sess.messages[i];
    if (!prev || prev.role === 'user') break;
    if (prev.role === 'assistant') start = Math.max(start, Number(prev._turnIndex || 0));
  }
  return start;
}

function extractTagBody(text, tag) {
  const escapedTag = String(tag || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const pattern = '<' + escapedTag + '\\b[^>]*>([\\s\\S]*?)<\\/' + escapedTag + '>';
  const m = String(text || '').match(new RegExp(pattern, 'i'));
  return m ? m[1].trim() : '';
}

function parseToolDetails(kind, text) {
  const raw = String(text || '');
  if (kind === 'TOOL_CALL') {
    const generic = raw.match(/^TURN\s+\d+\s*:\s*TOOL:\s*`?([^`\s]+)`?\s*ARGS?:\s*$/im);
    if (generic) return { title: `Tool: ${generic[1]}`, tool: generic[1], args: '' };
    const invoke = raw.match(/<invoke\b[^>]*\bname=["']([^"']+)["'][^>]*>/i);
    const tool = invoke ? invoke[1] : '';
    const params = extractTagBody(raw, 'parameter') || extractTagBody(raw, 'arguments') || extractTagBody(raw, 'args');
    const jsonish = params || (raw.match(/<invoke\b[^>]*>[\s\S]*?<\/invoke>/i)?.[0] || '').replace(/<\/?invoke[^>]*>/gi, '').trim();
    if (tool || jsonish) return { title: tool ? `Tool: ${tool}` : 'Tool call', tool, args: jsonish };
  }
  if (kind === 'TOOL_RESULT') {
    const result = extractTagBody(raw, 'result') || raw.replace(/<\/?function_results[^>]*>/gi, '').trim();
    if (result) return { title: 'Tool result', tool: 'result', args: result };
  }
  return null;
}

function renderToolDetailInto(container, seg) {
  const detail = parseToolDetails(seg.kind, seg.text);
  if (!detail) return;
  const detailTurn = document.createElement('div');
  detailTurn.className = 'turn tool-detail-turn';
  const header = document.createElement('button');
  header.type = 'button';
  header.className = 'turn-header tool-detail-header';
  header.innerHTML = `<span class="turn-caret">▼</span><span class="turn-tag">${escapeHtml(detail.title)}</span><span class="turn-summary">args</span>`;
  header.addEventListener('click', () => detailTurn.classList.toggle('collapsed'));
  const body = document.createElement('div');
  body.className = 'turn-body md tool-detail-body';
  const codeText = `Tool: ${detail.tool || detail.title.replace(/^Tool:\s*/, '') || 'tool'}\nargs:\n${detail.args || ''}`;
  body.innerHTML = `<pre class="tool-args-code"><code>${escapeHtml(codeText)}</code></pre>`;
  detailTurn.appendChild(header);
  detailTurn.appendChild(body);
  container.appendChild(detailTurn);
}

function renderTurnTreeInto(container, turn) {
  const seg = turn.segment;
  const node = document.createElement('div');
  node.className = 'turn collapsed structured-turn turn-group';
  node.dataset.kind = seg.kind;
  node.dataset.buf = seg.text;
  const header = document.createElement('button');
  header.type = 'button';
  header.className = 'turn-header';
  header.innerHTML = `<span class="turn-caret">▼</span><span class="turn-tag">${escapeHtml(turnHeaderLabel(turn.index, turn.label))}</span>`;
  header.addEventListener('click', () => node.classList.toggle('collapsed'));
  const body = document.createElement('div');
  body.className = 'turn-body md';
  const hasToolDetail = Boolean(parseToolDetails(seg.kind, seg.text));
  renderToolDetailInto(body, seg);
  if (!hasToolDetail) {
    const rendered = document.createElement('div');
    rendered.className = 'turn-rendered-md';
    rendered.innerHTML = renderMarkdown(seg.text);
    body.appendChild(rendered);
  }
  node.appendChild(header);
  node.appendChild(body);
  container.appendChild(node);
}

/**
 * Extract <summary>...</summary> from text, render it as a faded italic hint,
 * and return the remaining text. If no summary tag found, returns text unchanged.
 */
/**
 * Strip leading <summary> and <think> tags from text.
 * Returns { summary, think, remaining } where summary/think are the extracted
 * content strings (or null), and remaining is the text to render as markdown.
 */
function stripLeadingMetaTags(text) {
  let remaining = text;
  let summary = null;
  let think = null;
  // Strip <summary>...</summary> at start
  const sumRe = /^<summary>([\s\S]*?)<\/summary>\s*/i;
  const sumM = remaining.match(sumRe);
  if (sumM) {
    summary = sumM[1].trim();
    remaining = remaining.slice(sumM[0].length);
  }
  // Strip <think>...</think> at start (or after summary)
  const thinkRe = /^<think>([\s\S]*?)<\/think>\s*/i;
  const thinkM = remaining.match(thinkRe);
  if (thinkM) {
    think = thinkM[1].trim();
    remaining = remaining.slice(thinkM[0].length);
  }
  return { summary, think, remaining };
}

function extractAndRenderSummary(container, text) {
  const { summary, think, remaining } = stripLeadingMetaTags(text);
  if (summary) {
    const hint = document.createElement('div');
    hint.className = 'summary-hint';
    hint.textContent = summary;
    container.appendChild(hint);
  }
  if (think) {
    const thinkEl = document.createElement('div');
    thinkEl.className = 'think-hint';
    thinkEl.textContent = think;
    container.appendChild(thinkEl);
  }
  return remaining;
}

function stripVisibleToolProtocol(text) {
  return String(text || '')
    .replace(/^\s*TURN\s+\d+\s*:\s*TOOL:\s*`?[^`\s]+`?\s*ARGS?:\s*$/gim, '')
    // Strip verbose runner output "Tool: `name`  args:" plus its text code block.
    // The same tool call is already rendered as a folded TOOL_CALL segment,
    // so showing it again in the final assistant text would duplicate it
    // (e.g. the last-turn complete_task args were printed twice).
    .replace(/^\s*Tool:\s*`[^`\s]+`\s+args:\s*\n```text\s*\n[\s\S]*?```\s*\n?/gim, '')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

function renderStructuredMarkdownInto(container, text, options = {}) {
  const session = state.sessions.get(state.activeId);
  const fileRefs = extractOutputFileRefs(text, session?.cwd || '');
  const canLinkFiles = typeof window.zeroAgent?.sessionFileUrl === 'function';
  const visibleText = canLinkFiles
    ? stripLocalOutputImageEmbeds(
      String(text || '').replace(/\[FILE:[^\]\r\n]+\]/g, ''),
    )
    : text;
  const segments = splitStructuredSegments(visibleText);
  const startIndex = Number(options.startIndex || 0) || 0;
  container.innerHTML = '';
  container.dataset.turnIndex = String(startIndex);
  if (segments.length === 1 && !shouldFoldSegment(segments[0].kind, segments[0].text)) {
    const remaining = extractAndRenderSummary(container, visibleText);
    const visible = stripVisibleToolProtocol(remaining);
    if (visible) container.insertAdjacentHTML('beforeend', renderMarkdown(visible));
    if (canLinkFiles) appendOutputFileLinks(container, fileRefs);
    return;
  }
  let lastIndex = startIndex;
  for (const item of groupIntoTurns(segments, { ...options, startIndex })) {
    if (item.type === 'plain') {
      const plain = document.createElement('div');
      plain.className = 'md';
      const remaining = extractAndRenderSummary(plain, item.segment.text);
      const visible = stripVisibleToolProtocol(remaining);
      if (visible) plain.insertAdjacentHTML('beforeend', renderMarkdown(visible));
      container.appendChild(plain);
      continue;
    }
    lastIndex = Math.max(lastIndex, Number(item.index || 0));
    renderTurnTreeInto(container, item);
  }
  container.dataset.turnIndex = String(lastIndex);
  if (canLinkFiles) appendOutputFileLinks(container, fileRefs);
}

// ─── Copy button injection for code blocks and pre blocks ─────────────────
function injectCopyButtons(container) {
  if (!container) return;
  const blocks = container.querySelectorAll('pre');
  blocks.forEach(pre => {
    if (pre.querySelector('.copy-btn')) return; // already injected
    pre.style.position = 'relative';
    const btn = document.createElement('button');
    btn.className = 'copy-btn';
    btn.textContent = 'Copy';
    btn.setAttribute('aria-label', 'Copy code');
    btn.addEventListener('click', () => {
      const code = pre.querySelector('code') || pre;
      navigator.clipboard.writeText(code.textContent).then(() => {
        btn.textContent = '✓ Copied';
        btn.classList.add('copied');
        setTimeout(() => { btn.textContent = 'Copy'; btn.classList.remove('copied'); }, 2000);
      }).catch(() => {
        btn.textContent = '✗ Failed';
        setTimeout(() => { btn.textContent = 'Copy'; }, 2000);
      });
    });
    pre.appendChild(btn);
  });
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({
    '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
  }[c]));
}

// ─── Session management ──────────────────────────────────────────────────
function mergeTokenUsage(current, incoming) {
  if (!incoming || typeof incoming !== 'object') return current;
  return { ...(current || {}), ...incoming };
}

function isUntitledSessionTitle(title) {
  return !title || /^new\s+chat$/i.test(String(title).trim());
}

function createLocalSession(id, title, bridgeSessionId = id, modelOverride = null) {
  const now = Date.now();
  const sess = {
    id, bridgeSessionId, title: title || 'New chat', messages: [], cwd: null,
    planPath: null,
    planStatus: 'inactive',
    planTask: '',
    planEntries: [],
    untitled: isUntitledSessionTitle(title),
    config: { ...state.defaultConfig },
    diagnostics: [],
    modelOverride: modelOverride ?? null,
    tokenUsage: {
      input: 0, output: 0, total: 0, limit: 200000,
      cacheRead: 0, cacheCreation: 0, cacheMiss: 0,
      cacheHitRate: 0.0, cacheMetricsAvailable: false,
    },
    groupId: null,
    createdAt: now,
    updatedAt: now,
  };
  state.activeAgents.set(id, []);
  getSessionRuntime(sess);
  // Keep freshly-created chats visually quiet: the empty state is enough guidance.
  state.sessions.set(id, sess);
  renderSessionList();
  return sess;
}
function replaceSessionAgents(sess, agents) {
  if (!sess) return;
  state.activeAgents.set(sess.id, Array.isArray(agents) ? agents : []);
  if (isActiveSession(sess)) renderAgentPanel();
}

async function refreshSessionAgents(sess) {
  if (!sess) return;
  const refreshToken = (agentRefreshTokens.get(sess.id) || 0) + 1;
  agentRefreshTokens.set(sess.id, refreshToken);
  const response = await window.zeroAgent.rpc('session/agents', {
    sessionId: sess.bridgeSessionId || sess.id,
  });
  if (agentRefreshTokens.get(sess.id) !== refreshToken) return;
  if (state.sessions.get(sess.id) !== sess) return;
  replaceSessionAgents(sess, response?.agents);
}
function setSessionTitle(title) {
  if (!sessionTitleEl) return;
  const fullTitle = String(title || '');
  sessionTitleEl.textContent = fullTitle;
  sessionTitleEl.title = fullTitle;
  sessionTitleEl.setAttribute('aria-label', fullTitle);
}

function setActiveSession(id) {
  // Save scroll position of current session before switching
  if (state.activeId) {
    const prevRuntime = state.runtimeBySessionId.get(state.activeId);
    if (prevRuntime) prevRuntime.scrollPos = messagesEl.scrollTop;
  }
  state.activeId = id;
  const sess = state.sessions.get(id);
  if (!sess) return;
  setSessionTitle(sess.title);
  renderMessages();
  renderSessionList();
  updateModelStatus();
  renderAgentPanel();
  refreshSessionAgents(sess).catch(() => {});
  const runtime = getSessionRuntime(sess);
  setBusy(runtime.busy, runtime.busy ? 'Agent is responding…' : null, sess);
  // When switching to a session that is still running, ensure the live draft
  // is rendered immediately and polling is active (it may have been started
  // earlier but its render calls were no-ops because the session wasn't active).
  if (runtime.busy) {
    const draft = runtime.assistantDraft;
    if (draft && !draft.finalized) {
      renderAssistantDraftInPlace(sess, draft);
    }
    // Restart polling if it stopped (e.g. page reload or race condition)
    if (!runtime.polling) {
      runtime.forcePollOnce = true;
      pollSessionMessages(sess);
    } else {
      // Polling is running but was rendering as no-op while we were away.
      // Do an immediate one-shot poll to refresh the view right now.
      (async () => {
        try {
          const res = await GaBridge.pollSession(sess.bridgeSessionId || sess.id, runtime.lastPolledMessageId || 0);
          if (res?.error) return;
          const result = res.result || res;
          for (const msg of (result.messages || [])) upsertPolledMessage(sess, msg, { partial: false });
          if (result.partial) upsertPolledMessage(sess, result.partial, { partial: true });
        } catch(e) { /* ignore, regular polling will handle it */ }
      })();
    }
  }
}

// ─── In-app dialogs (native confirm()/prompt() are unreliable in the Tauri shell) ───
let _confirmResolve = null;
function showConfirmDialog({ title = '确认', message = '', okLabel = '确认', danger = false } = {}) {
  return new Promise((resolve) => {
    _confirmResolve = resolve;
    $('confirm-title').textContent = title;
    $('confirm-message').textContent = message;
    const okBtn = $('confirm-ok');
    okBtn.textContent = okLabel;
    okBtn.classList.toggle('danger', !!danger);
    $('confirm-modal').classList.remove('hidden');
    okBtn.focus();
  });
}
function closeConfirmDialog(result) {
  $('confirm-modal').classList.add('hidden');
  const resolve = _confirmResolve;
  _confirmResolve = null;
  if (resolve) resolve(result);
}

let _promptResolve = null;
function showPromptDialog({ title = '输入', placeholder = '', initial = '', okLabel = '确定' } = {}) {
  return new Promise((resolve) => {
    _promptResolve = resolve;
    $('prompt-title').textContent = title;
    const input = $('prompt-input');
    input.placeholder = placeholder;
    input.value = initial;
    $('prompt-ok').textContent = okLabel;
    $('prompt-modal').classList.remove('hidden');
    input.focus();
    input.select();
  });
}
function closePromptDialog(result) {
  $('prompt-modal').classList.add('hidden');
  const resolve = _promptResolve;
  _promptResolve = null;
  if (resolve) resolve(result);
}

function normalizeSessionTimestamp(value) {
  const numeric = Number(value);
  if (!Number.isFinite(numeric) || numeric <= 0) return 0;
  return numeric < 100000000000 ? numeric * 1000 : numeric;
}

function getSessionTimestamp(sess) {
  return normalizeSessionTimestamp(sess?.updatedAt) || normalizeSessionTimestamp(sess?.createdAt) || 0;
}

function compareSessionsByUpdatedAt(a, b) {
  return getSessionTimestamp(b) - getSessionTimestamp(a);
}

function sessionHasUserMessage(sess) {
  return !!sess?.messages?.some(message => {
    if (!message || message.role !== 'user') return false;
    if (typeof message.content === 'string') return message.content.trim().length > 0;
    if (!Array.isArray(message.content)) return false;
    return message.content.some(block => (
      block && (block.type === 'text' || block.type === 'input_text')
      && String(block.text || block.content || '').trim().length > 0
    ));
  });
}

function loadSessionGroups() {
  // Collapse state now stored by SECTION_COLLAPSE_KEY; group entities from bridge.
}


// ─── Session list render ──────────────────────────────────────────────────
function renderSessionList() {
  sessionListEl.innerHTML = '';
  const grouped = new Map();
  const ungrouped = [];
  for (const sess of state.sessions.values()) {
    if (!sessionHasUserMessage(sess)) continue;
    if (sess.groupId && state.sessionGroups.has(sess.groupId)) {
      if (!grouped.has(sess.groupId)) grouped.set(sess.groupId, []);
      grouped.get(sess.groupId).push(sess);
    } else {
      ungrouped.push(sess);
    }
  }
  const sorted = [...state.sessionGroups.entries()]
    .sort(([, a], [, b]) => (a.position ?? 0) - (b.position ?? 0));
  for (const [groupId, group] of sorted) {
    const sessions = grouped.get(groupId) || [];
    const g = { ...group, collapsed: isSectionCollapsed(groupId) ? true : !!group.collapsed };
    sessionListEl.appendChild(buildGroupElement(g, sessions));
  }
  ungrouped.forEach(sess => sessionListEl.appendChild(createSessionItem(sess)));
  if (state.leftDrawerCollapsed) leftDrawer.classList.add('collapsed');
  rightDrawer.classList.toggle('collapsed', state.rightDrawerCollapsed);
}

function buildSessionSection(section, sessions) {
  const wrapper = document.createElement('section');
  wrapper.className = 'session-group' + (section.collapsed ? ' collapsed' : '');

  const contentId = 'section-content-' + section.id;
  const headerEl = document.createElement('div');
  headerEl.className = 'session-group-header';
  const toggleBtn = document.createElement('button');
  toggleBtn.type = 'button';
  toggleBtn.className = 'session-group-toggle';
  toggleBtn.setAttribute('aria-expanded', section.collapsed ? 'false' : 'true');
  toggleBtn.setAttribute('aria-controls', contentId);
  const expandIcon = document.createElement('span');
  expandIcon.className = 'expand-icon';
  expandIcon.setAttribute('aria-hidden', 'true');
  expandIcon.innerHTML = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>';
  const groupIcon = document.createElement('span');
  groupIcon.className = 'group-icon';
  groupIcon.setAttribute('aria-hidden', 'true');
  groupIcon.innerHTML = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7.5A1.5 1.5 0 0 1 4.5 6H10l2 2h7.5A1.5 1.5 0 0 1 21 9.5v8a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 17.5z"/></svg>';
  const nameEl = document.createElement('span');
  nameEl.className = 'group-name';
  nameEl.textContent = section.label;
  toggleBtn.append(expandIcon, groupIcon, nameEl);

  if (section.count !== undefined) {
    const countEl = document.createElement('span');
    countEl.className = 'session-time-count';
    countEl.textContent = String(section.count);
    toggleBtn.appendChild(countEl);
  }
  toggleBtn.addEventListener('click', () => { if (section.onToggle) section.onToggle(); });
  headerEl.appendChild(toggleBtn);

  if (section.onDelete) {
    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'group-delete';
    delBtn.innerHTML = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M10 11v6M14 11v6M5 7l1 13h12l1-13M9 7V4h6v3"/></svg>';
    delBtn.title = `删除分组「${section.label}」`;
    delBtn.setAttribute('aria-label', `删除分组 ${section.label}`);
    delBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      section.onDelete(e);
    });
    headerEl.appendChild(delBtn);
  }

  if (section.userGroup) {
    headerEl.addEventListener('dragover', (e) => { e.preventDefault(); headerEl.classList.add('drag-over'); });
    headerEl.addEventListener('dragenter', (e) => { e.preventDefault(); headerEl.classList.add('drag-over'); });
    headerEl.addEventListener('dragleave', () => { headerEl.classList.remove('drag-over'); });
    headerEl.addEventListener('drop', async (e) => {
      e.preventDefault();
      headerEl.classList.remove('drag-over');
      try {
        const raw = e.dataTransfer.getData('application/json');
        if (!raw) return;
        const payload = JSON.parse(raw);
        if (payload && payload.localSessionId && section.id) {
          await assignSessionToGroup(payload.localSessionId, section.id);
        }
      } catch (_) { /* invalid payload */ }
    });
  }
  wrapper.appendChild(headerEl);

  const contentEl = document.createElement('div');
  contentEl.className = 'session-group-sessions';
  contentEl.setAttribute('id', contentId);
  if (!section.collapsed) {
    sessions.forEach(sess => contentEl.appendChild(createSessionItem(sess)));
  }
  wrapper.appendChild(contentEl);
  return wrapper;
}

function buildGroupElement(group, sessions) {
  const onToggle = () => toggleGroup(group.id);
  const onDelete = async () => {
    const confirmed = await showConfirmDialog({
      title: '删除分组',
      message: `删除分组「${group.name}」后,其中的 ${sessions.length} 个会话将移回会话列表。`,
      okLabel: '删除',
      danger: true,
    });
    if (!confirmed) return;
    try {
      await deleteGroup(group.id);
    } catch (err) {
      showError('Failed to delete session group: ' + (err.message || err));
    }
  };
  return buildSessionSection(
    { id: group.id, label: group.name, collapsed: !!group.collapsed, onToggle, onDelete, userGroup: true },
    sessions,
  );
}
const SECTION_COLLAPSE_KEY = 'za.sectionCollapsed';

function loadSectionCollapse() {
  try {
    const raw = localStorage.getItem(SECTION_COLLAPSE_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch (_) { return {}; }
}

function saveSectionCollapse(state) {
  try {
    localStorage.setItem(SECTION_COLLAPSE_KEY, JSON.stringify(state));
  } catch (_) { /* quota */ }
}

function isSectionCollapsed(sectionId) {
  const saved = loadSectionCollapse();
  if (sectionId in saved) return !!saved[sectionId];
  return sectionId === 'week' || sectionId === 'older';
}

function toggleSectionCollapse(sectionId) {
  const saved = loadSectionCollapse();
  saved[sectionId] = !isSectionCollapsed(sectionId);
  saveSectionCollapse(saved);
  return saved[sectionId];
}

function createSessionItem(sess) {
  const item = document.createElement('div');
  item.className = 'session-item' + (sess.id === state.activeId ? ' active' : '');
  item.setAttribute('data-session-id', sess.id);
  item.setAttribute('draggable', 'true');
  item.title = sess.title;

  const dot = document.createElement('span');
  dot.className = 'session-dot';
  const runtime = getSessionRuntime(sess);
  if (runtime && runtime.busy) dot.classList.add('busy');
  if (sess.lastError) dot.classList.add('error');
  item.appendChild(dot);

  const label = document.createElement('span');
  label.className = 'session-label';
  label.textContent = sess.title;
  item.appendChild(label);

  // Move-to-group button
  const moveBtn = document.createElement('button');
  moveBtn.type = 'button';
  moveBtn.className = 'session-move';
  moveBtn.innerHTML = '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>';
  moveBtn.title = '移动到分组';
  moveBtn.setAttribute('aria-label', `将会话「${sess.title}」移动到分组`);
  moveBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    openSessionMenu(moveBtn, sess);
  });
  item.appendChild(moveBtn);

  // Delete button
  const deleteBtn = document.createElement('button');
  deleteBtn.type = 'button';
  deleteBtn.className = 'session-delete';
  deleteBtn.textContent = '×';
  deleteBtn.title = `Delete session "${sess.title}"`;
  deleteBtn.setAttribute('aria-label', `删除会话「${sess.title}」`);
  deleteBtn.addEventListener('click', async (e) => {
    e.stopPropagation();
    if (deleteBtn.disabled) return;
    const confirmed = await showConfirmDialog({
      title: '删除会话',
      message: `确定删除会话「${sess.title}」吗?此操作不可恢复。`,
      okLabel: '删除',
      danger: true,
    });
    if (!confirmed) return;
    deleteBtn.disabled = true;
    try {
      await closeSession(sess.id);
    } finally {
      deleteBtn.disabled = false;
    }
  });
  item.appendChild(deleteBtn);

  item.addEventListener('click', () => setActiveSession(sess.id));

  // Right-click also opens the move menu (native menu is disabled in the desktop shell)
  item.addEventListener('contextmenu', (e) => {
    e.preventDefault();
    openSessionMenuAt(e.clientX, e.clientY, sess);
  });

  item.addEventListener('dragstart', (e) => {
    e.dataTransfer.setData('application/json', JSON.stringify({
      sessionId: sess.bridgeSessionId || sess.id,
      localSessionId: sess.id,
    }));
    e.dataTransfer.effectAllowed = 'move';
    item.classList.add('dragging');
  });
  item.addEventListener('dragend', () => {
    item.classList.remove('dragging');
  });

  return item;
}

// ─── Session move-to-group menu ─────────────────────────────────────────
let _sessionMenuSession = null;
let _sessionMenuAnchor = null;
let _menuSuppressClick = false;

function openSessionMenu(anchorEl, sess) {
  const rect = anchorEl.getBoundingClientRect();
  openSessionMenuAt(rect.right + 8, rect.top, sess, anchorEl);
}

function openSessionMenuAt(x, y, sess, anchorEl = null) {
  _sessionMenuSession = sess;
  _sessionMenuAnchor = anchorEl;
  const menu = $('session-menu');
  const groupsEl = $('session-menu-groups');
  groupsEl.innerHTML = '';

  const groups = [...state.sessionGroups.values()]
    .sort((a, b) => String(a.name).localeCompare(String(b.name), 'zh'));
  if (groups.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'session-menu-empty';
    empty.textContent = '还没有分组';
    groupsEl.appendChild(empty);
  } else {
    for (const group of groups) {
      const isCurrent = sess.groupId === group.id;
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'session-menu-item session-menu-group-option' + (isCurrent ? ' active' : '');
      item.setAttribute('aria-pressed', String(isCurrent));
      item.title = group.name;
      const icon = document.createElement('span');
      icon.className = 'session-menu-option-icon';
      icon.setAttribute('aria-hidden', 'true');
      icon.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7.5A1.5 1.5 0 0 1 4.5 6H10l2 2h7.5A1.5 1.5 0 0 1 21 9.5v8a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 17.5z"/></svg>';
      const label = document.createElement('span');
      label.className = 'session-menu-label';
      label.textContent = group.name;
      const check = document.createElement('span');
      check.className = 'session-menu-check';
      check.setAttribute('aria-hidden', 'true');
      check.textContent = '✓';
      item.append(icon, label, check);
      item.addEventListener('click', async () => {
        closeSessionMenu();
        try {
          await assignSessionToGroup(sess.id, group.id);
        } catch (_) {
          // assignSessionToGroup already restored state and displayed the error.
        }
      });
      groupsEl.appendChild(item);
    }
  }

  const ungroupBtn = menu.querySelector('[data-menu-action="ungroup"]');
  if (ungroupBtn) ungroupBtn.disabled = !sess.groupId;
  menu.classList.remove('hidden');
  const menuRect = menu.getBoundingClientRect();
  const margin = 12;
  const openRight = x + menuRect.width <= window.innerWidth - margin;
  let left = openRight ? x : x - menuRect.width - 16;
  left = Math.max(margin, Math.min(left, window.innerWidth - menuRect.width - margin));
  let top = Math.max(margin, Math.min(y, window.innerHeight - menuRect.height - margin));
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
  const firstAction = menu.querySelector('.session-menu-group-option, [data-menu-action]:not(:disabled)');
  firstAction?.focus({ preventScroll: true });

  _menuSuppressClick = true;
  setTimeout(() => { _menuSuppressClick = false; }, 0);
}

function closeSessionMenu({ restoreFocus = false } = {}) {
  $('session-menu').classList.add('hidden');
  _sessionMenuSession = null;
  const anchor = _sessionMenuAnchor;
  _sessionMenuAnchor = null;
  if (restoreFocus && anchor?.isConnected) anchor.focus({ preventScroll: true });
}

// ─── Group CRUD ─────────────────────────────────────────────────────────
async function createGroup(name) {
  const trimmed = String(name || '').trim();
  if (!trimmed) return null;
  try {
    const res = await window.zeroAgent.rpc('groups/create', { name: trimmed });
    const group = res.group || res;
    state.sessionGroups.set(group.id, {
      id: group.id,
      name: group.name,
      position: group.position,
      sessionIds: group.sessionIds || [],
      collapsed: false,
    });
    renderSessionList();
    return state.sessionGroups.get(group.id);
  } catch (err) {
    showError('Failed to create group: ' + (err.message || err));
    throw err;
  }
}

async function deleteGroup(groupId) {
  const group = state.sessionGroups.get(groupId);
  if (!group) return;
  try {
    const res = await window.zeroAgent.rpc('groups/delete', { groupId });
    state.sessionGroups.delete(groupId);
    for (const sid of (res.sessionIds || [])) {
      const sess = state.sessions.get(sid);
      if (sess) sess.groupId = null;
    }
    renderSessionList();
  } catch (err) {
    showError('Failed to delete group: ' + (err.message || err));
    throw err;
  }
}

async function assignSessionToGroup(sessionId, groupId) {
  const sess = state.sessions.get(sessionId);
  if (!sess) return;
  if (sess.groupId === (groupId || null)) return;
  const previousGroupId = sess.groupId || null;
  const nextGroupId = groupId ? String(groupId).trim() || null : null;
  let createdGroup = false;
  let newGroupId = nextGroupId;
  if (nextGroupId && !state.sessionGroups.has(nextGroupId)) {
    try {
      const group = await createGroup(nextGroupId);
      newGroupId = group.id;
      createdGroup = true;
    } catch (_) {
      newGroupId = nextGroupId;
    }
  }

  try {
    if (sess.bridgeSessionId) {
      await window.zeroAgent.rpc('session/group', {
        sessionId: sess.bridgeSessionId,
        groupId: newGroupId,
      });
    }
    sess.groupId = newGroupId;
    renderSessionList();
  } catch (err) {
    sess.groupId = previousGroupId;
    if (createdGroup && newGroupId && ![...state.sessions.values()].some(item => item.groupId === newGroupId)) {
      state.sessionGroups.delete(newGroupId);
    }
    renderSessionList();
    showError('Failed to update session group: ' + (err.message || err));
    throw err;
  }
}

function toggleGroup(groupId) {
  const group = state.sessionGroups.get(groupId);
  if (group) {
    group.collapsed = !group.collapsed;
    toggleSectionCollapse(groupId);
    renderSessionList();
  }
}


function resetReplacedSession(sess, replacement) {
  sess.bridgeSessionId = replacement.id || replacement.sessionId;
  sess.title = replacement.title || 'New chat';
  sess.cwd = replacement.cwd || sess.cwd;
  sess.modelOverride = replacement.modelOverride ?? null;
  sess.messages = [];
  sess.untitled = true;
  sess.lastError = '';
  sess.groupId = null;
  sess.createdAt = Number(replacement.createdAt) || Date.now();
  sess.updatedAt = Number(replacement.updatedAt) || sess.createdAt;
  sess.tokenUsage = mergeTokenUsage(sess.tokenUsage, replacement.tokenUsage);
  state.runtimeBySessionId.delete(sess.id);
  state.activeAgents.delete(sess.id);
  _domCache.delete(sess.id);
  setActiveSession(sess.id);
}
async function replaceFinalSession(bridgeSessionId, cwd = '') {
  try {
    return await window.zeroAgent.rpc('session/replace', { sessionId: bridgeSessionId });
  } catch (firstError) {
    if (!(firstError && (firstError.status === 404 || /not found/i.test(firstError.message || '')))) {
      try {
        return await window.zeroAgent.rpc('session/replace', { sessionId: bridgeSessionId });
      } catch (_) {
        throw firstError;
      }
    }
    const recovered = await window.zeroAgent.rpc('session/new', { cwd: cwd || '' });
    if (recovered?.session) return recovered;
    const newBridgeSessionId = recovered?.sessionId || recovered?.id;
    if (!newBridgeSessionId) throw firstError;
    return { sessionId: newBridgeSessionId, session: { id: newBridgeSessionId, title: 'New chat' } };
  }
}

async function deleteSession(id) {
  const sess = state.sessions.get(id);
  if (!sess) return;

  if (state.sessions.size === 1) {
    const result = await replaceFinalSession(sess.bridgeSessionId, sess.cwd);
    const replacement = result.session || result;
    if (!replacement.id && !replacement.sessionId) throw new Error('Bridge did not return a replacement session');
    resetReplacedSession(sess, replacement);
    return;
  }

  if (sess.bridgeSessionId) {
    try {
      await window.zeroAgent.rpc('session/delete', { sessionId: sess.bridgeSessionId });
    } catch (err) {
      if (!(err && (err.status === 404 || /not found/i.test(err.message || '')))) {
        throw err;
      }
    }
  }

  const wasActive = state.activeId === id;
  await discardSession(sess);
  if (wasActive) {
    const next = [...state.sessions.values()].sort(compareSessionsByUpdatedAt)[0];
    if (next) setActiveSession(next.id);
    else state.activeId = null;
  } else {
    renderSessionList();
  }
}

function closeSession(id) {
  const pending = sessionDeletionPromises.get(id);
  if (pending) return pending;

  const deletion = deleteSession(id)
    .catch((err) => {
      showError('Failed to delete session: ' + (err.message || err));
    })
    .finally(() => sessionDeletionPromises.delete(id));
  sessionDeletionPromises.set(id, deletion);
  return deletion;
}

async function discardSession(sess) {
  state.sessions.delete(sess.id);
  state.runtimeBySessionId.delete(sess.id);
  state.activeAgents.delete(sess.id);
  _domCache.delete(sess.id);
}

async function newSession() {
  if (!state.bridgeReady) {
    showError('Bridge is not ready yet. Please wait a moment.');
    return;
  }
  const previousSess = state.sessions.get(state.activeId) || null;
  // Don't mark previousSess as busy - it's not doing anything
  // Just show status text without changing any tab dot
  const statusEl = $('status');
  if (statusEl) statusEl.textContent = 'Creating session…';
  let createdSess = null;
  try {
    const cwd = await getCwd();
    const activeModel = state.sessions.get(state.activeId)?.modelOverride || null;
    const res = await window.zeroAgent.rpc('session/new', {
      cwd,
      mcp_servers: [],
      ...(activeModel ? { modelName: activeModel } : {}),
    });
    if (res.error) throw new Error(typeof res.error === 'string' ? res.error : (res.error.message || JSON.stringify(res.error)));
    const bridgeSessionId = res.sessionId;
    const localSessionId = `local-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    const snapshot = res.session || {};
    createdSess = createLocalSession(
      localSessionId,
      snapshot.title || 'New chat',
      bridgeSessionId,
      snapshot.modelOverride ?? activeModel,
    );
    createdSess.cwd = snapshot.cwd || cwd;
    if (snapshot.createdAt) createdSess.createdAt = Number(snapshot.createdAt);
    if (snapshot.updatedAt) createdSess.updatedAt = Number(snapshot.updatedAt);
    setActiveSession(localSessionId);
  } catch (e) {
    showError('Failed to create session: ' + e.message);
  } finally {
    if (statusEl) statusEl.textContent = '';
  }
  return createdSess;
}

async function getCwd() {
  // Use authenticated bridge config as the workspace source; /status is intentionally anonymous and minimal.
  const cfg = await window.zeroAgent.getConfig();
  return cfg.workspaceDir || cfg.config?.workspaceDir || cfg.config?.workspace_dir || '';
}

// ─── Messages rendering ──────────────────────────────────────────────────
// DOM cache: sessionId -> { fragment, scrollTop }
const _domCache = new Map();

function renderMessages() {
  const sess = state.sessions.get(state.activeId);
  const runtime = sess ? getSessionRuntime(sess) : null;

  // Save current DOM + scroll to cache for previous session
  if (state._prevRenderedId && state._prevRenderedId !== state.activeId) {
    const frag = document.createDocumentFragment();
    while (messagesEl.firstChild) frag.appendChild(messagesEl.firstChild);
    _domCache.set(state._prevRenderedId, {
      fragment: frag,
      scrollTop: runtime ? (state.runtimeBySessionId.get(state._prevRenderedId)?.scrollPos ?? 0) : 0,
    });
  }

  if (runtime) {
    runtime.currentTurnEl = null;
    runtime.lastMessageType = null;
  }

  const hasSavedMessages = !!sess && sess.messages.length > 0;
  const hasDraft = !!runtime?.assistantDraft && !runtime.assistantDraft.finalized;
  const hasPlan = hasActivePlan(sess);
  if (!sess || (!hasSavedMessages && !hasDraft && !hasPlan)) {
    messagesEl.innerHTML = '';
    messagesEl.classList.add('empty');
    messagesEl.innerHTML = `
      <div class="empty-state">
        <div class="empty-title">New task</div>
        <div class="empty-sub">Task me anything. Type <code>/help</code> for commands.</div>
      </div>`;
    state._prevRenderedId = state.activeId;
    return;
  }

  messagesEl.classList.remove('empty');

  // Try to restore from cache
  const cached = _domCache.get(state.activeId);
  if (cached) {
    messagesEl.innerHTML = '';
    messagesEl.appendChild(cached.fragment);
    _domCache.delete(state.activeId);
    // If there's a live draft, the cached DOM is stale — re-render the draft portion
    if (hasDraft) {
      // Remove the stale assistant wrap (last unfinalized msg-assistant element)
      const last = messagesEl.lastElementChild;
      if (last?.classList?.contains('msg-assistant') && last.dataset.finalized !== '1') {
        last.remove();
      }
      renderAssistantDraft(sess, runtime.assistantDraft);
    }
    messagesEl.scrollTop = cached.scrollTop;
  } else {
    messagesEl.innerHTML = '';
    for (const m of sess.messages) renderMessage(m, false);
    if (hasDraft) renderAssistantDraft(sess, runtime.assistantDraft);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }
  renderQueuedPrompts(sess);
  renderPlanStatus(sess);
  state._prevRenderedId = state.activeId;
}

// Prompts sent while a turn is running are queued server-side; show them so
// typing does not look like it vanished.
function renderQueuedPrompts(sess) {
  messagesEl.querySelectorAll('.msg-queued').forEach((node) => node.remove());
  const queued = Array.isArray(sess?.pendingTurns) ? sess.pendingTurns : [];
  if (!queued.length) return;
  prepareMessagesForContent();
  for (const item of queued) {
    const wrap = document.createElement('div');
    wrap.className = 'msg msg-user msg-queued';
    wrap.dataset.queueId = item.queueId || '';
    wrap.innerHTML = `<div class="bubble"><span class="queued-flag">排队中…</span>${escapeHtml(item.content || '')}</div>`;
    messagesEl.appendChild(wrap);
  }
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

function prepareMessagesForContent() {
  if (messagesEl.classList.contains('empty')) messagesEl.innerHTML = '';
  messagesEl.classList.remove('empty');
}

function renderMessage(msg, append = true) {
  prepareMessagesForContent();

  if (msg.role === 'user') {
    const wrap = document.createElement('div');
    wrap.className = 'msg msg-user';
    let imagesHtml = '';
    const ids = msg.image_ids || [];
    if (ids.length > 0) {
      imagesHtml = '<div class="user-images">' + ids.map(id => {
        const dataUrl = sessionStorage.getItem('img:' + id);
        if (dataUrl) {
          return `<img src="${dataUrl}" class="user-msg-thumb" />`;
        }
        return `<span class="user-msg-thumb-placeholder" title="Image expired">🖼</span>`;
      }).join('') + '</div>';
    }
    const fileIds = msg.file_ids || [];
    const fileNames = msg.file_names || [];
    let filesHtml = '';
    if (fileIds.length > 0) {
      filesHtml = '<div class="user-files">' + fileIds.map((id, index) => {
        const name = fileNames[index] || sessionStorage.getItem('file-name:' + id) || 'Attached file';
        return `<span class="user-file-chip">📎 ${escapeHtml(name)}</span>`;
      }).join('') + '</div>';
    }
    wrap.innerHTML = `<div class="bubble">${imagesHtml}${filesHtml}${escapeHtml(msg.content)}</div>`;
    messagesEl.appendChild(wrap);
    const sess = state.sessions.get(state.activeId);
    const runtime = sess ? getSessionRuntime(sess) : null;
    if (runtime) {
      runtime.currentTurnEl = null; // reset turn grouping on user message
      runtime.lastMessageType = 'user';
    }
  } else if (msg.role === 'system') {
    const wrap = document.createElement('div');
    if (msg.kind === 'input_required') {
      wrap.className = 'msg msg-system msg-input-required';
      const question = document.createElement('div');
      question.className = 'input-required-question md';
      question.innerHTML = renderMarkdown(msg.content || '');
      wrap.appendChild(question);

      const candidates = Array.isArray(msg.candidates)
        ? [...new Set(msg.candidates.map(candidate => String(candidate || '').trim()).filter(Boolean))]
        : [];
      if (candidates.length) {
        const options = document.createElement('div');
        options.className = 'input-required-options';
        for (const candidate of candidates) {
          const button = document.createElement('button');
          button.type = 'button';
          button.className = 'btn btn-sm input-required-option';
          button.textContent = candidate;
          button.addEventListener('click', () => {
            for (const option of options.querySelectorAll('button')) option.disabled = true;
            void sendPrompt(candidate);
          });
          options.appendChild(button);
        }
        wrap.appendChild(options);
      }
    } else {
      wrap.className = 'msg msg-system';
      wrap.textContent = msg.content;
    }
    messagesEl.appendChild(wrap);
  } else if (msg.role === 'error') {
    const wrap = document.createElement('div');
    wrap.className = 'msg msg-error';
    wrap.textContent = cleanErrorMessage(msg.content);
    messagesEl.appendChild(wrap);
    const sess = state.sessions.get(state.activeId);
    const runtime = sess ? getSessionRuntime(sess) : null;
    if (runtime) runtime.currentTurnEl = null;
  } else if (msg.role === 'assistant') {
    // Final full message (when reloading from state)
    const wrap = document.createElement('div');
    wrap.className = 'msg msg-assistant';
    const turnStart = assistantTurnStartIndex(state.sessions.get(state.activeId), msg);
    wrap.dataset.turnIndex = String(turnStart);
    if (msg.content) {
      const body = document.createElement('div');
      body.className = 'assistant-response md';
      ensureAssistantTaskElapsed(wrap, msg.taskStartedAt, msg.taskEndedAt);
      const cleanContent = (msg.content || '').replace(/\n*`{5}\n*\[Info\] Final response to user\.\n*`{5}\s*$/, '');
      renderStructuredMarkdownInto(body, cleanContent, { startIndex: turnStart });
      injectCopyButtons(body);
      wrap.appendChild(body);
      wrap.dataset.turnIndex = body.dataset.turnIndex || String(turnStart);
    }
    if (msg.segments) {
      ensureAssistantTaskElapsed(wrap, msg.taskStartedAt, msg.taskEndedAt);
      for (const seg of msg.segments) {
        wrap.appendChild(buildTurn(seg.kind, seg.text, seg.collapsed, nextTurnIndexForWrap(wrap)));
      }
    }
    if (!msg.content && !msg.segments) {
      const body = document.createElement('div');
      body.className = 'assistant-response md';
      ensureAssistantTaskElapsed(wrap, msg.taskStartedAt, msg.taskEndedAt);
      wrap.appendChild(body);
    }
    msg._turnIndex = Number(wrap.dataset.turnIndex || turnStart);
    injectCopyButtons(wrap);
    messagesEl.appendChild(wrap);
  }
  if (append) scrollToBottom();
}

function buildTurn(kind, text, collapsed, index) {
  const turn = document.createElement('div');
  turn.className = 'turn' + (collapsed ? ' collapsed' : '');
  turn.dataset.kind = kind;
  const turnIndex = Number(index || 0);
  const label = turnIndex ? turnHeaderLabel(turnIndex, kind) : kind;
  const summary = summarizeStructuredBlock(kind, text);
  const header = document.createElement('div');
  header.className = 'turn-header';
  header.innerHTML = `<span class="turn-caret">▼</span><span class="turn-tag">${escapeHtml(label)}</span><span class="turn-summary">${escapeHtml(summary)}</span>`;
  header.addEventListener('click', () => turn.classList.toggle('collapsed'));
  const body = document.createElement('div');
  body.className = 'turn-body md';
  const hasToolDetail = Boolean(parseToolDetails(kind, text));
  renderToolDetailInto(body, { kind, text });
  if (!hasToolDetail) {
    const rendered = document.createElement('div');
    rendered.className = 'turn-rendered-md';
    rendered.innerHTML = renderMarkdown(text);
    body.appendChild(rendered);
  }
  turn.appendChild(header);
  turn.appendChild(body);
  injectCopyButtons(body);
  return turn;
}

function isNearBottom(threshold = 150) {
  return messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < threshold;
}

function scrollToBottom(smooth = true) {
  messagesEl.scrollTo({ top: messagesEl.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
}

// ─── Streaming chunks (from ACP bridge notifications) ────────────────────
// ACP sends method='session/update' with params.update.sessionUpdate=
//   agent_message_chunk | agent_thought_chunk | tool_call | tool_call_update | plan | available_commands_update
function handleNotification(msg) {
  // Handle WS session-state notifications from the bridge backend.
  // These have {type: "session-state", sessionId, state, status, seq, ...}
  // and are used to kick-start polling for sessions that became active
  // (e.g. after page reload, or when a background session starts running).
  if (msg.type === 'session-state') {
    const sess = findSessionByBridgeId(msg.sessionId);
    if (!sess) return;
    if (Array.isArray(msg.subAgents)) {
      agentRefreshTokens.set(sess.id, (agentRefreshTokens.get(sess.id) || 0) + 1);
      replaceSessionAgents(sess, msg.subAgents);
    }

    // Update token usage and model override if provided
    if (msg.tokenUsage) {
      sess.tokenUsage = mergeTokenUsage(sess.tokenUsage, msg.tokenUsage);
      if (isActiveSession(sess)) updateModelStatus();
    }
    if (msg.modelOverride !== undefined) {
      sess.modelOverride = msg.modelOverride;
      if (isActiveSession(sess)) updateModelStatus();
    }
    if (msg.groupId !== undefined) {
      sess.groupId = msg.groupId;
    }
    if (msg.updatedAt !== undefined) {
      sess.updatedAt = Number(msg.updatedAt) || sess.updatedAt;
    }
    if (msg.createdAt !== undefined) {
      sess.createdAt = Number(msg.createdAt) || sess.createdAt;
    }
    if (msg.planPath !== undefined || msg.planStatus !== undefined || msg.planTask !== undefined) {
      mergePlanMetadata(sess, msg);
      if (isActiveSession(sess)) renderPlanStatus(sess);
    }

    if (Array.isArray(msg.pendingTurns)) {
      sess.pendingTurns = msg.pendingTurns;
      if (isActiveSession(sess)) renderMessages();
    }
    const runtime = getSessionRuntime(sess);
    if ((msg.state === 'running' || msg.status === 'running') && !runtime.polling) {
      runtime.busy = true;
      runtime.forcePollOnce = true;
      setBusy(true, 'Thinking…', sess);
      pollSessionMessages(sess);
    } else if (['idle', 'error', 'cancelled', 'interrupted'].includes(msg.state || msg.status)) {
      // Session finished in background — do a final poll to pick up remaining
      // messages, and clear the live timer/draft so nothing keeps ticking.
      const wasBusy = runtime.busy;
      setBusy(false, null, sess);
      stopTaskTimer(sess);
      if (!runtime.polling && (wasBusy || runtime.forcePollOnce || msg.state === 'cancelled')) {
        runtime.forcePollOnce = true;
        pollSessionMessages(sess);
      }
      void refreshSessionFromBridge(sess);
    }
    // Update tab dot regardless
    renderSessionList();
    return;
  }
  if (msg.method !== 'session/update') return;
  const update = msg.params?.update;
  if (!update) return;
  const kind = update.sessionUpdate;
  const bridgeSessionId = msg.params?.sessionId || update.sessionId || update.session?.id;
  const sess = findSessionByBridgeId(bridgeSessionId);
  if (!sess) return;


  if (kind === 'agent_message_chunk') {
    const text = extractText(update.content);
    appendAssistantChunk(sess, text);
  } else if (kind === 'task_started') {
    hideError();
    startTaskTimer(sess);
    setBusy(true, 'Thinking…', sess);
  } else if (kind === 'task_completed' || kind === 'cancelled') {
    finalizeAssistantReply(sess);
    setBusy(false, null, sess);
    hideError();
  } else if (kind === 'error') {
    clearAssistantDraft(sess);
    setBusy(false, null, sess);
    const errText = update.message || update.error || 'Bridge error';
    addDiagnostic('error', 'Model request failed', errText);
    const displayError = formatRequestError(errText, '模型请求');
    sess.messages.push({ role: 'error', content: displayError });
    if (isActiveSession(sess)) renderMessage({ role: 'error', content: displayError });
    showError(displayError);
  } else if (kind === 'agent_thought_chunk') {
    const text = extractText(update.content);
    appendStreamChunk(sess, kind, text);
  } else if (kind === 'tool_call') {
    const toolName = update.title || update.name || update.kind || update.toolCallId || 'tool';
    const args = update.arguments || update.args || update.input || update.content || '';
    const argText = typeof args === 'string' ? args : JSON.stringify(args, null, 2);
    const text = `<function_calls>
<invoke name="${escapeHtml(toolName)}">
<parameter name="args">${escapeHtml(argText)}</parameter>
</invoke>
</function_calls>`;
    appendTurn(sess, 'TOOL_CALL', text, true);
  } else if (kind === 'tool_call_update') {
    // Status updates, keep simple
    if (update.status && update.status !== 'in_progress') {
      appendTurn(sess, 'tool', `[${update.status}] ${update.toolCallId || ''}`, true);
    }
  } else if (kind === 'plan') {
    sess.planEntries = normalizePlanEntries(update.entries);
    if (isActiveSession(sess)) renderPlanStatus(sess);
  }
}

function extractText(content) {
  if (!content) return '';
  if (typeof content === 'string') return content;
  if (content.type === 'text') return content.text || '';
  if (Array.isArray(content)) return content.map(extractText).join('');
  return '';
}

function getLiveAssistantWrap(sess) {
  if (!isActiveSession(sess)) return null;
  const last = messagesEl.lastElementChild;
  if (last?.classList?.contains('msg-assistant') && last.dataset.finalized !== '1') return last;
  const wrap = document.createElement('div');
  wrap.className = 'msg msg-assistant';
  const runtime = getSessionRuntime(sess);
  if (runtime.taskStartedAt) {
    wrap.dataset.taskStartedAt = String(runtime.taskStartedAt);
    ensureAssistantTaskElapsed(wrap, runtime.taskStartedAt);
  }
  messagesEl.appendChild(wrap);
  return wrap;
}

function getAssistantDraft(sess) {
  const runtime = getSessionRuntime(sess);
  if (!runtime.assistantDraft || runtime.assistantDraft.finalized) {
    const turnToken = ensureActiveTurn(runtime);
    runtime.assistantDraft = {
      text: '',
      segments: [],
      currentSegmentIndex: -1,
      taskStartedAt: runtime.taskStartedAt || 0,
      taskEndedAt: 0,
      finalized: false,
      bridgeMessageId: 0,
      turnToken,
      userMessageId: Number(runtime.activePromptUserId || 0),
    };
  }
  if (!runtime.assistantDraft.taskStartedAt && runtime.taskStartedAt) runtime.assistantDraft.taskStartedAt = runtime.taskStartedAt;
  return runtime.assistantDraft;
}

function renderAssistantDraft(sess, draft) {
  if (!isActiveSession(sess) || !draft || draft.finalized) return null;
  prepareMessagesForContent();
  const wrap = document.createElement('div');
  wrap.className = 'msg msg-assistant';
  const turnStart = assistantTurnStartIndex(sess);
  wrap.dataset.turnIndex = String(turnStart);
  if (draft.taskStartedAt) {
    wrap.dataset.taskStartedAt = String(draft.taskStartedAt);
    ensureAssistantTaskElapsed(wrap, draft.taskStartedAt, draft.taskEndedAt);
  }
  if (draft.text) {
    wrap.dataset.buf = draft.text;
    const body = document.createElement('div');
    body.className = 'assistant-response md';
    renderStructuredMarkdownInto(body, draft.text, { startIndex: turnStart });
    injectCopyButtons(body);
    if (!draft.finalized) body.insertAdjacentHTML('beforeend', '<span class="cursor"></span>');
    wrap.appendChild(body);
  }
  for (const seg of draft.segments || []) {
    wrap.appendChild(buildTurn(seg.kind, seg.text, seg.collapsed, nextTurnIndexForWrap(wrap)));
  }
  injectCopyButtons(wrap);
  messagesEl.appendChild(wrap);
  return wrap;
}

function renderAssistantDraftInPlace(sess, draft) {
  if (!isActiveSession(sess) || !draft || draft.finalized) return null;
  prepareMessagesForContent();
  const runtime = getSessionRuntime(sess);
  const wrap = getLiveAssistantWrap(sess);
  const turnStart = assistantTurnStartIndex(sess);
  if (draft.taskStartedAt || runtime.taskStartedAt) {
    const startedAt = draft.taskStartedAt || runtime.taskStartedAt;
    wrap.dataset.taskStartedAt = String(startedAt);
    ensureAssistantTaskElapsed(wrap, startedAt, draft.taskEndedAt);
  }
  wrap.dataset.buf = draft.text || '';
  let body = wrap.querySelector('.assistant-response');
  if (!body) {
    body = document.createElement('div');
    body.className = 'assistant-response md';
    // Keep plain assistant text before folded/tool turns.
    const firstTurn = wrap.querySelector('.turn');
    if (firstTurn) wrap.insertBefore(body, firstTurn);
    else wrap.appendChild(body);
  }
  renderStructuredMarkdownInto(body, draft.text || '', { startIndex: turnStart });
  injectCopyButtons(body);
  body.insertAdjacentHTML('beforeend', '<span class="cursor"></span>');
  if (isNearBottom()) scrollToBottom(false);
  return wrap;
}

function appendAssistantChunk(sess, text) {
  if (!text) return;
  const runtime = getSessionRuntime(sess);
  const draft = getAssistantDraft(sess);
  draft.text += text;
  draft.currentSegmentIndex = -1;
  runtime.currentTurnEl = null;
  if (!isActiveSession(sess)) return;
  prepareMessagesForContent();
  let wrap = getLiveAssistantWrap(sess);
  let body = wrap.querySelector('.assistant-response');
  if (!body) {
    body = document.createElement('div');
    body.className = 'assistant-response md';
    wrap.appendChild(body);
  }
  wrap.dataset.buf = draft.text;
  ensureAssistantTaskElapsed(wrap, draft.taskStartedAt || runtime.taskStartedAt);
  renderStructuredMarkdownInto(body, draft.text, { startIndex: assistantTurnStartIndex(sess) });
  body.insertAdjacentHTML('beforeend', '<span class="cursor"></span>');
  if (isNearBottom()) scrollToBottom(false);
}

function appendStreamChunk(sess, kind, text) {
  if (!text) return;
  // Group consecutive chunks of same kind into one turn (fold_turns style)
  const runtime = getSessionRuntime(sess);
  const draft = getAssistantDraft(sess);
  let seg = draft.segments[draft.currentSegmentIndex];
  if (!seg || seg.kind !== kind) {
    seg = { kind, text: '', collapsed: false };
    draft.segments.push(seg);
    draft.currentSegmentIndex = draft.segments.length - 1;
    runtime.currentTurnEl = null;
  }
  seg.text += text;
  if (!isActiveSession(sess)) return;
  let turn = runtime.currentTurnEl;
  const currentKind = turn?.dataset.kind;
  if (!turn || currentKind !== kind) {
    turn = createStreamingTurn(sess, kind);
    runtime.currentTurnEl = turn;
  }
  turn.dataset.buf = seg.text;
  const body = turn.querySelector('.turn-body');
  const { summary, remaining: cleanText } = stripLeadingMetaTags(seg.text);
  // Update the header turn-summary span (visible when collapsed)
  const summarySpan = turn.querySelector('.turn-summary');
  if (summarySpan && summary) {
    summarySpan.textContent = summary;
  }
  // Only render the clean body text (no summary-hint in body)
  body.innerHTML = renderMarkdown(cleanText) + '<span class="cursor"></span>';
  if (isNearBottom()) scrollToBottom(false);
}

function appendTurn(sess, kind, text, collapsed) {
  const draft = getAssistantDraft(sess);
  draft.segments.push({ kind, text, collapsed: !!collapsed });
  draft.currentSegmentIndex = -1;
  if (!isActiveSession(sess)) return;
  prepareMessagesForContent();
  const wrap = getLiveAssistantWrap(sess);
  wrap.appendChild(buildTurn(kind, text, collapsed, nextTurnIndexForWrap(wrap)));
  if (isNearBottom()) scrollToBottom(false);
}

function createStreamingTurn(sess, kind) {
  prepareMessagesForContent();
  const wrap = getLiveAssistantWrap(sess);
  const turn = document.createElement('div');
  turn.className = 'turn';
  turn.dataset.kind = kind;
  const displayKind = kind === 'agent_thought_chunk' ? 'thinking' : 'response';
  const turnIndex = nextTurnIndexForWrap(wrap);
  turn.innerHTML = `
    <div class="turn-header"><span class="turn-caret">▼</span><span class="turn-tag">${escapeHtml(turnHeaderLabel(turnIndex, displayKind))}</span><span class="turn-summary"></span></div>
    <div class="turn-body md"></div>`;
  turn.querySelector('.turn-header').addEventListener('click', () => turn.classList.toggle('collapsed'));
  // thinking turns collapsed by default once complete
  if (kind === 'agent_thought_chunk') turn.dataset.autoCollapse = '1';
  wrap.appendChild(turn);
  return turn;
}

function getCurrentAssistantWrap(sess) {
  if (!isActiveSession(sess)) return null;
  const last = messagesEl.lastElementChild;
  if (last?.classList?.contains('msg-assistant') && last.dataset.finalized !== '1') return last;
  return null;
}

function finalizeStreamingTurn(sess) {
  const runtime = getSessionRuntime(sess);
  const wrap = getCurrentAssistantWrap(sess);
  const liveAssistant = wrap?.querySelector('.assistant-response');
  if (liveAssistant) {
    renderStructuredMarkdownInto(liveAssistant, wrap.dataset.buf || '');
    injectCopyButtons(liveAssistant);
  }
  if (runtime.assistantDraft?.segments?.length) {
    for (const seg of runtime.assistantDraft.segments) {
      if (seg.kind === 'agent_thought_chunk') seg.collapsed = true;
    }
  }
  if (!runtime.currentTurnEl) return;
  const t = runtime.currentTurnEl;
  const body = t.querySelector('.turn-body');
  // Remove cursor, strip summary/think tags; set turn-summary in header
  if (body) {
    const { summary: extractedSummary, remaining: cleanBuf } = stripLeadingMetaTags(t.dataset.buf || '');
    body.innerHTML = renderMarkdown(cleanBuf);
    // Set the turn-summary span in the header for collapsed display
    const summaryEl = t.querySelector('.turn-summary');
    if (summaryEl) {
      const kind = t.dataset.kind || 'response';
      summaryEl.textContent = extractedSummary || summarizeStructuredBlock(kind, cleanBuf);
    }
  }
  if (t.dataset.autoCollapse === '1') t.classList.add('collapsed');
  const idx = runtime.assistantDraft?.currentSegmentIndex;
  if (Number.isInteger(idx) && runtime.assistantDraft?.segments?.[idx]) {
    runtime.assistantDraft.segments[idx].collapsed = t.classList.contains('collapsed');
  }
  runtime.currentTurnEl = null;
}

function flushPendingFormalAssistant(sess) {
  const runtime = sess ? getSessionRuntime(sess) : null;
  const pending = runtime?.pendingFormalAssistantMessages || [];
  if (!pending.length) return;
  runtime.pendingFormalAssistantMessages = [];
  let appended = false;
  for (const entry of pending) {
    const msg = entry.message || entry;
    if (!msg || msg.role !== 'assistant') continue;
    const id = Number(msg.id || 0);
    const existing = id ? sess.messages.find((m) => m.role === 'assistant' && Number(m.id || 0) === id) : null;
    if (existing) {
      if (msg.content) existing.content = msg.content;
      if (msg.segments) existing.segments = msg.segments;
      continue;
    }
    if (!msg.content && !(msg.segments && msg.segments.length)) continue;
    sess.messages.push({ ...msg, finalized: true });
    appended = true;
  }
  if (appended && isActiveSession(sess)) renderMessages();
}

function finalizeAssistantReply(sess) {
  const endedAt = getNowMs();
  finalizeStreamingTurn(sess);
  // Remove any residual blinking cursors (e.g. after RPC timeout)
  messagesEl.querySelectorAll('.cursor').forEach(el => el.remove());
  const runtime = getSessionRuntime(sess);
  const draft = runtime.assistantDraft;
  const wrap = getCurrentAssistantWrap(sess);
  let renderedMessageCount = 0;

  let completedTurnToken = 0;
  if (draft && sess && !draft.finalized) {
    const draftToken = Number(draft.turnToken || ensureActiveTurn(runtime));
    completedTurnToken = draftToken;
    const formalMessages = runtime.pendingFormalAssistantMessages || [];
    let formalIndex = formalMessages.findIndex((entry) => (
      formalEntryMatchesDraft(entry, draft, draftToken, runtime)
    ));
    if (
      formalIndex === -1
      && formalMessages.length
      && !String(draft.text || '').trim()
      && !(draft.segments || []).some((seg) => seg.kind !== 'LLM_RUNNING' && String(seg.text || '').trim())
    ) {
      // The draft never received streamed text (restart/resync drift): bind it
      // to the newest formal message instead of finalizing an empty bubble.
      // A draft that already has content must keep its own binding.
      formalIndex = formalMessages.length - 1;
    }
    if (formalIndex !== -1) {
      const entry = formalMessages.splice(formalIndex, 1)[0];
      const formal = entry.message || entry;
      draft.primaryFormalId = Number(formal.id || 0);
      draft.bridgeMessageId = formal.id;
      if (formal.content) draft.text = formal.content;
    }

    draft.finalized = true;
    draft.taskEndedAt = endedAt;
    if (draft.text) {
      draft.text = draft.text.replace(/\n*`{5}\n*\[Info\] Final response to user\.\n*`{5}\s*$/, '');
    }
    if (draft.segments?.length) {
      const last = draft.segments[draft.segments.length - 1];
      if (last && last.text) {
        last.text = last.text.replace(/\n*`{5}\n*\[Info\] Final response to user\.\n*`{5}\s*$/, '');
      }
    }
    const msg = {
      role: 'assistant',
      finalized: true,
      taskEndedAt: endedAt,
      turnToken: draftToken,
    };
    if (draft.bridgeMessageId) msg.id = Number(draft.bridgeMessageId);
    if (draft.taskStartedAt) msg.taskStartedAt = Number(draft.taskStartedAt);
    if (draft.text) msg.content = draft.text;
    if (draft.segments?.length) msg.segments = draft.segments.map((seg) => ({
      kind: seg.kind,
      text: seg.text || '',
      collapsed: !!seg.collapsed
    }));
    const hasPlainText = !!(msg.content && msg.content.trim());
    const hasTurnContent = (msg.segments || []).some(
      (seg) => seg.kind !== 'LLM_RUNNING' && String(seg.text || '').trim(),
    );
    if (hasPlainText || hasTurnContent) {
      sess.messages.push(msg);
      renderedMessageCount += 1;
      const finalizedBridgeMessageId = Number(msg.id || 0);
      if (Number.isInteger(finalizedBridgeMessageId) && finalizedBridgeMessageId > 0) {
        runtime.seenBridgeMessageIds.add(finalizedBridgeMessageId);
      } else {
        runtime.pendingAssistantMessages.push({
          message: msg,
          turnToken: draftToken,
          userMessageId: Number(draft.userMessageId || runtime.activePromptUserId || 0),
        });
      }
    }
    runtime.assistantDraft = null;
    runtime.activeTurnToken = 0;
  }

  const formalTurnToken = completedTurnToken || Number(runtime.activeTurnToken || 0);
  const remainingFormal = [];
  for (const entry of runtime.pendingFormalAssistantMessages || []) {
    const candidate = entry.message || entry;
    const entryTurnToken = Number(entry.turnToken || formalTurnToken);
    const matchesCompletedDraft = !draft || formalEntryMatchesDraft(entry, draft, formalTurnToken, runtime, true);
    if (formalTurnToken && entryTurnToken === formalTurnToken && matchesCompletedDraft) {
      if (!sess.messages.some((message) => Number(message.id || 0) === Number(candidate.id || 0))) {
        candidate.finalized = true;
        sess.messages.push(candidate);
        runtime.seenBridgeMessageIds.add(Number(candidate.id || 0));
        renderedMessageCount += 1;
      }
    } else {
      remainingFormal.push(entry);
    }
  }
  runtime.pendingFormalAssistantMessages = remainingFormal;
  if (!completedTurnToken && renderedMessageCount) runtime.activeTurnToken = 0;

  if (wrap) {
    wrap.dataset.finalized = '1';
    wrap.dataset.taskEndedAt = String(endedAt);
    ensureAssistantTaskElapsed(wrap, wrap.dataset.taskStartedAt || runtime.taskStartedAt || draft?.taskStartedAt, endedAt);
    renderMessages();
  } else if (renderedMessageCount && isActiveSession(sess)) {
    renderMessages();
  } else if (!isActiveSession(sess)) {
    // Session finished in background — its DOM cache is stale, discard it
    // so that switching to it will do a full re-render from sess.messages
    _domCache.delete(sess.id);
  }
  stopTaskTimer(sess);
}

// ─── Sending prompts ─────────────────────────────────────────────────────
function normalizeBridgeMessage(msg) {
  return {
    id: Number(msg.id || 0),
    role: msg.role || 'system',
    content: msg.display_content ?? msg.content ?? '',
    queueId: msg.queue_id || '',
    kind: msg.kind || '',
    candidates: Array.isArray(msg.candidates) ? msg.candidates.map(String) : [],
    image_ids: msg.image_ids || [],
    file_ids: msg.file_ids || [],
    file_names: msg.file_names || [],
    segments: msg.segments,
  };
}

function upsertPolledMessage(sess, raw, { partial = false } = {}) {
  if (!sess || !raw) return;
  const msg = normalizeBridgeMessage(raw);
  if (!msg.id) return;
  const runtime = getSessionRuntime(sess);
  if (!runtime.seenBridgeMessageIds) runtime.seenBridgeMessageIds = new Set();
  if (!runtime.pendingAssistantMessages) runtime.pendingAssistantMessages = [];
  if (!runtime.pendingFormalAssistantMessages) runtime.pendingFormalAssistantMessages = [];
  if (msg.queueId) {
    runtime.activatedQueueIds.add(msg.queueId);
    runtime.queuedPromptIds.delete(msg.queueId);
    if (runtime.busy) setBusy(true, 'Thinking…', sess);
  }

  if (partial && msg.role === 'assistant') {
    const draft = getAssistantDraft(sess);
    const changed = draft.bridgeMessageId !== msg.id || draft.text !== (msg.content || '');
    draft.bridgeMessageId = msg.id;
    draft.text = msg.content || '';
    draft.currentSegmentIndex = -1;
    draft.finalized = false;
    if (changed && isActiveSession(sess)) renderAssistantDraftInPlace(sess, draft);
    return;
  }

  const draft = runtime.assistantDraft;
  if (
    msg.role === 'assistant'
    && draft
    && !draft.finalized
    && Number(draft.bridgeMessageId || 0) === msg.id
  ) {
    draft.bridgeMessageId = msg.id;
    runtime.lastPolledMessageId = Math.max(Number(runtime.lastPolledMessageId || 0), msg.id);
    if (msg.content) draft.text = msg.content;
    finalizeAssistantReply(sess);
    return;
  }

  const pendingIndex = runtime.pendingAssistantMessages.findIndex((entry) => (
    msg.role === 'assistant' && pendingEntryMatches(entry, msg.id, runtime)
  ));
  if (pendingIndex !== -1) {
    const entry = runtime.pendingAssistantMessages.splice(pendingIndex, 1)[0];
    const pending = entry.message;
    pending.id = msg.id;
    if (msg.content) pending.content = msg.content;
    if (msg.segments) pending.segments = msg.segments;
    runtime.seenBridgeMessageIds.add(msg.id);
    runtime.lastPolledMessageId = Math.max(Number(runtime.lastPolledMessageId || 0), msg.id);
    if (isActiveSession(sess)) renderMessages();
    return;
  }

  if (
    msg.role === 'assistant'
    && draft
    && !draft.finalized
    && !Number(draft.bridgeMessageId || 0)
    && !runtime.busy
    && !runtime.pendingAssistantMessages.some((entry) => pendingEntryMatches(entry, msg.id, runtime))
  ) {
    draft.bridgeMessageId = msg.id;
    runtime.lastPolledMessageId = Math.max(Number(runtime.lastPolledMessageId || 0), msg.id);
    if (msg.content) draft.text = msg.content;
    finalizeAssistantReply(sess);
    return;
  }

  const activeToken = ensureActiveTurn(runtime);
  const queuedIndex = runtime.pendingFormalAssistantMessages.findIndex((entry) => {
    const candidate = entry.message || entry;
    return Number(candidate.id || 0) === msg.id && Number(entry.turnToken || activeToken) === activeToken;
  });
  if (queuedIndex !== -1) {
    const queued = runtime.pendingFormalAssistantMessages[queuedIndex].message || runtime.pendingFormalAssistantMessages[queuedIndex];
    if (msg.content) queued.content = msg.content;
    if (msg.segments) queued.segments = msg.segments;
    return;
  }

  if (msg.role === 'assistant' && runtime.busy && !runtime.seenBridgeMessageIds.has(msg.id)) {
    runtime.pendingFormalAssistantMessages.push({
      message: msg,
      turnToken: activeToken,
      userMessageId: Number(runtime.activePromptUserId || 0),
    });
    runtime.seenBridgeMessageIds.add(msg.id);
    runtime.lastPolledMessageId = Math.max(Number(runtime.lastPolledMessageId || 0), msg.id);
    return;
  }

  if (runtime.seenBridgeMessageIds.has(msg.id)) {
    runtime.lastPolledMessageId = Math.max(Number(runtime.lastPolledMessageId || 0), msg.id);
    const finalized = msg.role === 'assistant' && [...sess.messages].reverse().find((candidate) => (
      candidate.role === 'assistant' && candidate.finalized && Number(candidate.id || 0) === msg.id
    ));
    if (finalized && msg.content && finalized.content !== msg.content) {
      finalized.content = msg.content;
      if (msg.segments) finalized.segments = msg.segments;
      if (isActiveSession(sess)) renderMessages();
    }
    return;
  }

  const currentDraft = runtime.assistantDraft;
  if (currentDraft && !currentDraft.finalized) {
    if (msg.role === 'system') {
      clearAssistantDraft(sess);
    } else if (msg.role === 'error') {
      clearAssistantDraft(sess);
    }
  }
  if (msg.role === 'user' && msg.queueId) {
    if (runtime.assistantDraft && !runtime.assistantDraft.finalized) {
      const lastMessage = sess.messages[sess.messages.length - 1];
      if (lastMessage?.role === 'error') clearAssistantDraft(sess);
      else finalizeAssistantReply(sess);
    }
    beginAssistantTurn(runtime);
    runtime.activePromptUserId = msg.id;
    startTaskTimer(sess);
  }

  runtime.seenBridgeMessageIds.add(msg.id);
  runtime.lastPolledMessageId = Math.max(Number(runtime.lastPolledMessageId || 0), msg.id);
  sess.messages.push(msg);
  if (isActiveSession(sess)) renderMessage(msg);
}
function clearAssistantDraft(sess) {
  const runtime = sess ? getSessionRuntime(sess) : null;
  if (!runtime) return;
  stopTaskTimer(sess);
  runtime.assistantDraft = null;
  runtime.currentTurnEl = null;
  runtime.activeTurnToken = 0;
  runtime.activePromptUserId = 0;
  if (isActiveSession(sess)) renderMessages();
}

async function retrySessionPolling(sess) {
  const runtime = getSessionRuntime(sess);
  runtime.forcePollOnce = true;
  setBusy(true, '正在重新连接…', sess);
  await pollSessionMessages(sess);
}

// Reload one session's authoritative transcript. Incremental id bookkeeping
// can skip the terminal assistant message (a streamed partial already advanced
// lastPolledMessageId), which used to leave an empty bubble and hide the answer.
async function refreshSessionFromBridge(sess) {
  if (!sess) return;
  const res = await window.zeroAgent
    .rpc('session/poll', { sessionId: sess.bridgeSessionId || sess.id, afterId: 0, limit: 9999 })
    .catch(() => null);
  const result = res?.result || res || {};
  if (!Array.isArray(result.messages)) return;
  sess.messages = result.messages;
  if (Array.isArray(result.pendingTurns)) sess.pendingTurns = result.pendingTurns;
  if (result.tokenUsage) sess.tokenUsage = mergeTokenUsage(sess.tokenUsage, result.tokenUsage);
  const runtime = getSessionRuntime(sess);
  runtime.seenBridgeMessageIds = new Set(
    result.messages.filter((m) => m.id).map((m) => Number(m.id)),
  );
  runtime.lastPolledMessageId = Math.max(0, ...result.messages.map((m) => Number(m.id) || 0));
  runtime.assistantDraft = null;
  runtime.pendingFormalAssistantMessages = [];
  runtime.pendingAssistantMessages = [];
  runtime.busy = result.status === 'running';
  if (!runtime.busy) stopTaskTimer(sess);
  if (isActiveSession(sess)) {
    renderMessages();
    updateModelStatus();
  }
}

async function pollSessionMessages(sess) {
  if (!sess) return;
  const runtime = getSessionRuntime(sess);
  if (runtime.polling) return;
  runtime.polling = true;
  try {
    while (runtime.busy || runtime.forcePollOnce) {
      runtime.forcePollOnce = false;
      const res = await window.zeroAgent.pollSession(sess.bridgeSessionId || sess.id, runtime.lastPolledMessageId || 0);
      if (res?.error) throw new Error(res.error.message || res.error);
      const result = res.result || res;
      for (const msg of (result.messages || [])) upsertPolledMessage(sess, msg, { partial: false });
      if (Array.isArray(result.pendingTurns)) sess.pendingTurns = result.pendingTurns;
      if (isActiveSession(sess)) renderQueuedPrompts(sess);
      if (result.partial) upsertPolledMessage(sess, result.partial, { partial: true });
      const busy = result.status === 'running' || !!result.partial;
      setBusy(busy, busy ? 'Thinking…' : null, sess);
      if (!busy) {
        stopTaskTimer(sess);
        finalizeAssistantReply(sess);
        flushPendingFormalAssistant(sess);
        await refreshSessionFromBridge(sess);
        break;
      }
      await new Promise(resolve => setTimeout(resolve, 500));
    }
  } catch (e) {
    const displayError = formatRequestError(e, '会话轮询');
    addDiagnostic('error', 'Polling failed', e);
    clearAssistantDraft(sess);
    setBusy(false, null, sess);
    showError(displayError, '重新连接', () => retrySessionPolling(sess));
  } finally {
    runtime.polling = false;
  }
}

function isImageAttachment(attachment) {
  const type = String(attachment?.type || '');
  const dataUrl = String(attachment?.dataUrl || '');
  return type.startsWith('image/') || dataUrl.startsWith('data:image/');
}

async function sendPrompt(text, attachments = [], options = {}) {
  if (!state.bridgeReady) {
    showError('ZeroAgent 服务尚未连接，请检查 bridge 是否运行。', '重启服务', () => restartBridge());
    return;
  }
  if (!state.activeId) {
    await newSession();
    if (!state.activeId) return;
  }
  const sess = state.sessions.get(state.activeId);
  const runtime = getSessionRuntime(sess);
  const wasBusy = runtime.busy;

  const images = attachments.filter(isImageAttachment);
  const files = attachments.filter((attachment) => !isImageAttachment(attachment));
  const imageIds = images.map(img => {
    try { sessionStorage.setItem('img:' + img.id, img.dataUrl); } catch(e) { /* quota */ }
    return img.id;
  });
  const fileIds = files.map(file => {
    try { sessionStorage.setItem('file-name:' + file.id, file.name || 'Attached file'); } catch(e) { /* quota */ }
    return file.id;
  });
  const fileNames = files.map(file => file.name || 'Attached file');

  const displayText = options.displayText || text;
  const request = {
    sessionId: '',
    prompt: text,
    displayText,
    images: images.map(img => ({id: img.id, dataUrl: img.dataUrl, type: img.type || ''})),
    files: files.map(file => ({
      id: file.id,
      name: file.name || 'Attached file',
      dataUrl: file.dataUrl,
      type: file.type || 'application/octet-stream',
    })),
    llmNo: sess.config.llmNo
  };
  let earlyResult = null;
  if (wasBusy) {
    try {
      request.sessionId = await ensureBridgeSession(sess);
      earlyResult = await window.zeroAgent.rpc('session/prompt', request);
      const payload = earlyResult?.result || earlyResult || {};
      if (payload.queued) {
        const queueId = String(payload.queueId || payload.queue_id || '');
        if (queueId) {
          if (runtime.cancelledQueueIds.has(queueId)) runtime.cancelledQueueIds.delete(queueId);
          else if (!runtime.activatedQueueIds.has(queueId)) runtime.queuedPromptIds.add(queueId);
        }
        setBusy(true, 'Thinking…', sess);
        return;
      }
    } catch (e) {
      const displayError = formatRequestError(e, '模型请求');
      addDiagnostic('error', 'Queued prompt failed', e);
      if (state.activeId === sess.id && !inputEl.value.trim() && pendingAttachments.length === 0) {
        inputEl.value = text;
        pendingAttachments.push(...attachments);
        renderAttachmentPreviews();
        updateSendButton();
      }
      showError(displayError, '检查会话状态', () => retrySessionPolling(sess));
      return;
    }
  }

  beginAssistantTurn(runtime);
  const promptTurnToken = runtime.activeTurnToken;
  const localUserMsg = { role: 'user', content: displayText, image_ids: imageIds, file_ids: fileIds, file_names: fileNames };
  sess.messages.push(localUserMsg);
  renderMessage(localUserMsg);
  startTaskTimer(sess);
  if (sess.untitled || isUntitledSessionTitle(sess.title)) {
    sess.title = displayText.trim().slice(0, 40) + (displayText.trim().length > 40 ? '…' : '');
    sess.untitled = false;
    setSessionTitle(sess.title);
    renderSessionList();
  }

  setBusy(true, 'Thinking…', sess);
  try {
    if (!request.sessionId) request.sessionId = await ensureBridgeSession(sess);
    const res = earlyResult || await window.zeroAgent.rpc('session/prompt', request);
    const payload = res?.result || res || {};
    const acceptedUserId = Number(payload.userMessageId || 0);
    if (acceptedUserId) {
      for (const entry of runtime.pendingAssistantMessages) {
        const entryTurnToken = Number(entry.turnToken || 0);
        if (entryTurnToken === Number(promptTurnToken) && !entry.userMessageId) {
          entry.userMessageId = acceptedUserId;
        } else if (entryTurnToken < Number(promptTurnToken) && !entry.nextUserMessageId) {
          entry.nextUserMessageId = acceptedUserId;
        }
      }
      const promptIsCurrent = Number(runtime.activeTurnToken || 0) === Number(promptTurnToken)
        || (!Number(runtime.activeTurnToken || 0) && Number(runtime.turnSequence || 0) === Number(promptTurnToken));
      if (promptIsCurrent) {
        runtime.activePromptUserId = acceptedUserId;
        if (runtime.assistantDraft?.turnToken === promptTurnToken) {
          runtime.assistantDraft.userMessageId = acceptedUserId;
        }
      }
      reconcilePendingFormalMessages(sess);
      if (!runtime.seenBridgeMessageIds) runtime.seenBridgeMessageIds = new Set();
      runtime.seenBridgeMessageIds.add(acceptedUserId);
      runtime.lastPolledMessageId = Math.max(Number(runtime.lastPolledMessageId || 0), acceptedUserId);
    }
    runtime.forcePollOnce = true;
    pollSessionMessages(sess);
  } catch (e) {
    const displayError = formatRequestError(e, '模型请求');
    addDiagnostic('error', 'Prompt failed', e);
    clearAssistantDraft(sess);
    sess.messages.push({ role: 'error', content: displayError });
    if (isActiveSession(sess)) renderMessage({ role: 'error', content: displayError });
    setBusy(false, null, sess);
    showError(displayError, '检查会话状态', () => retrySessionPolling(sess));
  }
}
async function cancelPrompt() {
  const sess = state.sessions.get(state.activeId);
  const runtime = sess ? getSessionRuntime(sess) : null;
  if (!runtime?.busy) return false;
  try {
    const res = await window.zeroAgent.rpc('session/cancel', { sessionId: sess?.bridgeSessionId || state.activeId });
    if (res.error) throw new Error(res.error.message || res.error);
    const payload = res?.result || res || {};
    const cancelledIds = new Set((payload.cancelledQueueIds || []).map(String));
    for (const id of cancelledIds) {
      runtime.cancelledQueueIds.add(id);
      runtime.queuedPromptIds.delete(id);
    }
    if (Array.isArray(sess?.pendingTurns)) {
      sess.pendingTurns = sess.pendingTurns.filter((item) => !cancelledIds.has(String(item.queueId || '')));
    }
    stopTaskTimer(sess);
    if (runtime.assistantDraft) clearAssistantDraft(sess);
    setBusy(false, null, sess);
    await refreshSessionFromBridge(sess);
    return true;
  } catch (e) {
    showSystem('Stop failed: ' + (e.message || e));
    return false;
  }
}

// ─── Slash commands ──────────────────────────────────────────────────────
const LOCAL_SLASH_COMMANDS = [
  { cmd: '/help', argHint: '', description: '显示可用命令' },
  { cmd: '/new', argHint: '', description: '新建会话' },
  { cmd: '/clear', argHint: '', description: '清空当前会话显示' },
  { cmd: '/stop', argHint: '', description: '取消当前请求' },
  { cmd: '/restart', argHint: '', description: '热重启内核（自动续跑）' },
  { cmd: '/settings', argHint: '', description: '打开设置' },
  { cmd: '/model', argHint: '', description: '选择模型' },
  { cmd: '/theme', argHint: 'light|dark|auto', description: '切换主题' },
  { cmd: '/cwd', argHint: '[path]', description: '显示当前目录或在指定目录新建会话' },
  { cmd: '/plan', argHint: '[task]', description: '创建并运行一个可验证的计划流程' },
];

let commandPaletteIndex = 0;
let commandPaletteItems = [];

async function getSlashCommandRows() {
  try {
    const result = await window.zeroAgent.getSlashCommands();
    const commands = Array.isArray(result?.commands) ? result.commands : [];
    state.slashCommands = commands;
    return commands;
  } catch (err) {
    addDiagnostic('warn', 'Failed to load slash commands', err);
    return state.slashCommands || [];
  }
}

function mergeSlashCommands(bridgeCommands = state.slashCommands || []) {
  const seen = new Set();
  return [...LOCAL_SLASH_COMMANDS, ...bridgeCommands].filter((entry) => {
    const cmd = entry.cmd || '';
    if (!cmd || seen.has(cmd)) return false;
    seen.add(cmd);
    return true;
  });
}

async function getAllSlashCommands() {
  const bridgeCommands = await getSlashCommandRows();
  return mergeSlashCommands(bridgeCommands);
}

async function showHelp() {
  const rows = await getAllSlashCommands();
  showSystem([
    'Available commands:',
    ...rows.map((entry) => {
      const hint = entry.argHint ? ` ${entry.argHint}` : '';
      const left = `${entry.cmd}${hint}`.padEnd(18, ' ');
      return `  ${left} ${entry.description || ''}`.trimEnd();
    }),
  ].join('\n'));
}

function closeCommandPalette() {
  commandPaletteItems = [];
  commandPaletteIndex = 0;
  if (commandPaletteEl) {
    commandPaletteEl.classList.add('hidden');
    commandPaletteEl.textContent = '';
  }
}

function renderCommandPalette(items) {
  if (!commandPaletteEl) return;
  commandPaletteEl.textContent = '';
  commandPaletteItems = items;
  commandPaletteIndex = Math.max(0, Math.min(commandPaletteIndex, items.length - 1));
  if (!items.length) {
    closeCommandPalette();
    return;
  }
  for (const [idx, entry] of items.entries()) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'command-item' + (idx === commandPaletteIndex ? ' active' : '');
    btn.setAttribute('role', 'option');
    btn.setAttribute('aria-selected', idx === commandPaletteIndex ? 'true' : 'false');
    const hint = entry.argHint ? ` ${entry.argHint}` : '';
    btn.innerHTML = `<span class="command-name"></span><span class="command-desc"></span>`;
    btn.querySelector('.command-name').textContent = `${entry.cmd}${hint}`;
    btn.querySelector('.command-desc').textContent = entry.description || '';
    btn.addEventListener('mousedown', (e) => {
      e.preventDefault();
      if (applyCommandSuggestion(entry)) submitInput();
    });
    commandPaletteEl.appendChild(btn);
  }
  commandPaletteEl.classList.remove('hidden');
}

async function updateCommandPalette() {
  const value = inputEl.value;
  const cursor = inputEl.selectionStart ?? value.length;
  const beforeCursor = value.slice(0, cursor);
  const match = beforeCursor.match(/^\/[^\s]*$/);
  if (!match) {
    closeCommandPalette();
    return;
  }
  const query = match[0].toLowerCase();
  const commands = await getAllSlashCommands();
  const items = commands
    .filter((entry) => String(entry.cmd || '').toLowerCase().startsWith(query));
  renderCommandPalette(items);
}

function applyCommandSuggestion(entry) {
  if (!entry?.cmd) return false;
  const takesArg = !!entry.argHint;
  const hint = takesArg ? ' ' : '';
  inputEl.value = `${entry.cmd}${hint}`;
  inputEl.focus();
  inputEl.selectionStart = inputEl.selectionEnd = inputEl.value.length;
  inputEl.style.height = 'auto';
  inputEl.style.height = Math.min(inputEl.scrollHeight, 200) + 'px';
  updateSendButton();
  closeCommandPalette();
  // Commands that take an argument keep the cursor in the input so the user
  // can type it; only genuinely no-argument commands submit immediately.
  return !takesArg;
}

function moveCommandPalette(delta) {
  if (!commandPaletteItems.length) return;
  commandPaletteIndex = (commandPaletteIndex + delta + commandPaletteItems.length) % commandPaletteItems.length;
  renderCommandPalette(commandPaletteItems);
}

function formatResumeSessions(sessions) {
  if (!Array.isArray(sessions) || sessions.length === 0) {
    return '没有可恢复的历史会话。';
  }
  return [
    `最近 ${sessions.length} 个可恢复会话（输入 /resume N 恢复；/continue 继续上一个会话）：`,
    '',
    ...sessions.map((sess) => {
      const preview = String(sess.preview || '（无法预览）').replace(/\s+/g, ' ').slice(0, 80);
      return `${sess.index}. ${sess.name} · ${sess.rounds} 轮 · ${preview}`;
    }),
  ].join('\n');
}

async function restoreResumeIndex(index, commandName) {
  if (!Number.isInteger(index) || index <= 0) {
    showSystem(commandName === 'continue' ? 'Usage: /continue' : 'Usage: /resume N');
    return;
  }
  const sess = state.sessions.get(state.activeId);
  if (!sess) {
    showSystem('No active session.');
    return;
  }
  const result = await window.zeroAgent.resumeSession(await ensureBridgeSession(sess), index);
  if (!result?.ok) {
    showSystem(result?.error || 'Resume failed.');
    return;
  }
  sess.messages = Array.isArray(result.messages) ? result.messages : [];
  if (result.session?.title) sess.title = result.session.title;
  mergePlanMetadata(sess, result.session);
  const runtime = getSessionRuntime(sess);
  runtime.seenBridgeMessageIds = new Set();
  runtime.lastPolledMessageId = 0;
  for (const msg of sess.messages) {
    if (msg.id) {
      runtime.seenBridgeMessageIds.add(Number(msg.id));
      runtime.lastPolledMessageId = Math.max(runtime.lastPolledMessageId, Number(msg.id));
    }
  }
  renderSessionList();
  renderMessages();
  // The backend already appended the restore summary as a system message;
  // showing it again here duplicated the same notice twice.
  addDiagnostic('info', 'Session restored', result.message || `Restored session #${index}.`);
}

async function handleResumeCommand(arg) {
  const indexText = (arg || '').trim();
  if (!indexText) {
    const result = await window.zeroAgent.listResumeSessions(10);
    showSystem(formatResumeSessions(result?.sessions || []));
    return;
  }
  const index = Number.parseInt(indexText, 10);
  await restoreResumeIndex(index, 'resume');
}

async function handleContinueCommand(arg) {
  const indexText = (arg || '').trim();
  const index = indexText ? Number.parseInt(indexText, 10) : 1;
  await restoreResumeIndex(index, 'continue');
}

function formatSchedulerStatus(data) {
  if (!data?.ok) return data?.error || 'Scheduler status unavailable.';
  const tasks = Array.isArray(data.tasks) ? data.tasks : [];
  const waiting = Array.isArray(data.waiting) ? data.waiting : [];
  const lines = [
    `Scheduler: ${data.running ? `running${data.pid ? ` (pid ${data.pid})` : ''}` : 'stopped'}`,
    '',
  ];
  if (!tasks.length) {
    lines.push('No scheduled tasks found in sche_tasks/*.json.');
  } else {
    lines.push('Scheduled tasks:');
    for (const task of tasks) {
      const state = task.enabled ? 'enabled' : 'disabled';
      const schedule = task.schedule || 'no schedule';
      lines.push(`- ${task.name}: ${state}, ${schedule}`);
      if (!task.run_id && !task.status) continue;
      const details = [];
      if (task.run_id) details.push(`run=${task.run_id}`);
      if (task.status) details.push(`execution=${task.status}`);
      if (task.verification) details.push(`verification=${task.verification}`);
      if (task.delivery_status) {
        details.push(`delivery=${task.delivery_status}`, `attempts=${task.delivery_attempts ?? 0}`);
        if (task.target) details.push(`target=${task.target}`);
        if (task.receipt_id) details.push(`receipt=${task.receipt_id}`);
        if (task.delivery_status === 'retry' && task.next_delivery_at > 0) {
          details.push(`next retry=${new Date(task.next_delivery_at * 1000).toISOString()}`);
        }
        if (task.delivery_error) details.push(`error=${task.delivery_error}`);
      }
      lines.push(`  ${details.join('  ')}`);
      if (task.delivery_status === 'unknown' && task.run_id && Number.isSafeInteger(task.delivery_attempts)) {
        lines.push(`  Check the destination manually, then /scheduler resolve ${task.delivery_attempts} ${task.run_id} sent|unsent. ` +
          'Use unsent only if you confirmed non-delivery; it allows a retry.');
      }
    }
  }
  if (waiting.length) {
    lines.push('', 'Waiting for reply:');
    for (const item of waiting) {
      const queued = item.pending_reply ? ' (reply queued)' : '';
      lines.push(
        `- ${item.name} run=${item.run_id || '?'} wait=${item.wait_id || '?'} ` +
        `[${item.kind}]${queued}: ${item.question || ''}`,
      );
    }
  }
  lines.push('', 'Commands: /scheduler start | /scheduler reply <run-id-or-wait-id> <answer>',
    '/scheduler runs [task] | /scheduler resolve <attempt> <run_id> sent|unsent (unknown deliveries only)');
  return lines.join('\n');
}

async function handleSchedulerCommand(arg) {
  const raw = (arg || '').trim();
  if (!raw || raw.toLowerCase() === 'status') {
    const status = await window.zeroAgent.rpc('scheduler/status', {});
    showSystem(formatSchedulerStatus(status));
    return;
  }
  if (/^(runs|resolve)(?:\s|$)/i.test(raw)) {
    try {
      const result = await window.zeroAgent.resolveSlash('/scheduler', raw);
      showSystem(result.message || result.error);
    } catch (err) {
      showSystem(`Scheduler: ${err.message || err}`);
    }
    return;
  }
  const replyMatch = raw.match(/^reply\s+(\S+)\s+([\s\S]+)$/i);
  if (replyMatch) {
    const result = await window.zeroAgent.rpc('scheduler/reply', {
      wait_id: replyMatch[1],
      answer: replyMatch[2].trim(),
    });
    showSystem(result?.message || result?.error || 'Scheduler reply requested.');
    const status = await window.zeroAgent.rpc('scheduler/status', {});
    showSystem(formatSchedulerStatus(status));
    return;
  }
  const action = raw.toLowerCase();
  if (action === 'start') {
    const result = await window.zeroAgent.rpc('scheduler/start', {});
    showSystem(result?.message || result?.error || 'Scheduler start requested.');
    const status = await window.zeroAgent.rpc('scheduler/status', {});
    showSystem(formatSchedulerStatus(status));
    return;
  }
  showSystem('Usage: /scheduler | /scheduler start | /scheduler reply <run-id-or-wait-id> <answer>\n' +
    '/scheduler runs [task] | /scheduler resolve <attempt> <run_id> sent|unsent\n' +
    'For unknown deliveries, check the destination first. Only unsent allows a retry.');
}

async function handleSlash(cmd) {
  const [, name, rest = ''] = cmd.trim().slice(1).match(/^(\S*)(?:\s+([\s\S]*))?$/);
  const arg = name === 'scheduler' ? rest : rest.replace(/\s+/g, ' ');
  const sess = state.sessions.get(state.activeId);

  switch (name) {
    case 'help':
      await showHelp();
      break;
    case 'new':
      await newSession();
      break;
    case 'clear':
      if (sess) { sess.messages = []; renderMessages(); }
      break;
    case 'stop':
      if (await cancelPrompt()) showSystem('Stop requested.');
      break;
    case 'restart':
      await restartBridge({ restartBackend: true });
      break;
    case 'settings':
      showSystem('/settings has been removed. Use /llm to switch models or edit config.yaml directly.');
      break;
    case 'model':
    case 'llm':
      openModelPicker();
      break;
    case 'theme':
      if (['light', 'dark', 'auto'].includes(arg)) {
        const cfg = getActiveConfig();
        cfg.theme = arg;
        applyTheme();
        await window.zeroAgent.saveConfig(cfg);
        showSystem(`Theme → ${arg}`);
      } else {
        showSystem('Usage: /theme light|dark|auto');
      }
      break;
    case 'cwd':
      if (!arg) {
        const cwd = sess?.cwd || await getCwd();
        showSystem(`cwd: ${cwd}`);
      } else {
        showSystem(`Creating new session in ${arg}…`);
        // Need a new session for different cwd
        const res = await window.zeroAgent.rpc('session/new', { cwd: arg, mcp_servers: [] });
        if (res.error) showSystem('Failed: ' + (res.error.message || res.error));
        else {
          const bridgeSessionId = res.sessionId;
          const localSessionId = `local-${Date.now()}-${Math.random().toString(16).slice(2)}`;
          const ns = createLocalSession(localSessionId, arg.split('/').pop() || arg, bridgeSessionId);
          ns.cwd = arg;
          setActiveSession(localSessionId);
        }
      }
      break;
    case 'resume':
      await handleResumeCommand(arg);
      break;
    case 'continue':
      await handleContinueCommand(arg);
      break;
    case 'scheduler':
      await handleSchedulerCommand(arg);
      break;
    case 'plan':
      if (!arg) {
        showSystem('Usage: /plan <task>');
        break;
      }
      await handlePlanCommand(arg);
      break;
    default:
      await runAgentSlash(`/${name}`, arg, cmd.trim());
  }
}

async function runAgentSlash(command, args = '', displayText = null) {
  if (getActiveSessionRuntime()?.busy) {
    showSystem('Agent is still responding. Press Esc or Stop before starting a mode.');
    return;
  }
  try {
    const result = await window.zeroAgent.resolveSlash(command, args);
    if (!result?.ok || !result.prompt) {
      showSystem(result?.error || `Unknown command: ${command}. Try /help.`);
      return;
    }
    await sendPrompt(result.prompt, [], { displayText: displayText || `${command}${args ? ' ' + args : ''}` });
  } catch (err) {
    showSystem(`Command failed: ${err.message || err}`);
  }
}

function showSystem(text) {
  const msg = { role: 'system', content: text };
  const sess = state.sessions.get(state.activeId);
  if (sess) sess.messages.push(msg);
  renderMessage(msg);
  return msg;
}

// ─── Plan command ─────────────────────────────────────────────────────────
const PLAN_STATUS_TEXT = {
  inactive: '未开始',
  planning: '规划中',
  ready: '待执行',
  executing: '执行中',
  failed: '失败',
  cancelled: '已取消',
};
const planStartPromises = new Map();   // localSessionId -> in-flight startPlan Promise
const planExecutePromises = new Map(); // localSessionId -> in-flight executePlan Promise


function planStatusText(status) {
  return PLAN_STATUS_TEXT[status] || String(status || '');
}

function normalizePlanEntries(entries) {
  return (Array.isArray(entries) ? entries : []).map((entry) => ({
    content: String(entry?.content || entry?.title || '').trim(),
    status: String(entry?.status || 'pending').trim() || 'pending',
  }));
}

function planEntryStatus(status) {
  if (status === 'completed' || status === 'done') {
    return { className: 'plan-entry-completed', label: '已完成', marker: '✓' };
  }
  if (status === 'in_progress' || status === 'active' || status === 'running') {
    return { className: 'plan-entry-active', label: '进行中', marker: '•' };
  }
  return { className: 'plan-entry-pending', label: '待处理', marker: '○' };
}

function mergePlanMetadata(sess, meta) {
  if (!sess || !meta) return;
  if (meta.planPath !== undefined) sess.planPath = meta.planPath;
  if (meta.planStatus !== undefined) sess.planStatus = meta.planStatus;
  if (meta.planTask !== undefined) sess.planTask = meta.planTask;
  if (meta.planEntries !== undefined) sess.planEntries = normalizePlanEntries(meta.planEntries);
}
function hasActivePlan(sess) {
  if (!sess) return false;
  const status = sess.planStatus;
  if (!status || status === 'inactive') return false;
  if (!sess.planPath && !sess.planTask) return false;
  return true;
}


async function handlePlanCommand(arg) {
  const sess = state.sessions.get(state.activeId);
  if (!sess) {
    showSystem('No active session.');
    return;
  }
  if (getActiveSessionRuntime()?.busy) {
    showSystem('Agent is still responding. Press Esc or Stop before starting a plan.');
    return;
  }
  // Reuse an in-flight start so a rapid duplicate /plan never issues a second RPC.
  if (planStartPromises.has(sess.id)) return planStartPromises.get(sess.id);
  const run = (async () => {
    try {
      const sessionId = await ensureBridgeSession(sess);
      const result = await window.zeroAgent.startPlan(sessionId, arg);
      if (result?.error) {
        if (isActiveSession(sess)) showSystem('创建计划失败：' + (result.error.message || result.error));
        return;
      }
      mergePlanMetadata(sess, result);
      // startPlan flips the backend to planning; reflect it locally if the
      // response does not carry an explicit status.
      if (!sess.planStatus || sess.planStatus === 'inactive') {
        if (sess.planPath) sess.planStatus = 'planning';
      }
      if (isActiveSession(sess)) {
        showSystem('Plan created: ' + (sess.planPath || arg));
        renderPlanStatus(sess);
      }
    } catch (err) {
      if (isActiveSession(sess)) showSystem('创建计划失败：' + (err.message || err));
    } finally {
      planStartPromises.delete(sess.id);
    }
  })();
  planStartPromises.set(sess.id, run);
  return run;
}

async function executePlanForSession(sess) {
  if (!sess) sess = state.sessions.get(state.activeId);
  if (!sess) return;
  if (sess.planStatus !== 'ready') return;
  if (getSessionRuntime(sess)?.busy) {
    if (isActiveSession(sess)) showSystem('Plan execution already in progress.');
    return;
  }
  // Reuse an in-flight execution so a rapid double-click never issues a second RPC.
  if (planExecutePromises.has(sess.id)) return planExecutePromises.get(sess.id);
  const run = (async () => {
    try {
      const sessionId = await ensureBridgeSession(sess);
      const result = await window.zeroAgent.executePlan(sessionId);
      if (result?.error) {
        if (isActiveSession(sess)) showSystem('执行计划失败：' + (result.error.message || result.error));
        return;
      }
      mergePlanMetadata(sess, result);
      // The backend flips ready -> executing and emits a session-state event;
      // reflect it locally too so the UI refreshes without waiting for the event.
      if (sess.planStatus === 'ready') sess.planStatus = 'executing';
      if (isActiveSession(sess)) {
        showSystem('Plan execution started.');
        renderPlanStatus(sess);
      }
    } catch (err) {
      if (isActiveSession(sess)) showSystem('执行计划失败：' + (err.message || err));
    } finally {
      planExecutePromises.delete(sess.id);
      if (isActiveSession(sess)) renderPlanStatus(sess);
    }
  })();
  planExecutePromises.set(sess.id, run);
  // Reflect the disabled in-flight button state immediately.
  if (isActiveSession(sess)) renderPlanStatus(sess);
  return run;
}

function renderPlanStatus(sess) {
  if (!sess) sess = state.sessions.get(state.activeId);
  if (!sess) return;
  if (sess._planStatusEl && sess._planStatusEl.parentNode) {
    sess._planStatusEl.parentNode.removeChild(sess._planStatusEl);
  }
  sess._planStatusEl = null;
  const status = sess.planStatus;
  if (!hasActivePlan(sess)) return;

  const card = document.createElement('div');
  card.className = 'turn plan-status-card';
  card.dataset.kind = 'plan-status';

  const header = document.createElement('div');
  header.className = 'turn-header plan-card-header';
  const tag = document.createElement('span');
  tag.className = 'turn-tag';
  tag.textContent = '计划';
  const statusEl = document.createElement('span');
  statusEl.className = 'turn-status';
  statusEl.textContent = planStatusText(status);
  header.appendChild(tag);
  header.appendChild(statusEl);
  card.appendChild(header);

  const body = document.createElement('div');
  body.className = 'turn-body';
  if (sess.planTask) {
    const taskEl = document.createElement('div');
    taskEl.className = 'plan-task';
    taskEl.textContent = sess.planTask;
    body.appendChild(taskEl);
  }

  const entries = normalizePlanEntries(sess.planEntries);
  const progressEl = document.createElement('div');
  progressEl.className = 'plan-progress';
  if (entries.length) {
    const completed = entries.filter((entry) => entry.status === 'completed' || entry.status === 'done').length;
    progressEl.textContent = `进度：${completed}/${entries.length}`;
  } else {
    progressEl.textContent = '等待计划步骤';
  }
  body.appendChild(progressEl);

  if (entries.length) {
    const list = document.createElement('div');
    list.className = 'plan-entries';
    for (const entry of entries) {
      const entryState = planEntryStatus(entry.status);
      const item = document.createElement('div');
      item.className = `plan-entry ${entryState.className}`;
      const marker = document.createElement('span');
      marker.className = 'plan-entry-marker';
      marker.textContent = entryState.marker;
      marker.setAttribute('aria-label', entryState.label);
      const content = document.createElement('span');
      content.className = 'plan-entry-content';
      content.textContent = entry.content || entryState.label;
      item.appendChild(marker);
      item.appendChild(content);
      list.appendChild(item);
    }
    body.appendChild(list);
  }

  if (sess.planPath) {
    const pathEl = document.createElement('div');
    pathEl.className = 'plan-path';
    pathEl.textContent = sess.planPath;
    body.appendChild(pathEl);
  }
  if (status === 'ready') {
    const executing = planExecutePromises.has(sess.id);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn primary plan-execute-btn';
    btn.textContent = executing ? '执行中…' : '执行计划';
    btn.disabled = executing;
    btn.addEventListener('click', () => executePlanForSession(sess));
    body.appendChild(btn);
  }
  card.appendChild(body);
  messagesEl.appendChild(card);
  sess._planStatusEl = card;
  return card;
}

function updateBridgeNotice(text) {
  const notice = state.bridgeNoticeMessage;
  state.bridgeNoticeMessage = null;
  if (!notice) return;
  notice.content = text;
  const sess = state.sessions.get(state.activeId);
  if (sess && sess.messages.includes(notice)) renderMessages();
}

// ─── Status / UI helpers ─────────────────────────────────────────────────
function setStatus(kind, text) {
  statusBadge.className = 'badge ' + kind;
  statusText.textContent = text;
  // Update per-tab dot for active session
  updateTabDot(state.activeId, kind);
}

function updateTabDot(sessionId, kind) {
  if (!sessionId) return;
  const tab = sessionListEl.querySelector(`[data-session-id="${sessionId}"]`);
  if (!tab) return;
  const dot = tab.querySelector('.tab-dot');
  if (!dot) return;
  dot.className = 'tab-dot';
  if (kind === 'busy') dot.classList.add('busy');
  else if (kind === 'warn') dot.classList.add('warn');
  else if (kind === 'err') dot.classList.add('err');
  // 'ok' = default green (no extra class needed)
}

const SEND_ICON = `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2"><path d="M5 12h14M13 6l6 6-6 6"/></svg>`;
const STOP_ICON = `<svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="1"/></svg>`;

function setBusy(busy, label, sess = state.sessions.get(state.activeId)) {
  const runtime = sess ? getSessionRuntime(sess) : null;
  if (runtime) runtime.busy = busy;
  // Always update per-tab dot for this session
  if (sess) {
    const dotKind = busy ? 'busy' : (state.bridgeReady ? 'ok' : 'warn');
    updateTabDot(sess.id, dotKind);
  }
  if (!isActiveSession(sess)) return;
  if (busy) setStatus('busy', busyStatusLabel(runtime, label || 'Working…'));
  else setStatus(state.bridgeReady ? 'ok' : 'warn', state.bridgeReady ? 'Ready' : 'Starting…');
  renderSendButtonState();
}

function renderSendButtonState() {
  const hasText = inputEl.value.trim().length > 0;
  const hasAttachments = pendingAttachments.length > 0;
  const busy = !!getActiveSessionRuntime()?.busy;
  const hasDraft = hasText || hasAttachments;
  const stopping = busy && !hasDraft;
  sendBtn.classList.toggle('stop', stopping);
  sendBtn.title = stopping
    ? 'Stop (Esc)'
    : (busy ? 'Queue for next turn (Enter)' : 'Send (Enter)');
  sendBtn.innerHTML = stopping ? STOP_ICON : SEND_ICON;
  sendBtn.disabled = !hasText && !hasAttachments && !busy;
}

function updateSendButton() {
  renderSendButtonState();
}

function showError(text, actionLabel, actionFn, options = {}) {
  if (!options.skipDiagnostic) addDiagnostic('error', text);
  $('error-text').textContent = text;
  const actionBtn = $('error-action');
  if (actionLabel && actionFn) {
    actionBtn.textContent = actionLabel;
    actionBtn.classList.remove('hidden');
    actionBtn.onclick = async () => {
      try {
        await actionFn();
      } catch (err) {
        addDiagnostic('error', 'Action failed', err);
        showError(formatRequestError(err, '操作'), null, null, { skipDiagnostic: true });
      }
    };
  } else {
    actionBtn.classList.add('hidden');
  }
  errorBanner.classList.remove('hidden');
  clearTimeout(showError._t);
  if (!actionLabel) {
    showError._t = setTimeout(() => errorBanner.classList.add('hidden'), 6000);
  }
}
function hideError() { errorBanner.classList.add('hidden'); }

// ─── Theme ───────────────────────────────────────────────────────────────
function applyTheme() {
  const cfg = getActiveConfig();
  const theme = cfg.theme || 'auto';
  document.documentElement.setAttribute('data-theme', theme);

  // Update theme toggle icon
  const btn = $('theme-toggle-btn');
  if (btn) {
    const svg = btn.querySelector('svg');
    if (svg) {
      if (theme === 'dark') {
        // Moon icon
        svg.innerHTML = '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>';
      } else if (theme === 'light') {
        // Sun icon
        svg.innerHTML = '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32l1.41 1.41M2 12h2m16 0h2M4.93 19.07l1.41-1.41m11.32-11.32l1.41-1.41"/>';
      } else {
        // Auto icon (sun/moon hybrid)
        svg.innerHTML = '<circle cx="12" cy="12" r="4"/><path d="M12 1v6m0 6v10M1 12h10m6 0h6"/>';
      }
    }
  }
}

// ─── Settings panel ──────────────────────────────────────────────────────
function renderModelOptions() {
  const select = $('cfg-llm');
  if (!select) return; // Settings panel doesn't exist, skip
  const selected = String(getActiveConfig().llmNo || 0);
  const profiles = Array.isArray(state.modelProfiles) ? state.modelProfiles : [];
  const options = profiles.length ? profiles : [{ llmNo: 0, name: 'Default / Auto' }];
  select.textContent = '';
  for (const profile of options) {
    const opt = document.createElement('option');
    opt.value = String(profile.llmNo);
    // Display as "name/model" when both fields available
    const displayName = profile.name && profile.model
      ? `${profile.name}/${profile.model}`
      : profile.name || profile.model || `Model ${profile.llmNo}`;
    opt.textContent = displayName;
    select.appendChild(opt);
  }
  if (![...select.options].some((opt) => opt.value === selected)) {
    const opt = document.createElement('option');
    opt.value = selected;
    opt.textContent = selected === '0' ? 'Default / Auto' : `Model ${selected}`;
    select.appendChild(opt);
  }
  select.value = selected;
}

async function loadModelProfiles() {
  try {
    const result = await window.zeroAgent.getModelProfiles();
    state.modelProfiles = Array.isArray(result && result.profiles) ? result.profiles : [];
    renderModelOptions();
  } catch (err) {
    addDiagnostic('warn', 'Failed to load model names', err);
    renderModelOptions();
  }
}

function isSettingsOpen() {
  return !!settingsPanel && !settingsPanel.classList.contains('hidden');
}

function setSettingsOpen(open) {
  if (!settingsPanel) return;
  settingsPanel.classList.toggle('hidden', !open);
  if (settingsBtn) settingsBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
}

function openSettings() {
  renderModelOptions();
  const cfg = getActiveConfig();
  const cfgLlm = $('cfg-llm');
  if (cfgLlm) cfgLlm.value = String(cfg.llmNo || 0);
  setSettingsOpen(true);
  loadModelProfiles();
}
function closeSettings() { setSettingsOpen(false); }
function toggleSettings() {
  if (isSettingsOpen()) closeSettings();
  else openSettings();
}

async function openConfigFile(openFn, label) {
  try {
    const result = await openFn();
    if (result && result.ok === false) {
      showError(`Failed to open ${label}: ${result.error || result.path || 'unknown error'}`);
    }
  } catch (err) {
    showError(`Failed to open ${label}: ${err.message || err}`);
  }
}

async function saveSettings() {
  const saveBtn = $('save-settings');
  if (saveBtn) saveBtn.disabled = true;
  try {
    const sess = state.sessions.get(state.activeId);
    if (!sess) throw new Error('No active session');
    const cfg = sess.config;
    const cfgLlm = $('cfg-llm');
    if (cfgLlm) {
      cfg.llmNo = Math.max(0, parseInt(cfgLlm.value, 10) || 0);
    }
    await window.zeroAgent.saveConfig(cfg);
    closeSettings();
  } catch (err) {
    showError('Failed to save settings: ' + (err.message || err));
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

// ─── Task center ──────────────────────────────────────────────────────────
function initWorkbench() {
  const dialog = $('workbench');
  const confirm = $('workbench-confirm');
  const refresh = $('workbench-refresh');
  const nav = $('workbench-nav');
  const status = $('workbench-status');
  const content = $('workbench-content');
  const views = { runs: '任务待办', memory: '记忆历史', skills: '技能', mcp: 'MCP', diagnostics: '设置与诊断' };
  const selectors = new Map();
  let view = 'runs';
  let snapshot, preview, proposed;
  let generation = 0;
  let submitting = false;

  // History includes user-written text. Never treat it as HTML or Markdown.
  function element(tag, text, className = '') {
    const node = document.createElement(tag);
    node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }
  function button(label, handler) {
    const node = element('button', label, 'btn');
    node.type = 'button';
    node.addEventListener('click', handler);
    return node;
  }
  function line(...items) {
    const node = element('div', null, 'wb-line');
    node.append(...items);
    return node;
  }
  function note(text) {
    return element('p', text, 'wb-note');
  }
  function time(seconds) {
    return seconds > 0 ? new Date(seconds * 1000).toLocaleString() : '';
  }
  function indicator(label, value) {
    const tone = ['error', 'failed', 'blocked'].includes(value) ? 'error'
      : ['warn', 'unknown', 'retry', 'waiting', 'unverified'].includes(value) ? 'warn'
      : ['ok', 'success', 'verified', 'sent'].includes(value) ? 'ok' : '';
    return element('span', `${label} ${value || '—'}`, `wb-state ${tone}`);
  }
  function propose(label, warning, body) {
    proposed = body;
    $('workbench-confirm-title').textContent = `确认${label}？`;
    $('workbench-warning').textContent = warning;
    $('workbench-accept').textContent = `确认${label}`;
    confirm.showModal();
  }

  function action(label, warning, body) {
    return button(label, () => propose(label, warning, body));
  }

  function renderRun(row, run) {
    row.append(line(element('h3', run.name), element('time', time(run.started_at))),
      line(indicator('执行', run.status), indicator('验证', run.verification), indicator('投递', run.delivery_status)));
    const details = [run.run_id, run.target && `目标 ${run.target}`, `尝试 ${run.delivery_attempts ?? 0} 次`,
      run.receipt_id && `回执 ${run.receipt_id}`, run.delivery_error];
    if (run.delivery_status === 'retry' && run.next_delivery_at) details.push(`下次重试 ${time(run.next_delivery_at)}`);
    row.append(note(details.filter(Boolean).join(' · ')));
    const children = Object.entries(run.children || {}).map(([state, count]) => `${state} × ${count}`);
    if (children.length) row.append(note(`子任务：${children.join(' · ')}`));
    if (run.delivery_status !== 'unknown' || !run.run_id) return;
    if (run.pending_decision) {
      row.append(note('已提交判断，等待调度器处理。'));
      return;
    }
    if (!Number.isSafeInteger(run.delivery_attempts)) return;
    const body = { action: 'resolve', run_id: run.run_id, expected_attempt: run.delivery_attempts };
    const target = `${run.name} · ${run.run_id} · ${run.target || '目标渠道'} · 投递尝试 ${run.delivery_attempts}`;
    row.append(element('p', '请先核对目标渠道。无法确认时，请勿标记。', 'wb-caution'),
      line(action('标记已送达', `将停止重试。请确认目标渠道已收到报告。\n${target}`, { ...body, decision: 'sent' }),
        action('标记未送达', `调度器将获准重试，可能重复投递。仅在确认未收到报告时继续。\n${target}`,
          { ...body, decision: 'unsent' })));
  }

  function renderWaiting(row, item) {
    row.append(line(element('h3', item.name), indicator('等待', item.kind === 'approval' ? '审批' : '答复')),
      element('p', item.question || '任务正在等待你的答复。', 'wb-question'));
    if (item.pending_reply) {
      row.append(note('答复已排队，等待调度器继续。'));
      return;
    }
    if (!item.wait_id) {
      row.append(note('旧任务没有待答编号，可通过 /scheduler waiting 查看。'));
      return;
    }
    function reply(answer) {
      propose('提交答复', `${item.name} · ${item.question || '待答问题'}\n你的答复：${answer}`,
        { action: 'reply', wait_id: item.wait_id, answer });
    }
    const choices = (item.candidates || []).filter(candidate => typeof candidate === 'string' && candidate.trim());
    if (choices.length) row.append(line(...choices.map(choice => button(choice, () => reply(choice)))));
    const input = element('textarea', null, 'wb-answer');
    input.rows = 2;
    input.placeholder = '输入答复';
    input.setAttribute('aria-label', `答复 ${item.name}`);
    const send = button('提交答复', () => {
      const answer = input.value.trim();
      if (answer) reply(answer);
    });
    send.disabled = true;
    input.addEventListener('input', () => { send.disabled = !input.value.trim(); });
    row.append(line(input, send));
  }

  function renderRuns() {
    const waiting = snapshot.waiting || [];
    const priority = new Map();
    const waitingRuns = new Set(waiting.map(item => item.run_id).filter(Boolean));
    for (const run of snapshot.runs) {
      if (waitingRuns.has(run.run_id)) continue;
      if (run.delivery_status === 'unknown') {
        priority.set(run, '核对目标渠道的收件记录。');
      } else if (run.is_current) {
        if (['failed', 'gave_up', 'cancelled', 'budget_exhausted', 'interrupted'].includes(run.status)) {
          priority.set(run, '检查任务执行记录和失败原因。');
        } else if (['blocked', 'failed'].includes(run.delivery_status)) {
          priority.set(run, '检查投递目标配置、允许名单和报告文件。');
        }
      }
    }
    const queuedCount = waiting.filter(item => item.pending_reply).length
      + [...priority.keys()].filter(run => run.delivery_status === 'unknown' && run.pending_decision).length;
    const count = waiting.length + priority.size - queuedCount;
    const sources = { runs: '运行记录', waiting: '待答任务' };
    const readFailures = snapshot.diagnostics.filter(item => sources[item.name] && item.status === 'error');
    content.append(element('h3', readFailures.length ? '待处理 · 读取失败' : `待处理 · ${count}`, 'wb-inbox-heading'));
    for (const item of readFailures) content.append(element('p', `${sources[item.name]}：${item.detail}`, 'wb-caution'));
    if (queuedCount) content.append(note(`${queuedCount} 项已提交，等待调度器处理。`));
    if (!count && !queuedCount && !readFailures.length) content.append(element('p', '暂无需要处理的任务。', 'wb-empty'));
    for (const item of waiting) {
      const row = element('article');
      renderWaiting(row, item);
      content.append(row);
    }
    for (const [run, guidance] of priority) {
      const row = element('article');
      renderRun(row, run);
      if (run.delivery_status !== 'unknown') row.append(note(guidance));
      content.append(row);
    }
    const history = element('details', null, 'wb-history');
    const recent = snapshot.runs.filter(run => !priority.has(run) && !waitingRuns.has(run.run_id));
    history.append(element('summary', `运行历史 · ${recent.length}`));
    for (const run of recent) {
      const row = element('article');
      renderRun(row, run);
      history.append(row);
    }
    content.append(history);
  }

  function renderChange(row, change) {
    const details = element('details');
    const summary = element('summary');
    summary.append(element('strong', change.path),
      element('span', [change.source, change.task_id, time(change.created_at)].filter(Boolean).join(' · '), 'wb-note'));
    details.append(summary);
    for (const [label, value] of [['变更前', change.before], ['变更后', change.after]]) {
      const text = element('pre', value == null ? '（不存在）' : value || '（空）');
      text.tabIndex = 0;
      text.setAttribute('aria-label', label);
      details.append(note(label), text);
    }
    if (change.id && change.undoable !== false) {
      const risk = change.before === null ? '将删除本次新增的内容' : '将恢复为变更前的内容';
      details.append(action('撤销', `${risk}。如果内容已更新，撤销会被拒绝。\n${change.path}`, { action: 'undo', id: change.id }));
    } else {
      details.append(note('此记录不可撤销。'));
    }
    row.append(details);
  }

  function renderOrganizer() {
    content.append(line(button('预览整理', () => load({ action: 'organize', apply: false })),
      note('预览不会修改记忆。展开记录可对照变更前后的内容。')));
    if (!preview) return;
    const panel = element('div', null, 'wb-preview');
    panel.append(element('h3', `预计整理 ${preview.changes.length} 项 · 跳过 ${preview.skipped.length} 项`));
    for (const item of preview.changes) panel.append(note(`${item.path} · 移除 ${item.removed} · ${item.reason}`));
    if (preview.changes.length) {
      panel.append(action('应用整理', '将重新读取并整理当前记忆。若预览后内容有变化，结果可能不同。请先核对预览。',
        { action: 'organize', apply: true }));
    }
    content.append(panel);
  }

  function render() {
    for (const [key, btn] of selectors) btn.setAttribute('aria-pressed', String(key === view));
    content.setAttribute('aria-label', views[view]);
    content.replaceChildren();
    content.scrollTop = 0;
    if (!snapshot) return;
    if (view === 'runs') {
      renderRuns();
      return;
    }
    const rows = snapshot[view];
    if (view === 'memory') renderOrganizer();
    if (view === 'diagnostics') {
      content.append(line(button('用户画像', () => { dialog.close(); openMemorySettings(); }),
        button('渠道设置', () => { dialog.close(); openChannelSettings(); })));
    }
    const headings = { memory: '记忆变更', skills: '本地技能', mcp: 'MCP 服务', diagnostics: '运行诊断' };
    content.append(element('h3', `${headings[view]} · ${rows.length}`, 'wb-heading'));
    if (!rows.length) {
      const empty = { memory: '暂无记忆变更。', skills: '尚未安装技能。', mcp: '尚未配置 MCP 服务。', diagnostics: '暂无诊断结果。' };
      content.append(element('p', empty[view], 'wb-empty'));
    }
    for (const item of rows) {
      const row = element('article');
      if (view === 'memory') renderChange(row, item);
      if (view === 'skills') {
        const label = item.enabled ? '停用' : '启用';
        const head = line(element('h3', item.name), note(item.version || '未标注版本'));
        if (item.enabled || item.compatible) {
          head.append(action(label, `${label}技能：${item.name}\n仅启用来源可信且已审阅的技能。`,
            { action: 'skill', name: item.name, enabled: !item.enabled }));
        }
        row.append(head, note(`${item.enabled ? '已启用' : '已停用'} · ${item.compatible ? '兼容' : '版本不兼容'}`));
      }
      if (view === 'mcp') {
        const auth = item.authorized == null ? '授权不适用' : item.authorized ? '已授权' : '未授权';
        row.append(line(element('h3', item.name), note(item.transport)), note(`${item.enabled ? '已启用' : '已停用'} · ${auth}`));
      }
      if (view === 'diagnostics') row.append(line(element('h3', item.name), indicator('', item.status)), note(item.detail));
      content.append(row);
    }
  }

  async function load(body) {
    if (submitting) return;
    const request = ++generation;
    selectors.get(view).focus();
    snapshot = preview = null;
    refresh.disabled = true;
    status.className = '';
    status.textContent = body ? '正在处理…' : '正在刷新…';
    content.setAttribute('aria-busy', 'true');
    render();
    let notice = '';
    if (body) {
      submitting = true;
      try {
        const reply = await window.zeroAgent.rpc('workbench/action', body);
        if (!reply?.ok) throw reply;
        if (body.action === 'organize' && !body.apply) {
          if (!reply.result?.dry_run || !Array.isArray(reply.result.changes)) throw reply;
          preview = reply.result;
        }
        notice = { organize: body.apply ? '已整理记忆。' : '已生成预览，尚未写入。',
          undo: '已撤销变更。', skill: '已更新技能设置。', resolve: '核对结果已提交。',
          reply: '答复已排队，等待调度器继续。' }[body.action];
      } catch (err) {
        status.className = 'wb-caution';
        notice = err?.status === 409 || err?.data?.conflict || err?.conflict
          ? '操作冲突：状态已变化，请核对最新记录。' : '操作未确认，请核对最新状态后再试。';
      } finally {
        submitting = false;
      }
    }
    if (!dialog.open) return;
    try {
      const data = await window.zeroAgent.rpc('workbench/get');
      if (request !== generation || !dialog.open) return;
      if (!data?.ok || !Object.keys(views).every(key => Array.isArray(data[key]))) throw data;
      snapshot = data;
      render();
      status.textContent = notice || `已更新 · ${new Date().toLocaleTimeString()}`;
    } catch (err) {
      if (request !== generation || !dialog.open) return;
      status.className = 'wb-caution';
      status.textContent = notice + (err?.status === 401 || err?.status === 403
        ? '请从桌面应用重新打开以验证身份。' : '刷新失败，请检查本地服务后重试。');
    } finally {
      if (request === generation) {
        refresh.disabled = false;
        content.setAttribute('aria-busy', 'false');
      }
    }
  }

  for (const [key, label] of Object.entries(views)) {
    const btn = button(label, () => {
      view = key;
      render();
    });
    btn.setAttribute('aria-controls', 'workbench-content');
    selectors.set(key, btn);
    nav.append(btn);
  }
  $('workbench-btn').addEventListener('click', () => {
    view = 'runs';
    dialog.showModal();
    return load();
  });
  refresh.addEventListener('click', () => load());
  $('workbench-close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    snapshot = preview = null;
    content.replaceChildren();
  });
  $('workbench-cancel').addEventListener('click', () => confirm.close());
  $('workbench-accept').addEventListener('click', () => {
    if (!confirm.open) return;
    confirm.close();
    return load(proposed);
  });
  // Let the native dialogs handle Escape and focus, not chat shortcuts.
  for (const panel of [dialog, confirm]) panel.addEventListener('keydown', e => e.stopPropagation());
}

// ─── Channel Settings ────────────────────────────────────────────────────
function channelConnectionStatus(channel) {
  if (!channel.configured) return { className: 'unconfigured', label: '未配置' };
  if (channel.running && channel.linked !== false) {
    return { className: 'connected', label: '已连接' };
  }
  return { className: 'configured', label: '已配置' };
}

function renderChannelList() {
  if (!channelListEl) return;
  const channels = Array.isArray(state.channelStatuses) ? state.channelStatuses : [];
  if (!channels.length) {
    channelListEl.innerHTML = '<div class="empty-state-small"><span>暂无渠道状态</span></div>';
    return;
  }
  channelListEl.innerHTML = channels.map((channel) => {
    const status = channelConnectionStatus(channel);
    const busy = state.channelActionIds.has(channel.id);
    const runDisabled = busy || (!channel.configured && !channel.running);
    return `
      <article class="channel-card">
        <div class="channel-card-header">
          <div class="channel-card-info">
            <div class="channel-card-name">${escapeHtml(channel.label || channel.id)}</div>
            <code class="channel-card-module">${escapeHtml(channel.module || '')}</code>
          </div>
          <span class="channel-status ${status.className}">
            <span class="status-dot"></span>${status.label}
          </span>
        </div>
        <div class="channel-card-controls">
          <label class="channel-toggle">
            <span>运行</span>
            <input type="checkbox" data-channel-id="${escapeHtml(channel.id)}"
              data-channel-action="running" ${channel.running ? 'checked' : ''}
              ${runDisabled ? 'disabled' : ''}>
            <span class="channel-switch" aria-hidden="true"></span>
          </label>
        </div>
        <div class="channel-config-actions">
          <button type="button" class="btn ghost channel-config-action"
            data-channel-config-id="${escapeHtml(channel.id)}">配置</button>
        </div>
      </article>
    `;
  }).join('');
}

function channelErrorMessage(err, operation) {
  const raw = rawErrorText(err);
  const status = Number(err?.status || err?.data?.status || 0);
  if (operation === '微信扫码登录' && status >= 400 && status < 600 && raw) {
    return `${operation}失败：${raw}`;
  }
  if (status >= 400 && status < 500 && status !== 401 && status !== 403 && raw) {
    return `${operation || '渠道操作'}失败：${raw}`;
  }
  return formatRequestError(err, operation || '渠道操作');
}

async function loadChannelStatuses({ silent = false } = {}) {
  try {
    const result = await window.zeroAgent.rpc('channels/list', {});
    state.channelStatuses = Array.isArray(result?.channels) ? result.channels : [];
    renderChannelList();
    return state.channelStatuses;
  } catch (err) {
    addDiagnostic('warn', 'Failed to load channel status', err);
    renderChannelList();
    if (!silent && typeof showError === 'function') {
      showError(channelErrorMessage(err, '加载渠道状态'));
    }
    return [];
  }
}

async function handleChannelToggle(channelId, action, value) {
  if (!['running', 'linked'].includes(action) || state.channelActionIds.has(channelId)) return;
  const channel = state.channelStatuses.find((item) => item.id === channelId);
  if (!channel) return;
  if (action === 'running' && value && !channel.configured) {
    renderChannelList();
    if (typeof showError === 'function') showError('该渠道尚未配置，无法启动。');
    return;
  }
  state.channelActionIds.add(channelId);
  renderChannelList();
  try {
    const method = action === 'running'
      ? (value ? 'channels/start' : 'channels/stop')
      : 'channels/link';
    const params = action === 'running'
      ? { channelId }
      : { channelId, linked: Boolean(value) };
    const result = await window.zeroAgent.rpc(method, params);
    if (Array.isArray(result?.channels)) {
      state.channelStatuses = result.channels;
    } else {
      await loadChannelStatuses({ silent: true });
    }
  } catch (err) {
    await loadChannelStatuses({ silent: true });
    addDiagnostic('error', `Channel ${action} failed`, err);
    if (typeof showError === 'function') showError(channelErrorMessage(err, '渠道操作'));
  } finally {
    state.channelActionIds.delete(channelId);
    renderChannelList();
  }
}


function _clearChannelConfigError() {
  if (!channelConfigError) return;
  channelConfigError.textContent = '';
  channelConfigError.classList.add('hidden');
}

function _setChannelConfigError(message) {
  if (!channelConfigError) return;
  const text = message || '';
  channelConfigError.textContent = text;
  channelConfigError.classList.toggle('hidden', !text);
}

function _clearElementChildren(element) {
  if (!element) return;
  while (element.children && element.children.length) {
    element.removeChild(element.children[0]);
  }
}

function renderChannelConfig(snapshot) {
  if (!snapshot) return;
  state.channelConfig.snapshot = snapshot;
  if (channelConfigTitle) {
    channelConfigTitle.textContent = `配置：${snapshot.channelId || ''}`;
  }
  _clearChannelConfigError();
  _clearElementChildren(channelConfigForm);

  const fields = Array.isArray(snapshot.fields) ? snapshot.fields : [];
  if (!fields.length && channelConfigForm) {
    const message = document.createElement('p');
    message.className = 'dialog-message';
    message.textContent = snapshot.channelId === 'wechat'
      ? '微信通过扫码登录，不在文件中编辑凭据。'
      : '此渠道没有可编辑配置。';
    channelConfigForm.appendChild(message);
  }
  fields.forEach((field) => {
    const row = document.createElement('div');
    row.className = 'form-row';
    const label = document.createElement('label');
    label.textContent = field.label || field.key || '';
    const input = document.createElement('input');
    input.dataset.channelField = field.key || '';
    input.name = field.key || '';
    input.type = field.kind === 'secret' ? 'password' : 'text';
    input.value = '';
    if (field.kind === 'secret' && field.configured) {
      input.placeholder = '已配置；留空保持不变';
    } else if (field.kind === 'list') {
      input.placeholder = '用逗号分隔多个用户';
    }
    input.disabled = field.editable === false;
    label.appendChild(input);
    row.appendChild(label);

    const source = document.createElement('span');
    source.className = 'channel-config-source';
    source.textContent = field.source === 'environment'
      ? '环境变量管理'
      : field.source === 'file'
        ? (field.configured ? '已由配置文件设置' : '配置文件为空')
        : '未配置';
    row.appendChild(source);

    if (field.configured && field.editable !== false) {
      const clear = document.createElement('button');
      clear.type = 'button';
      clear.className = 'btn ghost';
      clear.textContent = '清除';
      clear.dataset.channelClear = field.key || '';
      clear.addEventListener('click', () => {
        input.value = '';
        input.dataset.channelClear = 'true';
      });
      row.appendChild(clear);
    }
    channelConfigForm?.appendChild(row);
  });

  if (wechatQrPanel) {
    wechatQrPanel.classList.toggle('hidden', snapshot.channelId !== 'wechat');
  }
}

async function openChannelConfig(channelId) {
  if (!channelConfigModal || !channelId) return null;
  state.channelConfig = { channelId, snapshot: null };
  channelConfigModal.classList.remove('hidden');
  _clearChannelConfigError();
  if (wechatQrPanel) wechatQrPanel.classList.toggle('hidden', channelId !== 'wechat');
  try {
    const result = await window.zeroAgent.rpc('channels/config', { channelId });
    const snapshot = result?.config || result;
    renderChannelConfig(snapshot);
    return snapshot;
  } catch (err) {
    _setChannelConfigError(channelErrorMessage(err, '加载渠道配置'));
    return null;
  }
}

function _channelConfigValues() {
  const values = {};
  const snapshot = state.channelConfig.snapshot;
  const fields = Array.isArray(snapshot?.fields) ? snapshot.fields : [];
  const fieldByKey = new Map(fields.map((field) => [field.key, field]));
  const inputs = channelConfigForm?.querySelectorAll('[data-channel-field]') || [];
  inputs.forEach((input) => {
    const key = input.dataset.channelField;
    if (!key || input.disabled) return;
    if (input.dataset.channelClear === 'true') {
      values[key] = null;
      return;
    }
    const raw = String(input.value || '').trim();
    if (!raw) return;
    const field = fieldByKey.get(key);
    if (field?.kind === 'list') {
      const list = raw.split(/[,\n]/).map((item) => item.trim()).filter(Boolean);
      if (list.length) values[key] = list;
    } else {
      values[key] = raw;
    }
  });
  return values;
}

async function saveChannelConfig() {
  const channelId = state.channelConfig.channelId;
  if (!channelId) return null;
  const saveButton = $('channel-config-save');
  if (saveButton) saveButton.disabled = true;
  _clearChannelConfigError();
  try {
    const result = await window.zeroAgent.rpc('channels/config/save', {
      channelId,
      values: _channelConfigValues(),
    });
    if (Array.isArray(result?.channels)) {
      state.channelStatuses = result.channels;
      renderChannelList();
    }
    if (result?.requiresRestart && typeof showSystem === 'function') {
      showSystem('配置已保存；当前渠道正在运行，请停止后重新启动。');
    }
    closeChannelConfig();
    return result;
  } catch (err) {
    await loadChannelStatuses({ silent: true });
    _setChannelConfigError(channelErrorMessage(err, '保存渠道配置'));
    return null;
  } finally {
    if (saveButton) saveButton.disabled = false;
  }
}

function closeChannelConfig() {
  if (state.wechatLogin.timer !== null) {
    clearTimeout(state.wechatLogin.timer);
    state.wechatLogin.timer = null;
  }
  state.wechatLogin.sessionId = null;
  if (wechatQrPanel) wechatQrPanel.classList.add('hidden');
  if (wechatQrImage) wechatQrImage.src = '';
  if (wechatQrStatus) wechatQrStatus.textContent = '点击扫码登录生成二维码。';
  if (channelConfigModal) channelConfigModal.classList.add('hidden');
}

function _scheduleWechatLoginPoll(sessionId) {
  clearTimeout(state.wechatLogin.timer);
  state.wechatLogin.timer = setTimeout(() => {
    state.wechatLogin.timer = null;
    pollWechatLogin(sessionId);
  }, 2000);
}

async function startWechatLogin() {
  if (!state.channelConfig.channelId || state.channelConfig.channelId !== 'wechat') return null;
  _clearChannelConfigError();
  try {
    const result = await window.zeroAgent.rpc('channels/wechat/login/start', {});
    const login = result?.login || result;
    if (!login?.sessionId) throw new Error('微信扫码会话无效');
    state.wechatLogin.sessionId = login.sessionId;
    if (wechatQrPanel) wechatQrPanel.classList.remove('hidden');
    if (wechatQrImage && login.qrDataUrl) wechatQrImage.src = login.qrDataUrl;
    if (wechatQrStatus) wechatQrStatus.textContent = login.status || 'pending';
    if (login.status === 'failed') {
      _setChannelConfigError(login.error || '微信扫码初始化失败');
      return login;
    }
    _scheduleWechatLoginPoll(login.sessionId);
    return login;
  } catch (err) {
    _setChannelConfigError(channelErrorMessage(err, '微信扫码登录'));
    return null;
  }
}

async function pollWechatLogin(sessionId) {
  if (
    !channelConfigModal
    || channelConfigModal.classList.contains('hidden')
    || state.wechatLogin.sessionId !== sessionId
  ) return null;
  try {
    const result = await window.zeroAgent.rpc(
      'channels/wechat/login/status',
      { sessionId },
    );
    const login = result?.login || result;
    if (login.qrDataUrl && wechatQrImage) wechatQrImage.src = login.qrDataUrl;
    if (wechatQrStatus) wechatQrStatus.textContent = login.status || '';
    if (['confirmed', 'expired', 'failed', 'cancelled'].includes(login.status)) {
      state.wechatLogin.timer = null;
      if (login.status === 'confirmed') {
        await loadChannelStatuses({ silent: true });
        if (typeof showSystem === 'function') {
          showSystem('扫码成功，请点击“运行”启动微信渠道');
        }
      } else if (login.status === 'failed') {
        _setChannelConfigError(login.error || '微信扫码登录失败');
      }
      return login;
    }
    _scheduleWechatLoginPoll(sessionId);
    return login;
  } catch (err) {
    state.wechatLogin.timer = null;
    _setChannelConfigError(channelErrorMessage(err, '微信扫码登录'));
    return null;
  }
}

async function openChannelSettings() {
  if (!channelSettingsModal) return;
  channelSettingsModal.classList.remove('hidden');
  if (channelSettingsBtn) channelSettingsBtn.setAttribute('aria-expanded', 'true');
  await loadChannelStatuses();
}

function closeChannelSettings() {
  if (!channelSettingsModal) return;
  channelSettingsModal.classList.add('hidden');
  if (channelSettingsBtn) channelSettingsBtn.setAttribute('aria-expanded', 'false');
}

function toggleChannelSettings() {
  if (!channelSettingsModal) return;
  if (channelSettingsModal.classList.contains('hidden')) openChannelSettings();
  else closeChannelSettings();
}

function _setMemoryProfileLoaded(loaded) {
  if (memorySettingsSaveBtn) memorySettingsSaveBtn.disabled = !loaded;
  if (memoryPreferenceAddBtn) memoryPreferenceAddBtn.disabled = !loaded;
}

function memoryErrorMessage(error, operation) {
  if (Number(error?.status) === 409 || error?.data?.conflict) {
    return `${operation}冲突：内容已在别处更新，请重新打开后再试。`;
  }
  return formatRequestError(error, operation);
}

function _showMemoryError(message) {
  if (!memorySettingsError) return;
  memorySettingsError.textContent = message;
  memorySettingsError.classList.remove('hidden');
}

function renderMemoryPreferences() {
  if (!memoryPreferencesListEl) return;
  if (!memoryPreferences.length) {
    memoryPreferencesListEl.innerHTML = '<p class="memory-preferences-empty">暂无作用域规则。</p>';
    return;
  }
  memoryPreferencesListEl.innerHTML = memoryPreferences.map((pref, index) => `
    <div class="memory-preference-row">
      <div class="memory-preference-main">
        <code class="memory-preference-scope">${escapeHtml(pref.scope_token || 'global')}</code>
        <span class="memory-preference-rule">${escapeHtml(pref.key)} = ${escapeHtml(pref.value)}</span>
        <span class="memory-preference-rev">rev ${escapeHtml(String(pref.revision ?? ''))}</span>
      </div>
      <button type="button" class="btn ghost" data-memory-preference-withdraw="${index}">撤回</button>
    </div>
  `).join('');
}

async function reloadMemoryPreferences(loadId = memoryProfileLoadId) {
  const result = await window.zeroAgent.rpc('memory/preferences/get', {});
  if (loadId !== memoryProfileLoadId) return;
  memoryPreferences = Array.isArray(result.preferences) ? result.preferences : [];
  renderMemoryPreferences();
}

function _memoryPreferenceIdentity(scope, projectId, taskKind, key) {
  return memoryPreferences.find((pref) => (
    (pref.scope || 'global') === scope
    && (pref.project_id || '') === (projectId || '')
    && (pref.task_kind || '') === (taskKind || '')
    && pref.key === key
  ));
}

async function addMemoryPreference() {
  if (memoryPreferenceAddBtn?.disabled) return;
  const scope = memoryPreferenceScopeEl?.value || 'global';
  const projectId = (memoryPreferenceProjectEl?.value || '').trim();
  const taskKind = (memoryPreferenceTaskEl?.value || '').trim();
  const key = (memoryPreferenceKeyEl?.value || '').trim();
  const value = (memoryPreferenceValueEl?.value || '').trim();
  if (!key || !value) {
    _showMemoryError('规则 key 和值都不能为空。');
    return;
  }
  const existing = _memoryPreferenceIdentity(scope, projectId, taskKind, key);
  try {
    await window.zeroAgent.rpc('memory/preferences/set', {
      scope,
      project_id: projectId,
      task_kind: taskKind,
      key,
      value,
      expected_revision: existing ? existing.revision : 0,
    });
    await reloadMemoryPreferences();
    if (memoryPreferenceKeyEl) memoryPreferenceKeyEl.value = '';
    if (memoryPreferenceValueEl) memoryPreferenceValueEl.value = '';
    memorySettingsError?.classList.add('hidden');
  } catch (err) {
    _showMemoryError(memoryErrorMessage(err, '保存规则'));
  }
}

async function withdrawMemoryPreference(index) {
  const pref = memoryPreferences[index];
  if (!pref) return;
  try {
    await window.zeroAgent.rpc('memory/preferences/withdraw', {
      scope: pref.scope || 'global',
      project_id: pref.project_id || '',
      task_kind: pref.task_kind || '',
      key: pref.key,
      expected_revision: pref.revision,
    });
    await reloadMemoryPreferences();
    memorySettingsError?.classList.add('hidden');
  } catch (err) {
    _showMemoryError(memoryErrorMessage(err, '撤回规则'));
  }
}

async function openMemorySettings() {
  if (!memorySettingsModal) return;
  memorySettingsModal.classList.remove('hidden');
  memorySettingsBtn?.setAttribute('aria-expanded', 'true');
  memorySettingsError?.classList.add('hidden');
  const loadId = ++memoryProfileLoadId;
  if (memoryProfileInput) memoryProfileInput.value = '';
  memoryProfileRevision = '';
  memoryPreferences = [];
  renderMemoryPreferences();
  // Saving before a successful read would write an empty/stale profile back.
  _setMemoryProfileLoaded(false);
  try {
    const [profileResult, rulesResult] = await Promise.allSettled([
      window.zeroAgent.rpc('memory/profile/get', {}),
      window.zeroAgent.rpc('memory/preferences/get', {}),
    ]);
    if (loadId !== memoryProfileLoadId) return;
    if (profileResult.status === 'rejected') throw profileResult.reason;
    const loaded = profileResult.value || {};
    memoryProfileInput.value = loaded.profile || '';
    memoryProfileRevision = loaded.revision || '';
    const loadedPreferences = rulesResult.status === 'fulfilled'
      ? rulesResult.value?.preferences
      : loaded.preferences;
    memoryPreferences = Array.isArray(loadedPreferences) ? loadedPreferences : [];
    renderMemoryPreferences();
    _setMemoryProfileLoaded(Boolean(memoryProfileRevision));
  } catch (err) {
    if (loadId !== memoryProfileLoadId) return;
    _showMemoryError(memoryErrorMessage(err, '读取用户画像'));
    _setMemoryProfileLoaded(false);
  }
}

function closeMemorySettings() {
  // Any in-flight load belongs to the previous opening: drop its result.
  memoryProfileLoadId += 1;
  memoryProfileRevision = '';
  _setMemoryProfileLoaded(false);
  memorySettingsModal?.classList.add('hidden');
  memorySettingsBtn?.setAttribute('aria-expanded', 'false');
}

async function saveMemoryProfile() {
  if (!memoryProfileInput) return;
  if (memorySettingsSaveBtn?.disabled) return;
  try {
    const result = await window.zeroAgent.rpc('memory/profile/save', {
      profile: memoryProfileInput.value,
      expected_revision: memoryProfileRevision,
    });
    memoryProfileRevision = result?.revision || memoryProfileRevision;
    closeMemorySettings();
    showSystem('用户画像已保存，下一个任务生效。');
  } catch (err) {
    _showMemoryError(memoryErrorMessage(err, '保存用户画像'));
  }
}

async function ensureBridgeSession(sess) {
  if (!sess) throw new Error('No active session.');
  if (sess.bridgeSessionId) return sess.bridgeSessionId;
  const cwd = sess.cwd || await getCwd();
  const res = await window.zeroAgent.rpc('session/new', { cwd, mcp_servers: [] });
  if (res.error) throw new Error(typeof res.error === 'string' ? res.error : (res.error.message || JSON.stringify(res.error)));
  sess.bridgeSessionId = res.sessionId;
  sess.cwd = cwd;
  return sess.bridgeSessionId;
}

async function restartBridge(options = {}) {
  const { remapSessions = false, restartBackend = false } = options;
  if (restartBackend) {
    setStatus('warn', 'Restarting kernel…');
    state.bridgeReady = false;
    state.restartingBridge = true;
    state.bridgeNoticeMessage = showSystem('Kernel hot restarting…');
    await window.zeroAgent.rpc('system/restart', {}).catch(() => null);
    const deadline = Date.now() + 20000;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 500));
      const status = await window.zeroAgent.checkStatus().catch(() => null);
      if (status?.ok) {
        await window.zeroAgent.startBridge(getActiveConfig().llmNo || 0);
        markBridgeReady('Kernel restarted.');
        return;
      }
    }
    markBridgeReady('Kernel restart timeout; reconnect manually.');
    return;
  }
  setStatus('warn', 'Restarting…');
  state.bridgeReady = false;
  state.restartingBridge = true;
  if (remapSessions) {
    for (const sess of state.sessions.values()) sess.bridgeSessionId = null;
  }
  state.bridgeNoticeMessage = showSystem('Bridge restarting…');
  await window.zeroAgent.startBridge(getActiveConfig().llmNo || 0);
  window.setTimeout(() => {
    if (state.restartingBridge && !state.bridgeReady && !getActiveSessionRuntime()?.busy) {
      markBridgeReady('Bridge ready.');
      addDiagnostic('warn', 'Bridge ready event timeout; restored Ready status locally');
    }
  }, 2500);
}
// Hydrate local sessions (and their plan metadata) from a `session/list` snapshot.
// Extracted so the UI test can exercise the list-hydration path without a real bridge.
async function hydrateBridgeSessions(listRes) {
  for (const bSess of listRes?.sessions || []) {
    const sid = bSess.id || bSess.sessionId;
    const msgRes = await window.zeroAgent.rpc('session/poll', { sessionId: sid, afterId: 0, limit: 9999 }).catch(() => null);
    const messages = msgRes?.messages || [];
    if (!sessionHasUserMessage({ messages })) continue;
    const existing = findLocalSessionByBridgeId(sid);
    const sess = existing || createLocalSession(
      `local-${Date.now()}-${Math.random().toString(16).slice(2)}`,
      bSess.title || 'Restored',
      sid,
      bSess.modelOverride ?? null,
    );
    applyBridgeSessionSnapshot(sess, bSess, msgRes);
  }
}

function findLocalSessionByBridgeId(bridgeId) {
  if (!bridgeId) return null;
  for (const sess of state.sessions.values()) {
    if (sess.bridgeSessionId === bridgeId) return sess;
  }
  return null;
}

// Overwrite one local session with the bridge's authoritative view. Used both
// for the first bootstrap and after a kernel hot restart, where the webview
// kept stale messages while the backend rewrote them.
function applyBridgeSessionSnapshot(sess, bSess, pollRes) {
  if (!sess) return;
  if (bSess) {
    if (bSess.title) {
      sess.title = bSess.title;
      sess.untitled = isUntitledSessionTitle(bSess.title);
    }
    sess.cwd = bSess.cwd || sess.cwd;
    if (bSess.modelOverride !== undefined) sess.modelOverride = bSess.modelOverride;
    if (bSess.createdAt) sess.createdAt = Number(bSess.createdAt);
    if (bSess.updatedAt) sess.updatedAt = Number(bSess.updatedAt);
    sess.groupId = bSess.groupId || sess.groupId || null;
    if (bSess.subAgents) replaceSessionAgents(sess, bSess.subAgents);
    if (bSess.tokenUsage) sess.tokenUsage = mergeTokenUsage(sess.tokenUsage, bSess.tokenUsage);
    mergePlanMetadata(sess, bSess);
  }
  if (pollRes && !pollRes.error) {
    if (Array.isArray(pollRes.messages)) sess.messages = pollRes.messages;
    if (Array.isArray(pollRes.pendingTurns)) sess.pendingTurns = pollRes.pendingTurns;
    const runtime = getSessionRuntime(sess);
    runtime.seenBridgeMessageIds = new Set(
      (sess.messages || []).filter(m => m.id).map(m => Number(m.id)),
    );
    runtime.lastPolledMessageId = Math.max(0, ...(sess.messages || []).map(m => Number(m.id) || 0));
    if (pollRes.partial) {
      upsertPolledMessage(sess, pollRes.partial, { partial: true });
    } else if (runtime.assistantDraft && pollRes.status !== 'running') {
      // A running turn may not have a partial yet right after a restart; do
      // not erase the text the user is already reading.
      clearAssistantDraft(sess);
    }
    if (pollRes.tokenUsage) sess.tokenUsage = mergeTokenUsage(sess.tokenUsage, pollRes.tokenUsage);
    if (pollRes.updatedAt) sess.updatedAt = Number(pollRes.updatedAt) || sess.updatedAt;
    const running = pollRes.status === 'running';
    if (!running) stopTaskTimer(sess);
    setBusy(running, running ? 'Agent is responding…' : null, sess);
    if (running && !runtime.polling) pollSessionMessages(sess);
  }
}

// The webview survives a kernel restart, so the sidebar and the open transcript
// must be reloaded from the bridge instead of trusting in-memory state.
async function resyncSessionsAfterReconnect() {
  const listRes = await window.zeroAgent.rpc('session/list', {}).catch(() => null);
  if (!listRes || listRes.error) return;
  const bridgeSessions = new Map();
  for (const bSess of listRes.sessions || []) {
    const sid = bSess.id || bSess.sessionId;
    if (sid) bridgeSessions.set(sid, bSess);
  }
  for (const [localId, sess] of Array.from(state.sessions.entries())) {
    if (sess.bridgeSessionId && !bridgeSessions.has(sess.bridgeSessionId)) {
      state.sessions.delete(localId);
      state.activeAgents.delete(localId);
      state.runtimeBySessionId.delete(localId);
      if (state.activeId === localId) state.activeId = null;
    }
  }
  for (const [sid, bSess] of bridgeSessions.entries()) {
    const pollRes = await window.zeroAgent.rpc('session/poll', {
      sessionId: sid, afterId: 0, limit: 9999,
    }).catch(() => null);
    let sess = findLocalSessionByBridgeId(sid);
    if (!sess) {
      if (!sessionHasUserMessage({ messages: pollRes?.messages || [] })) continue;
      sess = createLocalSession(
        `local-${Date.now()}-${Math.random().toString(16).slice(2)}`,
        bSess.title || 'Restored',
        sid,
        bSess.modelOverride ?? null,
      );
    }
    applyBridgeSessionSnapshot(sess, bSess, pollRes);
  }
  renderSessionList();
  const activeBridgeId = listRes.activeSessionId;
  const activeLocal = state.sessions.get(state.activeId)
    || findLocalSessionByBridgeId(activeBridgeId)
    || state.sessions.values().next().value;
  if (activeLocal) setActiveSession(activeLocal.id);
  else await newSession();
  updateSendButton();
}


// ─── Bridge events ───────────────────────────────────────────────────────
let _bootstrappingSession = false;
async function markBridgeReady(noticeText = 'Bridge ready.') {
  if (state.bridgeReady) return;
  state.bridgeReady = true;
  state.restartingBridge = false;
  if (getActiveSessionRuntime()?.busy) setStatus('busy', 'Agent is responding…');
  else setStatus('ok', 'Ready');
  updateBridgeNotice(noticeText);
  hideError();
  const hadSessions = state.sessions.size > 0;
  if (state.sessions.size === 0 && !_bootstrappingSession) {
    _bootstrappingSession = true;
    try {
      const listRes = await window.zeroAgent.rpc('session/list', {}).catch(() => null);
      await hydrateBridgeSessions(listRes);
      if (state.sessions.size > 0) {
        const groupsRes = await window.zeroAgent.rpc('groups/list', {}).catch(() => null);
        for (const g of groupsRes?.groups || []) {
          if (!state.sessionGroups.has(g.id)) state.sessionGroups.set(g.id, { ...g, collapsed: false });
        }
        loadSessionGroups();
        renderSessionList();
        const activeBridgeId = listRes?.activeSessionId;
        const activeLocal = [...state.sessions.values()].find(sess => sess.bridgeSessionId === activeBridgeId);
        const firstLocalId = activeLocal?.id || [...state.sessions.keys()][0];
        if (firstLocalId) setActiveSession(firstLocalId);
      } else {
        await newSession();
      }
    } finally { _bootstrappingSession = false; }
  } else if (hadSessions) {
    // Kernel hot restart: the webview kept its state, the backend rewrote the
    // session store. Pull the authoritative sessions/messages instead of
    // showing a stale transcript until the user switches chats.
    try {
      await resyncSessionsAfterReconnect();
    } catch (err) {
      addDiagnostic('warn', 'Session resync failed', err);
    }
  }
  updateSendButton();
  loadModelProfiles();
}

window.zeroAgent.onBridgeReady(() => {
  void markBridgeReady().catch((err) => {
    addDiagnostic('error', 'Bridge bootstrap failed', err);
    showError('Failed to restore sessions: ' + (err.message || err));
  });
});

window.zeroAgent.onBridgeMessage(() => {
  // RPC responses are resolved in main; renderer readiness comes from bridge-ready.
});

window.zeroAgent.onBridgeNotification((msg) => {
  handleNotification(msg);
});

window.zeroAgent.onBridgeError((err) => {
  console.error('Bridge error:', err);
  addDiagnostic('error', 'Bridge error', err);
  setStatus('err', 'Error');
  state.bridgeReady = false;
  state.restartingBridge = false;
  for (const sess of state.sessions.values()) {
    const runtime = getSessionRuntime(sess);
    if (runtime.busy) {
      clearAssistantDraft(sess);
      setBusy(false, null, sess);
    }
  }

  if (err.type === 'auth') {
    setStatus('err', '需要重新认证');
    showError('认证已失效，请从桌面应用重新打开 ZeroAgent。', undefined, undefined, { skipDiagnostic: true });
  } else if (err.type === 'no-config') {
    showError('未找到 ZeroAgent 配置，请先完成配置。', '打开配置', async () => {
      await window.zeroAgent.openConfig();
    }, { skipDiagnostic: true });
  } else if (err.type === 'no-python') {
    showError('未找到可用的 Python 环境，请检查安装。', '打开设置', openSettings, { skipDiagnostic: true });
  } else {
    showError(formatRequestError(err, 'Bridge 连接'), '重启服务', () => restartBridge(), { skipDiagnostic: true });
  }
});

async function waitForBridgeRecovery(timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const status = await window.zeroAgent.checkStatus().catch(() => null);
    if (status && status.ok) return true;
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  return false;
}

window.zeroAgent.onBridgeClosed(async (info) => {
  addDiagnostic('warn', 'Bridge closed', info);
  if (state.restartingBridge) {
    setStatus('warn', 'Restarting…');
    return;
  }
  state.bridgeReady = false;
  for (const sess of state.sessions.values()) {
    const runtime = getSessionRuntime(sess);
    if (runtime.busy) {
      clearAssistantDraft(sess);
      setBusy(false, null, sess);
    }
  }
  // A kernel hot restart drops the websocket for a second or two. Do not give
  // up on the first failed probe: wait for /status, then reconnect; the
  // `bridge-ready` handler resyncs sessions and messages.
  setStatus('warn', 'Bridge 重连中…');
  const recovered = await waitForBridgeRecovery();
  if (!recovered) {
    setStatus('err', 'Bridge stopped');
    showError('ZeroAgent 服务连接已断开，请检查 bridge 是否运行。', '重启服务', () => restartBridge(), { skipDiagnostic: true });
    return;
  }
  const config = await window.zeroAgent.getConfig().catch((err) => err);
  if (config && (config.status === 401 || config.status === 403)) {
    setStatus('err', '需要重新认证');
    showError('认证已失效，请从桌面应用重新打开 ZeroAgent。', undefined, undefined, { skipDiagnostic: true });
    return;
  }
  window.zeroAgent.startBridge().catch(() => {});
});

window.zeroAgent.onBridgeLog((text) => {
  console.log('[bridge]', text);
  addDiagnostic('info', 'Bridge log', text);
});

// ─── Input handling moved to init() ──────────────────────────────────────

function createAttachmentId() {
  return `attachment-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`;
}

function renderAttachmentPreviews() {
  imagePreviews.innerHTML = '';
  for (const attachment of pendingAttachments) {
    const wrapper = document.createElement('div');
    wrapper.className = isImageAttachment(attachment) ? 'image-preview-item' : 'file-preview-item';
    wrapper.dataset.attachmentId = attachment.id;

    if (isImageAttachment(attachment)) {
      const imgEl = document.createElement('img');
      imgEl.src = attachment.dataUrl;
      imgEl.alt = attachment.name || 'Attached image';
      wrapper.appendChild(imgEl);
    } else {
      const fileName = document.createElement('span');
      fileName.className = 'file-preview-name';
      fileName.textContent = attachment.name || 'Attached file';
      fileName.title = attachment.name || 'Attached file';
      wrapper.appendChild(fileName);
    }

    const closeBtn = document.createElement('button');
    closeBtn.className = 'remove-img';
    closeBtn.textContent = '×';
    closeBtn.setAttribute('aria-label', `Remove ${attachment.name || 'attachment'}`);
    closeBtn.addEventListener('click', () => {
      const idx = pendingAttachments.findIndex(item => item.id === attachment.id);
      if (idx !== -1) pendingAttachments.splice(idx, 1);
      renderAttachmentPreviews();
      updateSendButton();
    });

    wrapper.appendChild(closeBtn);
    imagePreviews.appendChild(wrapper);
  }
  imagePreviews.style.display = pendingAttachments.length ? 'flex' : 'none';
}

function clearPendingAttachments() {
  pendingAttachments.length = 0;
  renderAttachmentPreviews();
}

function addFileAttachment(file) {
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    pendingAttachments.push({
      id: createAttachmentId(),
      name: file.name || 'Pasted file',
      type: file.type || 'application/octet-stream',
      dataUrl: String(reader.result || ''),
    });
    renderAttachmentPreviews();
    updateSendButton();
  };
  reader.onerror = () => showError(`Failed to read ${file.name || 'attachment'}`);
  reader.readAsDataURL(file);
}

function addFileAttachments(files) {
  for (const file of Array.from(files || [])) addFileAttachment(file);
}

function submitInput() {
  const text = inputEl.value.trim();
  if (!text && pendingAttachments.length === 0) return;
  const attachments = [...pendingAttachments];
  inputEl.value = '';
  inputEl.style.height = 'auto';
  clearPendingAttachments();
  updateSendButton();
  closeCommandPalette();

  if (text.startsWith('/') && attachments.length === 0) {
    handleSlash(text).catch((err) => {
      showSystem('Command failed: ' + (err.message || err));
    });
  } else {
    sendPrompt(text, attachments);
  }
}

// sendBtn event listener moved to init()

// ─── Buttons ─────────────────────────────────────────────────────────────
// Button event listeners moved to init() to ensure DOM is loaded

// ─── Message Search (Cmd/Ctrl+F) ─────────────────────────────────────────
(function initSearch() {
  const searchBar = document.getElementById('search-bar');
  const searchInput = document.getElementById('search-input');
  const searchClose = document.getElementById('search-close');
  const searchPrev = document.getElementById('search-prev');
  const searchNext = document.getElementById('search-next');
  const searchCount = document.getElementById('search-count');

  let highlights = [];
  let currentIdx = -1;

  function openSearch() {
    searchBar.classList.remove('hidden');
    searchBar.classList.add('visible');
    searchInput.focus();
    searchInput.select();
  }

  function closeSearch() {
    searchBar.classList.remove('visible');
    searchBar.classList.add('hidden');
    clearHighlights();
    searchInput.value = '';
    searchCount.textContent = '';
  }

  function clearHighlights() {
    highlights.forEach(el => {
      const parent = el.parentNode;
      if (parent) {
        parent.replaceChild(document.createTextNode(el.textContent), el);
        parent.normalize();
      }
    });
    highlights = [];
    currentIdx = -1;
  }

  function doSearch(query) {
    clearHighlights();
    if (!query) { searchCount.textContent = ''; return; }

    const chatArea = document.getElementById('messages');
    const walker = document.createTreeWalker(chatArea, NodeFilter.SHOW_TEXT, null);
    const textNodes = [];
    while (walker.nextNode()) textNodes.push(walker.currentNode);

    const lowerQ = query.toLowerCase();
    textNodes.forEach(node => {
      const text = node.textContent;
      const lower = text.toLowerCase();
      let idx = lower.indexOf(lowerQ);
      if (idx === -1) return;

      const frag = document.createDocumentFragment();
      let lastIdx = 0;
      while (idx !== -1) {
        frag.appendChild(document.createTextNode(text.slice(lastIdx, idx)));
        const mark = document.createElement('mark');
        mark.className = 'search-highlight';
        mark.textContent = text.slice(idx, idx + query.length);
        frag.appendChild(mark);
        highlights.push(mark);
        lastIdx = idx + query.length;
        idx = lower.indexOf(lowerQ, lastIdx);
      }
      frag.appendChild(document.createTextNode(text.slice(lastIdx)));
      node.parentNode.replaceChild(frag, node);
    });

    searchCount.textContent = highlights.length ? `1/${highlights.length}` : '0';
    if (highlights.length) { currentIdx = 0; scrollToHighlight(); }
  }

  function scrollToHighlight() {
    highlights.forEach((el, i) => el.classList.toggle('active', i === currentIdx));
    if (highlights[currentIdx]) {
      // Expand any collapsed ancestor turns so the match is visible
      let ancestor = highlights[currentIdx].parentElement;
      while (ancestor && ancestor !== document.body) {
        if (ancestor.classList.contains('turn') && ancestor.classList.contains('collapsed')) {
          ancestor.classList.remove('collapsed');
        }
        ancestor = ancestor.parentElement;
      }
      highlights[currentIdx].scrollIntoView({ block: 'center', behavior: 'smooth' });
      searchCount.textContent = `${currentIdx + 1}/${highlights.length}`;
    }
  }

  function nextMatch() { if (!highlights.length) return; currentIdx = (currentIdx + 1) % highlights.length; scrollToHighlight(); }
  function prevMatch() { if (!highlights.length) return; currentIdx = (currentIdx - 1 + highlights.length) % highlights.length; scrollToHighlight(); }

  // Event listeners
  searchClose.addEventListener('click', closeSearch);
  searchPrev.addEventListener('click', prevMatch);
  searchNext.addEventListener('click', nextMatch);

  let searchTimeout;
  searchInput.addEventListener('input', () => {
    clearTimeout(searchTimeout);
    searchTimeout = setTimeout(() => doSearch(searchInput.value), 200);
  });
  searchInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.shiftKey ? prevMatch() : nextMatch(); e.preventDefault(); }
    if (e.key === 'Escape') { closeSearch(); e.preventDefault(); }
  });

  // Global shortcut: Cmd+F (Mac) / Ctrl+F (Win/Linux)
  // Note: On macOS Electron intercepts Cmd+F via menu accelerator,
  // so we also listen for IPC 'open-search' from main process.
  document.addEventListener('keydown', (e) => {
    const isMac = navigator.platform.toUpperCase().indexOf('MAC') >= 0;
    const mod = isMac ? e.metaKey : e.ctrlKey;
    if (mod && e.key === 'f') {
      e.preventDefault();
      openSearch();
    }
    if (e.key === 'Escape' && searchBar.classList.contains('visible')) {
      e.preventDefault();
      closeSearch();
    }
  });

  // Listen for IPC from main process (menu accelerator on macOS)
  if (window.zeroAgent && window.zeroAgent.onOpenSearch) {
    window.zeroAgent.onOpenSearch(() => openSearch());
  }
})();

// ─── Drawer Controls ──────────────────────────────────────────────────────
function toggleLeftDrawer() {
  state.leftDrawerCollapsed = !state.leftDrawerCollapsed;
  localStorage.setItem('leftDrawerCollapsed', state.leftDrawerCollapsed);
  if (state.leftDrawerCollapsed) {
    leftDrawer.classList.add('collapsed');
  } else {
    leftDrawer.classList.remove('collapsed');
  }
}

function toggleRightDrawer() {
  state.rightDrawerCollapsed = !state.rightDrawerCollapsed;
  if (state.rightDrawerCollapsed) {
    rightDrawer.classList.add('collapsed');
  } else {
    rightDrawer.classList.remove('collapsed');
  }
}

// ─── Model Picker ─────────────────────────────────────────────────────────
function openModelPicker() {
  if (!state.modelProfiles || state.modelProfiles.length === 0) {
    showError('No models available');
    return;
  }

  modelList.innerHTML = '';
  const sess = state.sessions.get(state.activeId);
  const currentModel = sess?.modelOverride || state.defaultConfig.llmNo || 0;

  state.modelProfiles.forEach((profile, idx) => {
    const item = document.createElement('div');
    item.className = 'model-item';
    if (currentModel === idx || currentModel === profile.name) {
      item.classList.add('active');
    }

    item.innerHTML = `
      <div class="model-item-info">
        <div class="model-item-name">${escapeHtml(profile.name || `Model ${idx}`)}</div>
        <div class="model-item-meta">${escapeHtml(profile.provider || '')} ${escapeHtml(profile.model || '')}</div>
      </div>
      <span class="model-item-check">✓</span>
    `;

    item.addEventListener('click', async () => {
      await switchModel(idx, profile.name);
      modelPickerModal.classList.add('hidden');
    });

    modelList.appendChild(item);
  });

  modelPickerModal.classList.remove('hidden');
}

function closeModelPicker() {
  modelPickerModal.classList.add('hidden');
}

async function switchModel(modelNo, modelName) {
  const sess = state.sessions.get(state.activeId);
  if (!sess || !sess.bridgeSessionId) return;

  try {
    await window.zeroAgent.rpc('session/model', {
      sessionId: sess.bridgeSessionId,
      modelNo,
      modelName
    });
    sess.modelOverride = modelName || String(modelNo);
    updateModelStatus();
  } catch (err) {
    showError('Failed to switch model: ' + (err.message || err));
  }
}

// ─── Token Display ────────────────────────────────────────────────────────
function updateModelStatus() {
  const sess = state.sessions.get(state.activeId);
  if (!sess) {
    currentModelEl.textContent = 'No session';
    tokenUsageEl.textContent = '0 / 0';
    return;
  }

  const modelName = sess.modelOverride || 'Default';
  currentModelEl.textContent = modelName;

  const usage = sess.tokenUsage || { total: 0, limit: 200000, cacheMetricsAvailable: false, cacheHitRate: 0 };
  const totalK = Math.round(usage.total / 100) / 10;
  const limitK = Math.round(usage.limit / 1000);
  const cacheStatus = usage.cacheMetricsAvailable
    ? `${Number(usage.cacheHitRate || 0).toFixed(1)}%`
    : 'n/a';
  tokenUsageEl.textContent = `${usage.contextEstimated ? '≈' : ''}${totalK}K / ${limitK}K · Cache: ${cacheStatus}`;

  const percent = usage.limit > 0 ? (usage.total / usage.limit) * 100 : 0;
  tokenUsageEl.className = 'token-info';
  if (percent > 95) tokenUsageEl.classList.add('error');
  else if (percent > 80) tokenUsageEl.classList.add('warn');
}

// ─── Agent Panel ──────────────────────────────────────────────────────────
function renderAgentPanel() {
  const sess = state.sessions.get(state.activeId);
  const agents = sess ? (state.activeAgents.get(sess.id) || []) : [];

  if (agents.length === 0) {
    agentList.innerHTML = '<div class="empty-state-small"><span>No active agents</span></div>';
    return;
  }

  agentList.innerHTML = '';
  agents.forEach(agent => {
    const card = document.createElement('div');
    card.className = 'agent-card';
    card.dataset.agentId = agent.id;

    // Make card clickable to view agent's context/output
    card.style.cursor = 'pointer';
    card.addEventListener('click', (e) => {
      if (!e.target.closest('button')) {
        showAgentContext(agent);
      }
    });

    const statusText = agent.status || 'running';
    const statusClass = statusText === 'failed'
      ? 'error'
      : (statusText === 'waiting' ? 'running' : statusText);
    const elapsed = agent.created_at ? Math.round((Date.now() / 1000 - agent.created_at) / 60) : 0;

    card.innerHTML = `
      <div class="agent-card-header">
        <span class="agent-card-title">${escapeHtml(agent.name || agent.type || 'Agent')}</span>
        <span class="agent-card-status ${statusClass}">${escapeHtml(statusText)}</span>
      </div>
      <div class="agent-card-meta">
        <div>Type: ${escapeHtml(agent.type || 'unknown')}</div>
        <div>Runtime: ${elapsed}m</div>
        ${agent.task_dir ? '<div>Task: ' + escapeHtml(agent.task_dir) + '</div>' : ''}
      </div>
      ${(agent.status === 'running' || agent.status === 'waiting') && (agent.type === 'session-agent' || agent.pid) ? '<div class="agent-card-actions"><button class="btn btn-sm" data-agent-id="' + agent.id + '">Cancel</button></div>' : ''}
    `;

    const cancelBtn = card.querySelector('[data-agent-id]');
    if (cancelBtn) {
      cancelBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        cancelAgent(sess.bridgeSessionId, agent.id);
      });
    }

    agentList.appendChild(card);
  });
}

function showAgentContext(agent) {
  const details = [
    `Agent: ${agent.name || agent.id}`,
    `Type: ${agent.type || 'unknown'}`,
    `Status: ${agent.status || 'unknown'}`,
    agent.pid ? `PID: ${agent.pid}` : '',
    agent.task_dir ? `Task directory: ${agent.task_dir}` : '',
    agent.output_path ? `Output: ${agent.output_path}` : '',
    agent.reason ? `Reason: ${agent.reason}` : '',
  ].filter(Boolean);
  showSystem(details.join('\n'));
}

async function cancelAgent(sessionId, agentId) {
  const sess = findSessionByBridgeId(sessionId);
  const cancelToken = sess ? (agentRefreshTokens.get(sess.id) || 0) + 1 : 0;
  if (sess) agentRefreshTokens.set(sess.id, cancelToken);
  try {
    const response = await window.zeroAgent.rpc('session/agent/cancel', { sessionId, agentId });
    if (sess && (
      agentRefreshTokens.get(sess.id) !== cancelToken ||
      state.sessions.get(sess.id) !== sess
    )) return;
    if (Array.isArray(response?.agents)) {
      replaceSessionAgents(sess, response.agents);
    } else {
      await refreshSessionAgents(sess);
    }
    if (sess && isActiveSession(sess)) renderAgentPanel();
  } catch (err) {
    showError('Failed to cancel agent: ' + (err.message || err));
  }
}
// ─── Init ────────────────────────────────────────────────────────────────
// IME composition fix
let _imeComposing = false;
const imagePreviews = document.getElementById('image-previews');

(async function init() {
  // Initialize DOM refs
  messagesEl = $('messages');
  inputEl = $('input');
  sendBtn = $('send-btn');
  sessionListEl = $('session-list');
  sessionTitleEl = $('session-title');
  statusBadge = $('status-badge');
  statusText = $('status-text');
  errorBanner = $('error-banner');
  commandPaletteEl = $('command-palette');
  leftDrawer = $('left-drawer');
  rightDrawer = $('right-drawer');
  agentList = $('agent-list');
  modelStatus = $('model-status');
  currentModelEl = $('current-model');
  tokenUsageEl = $('token-usage');
  modelPickerModal = $('model-picker-modal');
  modelList = $('model-list');
  channelSettingsModal = $('channel-settings-modal');
  channelListEl = $('channel-list');
  channelSettingsBtn = $('channel-settings-btn');
  memorySettingsModal = $('memory-settings-modal');
  memorySettingsBtn = $('memory-settings-btn');
  memoryProfileInput = $('memory-profile-input');
  memorySettingsError = $('memory-settings-error');
  memorySettingsSaveBtn = $('memory-settings-save');
  memoryPreferencesListEl = $('memory-preferences-list');
  memoryPreferenceScopeEl = $('memory-preference-scope');
  memoryPreferenceProjectEl = $('memory-preference-project');
  memoryPreferenceTaskEl = $('memory-preference-task');
  memoryPreferenceKeyEl = $('memory-preference-key');
  memoryPreferenceValueEl = $('memory-preference-value');
  memoryPreferenceAddBtn = $('memory-preference-add');
  _setMemoryProfileLoaded(false);
  channelConfigModal = $('channel-config-modal');
  channelConfigTitle = $('channel-config-title');
  channelConfigForm = $('channel-config-form');
  wechatQrPanel = $('wechat-qr-panel');
  wechatQrImage = $('wechat-qr-image');
  wechatQrStatus = $('wechat-qr-status');
  channelConfigError = $('channel-config-error');

  // Add platform class to body for platform-specific CSS
  const platform = (window.zeroAgent && window.zeroAgent.platform) || process.platform || 'unknown';
  document.body.classList.add('platform-' + platform);

  try {
    const saved = await window.zeroAgent.getConfig();
    Object.assign(state.defaultConfig, saved);
  } catch (err) {
    addDiagnostic('error', 'Failed to load settings', err);
    showError('Failed to load settings; using defaults: ' + (err.message || err));
  }
  applyTheme();
  await loadModelProfiles();
  updateSendButton();
  inputEl.focus();

  // Restore group metadata persisted locally (names/collapsed state)
  loadSessionGroups();

  // ─── Input Event Listeners ──────────────────────────────────────────────
  inputEl.addEventListener('input', () => {
    inputEl.style.height = 'auto';
    inputEl.style.height = Math.min(inputEl.scrollHeight, 200) + 'px';
    updateSendButton();
    updateCommandPalette();
  });

  inputEl.addEventListener('compositionstart', () => { _imeComposing = true; });
  inputEl.addEventListener('compositionend', () => { _imeComposing = false; });

  inputEl.addEventListener('keydown', (e) => {
    if (!commandPaletteEl.classList.contains('hidden')) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        moveCommandPalette(1);
        return;
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault();
        moveCommandPalette(-1);
        return;
      }
      if (e.key === 'Tab') {
        e.preventDefault();
        applyCommandSuggestion(commandPaletteItems[commandPaletteIndex]);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        closeCommandPalette();
        return;
      }
      if (e.key === 'Enter' && !e.shiftKey && commandPaletteItems.length) {
        e.preventDefault();
        if (applyCommandSuggestion(commandPaletteItems[commandPaletteIndex])) submitInput();
        return;
      }
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      if (e.isComposing || _imeComposing || e.keyCode === 229) return;
      e.preventDefault();
      submitInput();
    } else if (e.key === 'Escape' && getActiveSessionRuntime()?.busy) {
      e.preventDefault();
      cancelPrompt();
    }
  });

  inputEl.addEventListener('paste', (e) => {
    const clipboardFiles = [];
    for (const item of Array.from(e.clipboardData?.items || [])) {
      if (item.kind !== 'file') continue;
      const file = item.getAsFile();
      if (file) clipboardFiles.push(file);
    }
    if (!clipboardFiles.length && e.clipboardData?.files?.length) {
      clipboardFiles.push(...Array.from(e.clipboardData.files));
    }
    if (!clipboardFiles.length) return;
    e.preventDefault();
    addFileAttachments(clipboardFiles);
  });

  const fileInput = $('file-input');
  $('attach-btn')?.addEventListener('click', () => fileInput?.click());
  fileInput?.addEventListener('change', () => {
    addFileAttachments(fileInput.files);
    fileInput.value = '';
  });

  const composerEl = $('composer');
  composerEl?.addEventListener('dragover', (e) => {
    if (!e.dataTransfer?.files?.length) return;
    e.preventDefault();
    composerEl.classList.add('drag-over');
  });
  composerEl?.addEventListener('dragleave', () => composerEl.classList.remove('drag-over'));
  composerEl?.addEventListener('drop', (e) => {
    if (!e.dataTransfer?.files?.length) return;
    e.preventDefault();
    composerEl.classList.remove('drag-over');
    addFileAttachments(e.dataTransfer.files);
  });

  sendBtn.addEventListener('click', () => {
    const hasDraft = inputEl.value.trim().length > 0 || pendingAttachments.length > 0;
    if (getActiveSessionRuntime()?.busy && !hasDraft) {
      cancelPrompt().then((ok) => {
        if (ok) showSystem('Stop requested.');
      });
    } else submitInput();
  });

  // ─── Button Event Listeners ────────────────────────────────────────────
  $('new-session-btn')?.addEventListener('click', newSession);
  initWorkbench();

  // ─── Channel Settings ───────────────────────────────────────────────────
  channelSettingsBtn?.addEventListener('click', toggleChannelSettings);
  memorySettingsBtn?.addEventListener('click', openMemorySettings);
  $('close-memory-settings')?.addEventListener('click', closeMemorySettings);
  $('memory-settings-cancel')?.addEventListener('click', closeMemorySettings);
  $('memory-settings-save')?.addEventListener('click', saveMemoryProfile);
  memoryPreferenceAddBtn?.addEventListener('click', addMemoryPreference);
  memoryPreferencesListEl?.addEventListener('click', (event) => {
    const target = event.target?.closest?.('[data-memory-preference-withdraw]');
    if (!target) return;
    withdrawMemoryPreference(Number(target.getAttribute('data-memory-preference-withdraw')));
  });
  memorySettingsModal?.querySelector('.modal-backdrop')?.addEventListener('click', closeMemorySettings);
  $('close-channel-settings')?.addEventListener('click', closeChannelSettings);
  $('channel-settings-done')?.addEventListener('click', closeChannelSettings);
  $('refresh-channel-settings')?.addEventListener('click', () => loadChannelStatuses());
  channelSettingsModal?.querySelector('.modal-backdrop')?.addEventListener('click', closeChannelSettings);
  channelListEl?.addEventListener('change', (event) => {
    const input = event.target;
    if (!input?.dataset?.channelId || !input.dataset.channelAction) return;
    handleChannelToggle(input.dataset.channelId, input.dataset.channelAction, input.checked);
  });
  channelListEl?.addEventListener('click', (event) => {
    const action = event.target?.closest?.('[data-channel-config-id]');
    if (!action) return;
    event.preventDefault();
    openChannelConfig(action.dataset.channelConfigId);
  });
  $('close-channel-config')?.addEventListener('click', closeChannelConfig);
  $('channel-config-cancel')?.addEventListener('click', closeChannelConfig);
  $('channel-config-save')?.addEventListener('click', saveChannelConfig);
  $('wechat-qr-start')?.addEventListener('click', startWechatLogin);
  channelConfigModal?.querySelector('[data-close-channel-config]')?.addEventListener(
    'click',
    closeChannelConfig,
  );
  $('error-dismiss')?.addEventListener('click', hideError);

  // ─── Drawer Toggles ─────────────────────────────────────────────────────
  $('toggle-left-drawer')?.addEventListener('click', toggleLeftDrawer);
  $('toggle-left-drawer-alt')?.addEventListener('click', toggleLeftDrawer);
  $('toggle-right-drawer')?.addEventListener('click', toggleRightDrawer);
  $('toggle-right-drawer-alt')?.addEventListener('click', toggleRightDrawer);
  $('close-right-drawer')?.addEventListener('click', toggleRightDrawer);

  // ─── New group button ───────────────────────────────────────────────────
  $('add-group-btn')?.addEventListener('click', async () => {
    const name = await showPromptDialog({
      title: '新建分组',
      placeholder: '输入分组名称',
      okLabel: '创建',
    });
    if (name === null) return;
    const trimmed = name.trim();
    if (!trimmed) { showError('分组名称不能为空'); return; }
    if (state.sessionGroups.has(trimmed)) { showError(`分组「${trimmed}」已存在`); return; }
    await createGroup(trimmed);
  });

  // ─── Confirm dialog ─────────────────────────────────────────────────────
  $('confirm-ok')?.addEventListener('click', () => closeConfirmDialog(true));
  $('confirm-cancel')?.addEventListener('click', () => closeConfirmDialog(false));
  $('confirm-close')?.addEventListener('click', () => closeConfirmDialog(false));
  document.querySelectorAll('[data-close-confirm]').forEach(el => {
    el.addEventListener('click', () => closeConfirmDialog(false));
  });

  // ─── Prompt dialog ──────────────────────────────────────────────────────
  $('prompt-ok')?.addEventListener('click', () => {
    const input = $('prompt-input');
    closePromptDialog(input.value);
  });
  $('prompt-cancel')?.addEventListener('click', () => closePromptDialog(null));
  $('prompt-close')?.addEventListener('click', () => closePromptDialog(null));
  document.querySelectorAll('[data-close-prompt]').forEach(el => {
    el.addEventListener('click', () => closePromptDialog(null));
  });
  const promptInput = $('prompt-input');
  if (promptInput) {
    promptInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        closePromptDialog(promptInput.value);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        closePromptDialog(null);
      }
    });
  }

  // ─── Session move menu ──────────────────────────────────────────────────
  const sessionMenu = $('session-menu');
  sessionMenu?.querySelector('[data-menu-action="new-group"]')?.addEventListener('click', async () => {
    const target = _sessionMenuSession;
    closeSessionMenu();
    if (!target) return;
    const name = await showPromptDialog({
      title: '新建分组',
      placeholder: '输入分组名称',
      okLabel: '创建',
    });
    if (name === null) return;
    const trimmed = name.trim();
    if (!trimmed) {
      showError('分组名称不能为空');
      return;
    }
    if (state.sessionGroups.has(trimmed)) {
      showError(`分组「${trimmed}」已存在`);
      return;
    }
    try {
      await assignSessionToGroup(target.id, trimmed);
    } catch (_) {
      // assignSessionToGroup already restored state and displayed the error.
    }
  });
  sessionMenu?.querySelector('[data-menu-action="ungroup"]')?.addEventListener('click', async () => {
    const target = _sessionMenuSession;
    closeSessionMenu();
    if (!target) return;
    try {
      await assignSessionToGroup(target.id, null);
    } catch (_) {
      // assignSessionToGroup already restored state and displayed the error.
    }
  });
  document.addEventListener('click', (e) => {
    if (_menuSuppressClick) return;
    if (sessionMenu && !sessionMenu.classList.contains('hidden') && !sessionMenu.contains(e.target)) {
      closeSessionMenu();
    }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (sessionMenu && !sessionMenu.classList.contains('hidden')) {
        e.preventDefault();
        closeSessionMenu({ restoreFocus: true });
      }
    }
  });

  // ─── Model Picker ───────────────────────────────────────────────────────
  modelStatus?.addEventListener('click', openModelPicker);
  $('close-model-picker')?.addEventListener('click', closeModelPicker);
  modelPickerModal?.querySelector('.modal-backdrop')?.addEventListener('click', closeModelPicker);

  // ─── Theme Toggle ───────────────────────────────────────────────────────
  $('theme-toggle-btn')?.addEventListener('click', async () => {
    const cfg = getActiveConfig();
    const current = cfg.theme || 'auto';
    const next = current === 'light' ? 'dark' : (current === 'dark' ? 'auto' : 'light');
    cfg.theme = next;
    applyTheme();
    await window.zeroAgent.saveConfig(cfg);
    showSystem(`Theme → ${next}`);
  });

  // ─── Kernel Hot Restart ─────────────────────────────────────────────────
  $('restart-core-btn')?.addEventListener('click', () => {
    void restartBridge({ restartBackend: true });
  });

  // ─── Keyboard Shortcuts ─────────────────────────────────────────────────
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && channelSettingsModal && !channelSettingsModal.classList.contains('hidden')) {
      e.preventDefault();
      closeChannelSettings();
      return;
    }
    if (e.key === 'Escape' && channelConfigModal && !channelConfigModal.classList.contains('hidden')) {
      e.preventDefault();
      closeChannelConfig();
      return;
    }
    // Cmd/Ctrl+B - Toggle left drawer
    if ((e.metaKey || e.ctrlKey) && e.key === 'b' && !e.shiftKey && !e.altKey) {
      e.preventDefault();
      toggleLeftDrawer();
    }
    // Cmd/Ctrl+Alt+B - Toggle right drawer
    if ((e.metaKey || e.ctrlKey) && e.altKey && e.key === 'b') {
      e.preventDefault();
      toggleRightDrawer();
    }
    // Cmd/Ctrl+K - Open model picker
    if ((e.metaKey || e.ctrlKey) && e.key === 'k' && !inputEl.matches(':focus')) {
      e.preventDefault();
      openModelPicker();
    }
  });

  // ─── Initialize UI ──────────────────────────────────────────────────────
  renderSessionList();
  updateModelStatus();
  renderAgentPanel();
})();
