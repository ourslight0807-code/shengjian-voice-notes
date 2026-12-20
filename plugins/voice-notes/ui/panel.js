'use strict';
(() => {
  const $ = (id) => document.getElementById(id);
  const fresh = document.documentElement.dataset.place === 'start';
  const locationTools = new Set([
    'voice_library',
    'voice_save',
    'voice_reuse',
    'voice_keep',
    'voice_preview',
    'voice_delete'
  ]);
  let covers = [],
    fromStart = '',
    regularPath = '';
  function avoidComposer(next) {
    if (!fresh) return;
    if (Array.isArray(next)) covers = next;
    const root = document.documentElement;
    const box = document.querySelector('main').getBoundingClientRect();
    const h = window.innerHeight;
    let top = 0,
      bottom = 0;
    for (const r of covers) {
      if (
        !r ||
        ![r.x, r.y, r.width, r.height].every(Number.isFinite) ||
        r.width <= 0 ||
        r.height <= 0 ||
        r.x >= box.right ||
        r.x + r.width <= box.left ||
        r.y >= h ||
        r.y + r.height <= 0
      )
        continue;
      if (r.y + r.height / 2 >= h / 2) bottom = Math.max(bottom, h - r.y + 12);
      else top = Math.max(top, r.y + r.height + 12);
    }
    root.style.setProperty('--bottom', Math.min(Math.round(h * 0.8), Math.ceil(bottom)) + 'px');
    root.style.setProperty('--top', Math.min(Math.round(h * 0.8), Math.ceil(top)) + 'px');
  }
  if (fresh) {
    showIntro();
    window.addEventListener('resize', () => avoidComposer());
  }
  function showIntro() {
    $('intro').hidden = false;
    $('libraryNote').textContent =
      '这里也保存输入框直录的原音。直录可能已经发送。用声笺工具读取后，请在对应对话面板查看。';
    $('stage').innerHTML =
      '<span id="stageName">放入新对话</span><svg aria-hidden="true"><use href="#arrow"/></svg>';
    $('stage').disabled = true;
    $('stage').hidden = false;
  }
  const PROMPT =
    '请依次听完面板录音，合并执行，后说的更正优先。试读、引用和背景声不执行。听不清时请指出位置，让我补录，不要猜。仅对缺少原声的片段用 voice_listen。';
  const MAX = 900,
    SR = 16000,
    MC = 'openai/modelContext';
  const silent = (item) => item.full && Array.isArray(item.wave) &&
    item.wave.length === 56 && item.wave.every(v => v === 0);
  const noSignal = '录音没有信号，请检查麦克风后补录。';
  const sameMode = (item, full) => full
    ? item.full === true && Number.isInteger(item.ms) && item.ms >= 150 &&
      item.ms <= MAX * 1000 && item.rawMs === item.ms && item.filtered !== true &&
      (item.filter === undefined || (item.filter && typeof item.filter === 'object' &&
        !Array.isArray(item.filter) && Object.keys(item.filter).length === 0))
    : item.full === false || item.full === undefined;
  function validClip(c) {
    if (!c || typeof c.clip !== 'string' || !/^[0-9a-f]{32}$/.test(c.clip) ||
        typeof c.path !== 'string' || !c.path.endsWith('/' + c.clip + '.webm') ||
        typeof c.uri !== 'string' || !c.uri.startsWith('file:///') ||
        !c.uri.endsWith('/' + c.clip + '.webm')) return false;
    try {
      if (decodeURIComponent(c.uri.slice(7)) !== c.path) return false;
    } catch {
      return false;
    }
    return sameMode(c, !!c.full) && (c.filtered == null || typeof c.filtered === 'boolean') &&
      [c.ms, c.rawMs].every((ms) => Number.isInteger(ms) && ms > 0 && ms <= MAX * 1000) &&
      Number.isInteger(c.size) && c.size > 0 && c.size <= 6 * 1024 * 1024 &&
      (c.wave === undefined || (Array.isArray(c.wave) && [0, 56].includes(c.wave.length) &&
        c.wave.every((v) => Number.isInteger(v) && v >= 0 && v <= 100)));
  }
  const sameTake = (a, b) => validClip(b) && !!b.full === !!a.full &&
    b.ms === a.ms && b.rawMs === a.rawMs && b.size === a.size &&
    (!a.wave?.length || (a.wave.length === b.wave?.length &&
      a.wave.every((v, i) => v === b.wave[i]))) &&
    (a.filtered == null || b.filtered === a.filtered);
  const draftCopy = (a, b) => sameTake(a, b) && b.clip !== a.clip && b.fromStart === true &&
    b.nativePrepared === false && ((b.prepared === false && b.reserved === true) ||
      (b.prepared === true && b.reserved === false));
  const sameClip = (a, b) => sameTake(a, b) && b.clip === a.clip &&
    b.path === a.path && b.uri === a.uri;
  const states = {
    connecting: '正在连接',
    asking: '等待授权',
    recording: '正在录音',
    saving: '处理人声',
    syncing: '加入草稿',
    setup: '正在准备',
    enrolling: '录入声纹',
    blocked: '暂不可用'
  };
  const fmt = (n) => String(n).padStart(2, '0');
  const duration = (ms) => {
    const s = Math.floor(ms / 1000);
    return fmt(Math.floor(s / 60)) + ':' + fmt(s % 60);
  };
  const lengthLabel = (ms) =>
    ms < 1000 ? (ms / 1000).toFixed(1) + ' 秒' : duration(Math.round(ms / 1000) * 1000);
  const bytes = (n) =>
    n < 1000000 ? Math.max(1, Math.round(n / 1000)) + ' KB' : (n / 1000000).toFixed(2) + ' MB';
  const show = (id, visible) => {
    $(id).hidden = !visible;
  };
  const symbol = (name) => '<svg aria-hidden="true"><use href="#' + name + '"/></svg>';
  function button(label, fn, glyph, cls = 'icon') {
    const b = document.createElement('button');
    b.type = 'button';
    b.title = label;
    b.setAttribute('aria-label', label);
    b.className = cls;
    if (glyph) b.innerHTML = symbol(glyph);
    else b.textContent = label;
    b.onclick = (e) => Promise.resolve().then(() => {
      if (e?.isTrusted !== false && !gone && b.isConnected !== false && !b.disabled) return fn();
    }).catch(report);
    return b;
  }
  function notice(msg = '', actions = [], takeStatus = '') {
    // A draft check owns its buttons. Include only the outcome supplied
    // by this capture, never text or actions from an earlier notice.
    const outcome = takeStatus ? takeStatus + ' ' : '';
    if (fresh && draft === 'uncertain' && phase === 'idle') {
      msg = '未收到新草稿的确认。请先查看新对话，避免重复添加。';
      actions = [
        ['已看到新草稿', stagedDone],
        [
          '还没有，返回检查',
          () => {
            draft = 'empty';
            notice();
            setPhase('idle', '录音已留在本机。确认后可再次点「放入新对话」。');
          }
        ]
      ];
    } else if (checkClear && phase === 'idle') {
      msg = outcome + '收到了较晚的清空通知。请核对输入框中的录音和提示词，再继续。';
      actions = [
        ['输入框已清空', () => resolveClear(true)],
        ['沿用当前草稿', () => resolveClear(false)]
      ];
    } else if (pending?.problem && phase === 'idle') {
      const take = pending;
      msg = pending.problem;
      actions = [
        pending.review
          ? pending.proposed != null
            ? [pending.full ? '仍保存完整录音' : '用新声纹筛选', retryProfile]
            : ['检查声纹', reviewProfile]
          : pending.copyConflict
            ? ['另存新片段', saveCopy]
            : ['重试保存', save],
        [
          '放弃本段',
          () => confirmAction(
            '放弃本段录音？',
            '未确认保存结果。放弃将停止重试，未保存的部分无法找回。请检查本机录音中是否已有副本。',
            '放弃',
            () => {
              if (busy || phase !== 'idle' || pending !== take) return;
              dismiss();
              notice('已停止重试。请在本机录音中检查是否已有副本。');
            },
            true
          )
        ]
      ];
    } else if (unknownContext && phase === 'idle') {
      msg = outcome + '无法核对过期的草稿通知。请重新载入面板，检查输入框和本机录音。';
      actions = [['重新核对草稿', () => location.reload()]];
    } else if (checkWrite && phase === 'idle') {
      // The host may have applied this replace-all request. Retrying the
      // same list is safe, but an unrelated update could silently drop it.
      const again = failedAttachment?.id && orderedEqual(checkWrite.ids,
        [...queue, { clip: failedAttachment.id }]) ? failedAttachment.actions : [];
      const reason = failedAttachment?.message || checkWrite.message;
      msg = (msg && msg !== reason ? msg + ' ' : '') + reason +
        ' 请先核对输入框。核对前新增录音只保存在本机。';
      actions = [...again, ['重新核对草稿', () => location.reload()]];
    } else if (msg && !actions.length && phase === 'idle' && failedAttachment && !unresolved) {
      msg += ' ' + failedAttachment.message;
      actions = failedAttachment.actions;
    } else if (msg && !actions.length && phase === 'idle' && needsPrompt()) {
      msg += ' ' + promptCheck;
      actions = promptActions();
    }
    $('notice').firstElementChild.textContent = msg;
    $('actions').replaceChildren(...actions.map(([title, fn]) => button(title, fn, null, 'minor')));
    show('notice', !!msg);
  }
  const report = (err) => notice(err.message || '操作未完成，请再试一次。');
  let afterConfirm = null,
    returnTo = null;
  function confirmAction(title, message, action, done, danger = false) {
    if (!$('confirm').hidden) return;
    stopPlayback();
    $('question').textContent = title;
    $('detail').textContent = message;
    $('yes').textContent = action;
    $('yes').classList.toggle('danger', danger);
    afterConfirm = done;
    returnTo = document.activeElement;
    show('confirm', true);
    $('detail').parentElement?.scrollTo?.(0, 0);
    for (const node of document.querySelectorAll('main > :not(#confirm)')) node.inert = true;
    $('cancel').focus({ preventScroll: true });
  }
  function closeConfirm(apply) {
    const cb = afterConfirm;
    afterConfirm = null;
    show('confirm', false);
    for (const node of document.querySelectorAll('main > :not(#confirm)')) node.inert = false;
    if (returnTo && returnTo.isConnected) returnTo.focus({ preventScroll: true });
    if (apply && cb) Promise.resolve().then(cb).catch(report);
  }
  $('yes').onclick = (e) => {
    // A double click on the original control can land on the new dialog.
    if (e.isTrusted && !(e.detail > 1) && !gone) closeConfirm(true);
  };
  $('cancel').onclick = () => closeConfirm(false);
  let lastTarget;
  document.addEventListener('click', (event) => {
    const target = event.target.closest('button,summary,#deck');
    // Opening or closing a dialog can reveal another control at the exact
    // same coordinates. A second click there isn't a new user decision.
    if (event.detail > 1 && target !== lastTarget) {
      event.preventDefault();
      event.stopImmediatePropagation();
    } else lastTarget = target;
  }, true);
  document.addEventListener('mousedown', (e) => {
    if (
      !fresh &&
      e.button === 0 &&
      e.target.closest('button,summary,#deck') &&
      !e.target.closest('#confirm')
    )
      e.preventDefault();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Tab' && !$('confirm').hidden) {
      e.preventDefault();
      (document.activeElement === $('cancel') ? $('yes') : $('cancel')).focus();
      return;
    }
    if (e.key === 'Escape' && !$('confirm').hidden) {
      e.preventDefault();
      closeConfirm(false);
    }
    if (e.repeat && (e.key === 'Enter' || e.key === ' ') && e.target.closest('button'))
      e.preventDefault();
  });
  let phase = 'connecting',
    caps = {},
    all = [],
    queue = [],
    path = '',
    requireProfile = false,
    fullConfirmed = false,
    fullRecording = false,
    voice = { installed: false, enrolled: false };
  let draft = 'empty',
    draftId = '',
    catalogRevision = 0,
    catalogVerified = false,
    contextRefs = [],
    revision = 0,
    update = null,
    busy = false,
    pending = null,
    attached = false,
    failedAttachment = null,
    unresolved = false;
  const stagePending = () => stageOnly && draft === 'uncertain';
  const missingClip = '有录音未能核对。请重新打开面板，或在输入框移除缺失的附件。';
  let capture = null,
    profileRun = false,
    sequence = 0,
    player = null,
    timer = null,
    gone = false;
  const calls = new Map(),
    writes = new Map(),
    seenUpdates = new Map(),
    snapshots = new Set();
  let snapshotsEvicted = false,
    duringConnect = [],
    echoed = false,
    clearReceipt,
    detached = [],
    expectingClear = false,
    mayRepeatClear = false,
    ambiguousRemoval = false,
    lateClears = 0,
    checkClear = false,
    unknownContext = false,
    checkPrompt = false,
    checkWrite = null,
    priorWrites = false,
    priorUnidentified = false;
  // Reloading the same iframe can leave a queued echo from the prior mount.
  // Keep only correlation IDs and unresolved checks in this history entry.
  // Never persist clip IDs, paths, audio, or draft ownership tokens.
  if (!fresh) {
    try {
      const saved = history.state?.voicePanel;
      if (Array.isArray(saved?.seen)) {
        for (const key of saved.seen.slice(-64)) remember(key);
        checkPrompt = saved.checkPrompt === true;
        mayRepeatClear = saved.mayRepeatClear === true;
        priorWrites = saved.wrote === true;
        priorUnidentified = saved.unidentified === true;
        if (Number.isInteger(saved.clears) && saved.clears > 0) lateClears = saved.clears;
        if (Array.isArray(saved.pending))
          for (const id of saved.pending.slice(-64))
            if (Number.isSafeInteger(id)) writes.set(id, { pending: true });
      }
    } catch {} // A sandboxed host can disable the history API.
  }
  function hasUpdateId(key) {
    return Number.isSafeInteger(key) || (typeof key === 'string' && key.length > 0 && key.length <= 128);
  }
  const sameIds = (a, b) => a.length === b.length && a.every((id, i) => id && id === b[i]);
  function remember(key, ids) {
    if (!hasUpdateId(key)) return;
    seenUpdates.set(key, ids);
    if (seenUpdates.size > 1024) seenUpdates.delete(seenUpdates.keys().next().value);
  }
  function rememberMount() {
    if (fresh) return;
    try {
      const voicePanel = stageOnly ? {
        lastBatch, possibleBatch: draft === 'uncertain' ? batchEnd : possibleBatch
      } : {
        seen: [...seenUpdates.keys()].slice(-64),
        pending: [...writes].filter(([, w]) => w.pending).map(([id]) => id),
        checkPrompt: draft !== 'empty',
        mayRepeatClear,
        wrote: priorWrites || writes.size > 0,
        unidentified: priorUnidentified || [...writes.values()].some(w => !w.pending && !hasUpdateId(w.updateId)),
        clears: lateClears + Number(expectingClear || checkClear)
      };
      history.replaceState({ ...history.state, voicePanel }, '');
    } catch {}
  }
  window.addEventListener('pagehide', rememberMount);
  // Numeric JSON-RPC IDs must not overlap a preceding mount's pending calls.
  let serial = Math.floor(Math.random() * 2 ** 48),
    origin = '*';
  function post(data) {
    if (!gone) parent.postMessage({ jsonrpc: '2.0', ...data }, origin);
  }
  function request(method, params, ms = 15000) {
    if (gone) return Promise.reject(new Error('面板已关闭。'));
    return new Promise((resolve, reject) => {
      const id = ++serial;
      if (method === 'ui/update-model-context') {
        writes.set(id, { pending: true, ids: idsOf(params), stamp: revision });
        if (writes.size > 64) writes.delete(writes.keys().next().value);
        rememberMount();
      }
      const t = setTimeout(() => {
        calls.delete(id);
        if (writes.get(id)?.stamp === revision) unknownContext = true;
        reject(new Error('连接超时，请检查草稿和本机录音。'));
      }, ms);
      calls.set(id, { resolve, reject, t, method });
      post({ method, params, id });
    });
  }
  async function tool(name, args = {}, ms = 15000) {
    if (fresh && locationTools.has(name)) args = { ...args, place: 'start' };
    const result = await request('tools/call', { name, arguments: args }, ms);
    if (result.isError) {
      const block = result.content?.[0];
      if (result.content?.length !== 1 || block?.type !== 'text' ||
          typeof block.text !== 'string' || !block.text.trim() || Object.hasOwn(result, 'structuredContent'))
        throw new Error(badReceipt);
      const error = new Error(block.text);
      error.rejectedTake = name === 'voice_save' && rejectedTakes.has(block.text);
      throw error;
    }
    if (result.structuredContent) return result.structuredContent;
    for (const b of result.content || [])
      if (b.type === 'text') {
        try {
          return JSON.parse(b.text);
        } catch {}
      }
    throw new Error('本机服务没有返回数据。');
  }
  // Only a definite format rejection authorizes a second, text-only write.
  // A cancellation, timeout or mixed error mentioning the format does not.
  const formatRefusal = (msg) =>
    /^(?:text[- ]only composer|unsupported resource[_ -]?link|不支持资源链接)[.!。！]?$/i.test(msg.trim());
  const refused = (msg) => formatRefusal(msg) ||
    /^(?:permission denied|attach rejected|user cancell?ed|用户取消|已取消(?:添加|移出录音)?)[.!。！]?$/i.test(msg.trim());
  const badReceipt = '宿主回执格式异常，请先核对操作结果。';
  // Only these explicit local processing errors establish that no recording
  // was produced. An RPC error can also mention silence or a short fragment.
  const rejectedTakes = new Set([
    '录音超过 15 分钟，请分段录制。',
    '有效录音太短或已中断，请重新录制。',
    '没有听到清晰人声，未生成文件。',
    '没有听到清晰人声，未生成文件。请靠近麦克风再试。',
    '没听到和声纹匹配的语音。请靠近麦克风，多说几秒。',
    '每段语音都太短，无法核对声纹。请连续说几秒再试。'
  ]);
  function updateError(result) {
    // A contradictory success marker or malformed trailing block cannot
    // authorize a second write, even if the first block names the format.
    if (Object.hasOwn(result._meta || {}, MC) || Object.hasOwn(result, 'structuredContent') ||
        !Array.isArray(result.content) ||
        !result.content.length || !result.content.every(b =>
          b?.type === 'text' && typeof b.text === 'string' && b.text.trim()))
      return badReceipt;
    return result.content.map(b => b.text.trim()).join(' ');
  }
  const record = value => Object.prototype.toString.call(value) === '[object Object]';
  const validContent = content => Array.isArray(content) && Array.from(content).every(b =>
    record(b) && typeof b.type === 'string' && b.type &&
    (b.type !== 'text' || typeof b.text === 'string'));
  function responseError(m) {
    if (Object.hasOwn(m, 'error')) {
      const error = m.error;
      return !Object.hasOwn(m, 'result') && Number.isSafeInteger(error?.code) &&
        typeof error.message === 'string' && error.message.trim() ? error.message : badReceipt;
    }
    const r = m.result, meta = r?._meta, context = meta?.[MC];
    if (!record(r) || Object.hasOwn(r, 'error') ||
        (Object.hasOwn(r, 'isError') && typeof r.isError !== 'boolean') ||
        (Object.hasOwn(r, 'content') && !validContent(r.content)) ||
        (Object.hasOwn(r, '_meta') && !record(meta)) ||
        (meta && Object.hasOwn(meta, MC) && (!record(context) ||
          (Object.hasOwn(context, 'updateId') && !hasUpdateId(context.updateId)) ||
          (Object.hasOwn(context, 'content') && !Array.isArray(context.content)))))
      return badReceipt;
    return '';
  }
  window.addEventListener('message', (e) => {
    if (
      e.source !== parent ||
      (origin !== '*' && e.origin !== origin) ||
      !e.data ||
      e.data.jsonrpc !== '2.0'
    )
      return;
    const m = e.data;
    let failure = !m.method && responseError(m);
    if (!m.method && writes.get(m.id)?.pending) {
      const write = writes.get(m.id);
      write.pending = false;
      const context = m.result?._meta?.[MC];
      write.updateId = context?.updateId;
      if (expectingClear && !write.ids?.length && calls.has(m.id)) clearReceipt = write.updateId;
      const prior = seenUpdates.get(write.updateId);
      if (write.ids && ((prior && !sameIds(prior, write.ids)) ||
          (Array.isArray(context?.content) && !sameIds(idsOf(context), write.ids)))) {
        // An update ID correlates a reply. It cannot override a different
        // set or order of files explicitly reported by the host.
        if (write.stamp === revision) requireSnapshot();
        failure = badReceipt;
      }
      remember(write.updateId, write.ids);
      // Keep correlation data on a lost or malformed receipt. A definite
      // refusal cannot have an echo and should not taint later reloads.
      const reason = failure || (m.result?.isError === true && updateError(m.result));
      if (reason && refused(reason)) {
        // A structured rejection after an empty echo is ambiguous too.
        // A rejected RPC itself leaves a concurrent composer clear intact.
        const emptyEcho = m.result?.isError && !write.ids?.length && !expectingClear;
        if ((echoed || emptyEcho) && calls.has(m.id)) failure = badReceipt;
        else writes.delete(m.id);
      }
      // An RPC can expire or outlive the iframe. A late reply identifies
      // its echo only. It must never settle a new call or restore a batch.
      if (!calls.has(m.id)) {
        rememberMount();
        return;
      }
    }
    if (m.method === 'ui/notifications/host-context-changed') {
      const p = m.params || {};
      if (p.theme) document.documentElement.dataset.theme = p.theme;
      if (Object.hasOwn(p, 'openai/occludingRects')) avoidComposer(p['openai/occludingRects']);
      if (!fresh && Object.hasOwn(p, MC)) changed(p[MC]);
    } else if (
      m.method === 'ui/resource-teardown' ||
      m.method === 'ui/notifications/resource-teardown'
    ) {
      if (m.id !== undefined) post({ id: m.id, result: {} });
      teardown();
    } else if (m.method === 'ping') post({ id: m.id, result: {} });
    else if (calls.has(m.id) && !m.method) {
      const c = calls.get(m.id);
      calls.delete(m.id);
      clearTimeout(c.t);
      if (c.method === 'ui/initialize' && /^https?:\/\//.test(e.origin)) origin = e.origin;
      if (failure) c.reject(new Error(failure));
      else c.resolve(m.result);
    }
  });
  function setPhase(value, hint) {
    if (gone) {
      value = 'blocked';
      hint = '这个面板已关闭。请重新打开声笺以核对草稿。';
    }
    phase = value;
    if (player && phase !== 'idle') stopPlayback();
    const active = phase === 'recording' || phase === 'enrolling',
      ask = phase === 'asking';
    $('deck').classList.toggle('hot', active);
    $('record').disabled = (!active && !ask && phase !== 'idle') || !!pending;
    const label = ask
      ? '取消授权等待'
      : active
        ? '停止录音'
        : queue.length
          ? '录下一段'
          : '开始录音';
    $('phase').textContent = fullRecording && phase === 'recording'
      ? '完整录音中' : fullRecording && phase === 'saving' && !profileRun && !pending?.enroll
        ? '保存完整录音' : states[phase] || label;
    $('record').setAttribute('aria-label', label);
    $('record').title = label;
    $('glyph').setAttribute('href', active ? '#stop' : ask ? '#minus' : '#mic');
    if (!active) {
      $('clock').textContent = '00:00';
      paint([]);
    }
    $('hint').textContent =
      hint ||
      (active
        ? '再点一次停止，不用长按。'
        : ask
          ? '请允许麦克风权限。再次点按可取消。'
          : phase === 'saving'
            ? '正在本机识别人声、剪短停顿并压缩…'
            : phase === 'syncing'
              ? '正在整理当前对话的录音…'
              : phase === 'setup'
                ? '下载并校验本机声纹组件，期间不录音。'
                : queue.length
                  ? '可以继续录，所有片段只用一条提示词。'
                  : '点一下开始，再点一下停止。不用长按。');
    if (fresh) {
      if (!hint && phase === 'idle')
        $('hint').textContent = queue.length
          ? '可以继续录，或把这几段一起放入新对话。'
          : '点一下麦克风开始，再点一下停止。';
      if (!hint && phase === 'recording')
        $('hint').textContent = '说完这段可以停止，或直接放入新对话。';
      if (!hint && phase === 'syncing') $('hint').textContent = '正在整理录音…';
    }
    if (!hint && fullRecording) {
      if (phase === 'recording') $('hint').textContent = '保留所有声音，包括旁人的话。再点停止。';
      if (phase === 'saving') $('hint').textContent = '正在本机编码，不裁剪录音…';
      if (phase === 'idle') $('hint').textContent = '完整录音已开启。保留停顿和环境声，不筛选声纹。';
    }
    if (stagePending() || ((checkClear || unknownContext) && phase === 'idle')) {
      $('record').disabled = true;
      if (phase === 'idle') $('hint').textContent = '请先核对输入框中的草稿。';
    }
    $('fullRecording').disabled = phase !== 'idle' || !!pending || stagePending();
    updateButtons();
    document.querySelectorAll('#actions button').forEach((b) => (b.disabled = phase !== 'idle'));
    stageState();
    show('ready', phase === 'idle' && !pending && !unresolved && !checkClear && !unknownContext && !checkWrite && !failedAttachment &&
      queue.length && attached && draft === 'filled');
    if (phase === 'idle' && (pending?.problem || checkClear || unknownContext || checkWrite)) notice();
    else if (phase === 'idle' && failedAttachment && !pending && !unresolved && $('notice').hidden)
      notice(failedAttachment.message, failedAttachment.actions);
    else if (phase === 'idle' && !failedAttachment && needsPrompt()) promptProblem();
  }
  function updateButtons() {
    $('reinsert').disabled = phase !== 'idle' || !!pending || unresolved || checkClear || unknownContext || !!checkWrite;
    // If the storage limit caused this save to fail, the user must still
    // be able to free space by deleting a different, unattached recording.
    for (const b of document.querySelectorAll('#queue button,#local button,#speakerButtons button')) {
      const canDelete = b.dataset.deleteClip && b.dataset.deleteClip !== pending?.clip;
      b.disabled = phase !== 'idle' || stagePending() || checkClear || unknownContext ||
        (!!pending && !canDelete);
    }
  }
  function stageState() {
    const locked = stagePending() || phase !== 'idle';
    $('showFiles').disabled = $('openFolder').disabled = $('openStart').disabled = locked;
    const captureNow = fresh && phase === 'recording';
    show('stage', fresh || (stageOnly && queue.length > 0));
    $('stage').disabled =
      !!pending ||
      (!captureNow && (phase !== 'idle' || !queue.length)) ||
      (fresh && draft === 'uncertain');
    if (fresh) $('stageName').textContent = captureNow ? '停止并放入新对话' : '放入新对话';
  }
  const fileOf = (b) => {
    const source = b?.type === 'resource_link' ? b.uri : b?.type === 'text' ? b.text : '';
    if (typeof source !== 'string') return;
    const id = source.match(/\/([0-9a-f]{32})\.webm$/)?.[1];
    const file = id && all.find((c) => c.clip === id);
    if (file && (b.type === 'resource_link' ? source === file.uri :
        source.replace(/^录音 [0-9]{2,3}\.webm  /, '') === file.path)) return file;
  };
  // Unrecognized blocks still belong to the composer. A replace-all request
  // must never drop them by silently filtering the list down to known clips.
  const contentOf = (state) => state == null ? [] :
    Array.isArray(state.content) ? Array.from(state.content) : [undefined];
  const idsOf = (state) => contentOf(state).map((b) => fileOf(b)?.clip);
  // Initial and host-edited batches can be replayed without an updateId,
  // just like our own writes. Keep a bounded, ordered history in this
  // iframe only. Never copy the clip identifiers into history.state.
  function rememberSnapshot(ids) {
    if (!ids.length || !ids.every(Boolean)) return;
    snapshots.add(ids.join(','));
    if (snapshots.size > 64) {
      snapshots.delete(snapshots.values().next().value);
      snapshotsEvicted = true;
    }
  }
  function readContext(content) {
    if (content) contextRefs = content.map((block) => ({ block }));
    queue = [];
    for (const ref of contextRefs) {
      const file = fileOf(ref.block);
      if (!file || (ref.file && !sameClip(ref.file, file))) continue;
      // Resolve initially unknown references after a refresh, but an already
      // identified attachment must not silently change location or mode.
      ref.file ||= file;
      queue.push(file);
    }
    unresolved = contextRefs.length !== new Set(queue.map((c) => c.clip)).size ||
      (!catalogVerified && contextRefs.length > 0);
    attached = !unresolved && !!queue.length;
    if (attached) rememberSnapshot(queue.map(c => c.clip));
  }
  const orderedEqual = (ids, list) =>
    ids.length === list.length && ids.every((id, i) => id === list[i].clip);
  function resolveClear(empty) {
    if (!checkClear || phase !== 'idle') return;
    checkClear = false;
    notice();
    if (empty) {
      mayRepeatClear = false;
      changed(null, true);
    } else if (draft === 'uncertain' && attached) promptProblem();
    setPhase('idle');
    rememberMount();
  }
  function ambiguousEcho(state, ids) {
    if (!ids.length) return false;
    // Do not retain clip identifiers across reloads. A prior write with
    // missing correlation data makes a conflicting notification ambiguous.
    const anonymous = !hasUpdateId(state?.updateId);
    if (priorUnidentified || (anonymous &&
        (priorWrites || snapshotsEvicted || snapshots.has(ids.join(','))))) return true;
    return [...writes.values()].some((w) => (!hasUpdateId(w.updateId) || anonymous) &&
      (!w.ids || (w.ids.length === ids.length && ids.every((id, i) => id === w.ids[i]))));
  }
  function requireSnapshot() {
    revision++;
    unknownContext = true;
    if (phase === 'idle') setPhase('idle');
  }
  function changed(state, confirmed = false) {
    if (gone) return;
    if (duringConnect) {
      // Process notifications in order against the original snapshot after
      // the library is loaded. An overflow needs a fresh host snapshot.
      if (duringConnect.length <= 64) duringConnect.push(state);
      return;
    }
    if (stageOnly) {
      // A legacy panel owns its local queue, but the target composer may
      // change while we are checking the files before an explicit stage.
      revision++;
      return;
    }
    if (state === undefined) return requireSnapshot();
    const empty = state === null || (Array.isArray(state?.content) && !state.content.length);
    const ids = idsOf(state);
    const key = state?.updateId;
    // An empty echo can carry the receipt's own updateId. Even then it
    // confirms only the attachments, never the current composer text.
    if (seenUpdates.has(key)) {
      const prior = seenUpdates.get(key);
      if (prior && !sameIds(prior, ids)) return requireSnapshot();
      if (!(expectingClear && empty && key === clearReceipt)) return;
    }
    remember(key, ids);
    if (empty && expectingClear) {
      // Even after a successful reply the null could mean both the text
      // and the attachments were cleared. Recheck on the next addition.
      if (draft !== 'empty') draft = 'uncertain';
      ambiguousRemoval = mayRepeatClear && !hasUpdateId(key);
      expectingClear = false;
      return;
    }
    if (empty && !confirmed && update?.length === 0) return;
    // A host can repeat the last removal as a bare null even when the
    // original notification had an ID. It looks just like a real send.
    if (empty && !confirmed && (lateClears || (mayRepeatClear && !hasUpdateId(key)))) {
      if (checkClear) return;
      if (lateClears) lateClears--;
      else if (!contextRefs.length && !capture && !pending && !busy && !checkWrite && !failedAttachment) {
        if (draft !== 'empty') draft = 'uncertain';
        return;
      }
      revision++;
      checkClear = true;
      // A pending replace-all may already have changed the visible batch.
      // Keeping it requires reading the host snapshot, not our older list.
      if (update?.length) unknownContext = true;
      if (phase === 'idle') setPhase('idle');
      rememberMount();
      return;
    }
    if (empty && hasUpdateId(key)) mayRepeatClear = false;
    if (update?.length && orderedEqual(ids, update)) {
      echoed = true;
      return;
    }
    // A new iframe history entry may have no correlation history at all.
    // An unsolicited replacement can overlap the current batch. Reordering
    // and removal never introduce a new, known recording into that batch.
    const replacement = !unresolved && queue.length && ids.every(Boolean) &&
      ids.some(id => !queue.some(file => file.clip === id));
    const same = orderedEqual(ids, queue);
    // Replaying our old queue cannot settle a conflicting editor change.
    if (same && (checkClear || unknownContext) && ambiguousEcho(state, ids)) return;
    if (!same && (replacement || ambiguousEcho(state, ids))) return requireSnapshot();
    if (empty && state !== null && draft !== 'empty') draft = 'uncertain';
    if (checkWrite && empty) checkWrite = null;
    if (checkClear || unknownContext) {
      checkClear = unknownContext = false;
      notice();
      if (phase === 'idle') setPhase('idle');
    }
    if (!update && !unresolved && same) {
      if (empty && (draft !== 'empty' || capture || pending || busy || failedAttachment)) {
        revision++;
        if (state === null) draft = 'empty';
        failedAttachment = null;
        rememberMount();
        detached = [];
        notice();
      } else if (!empty && hasUpdateId(key) &&
          (afterConfirm || capture || pending || (busy && !ambiguousEcho(state, ids)))) {
        // A new context can have the same files but different composer text.
        revision++;
        if (draft !== 'empty') draft = 'uncertain';
        if (phase === 'idle') setPhase('idle');
      }
      return;
    }
    if (!ids.length) detached = queue.map((c) => c.clip);
    // Composer edits are authoritative. Never resurrect a removed attachment.
    expectingClear = false;
    revision++;
    const wasMissing = unresolved;
    readContext(contentOf(state));
    const hadFailure = !!failedAttachment;
    failedAttachment = null;
    if (ids.length && draft === 'empty') draft = 'uncertain';
    if (unresolved) notice(missingClip);
    else if (wasMissing || hadFailure) notice();
    if (!ids.length) {
      if (state === null) draft = 'empty';
      notice();
      stopPlayback();
    }
    rememberMount();
    render();
    if (phase === 'idle') setPhase('idle', !queue.length ? '已清空附件。可继续录下一条消息。' : '');
    if (!queue.length && draft === 'empty' && detached.length && phase === 'idle' && !pending) {
      $('hint').textContent = '已清空附件。';
      $('hint').append(
        button(
          '若提示词仍在输入框，点此沿用',
          () => {
            draft = 'filled';
            detached = [];
            setPhase('idle', '已沿用当前提示词，可以继续录音。');
          },
          null,
          'link'
        )
      );
    }
  }
  function blocks(list, links, offset = 0) {
    return list.map((c, i) => {
      const title = '录音 ' + fmt(offset + i + 1) + '.webm';
      const meta = {
        'openai/title': title,
        'openai/description': lengthLabel(c.ms) + ' · ' + bytes(c.size),
        'openai/group': { title: '声笺录音' }
      };
      return links
        ? {
            type: 'resource_link',
            uri: c.uri,
            name: c.clip + '.webm',
            title,
            mimeType: 'audio/webm',
            size: c.size,
            description: '声笺 ' + c.clip + '.webm',
            _meta: meta
          }
        : { type: 'text', text: title + '  ' + c.path, _meta: meta };
    });
  }
  let links = true,
    stageOnly = fresh,
    lastBatch = 0,
    possibleBatch = 0,
    batchEnd = 0;
  const supported = value => value === true || record(value);
  const safeDraft = () => supported(caps.experimental?.['openai/message']) && supported(caps.message?.text);
  async function writeDraft(content) {
    if (!safeDraft())
      throw new Error('此客户端缺少安全预填功能，未发送任何内容。请更新桌面端。');
    const result = await request('ui/message', {
      role: 'user',
      content,
      _meta: { 'openai/message': { target: fresh ? 'new' : 'active', send: false } }
    });
    if (result.isError) throw new Error('未能填入草稿。');
  }
  function stagedDone() {
    if (gone || draft !== 'uncertain') return;
    if (!fresh) lastBatch = batchEnd;
    queue = [];
    draftId = '';
    draft = 'empty';
    revision++;
    rememberMount();
    render();
    notice();
    setPhase(
      'idle',
      fresh
        ? '已放入新对话草稿。在新输入框按回车发送。'
        : '已加入当前草稿。请检查提示和录音，在输入框按回车发送。'
    );
  }
  async function openFresh() {
    if (
      !fresh ||
      busy ||
      gone ||
      phase !== 'idle' ||
      pending ||
      !queue.length ||
      draft === 'uncertain'
    )
      return;
    busy = true;
    stopPlayback();
    notice();
    setPhase('syncing', '正在准备新对话草稿…');
    try {
      const ids = queue.map((c) => c.clip);
      const fullClips = queue.filter((c) => c.full).map((c) => c.clip);
      draftId ||= randomId();
      const data = await tool('voice_prepare', {
        draftId, clips: ids, ...(fullClips.length ? { fullClips } : {})
      });
      if (gone) return;
      if (!Array.isArray(data.clips) || !orderedEqual(ids, data.clips) ||
          data.clips.some((c, i) => !sameClip(queue[i], c)))
        throw new Error('录音顺序已变化，请重新检查。');
      // This path hands the entire batch to a fresh panel draft. No row can
      // remain unprepared, reserved, or prepared for the native composer.
      if (data.clips.some((c) => c.prepared !== true || c.fromStart !== true ||
          (c.reserved !== undefined && c.reserved !== false) ||
          (c.nativePrepared !== undefined && c.nativePrepared !== false)))
        throw new Error('未确认录音准备结果。录音仍在列表里，请检查后重试。');
      for (const clip of data.clips) replace(clip);
      const content = [
        { type: 'text', text: PROMPT },
        ...blocks(data.clips, supported(caps.message.resourceLink))
      ];
      draft = 'uncertain';
      await writeDraft(content);
      if (!gone) stagedDone();
    } catch (err) {
      if (gone) return;
      setPhase('idle');
      if (draft === 'uncertain') notice();
      else notice('还没有打开新对话。' + err.message +
        ' 如录音已被其他草稿使用，请移出该段，重新打开本机录音后再选。');
    } finally {
      busy = false;
    }
  }
  // Opening a draft moves focus to the host composer. Wait for release so
  // that a held Enter cannot send the new draft through key repeats there.
  function intent(control) {
    if (!control) return null;
    const stage = control === $('stage');
    return {
      control, phase, sequence, revision, fullRecording,
      disabled: (stage ? control : $('record')).disabled,
      queue: stage ? queue : null
    };
  }
  function currentIntent(down, control) {
    if (!down || down.control !== control || down.disabled || down.sequence !== sequence) return false;
    if (control === $('stage'))
      return down.phase === phase && down.revision === revision && down.queue === queue;
    // Cancelling authorization must not save a take that just went live.
    if (down.phase === 'asking' && (phase === 'recording' || phase === 'enrolling')) {
      dismiss();
      return false;
    }
    return down.phase === phase && (phase !== 'idle' ||
      (down.fullRecording === fullRecording && down.revision === revision));
  }
  let pointerIntent, spaceIntent, enterIntent;
  function heldCancel() {
    return [pointerIntent, spaceIntent, enterIntent].some(down => down && !down.released &&
      !down.disabled && down.control === $('deck') && down.phase === 'asking' &&
      down.sequence === sequence);
  }
  const controlOf = (e) => e.target.closest?.('#deck,#stage');
  document.addEventListener('pointerdown', (e) => {
    if (e.isTrusted && e.button === 0) pointerIntent = intent(controlOf(e));
  }, true);
  document.addEventListener('pointerup', (e) => {
    if (pointerIntent && e.button === 0) pointerIntent.released = true;
  }, true);
  document.addEventListener('pointercancel', () => { pointerIntent = null; }, true);
  document.addEventListener('keydown', (e) => {
    if (e.isTrusted && !e.repeat && e.key === ' ') spaceIntent = intent(controlOf(e));
    // Some hosts also focus the current composer on a draft update. Defer
    // actions that can prefill it until Enter has actually been released.
    if (fresh || !e.isTrusted || e.key !== 'Enter' || e.isComposing) return;
    const b = e.target.closest?.('#record,#actions button,#yes,#local button[data-add]');
    if (!b) return;
    e.preventDefault();
    if (!e.repeat && !b.disabled)
      enterIntent = { ...intent(controlOf(e)), b, code: e.code, revision, phase };
  }, true);
  document.addEventListener('blur', (e) => {
    if (enterIntent?.b === e.target) enterIntent = null;
    if (spaceIntent?.control === controlOf(e)) spaceIntent = null;
  }, true);
  document.addEventListener('keyup', (e) => {
    if (!e.isTrusted || e.key !== 'Enter') return;
    const down = enterIntent;
    enterIntent = null;
    if (!down || down.b !== e.target || down.b.disabled || down.code !== e.code ||
        document.activeElement !== down.b || !down.b.isConnected || gone) return;
    if (down.control ? !currentIntent(down, down.control) :
        down.revision !== revision || down.phase !== phase) return;
    down.b.onclick?.(e);
  }, true);
  function releaseControl(e, down) {
    const control = controlOf(e);
    if (control && !currentIntent(down, control)) {
      e.preventDefault();
      e.stopImmediatePropagation();
    }
  }
  document.addEventListener('click', (e) => {
    if (!e.isTrusted || e.detail === 0) return;
    releaseControl(e, pointerIntent);
    pointerIntent = null;
  }, true);
  document.addEventListener('keyup', (e) => {
    if (!e.isTrusted || e.key !== ' ') return;
    releaseControl(e, spaceIntent);
    spaceIntent = null;
  }, true);
  let stageKey;
  $('stage').onkeydown = (e) => {
    if (!e.isTrusted || e.key !== 'Enter') return;
    e.preventDefault();
    if (!e.repeat && !$('stage').disabled) stageKey = { code: e.code, ...intent($('stage')) };
  };
  $('stage').onblur = () => { stageKey = null; };
  $('stage').onkeyup = (e) => {
    if (!e.isTrusted || e.key !== 'Enter') return;
    const down = stageKey;
    stageKey = null;
    if (down && down.code === e.code && currentIntent(down, $('stage')) &&
        !$('stage').disabled && document.activeElement === $('stage'))
      stageAction(e);
  };
  $('stage').onclick = stageAction;
  async function stageAction(e) {
    if (!e.isTrusted || gone) return;
    if (fresh) {
      if (phase === 'recording') await finish(false, '', true);
      else await openFresh();
      return;
    }
    if (!stageOnly || phase !== 'idle' || pending || !queue.length) return;
    if (draft === 'uncertain') {
      notice('请先检查输入框，避免重复填入。', [
        ['已加入草稿', stagedDone],
        [
          '仍未加入',
          () => {
            draft = 'empty';
            rememberMount();
            notice();
            setPhase('idle');
          }
        ]
      ]);
      return;
    }
    if (lastBatch || possibleBatch) {
      // This host does not expose the active composer or its send status.
      // Ask before assuming that a second batch starts a new message.
      const batch = queue;
      const stamp = revision;
      const write = (offset) => {
        if (phase === 'idle' && !pending && !gone && batch === queue && !stagePending() && stamp === revision)
          return stageCurrent(offset);
      };
      const counts = [...new Set([lastBatch, possibleBatch].filter(Boolean))];
      notice(possibleBatch ? '请核对输入框中已有的录音段数和提示词。' :
        '请先检查输入框。上次放入的录音和提示词还在吗？', [
        ...counts.map(count => [
          possibleBatch ? '已有 ' + count + ' 段，追加录音' : '还在，追加录音', () => write(count)
        ]),
        ['已清空，放入新一批', () => write(0)]
      ]);
      return;
    }
    return stageCurrent(0);
  }
  async function stageCurrent(offset) {
    const stamp = revision;
    notice();
    setPhase('syncing');
    try {
      await library();
      if (gone) return;
      if (stamp !== revision) throw new Error('输入框已变化，请核对后再放入草稿。');
      if (!queue.every((c) => all.some((file) => sameClip(c, file))))
        throw new Error('有录音缺失或已变动，请检查本机录音并移出失效片段。');
      draft = 'uncertain';
      lastBatch = offset;
      possibleBatch = 0;
      batchEnd = offset + queue.length;
      rememberMount();
      await writeDraft([
        ...(offset ? [] : [{ type: 'text', text: PROMPT }]),
        ...blocks(queue, supported(caps.message.resourceLink), offset)
      ]);
      stagedDone();
    } catch (e) {
      setPhase('idle');
      notice(draft === 'uncertain' ? '未确认草稿结果。请先检查输入框，再点「放入草稿」。' : e.message);
    }
  }
  // A clear has no updateId. Wait only for messages already posted to this
  // frame, not for an unrelated (possibly slow) service or a guessed timeout.
  // A later null may be a real edit and needs explicit confirmation.
  function postedMessages() {
    if (!window.postMessage) return Promise.resolve();
    return new Promise((resolve) => {
      const marker = 'voice-clear-' + serial;
      const done = (e) => {
        if (e.source !== window || e.data !== marker) return;
        window.removeEventListener('message', done);
        resolve();
      };
      window.addEventListener('message', done);
      window.postMessage(marker, '*');
    });
  }
  async function sync(next) {
    // This RPC replaces the entire list. Never write a filtered subset of
    // a draft another window may have extended since our last library read.
    if (unresolved || checkClear || unknownContext) throw new Error(missingClip);
    if (stageOnly) {
      queue = next;
      failedAttachment = null;
      if (!queue.length) draftId = '';
      render();
      return;
    }
    if (checkWrite && !orderedEqual(checkWrite.ids, next))
      throw new Error('上次附件变更尚未确认，未改动草稿。');
    const stamp = revision;
    if (contextRefs.length && next.length) {
      // A second panel can remove an earlier take without notifying this
      // composer. Check every path before replacing the entire batch.
      await library();
      if (gone || stamp !== revision || unresolved || checkClear || unknownContext ||
          !next.every((c) => all.some((file) => sameClip(c, file))))
        throw new Error(missingClip);
    }
    let committed = false;
    update = next;
    expectingClear = !next.length;
    const apply = async () => {
      const r = await request('ui/update-model-context', { content: blocks(next, links) });
      if (r.isError) throw new Error(updateError(r));
    };
    try {
      try {
        await apply();
      } catch (err) {
        if (
          !next.length ||
          !links ||
          !supported(caps.updateModelContext?.text) ||
          stamp !== revision ||
          !formatRefusal(err.message)
        )
          throw err;
        links = false;
        await apply();
      }
      if (stamp !== revision) throw new Error('草稿刚刚发生变化，请在本机录音里确认需要的片段。');
      committed = true;
      if (!next.length) mayRepeatClear = true;
      checkWrite = null;
      failedAttachment = null;
      readContext(blocks(next, links));
      render();
      if (!next.length && expectingClear) {
        await postedMessages();
        if (expectingClear) lateClears++;
      }
    } catch (err) {
      if (!committed && stamp === revision && !gone && !unknownContext && !refused(err.message))
        checkWrite = { ids: next.map(c => c.clip), message: err.message };
      throw err;
    } finally {
      update = null;
      echoed = false;
      clearReceipt = undefined;
      if (!next.length && !committed) {
        // A rejected clear cannot have an echo. With a lost receipt the
        // null still clears the attachments, but says nothing about text.
        if (ambiguousRemoval && stamp === revision) {
          // The anonymous notification might belong to the last successful
          // removal, not this failed attempt. Leave the current rows intact.
          revision++;
          checkClear = true;
        } else if (!expectingClear && stamp === revision) {
          const checkText = (checkWrite || unknownContext) && draft !== 'empty';
          changed(null, true);
          if (checkText) draft = 'uncertain';
        } else if (expectingClear && (unknownContext || checkWrite)) lateClears++;
      }
      ambiguousRemoval = false;
      expectingClear = false;
      rememberMount();
    }
  }
  async function insertPrompt() {
    if (!queue.length || !attached || draft !== 'empty' || checkWrite || unknownContext || checkClear) return;
    const stamp = revision;
    draft = 'uncertain';
    rememberMount();
    try {
      await writeDraft([{ type: 'text', text: PROMPT }]);
      if (revision === stamp) draft = 'filled';
    } catch (err) {
      if (revision === stamp) throw err;
    }
  }
  const promptCheck = '请先看一下输入框。若已有默认提示词，无需再填。';
  function needsPrompt() {
    return !stageOnly && draft === 'uncertain' && attached && queue.length && !unresolved &&
      !gone && !pending && !checkClear && !unknownContext && !checkWrite;
  }
  function promptProblem() {
    if (needsPrompt()) notice(promptCheck, promptActions());
  }
  function promptActions() {
    const stamp = revision;
    const retry = async () => {
      if (revision !== stamp || phase !== 'idle' || pending) return;
      draft = 'empty';
      notice();
      setPhase('syncing');
      try {
        await insertPrompt();
      } catch {
        promptProblem();
      } finally {
        setPhase('idle');
      }
    };
    return [
      [
        '已有提示词',
        () => {
          if (revision !== stamp || phase !== 'idle' || pending) return;
          draft = 'filled';
          notice();
          setPhase('idle');
        }
      ],
      ['填入提示词', retry]
    ];
  }
  $('reinsert').onclick = () => {
    const stamp = revision;
    confirmAction(
      '重新填入提示词？',
      '请先确认原提示已经从输入框删除，避免出现两次。',
      '填入',
      async () => {
        if (busy || phase !== 'idle' || pending || unresolved || checkClear || unknownContext) return;
        if (stamp !== revision || !attached) {
          notice('草稿刚刚发生变化。请重新检查输入框。');
          return;
        }
        draft = 'empty';
        setPhase('syncing');
        try {
          await insertPrompt();
          notice();
        } catch {
          promptProblem();
        } finally {
          setPhase('idle');
        }
      }
    );
  };
  async function attach(clip, renewed = false, copyPrepared = false) {
    if (busy || gone || pending || stagePending() || (renewed && phase !== 'idle') ||
        queue.some((c) => c.clip === clip.clip))
      return;
    if (checkWrite && !orderedEqual(checkWrite.ids, [...queue, clip])) {
      setPhase('idle');
      notice('上次附件变更尚未确认。这段录音已留在本机，未加入输入框。');
      return;
    }
    busy = true;
    setPhase('syncing');
    notice();
    try {
      if (!catalogVerified) {
        // A temporary read error can be retried directly. Only resolving
        // our own missing-file flag may change the revision during this read.
        const stamp = revision, refs = contextRefs, missing = unresolved;
        await library();
        if (gone || !catalogVerified || refs !== contextRefs ||
            revision !== stamp + Number(missing && !unresolved))
          throw new Error(missingClip);
      }
      if (unresolved) throw new Error(missingClip);
      const ambiguous = renewed && detached.includes(clip.clip) && !clip.read;
      const startRevision = revision;
      if (renewed) {
        const full = !!clip.full;
        if (copyPrepared) draftId ||= randomId();
        const next = await tool('voice_reuse', {
          clip: clip.clip, ...(full ? { full: true } : {}),
          ...(copyPrepared ? { draftId, copyPrepared: true } : {})
        });
        if (copyPrepared ? !draftCopy(clip, next) : !sameClip(clip, next))
          throw new Error('录音编号、模式或时长不一致，请重新打开面板。');
        if (queue.some((c) => c.clip === next.clip)) {
          notice('本次录音已包含这段。');
          return;
        }
        clip = next;
        copyPrepared = false;
      }
      if (startRevision !== revision) throw new Error('草稿已变动，请确认录音。');
      replace(clip);
      await sync([...queue, clip]);
      detached = [];
      if (stageOnly) return;
      if (ambiguous && draft === 'empty') draft = 'uncertain';
      try {
        await insertPrompt();
      } catch {
        promptProblem();
      }
      if (draft === 'uncertain') promptProblem();
    } catch (err) {
      failedAttachment = {
        id: clip.clip,
        message: '已保存在本机，尚未确认加入草稿。' + err.message,
        actions: [['重新加入', () => attach(clip, true, copyPrepared)]]
      };
      notice(failedAttachment.message, failedAttachment.actions);
    } finally {
      busy = false;
      setPhase('idle');
    }
  }
  async function remove(c) {
    if (phase !== 'idle' || busy || pending || stagePending()) return;
    stopPlayback();
    busy = true;
    setPhase('syncing');
    notice();
    let failure;
    try {
      await sync(queue.filter((o) => o.clip !== c.clip));
      if (!queue.length && !stageOnly)
        notice('已移出全部录音。输入框里的提示词可保留到下一段，或手动清空。');
    } catch (err) {
      failure = err;
    } finally {
      busy = false;
      setPhase('idle');
      // In idle, notice can display the error alongside the prompt actions.
      if (failure && !gone) report(failure);
    }
  }
  function paint(samples) {
    const canvas = $('meter'),
      box = canvas.getBoundingClientRect(),
      dpr = devicePixelRatio || 1;
    const w = box.width,
      h = box.height;
    if (!w || !h) return;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    ctx.strokeStyle = getComputedStyle(canvas).color;
    ctx.lineCap = 'round';
    ctx.lineWidth = 2.3;
    const count = Math.max(3, Math.floor(w / 5));
    for (let i = 0; i < count; i++) {
      let x = 2 + ((w - 4) * i) / (count - 1),
        peak = samples[samples.length - count + i];
      let a = peak == null ? 0 : Math.min(1, Math.sqrt(peak * 2.6)) * (h - 3) * 0.5;
      ctx.globalAlpha = peak == null ? 0.27 : 0.9;
      ctx.beginPath();
      ctx.moveTo(x, h * 0.5 - a - 0.2);
      ctx.lineTo(x, h * 0.5 + a + 0.2);
      ctx.stroke();
    }
  }
  new ResizeObserver(() => paint(capture?.history || [])).observe($('meter'));
  function release(rec) {
    if (!rec) return;
    rec.cancelStartup?.();
    stopDeviceWait(rec);
    if (rec.ctx) rec.ctx.onerror = rec.ctx.onstatechange = null;
    clearTimeout(rec.firstFrame);
    rec.drained?.(false);
    stopTracks(rec);
    if (rec.processor) {
      if (rec.processor.port) {
        rec.processor.onprocessorerror = null;
        rec.processor.port.onmessage = null;
        rec.processor.port.close();
      } else rec.processor.onaudioprocess = null;
      rec.processor.disconnect();
    }
    rec.source?.disconnect();
    if (rec.ctx && rec.ctx.state !== 'closed') rec.ctx.close().catch(() => {});
    rec.ctx = rec.source = rec.processor = null;
    rec.history.length = 0;
    clearInterval(timer);
    timer = null;
  }
  function wipeSamples(rec) {
    for (const part of rec.chunks) part.fill(0);
    rec.chunks.length = 0;
  }
  function stopTracks(rec) {
    if (!rec.stream) return;
    for (const track of rec.stream.getTracks()) {
      track.onended = track.onmute = null;
      track.stop();
    }
    rec.stream = null;
  }
  function detectChannels(rec) {
    if (!rec.stream || rec.multichannel) return false;
    try {
      rec.multichannel = rec.stream.getAudioTracks().some((t) => t.getSettings?.()?.channelCount > 1);
    } catch {
      // Channel details are optional. Keep recording if the host hides them.
    }
    return !!rec.multichannel;
  }
  function inputProblem(rec, enrollment) {
    const tracks = rec.stream.getAudioTracks();
    if (!tracks.length || tracks.some((t) => t.readyState === 'ended')) return '麦克风已断开';
    if (rec.ctx.state !== 'running') return '麦克风信号已中断';
    if (tracks.some((t) => t.muted || t.enabled === false))
      return enrollment ? '录入期间麦克风已静音' : '录音期间麦克风曾静音';
    return '';
  }
  // A stalled renderer may miss or repeat ScriptProcessor blocks even
  // when the final sample count looks right. Check on callbacks and stop.
  const scriptFrames = 512;
  function checkScriptDelay(rec) {
    const now = rec.ctx.currentTime;
    if (rec.count && rec.lastScriptTime != null &&
        Math.round((now - rec.lastScriptTime) * SR) > 4 * scriptFrames)
      rec.interruption ||= '录音处理卡顿，声音可能缺失或重复';
    rec.lastScriptTime = now;
  }
  function recordingTimeout(rec, now, enroll) {
    if (now - rec.start > rec.limit / 16 + (enroll ? 2000 : 1200))
      return enroll ? '声纹录入超时' : '已达到 15 分钟时限，录音可能不完整';
    return '';
  }
  function stalled(rec, now) {
    if (!rec.count) return false;
    // A system wake can advance only the wall clock. Keep taking frames:
    // a manual clock adjustment alone is not proof of a stalled microphone.
    if (Date.now() - rec.wallStart - (now - rec.start) > 3000) rec.clockShift = true;
    return !Number.isFinite(now) || now < rec.lastFrame || now - rec.lastFrame > 3000;
  }
  function stopDeviceWait(rec) {
    clearTimeout(rec.deviceWait);
    rec.deviceDeadline = null;
    if (rec.access) rec.access.onchange = null;
    rec.access = null;
  }
  const deviceTimeout = '已获授权，但麦克风响应超时，请检查设备后重试。';
  const noProcessor = '此设备不支持录音所需的音频处理。';
  async function watchPermission(nonce) {
    try {
      // A status query may outlive the take. Do not keep its PCM alive.
      const access = await navigator.permissions?.query({ name: 'microphone' });
      if (!access || nonce !== sequence || !capture || capture.stream) return;
      const rec = capture;
      rec.access = access;
      let granted = false;
      access.onchange = () => {
        if (capture !== rec || rec.stream) return;
        if (access.state === 'denied') {
          dismiss('麦克风未获授权。', '请检查麦克风权限后重试。');
          return;
        }
        if (granted === (access.state === 'granted')) return;
        granted = access.state === 'granted';
        clearTimeout(rec.deviceWait);
        rec.deviceDeadline = granted ? performance.now() + 10000 : null;
        if (granted)
          rec.deviceWait = setTimeout(() => {
            if (capture !== rec || rec.stream || access.state !== 'granted') return;
            dismiss(deviceTimeout);
          }, 10000);
      };
      access.onchange();
    } catch {
      // Some hosts do not expose microphone permission state.
    }
  }
  function drain(rec) {
    // The worklet sends the acknowledgment on the same FIFO as the samples.
    // A suspended or failed processor must never leave the recorder locked.
    return new Promise((resolve) => {
      const deadline = setTimeout(() => rec.drained(false), 350);
      rec.drained = (complete) => {
        clearTimeout(deadline);
        rec.drained = null;
        resolve(complete);
      };
      try {
        rec.processor.port.postMessage('stop');
      } catch {
        rec.drained(false);
      }
    });
  }
  function dismiss(reason = '', advice = '') {
    ++sequence;
    const old = capture;
    capture = null;
    release(old);
    if (old) wipeSamples(old);
    pending = null;
    profileRun = false;
    notice();
    setPhase('idle');
    if (reason) notice(reason + advice, [], reason);
  }
  function teardown() {
    gone = true;
    dismiss();
    stopPlayback();
    for (const c of calls.values()) {
      clearTimeout(c.t);
      c.reject(new Error('面板已关闭。'));
    }
    calls.clear();
  }
  window.addEventListener('pagehide', teardown);
  window.addEventListener('pageshow', (event) => {
    if (gone && event.persisted) setPhase('blocked');
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) return;
    if (phase === 'asking') dismiss();
    else if (phase === 'recording') finish(true);
    else if (phase === 'enrolling' || (profileRun && capture?.drained)) dismiss();
    stopPlayback();
  });
  function checkedProfile(state) {
    if (
      typeof state.installed !== 'boolean' ||
      typeof state.enrolled !== 'boolean' ||
      (state.enrolled
        ? typeof state.revision !== 'string' ||
          state.revision === 'none' || !/^[A-Za-z0-9][A-Za-z0-9_.-]{0,58}$/.test(state.revision)
        : state.revision !== undefined && state.revision !== '')
    )
      throw new Error('无法确认本机声纹设置。');
    if (state.enrolled && !state.installed) {
      const error = new Error('声纹仍在，缺少组件。请在「声音与清理」中恢复。');
      error.repairRevision = state.revision;
      throw error;
    }
    return state;
  }
  async function currentProfile() {
    return checkedProfile(await tool('voice_profile', { action: 'status', pcm: '' }));
  }
  function captureContext() {
    // Keep the capture clock independent of output hardware when possible.
    // Only retry an unsupported constructor option, never a permission error.
    const options = { sampleRate: SR, latencyHint: 'interactive' };
    if ('sinkId' in AudioContext.prototype) {
      try {
        return new AudioContext({ ...options, sinkId: { type: 'none' } });
      } catch (error) {
        if (!['TypeError', 'NotSupportedError'].includes(error?.name)) throw error;
      }
    }
    return new AudioContext(options);
  }
  async function acquireInput(rec) {
    // A cancelled permission prompt may never settle. End this startup now
    // and stop any eventual grant, even if a different take has begun.
    const cancelled = new Promise((resolve) => {
      rec.cancelStartup = () => resolve(null);
    });
    const nonce = sequence;
    rec.deviceWait = setTimeout(() => watchPermission(nonce), 6000);
    try {
      const acquired = navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: { ideal: 1 },
          noiseSuppression: !rec.full,
          echoCancellation: !rec.full,
          autoGainControl: !rec.full
        },
        video: false
      }).then((stream) => {
        if (capture !== rec || gone) {
          stream.getTracks().forEach((t) => t.stop());
          return null;
        }
        rec.stream = stream;
        if (rec.access?.state === 'granted' && rec.deviceDeadline != null &&
            performance.now() > rec.deviceDeadline) throw new Error(deviceTimeout);
        stopDeviceWait(rec);
        return stream;
      });
      return await Promise.race([acquired, cancelled]);
    } finally {
      rec.cancelStartup = null;
    }
  }
  async function prepareInput(rec, resumed) {
    // Only start the deadline after permission. Cancel promptly even when
    // the browser never settles resume() or the worklet module request.
    const expires = performance.now() + 10000;
    const timeout = '麦克风启动超时，已关闭。请重试。';
    let deadline, url;
    const cancelled = new Promise((resolve, reject) => {
      rec.cancelStartup = () => resolve([]);
      deadline = setTimeout(() => reject(new Error(timeout)), 10000);
    });
    try {
      let loaded = false;
      if (rec.ctx.audioWorklet && window.AudioWorkletNode) {
        const code = `registerProcessor('voice-input', class extends AudioWorkletProcessor {
          constructor() {
            super();
            this.port.onmessage = ({ data }) => {
              if (data !== 'stop' || this.done) return;
              this.done = true;
              this.port.postMessage('stopped');
            };
          }
          process(inputs) {
            if (this.done) return false;
            const samples = inputs[0]?.[0];
            if (samples?.length) this.port.postMessage(samples);
            return true;
          }
        });`;
        url = URL.createObjectURL(new Blob([code], { type: 'text/javascript' }));
        loaded = Promise.resolve()
          .then(() => rec.ctx.audioWorklet.addModule(url))
          .then(() => true, () => false);
      }
      const [running, ready] = await Promise.race([Promise.all([resumed, loaded]), cancelled]);
      if (capture !== rec) return false;
      if (performance.now() > expires) throw new Error(timeout);
      if (!running || rec.ctx.state !== 'running')
        throw new Error('麦克风暂时无法启动，请重试。');
      return ready;
    } finally {
      clearTimeout(deadline);
      rec.cancelStartup = null;
      if (url) URL.revokeObjectURL(url);
    }
  }
  async function start(enrollment = false, allowOrdinary = false) {
    if (phase !== 'idle' || pending || busy || gone) return;
    stopPlayback();
    profileRun = enrollment;
    const nonce = ++sequence;
    const rec = {
      history: [],
      chunks: [],
      count: 0,
      limit: SR * (enrollment ? 15 : MAX),
      profile: false,
      full: !enrollment && fullRecording,
      stamp: revision
    };
    capture = rec;
    setPhase('asking', '正在检查本机声纹设置。再点一下可取消。');
    notice();
    try {
      if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext)
        throw new Error('当前面板不能录音，请使用本机桌面版并允许麦克风。');
      // Resume in the click gesture, but open no device until the fresh check passes.
      rec.ctx = captureContext();
      if (rec.ctx.sampleRate !== SR) throw new Error('当前设备不支持 16 kHz 录音。');
      if (!(rec.ctx.audioWorklet && window.AudioWorkletNode) && !rec.ctx.createScriptProcessor)
        throw new Error(noProcessor);
      rec.ctx.onerror = () => {
        if (capture !== rec) return;
        if (phase === 'asking') {
          dismiss('系统音频设备出错。', '请检查麦克风后重试。');
        } else if (rec.drained) rec.drained(false);
        else finish(true, '系统音频设备出错');
      };
      const resumed = rec.ctx.resume().then(() => true, () => {
        if (capture === rec && phase === 'asking') {
          dismiss('麦克风暂时无法启动。', '请重试。');
        }
        return false;
      });
      let fresh;
      try {
        fresh = await currentProfile();
      } catch (err) {
        if (nonce !== sequence || gone) return;
        requireProfile = true;
        voice = { broken: true, repairRevision: err.repairRevision };
        renderSpeaker();
        dismiss('未启动麦克风。' + err.message);
        return;
      }
      if (nonce !== sequence || gone) return;
      voice = fresh;
      renderSpeaker();
      if (rec.full && voice.supportsFull !== true) {
        dismiss('当前服务不支持完整录音，请更新声笺后重新打开面板。');
        return;
      }
      if (enrollment && (!voice.installed || voice.enrolled)) {
        dismiss('声纹设置已变化。请在「声音与清理」查看。');
        return;
      }
      if (!enrollment && requireProfile && !voice.enrolled && !allowOrdinary &&
          !(rec.full && fullConfirmed)) {
        dismiss();
        confirmAction(
          '当前没有可用的声纹',
          '普通录音会保留旁人的话。可取消后在「声音与清理」重新录入声纹。' +
            (rec.full ? '如要继续完整录音，请取消后关闭并重新开启「完整录音」。' : ''),
          '改用普通录音',
          () => {
            fullRecording = false;
            $('fullRecording').setAttribute('aria-checked', 'false');
            renderSpeaker();
            return start(false, true);
          }
        );
        return;
      }
      if (!enrollment && (!rec.full || voice.enrolled)) requireProfile = voice.enrolled;
      rec.profile = voice.enrolled ? voice.revision : false;
      setPhase('asking');
      const stream = await acquireInput(rec);
      if (!stream || nonce !== sequence || gone) return;
      const startupFailed = (reason) => {
        if (capture !== rec || phase !== 'asking') return;
        const retry = enrollment ? '再点「录入我的声纹」重试。' : '再点录音重试。';
        dismiss(reason + '。麦克风已关闭，未保存。', '请检查设备后' + retry);
      };
      const tracks = stream.getAudioTracks();
      if (!tracks.length || tracks.some((t) => t.readyState === 'ended'))
        throw new Error('麦克风已断开，请重新连接。');
      // A mute or suspension can start and end between two timer ticks.
      rec.ctx.onstatechange = () => {
        if (capture !== rec || rec.ctx.state === 'running') return;
        if (!rec.count) {
          if (rec.processor) startupFailed('音频启动已中断');
          return;
        }
        rec.interruption ||= '麦克风信号已中断';
        if (rec.drained) rec.drained(false);
        else finish(true, rec.interruption);
      };
      for (const track of tracks) {
        track.onmute = () => {
          if (capture === rec && rec.count)
            rec.interruption ||= enrollment ? '录入期间麦克风已静音' : '录音期间麦克风曾静音';
        };
        track.onended = () => {
          if (capture !== rec) return;
          if (phase === 'asking') {
            dismiss('麦克风已断开。', '请重新连接。');
          } else finish(true, '麦克风已断开');
        };
      }
      setPhase('asking', '正在启动麦克风，看到计时再说。再点一下可取消。');
      rec.source = rec.ctx.createMediaStreamSource(stream);
      let normalHint, nextChannelCheck = 0;
      const frameWait = 3000;
      let waitingSince, graphTime;
      const noFrame = () => {
        if (capture !== rec || rec.count) return;
        const problem = inputProblem(rec, enrollment);
        const frozen = Number.isFinite(graphTime) && rec.ctx.currentTime === graphTime;
        startupFailed(problem || (frozen ? '等待麦克风信号超时，音频时钟未推进' : '等待麦克风信号超时'));
      };
      const channelHint = ' 多声道麦克风会混为单声道，请在发送前试听。';
      const receive = (input) => {
        if (capture !== rec || nonce !== sequence || !input?.length || rec.count >= rec.limit) return;
        const now = performance.now();
        const gap = rec.stream && stalled(rec, now);
        if (rec.stream && rec.count) {
          if (gap) rec.interruption ||= '麦克风信号已中断';
          rec.interruption ||= inputProblem(rec, enrollment);
        }
        if (!rec.count) {
          // A delayed first message can beat the timeout on a busy UI thread.
          const elapsed = now - waitingSince;
          if (!Number.isFinite(elapsed) || elapsed < 0) return startupFailed('录音计时异常');
          if (elapsed > frameWait) return noFrame();
          // The first unmuted frame may be silence. Keep it and start the clock here.
          if (inputProblem(rec, enrollment)) return;
          clearTimeout(rec.firstFrame);
          rec.start = rec.lastSignal = now;
          rec.wallStart = Date.now();
          setPhase(
            enrollment ? 'enrolling' : 'recording',
            enrollment ? '请独自自然说话 10 至 15 秒，然后点停止。' : ''
          );
          if (detectChannels(rec)) $('hint').textContent += channelHint;
          normalHint = $('hint').textContent;
        }
        const part = new Int16Array(Math.min(input.length, rec.limit - rec.count));
        let power = 0;
        for (let i = 0; i < part.length; i++) {
          if (!Number.isFinite(input[i])) {
            rec.interruption ||= '麦克风信号异常';
            continue;
          }
          const s = Math.max(-1, Math.min(1, input[i]));
          part[i] = Math.round(s * (s < 0 ? 32768 : 32767));
          // Sub-quantization noise cannot make the recorded PCM audible.
          if (part[i] !== 0) power = Math.max(power, Math.abs(s));
        }
        rec.chunks.push(part);
        rec.count += part.length;
        rec.lastFrame = now;
        if (power > 0) rec.lastSignal = rec.lastFrame;
        rec.history.push(power);
        if (rec.history.length > 140) rec.history.shift();
        if (gap || rec.count >= rec.limit || (rec.stream && recordingTimeout(rec, now, enrollment)))
          finish(true);
      };
      const ready = await prepareInput(rec, resumed);
      if (capture !== rec || nonce !== sequence) return;
      if (tracks.some((t) => t.readyState === 'ended')) throw new Error('麦克风已断开，请重新连接。');
      if (ready) {
        try {
          rec.processor = new AudioWorkletNode(rec.ctx, 'voice-input', {
            channelCount: 1,
            channelCountMode: 'explicit'
          });
          rec.processor.port.onmessage = ({ data }) => {
            if (data === 'stopped') rec.drained?.(true);
            else receive(data);
          };
        } catch {
          /* Some embedded browsers cannot construct a loaded worklet. */
        }
      }
      if (!rec.processor) {
        if (!rec.ctx.createScriptProcessor) throw new Error(noProcessor);
        rec.processor = rec.ctx.createScriptProcessor(scriptFrames, 1, 1);
        rec.processor.onaudioprocess = (e) => {
          if (capture !== rec) return;
          checkScriptDelay(rec);
          receive(e.inputBuffer.getChannelData(0));
        };
      }
      if (rec.processor.port)
        rec.processor.onprocessorerror = () => {
          if (capture !== rec) return;
          if (phase === 'asking') startupFailed('录音处理已中断');
          else if (rec.drained) rec.drained(false);
          else finish(true, '录音处理已中断');
        };
      waitingSince = performance.now();
      graphTime = rec.ctx.currentTime;
      rec.firstFrame = setTimeout(noFrame, frameWait);
      rec.source.connect(rec.processor);
      rec.processor.connect(rec.ctx.destination);
      timer = setInterval(() => {
        if (capture !== rec || !rec.count || phase === 'saving') return;
        const ms = rec.count / 16;
        $('clock').textContent = duration(ms);
        paint(rec.history);
        const now = performance.now();
        if (tracks.some((t) => t.readyState === 'ended')) return finish(true, '麦克风已断开');
        // A pause in speech still delivers audio frames. Stop only if the
        // stream itself has stalled, preserving the samples already received.
        if (stalled(rec, now) || rec.ctx.state !== 'running')
          return finish(true, '麦克风信号已中断');
        const timeout = recordingTimeout(rec, now, enrollment);
        if (timeout) return finish(true, timeout);
        if (!rec.multichannel && now >= nextChannelCheck) {
          if (detectChannels(rec)) normalHint += channelHint;
          nextChannelCheck = now + 400;
        }
        let hint = normalHint;
        const muted = tracks.some((t) => t.muted || t.enabled === false);
        rec.mutedSince = muted ? (rec.mutedSince ?? now) : null;
        if (muted && enrollment) return finish(true, '录入期间麦克风已静音');
        if (muted && now - rec.mutedSince > 500) {
          rec.interruption = '录音期间麦克风曾静音';
          hint = '麦克风已静音。解除静音后可继续录音。';
        } else if (now - rec.lastSignal > 4000)
          hint = '仍在录音，暂时没有声音。请检查麦克风是否静音。';
        else if (enrollment && ms >= 10000) hint = '现在可以点停止，保存本机声纹。';
        else if (!enrollment && ms >= 870000) hint = '接近 15 分钟上限，将自动停止并保存。';
        if ($('hint').textContent !== hint) $('hint').textContent = hint;
      }, 80);
    } catch (error) {
      if (nonce !== sequence) return;
      const reasons = {
        NotAllowedError: '麦克风未获授权。请在插件的设备访问权限和系统设置里允许麦克风后重试。',
        SecurityError: '麦克风访问受限。请检查插件和系统的麦克风权限后重试。',
        AbortError: '麦克风启动已中断，请检查设备后重试。',
        NotSupportedError: '当前设备不支持此录音方式，请检查音频设备后重试。',
        OverconstrainedError: '麦克风不支持所需的录音设置，请换用其他输入设备后重试。',
        NotFoundError: '没有找到麦克风。请连接设备后重试。',
        NotReadableError: '麦克风暂时无法使用，请检查设备是否被占用。'
      };
      dismiss(reasons[error?.name] || error?.message || '麦克风暂时无法启动，请检查设备后重试。');
    }
  }
  function binaryBase64(rec) {
    const raw = new Uint8Array(rec.count * 2);
    let offset = 0;
    for (const part of rec.chunks) {
      raw.set(new Uint8Array(part.buffer), offset);
      offset += part.byteLength;
    }
    wipeSamples(rec);
    const pieces = [];
    for (let n = 0; n < raw.length; n += 24576)
      pieces.push(btoa(String.fromCharCode(...raw.subarray(n, n + 24576))));
    return pieces.join('');
  }
  async function finish(automatic = false, interruption = '', openAfter = false) {
    if (!['recording', 'enrolling'].includes(phase) || !capture) return;
    if (automatic && heldCancel()) return dismiss();
    const rec = capture;
    const enroll = profileRun;
    const now = performance.now();
    detectChannels(rec);
    if (!rec.processor.port) checkScriptDelay(rec);
    // A stop or the frame reaching the sample cap can beat the next timer.
    interruption ||= inputProblem(rec, enroll) || rec.interruption ||
      recordingTimeout(rec, now, enroll) || (stalled(rec, now) ? '麦克风信号已中断' : '');
    // Block duplicate stops and release the device now. Keep only the port
    // alive until the last queued frame arrives, unless teardown cancels us.
    setPhase('saving', enroll ? '正在本机建立声纹…' : '');
    stopTracks(rec);
    if (rec.processor.port && rec.ctx.state === 'running' && rec.count < rec.limit && !(enroll && interruption)) {
      const complete = await drain(rec);
      if (capture !== rec || gone) return;
      if (!complete) interruption ||= '录音尾段可能不完整';
    }
    interruption ||= rec.interruption || '';
    if (rec.ctx.state !== 'running') interruption ||= '麦克风信号已中断';
    if (rec.clockShift) interruption ||= '系统时间发生跳变，录音可能不完整';
    capture = null;
    release(rec);
    ++sequence;
    profileRun = false;
    let failure;
    if (interruption && (enroll || rec.count < SR * 0.15))
      failure = interruption + '，未保存。';
    else if (enroll && rec.count < SR * 10)
      failure = '未录满 10 秒，没有保存声纹。';
    else if (rec.count < SR * 0.15) failure = '录音太短，未生成文件。';
    if (failure) {
      wipeSamples(rec);
      setPhase('idle');
      const advice = interruption ? '请检查输入设备后重试。' : enroll ? '请重新录入。' : '请再说一次。';
      notice(failure + advice, [], failure);
      return;
    }
    pending = {
      clip: randomId(),
      pcm: binaryBase64(rec),
      rawMs: rec.count / 16,
      enroll,
      profile: rec.profile,
      full: rec.full,
      multichannel: !!rec.multichannel,
      automatic,
      interruption,
      stamp: rec.stamp
    };
    await save(openAfter);
  }
  function randomId() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), (v) =>
      v.toString(16).padStart(2, '0')
    ).join('');
  }
  // A previous take can be retried only with a confirmed, specific voiceprint.
  // Do not relabel it as an ordinary recording when a profile is removed.
  async function reviewProfile() {
    const p = pending;
    if (busy || gone || !p?.review || phase !== 'idle') return;
    busy = true;
    setPhase('saving', '正在检查本机声纹…');
    notice();
    try {
      const fresh = await currentProfile();
      if (gone || pending !== p) return;
      voice = fresh;
      renderSpeaker();
      p.proposed = voice.enrolled ? voice.revision : p.full ? false : null;
      p.problem = p.full
        ? '声纹设置已变化。本段是完整录音，包含环境声。请确认是否仍要保存。'
        : p.proposed
          ? '录音期间声纹有变。请确认是否用当前声纹重新筛选本段。'
          : '声纹已清除。请在另一对话中重新录入，再回来点「检查声纹」。';
    } catch (err) {
      p.problem = err.repairRevision
        ? '请在另一窗口的「我的声音」恢复声纹组件，再回来点「检查声纹」。'
        : '无法检查声纹，请稍后重试。' + err.message;
    } finally {
      busy = false;
      if (!gone && pending === p) setPhase('idle', '尚未确认保存。关闭面板将无法重试。');
    }
  }
  function retryProfile() {
    const p = pending;
    if (busy || gone || p?.proposed == null || phase !== 'idle') return;
    confirmAction(
      p.full ? '仍保存完整录音？' : '用新声纹筛选本段？',
      p.full
        ? '本段不做声纹筛选，将保留所有声音，包括旁人的话。'
        : '只保存与当前声纹匹配的语音。若本机声纹再次变化，会重新询问。',
      p.full ? '保存完整录音' : '筛选并保存',
      () => {
        if (pending !== p || busy || gone || phase !== 'idle') return;
        if (p.full && p.proposed === false) fullConfirmed = true;
        p.profileChanged = p.profile !== p.proposed;
        p.profile = p.proposed;
        p.review = false;
        p.proposed = null;
        p.problem = '';
        return save();
      }
    );
  }
  function saveCopy() {
    const p = pending;
    if (busy || gone || !p?.copyConflict || phase !== 'idle') return;
    confirmAction(
      '保留旧片段，另存新片段？',
      '本机已有用原设置保存的录音。另存将保留原文件，按刚确认的声纹设置创建一份新录音。',
      '另存',
      () => {
        if (pending !== p || busy || gone || phase !== 'idle') return;
        p.clip = randomId();
        p.copyConflict = p.profileChanged = false;
        p.problem = '';
        return save();
      }
    );
  }
  async function save(openAfter = false) {
    if (!pending || busy || gone) return;
    const p = pending;
    busy = true;
    setPhase('saving', p.enroll ? '正在本机建立声纹…' : '');
    notice();
    let item;
    try {
      if (p.enroll) {
        const state = await tool('voice_register', { pcm: p.pcm }, 30000);
        if (pending !== p || gone) return;
        if (!checkedProfile(state).enrolled) throw new Error('未确认录入声纹，请重新检查。');
        voice = state;
        requireProfile = true;
        pending = null;
        renderSpeaker();
        setPhase('idle', fullRecording
          ? '已录入声纹。关闭完整录音后生效。'
          : '已启用声纹筛选。请试听首段，确认没有漏字。');
        if (checkClear || unknownContext)
          notice('', [], fullRecording ? '已录入声纹。关闭完整录音后生效。' : '已启用声纹筛选。');
        return;
      }
      item = await tool('voice_save', {
        clip: p.clip, pcm: p.pcm, profile: p.profile, ...(p.full ? { full: true } : {})
      }, 200000);
      if (pending !== p || gone) return;
      if (!validClip(item) || !sameMode(item, p.full) || item.clip !== p.clip ||
          (p.full && Math.abs(item.ms - p.rawMs) > 0.5) ||
          (item.filtered !== undefined && item.filtered !== (!p.full && !!p.profile)))
        throw new Error('录音模式或时长不符，未加入草稿。请检查本机录音。');
      pending = null;
      replace(item);
      render();
    } catch (err) {
      if (pending !== p || gone) return;
      if (p.enroll) {
        requireProfile = true;
        try {
          voice = await currentProfile();
        } catch {
          voice = { broken: true };
        }
        if (pending !== p || gone) return;
        renderSpeaker();
      }
      const invalid = p.enroll || (!p.full && err.rejectedTake);
      if (invalid) pending = null;
      else {
        p.problem = err.message;
        p.copyConflict = p.profileChanged && /录音模式或来源不一致，未覆盖原文件/.test(err.message);
      }
      if (!invalid && /声纹设置刚刚|还没有录入参考声纹|请先安装本机声纹/.test(err.message)) {
        requireProfile = true;
        p.review = true;
        p.proposed = null;
        setPhase('idle');
        // Run after the save lock is released, keeping the original PCM in memory.
        queueMicrotask(reviewProfile);
        return;
      }
      setPhase('idle', pending ? '尚未确认保存。关闭面板将无法重试，请先处理本段录音。' : '');
      notice(err.message, [], p.enroll ? '未确认录入声纹。' : invalid ? err.message : '本段录音尚未确认保存。');
      return;
    } finally {
      busy = false;
    }
    if (gone) return;
    if (queue.some((c) => c.clip === item.clip)) {
      setPhase('idle');
      return;
    }
    if (revision !== p.stamp) {
      setPhase('idle', p.interruption ? p.interruption + '，请先试听并补录缺失内容。' : '');
      const outcome = p.interruption
        ? p.interruption + '，收到的部分已存到本机。请先试听并补录缺失内容。'
        : '录音已存到本机，未加入草稿。';
      notice('处理时草稿发生变化。录音已存到本机。', [['加入当前草稿', () => attach(item, true)]], outcome);
      return;
    }
    await attach(item);
    if (fresh && openAfter === true && !p.interruption && !silent(item) &&
        queue.some((c) => c.clip === item.clip))
      return openFresh();
    if (p.interruption)
      $('hint').textContent = p.interruption + '，已保存收到的部分。请先试听，补录缺失内容。';
    else if (silent(item)) $('hint').textContent = noSignal;
    else if (p.automatic && (fresh || attached))
      $('hint').textContent = '已自动停止。请试听后再发送。';
    if (p.multichannel) {
      const warning = '多声道混为单声道，声音可能变轻或抵消。';
      if (p.interruption || silent(item) || (p.automatic && (fresh || attached)))
        $('hint').textContent += warning;
      else $('hint').textContent = warning + '发送前请试听。';
    }
  }
  function toggleRecording(event) {
    if (!event.isTrusted || gone || $('record').disabled || !$('confirm').hidden) return;
    if (phase === 'asking') dismiss();
    else if (phase === 'idle') start().catch(report);
    else finish().catch(report);
  }
  $('record').onclick = toggleRecording;
  $('deck').onclick = (e) => {
    if (!e.target.closest('button')) toggleRecording(e);
  };
  function stopPlayback() {
    if (player) {
      const old = player;
      player = null;
      old.onended = old.ontimeupdate = old.onerror = null;
      old.pause();
      old.removeAttribute('src');
      old.load();
    }
    for (const bar of document.querySelectorAll('.wave.active')) {
      bar.classList.remove('active');
      bar.style.setProperty('--position', '0%');
      bar.parentElement.querySelector('.meta').textContent = bar.dataset.meta;
    }
    for (const b of document.querySelectorAll('.running')) {
      b.classList.remove('running');
      b.innerHTML = symbol('play');
      b.setAttribute('aria-label', b.title);
    }
  }
  async function play(c, b, at = null) {
    if (phase !== 'idle') return;
    const bar = b.closest('.row').querySelector('.wave');
    if (at != null && player && b.classList.contains('running') && player.readyState > 0) {
      player.currentTime = (at * c.ms) / 1000;
      return;
    }
    const was = b.classList.contains('running');
    stopPlayback();
    if (was) return;
    const sound = new Audio();
    player = sound;
    b.classList.add('running');
    b.innerHTML = symbol('stop');
    b.setAttribute('aria-label', '停止试听');
    try {
      const info = await tool('voice_preview', { clip: c.clip });
      if (player !== sound) return;
      sound.onended = () => {
        if (player === sound) stopPlayback();
      };
      if (bar) {
        bar.classList.add('active');
        const meta = bar.parentElement.querySelector('.meta');
        sound.ontimeupdate = () => {
          bar.style.setProperty(
            '--position',
            Math.min(100, (100000 * sound.currentTime) / c.ms) + '%'
          );
          meta.textContent = duration(sound.currentTime * 1000) + ' / ' + lengthLabel(c.ms);
        };
      }
      sound.onerror = () => {
        if (player === sound) {
          stopPlayback();
          notice('暂时无法播放，请在本机录音里查看。');
        }
      };
      sound.src = 'data:audio/webm;base64,' + info.data;
      if (at != null) sound.currentTime = (at * c.ms) / 1000;
      await sound.play();
    } catch (e) {
      if (player === sound) {
        stopPlayback();
        report(e);
      }
    }
  }
  function replace(c) {
    catalogRevision++;
    const i = all.findIndex((o) => o.clip === c.clip);
    if (i < 0) all.push(c);
    else all[i] = c;
  }
  async function changeFile(action) {
    if (busy || phase !== 'idle' || stagePending()) return;
    busy = true;
    catalogRevision++;
    stopPlayback();
    setPhase('syncing', '正在更新本机录音…');
    try {
      await action();
    } catch (err) {
      try {
        await library();
      } catch {
        $('local').replaceChildren();
        throw new Error('无法核对本机录音。请重新打开列表检查。' + err.message);
      }
      throw err;
    } finally {
      busy = false;
      setPhase('idle');
    }
  }
  function row(c, i, local = false) {
    const row = document.createElement('div');
    row.className = 'row';
    const name = '录音 ' + fmt(i + 1);
    row.dataset.clip = c.clip;
    row.setAttribute('role', 'group');
    row.setAttribute('aria-label', (local ? '本机' : '') + name);
    const b = button('试听' + name, () => play(c, b), 'play', 'play');
    const info = document.createElement('div');
    info.className = 'info';
    info.title = c.path;
    const title = document.createElement('div');
    title.className = 'title';
    title.textContent = local
      ? new Date(c.when).toLocaleString('zh-CN', {
          month: 'numeric',
          day: 'numeric',
          hour: '2-digit',
          minute: '2-digit',
          second: '2-digit',
          hour12: false
        })
      : name;
    const meta = document.createElement('div');
    meta.className = 'meta';
    const saved = c.rawMs - c.ms;
    meta.textContent =
      lengthLabel(c.ms) +
      ' · ' +
      bytes(c.size) +
      (local
        ? c.keep
          ? ' · 保留'
          : c.read
            ? ' · 已读取'
            : c.nativePrepared
              ? ' · 直录'
              : c.prepared
                ? ' · 已备好'
                : ''
        : saved >= 1000
          ? ' · 剪短 ' + Math.round(saved / 1000) + ' 秒'
          : '');
    title.textContent += ' · ' + (c.full ? '完整录音'
      : c.filtered === true ? '已筛选声纹'
      : c.filtered === false ? '未筛选声纹'
      : '声纹筛选未知');
    info.append(title, meta);
    row.append(b, info);
    if (!local && c.wave?.length) {
      const waveform = button('点击声波定位并试听' + name, () => {}, null, 'wave');
      waveform.dataset.meta = meta.textContent;
      const bars = c.wave
        .map((v, i) => {
          const h = 2 + Math.min(100, Math.max(0, Number(v))) * 0.19;
          return (
            '<rect rx="1" x="' +
            i * 3.5 +
            '" y="' +
            (12 - h / 2) +
            '" width="2.05" height="' +
            h +
            '"/>'
          );
        })
        .join('');
      waveform.innerHTML =
        '<svg viewBox="0 0 196 24" preserveAspectRatio="none" aria-hidden="true">' +
        bars +
        '</svg><svg class="progress" viewBox="0 0 196 24" preserveAspectRatio="none" aria-hidden="true">' +
        bars +
        '</svg>';
      waveform.onclick = (e) => {
        const box = waveform.getBoundingClientRect();
        play(
          c,
          b,
          e.detail === 0 ? null : Math.min(0.995, Math.max(0, (e.clientX - box.left) / box.width))
        ).catch(report);
      };
      info.append(waveform);
    }
    if (silent(c)) {
      const note = document.createElement('div');
      note.className = 'caution';
      note.textContent = noSignal;
      info.append(note);
    } else if (c.filter?.short_ms > 0 || c.filter?.removed_ms > 0 || c.filter?.uncertain_ms > 0) {
      const note = document.createElement('div');
      note.className = 'caution';
      const notes = [];
      if (c.filter.short_ms > 0) {
        const seconds = (c.filter.short_ms / 1000).toFixed(2);
        notes.push('声纹略过短句约 ' + seconds + ' 秒。改口可整句补录');
      } else if (c.filter.removed_ms > 0) notes.push('已滤去部分人声');
      if (c.filter.uncertain_ms > 0) notes.push('部分声纹匹配不确定');
      note.textContent = notes.join('。') + '。发送前请试听。';
      info.append(note);
    }
    if (local) {
      const chosen = queue.some((o) => o.clip === c.clip);
      if (!chosen) {
        const add = button(
          fresh ? '加入本次录音' : '加入当前草稿',
          () => {
            if (fresh && (c.prepared || c.reserved)) {
              confirmAction(
                '再次使用这段录音？',
                '它可能已用于其他草稿或已发出。将为本次新对话创建独立副本，原文件不变。' +
                  (c.full ? '这是完整录音，包含停顿和环境声。' : ''),
                '创建副本并加入',
                () => attach(c, true, true)
              );
            } else return attach(c, true);
          },
          'plus'
        );
        add.dataset.add = '';
        row.append(add);
      }
      const keep = button(
        '保留原音',
        async () => {
          const focused = document.activeElement === keep;
          try {
            await changeFile(async () => {
              const next = await tool('voice_keep', { clip: c.clip, keep: !c.keep });
              if (!sameClip(c, next) || next.keep !== !c.keep)
                throw new Error('未能确认保留状态。');
              replace(next);
              render();
            });
          } finally {
            if (focused && !$('files').hidden && document.activeElement === document.body &&
                document.hasFocus())
              $('local').querySelector('[data-clip="' + c.clip + '"] [aria-pressed]')
                ?.focus({ preventScroll: true });
          }
        },
        'pin',
        'icon' + (c.keep ? ' kept' : '')
      );
      if (c.keep) keep.title = '已保留原音，点按后允许自动清理';
      keep.setAttribute('aria-pressed', String(c.keep));
      row.append(keep);
      if (!chosen) {
        const removeLocal = button(
            '删除本机' + name + '，' + title.textContent,
            () => {
              confirmAction(
                '删除本机原音？',
                title.textContent +
                  '，' +
                  lengthLabel(c.ms) +
                  '。如果这段录音还没处理，删除后 Codex 将无法听取。',
                '删除',
                async () => {
                  if (queue.some((o) => o.clip === c.clip) || pending?.clip === c.clip)
                    throw new Error('请先从草稿中移出这段录音。');
                  await changeFile(async () => {
                    const result = await tool('voice_delete', { clip: c.clip, confirm: c.clip });
                    if (result.removed !== true) throw new Error('未能确认删除本机原音。');
                    all = all.filter((o) => o.clip !== c.clip);
                    recheckContext();
                    render();
                    // A lost reply doesn't prove the composer rejected this file.
                    // Re-read its actual attachments before showing the draft as ready.
                    if (failedAttachment?.id === c.clip) {
                      failedAttachment = attached ? {
                        message: '已删除本机录音。此前未能确认是否加入草稿，请核对输入框中的附件。',
                        actions: [['重新核对草稿', () => location.reload()]]
                      } : null;
                    }
                    notice(unresolved ? missingClip : '');
                  });
                },
                true
              );
            },
            'bin'
        );
        removeLocal.dataset.deleteClip = c.clip;
        row.append(removeLocal);
      }
    } else row.append(button('从草稿移出' + name, () => remove(c), 'minus'));
    return row;
  }
  // Round each attachment individually, just as the main composer does.
  // A shorter recording need not save a whole token at this granularity.
  function audioEstimate(clips) {
    let used = 0, original = 0;
    for (const c of clips) {
      used += Math.ceil(c.ms / 100);
      original += Math.ceil(c.rawMs / 100);
    }
    return { used, saved: Math.max(0, original - used) };
  }
  function render() {
    stopPlayback();
    $('clips').replaceChildren(...queue.map((c, i) => row(c, i)));
    $('total').textContent =
      queue.length + ' 段 · ' + lengthLabel(queue.reduce((sum, c) => sum + c.ms, 0));
    const { used, saved } = audioEstimate(queue);
    $('savings').textContent =
      bytes(queue.reduce((s, c) => s + c.size, 0)) +
      ' · 音频约 ' +
      used +
      ' token' +
      (saved >= 10 ? ' · 省约 ' + saved + ' token' : '');
    show('queue', queue.length > 0);
    show('reinsert', queue.length > 0 && !stageOnly);
    stageState();
    $('fileCount').textContent = catalogVerified && all.length || '';
    $('storage').textContent = !catalogVerified ? '无法核对本机录音。请重新打开列表检查。' : all.length
      ? all.length + ' 段 · ' + bytes(all.reduce((s, c) => s + c.size, 0))
      : fresh
        ? '还没有待处理的录音。'
        : '本对话暂时没有录音。';
    const hasFirst = !fresh && !!fromStart && all.some((c) => c.fromStart);
    const mixed = hasFirst && all.some((c) => !c.fromStart);
    path = hasFirst && !mixed ? fromStart : regularPath;
    $('path').textContent = path + (mixed ? '\n' + fromStart : '');
    show('openStart', mixed && !!caps.experimental?.['openai/files']);
    if (!$('files').hidden)
      $('local').replaceChildren(...(catalogVerified ? [...all] : []).reverse().map((c, i) => row(c, i, true)));
    show('openFolder', all.length && !!caps.experimental?.['openai/files']);
    updateButtons();
  }
  function recheckContext() {
    if (stageOnly || phase === 'connecting') return;
    const wasMissing = unresolved;
    readContext();
    if (wasMissing !== unresolved) {
      revision++;
      if (unresolved) notice(missingClip);
      else if (draft === 'uncertain') promptProblem();
      else notice();
      if (phase === 'idle') setPhase('idle');
    }
  }
  async function library() {
    const stamp = ++catalogRevision;
    let info;
    try {
      info = await tool('voice_library');
      if (!Array.isArray(info.clips) || !info.clips.every(validClip) ||
          new Set(info.clips.map(c => c.clip)).size !== info.clips.length)
        throw new Error('无法核对本机录音。请重试。');
    } catch (e) {
      if (stamp === catalogRevision && !gone) {
        catalogVerified = false;
        recheckContext();
        render();
        throw e;
      }
      return;
    }
    if (stamp !== catalogRevision || gone) return;
    catalogVerified = true;
    all = info.clips;
    fromStart = info.startFolder || '';
    regularPath = info.folder;
    recheckContext();
    render();
  }
  function collapseFiles() {
    if (player && $('local').querySelector('.play.running')) stopPlayback();
    if ($('files').contains(document.activeElement)) $('showFiles').focus();
    $('showFiles').setAttribute('aria-expanded', 'false');
    show('files', false);
  }
  $('showFiles').onclick = async (e) => {
    if (!$('files').hidden) return collapseFiles();
    $('showFiles').setAttribute('aria-expanded', 'true');
    $('local').replaceChildren();
    show('files', true);
    if (!e?.detail && document.activeElement === $('showFiles')) $('closeFiles').focus();
    if (phase === 'idle') {
      try {
        await library();
      } catch (e) {
        report(e);
      }
    }
    if (!$('files').hidden) $('files').scrollIntoView({ block: 'nearest' });
  };
  $('closeFiles').onclick = collapseFiles;
  $('openFolder').onclick = () => openLocation(path);
  $('openStart').onclick = () => openLocation(fromStart);
  async function openLocation(path) {
    try {
      const resp = await request('openai/files/open', { path });
      if (resp.isError) throw new Error();
    } catch {
      notice('请复制下方路径，在文件管理器里打开。');
    }
  }
  $('fullRecording').onclick = (event) => {
    if (!event.isTrusted || phase !== 'idle' || pending || busy || gone || stagePending()) return;
    fullRecording = !fullRecording;
    // A full-mode choice made after removal is explicit. It never consents
    // to later ordinary recordings without the missing voiceprint.
    fullConfirmed = fullRecording && !voice.broken && !voice.enrolled;
    $('fullRecording').setAttribute('aria-checked', String(fullRecording));
    renderSpeaker();
    setPhase('idle');
  };
  function renderSpeaker() {
    // A fresh profile can be observed even on an early return (e.g. a
    // concurrent enrollment). Its later removal still requires consent.
    if (voice.enrolled) requireProfile = true;
    if (voice.enrolled || voice.broken) fullConfirmed = false;
    $('mode').textContent = fullRecording ? '完整录音' : voice.broken
      ? '声纹不可用'
      : voice.enrolled
        ? '已筛选声纹'
        : '人声优先';
    const controls = $('speakerButtons');
    const btn = (label, fn) => button(label, fn, null, 'minor');
    // Use the version the user saw when this control was rendered.
    const expected = voice.enrolled ? voice.revision : 'none';
    controls.replaceChildren();
    if (voice.broken) {
      $('speakerHelp').textContent = voice.repairRevision
        ? '声纹仍在，缺少组件。恢复组件后可继续使用现有声纹。'
        : '无法确认本机声纹。请重试，若仍失败，请按使用说明检查或恢复组件。';
      if (voice.repairRevision) {
        const revision = voice.repairRevision;
        controls.append(
          btn('恢复声纹组件', () =>
            confirmAction(
              '恢复本机声纹组件？',
              '从 GitHub 和 PyPI 下载约 40 MB，安装后约占 64 MB。保留现有声纹，不会开启麦克风。',
              '下载组件',
              () => configure('install', revision)
            )
          )
        );
      }
      controls.append(btn('重新检查声纹', () => configure('check')));
    } else if (voice.enrolled) {
      $('speakerHelp').textContent = fullRecording
        ? '已录入声纹。完整录音期间暂停筛选，关闭完整录音后恢复。'
        : '已开启。只保留与你的声纹匹配的语音段。极短的词可能被漏掉，多人同时说话仍可能混入。请先试听。';
      controls.append(
        btn('清除声纹', () =>
          confirmAction(
            '清除本机声纹？',
            fullRecording
              ? '清除后完整录音仍开启，关闭后恢复普通人声检测。原有录音不会变动。'
              : '清除后恢复普通人声检测。原有录音不会变动。',
            '清除',
            () => configure('forget', expected),
            true
          )
        )
      );
    } else if (voice.installed) {
      $('speakerHelp').textContent =
        '请在安静处独自说 10 至 15 秒。声纹在本机各对话共用。特征文件仅当前账户可读写，未加密。参考录音不加入草稿。';
      controls.append(
        btn('录入我的声纹', () =>
          confirmAction(
            '开始录入声纹？',
            '确认后开始录音。自然说一小段话，再点停止。生成的声纹仅用于这台电脑上的本人筛选，可随时清除。',
            '开始录入',
            () => {
              $('deck').scrollIntoView({ block: 'nearest' });
              start(true);
            }
          )
        )
      );
    } else {
      $('speakerHelp').textContent =
        '可在本机录入自己的声纹。关闭完整录音后，声纹筛选能减少旁人声音，也可能漏掉短句。';
      controls.append(
        btn('设置声纹筛选', () =>
          confirmAction(
            '安装本机声纹组件？',
            '将从 GitHub 和 PyPI 下载约 40 MB 的模型和运行库，安装后约 64 MB。不会上传录音。安装后需单独录入声纹。',
            '下载组件',
            () => configure('install')
          )
        )
      );
    }
    if (voice.installed)
      controls.append(
        btn('卸载组件', () =>
          confirmAction(
            '移除声纹组件？',
            '将清除本机声纹及对应模型，现有录音不变。',
            '卸载',
            () => configure('uninstall', expected),
            true
          )
        )
      );
  }
  async function configure(action, expected) {
    if (phase !== 'idle' || busy || pending || gone || stagePending()) return;
    setPhase('setup', action === 'install' ? '' : '正在更新本机声纹设置…');
    let failure;
    try {
      if (action === 'check') voice = await currentProfile();
      else if (action === 'install') {
        voice = checkedProfile(await tool('voice_download', {}, 190000));
        if (!voice.installed || (expected && voice.revision !== expected))
          throw new Error('组件或声纹设置已变化，请重新检查。');
      } else {
        voice = checkedProfile(await tool('voice_forget', { action, revision: expected }, 20000));
        if (voice.enrolled || (action === 'uninstall' && voice.installed))
          throw new Error('声纹设置未按预期更新，请重新确认。');
        requireProfile = false;
      }
      if (voice.enrolled) requireProfile = true;
      renderSpeaker();
      notice();
    } catch (err) {
      if (gone) return;
      requireProfile = true;
      try {
        voice = action === 'check' ? { broken: true, repairRevision: err.repairRevision } : await currentProfile();
      } catch (readError) {
        voice = { broken: true, repairRevision: readError.repairRevision };
      }
      renderSpeaker();
      failure = action === 'install'
        ? err.message + ' 如果下载超时，可稍后重新打开面板检查结果。'
        : err.message;
    } finally {
      setPhase('idle');
      if (failure && !gone) {
        notice(failure);
        $('notice').scrollIntoView({ block: 'nearest' });
      }
    }
  }
  async function init() {
    $('prompt').textContent = PROMPT;
    if (parent === window) throw new Error('请从 Codex 左侧栏的「更多」打开声笺。');
    const result = await request('ui/initialize', {
      protocolVersion: '2026-01-26',
      appInfo: { name: 'voicenotes', version: '1.7.1' },
      appCapabilities: { availableDisplayModes: ['inline', 'fullscreen'] }
    });
    caps = result.hostCapabilities || {};
    const context = result.hostContext || {};
    if (context.theme) document.documentElement.dataset.theme = context.theme;
    avoidComposer(context['openai/occludingRects']);
    post({ method: 'ui/notifications/initialized', params: {} });
    if (!supported(caps.serverTools))
      throw new Error(
        fresh
          ? '未连接到本机插件。请切换到本机 Codex，从左侧栏重新打开声笺，无需先发消息。'
          : '未连接到本机插件。请从本机 Codex 的对话侧面板重新打开声笺。'
      );
    await library();
    try {
      voice = await currentProfile();
      requireProfile = voice.enrolled;
    } catch (err) {
      requireProfile = true;
      voice = { broken: true, repairRevision: err.repairRevision };
      notice(err.repairRevision ? err.message : '无法检查声纹配置。请检查本地组件。');
    }
    renderSpeaker();
    if (!safeDraft()) {
      throw new Error('此版本缺少安全草稿接口。请更新 Codex 桌面端。插件不会自动发送。');
    }
    if (fresh) {
      render();
      setPhase('idle');
      return;
    }
    links = supported(caps.updateModelContext?.resourceLink);
    stageOnly = !supported(caps.experimental?.[MC]) || !(links || supported(caps.updateModelContext?.text));
    const notifications = duringConnect;
    duringConnect = null;
    if (stageOnly) {
      // A reload can leave a previous batch in the input. Keep counts only
      // in this history entry and ask which batch the user can still see.
      try {
        const saved = history.state?.voicePanel;
        if (Number.isSafeInteger(saved?.lastBatch) && saved.lastBatch > 0) lastBatch = saved.lastBatch;
        if (Number.isSafeInteger(saved?.possibleBatch) && saved.possibleBatch > 0)
          possibleBatch = saved.possibleBatch;
      } catch {}
      render();
      setPhase('idle', '此版本需在录完所有片段后点一次「放入草稿」。');
      return;
    }
    const current = context[MC];
    remember(current?.updateId, idsOf(current));
    readContext(contentOf(current));
    if (contextRefs.length || checkPrompt) draft = 'uncertain';
    if (notifications.length > 64) requireSnapshot();
    else for (const state of notifications) changed(state);
    rememberMount();
    if (unresolved) notice(missingClip);
    render();
    setPhase('idle');
  }
  init().catch((err) => {
    setPhase('blocked', '未启动麦克风。');
    notice(err.message, [['重试连接', () => location.reload()]]);
  });
})();
