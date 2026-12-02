/* ThinkBuddy 手机端逻辑层
 * ---------------------------------------------------------------------------
 * 功能面严格按产品表裁剪：
 *   可做：chat(含 persona) / mastery_path·practice·question / immersive_reading /
 *         ask_questions / 技能 / 专家 / 拍照
 *   只读消费（只渲染、不发起）：visualize(SVG·Chart·Mermaid) /
 *         math_animator(Manim 视频) / video_lesson(Remotion+TTS 视频)
 *   不做：deep_research / deep_solve / co_writer / exec / 本地 CLI subagent /
 *         MCP 工具链 / 伙伴(partner) / SSH 远程
 *
 * 页面被原生层通过 shouldInterceptRequest 注入到 Next standalone 的同源
 * origin 下，因此 /api/* 与 /ws 直接走 web/proxy.ts 的重写，无 CORS 问题。
 *
 * UI v2：消息统一为 .msg > .msg-body > (.turn-process / .msg-inner / .msg-foot)
 * 骨架；thinking / tool / stage 事件渲染成 dsh-Go 风格的逐行可折叠「过程条」，
 * 本轮结束后自动收成一行摘要。历史会话按时间分组为卡片列表。
 */
(function () {
  'use strict';

  // ── 常量 ────────────────────────────────────────────────────────
  var CAPABILITIES = {
    chat: 'chat',
    ask: 'ask_questions',
    reading: 'immersive_reading'
  };
  // 只读消费：这些名字不出现在任何发起入口里，只在结果渲染中被识别。
  var READONLY_RENDERERS = ['visualize', 'math_animator', 'video_lesson'];

  var SEND_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M6 11l6-6 6 6"/></svg>';
  var STOP_ICON = '<svg viewBox="0 0 24 24" fill="currentColor"><rect x="7" y="7" width="10" height="10" rx="2"/></svg>';

  var $ = function (id) { return document.getElementById(id); };
  var hasBridge = function () { return typeof window.ThinkBuddy !== 'undefined'; };
  var uid = function () {
    return 'm-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 8);
  };

  // ── 状态 ────────────────────────────────────────────────────────
  var activeTab = 0;
  var activeCapability = CAPABILITIES.chat;
  var sessionId = null;
  var turnId = null;
  var lastSeq = 0;
  // 停止生成：abortedTurnId 屏蔽迟到帧；cancelPending 处理「还没拿到 turnId」。
  var abortedTurnId = null;
  var cancelPending = false;
  var ws = null;
  var streaming = false;
  var assistantNode = null;
  var pendingPhoto = null;
  var selectedSkills = [];
  var selectedPersona = null;
  var loaded = { practice: false, skills: false, experts: false, sessions: false };

  // 当前轮的「深度思考」文字流状态。
  // processParagraphs 保存聚合后的段落原文：thinking 的逐 token delta 会追加到
  // 当前段落，只有显式换行、工具/阶段事件才另起一段，避免一个单词占一行。
  var processNode = null;
  var processParagraphs = [];
  var processSteps = 0;
  var processHasError = false;
  var turnStartedAt = 0;
  var sessionsCache = [];

  // 待答问题（wait_for_input / ask_user）：题目、已选答案、卡片节点、等待计时
  var pendingAsk = null;
  var askTimerId = null;

  // 「我的」页 / 设置面板状态
  var accountState = { logged: false, name: '', endpoint: '', count: 0 };
  var engineReady = null;   // null=未检测，true/false=后端是否在线
  var uiCache = null;       // /api/settings 的 ui 段缓存
  var modelOptions = [];    // /api/settings/llm-options 结果
  var modelActive = '';     // 账号默认模型 id（后端 active.model_id）
  var modelActiveProfile = '';  // 账号默认 profile（后端 active.profile_id）
  var selectedLLM = null;   // 用户手动选择 {profile_id, model_id, model_name}；null=跟随默认

  // 单色设计：主题色板只提供黑白灰阶，界面永不出现彩色强调。
  // 与原生 MainActivity.THEME_COLORS / THEME_NAMES 一一对应。
  var THEME_PRESETS = [
    { name: '墨黑', color: '#111827' },
    { name: '纯黑', color: '#000000' },
    { name: '玄灰', color: '#1F2937' },
    { name: '深灰', color: '#374151' },
    { name: '岩灰', color: '#4B5563' },
    { name: '石板', color: '#0F172A' }
  ];

  // ── 小工具 ──────────────────────────────────────────────────────
  function toast(message) {
    var node = $('toast');
    if (!node) return;
    node.textContent = message;
    node.classList.remove('hidden');
    clearTimeout(toast._timer);
    toast._timer = setTimeout(function () { node.classList.add('hidden'); }, 2600);
  }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function pick(obj) {
    for (var i = 1; i < arguments.length; i++) {
      var key = arguments[i];
      if (obj && obj[key] !== undefined && obj[key] !== null && obj[key] !== '') return obj[key];
    }
    return '';
  }

  function arr(value) { return Array.isArray(value) ? value : []; }

  function safeText(value) {
    if (value === null || value === undefined) return '';
    if (typeof value === 'string') return value;
    if (typeof value === 'object') {
      return String(pick(value, 'content', 'text', 'title', 'name', 'label', 'question', 'prompt') || '');
    }
    return String(value);
  }

  function hexToRgb(hex) {
    var s = String(hex || '').trim();
    if (s.charAt(0) === '#') s = s.slice(1);
    if (s.length === 3) s = s[0] + s[0] + s[1] + s[1] + s[2] + s[2];
    if (!/^[0-9a-fA-F]{6}$/.test(s)) return null;
    return [parseInt(s.slice(0, 2), 16), parseInt(s.slice(2, 4), 16), parseInt(s.slice(4, 6), 16)];
  }

  async function apiGet(paths) {
    var list = Array.isArray(paths) ? paths : [paths];
    for (var i = 0; i < list.length; i++) {
      try {
        var res = await fetch(list[i], { headers: { Accept: 'application/json' } });
        if (res.ok) return await res.json();
      } catch (_) { /* 试下一个候选路径 */ }
    }
    return null;
  }

  async function apiPost(paths, body) {
    var list = Array.isArray(paths) ? paths : [paths];
    for (var i = 0; i < list.length; i++) {
      try {
        var res = await fetch(list[i], {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify(body)
        });
        if (res.ok) return await res.json().catch(function () { return {}; });
      } catch (_) { /* 试下一个候选 */ }
    }
    return null;
  }

  // 单色设计：原生 theme() 只提供背景/前景这类中性基准色。
  // primary 一律忽略，避免旧版彩色主题把靛蓝重新写回 --accent。
  function applyTheme() {
    var t = null;
    if (hasBridge() && window.ThinkBuddy.theme) {
      try { t = JSON.parse(window.ThinkBuddy.theme()); } catch (_) { t = null; }
    }
    var root = document.documentElement.style;
    var map = {
      bg: 'bg', surface: 'surface',
      text: 'text', textSub: 'sub', divider: 'divider'
    };
    if (t) {
      Object.keys(map).forEach(function (key) {
        if (t[key]) root.setProperty('--' + map[key], t[key]);
      });
    }
    // 无 Bridge（浏览器预览）时以纯白为默认；真机由 theme() 的 bg 决定，
    // 因此只有手机系统处于深色模式才会落到 dark。
    var bg = (t && t.bg) || '#FFFFFF';
    var rgb = hexToRgb(bg);
    var lum = rgb ? (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) : 255;
    document.documentElement.setAttribute('data-theme', lum > 140 ? 'light' : 'dark');
  }

  function setConn(text) {
    var node = $('connState');
    if (!node) return;          // 早期 DOM 缺失时静默，不能让连接状态盖掉 bind()
    node.textContent = text;
    var dot = $('connDot');
    if (!dot) return;
    dot.classList.toggle('online', text === '已连接');
    dot.classList.toggle('busy', !dot.classList.contains('online') && /连接|重连/.test(text));
  }

  // ── Tokengine 账号状态 ──────────────────────────────────────────
  // 登录门放行后 WebView 不会自动重载，所以这个函数必须可重复调用：
  // 进「我的」Tab、pageshow、原生 refresh() 都会重新同步一次。
  function accountBridgeInfo() {
    if (!hasBridge() || !window.ThinkBuddy.accountInfo) return null;
    try {
      var raw = window.ThinkBuddy.accountInfo();
      var parsed = typeof raw === 'string' ? JSON.parse(raw) : raw;
      return parsed && typeof parsed === 'object' ? parsed : null;
    } catch (_) { return null; }
  }

  function syncAccountState() {
    var nameEl = $('accountName'), subEl = $('accountSub');
    if (!nameEl || !subEl) return;

    var info = accountBridgeInfo();
    var logged = (info && typeof info.logged_in === 'boolean')
      ? info.logged_in
      : !!(hasBridge() && window.ThinkBuddy.isLoggedIn && window.ThinkBuddy.isLoggedIn());

    var name = logged ? (safeText(info && info.name) || 'Tokengine') : '未登录';
    var endpoint = logged ? safeText(info && info.endpoint) : '';
    var count = logged ? (Number(info && info.model_count) || 0) : 0;

    nameEl.textContent = name;
    subEl.textContent = !logged
      ? '点击登录 Tokengine'
      : (count > 0 ? count + ' 个模型可用' : '已连接，正在同步模型');

    var avatar = $('accountAvatar');
    if (avatar) avatar.classList.toggle('is-on', logged);
    var action = $('accountAction');
    if (action) action.textContent = logged ? '切换' : '登录';

    var meta = $('accountMeta');
    if (meta) {
      var host = endpoint.replace(/^https?:\/\//, '').replace(/\/+$/, '');
      meta.textContent = host ? '中继 · ' + host : (logged ? '本地运行时' : '');
      meta.classList.toggle('hidden', !meta.textContent);
    }

    var metricModels = $('metricModels');
    if (metricModels) metricModels.textContent = logged ? String(count) : '—';

    // 「模型」行右侧：账号同步时还没有模型名，先用数量占位；
    // 打开模型抽屉后 loadModels() 会把它换成当前模型的真实名称。
    var modelCurrent = $('modelCurrent');
    if (modelCurrent && (!modelCurrent.textContent || modelCurrent.textContent === '—')) {
      modelCurrent.textContent = logged ? (count ? count + ' 个可用' : '已同步') : '—';
    }

    accountState = { logged: logged, name: name, endpoint: endpoint, count: count };
    refreshProfileHints();
  }

  // 「我的」页右侧提示：跟着真实状态走，不写死文案。
  function refreshProfileHints() {
    var appear = $('appearanceHint');
    if (appear) appear.textContent = themePresetName() + ' · ' + Math.round(fontScale() * 100) + '%';
    var host = $('hostHint');
    if (host) {
      host.textContent = engineReady === true ? '引擎就绪'
        : (engineReady === false ? '引擎未连接' : '运行时 · 日志');
    }
  }

  function syncVersion() {
    var label = $('versionLabel');
    if (!label) return;
    var v = (hasBridge() && window.ThinkBuddy.version) ? safeText(window.ThinkBuddy.version()) : '';
    label.textContent = v ? 'v' + v.replace(/^v/i, '') : '—';
  }

  async function syncEngineState() {
    var data = await apiGet(['/api/system/status']);
    engineReady = !!(data && data.backend && data.backend.status === 'online');
    var metric = $('metricEngine');
    if (metric) metric.textContent = engineReady ? '就绪' : '离线';
    refreshProfileHints();
  }

  // ── WebSocket（/ws v2.0） ───────────────────────────────────────
  function wsSend(payload) {
    if (!ws || ws.readyState !== 1) { toast('连接未就绪，正在重连…'); connect(); return false; }
    ws.send(JSON.stringify(payload));
    return true;
  }

  function connect() {
    if (ws && (ws.readyState === 0 || ws.readyState === 1)) return;
    var scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    try { ws = new WebSocket(scheme + '//' + location.host + '/ws'); }
    catch (e) { setConn('无法建立连接'); return; }

    ws.onopen = function () {
      // 注意：这里所有副作用必须用 try/catch 包起来，任何一句抛错都会中断
      // subscribe_session / resume_from 的发送，表现就是「消息发出去但没回复」。
      try { setConn('已连接'); } catch (_) { /* 状态点元素不存在时静默 */ }
      try {
        if (turnId && lastSeq > 0) {
          wsSend({ type: 'resume_from', protocol_version: '2.0', turn_id: turnId, seq: lastSeq });
        } else if (sessionId) {
          wsSend({ type: 'subscribe_session', protocol_version: '2.0', session_id: sessionId, after_seq: 0 });
        }
      } catch (_) { /* 发送失败会在 onclose 里重连 */ }
    };
    ws.onmessage = function (event) {
      try { handleFrame(JSON.parse(event.data)); } catch (_) { /* 忽略坏帧 */ }
    };
    ws.onerror = function () { try { setConn('连接异常'); } catch (_) { /* 静默 */ } };
    ws.onclose = function () {
      // 关键：ws=null 和重连必须在 setConn 之前执行，否则 setConn 抛错会让
      // 「连接死掉后再也不重连」，表现就是发消息完全没反应。
      ws = null;
      try { setConn('已断开，重连中…'); } catch (_) { /* 静默 */ }
      setTimeout(connect, 2000);
    };
  }

  function handleFrame(frame) {
    // 服务端可能直接发事件对象，也可能包一层 {event:...}/{data:...}。
    var ev = frame.event || frame.data || frame;
    var type = ev.type || frame.type;
    if (!type) return;
    var content = pick(ev, 'content', 'text', 'delta', 'message') || pick(frame, 'content', 'text') || '';
    var meta = ev.metadata || ev.meta || frame.metadata || {};
    var seq = Number(ev.seq !== undefined ? ev.seq : (frame.seq || 0));
    // 切到别的会话后，原会话的帧仍会从同一条 WS 推来。不按 session 过滤，
    // 它们会被渲染进当前窗口（串台）并改写 turnId。新会话首帧时 sessionId
    // 还是 null，此时放行，交给下面的 session 事件补上真实 id。
    var incomingSession = ev.session_id || frame.session_id || meta.session_id;
    if (incomingSession && sessionId && String(incomingSession) !== String(sessionId)) return;
    var incomingTurn = ev.turn_id || frame.turn_id || meta.turn_id;
    // 用户点过「停止」后，后端可能仍推来该 turn 的迟到帧：忽略它们，
    // 否则会重新建一条 assistant 消息、把复制/发送状态又搅乱。
    if (abortedTurnId && incomingTurn && String(incomingTurn) === String(abortedTurnId)
        && type !== 'done') return;
    // 停止时后端还没回过任何帧（turnId 为空）：记住「待取消」，
    // 等第一个带 turn_id 的帧到达时补发 cancel，真正停掉后端生成。
    if (cancelPending && incomingTurn) {
      cancelPending = false;
      abortedTurnId = incomingTurn;
      wsSend({ type: 'cancel_turn', protocol_version: '2.0', turn_id: incomingTurn, command_id: uid() });
      return;
    }
    if (incomingTurn) turnId = incomingTurn;
    if (seq > 0) {
      if (seq <= lastSeq && type !== 'done') return;   // 幂等：不重复应用旧事件
      lastSeq = seq;
    }

    switch (type) {
      case 'session':
      case 'session_meta': {
        var sid = ev.session_id || frame.session_id || meta.session_id;
        if (sid) { sessionId = sid; }
        if (!loaded.sessions) { loaded.sessions = true; loadSessions(); }
        break;
      }
      case 'content':
        appendAssistant(safeText(content), 'content');
        break;
      case 'thinking':
        appendAssistant(safeText(content), 'thinking');
        break;
      case 'observation':
        appendAssistant(safeText(content), 'observation');
        break;
      case 'tool_call':
        appendToolCard('调用', safeText(pick(meta, 'name', 'tool', 'stage', 'label')) || safeText(content));
        break;
      case 'tool_result':
        appendToolCard('结果', safeText(pick(meta, 'name', 'tool', 'stage', 'label')) || safeText(content));
        break;
      case 'stage_start':
      case 'stage_end':
        appendToolCard('阶段', safeText(pick(meta, 'name', 'stage', 'label')) || safeText(content));
        break;
      case 'progress':
        appendToolCard('进度', safeText(pick(meta, 'name', 'stage', 'label')) || safeText(content));
        break;
      case 'sources':
        appendToolCard('引用', safeText(content) || '已检索到参考资料');
        break;
      case 'result':
        // content 帧是流式的，result 帧带完整正文：只在还没收到任何流式
        // 正文时补写，否则会出现「同一段回答贴两遍」。
        if (assistantNode) {
          if (content && !answerRaw.trim()) {
            answerRaw = safeText(content);
            scheduleAnswerRender();
          }
          var fileHost = assistantNode.querySelector('.msg-files');
          if (fileHost) {
            renderArtifacts(fileHost, meta, safeText(content) || answerRaw);
            renderRich(fileHost, safeText(content), meta);
          }
        }
        break;
      case 'wait_for_input':
        showAnswerCard(safeText(content) || safeText(pick(meta, 'question', 'prompt')), meta);
        break;
      case 'error':
        appendToolCard('错误', safeText(content) || safeText(pick(meta, 'message', 'error')), 'error');
        hintAccountError(ev.error_code);
        finishTurn();
        break;
      case 'protocol_error':
        appendToolCard('协议错误', safeText(pick(ev, 'message', 'error')) || safeText(content), 'error');
        hintAccountError(ev.error_code);
        finishTurn();
        break;
      case 'command_ack':
        if (ev.accepted === false || ev.ok === false) {
          toast('命令被服务端拒绝');
          finishTurn();
        }
        break;
      case 'pong':
      case 'active_turn_info':
        break;
      case 'done':
        finishTurn();
        break;
      default:
        break;
    }
  }

  // 没有可用模型时不要只丢一句英文错误：手机端的登录入口在原生设置里。
  function hintAccountError(code) {
    if (code !== 'no_llm_access' && code !== 'missing_provider_credentials') return;
    toast('还没有可用模型：请在设置里登录 Tokengine');
    if (hasBridge() && window.ThinkBuddy.openSettings) window.ThinkBuddy.openSettings();
  }

  // ── 消息 DOM 骨架 ───────────────────────────────────────────────
  // 旧版 ensureAssistant 只创建 <div class="msg assistant">，却在别处
  // querySelector('.msg-body') / ('.msg-inner')，全部返回 null 并抛错，
  // 导致工具卡、答案卡、富媒体全部静默丢失。这里统一补齐完整骨架。
  function makeProcess() {
    var block = el('div', 'think-block open');
    var head = el('button', 'think-head');
    head.type = 'button';
    head.setAttribute('aria-expanded', 'true');
    var icon = el('span', 'think-icon spin', '◌');
    var label = el('span', 'think-label', '深度思考中…');
    var caret = el('span', 'think-caret', '⌄');
    head.appendChild(icon);
    head.appendChild(label);
    head.appendChild(caret);
    head.onclick = function () {
      var open = block.classList.toggle('open');
      head.setAttribute('aria-expanded', open ? 'true' : 'false');
    };
    block.appendChild(head);
    block.appendChild(el('div', 'think-stream'));
    return block;
  }

  function ensureAssistant() {
    if (assistantNode && assistantNode.isConnected) return assistantNode;
    // 首次回复时清掉欢迎空态（元素可能在改版后缺失，做空值保护）
    var empty = $('emptyState');
    if (empty) empty.remove();
    var hero = $('hero');
    if (hero) hero.classList.add('hidden');
    $('messages').classList.remove('hidden');

    var node = el('div', 'msg assistant');
    var meta = el('div', 'msg-meta');
    meta.appendChild(el('span', 'avatar', '✦'));
    meta.appendChild(el('span', '', 'ThinkBuddy'));

    var body = el('div', 'msg-body');
    var proc = makeProcess();
    var inner = el('div', 'msg-inner');
    var files = el('div', 'msg-files');      // 生成文件卡片（可点击下载/打开）
    var foot = el('div', 'msg-foot hidden');
    body.appendChild(proc);
    body.appendChild(inner);
    body.appendChild(files);
    body.appendChild(foot);
    node.appendChild(meta);
    node.appendChild(body);
    $('messages').appendChild(node);

    assistantNode = node;
    processNode = proc;
    processParagraphs = [];
    processSteps = 0;
    processHasError = false;
    answerRaw = '';                 // 新一轮：清空上一轮累积的 Markdown 原文
    turnStartedAt = Date.now();
    return node;
  }

  function updateProcessHead(done) {
    if (!processNode || !processNode.isConnected) return;
    var icon = processNode.querySelector('.think-icon');
    var label = processNode.querySelector('.think-label');
    var secs = Math.max(1, Math.round((Date.now() - (turnStartedAt || Date.now())) / 1000));
    if (done) {
      icon.textContent = processHasError ? '!' : '✓';
      icon.classList.remove('spin');
      label.textContent = (processHasError ? '思考中断' : '已思考') + ' · ' + secs + ' 秒';
    } else {
      icon.textContent = '◌';
      icon.classList.add('spin');
      label.textContent = '深度思考中…';
    }
  }

  // 思考 / 观察 / 工具 / 阶段帧统一汇入「深度思考」卡片。
  // 后端 thinking 是逐 token delta：连续片段追加到同一段落，只有显式换行、
  // 观察帧或工具/阶段事件才另起一段，避免一个单词/一个 token 独占一行。
  function normalizeThoughtParagraph(value) {
    return String(value === null || value === undefined ? '' : value)
      .replace(/\r/g, '')
      .replace(/[ \t]+/g, ' ')
      .replace(/\s+([,，。！？；：、)】」])/g, '$1')
      .replace(/([「（(])\s+/g, '$1')
      .trim();
  }

  function pushThoughtText(value, startNewParagraph) {
    var raw = String(value === null || value === undefined ? '' : value)
      .replace(/\r\n?/g, '\n');
    if (!raw) return;

    // 部分后端会重复发送「截至当前的累计全文」而不是增量片段；检测到前缀
    // 相同的更长快照时直接替换，避免同一段思考被拼接两遍。
    var joined = processParagraphs.join('\n');
    var oldText = normalizeThoughtParagraph(joined.replace(/\n/g, ' '));
    var newText = normalizeThoughtParagraph(raw);
    if (oldText && newText === oldText) return;
    if (oldText && newText.length > oldText.length && newText.indexOf(oldText) === 0) {
      processParagraphs = [raw];
      return;
    }

    var parts = raw.split(/\n+/);
    for (var i = 0; i < parts.length; i++) {
      if (i > 0 || startNewParagraph || !processParagraphs.length) {
        processParagraphs.push(parts[i]);
      } else {
        processParagraphs[processParagraphs.length - 1] += parts[i];
      }
    }
  }

  function renderThoughtStream(stream) {
    if (!stream) return;
    stream.innerHTML = '';
    for (var i = 0; i < processParagraphs.length; i++) {
      var text = normalizeThoughtParagraph(processParagraphs[i]);
      if (!text) continue;
      var paragraph = el('p', 'think-paragraph');
      paragraph.textContent = text;
      stream.appendChild(paragraph);
    }
  }

  function appendThought(text, isError, startNewParagraph) {
    ensureAssistant();
    // 迟到的帧可能落在 finishTurn 之后：此时 assistantNode 仍在，但
    // processNode 已被置空，需要补挂一个思考块，避免 querySelector 抛错。
    if (!processNode || !processNode.isConnected) {
      var oldBody = assistantNode && assistantNode.querySelector('.msg-body');
      processNode = makeProcess();
      processParagraphs = [];
      processSteps = 0;
      if (oldBody) {
        var oldInner = oldBody.querySelector('.msg-inner');
        if (oldInner) oldBody.insertBefore(processNode, oldInner);
        else oldBody.appendChild(processNode);
      }
    }
    var value = String(text === null || text === undefined ? '' : text);
    if (!value) return;
    pushThoughtText(value, !!startNewParagraph);
    // 工具/阶段/观察事件自成一段；后面紧跟的 thinking delta 从新段落开始，
    // 否则会粘成「阶段 · 探索The user...」这种没有边界的文字。
    if (startNewParagraph) processParagraphs.push('');
    renderThoughtStream(processNode.querySelector('.think-stream'));
    if (value.trim()) processSteps++;
    if (isError) processHasError = true;
    updateProcessHead(false);
    scrollBottom();
  }

  // ── 轻量 Markdown 渲染（无外部依赖 / 先转义再解析 / 流式安全）──────────
  // 旧版把 content 直接 createTextNode 塞进 DOM，模型输出的 **加粗**、
  // | 表格 | 会原样显示成星号和竖线。这里按块解析成真实 HTML；所有文本
  // 先走 esc()，链接只放行 http/https/同源相对路径，避免生成内容注入脚本。
  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function safeUrl(u) {
    var s = String(u || '').trim();
    if (!s) return '';
    if (/^(https?:\/\/|\/|\.\/|\.\.\/|#)/i.test(s)) return s;
    return '';                       // javascript: / data: 一律拒绝
  }
  function inlineMd(s) {
    var codes = [];
    // 行内代码先保护，避免里面的 * 被当成强调
    s = String(s).replace(/`([^`\n]+)`/g, function (_, c) {
      codes.push('<code class="md-code">' + esc(c) + '</code>');
      return '\u0001' + (codes.length - 1) + '\u0001';
    });
    // 流式过程中末尾可能出现半个 ** / `：剥掉，避免露出裸星号
    if ((s.match(/\*\*/g) || []).length % 2) s = s.replace(/\*\*[^*]*$/, function (m) { return m.slice(2); });
    if (s.charAt(s.length - 1) === '`') s = s.slice(0, -1);
    s = esc(s);
    s = s.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, function (_, alt, u) {
      var url = safeUrl(u); return url ? '<a href="' + esc(url) + '" target="_blank" rel="noopener">' + (alt || '图片') + '</a>' : (alt || '');
    });
    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, function (_, t, u) {
      var url = safeUrl(u); return url ? '<a href="' + esc(url) + '" target="_blank" rel="noopener">' + t + '</a>' : t;
    });
    s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/__([^_]+)__/g, '<strong>$1</strong>');
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
    s = s.replace(/~~([^~]+)~~/g, '<del>$1</del>');
    s = s.replace(/\u0001(\d+)\u0001/g, function (_, i) { return codes[Number(i)] || ''; });
    return s;
  }
  function splitRow(line) {
    var s = line.trim().replace(/^\|/, '').replace(/\|$/, '');
    return s.split('|').map(function (c) { return c.trim(); });
  }
  function isTableSep(line) {
    return /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(line) && /-/.test(line) && /\|/.test(line);
  }
  function renderMarkdown(src) {
    var lines = String(src || '').replace(/\r\n?/g, '\n').split('\n');
    var out = [], i = 0;
    while (i < lines.length) {
      var line = lines[i];
      // 围栏代码块
      if (/^\s*```/.test(line)) {
        var lang = line.replace(/^\s*```/, '').trim();
        var buf = []; i++;
        while (i < lines.length && !/^\s*```/.test(lines[i])) { buf.push(lines[i]); i++; }
        if (i < lines.length) i++;
        out.push('<pre class="md-pre"' + (lang ? ' data-lang="' + esc(lang) + '"' : '') + '><code>' + esc(buf.join('\n')) + '</code></pre>');
        continue;
      }
      // 表格：表头 + 分隔行（流式时分隔行还没到，先降级为无竖线文本）
      if (/^\s*\|/.test(line)) {
        if (i + 1 < lines.length && isTableSep(lines[i + 1])) {
          var head = splitRow(line), aligns = splitRow(lines[i + 1]);
          var rows = []; i += 2;
          while (i < lines.length && /^\s*\|/.test(lines[i]) && !isTableSep(lines[i])) { rows.push(splitRow(lines[i])); i++; }
          var th = head.map(function (c, n) {
            var a = /^:-+:$/.test(aligns[n] || '') ? 'center' : (/-+:$/.test(aligns[n] || '') ? 'right' : 'left');
            return '<th style="text-align:' + a + '">' + inlineMd(c) + '</th>';
          }).join('');
          var tb = rows.map(function (r) {
            return '<tr>' + head.map(function (_, n) {
              var a = /^:-+:$/.test(aligns[n] || '') ? 'center' : (/-+:$/.test(aligns[n] || '') ? 'right' : 'left');
              return '<td style="text-align:' + a + '">' + inlineMd(r[n] || '') + '</td>';
            }).join('') + '</tr>';
          }).join('');
          out.push('<div class="md-table-wrap"><table class="md-table"><thead><tr>' + th + '</tr></thead><tbody>' + tb + '</tbody></table></div>');
        } else {
          // 未成表的表头行：用间隔符代替竖线，别把 | 露给用户
          out.push('<p>' + inlineMd(splitRow(line).join(' · ')) + '</p>'); i++;
        }
        continue;
      }
      // 标题
      var h = line.match(/^\s*(#{1,6})\s+(.*)$/);
      if (h) { out.push('<h' + Math.min(h[1].length + 2, 6) + ' class="md-h">' + inlineMd(h[2]) + '</h' + Math.min(h[1].length + 2, 6) + '>'); i++; continue; }
      // 分割线
      if (/^\s*(?:---+|\*\*\*+|___+)\s*$/.test(line)) { out.push('<hr class="md-hr">'); i++; continue; }
      // 引用
      if (/^\s*>\s?/.test(line)) {
        var q = []; while (i < lines.length && /^\s*>\s?/.test(lines[i])) { q.push(lines[i].replace(/^\s*>\s?/, '')); i++; }
        out.push('<blockquote class="md-quote">' + inlineMd(q.join('<br>')) + '</blockquote>'); continue;
      }
      // 列表（无序 / 有序）
      if (/^\s*(?:[-*+]\s+|\d+[.)]\s+)/.test(line)) {
        var ordered = /^\s*\d+[.)]\s+/.test(line);
        var items = [];
        while (i < lines.length && /^\s*(?:[-*+]\s+|\d+[.)]\s+)/.test(lines[i])) {
          items.push('<li>' + inlineMd(lines[i].replace(/^\s*(?:[-*+]\s+|\d+[.)]\s+)/, '')) + '</li>'); i++;
        }
        out.push('<' + (ordered ? 'ol' : 'ul') + ' class="md-list">' + items.join('') + '</' + (ordered ? 'ol' : 'ul') + '>');
        continue;
      }
      if (!line.trim()) { i++; continue; }
      // 普通段落：连续非空行合并，行间用 <br>
      var para = [];
      while (i < lines.length && lines[i].trim() &&
             !/^\s*(?:```|#{1,6}\s|\||>|[-*+]\s|\d+[.)]\s|---+\s*$)/.test(lines[i])) {
        para.push(lines[i]); i++;
      }
      if (para.length) out.push('<p>' + para.map(inlineMd).join('<br>') + '</p>');
      else i++;   // 兜底，避免死循环
    }
    return out.join('');
  }

  // 当前轮回答的原始 Markdown（流式 delta 累积），每次重渲染整段。
  var answerRaw = '';
  var renderPending = false;
  function scheduleAnswerRender() {
    if (renderPending) return;
    renderPending = true;
    (window.requestAnimationFrame || function (f) { setTimeout(f, 16); })(function () {
      renderPending = false;
      if (!assistantNode || !assistantNode.isConnected) return;
      var inner = assistantNode.querySelector('.msg-inner');
      if (inner) inner.innerHTML = renderMarkdown(stripArtifactPaths(answerRaw));
      var files = assistantNode.querySelector('.msg-files');
      if (files) renderArtifacts(files, null, answerRaw);
      scrollBottom();
    });
  }

  function appendAssistant(text, mode) {
    if (!text) return;
    ensureAssistant();
    if (mode === 'thinking') { appendThought(text); return; }
    if (mode === 'observation') { appendThought(text, false, true); return; }
    answerRaw += text;                       // 累积原文，不再直接塞纯文本节点
    scheduleAnswerRender();
    scrollBottom();
  }

  // ── 生成文件：正文路径 / result 元数据 → 可点击卡片 → 原生保存并打开 ──
  // 模型常把「(outputs/chat/.../春天.docx)」写进回答，旧版只是一行纯文本，
  // 手机上既点不开也找不到。这里统一收成卡片，走同源 /files/outputs/ 下载，
  // 真机交给 Bridge.saveFile 落盘 + ACTION_VIEW 打开，预览环境降级为下载。
  var FILE_EXT = 'docx|doc|pdf|pptx|ppt|xlsx|xls|csv|md|txt|json|html|htm|png|jpe?g|svg|mp4|webm|mp3|wav|zip|py|js|ts';
  var FILE_PATH_RE = new RegExp('(?:outputs|files/outputs)/[^\\s()\\[\\]（）「」`，,;；"\']+\\.(?:' + FILE_EXT + ')\\b', 'gi');

  function encodePath(p) {
    return String(p).split('/').map(function (seg) { return encodeURIComponent(seg); }).join('/');
  }
  function fileNameOf(p) {
    var parts = String(p).split('/');
    try { return decodeURIComponent(parts[parts.length - 1] || ''); }
    catch (_) { return parts[parts.length - 1] || '文件'; }
  }
  function mimeOf(name) {
    var e = String(name).toLowerCase().split('.').pop();
    var map = {
      docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
      doc: 'application/msword', pdf: 'application/pdf',
      pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
      xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      csv: 'text/csv', md: 'text/markdown', txt: 'text/plain', json: 'application/json',
      html: 'text/html', htm: 'text/html', png: 'image/png', jpg: 'image/jpeg',
      jpeg: 'image/jpeg', svg: 'image/svg+xml', mp4: 'video/mp4', webm: 'video/webm',
      mp3: 'audio/mpeg', wav: 'audio/wav', zip: 'application/zip'
    };
    return map[e] || 'application/octet-stream';
  }
  // 后端 read_output 以 user_data_dir 为根，路径形如 outputs/chat/...；
  // 不同版本可能给全 URL、带 /files/outputs/ 前缀或纯相对路径，全部生成候选。
  function outputUrlCandidates(raw) {
    var p = String(raw || '').trim().replace(/\\/g, '/').replace(/^\/+/, '');
    if (!p) return [];
    if (/^https?:\/\//i.test(p)) return [p];
    if (p.indexOf('/files/outputs/') === 0) return ['/' + encodePath(p.replace(/^\//, ''))];
    if (p.indexOf('files/outputs/') === 0) p = p.replace(/^files\/outputs\//, 'outputs/');
    var cands = [];
    if (p.indexOf('outputs/') === 0) {
      cands.push('/files/outputs/' + encodePath(p));                        // 常见：相对 data root
      cands.push('/files/outputs/' + encodePath(p.replace(/^outputs\//, ''))); // 前缀已含 outputs
    } else {
      cands.push('/files/outputs/' + encodePath(p));
      cands.push('/files/outputs/outputs/' + encodePath(p));
    }
    return cands.filter(function (v, i, a) { return a.indexOf(v) === i; });
  }
  function blobToBase64(blob) {
    return new Promise(function (resolve, reject) {
      var r = new FileReader();
      r.onload = function () { resolve(String(r.result).split(',')[1] || ''); };
      r.onerror = reject;
      r.readAsDataURL(blob);
    });
  }
  async function openArtifact(btn, name, urls) {
    if (btn.dataset.busy === '1') return;
    btn.dataset.busy = '1';
    var old = btn.querySelector('.file-card-state');
    if (old) old.textContent = '正在打开…';
    for (var i = 0; i < urls.length; i++) {
      try {
        var res = await fetch(urls[i]);
        if (!res.ok) continue;
        var blob = await res.blob();
        if (blob.size > 12 * 1024 * 1024) { toast('文件较大，请用电脑端打开'); break; }
        var b64 = await blobToBase64(blob);
        if (hasBridge() && window.ThinkBuddy.saveFile) {
          window.ThinkBuddy.saveFile(b64, name, mimeOf(name));
          if (old) old.textContent = '已保存到手机';
          toast('已保存，正在打开 ' + name);
        } else {
          var a = document.createElement('a');
          a.href = URL.createObjectURL(blob);
          a.download = name;
          document.body.appendChild(a); a.click(); a.remove();
          setTimeout(function () { URL.revokeObjectURL(a.href); }, 4000);
          if (old) old.textContent = '已下载';
          toast('已下载 ' + name);
        }
        btn.dataset.busy = '0';
        return;
      } catch (_) { /* 试下一个候选 URL */ }
    }
    btn.dataset.busy = '0';
    if (old) old.textContent = '暂不可用';
    toast('文件暂时打不开：引擎未连接或文件已清理');
  }

  // 从 result 元数据 + 正文抽取文件，渲染成卡片；返回应从正文里去掉的路径串。
  function collectArtifacts(meta, text) {
    var found = [], seen = {};
    function add(raw, label) {
      var p = String(raw || '').trim();
      if (!p) return;
      var name = String(label || fileNameOf(p) || '').trim() || fileNameOf(p);
      var key = name + '|' + p;
      if (seen[key]) return;
      seen[key] = 1;
      found.push({ name: name, urls: outputUrlCandidates(p) });
    }
    var groups = [
      arr(meta && meta.artifacts),
      arr(meta && meta.workspace_items),
      arr(meta && meta.files),
      arr(meta && meta.tool_metadata && meta.tool_metadata.artifacts),
      arr(meta && meta.tool_metadata && meta.tool_metadata.workspace_items),
      arr(meta && meta.result && meta.result.artifacts)
    ];
    groups.forEach(function (list) {
      list.forEach(function (it) {
        if (!it || typeof it !== 'object') return;
        add(pick(it, 'url', 'relative_path', 'path', 'file_path'), pick(it, 'filename', 'title', 'name'));
      });
    });
    var paths = String(text || '').match(FILE_PATH_RE) || [];
    paths.forEach(function (p) { add(p); });
    return found;
  }
  function renderArtifacts(host, meta, text) {
    if (!host) return [];
    var items = collectArtifacts(meta, text);
    if (!items.length) {
      Array.prototype.forEach.call(host.querySelectorAll('.file-card'), function (n) { n.remove(); });
      host.dataset.sig = '';
      return [];
    }
    // 幂等：同一批文件不重复插卡片
    var sig = JSON.stringify(items.map(function (x) { return x.name; }));
    if (host.dataset.sig === sig) return items;
    host.dataset.sig = sig;
    // 只清自己的卡片，别把 renderRich 追加的 SVG / video 一起抹掉
    Array.prototype.forEach.call(host.querySelectorAll('.file-card'), function (n) { n.remove(); });
    items.forEach(function (it) {
      var btn = el('button', 'file-card');
      btn.type = 'button';
      var ext = (String(it.name).split('.').pop() || 'file').toUpperCase();
      btn.appendChild(el('span', 'file-card-ext', ext));
      var info = el('span', 'file-card-info');
      info.appendChild(el('span', 'file-card-name', it.name));
      info.appendChild(el('span', 'file-card-state', '点击打开 / 保存'));
      btn.appendChild(info);
      btn.onclick = function () { openArtifact(btn, it.name, it.urls); };
      host.appendChild(btn);
    });
    return items;
  }
  // 正文里那串 outputs/chat/... 长路径由卡片承载，不再显示成难读的纯文本。
  function stripArtifactPaths(text) {
    var paren = new RegExp('[（(]\\s*(?:outputs|files/outputs)/[^\\s)]+\\.(?:' + FILE_EXT + ')\\s*[)）]', 'gi');
    var bareLine = new RegExp('^\\s*(?:outputs|files/outputs)/[^\\n]+\\.(?:' + FILE_EXT + ')\\s*$', 'gim');
    return String(text || '').replace(paren, '').replace(bareLine, '');
  }

  function appendToolCard(label, text, kind) {
    var value = safeText(text || '');
    var line = label ? label + ' · ' + (value || '已更新') : (value || '过程更新');
    appendThought(line, kind === 'error', true);
  }

  function scrollBottom() {
    var box = $('messages');
    if (box) box.scrollTop = box.scrollHeight;
  }

  function copyText(text) {
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { toast('已复制'); },
        function () { legacyCopy(text); });
    } else { legacyCopy(text); }
  }
  function legacyCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); toast('已复制'); }
    catch (_) { toast('复制失败，请长按选择'); }
    ta.remove();
  }

  // 回答下方的操作条：参考 WorkBuddy 手机端，只用线性图标，
  // 无文字标签 / 无边框 / 无背景，左对齐紧贴回答正文。
  var COPY_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="8" y="8" width="12" height="12" rx="2.5"/><path d="M16 8V6.5A2.5 2.5 0 0 0 13.5 4H6.5A2.5 2.5 0 0 0 4 6.5v7A2.5 2.5 0 0 0 6.5 16H8"/></svg>';
  var REGEN_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M20 12a8 8 0 1 1-2.34-5.66"/><path d="M20 4v5h-5"/></svg>';

  function footAction(svg, label, onClick) {
    var btn = el('button', 'msg-action');
    btn.type = 'button';
    btn.innerHTML = svg;                 // 纯图标，不渲染任何文字
    btn.setAttribute('aria-label', label);
    btn.title = label;                  // 长按/悬停仍可知道功能
    btn.onclick = onClick;
    return btn;
  }

  function buildFoot(node, secs) {
    var foot = node.querySelector('.msg-foot');
    if (!foot) return;
    foot.innerHTML = '';
    // 时间/步数已由折叠后的思考块标题呈现，此处按参考图只留图标，
    // 不再显示「12 秒」文字，也不加分隔线或右侧布局。
    var actions = el('div', 'msg-foot-actions');
    actions.appendChild(footAction(COPY_ICON, '复制', function () {
      copyText(node.querySelector('.msg-inner').textContent);
    }));
    actions.appendChild(footAction(REGEN_ICON, '重新生成', function () { regenerate(); }));
    foot.appendChild(actions);
    foot.classList.remove('hidden');
  }

  // ── 只读生成物：visualize / math_animator / video_lesson ──────────
  function renderRich(host, content, meta) {
    if (!host) return;
    var svgSource = pick(meta, 'svg', 'html', 'markup') ||
      (/<svg[\s>]/i.test(content) ? content : '');
    if (svgSource && /<svg[\s>]/i.test(svgSource)) {
      var svgHost = el('div', 'svg-host');
      // 内容来自本地引擎生成物；仍然剥掉脚本，避免生成物里的 HTML 被执行。
      svgHost.innerHTML = svgSource.replace(/<script[\s\S]*?<\/script>/gi, '');
      host.appendChild(svgHost);
    }

    var videoUrl = pick(meta, 'video_url', 'url', 'output_url', 'file_url', 'play_url');
    if (!videoUrl) {
      var match = String(content).match(/https?:\/\/\S+\.(?:mp4|webm|mov)(?:\?\S*)?/i);
      if (match) videoUrl = match[0];
    }
    if (videoUrl && /^(https?:\/\/|\/)/.test(videoUrl)) {
      var video = el('video');
      video.src = videoUrl;
      video.controls = true;
      video.playsInline = true;
      video.setAttribute('playsinline', '');
      host.appendChild(video);
    }

    // Mermaid / Chart.js：手机端只读消费，展示源码 + 说明，不引第三方渲染器。
    if (/```mermaid|```chart|"type"\s*:\s*"(?:chart|mermaid)"/i.test(content)) {
      host.appendChild(el('pre', '', content));
      host.appendChild(el('div', 'tool-card', '交互版请在桌面端查看（手机只读消费）'));
    }
  }

  // 从对象里按候选键取第一个非空标量；比 pick() 更适合结构化的 ask_user 字段。
  function field(obj) {
    for (var i = 1; i < arguments.length; i++) {
      var v = obj && obj[arguments[i]];
      if (v !== undefined && v !== null && v !== '' && typeof v !== 'object') return String(v);
    }
    return '';
  }

  function closestClass(node, cls) {
    while (node && node !== document) {
      if (node.classList && node.classList.contains(cls)) return node;
      node = node.parentNode;
    }
    return null;
  }

  // wait_for_input 帧的 metadata.ask_user 与后端 AskUserPayload 同构：
  //   { intro?, questions: [{ id, prompt, header?, multi_select,
  //       allow_free_text, placeholder?, options: [{ label, description }] }] }
  // 同时兼容旧版扁平的 meta.options / choices。
  function normaliseAsk(meta, fallback) {
    var raw = meta && (meta.ask_user || meta.askUser);
    var questions = [];
    if (raw && Array.isArray(raw.questions)) {
      raw.questions.forEach(function (q, idx) {
        if (!q || typeof q !== 'object') return;
        var options = [];
        arr(q.options).forEach(function (o) {
          if (typeof o === 'string') {
            if (o.trim()) options.push({ label: o.trim(), description: '' });
          } else if (o && typeof o === 'object') {
            var label = field(o, 'label', 'text', 'title', 'name', 'content');
            if (label) options.push({
              label: label,
              description: field(o, 'description', 'desc', 'hint', 'sub', 'detail')
            });
          }
        });
        questions.push({
          id: field(q, 'id', 'questionId', 'question_id') || ('q' + (idx + 1)),
          header: field(q, 'header') || '请确认',
          prompt: field(q, 'prompt', 'question', 'text', 'content') || fallback || '请作答',
          intro: field(raw, 'intro'),
          options: options,
          multi: q.multi_select === true,
          freeText: q.allow_free_text !== false,
          placeholder: field(q, 'placeholder') || '输入回答…'
        });
      });
    }
    if (!questions.length) {
      var flat = arr(meta && (meta.options || meta.choices || meta.questions));
      var legacy = [];
      flat.forEach(function (o) {
        if (typeof o === 'string') {
          if (o.trim()) legacy.push({ label: o.trim(), description: '' });
        } else if (o && typeof o === 'object') {
          var l = field(o, 'label', 'text', 'title', 'name', 'content', 'question', 'prompt');
          if (l) legacy.push({ label: l, description: field(o, 'description', 'desc', 'hint', 'sub') });
        }
      });
      questions.push({
        id: field(meta, 'question_id', 'questionId') || 'q1',
        header: '请确认',
        prompt: fallback || '请作答',
        intro: '',
        options: legacy,
        multi: false,
        freeText: true,
        placeholder: '输入回答…'
      });
    }
    return questions;
  }

  function showAnswerCard(question, meta) {
    var wrap = ensureAssistant();
    var questions = normaliseAsk(meta, question);
    var body = wrap.querySelector('.msg-body');
    var foot = body.querySelector('.msg-foot');
    var nodes = [];

    questions.forEach(function (q, idx) {
      var card = el('div', 'ask-card');
      var head = el('div', 'ask-head');
      head.appendChild(el('span', 'ask-icon', '?'));
      head.appendChild(el('span', 'ask-title', '有个问题想问你'));
      card.appendChild(head);
      card.appendChild(el('div', 'ask-eyebrow', q.header));
      var promptText = (idx === 0 && q.intro)
        ? q.intro + '\n' + q.prompt
        : q.prompt;
      card.appendChild(el('div', 'ask-prompt', promptText));
      if (q.options.length) {
        var list = el('div', 'ask-options');
        q.options.forEach(function (o) {
          var btn = el('button', 'ask-option');
          btn.type = 'button';
          btn.appendChild(el('span', 'ask-radio'));
          var txt = el('span', 'ask-option-text');
          txt.appendChild(el('span', 'ask-option-label', o.label));
          if (o.description) txt.appendChild(el('span', 'ask-option-desc', o.description));
          btn.appendChild(txt);
          btn.onclick = function () { chooseAskOption(q, o.label, btn); };
          list.appendChild(btn);
        });
        card.appendChild(list);
      }
      if (q.multi) {
        var confirm = el('button', 'ask-confirm', '确认选择');
        confirm.type = 'button';
        confirm.onclick = function () { commitAskQuestion(q); };
        card.appendChild(confirm);
      }
      if (foot) body.insertBefore(card, foot); else body.appendChild(card);
      nodes.push(card);
    });

    pendingAsk = {
      questions: questions,
      answers: {},
      multi: {},
      nodes: nodes,
      startedAt: Date.now()
    };
    setAskingState(true);
    scrollBottom();
  }

  function chooseAskOption(q, label, btn) {
    if (!pendingAsk) return;
    if (q.multi) {
      var list = pendingAsk.multi[q.id] || (pendingAsk.multi[q.id] = []);
      var at = list.indexOf(label);
      if (at >= 0) list.splice(at, 1); else list.push(label);
      btn.classList.toggle('selected', at < 0);
      return;
    }
    pendingAsk.answers[q.id] = label;
    var card = closestClass(btn, 'ask-card');
    if (card) {
      card.querySelectorAll('.ask-option').forEach(function (b) { b.classList.remove('selected'); });
      btn.classList.add('selected');
    }
    commitAskIfReady();
  }

  function commitAskQuestion(q) {
    if (!pendingAsk) return;
    var list = pendingAsk.multi[q.id] || [];
    if (!list.length) { toast('请至少选一项'); return; }
    pendingAsk.answers[q.id] = list.join('、');
    commitAskIfReady();
  }

  function commitAskIfReady() {
    if (!pendingAsk) return;
    var missing = null;
    for (var i = 0; i < pendingAsk.questions.length; i++) {
      if (pendingAsk.answers[pendingAsk.questions[i].id] === undefined) {
        missing = pendingAsk.questions[i];
        break;
      }
    }
    if (missing) {
      var node = pendingAsk.nodes[pendingAsk.questions.indexOf(missing)];
      if (node && node.scrollIntoView) {
        try { node.scrollIntoView({ block: 'nearest' }); }
        catch (_) { node.scrollIntoView(); }
      }
      toast('请继续回答下一题');
      return;
    }
    submitPendingAsk();
  }

  function submitPendingAsk() {
    if (!pendingAsk) return;
    if (!turnId) { toast('本轮尚未就绪'); return; }
    var answers = pendingAsk.questions.map(function (q) {
      return { questionId: q.id, text: String(pendingAsk.answers[q.id] || '') };
    });
    var display = answers.map(function (a) { return a.text; }).filter(Boolean).join('、');
    // 后端 _clean_answers 只认 questionId + text，多题必须一次批量回传。
    wsSend({
      type: 'submit_user_reply', protocol_version: '2.0',
      turn_id: turnId, command_id: uid(), answers: answers
    });
    if (display) appendMessage('user', display);
    // 只清卡片与待答态：本轮还没结束，assistantNode / processNode 必须留着，
    // 否则后续 content 帧会另起一条消息，done 帧也找不到节点去折叠思考块。
    clearPendingAsk();
  }

  function clearPendingAsk() {
    if (pendingAsk) {
      pendingAsk.nodes.forEach(function (n) {
        if (n && n.parentNode) n.parentNode.removeChild(n);
      });
    }
    pendingAsk = null;
    setAskingState(false);
  }

  function setAskingState(on) {
    var hint = $('askHint');
    var status = $('askStatus');
    if (hint) hint.classList.toggle('hidden', !on);
    if (status) status.classList.toggle('hidden', !on);
    var input = $('input');
    if (input) input.placeholder = on ? '输入回答…' : '发消息，或问我任何问题…';
    var row = $('composerRow');
    if (row) row.classList.toggle('is-asking', !!on);
    clearInterval(askTimerId);
    askTimerId = null;
    if (on && pendingAsk) {
      var first = pendingAsk.questions[0];
      var text = $('askStatusText');
      if (text) text.textContent = first ? (first.prompt || '有个问题想问你') : '有个问题想问你';
      var tick = function () {
        var timer = $('askTimer');
        if (!timer || !pendingAsk) return;
        var s = Math.max(0, Math.floor((Date.now() - pendingAsk.startedAt) / 1000));
        timer.textContent = Math.floor(s / 60) + ':' + ('0' + (s % 60)).slice(-2);
      };
      tick();
      askTimerId = setInterval(tick, 1000);
    }
  }

  function finishTurn() {
    streaming = false;
    clearPendingAsk();                 // 轮次结束，待答卡片与计时一并失效
    var secs = Math.max(1, Math.round((Date.now() - (turnStartedAt || Date.now())) / 1000));
    // 最终重渲染一次：保证最后一个 rAF 未执行时也能去掉残留的半截 ** / |。
    if (assistantNode && assistantNode.isConnected) {
      var lastInner = assistantNode.querySelector('.msg-inner');
      if (lastInner) lastInner.innerHTML = renderMarkdown(stripArtifactPaths(answerRaw));
      var lastFiles = assistantNode.querySelector('.msg-files');
      if (lastFiles) renderArtifacts(lastFiles, null, answerRaw);
    }
    if (processNode && processNode.isConnected) {
      updateProcessHead(true);
      if (processSteps === 0) processNode.classList.add('hidden');   // 纯聊天回复不显示思考块
      else if (processHasError) processNode.classList.add('open');     // 出错时保持展开
      else processNode.classList.remove('open');                       // 完成后折叠成一行
    }
    if (assistantNode) buildFoot(assistantNode, secs);
    assistantNode = null;
    processNode = null;
    processParagraphs = [];
    answerRaw = '';
    clearTimeout(sendMessage._watchdog);
    setSendingState(false);
    if (!loaded.sessions) { loaded.sessions = true; loadSessions(); }
  }

  // 生成中：发送按钮变方形停止（dsh-Go 风格），输入区呈忙碌态。
  function setSendingState(busy) {
    var btn = $('sendBtn');
    if (!btn) return;
    btn.disabled = false;
    btn.classList.toggle('is-stop', !!busy);
    btn.innerHTML = busy ? STOP_ICON : SEND_ICON;
    btn.setAttribute('aria-label', busy ? '停止' : '发送');
    btn.onclick = busy ? stopTurn : sendMessage;
    var input = $('input');
    if (input) input.placeholder = pendingAsk ? '输入回答…'
      : (busy ? '正在思考…' : '发消息，或问我任何问题…');
    var row = $('composerRow');
    if (row) row.classList.toggle('is-busy', !!busy);
  }

  // ── 发送消息 ────────────────────────────────────────────────────
  function appendMessage(role, text, imageUrl) {
    // 首次发消息：隐藏 hero 大字，显示消息列表
    var hero = $('hero');
    if (hero) hero.classList.add('hidden');
    $('messages').classList.remove('hidden');

    var node;
    if (role === 'user') {
      node = el('div', 'msg user');
      if (imageUrl) {
        var img = el('img');
        img.src = imageUrl;
        node.appendChild(img);
      }
      if (text) node.appendChild(document.createTextNode(text));
    } else if (role === 'system') {
      node = el('div', 'msg system', text || '');
    } else {
      node = el('div', 'msg assistant');
      var meta = el('div', 'msg-meta');
      meta.appendChild(el('span', 'avatar', '✦'));
      meta.appendChild(el('span', '', 'ThinkBuddy'));
      var body = el('div', 'msg-body');
      var inner = el('div', 'msg-inner');
      inner.innerHTML = renderMarkdown(stripArtifactPaths(text || ''));   // 历史消息同样吃 Markdown
      body.appendChild(inner);
      var files = el('div', 'msg-files');
      body.appendChild(files);
      renderArtifacts(files, null, text || '');
      node.appendChild(meta);
      node.appendChild(body);
    }
    $('messages').appendChild(node);
    scrollBottom();
    return node;
  }

  async function toAttachment(url) {
    var res = await fetch(url);
    var blob = await res.blob();
    var base64 = await new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () { resolve(String(reader.result).split(',')[1] || ''); };
      reader.onerror = reject;
      reader.readAsDataURL(blob);
    });
    return {
      type: 'image',
      base64: base64,
      filename: 'photo.jpg',
      mime_type: blob.type || 'image/jpeg'
    };
  }

  async function sendMessage() {
    var input = $('input');
    var text = input.value.trim();
    if (!text && !pendingPhoto) return;

    // 待答问题态：输入栏里的文字就是自由文本答案，不发起新一轮 turn。
    // wait_for_input 之后 streaming 仍为 true，所以这个分支必须排在
    // 「正在生成中」的拦截之前。
    if (pendingAsk) {
      if (!text) return;
      var target = null;
      for (var ai = 0; ai < pendingAsk.questions.length; ai++) {
        var q = pendingAsk.questions[ai];
        if (pendingAsk.answers[q.id] === undefined) { target = q; break; }
      }
      if (!target) { submitPendingAsk(); return; }
      if (!target.freeText) { toast('该题只能从选项中选择'); return; }
      pendingAsk.answers[target.id] = text;
      input.value = '';
      input.style.height = 'auto';
      appendMessage('user', text);
      commitAskIfReady();
      return;
    }

    if (streaming) { toast('正在生成中，可点右侧按钮停止'); return; }

    var imageUrl = pendingPhoto;
    appendMessage('user', text || '（图片）', imageUrl);
    input.value = '';
    input.style.height = 'auto';
    clearPendingPhoto();

    var payload = {
      type: 'start_turn',
      protocol_version: '2.0',
      content: text || '请分析这张图片',
      capability: activeCapability,
      session_id: sessionId || null,
      persona: selectedPersona || null,
      skills: selectedSkills.length ? selectedSkills.slice() : [],
      client_submission_id: uid(),
      config: {}
    };
    // 手动选择的模型作为每轮覆盖提交，后端 TurnRequest.llm_selection 会据此
    // 解析 profile/model；不传时后端沿用账号默认，行为与旧版一致。
    var llmSel = currentLLMSelection();
    if (llmSel) payload.llm_selection = llmSel;
    if (imageUrl) {
      try { payload.attachments = [await toAttachment(imageUrl)]; }
      catch (_) { toast('图片读取失败，已改为仅发送文字'); }
    }

    lastSeq = 0;
    turnId = null;
    abortedTurnId = null;        // 新一轮：解除上一轮的停止屏蔽
    cancelPending = false;
    streaming = true;
    ensureAssistant();          // 立刻显示「正在思考…」过程条
    setSendingState(true);
    if (!wsSend(payload)) {
      // 连接没就绪：给一条常驻的系统提示，用户才知道是「没连上引擎」，
      // 而不是「发了消息但 AI 不理我」。
      appendMessage('system', '⚠ 还没连上引擎（' + (ws ? '正在连接…' : '连接已断开，自动重连中…') + '），已自动重试。');
      streaming = false;
      finishTurn();
      return;
    }
    // 兜底：30 秒内如果一条服务端帧都没收到，提示用户，避免干等。
    clearTimeout(sendMessage._watchdog);
    sendMessage._watchdog = setTimeout(function () {
      var inner = assistantNode && assistantNode.querySelector('.msg-inner');
      if (streaming && inner && !inner.textContent.trim()) {
        appendMessage('system', '⚠ 已发送但 30 秒没收到回复，可能是模型未配置或引擎未就绪。');
      }
    }, 30000);
  }

  function stopTurn() {
    // 乐观结束：无论后端是否已回 turn_id，都立刻恢复发送按钮并收尾，
    // 避免「点了没反应 / 方块一直卡住」。turn_id 到了会补发 cancel。
    if (turnId) {
      abortedTurnId = turnId;
      wsSend({ type: 'cancel_turn', protocol_version: '2.0', turn_id: turnId, command_id: uid() });
    } else {
      cancelPending = true;
    }
    finishTurn();
    toast('已停止生成');
  }

  function regenerate() {
    if (!sessionId) { toast('还没有会话'); return; }
    abortedTurnId = null;
    cancelPending = false;
    streaming = true;
    ensureAssistant();
    setSendingState(true);
    // request_preparer.regenerate_last_turn 支持 overrides.llm_selection，
    // 让「重新生成」也用当前选中的模型，而不是退回账号默认。
    var regenSel = currentLLMSelection();
    wsSend({
      type: 'regenerate', protocol_version: '2.0', session_id: sessionId,
      overrides: regenSel ? { llm_selection: regenSel } : {}
    });
  }

  // ── 会话列表（分组卡片 + 相对时间 + 当前会话高亮）──────────────
  function parseTime(value) {
    if (value === null || value === undefined || value === '') return 0;
    if (typeof value === 'number' || /^\d+$/.test(String(value))) {
      var n = Number(value);
      return n < 1e12 ? n * 1000 : n;      // 兼容秒级 epoch
    }
    var d = new Date(value);
    return isNaN(d.getTime()) ? 0 : d.getTime();
  }

  function relativeTime(ts) {
    if (!ts) return '';
    var diff = Date.now() - ts;
    if (diff < 0) return '刚刚';
    if (diff < 60000) return '刚刚';
    if (diff < 3600000) return Math.floor(diff / 60000) + ' 分钟前';
    if (diff < 86400000) return Math.floor(diff / 3600000) + ' 小时前';
    if (diff < 7 * 86400000) return Math.floor(diff / 86400000) + ' 天前';
    var d = new Date(ts);
    return (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }

  function groupKey(ts) {
    if (!ts) return 2;
    var diff = Date.now() - ts;
    var startOfToday = new Date();
    startOfToday.setHours(0, 0, 0, 0);
    if (ts >= startOfToday.getTime()) return 0;             // 今天
    if (diff < 7 * 86400000) return 1;                      // 最近 7 天
    return 2;                                              // 更早
  }

  async function loadSessions() {
    var data = await apiGet(['/api/sessions?limit=30']);
    sessionsCache = arr(data && (data.sessions || data.items || data)).slice(0, 30);
    var box = $('searchInput');
    renderSessions(box ? box.value.trim() : '');
  }

  function renderSessions(filter) {
    var list = $('sessionList');
    if (!list) return;
    list.innerHTML = '';
    var keyword = String(filter || '').toLowerCase();
    var rows = sessionsCache.filter(function (row) {
      if (!keyword) return true;
      return String(safeText(pick(row, 'title', 'name', 'subject', 'summary', 'preview')) || '')
        .toLowerCase().indexOf(keyword) >= 0;
    });
    if (!rows.length) {
      list.appendChild(el('div', 'drawer-empty', keyword ? '没有匹配的对话' : '还没有会话，点上面的「新对话」开始吧'));
      return;
    }

    var groups = [
      { label: '今天', items: [] },
      { label: '最近 7 天', items: [] },
      { label: '更早', items: [] }
    ];
    rows.forEach(function (row) {
      var ts = parseTime(pick(row, 'updated_at', 'created_at', 'last_active', 'updatedAt'));
      groups[groupKey(ts)].items.push({ row: row, ts: ts });
    });
    groups[1].items.sort(function (a, b) { return b.ts - a.ts; });
    groups[2].items.sort(function (a, b) { return b.ts - a.ts; });

    groups.forEach(function (group) {
      if (!group.items.length) return;
      list.appendChild(el('div', 'session-group-title', group.label));
      group.items.forEach(function (entry) {
        var row = entry.row;
        var id = String(pick(row, 'id', 'session_id', 'sourceId') || '');
        if (!id) return;
        var title = safeText(pick(row, 'title', 'name', 'subject')) || '未命名会话';
        var preview = safeText(pick(row, 'summary', 'preview', 'last_message', 'subtitle'));
        var count = pick(row, 'message_count', 'messages_count', 'turn_count');

        var item = el('div', 'session-item' + (id === String(sessionId) ? ' current' : ''));
        item.appendChild(el('div', 'session-icon', '💬'));
        var main = el('div', 'session-main');
        main.appendChild(el('span', 'session-item-title', title));
        var sub = el('div', 'session-sub');
        sub.appendChild(el('span', '', preview || '对话记录'));
        if (entry.ts) sub.appendChild(el('small', '', '· ' + relativeTime(entry.ts)));
        main.appendChild(sub);
        item.appendChild(main);
        if (count) item.appendChild(el('span', 'session-badge', String(count)));
        item.onclick = function () {
          openSession(id);
          $('sessionDrawer').classList.add('hidden');
        };
        list.appendChild(item);
      });
    });
  }

  // 切会话前必须把「本轮」的状态清干净：streaming 卡在 true 会让输入被
  // 「正在生成中」拦住；assistantNode / processNode 仍指向被 innerHTML=''
  // 摘掉的游离节点，后续帧会重新建节点贴到新会话窗口里（串台）；
  // turnId 留着还会把别的会话的 turn 当成当前轮去 stop。
  function resetTurnState() {
    streaming = false;
    assistantNode = null;
    processNode = null;
    processParagraphs = [];
    processSteps = 0;
    processHasError = false;
    answerRaw = '';
    abortedTurnId = null;
    cancelPending = false;
    turnId = null;
    lastSeq = 0;
    clearTimeout(sendMessage._watchdog);
    clearPendingAsk();
    setSendingState(false);
  }

  async function openSession(id) {
    var switching = String(id) !== String(sessionId || '');
    // 原会话不主动 cancel：它还在后端跑，切回来要靠重放拿回完整内容。
    // 这里只复位本地渲染状态，避免两路帧写进同一个窗口。
    if (switching) resetTurnState();

    var data = await apiGet(['/api/sessions/' + encodeURIComponent(id)]);
    if (!data) { toast('加载会话失败'); return; }
    sessionId = id;
    $('messages').innerHTML = '';
    var messages = arr(data.messages || (data.session && data.session.messages) || data.items);
    messages.forEach(function (message) {
      var role = String(pick(message, 'role', 'sender', 'type') || '');
      var body = safeText(pick(message, 'content', 'text', 'body', 'message'));
      if (body) appendMessage(role === 'user' || role === 'human' ? 'user' : 'assistant', body);
    });
    if (!messages.length) $('messages').appendChild(el('div', 'empty', '这条会话暂无消息'));
    var title = safeText(pick(data, 'title', 'name', 'subject'));
    var label = $('view-task') && $('view-task').querySelector('.topbar-title');
    if (label) label.textContent = title || 'ThinkBuddy';
    renderSessions($('searchInput') ? $('searchInput').value.trim() : '');
    lastSeq = 0;
    turnId = null;
    // 重新绑定订阅：后端只按 turn 推送，WS 没断就不会再走 onopen 里那段
    // subscribe。不重订的话，切回一个仍在生成的会话只能看到半截历史。
    if (ws && ws.readyState === 1) {
      wsSend({ type: 'subscribe_session', protocol_version: '2.0', session_id: id, after_seq: 0 });
    }
    setSendingState(false);
  }

  function newChat() {
    // 新建对话等于放弃当前轮：显式停掉，避免它在后台继续跑、再被 session
    // 过滤成永远到不了的幽灵帧。停止用的是当前 turnId，所以要在复位前发。
    if (streaming && turnId) {
      wsSend({ type: 'cancel_turn', protocol_version: '2.0', turn_id: turnId, command_id: uid() });
    }
    sessionId = null;
    resetTurnState();
    $('messages').innerHTML = '';
    $('messages').classList.add('hidden');
    // 回到 hero 大字
    $('hero').classList.remove('hidden');
    var label = $('view-task') && $('view-task').querySelector('.topbar-title');
    if (label) label.textContent = 'ThinkBuddy';
    renderSessions('');
  }

  // ── 练习：practice / question / mastery_path ────────────────────
  async function loadPractice() {
    loaded.practice = true;
    // 当前是 3 Tab 布局（任务 / 发现 / 我的），没有练习页入口。
    // 节点缺失时直接退出，避免这里的 null 把整段 async 链条打断。
    var stats = $('practiceSummary');
    if (!stats) return;
    var summary = await apiGet(['/api/practice/summary']);
    stats.innerHTML = '';
    // 字段与 PracticeSummary 一一对应：due / reviewed_today / mistakes。
    // 不做「连续天数」「掌握主题」这类后端并不返回的数字，避免首页长期显示 —。
    var values = [
      [pick(summary || {}, 'due'), '今日待复习'],
      [pick(summary || {}, 'reviewed_today'), '今日已复习'],
      [pick(summary || {}, 'mistakes'), '累计错题']
    ];
    values.forEach(function (pair) {
      var raw = pair[0];
      var shown = (raw === '' || raw === null || raw === undefined) ? '—' : raw;
      var box = el('div', 'stat');
      box.appendChild(el('b', '', shown));
      box.appendChild(el('span', '', pair[1]));
      stats.appendChild(box);
    });

    var queue = await apiGet(['/api/practice/queue?limit=12']);
    var queueBox = $('practiceQueue');
    queueBox.innerHTML = '';
    var rows = arr(queue && (queue.questions || queue.items || queue));
    if (!rows.length) {
      queueBox.appendChild(el('div', 'empty', '题库里还没有待复习的题目'));
      var cta = el('button', 'quiz-submit', '让 AI 出 5 道题');
      cta.onclick = function () { startQuestionTurn(); };
      queueBox.appendChild(cta);
    } else {
      rows.slice(0, 12).forEach(function (row, index) { queueBox.appendChild(quizCard(row, index)); });
    }

    var topicsData = await apiGet([
      '/api/mastery_path/topics', '/api/mastery-path/topics', '/api/mastery/topics'
    ]);
    var topicsBox = $('masteryTopics');
    topicsBox.innerHTML = '';
    var topics = arr(topicsData && (topicsData.topics || topicsData.items || topicsData));
    if (!topics.length) {
      topicsBox.appendChild(el('div', 'empty', '暂无掌握路径，可在对话里创建主题'));
    } else {
      topics.slice(0, 12).forEach(function (topic) {
        var card = el('div', 'card');
        card.appendChild(el('div', 'card-title',
          safeText(pick(topic, 'title', 'name', 'topic')) || '未命名主题'));
        var progress = pick(topic, 'progress', 'mastery', 'completion');
        card.appendChild(el('div', 'card-desc',
          progress !== '' ? ('掌握度 ' + progress) : '点击进入对话继续学习'));
        card.onclick = function () {
          activeCapability = CAPABILITIES.chat;
          $('input').value = '继续学习主题：' + safeText(pick(topic, 'title', 'name', 'topic'));
        };
        topicsBox.appendChild(card);
      });
    }
  }

  function quizCard(row, index) {
    var card = el('div', 'card');
    var entry = row.entry || row.question || row;
    // entry_id 是 int 型路径参数，取不到就不能提交（否则请求变成 /questions//check）。
    var entryId = pick(row, 'entry_id', 'id') || pick(entry, 'id', 'entry_id') || '';
    var question = safeText(pick(entry, 'question', 'prompt', 'content', 'front', 'title')) ||
      ('第 ' + (index + 1) + ' 题');
    card.appendChild(el('div', 'card-title', question));
    var hint = safeText(pick(entry, 'hint', 'subject', 'category', 'tags'));
    if (hint) card.appendChild(el('div', 'card-desc', hint));

    var input = el('input', 'quiz-input');
    input.placeholder = '输入答案后提交';
    var submit = el('button', 'quiz-submit', '提交判分');
    var result = el('div', 'quiz-result');
    if (!entryId) {
      input.disabled = true;
      submit.disabled = true;
      result.textContent = '这道题缺少题库 id，只能去「对话」里练';
    }
    submit.onclick = async function () {
      var value = input.value.trim();
      if (!value) { toast('先写个答案'); return; }
      result.textContent = '判分中…';
      // POST /api/practice/questions/{entry_id}/check 只接受 {answer}。
      var data = await apiPost(
        '/api/practice/questions/' + encodeURIComponent(entryId) + '/check',
        { answer: value }
      );
      if (!data) { result.textContent = '判分接口不可用，可在「对话」里粘贴题目求解'; return; }
      var correct = data.correct;
      result.textContent = correct === true ? '✅ 正确' : correct === false ? '❌ 再想想' : '已提交';
    };
    card.appendChild(input);
    card.appendChild(submit);
    card.appendChild(result);
    return card;
  }

  /**
   * 出题入口。`deep_question` 是后端注册的能力名（表里写的 "question" 是它的内部
   * 产物）：走一轮普通 start_turn，生成的题会进题库，练习页再刷。
   */
  function startQuestionTurn() {
    activeCapability = 'deep_question';
    $('input').value = '根据我最近的学习内容出 5 道题，难度中等，每题给出答案与考点。';
    toast('已切到出题模式，点发送即可');
  }

  // ── 技能 / 专家（发现页） ──────────────────────────────────────
  // 来源合并：
  //   /api/skills/list            本地已安装技能（内嵌，约 5 个）
  //   /api/skills/hub/catalog    SkillHub 在线目录（约 100 个）
  // 两类都进同一列表，选中状态存在 selectedSkills，发送时随 turn 一起带上。
  async function loadSkills() {
    loaded.skills = true;
    var box = $('skillList');
    box.innerHTML = '<div class="drawer-empty">正在加载技能…</div>';

    var [local, hub] = await Promise.all([
      apiGet(['/api/skills/list', '/api/skills']),
      apiGet(['/api/skills/hub/catalog?limit=100']),
    ]);

    var rows = [];
    arr(local && local.skills).forEach(function (r) { rows.push({ row: r, origin: '本地' }); });
    arr(hub && hub.skills).forEach(function (r) { rows.push({ row: r, origin: 'SkillHub' }); });

    if (!rows.length) {
      box.innerHTML = '<div class="drawer-empty">暂无技能列表<br>本地与 SkillHub 都为空</div>';
      return;
    }
    box.innerHTML = '';
    rows.forEach(function (entry) {
      var row = entry.row;
      var name = String(pick(row, 'name', 'id', 'slug') || '');
      if (!name) return;
      var title = safeText(pick(row, 'display_name', 'title', 'label', 'summary')) || name;
      var desc = safeText(pick(row, 'description', 'summary', 'desc', 'short_description')) || entry.origin;
      var origin = entry.origin;
      var selected = selectedSkills.indexOf(name) >= 0;
      var item = el('button', 'card-item' + (selected ? ' selected' : ''));
      item.type = 'button';
      item.appendChild(el('span', 'card-icon', '⚡'));
      var info = el('div', 'card-info');
      info.appendChild(el('div', 'card-title', title + (selected ? ' ✓' : '')));
      info.appendChild(el('div', 'card-desc', origin + ' · ' + desc));
      item.appendChild(info);
      item.onclick = function () {
        var at = selectedSkills.indexOf(name);
        if (at >= 0) selectedSkills.splice(at, 1); else selectedSkills.push(name);
        var isSel = selectedSkills.indexOf(name) >= 0;
        item.classList.toggle('selected', isSel);
        toast(isSel ? '已选：' + title : '已取消：' + title);
        refreshSkillChips();
      };
      box.appendChild(item);
    });
  }

  // 输入框上方的已选技能 chips（与专家条同位置）
  function refreshSkillChips() {
    var wrap = $('skillBar');
    if (!wrap) return;
    wrap.innerHTML = '';
    if (!selectedSkills.length) { wrap.classList.add('hidden'); return; }
    wrap.classList.remove('hidden');
    selectedSkills.forEach(function (name) {
      var chip = el('span', 'skill-chip', '⚡ ' + name);
      chip.onclick = function () {
        var at = selectedSkills.indexOf(name);
        if (at >= 0) selectedSkills.splice(at, 1);
        refreshSkillChips();
        loadSkills();   // 同步发现页勾选态
      };
      wrap.appendChild(chip);
    });
  }

  async function loadExperts() {
    loaded.experts = true;
    var data = await apiGet(['/api/personas/personas', '/api/personas']);
    var box = $('expertList');
    box.innerHTML = '';
    var rows = arr(data && (data.personas || data.items || data));
    if (!rows.length) {
      box.appendChild(el('div', 'drawer-empty', '暂无专家列表'));
      return;
    }
    rows.forEach(function (row) {
      var name = String(pick(row, 'name', 'id', 'slug') || '');
      if (!name) return;
      var title = safeText(pick(row, 'display_name', 'title', 'label')) || name;
      var desc = safeText(pick(row, 'description', 'summary', 'prompt', 'desc')) || '点击召唤此专家';
      var item = el('button', 'card-item');
      item.type = 'button';
      item.appendChild(el('span', 'card-icon', '🎯'));
      var info = el('div', 'card-info');
      info.appendChild(el('div', 'card-title', title));
      info.appendChild(el('div', 'card-desc', desc));
      item.appendChild(info);
      item.onclick = function () {
        selectedPersona = name;
        // 显示激活专家条，回任务页
        $('expertName').textContent = title;
        $('expertBar').classList.remove('hidden');
        setTab(0);
        toast('已召唤：' + title);
      };
      box.appendChild(item);
    });
  }

  // ── 模型列表（Tokengine 全部可用模型） ─────────────────────────
  // 来源：后端 /api/settings/llm-options（免鉴权时本地 admin，返回全量聊天模型）。
  // 返回结构 { active:{profile_id,model_id}|null, options:[{profile_id, model_id,
  //   model_name, provider_label, model, is_active_default, model_type, ...}] }。
  //
  // 切换方式：不写 catalog（激活项由 Tokengine 账号同步，硬改会和下次同步打架），
  // 而是把选择作为 `llm_selection` 随每轮 start_turn / regenerate 提交 —— 与
  // Web 端一致。后端 TurnRequest.llm_selection 与 request_preparer 的
  // overrides.llm_selection 都支持这一字段，因此选择会真实作用到当轮生成。
  var LLM_STORE_KEY = 'tb-llm-selection';

  function llmKey(profileId, modelId) {
    return String(profileId || '') + '::' + String(modelId || '');
  }
  function optionKey(opt) {
    return llmKey(opt && opt.profile_id, (opt && (opt.model_id || opt.model)) || '');
  }
  function loadSavedLLM() {
    try {
      var raw = localStorage.getItem(LLM_STORE_KEY);
      if (!raw) { selectedLLM = null; return; }
      var v = JSON.parse(raw);
      selectedLLM = (v && v.profile_id && v.model_id)
        ? { profile_id: String(v.profile_id), model_id: String(v.model_id),
            model_name: String(v.model_name || '') }
        : null;
    } catch (_) { selectedLLM = null; }
  }
  function saveLLMSelection() {
    try {
      if (selectedLLM) localStorage.setItem(LLM_STORE_KEY, JSON.stringify(selectedLLM));
      else localStorage.removeItem(LLM_STORE_KEY);
    } catch (_) { /* 隐私模式：内存里仍然生效 */ }
  }
  // 提交给后端的对象只能含契约字段（LLMSelection extra="forbid"）。
  function currentLLMSelection() {
    if (!selectedLLM) return null;
    return { profile_id: selectedLLM.profile_id, model_id: selectedLLM.model_id };
  }

  function modelTypeMeta(type) {
    // 与后端 model_type 分流一致：0=chat 1=reasoning 2=vision 3=embedding(隐藏)
    switch (Number(type)) {
      case 1: return { key: 'reason', label: '推理', cls: 'is-reason' };
      case 2: return { key: 'vision', label: '视觉', cls: 'is-vision' };
      default: return { key: 'chat', label: '聊天', cls: 'is-chat' };
    }
  }

  function modelTypeLabel(type) { return modelTypeMeta(type).label; }

  function formatContext(value) {
    var n = Number(value);
    if (!n || !isFinite(n)) return '';
    return n >= 1000 ? Math.round(n / 1000) + 'K' : String(n);
  }

  async function loadModels() {
    var box = $('modelList');
    if (!box) return;
    box.innerHTML = '<div class="drawer-empty">正在加载模型…</div>';
    var data = await apiGet(['/api/settings/llm-options']);
    modelOptions = arr(data && data.options);
    var act = data && data.active;
    modelActive = safeText(act && act.model_id);
    modelActiveProfile = safeText(act && act.profile_id);
    // 账号侧重新同步了模型种子后，上次手动选择的 id 可能已不存在；
    // 这时清掉它，避免把无效 id 提交给后端导致整轮被拒。
    if (selectedLLM && !modelOptions.some(function (o) {
      return optionKey(o) === llmKey(selectedLLM.profile_id, selectedLLM.model_id);
    })) {
      selectedLLM = null;
      saveLLMSelection();
    }
    renderModels($('modelSearch') ? $('modelSearch').value : '');
  }

  // 点卡片切换：只改本机的每轮覆盖，不动账号 catalog 激活项。
  function chooseModel(opt) {
    var pid = safeText(opt && opt.profile_id);
    var mid = safeText(opt && (opt.model_id || opt.model));
    if (!pid || !mid) { toast('该模型缺少标识，无法切换'); return; }
    var name = safeText(opt.model_name || opt.model) || '已选模型';
    if (selectedLLM && llmKey(selectedLLM.profile_id, selectedLLM.model_id) === llmKey(pid, mid)) {
      toast('当前已在使用「' + name + '」');
      return;
    }
    selectedLLM = { profile_id: pid, model_id: mid, model_name: name };
    saveLLMSelection();
    renderModels($('modelSearch') ? $('modelSearch').value : '');
    toast('已切换到「' + name + '」');
    // 留出一点时间让「使用中」徽章和顶栏名称可见，再收起抽屉。
    setTimeout(function () {
      var d = $('modelDrawer');
      if (d) d.classList.add('hidden');
    }, 420);
  }

  function resetModelChoice() {
    if (!selectedLLM) return;
    selectedLLM = null;
    saveLLMSelection();
    renderModels($('modelSearch') ? $('modelSearch').value : '');
    toast('已恢复默认模型');
  }

  function renderModels(keyword) {
    var box = $('modelList');
    if (!box) return;
    box.innerHTML = '';
    var kw = String(keyword || '').trim().toLowerCase();
    var rows = modelOptions.filter(function (opt) {
      if (!kw) return true;
      var name = String(safeText(opt.model_name || opt.model) || '').toLowerCase();
      var provider = String(opt.provider_label || opt.provider || '').toLowerCase();
      return name.indexOf(kw) >= 0 || provider.indexOf(kw) >= 0;
    });

    // 当前生效模型：手动选择优先，否则账号默认 / is_active_default。
    var active = null;
    if (selectedLLM) {
      var chosen = llmKey(selectedLLM.profile_id, selectedLLM.model_id);
      active = modelOptions.filter(function (o) { return optionKey(o) === chosen; })[0] || null;
    }
    if (!active) {
      var fallback = llmKey(modelActiveProfile, modelActive);
      active = modelOptions.filter(function (o) { return optionKey(o) === fallback; })[0]
        || modelOptions.filter(function (o) { return o.is_active_default === true; })[0]
        || null;
    }
    var activeName = active
      ? (safeText(active.model_name || active.model) || '未命名模型')
      : (selectedLLM ? safeText(selectedLLM.model_name) : '');

    if ($('modelSummaryCount')) {
      $('modelSummaryCount').textContent = modelOptions.length ? modelOptions.length + ' 个可用' : '';
    }
    if ($('modelSummaryName')) {
      $('modelSummaryName').textContent = activeName
        || (modelOptions.length ? '按任务自动选择' : '暂无模型');
    }
    if ($('modelSummarySub')) {
      $('modelSummarySub').textContent = active
        ? [safeText(active.provider_label || active.provider), modelTypeLabel(active.model_type),
           selectedLLM ? '手动选择' : ''].filter(Boolean).join(' · ')
        : (modelOptions.length ? '点选模型即可切换' : '登录 Tokengine 后自动获取');
    }
    if ($('modelCurrent')) {
      $('modelCurrent').textContent = activeName
        || (modelOptions.length ? modelOptions.length + ' 个可用' : '无模型');
    }
    if ($('modelShort')) {
      $('modelShort').textContent = activeName
        ? (activeName.length > 9 ? activeName.slice(0, 8) + '…' : activeName)
        : '模型';
    }

    if (!modelOptions.length) {
      box.appendChild(el('div', 'drawer-empty',
        '暂无可用模型。\n若已登录仍为空，请到「我的 → 主机」重新登录一次，让引擎重新读取模型种子。'));
      return;
    }
    // 手动选择后提供恢复默认入口；放在搜索结果之前，保证无匹配时也能回到默认。
    if (selectedLLM) {
      var reset = el('button', 'model-reset');
      reset.type = 'button';
      reset.appendChild(el('span', 'model-reset-icon', '↺'));
      reset.appendChild(el('span', '', '恢复默认（跟随账号同步）'));
      reset.onclick = resetModelChoice;
      box.appendChild(reset);
    }
    if (!rows.length) {
      box.appendChild(el('div', 'drawer-empty', '没有匹配「' + keyword + '」的模型'));
      return;
    }

    // 按类型分组：聊天 → 推理 → 视觉
    var groups = {};
    rows.forEach(function (opt) {
      var meta = modelTypeMeta(opt.model_type);
      (groups[meta.key] = groups[meta.key] || { label: meta.label, items: [] }).items.push(opt);
    });
    ['chat', 'reason', 'vision'].forEach(function (key) {
      var group = groups[key];
      if (!group || !group.items.length) return;
      box.appendChild(el('div', 'model-group-title', group.label + ' · ' + group.items.length));
      group.items.forEach(function (opt) { box.appendChild(modelCard(opt)); });
    });
  }

  function modelCard(opt) {
    var name = safeText(opt.model_name || opt.model) || '未命名模型';
    var provider = safeText(opt.provider_label || opt.provider);
    var meta = modelTypeMeta(opt.model_type);
    var key = optionKey(opt);
    var isActive = selectedLLM
      ? llmKey(selectedLLM.profile_id, selectedLLM.model_id) === key
      : (key === llmKey(modelActiveProfile, modelActive) || opt.is_active_default === true);

    // 必须是可点击控件：旧版这里只是 div，用户点模型毫无反应。
    var card = el('button', 'model-card' + (isActive ? ' is-active' : ''));
    card.type = 'button';
    card.setAttribute('aria-pressed', isActive ? 'true' : 'false');
    card.setAttribute('aria-label', (isActive ? '当前使用：' : '切换到：') + name);
    var head = el('span', 'model-card-head');
    head.appendChild(el('span', 'model-name', name));
    if (isActive) head.appendChild(el('span', 'model-badge', '使用中'));
    card.appendChild(head);

    var metaRow = el('span', 'model-card-meta');
    if (provider) metaRow.appendChild(el('span', 'model-tag', provider));
    metaRow.appendChild(el('span', 'model-tag ' + meta.cls, meta.label));
    var ctx = formatContext(opt.context_window);
    if (ctx) metaRow.appendChild(el('span', 'model-tag', ctx + ' 上下文'));
    if (opt.supports_vision && meta.key !== 'vision') metaRow.appendChild(el('span', 'model-tag', '视觉'));
    card.appendChild(metaRow);
    card.onclick = function () { chooseModel(opt); };
    return card;
  }

  function openModelDrawer() {
    $('modelDrawer').classList.remove('hidden');
    if ($('modelSearch')) $('modelSearch').value = '';
    loadModels();
  }

  // ── 设置面板（外观 / 通用 / 主机 / 帮助与关于）─────────────────────
  // 设计约束：每个控件都必须落到真实能力（原生 Bridge 或后端 /api/settings）。
  // 没有后端支持的功能不摆假开关 —— 宁可少一项，也不让用户点了没反应。
  var SHEET_TITLES = { appearance: '外观', general: '通用', host: '主机', about: '帮助与关于' };

  function openSheet(kind) {
    var sheet = $('settingsSheet');
    if (!sheet) return;
    sheet.classList.remove('hidden');
    renderSheet(kind);
  }

  function closeSheet() {
    var sheet = $('settingsSheet');
    if (sheet) sheet.classList.add('hidden');
  }

  function renderSheet(kind) {
    var body = $('sheetBody');
    if (!body) return;
    if ($('sheetTitle')) $('sheetTitle').textContent = SHEET_TITLES[kind] || '设置';
    body.innerHTML = '';
    body.scrollTop = 0;
    if (kind === 'appearance') renderAppearance(body);
    else if (kind === 'general') renderGeneral(body);
    else if (kind === 'host') renderHost(body);
    else renderAbout(body);
  }

  function sheetGroup(title) {
    var wrap = el('div', 'setting-group');
    wrap.appendChild(el('div', 'setting-group-title', title));
    var card = el('div', 'setting-card');
    wrap.appendChild(card);
    return { wrap: wrap, card: card };
  }

  function sheetRow(label, desc) {
    var row = el('div', 'setting-row');
    var main = el('div', 'setting-main');
    main.appendChild(el('div', 'setting-label', label));
    if (desc) main.appendChild(el('div', 'setting-desc', desc));
    row.appendChild(main);
    var ctrl = el('div', 'setting-ctrl');
    row.appendChild(ctrl);
    return { row: row, ctrl: ctrl };
  }

  function sheetStaticRow(label, value) {
    var row = sheetRow(label);
    row.ctrl.appendChild(el('span', 'setting-value', value || '—'));
    return row.row;
  }

  function sheetButton(label, desc, onClick) {
    var row = el('button', 'setting-row setting-row--action');
    row.type = 'button';
    var main = el('div', 'setting-main');
    main.appendChild(el('div', 'setting-label', label));
    if (desc) main.appendChild(el('div', 'setting-desc', desc));
    row.appendChild(main);
    row.appendChild(el('span', 'pi-chev', '›'));
    row.onclick = onClick;
    return row;
  }

  // —— 外观 ——
  function themeIndexNow() {
    if (hasBridge() && window.ThinkBuddy.themeIndex) {
      try { return Number(window.ThinkBuddy.themeIndex()) || 0; } catch (_) { /* 回落本地 */ }
    }
    try { return Number(localStorage.getItem('tb-theme-index')) || 0; } catch (_) { return 0; }
  }

  function themePresetName() {
    var item = THEME_PRESETS[themeIndexNow()] || THEME_PRESETS[0];
    return item.name;
  }

  function fontScale() {
    try {
      var v = Number(localStorage.getItem('tb-font-scale'));
      return v >= 0.85 && v <= 1.2 ? v : 1;
    } catch (_) { return 1; }
  }

  function applyFontScale() {
    var s = fontScale();
    var root = document.documentElement.style;
    root.setProperty('--fs-base', Math.round(13 * s) + 'px');
    root.setProperty('--fs-md', Math.round(14 * s) + 'px');
    root.setProperty('--fs-lg', Math.round(15 * s) + 'px');
    root.setProperty('--fs-xl', Math.round(17 * s) + 'px');
  }

  function setFontScale(value) {
    try { localStorage.setItem('tb-font-scale', String(value)); } catch (_) { /* 隐私模式 */ }
    applyFontScale();
    refreshProfileHints();
    toast('字号已调整为 ' + Math.round(value * 100) + '%');
    renderSheet('appearance');
  }

  function chooseTheme(index) {
    try { localStorage.setItem('tb-theme-index', String(index)); } catch (_) { /* 隐私模式 */ }
    if (hasBridge() && window.ThinkBuddy.setThemeIndex) {
      toast('正在切换到「' + THEME_PRESETS[index].name + '」…');
      window.ThinkBuddy.setThemeIndex(index);
      return;
    }
    // 浏览器预览：只在当前页预览主题色，不假装已经持久化。
    document.documentElement.style.setProperty('--primary', THEME_PRESETS[index].color);
    document.documentElement.style.setProperty('--accent', THEME_PRESETS[index].color);
    refreshProfileHints();
    renderSheet('appearance');
    toast('已预览「' + THEME_PRESETS[index].name + '」主题色');
  }

  function renderAppearance(body) {
    var theme = sheetGroup('主题色');
    var picker = el('div', 'theme-picker');
    var current = themeIndexNow();
    THEME_PRESETS.forEach(function (preset, index) {
      var btn = el('button', 'theme-swatch' + (index === current ? ' is-active' : ''));
      btn.type = 'button';
      btn.setAttribute('aria-label', preset.name);
      var dot = el('span', 'theme-dot');
      dot.style.background = preset.color;
      btn.appendChild(dot);
      btn.appendChild(el('span', 'theme-name', preset.name));
      btn.onclick = function () { chooseTheme(index); };
      picker.appendChild(btn);
    });
    theme.card.appendChild(picker);
    theme.card.appendChild(el('div', 'setting-note', '切换主题会重启当前界面，聊天记录不受影响。'));
    body.appendChild(theme.wrap);

    var font = sheetGroup('消息字号');
    var fontRow = sheetRow('正文大小', '只影响聊天气泡里的正文。');
    var seg = el('div', 'setting-seg');
    [['小', 0.9], ['标准', 1], ['大', 1.1]].forEach(function (pair) {
      var btn = el('button', 'setting-seg-btn' + (Math.abs(fontScale() - pair[1]) < 0.01 ? ' is-active' : ''), pair[0]);
      btn.type = 'button';
      btn.onclick = function () { setFontScale(pair[1]); };
      seg.appendChild(btn);
    });
    fontRow.ctrl.appendChild(seg);
    font.card.appendChild(fontRow.row);
    body.appendChild(font.wrap);

    var mode = sheetGroup('深浅模式');
    var dark = document.documentElement.getAttribute('data-theme') !== 'light';
    mode.card.appendChild(sheetStaticRow('当前外观', dark ? '深色' : '浅色'));
    mode.card.appendChild(el('div', 'setting-note', '深浅跟随手机系统设置，在「显示 → 深色模式」里切换。'));
    body.appendChild(mode.wrap);
  }

  // —— 通用 ——
  async function loadUiSettings(force) {
    if (uiCache && !force) return uiCache;
    var data = await apiGet(['/api/settings', '/api/settings/ui']);
    if (!data) return null;
    var ui = data.ui || data;
    uiCache = {
      language: safeText(ui.language) || 'zh',
      response_language: safeText(ui.response_language) || 'zh',
      chat_response_timeout: Number(ui.chat_response_timeout) || null,
      code_block_wrap_long_lines: ui.code_block_wrap_long_lines !== false
    };
    return uiCache;
  }

  async function patchUi(payload) {
    try {
      var res = await fetch('/api/settings/ui', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(payload)
      });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      uiCache = null;
      return true;
    } catch (err) {
      toast('保存失败：' + (err && err.message ? err.message : '网络异常'));
      return false;
    }
  }

  async function renderGeneral(body) {
    body.appendChild(el('div', 'sheet-loading', '正在读取设置…'));
    var ui = await loadUiSettings(true);
    body.innerHTML = '';
    if (!ui) {
      body.appendChild(el('div', 'drawer-empty',
        '读取设置失败：本地引擎可能还没就绪。\n稍后再试，或到「主机」查看引擎日志。'));
      return;
    }

    var lang = sheetGroup('语言');
    var langRow = sheetRow('界面语言', '设置页与按钮的显示语言。');
    var langSeg = el('div', 'setting-seg');
    [['中文', 'zh'], ['English', 'en']].forEach(function (pair) {
      var btn = el('button', 'setting-seg-btn' + (ui.language === pair[1] ? ' is-active' : ''), pair[0]);
      btn.type = 'button';
      btn.onclick = async function () {
        if (await patchUi({ language: pair[1] })) {
          ui.language = pair[1];
          toast('界面语言已保存');
          renderSheet('general');
        }
      };
      langSeg.appendChild(btn);
    });
    langRow.ctrl.appendChild(langSeg);
    lang.card.appendChild(langRow.row);

    var replyRow = sheetRow('回复语言', '模型回答使用的语言。');
    var select = el('select', 'setting-select');
    [['zh', '简体中文'], ['zh-tw', '繁體中文'], ['en', 'English'], ['ja', '日本語'], ['ko', '한국어']]
      .forEach(function (pair) {
        var opt = document.createElement('option');
        opt.value = pair[0];
        opt.textContent = pair[1];
        if (ui.response_language === pair[0]) opt.selected = true;
        select.appendChild(opt);
      });
    select.onchange = async function () {
      if (await patchUi({ response_language: this.value })) toast('回复语言已保存');
    };
    replyRow.ctrl.appendChild(select);
    lang.card.appendChild(replyRow.row);
    body.appendChild(lang.wrap);

    var conv = sheetGroup('对话');
    var timeoutRow = sheetRow('等待回复上限', '超过这个时间没收到任何片段就提示超时。');
    var input = document.createElement('input');
    input.type = 'number';
    input.className = 'setting-input';
    input.min = '30'; input.max = '1800'; input.step = '10';
    input.value = ui.chat_response_timeout || 120;
    input.onchange = async function () {
      var value = Math.max(30, Math.min(1800, Number(this.value) || 120));
      this.value = value;
      try {
        var res = await fetch('/api/settings/chat-response-timeout', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify({ chat_response_timeout: value })
        });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        toast('超时已设为 ' + value + ' 秒');
      } catch (err) {
        toast('保存失败：' + (err && err.message ? err.message : '网络异常'));
      }
    };
    timeoutRow.ctrl.appendChild(input);
    timeoutRow.ctrl.appendChild(el('span', 'setting-unit', '秒'));
    conv.card.appendChild(timeoutRow.row);

    var wrapRow = sheetRow('代码块自动换行', '长代码不横向滚动，直接折行显示。');
    var toggle = el('button', 'setting-switch' + (ui.code_block_wrap_long_lines ? ' is-on' : ''));
    toggle.type = 'button';
    toggle.setAttribute('role', 'switch');
    toggle.setAttribute('aria-checked', String(ui.code_block_wrap_long_lines));
    toggle.onclick = async function () {
      var next = !this.classList.contains('is-on');
      this.classList.toggle('is-on', next);
      this.setAttribute('aria-checked', String(next));
      if (await patchUi({ code_block_wrap_long_lines: next })) {
        ui.code_block_wrap_long_lines = next;
        toast(next ? '已开启自动换行' : '已关闭自动换行');
      } else {
        this.classList.toggle('is-on', !next);
        this.setAttribute('aria-checked', String(!next));
      }
    };
    wrapRow.ctrl.appendChild(toggle);
    conv.card.appendChild(wrapRow.row);
    body.appendChild(conv.wrap);
  }

  // —— 主机 ——
  async function renderHost(body) {
    body.appendChild(el('div', 'sheet-loading', '正在读取主机信息…'));
    var status = await apiGet(['/api/system/status']);
    var online = !!(status && status.backend && status.backend.status === 'online');
    engineReady = online;
    refreshProfileHints();
    body.innerHTML = '';

    var head = sheetGroup('引擎');
    var statusRow = sheetRow('后端状态', location.host ? '本机 ' + location.host : '');
    statusRow.ctrl.appendChild(el('span', 'status-pill ' + (online ? 'is-ok' : 'is-off'),
      online ? '运行中' : '未连接'));
    head.card.appendChild(statusRow.row);
    head.card.appendChild(sheetStaticRow('前端地址', location.origin || '—'));
    body.appendChild(head.wrap);

    var rt = sheetGroup('本地运行时');
    var currentUrl = (hasBridge() && window.ThinkBuddy.runtimeUrl)
      ? safeText(window.ThinkBuddy.runtimeUrl()) : '';
    var row = sheetRow('运行时包地址', '首次启动会下载并解压，约需 1GB 空间。');
    row.row.classList.add('setting-row--stack');
    var input = document.createElement('input');
    input.type = 'url';
    input.className = 'setting-input setting-input--wide';
    input.placeholder = 'https://…/runtime.zip';
    input.value = currentUrl;
    row.ctrl.appendChild(input);
    rt.card.appendChild(row.row);
    var save = el('button', 'setting-btn', '保存地址');
    save.type = 'button';
    save.onclick = function () {
      if (hasBridge() && window.ThinkBuddy.setRuntimeUrl) {
        window.ThinkBuddy.setRuntimeUrl(input.value.trim());
        toast('运行时地址已保存，下次启动生效');
      } else {
        toast('浏览器预览不支持修改运行时地址');
      }
    };
    rt.card.appendChild(save);
    body.appendChild(rt.wrap);

    var actions = sheetGroup('操作');
    actions.card.appendChild(sheetButton('查看引擎日志', '启动失败时先看这里', function () {
      if (hasBridge() && window.ThinkBuddy.openLogs) window.ThinkBuddy.openLogs();
      else toast('浏览器预览没有引擎日志');
    }));
    actions.card.appendChild(sheetButton('重新登录 Tokengine', '刷新账号与模型列表', function () {
      if (hasBridge() && window.ThinkBuddy.relogin) window.ThinkBuddy.relogin();
      else toast('请在 App 内操作');
    }));
    body.appendChild(actions.wrap);
  }

  // —— 帮助与关于 ——
  function renderAbout(body) {
    var version = (hasBridge() && window.ThinkBuddy.version) ? safeText(window.ThinkBuddy.version()) : '—';
    var hero = el('div', 'about-hero');
    hero.appendChild(el('div', 'about-mark', 'TB'));
    hero.appendChild(el('div', 'about-name', 'ThinkBuddy'));
    hero.appendChild(el('div', 'about-ver', '版本 ' + version + ' · 本地引擎版'));
    hero.appendChild(el('div', 'about-desc',
      '把智能学习装进口袋。对话、练习与阅读都跑在手机本地的运行时里，内容不上传到第三方服务器。'));
    body.appendChild(hero);

    var info = sheetGroup('运行信息');
    [
      ['账号', accountState.logged ? accountState.name : '未登录'],
      ['可用模型', accountState.logged ? accountState.count + ' 个' : '—'],
      ['引擎', engineReady === true ? '运行中' : (engineReady === false ? '未就绪' : '检测中')],
      ['前端地址', location.origin || '—']
    ].forEach(function (pair) { info.card.appendChild(sheetStaticRow(pair[0], pair[1])); });
    body.appendChild(info.wrap);

    var help = sheetGroup('帮助');
    help.card.appendChild(sheetButton('查看引擎日志', '启动失败时先看这里', function () {
      if (hasBridge() && window.ThinkBuddy.openLogs) window.ThinkBuddy.openLogs();
      else toast('浏览器预览没有引擎日志');
    }));
    help.card.appendChild(sheetButton('重新登录 Tokengine', '模型列表为空时可用', function () {
      if (hasBridge() && window.ThinkBuddy.relogin) window.ThinkBuddy.relogin();
      else toast('请在 App 内操作');
    }));
    body.appendChild(help.wrap);

    var legal = sheetGroup('许可与来源');
    legal.card.appendChild(el('div', 'setting-note',
      'ThinkBuddy 基于 DeepTutor 开源项目构建，遵循其许可证；第三方组件许可见项目仓库的 THIRD_PARTY_NOTICES。'));
    body.appendChild(legal.wrap);
  }

  // ── 拍照 / 图片选择 ────────────────────────────────────────────
  function onPhoto(url) {
    pendingPhoto = url;
    $('attachThumb').src = url;
    $('attachPreview').classList.remove('hidden');
    toast('图片已加入输入区，补充文字后发送');
  }

  function clearPendingPhoto() {
    pendingPhoto = null;
    $('attachPreview').classList.add('hidden');
  }

  // 无原生 Bridge（例如浏览器预览）时退化成本地文件选择器。
  function fallbackPicker() {
    var node = $('fallbackFile');
    if (!node) {
      node = document.createElement('input');
      node.type = 'file';
      node.id = 'fallbackFile';
      node.accept = 'image/*';
      node.style.display = 'none';
      node.onchange = function () {
        var file = node.files && node.files[0];
        if (!file) return;
        var reader = new FileReader();
        reader.onload = function () { onPhoto(String(reader.result)); };
        reader.readAsDataURL(file);
        node.value = '';
      };
      document.body.appendChild(node);
    }
    node.click();
  }

  function takePhoto() {
    if (hasBridge() && window.ThinkBuddy.takePhoto) window.ThinkBuddy.takePhoto();
    else fallbackPicker();
  }

  function pickImage() {
    if (hasBridge() && window.ThinkBuddy.pickImage) window.ThinkBuddy.pickImage();
    else fallbackPicker();
  }

  // 3 Tab 切换：0=任务 / 1=发现 / 2=我的
  function setTab(index) {
    activeTab = index;
    document.querySelectorAll('.view').forEach(function (v, i) {
      v.classList.toggle('active', i === index);
    });
    document.querySelectorAll('.tabbar .tab').forEach(function (t, i) {
      t.classList.toggle('active', i === index);
    });
    if (index === 1) {
      if (!loaded.experts) loadExperts();
      if (!loaded.skills) loadSkills();
    }
    if (index === 2) {
      // 每次进「我的」都重新拉一次：登录门放行后 WebView 不会自动重载，
      // 只靠首次 bind() 同步的话会一直停在「未登录」。
      syncAccountState();
      syncVersion();
      syncEngineState();
      refreshProfileHints();
    }
  }

  // ── 绑定 ────────────────────────────────────────────────────────
  function bind() {
    setSendingState(false);
    // 恢复上次手动选择，并静默同步一次模型列表：这样顶栏/「我的」页
    // 启动就能显示当前模型，不必先点开抽屉；也能校验选择是否仍有效。
    loadSavedLLM();
    loadModels();
    // 历史抽屉的「新对话」只在部分布局出现；缺失时必须跳过，
    // 否则 bind() 会在这里抛错，后面的发送/会话/抽屉绑定全部失效。
    var drawerNew = $('drawerNewChat');
    if (drawerNew) drawerNew.onclick = function () {
      $('sessionDrawer').classList.add('hidden');
      newChat();
    };
    $('sessionsBtn').onclick = function () {
      $('sessionDrawer').classList.remove('hidden');
      loadSessions();
    };
    $('closeDrawer').onclick = function () { $('sessionDrawer').classList.add('hidden'); };
    $('topNewChat').onclick = newChat;
    $('modelPill').onclick = openModelDrawer;
    $('addBtn').onclick = pickImage;
    // 附件预览的 × ：没有它，图片一旦加进来就只能硬着头皮发出去。
    var attachRemove = $('attachRemove');
    if (attachRemove) attachRemove.onclick = clearPendingPhoto;
    $('searchInput').addEventListener('input', function () { renderSessions(this.value.trim()); });

    // 快捷场景：填入引导语并切换对应能力，不做后端不支持的假入口。
    document.querySelectorAll('.quick-chip').forEach(function (chip) {
      chip.onclick = function () {
        var capability = chip.getAttribute('data-capability');
        if (capability) activeCapability = capability;
        var input = $('input');
        input.value = chip.getAttribute('data-prompt') || '';
        input.style.height = 'auto';
        input.style.height = Math.min(input.scrollHeight, 108) + 'px';
        input.focus();
      };
    });

    // 底部 Tab
    document.querySelectorAll('.tabbar .tab').forEach(function (btn) {
      btn.onclick = function () { setTab(parseInt(btn.getAttribute('data-tab') || '0', 10)); };
    });

    // 发现页 tab 切换
    document.querySelectorAll('.discover-tab').forEach(function (tab) {
      tab.onclick = function () {
        document.querySelectorAll('.discover-tab').forEach(function (t) { t.classList.remove('active'); });
        tab.classList.add('active');
        var pane = tab.getAttribute('data-pane');
        $('pane-experts').classList.toggle('hidden', pane !== 'experts');
        $('pane-skills').classList.toggle('hidden', pane !== 'skills');
      };
    });

    // 激活专家条：× 关闭
    $('expertClose').onclick = function () {
      selectedPersona = null;
      $('expertBar').classList.add('hidden');
    };

    // 我的页
    $('profileCard').onclick = function () {
      if (window.ThinkBuddy && window.ThinkBuddy.relogin) window.ThinkBuddy.relogin();
      else toast('请在原生层登录 Tokengine');
    };
    $('prefsModel').onclick = openModelDrawer;
    $('modelDrawerClose').onclick = function () { $('modelDrawer').classList.add('hidden'); };
    $('modelSearch').addEventListener('input', function () { renderModels(this.value); });

    // 设置面板：四个入口都在 WebView 内展开，不再绕到原生设置首页。
    $('prefsAppearance').onclick = function () { openSheet('appearance'); };
    $('prefsGeneral').onclick = function () { openSheet('general'); };
    $('prefsHost').onclick = function () { openSheet('host'); };
    $('prefsAbout').onclick = function () { openSheet('about'); };
    $('sheetBack').onclick = closeSheet;
    $('sheetClose').onclick = closeSheet;
    $('settingsSheet').onclick = function (event) {
      if (event.target === this) closeSheet();   // 点遮罩关闭
    };

    $('logoutBtn').onclick = function () {
      if (window.ThinkBuddy && window.ThinkBuddy.logout) {
        window.ThinkBuddy.logout();
      } else {
        toast('请在原生层退出登录');
      }
    };

    $('input').addEventListener('keydown', function (event) {
      if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); sendMessage(); }
    });
    $('input').addEventListener('input', function () {
      this.style.height = 'auto';
      this.style.height = Math.min(this.scrollHeight, 108) + 'px';
    });

    // 同步账号状态 + 版本号 + 本地字号
    applyFontScale();
    syncAccountState();
    syncVersion();
    syncEngineState();
    refreshSkillChips();

    // 从后台回到前台（授权登录返回、切回 App）时再同步一次账号。
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) return;
      syncAccountState();
      syncVersion();
      if (activeTab === 2) syncEngineState();
    });
    window.addEventListener('pageshow', function () { syncAccountState(); });
  }

  // 暴露给原生 MainActivity 的 JS Bridge。
  window.__tb = {
    setTab: setTab,
    onPhoto: onPhoto,
    toast: toast,
    takePhoto: takePhoto,
    pickImage: pickImage,
    refresh: function () {
      loaded.sessions = false;
      uiCache = null;
      syncAccountState();
      syncVersion();
      syncEngineState();
    },
    openSettings: openSheet,   // 原生也可以直接指定打开某一页
  };

  applyTheme();
  bind();
  connect();
})();
