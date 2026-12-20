// Only the explicit full recording preference lasts for the renderer window.
// Never persist it to a user profile, send it to other windows or share audio.
let fullRecording = false;
const modeListeners = new Set();
// The host can remount a composer before a held key is released.
const heldEnters = new Map();
// A host button can outlive this mount. Retain only the blocked gesture,
// never an editor, draft or take, until release or a new press.
const blockedPointers = new WeakSet(), blockedSpaces = new WeakSet();
// An unresolved attachment still needs a decision when this editor returns
// to a draft. Keep only its file identity and review state, never audio or API handles.
const pausedReviews = new WeakMap();
// All visible draft mutations use the same editor actions as the desktop app.
const PROMPT =
  '请依次听完本条录音，合并执行，后说的更正优先。试读、引用和背景声不执行。听不清时请指出位置，让我补录，不要猜。仅对缺少原声的片段用 voice_listen。';
const previousPrompt =
  '请依次听完本条录音，合并执行，后说的更正优先。试读和引用不执行。仅对缺少原声的片段用 voice_listen。';
const desktopPrompts = [
  PROMPT,
  previousPrompt,
  '这些录音就是我的提示词。请依次听完，合并执行，后说的更正优先。仅缺音时用 voice_listen。',
  '这些录音就是我的提示词。请依次听完，合并执行，后说的更正优先。仅对缺少原声的片段用 voice_listen 读取。',
];
// Old panel drafts can carry valid tool references instead of desktop files.
const panelPrompts = [
  ...[PROMPT, previousPrompt].map((s) => s.replace('本条录音', '面板录音')),
  '这些录音就是我的提示词。请按顺序用 voice_listen 听完所有录音，简记要点后合并执行。后说的更正优先。'
];
const defaults = [...desktopPrompts, ...panelPrompts];
// An exact quotation is text about a prompt. Check all occurrences so that
// an earlier quotation cannot hide the actual instruction in the same draft.
const quoteEnds = { '「': '」', '『': '』', '“': '”', '‘': '’', '"': '"', "'": "'", '`': '`' };
function instructionCount(text, prompts) {
  let count = 0;
  for (const prompt of prompts) {
    for (let i = text.indexOf(prompt); i >= 0; i = text.indexOf(prompt, i + prompt.length)) {
      const end = quoteEnds[text[i - 1]];
      if (end && text[i + prompt.length] === end) continue;
      if (++count === 2) return count;
    }
  }
  return count;
}
const hasInstruction = (text, prompts) => instructionCount(text, prompts) > 0;
const skin = `/* MIC STYLE */`;
const icons = {
  mic: '<rect x="8.3" y="2.3" width="7.4" height="12.4" rx="3.7"/><path d="M4.7 11a7.3 7.3 0 0 0 14.6 0M12 18.5v3.2"/>',
  retry: '<path d="M4 4v6h6M4 10a8 8 0 1 1 .7 6"/>',
  stop: '<rect x="5" y="5" width="14" height="14" rx="3.4" stroke="none" fill="currentColor"/>',
  cancel: '<path d="M6 6l12 12M6 18 18 6"/>',
  spin: '<path d="M21 12a9 9 0 1 1-9-9"/>'
};
// Match the nearest composer itself. A nested side editor must never borrow
// its parent's main-thread controls, even briefly during navigation.
function composerRoot(opts) {
  if (!opts.localId || opts.hostId !== opts.localId || opts.cloud || opts.isWork) return null;
  const value = opts.scope?.value;
  let placement;
  if (opts.inHome && value?.kind === 'new' && value.entrypoint === 'home') {
    placement = 'home';
  } else if (
    opts.inThread &&
    value?.kind === 'local' &&
    value.placement === 'main' &&
    opts.conversationId &&
    opts.conversationId === value.conversationId &&
    value.routeConversationId === opts.conversationId
  ) {
    placement = 'thread';
  } else return null;
  const root = opts.editor?.view?.dom?.closest('[data-codex-composer-root]');
  return root?.dataset.composerPlacement === placement ? root : null;
}
function createControl(root, first, lastProfile = false) {
  const box = document.createElement('div');
  box.dataset.voiceNotes = '1.7';
  const style = document.createElement('style');
  style.textContent = skin;
  box.append(style);
  const create = (parent, type, cls) => {
    const el = document.createElement(type);
    el.className = cls;
    if (type === 'button') el.type = 'button';
    parent.append(el);
    return el;
  };
  const button = create(box, 'button', 'vn-mic');
  const banner = create(box, 'div', 'vn-banner');
  banner.hidden = true;
  const meter = create(banner, 'div', 'vn-meter');
  meter.setAttribute('aria-hidden', 'true');
  const bars = Array.from({ length: 9 }, () => create(meter, 'i'));
  const time = create(banner, 'span', 'vn-timer');
  time.setAttribute('aria-hidden', 'true');
  const text = create(banner, 'span', 'vn-status');
  text.role = 'status';
  text.setAttribute('aria-live', 'polite');
  const retry = create(banner, 'button', 'vn-alt');
  retry.textContent = '重试';
  const dismiss = create(banner, 'button', 'vn-alt vn-dismiss');
  dismiss.textContent = '×';
  dismiss.title = '关闭提示';
  dismiss.setAttribute('aria-label', '关闭提示');
  let phase = 'idle',
    active = null,
    opts = first,
    gone = false,
    timeout,
    raf;
  let pointerPress, spacePress, revision = 0;
  const picker = create(box, 'div', 'vn-banner vn-picker');
  picker.hidden = true;
  picker.tabIndex = -1;
  picker.role = 'group';
  picker.setAttribute('aria-label', '试听或找回录音');
  // A second click can land on a different action after rows or settings move.
  picker.addEventListener('click', (event) => {
    if (event.detail > 1) {
      event.preventDefault();
      event.stopPropagation();
    }
  }, true);
  let pickerKey = 0,
    previewKey = 0,
    player = null,
    objectURL = null;
  let recoveryReminder, pendingRestore, pickerDraft;
  const isVoice = (e) => /\/语音提示\/新对话\/[0-9a-f]{32}\.webm$/.test(e?.fsPath || e?.path || '');
  const belongs = (el) => el?.closest?.('[data-codex-composer-root]') === root;
  const own = (selector) => [...root.querySelectorAll(selector)].find(belongs);
  const inputs = () => own('[data-composer-input]');
  const footer = () => own('[data-composer-trailing-controls] [class*="FooterActions-"]');
  const pad = (n) => String(Math.floor(n)).padStart(2, '0');
  const duration = (s) => pad(s / 60) + ':' + pad(s % 60);
  const lengthLabel = (ms) =>
    ms < 60000 ? (ms / 1000).toFixed(1) + ' 秒' : duration(Math.round(ms / 1000));
  const voicePaths = () => opts.files().filter(isVoice).map((f) => f.fsPath || f.path);
  const totalFiles = () => new Set(voicePaths()).size;
  const attachmentOrder = () => voicePaths().join('\n');
  const findFile = (path) => opts.files().find((file) => (file?.fsPath || file?.path) === path);
  const unconfirmed = new Map();
  let shownCount = 0, noticeDraft;
  // A transformed or paint-contained thread clips even position: fixed.
  // Manual popovers render in the viewport's top layer while remaining
  // inside this composer's DOM for focus, keyboard guards and cleanup.
  const topLayer = typeof banner.showPopover === 'function';
  if (topLayer) banner.popover = picker.popover = 'manual';
  function conceal(panel) {
    if (topLayer && panel.matches(':popover-open')) panel.hidePopover();
    panel.hidden = true;
  }
  function place() {
    if (gone || (banner.hidden && picker.hidden)) return;
    // Check after anchoring so a replaced footer can reattach first.
    if (!picker.hidden && !ready()) return closePicker();
    if (!box.isConnected) return;
    const panel = picker.hidden ? banner : picker;
    // Host rerenders can detach and reinsert the footer, closing the popover.
    if (topLayer && !panel.matches(':popover-open')) {
      panel.showPopover();
      // Moving the footer can leave focus on <body>. Keep Escape local
      // without stealing focus from the editor or another input.
      if (panel === picker && (document.activeElement === document.body || document.activeElement === button))
        picker.focus({ preventScroll: true });
    }
    const b = button.getBoundingClientRect(),
      r = (inputs() || root).getBoundingClientRect();
    const width = panel.offsetWidth,
      height = panel.offsetHeight;
    const x = Math.min(innerWidth - width - 10, Math.max(10, b.right - width));
    const above = root.getBoundingClientRect().top - height - 8;
    const y = shownCount && above > 8 ? Math.min(above, r.top - height - 13) : r.top - height - 13;
    panel.style.left = Math.round(Math.max(6, x)) + 'px';
    panel.style.top =
      Math.round(y > 8 ? y : Math.max(6, Math.min(innerHeight - height - 6, b.bottom + 10))) + 'px';
  }
  function anchor() {
    if (gone) return;
    const f = footer();
    if (!f) return;
    const control = [...f.children].filter((child) => child !== box).at(-1);
    if (!control) return;
    if (box.parentNode !== f || box.nextSibling !== control) {
      f.insertBefore(box, control);
      // Reparenting suppresses a native click and can drop focus to body.
      if (spacePress?.button === button && spacePress.take && spacePress.take === active &&
          document.activeElement === document.body) {
        button.focus({ preventScroll: true });
      }
      if (active?.restoreMicFocus && (phase === 'opening' || phase === 'live') &&
          document.activeElement === document.body && document.hasFocus() && !document.hidden && ready())
        button.focus({ preventScroll: true });
      if (!picker.hidden) watchPicker();
    }
    const size = Math.round(control.querySelector('button')?.getBoundingClientRect().height || 28);
    box.style.setProperty('--vn-size', Math.max(28, Math.min(36, size)) + 'px');
    place();
  }
  function notice(message = '', delay = 0, action = null, count = 0) {
    clearTimeout(timeout);
    if (gone) return;
    shownCount = count;
    noticeDraft = message && phase === 'idle' ? snapshot() : null;
    banner.classList.toggle('vn-count', count > 0);
    text.textContent = message;
    const recording = phase === 'live';
    meter.hidden = time.hidden = !recording;
    if (message || recording) banner.hidden = false;
    else conceal(banner);
    dismiss.hidden = count > 0 || recording || phase === 'opening' || phase === 'saving';
    retry.hidden = !action;
    const delayed = phase === 'recover' && unconfirmed.has(active.item?.path);
    retry.textContent = delayed ? '核对附件' : phase === 'recover' ? '重试' : '找回录音';
    dismiss.textContent = '×';
    if (phase === 'recover')
      dismiss.textContent = active.attached ? '保留附件' :
        delayed ? '先不等这段' : active.saved ? '暂不加入' : '放弃本段';
    dismiss.title = phase === 'recover' ? dismiss.textContent : '关闭提示';
    dismiss.setAttribute('aria-label', dismiss.title);
    retry.onclick = action;
    if (delay > 0) timeout = setTimeout(() => notice(), delay);
    place();
  }
  dismiss.onclick = (e) => {
    if (!e.isTrusted || dismiss.hidden || gone) return;
    if (phase !== 'recover') {
      const focused = document.activeElement === dismiss;
      notice();
      if (focused) refocus();
      return;
    }
    if (syncAttachment(active)) return;
    if (active.attached) cancel(orderWarning() || '录音仍在草稿附件中，发送前请核对。');
    else if (unconfirmed.has(active.item?.path)) {
      unconfirmed.get(active.item.path).skipped = true;
      cancel('已允许发送现有内容。附件可能稍后出现，发送前请核对。');
    } else cancel(active.saved ? '录音仍可从本机找回。' : '已停止重试。请到「本机录音」核对是否保存。');
    refocus();
  };
  function show(next, message = '', delay = 0, action = null) {
    if (gone) return;
    ++revision;
    box.dataset.phase = phase = next;
    const key = { recover: 'retry', idle: 'mic', live: 'stop', saving: 'spin', opening: 'cancel' }[
      next
    ];
    button.innerHTML =
      '<svg aria-hidden="true" viewBox="0 0 24 24" stroke="currentColor" fill="none" stroke-width="2" stroke-linecap="round" class="' +
      (key === 'spin' ? 'vn-spin' : '') +
      '">' +
      icons[key] +
      '</svg>';
    const label = {
      recover: active?.attached ? '重试填入提示词' :
        unconfirmed.has(active?.item?.path) ? '核对附件' : '重试刚才的录音',
      live: active?.reference ? '停止录入我的声纹' : '停止录音并添加',
      saving: active?.reference ? '正在建立本机声纹' : '正在添加录音',
      opening: '取消录音准备'
    }[next];
    if (next === 'idle') renderMode();
    else {
      button.title = label;
      button.setAttribute('aria-label', label);
    }
    button.setAttribute('aria-pressed', String(next === 'live'));
    button.setAttribute('aria-disabled', String(next === 'saving'));
    notice(message, delay, action);
  }
  function renderMode() {
    if (phase !== 'idle' || gone) return;
    box.dataset.full = String(fullRecording);
    const label = fullRecording ? '完整录音到当前草稿，含旁人声音' : '录音到当前草稿';
    button.title = label + ' · 右键切换模式、试听或找回';
    button.setAttribute('aria-label', label);
    picker.querySelector('.vn-full')?.setAttribute('aria-checked', String(fullRecording));
  }
  const dictating = () =>
    !!own(
      '[data-dictation-recording-controls],[data-dictation-button="starting"],[data-dictation-button="dictating"]'
    );
  const ready = () =>
    !gone &&
    !opts.unavailable &&
    composerRoot(opts) === root &&
    opts.editor.isInputActive &&
    !opts.editor.view.isDestroyed &&
    !!opts.editor.view.editable &&
    root.isConnected &&
    root.contains(opts.editor.view.dom) &&
    !!box.getClientRects().length &&
    !root.closest('[inert],[hidden],[aria-hidden="true"]') &&
    (!button.checkVisibility ||
      button.checkVisibility({ visibilityProperty: true, opacityProperty: true })) &&
    !dictating();
  // The host may reuse its scope, DOM and editor across successive turns.
  // Snapshot the conversation ID and draft generation by value, too.
  const snapshot = () => ({
    editor: opts.editor,
    scope: opts.scope,
    appScope: opts.appScope,
    conversationId: opts.conversationId,
    route: opts.route,
    target: opts.target,
    generation: opts.generation()
  });
  const sameDraft = (t) =>
    !gone &&
    t.scope === opts.scope &&
    t.appScope === opts.appScope &&
    t.editor === opts.editor &&
    t.conversationId === opts.conversationId &&
    t.route === opts.route &&
    t.target === opts.target &&
    t.generation === opts.generation() &&
    composerRoot(opts) === root;
  const same = (t) => active === t && sameDraft(t);
  // Never rebuild the editor underneath partially composed IME text.
  let composing;
  function finishComposition() {
    clearTimeout(composing?.timer);
    composing?.resolve();
    composing = null;
  }
  function checkDraft(t) {
    if (!same(t) || opts.editor.view.isDestroyed) throw new Error('草稿已变动，未自动加入录音。');
  }
  function check(t) {
    checkDraft(t);
    if (!ready()) throw new Error('输入框暂不可用。');
  }
  function refocus() {
    if (gone || !root.isConnected || document.hidden || !document.hasFocus()) return;
    const here = document.activeElement;
    if (here?.isContentEditable || here?.matches('input, textarea, select, [role="textbox"]') ||
        opts.editor.view.dom.contains(here)) return;
    if (here === document.body || belongs(here)) opts.editor.focus('end');
  }
  function clear(t) {
    t?.cancelHold?.abort();
    t?.audio?.discard();
    if (t) {
      t.pcm = null;
      t.audio = null;
    }
    if (t === active) active = null;
  }
  function cancel(reason = '') {
    clear(active);
    show('idle', reason, reason ? 5300 : 0);
  }
  // The panel can only append text. Its files and their order are not
  // visible here. Never infer removal, merge queues or rewrite user text.
  function promptIssue() {
    // The host can still accept a send while the microphone button is hidden.
    if (gone || composerRoot(opts) !== root || opts.editor.view.isDestroyed) return '';
    const draft = opts.editor.getText().trim();
    const direct = instructionCount(draft, desktopPrompts);
    const panel = instructionCount(draft, panelPrompts);
    const files = opts.files().some(isVoice);
    if (direct && !files) return panel ? 'detached' : 'orphan';
    if (direct + panel > 1) return 'duplicate';
    return panel && files ? 'review' : '';
  }
  function blockedPrompt() {
    const issue = promptIssue();
    return !!issue && issue !== 'review';
  }
  const promptHints = {
    orphan: '录音已移出。可找回、重录，或删掉默认提示后发文字。',
    detached: '输入框录音已移出。若只发面板录音，请删掉「本条录音」等直录提示，核对面板附件。',
    duplicate: '至少有两条默认提示。请只留一条，引用请加引号。若两个入口都有录音，请写明顺序。',
    review: '输入框和面板各自编号。若两边都加了录音，请写明先后顺序。'
  };
  function reviewPrompts(force = false) {
    if (phase !== 'idle' || active || pendingRestore || !picker.hidden || (composing && !force)) return;
    const issue = promptIssue();
    if (noticeDraft?.prompt === issue) return;
    if (!issue) {
      if (noticeDraft?.prompt) notice();
      return;
    }
    if (!force && issue === 'orphan' && !noticeDraft?.prompt) return;
    notice(promptHints[issue], 0, issue === 'orphan' || issue === 'detached' ? restore : null);
    noticeDraft.prompt = issue;
  }
  function remind(submit = false) {
    if (submit && phase === 'idle' && !active && !pendingRestore && waitingForFile()) {
      closePicker();
      active = [...unconfirmed.values()].find((t) => !t.skipped);
      show('recover', '附件尚未确认。请核对附件，或选「先不等这段」后另行发送。', 0, retryTake);
      return;
    }
    if (submit && !picker.hidden && !pendingRestore && blockedPrompt()) closePicker();
    reviewPrompts(true);
  }
  function stopPlayer() {
    ++previewKey;
    if (player) {
      player.pause();
      player.removeAttribute('src');
      player = null;
    }
    if (objectURL) {
      URL.revokeObjectURL(objectURL);
      objectURL = null;
    }
  }
  // Modal transitions can hide the composer without resizing or rendering it.
  const pickerVisibility = new MutationObserver(place);
  function watchPicker() {
    pickerVisibility.disconnect();
    for (let el = button; el; el = el.parentElement)
      pickerVisibility.observe(el, { attributeFilter: ['hidden', 'inert', 'aria-hidden', 'class', 'style'] });
  }
  function afterTransition(event) {
    if (event.target.contains?.(button)) place();
  }
  function closePicker() {
    pickerVisibility.disconnect();
    document.removeEventListener('transitionend', afterTransition, true);
    document.removeEventListener('animationend', afterTransition, true);
    ++pickerKey;
    pickerDraft = null;
    pendingRestore = null;
    stopPlayer();
    conceal(picker);
    picker.replaceChildren();
    document.removeEventListener('pointerdown', outside, true);
  }
  function outside(event) {
    if (!box.contains(event.target) && !pendingRestore) closePicker();
  }
  async function restore(view, cached) {
    if (phase !== 'idle' || gone || !ready()) return;
    closePicker();
    ++revision;
    const marker = pickerKey;
    const draft = (pickerDraft = snapshot());
    const assertCurrent = () => {
      if (
        gone ||
        marker !== pickerKey ||
        phase !== 'idle' ||
        !sameDraft(draft) ||
        !ready()
      )
        throw new Error('输入框已切换，请重新选择。');
    };
    notice();
    picker.hidden = false;
    watchPicker();
    document.addEventListener('transitionend', afterTransition, true);
    document.addEventListener('animationend', afterTransition, true);
    document.addEventListener('pointerdown', outside, true);
    const header = create(picker, 'div', 'vn-head');
    const title = create(header, 'strong', '');
    title.textContent = '录音与设置';
    const back = create(header, 'button', 'vn-alt');
    back.textContent = '关闭';
    back.onclick = () => {
      closePicker();
      refocus();
    };
    function suspend(group) {
      // Inert controls drop keyboard focus to body, outside the Escape guard.
      if (group.contains(document.activeElement)) picker.focus({ preventScroll: true });
      group.inert = true;
    }
    if (view === 'speaker') {
      title.textContent = '我的声音';
      const info = create(picker, 'div', 'vn-speaker-copy');
      info.role = 'status';
      const controls = create(picker, 'div', 'vn-settings');
      function action(label, run) {
        const control = create(controls, 'button', 'vn-alt');
        control.textContent = label;
        control.onclick = async (event) => {
          if (!event.isTrusted || controls.inert || marker !== pickerKey || phase !== 'idle')
            return;
          suspend(controls);
          try {
            assertCurrent();
            await run();
          } catch (e) {
            if (marker === pickerKey) failed(e);
          } finally {
            controls.inert = false;
          }
        };
      }
      function failed(e) {
        info.textContent = (e?.message || '暂时无法检查声纹。').slice(0, 160);
        controls.replaceChildren();
        action('重新检查', () => restore('speaker'));
        place();
      }
      info.textContent = '正在检查本机设置…';
      place();
      try {
        const api = opts.connect(localVoice, assertCurrent);
        const status = await api.speakerState(false, true);
        assertCurrent();
        if (status.enrolled) lastProfile = true;
        if (!status.installed) {
          info.textContent = (status.enrolled
            ? '声纹仍在，缺少组件。恢复时保留现有声纹。'
            : '默认保留所有检测到的人声。要区分你和旁人，需安装组件。') +
            '将从 GitHub 和 PyPI 下载约 40 MB，安装后约占 64 MB。不会开启麦克风。';
          action(status.enrolled ? '恢复声纹组件' : '安装声纹组件', async () => {
            info.textContent = '正在下载并核对声纹组件…';
            const installed = await api.download();
            assertCurrent();
            if (!installed.installed) throw new Error('未能安装声纹组件。');
            if (status.enrolled && installed.revision !== status.revision)
              throw new Error('声纹设置已变化，请重新检查。');
            await restore('speaker');
          });
          if (status.enrolled) action('重新检查', () => restore('speaker'));
        } else if (status.enrolled) {
          info.textContent = fullRecording
            ? '声纹已录入。完整录音会保留所有声音，关闭完整录音后恢复声纹筛选。'
            : '已开启本人声纹筛选。短句可能漏收，多人同时说话仍可能混入。';
          action('清除声纹', () => {
            info.textContent =
              '清除这台电脑的声纹特征？已有录音不会受影响，之后会保留所有检测到的人声。';
            controls.replaceChildren();
            action('取消', () => restore('speaker'));
            action('确认清除', async () => {
              info.textContent = '正在清除…';
              const updated = await api.forget(status.revision);
              assertCurrent();
              if (updated.enrolled !== false) throw new Error('声纹未清除。');
              lastProfile = false;
              closePicker();
              notice('声纹已清除，之后保留检测到的人声。', 5200);
              refocus();
            });
          });
        } else {
          info.textContent =
            '点下方按钮后，独自说 10 至 15 秒。15 秒后自动完成，按 Esc 取消。参考声音不会加入草稿。仅在本机保存 820 字节的声纹特征，未加密，本机各对话共用，随时可清除。';
          action('录入我的声纹', () => start(true));
        }
        place();
      } catch (e) {
        if (marker === pickerKey) failed(e);
      }
      return;
    }
    const mode = create(picker, 'button', 'vn-full');
    mode.role = 'switch';
    mode.setAttribute('aria-label', '完整录音');
    mode.setAttribute('aria-checked', String(fullRecording));
    const explanation = '保留停顿和旁人声音，暂停声纹筛选。仅本窗口，可能多占上下文。';
    mode.setAttribute('aria-description', explanation);
    const copy = create(mode, 'span', '');
    create(copy, 'strong', '').textContent = '完整录音';
    create(copy, 'small', '').textContent = explanation;
    create(mode, 'span', 'vn-track').setAttribute('aria-hidden', 'true');
    mode.onclick = (e) => {
      if (!e.isTrusted || pendingRestore || marker !== pickerKey || !sameDraft(draft) ||
          !ready() || phase !== 'idle') return;
      fullRecording = !fullRecording;
      for (const update of modeListeners) update();
    };
    const actions = create(picker, 'div', 'vn-settings');
    const speaker = create(actions, 'button', 'vn-alt');
    speaker.textContent = '我的声音';
    speaker.onclick = (e) => {
      if (!e.isTrusted || pendingRestore || phase !== 'idle' || marker !== pickerKey) return;
      void restore('speaker');
    };
    if (typeof opts.reviewCleanup === 'function') {
      const review = create(actions, 'button', 'vn-alt');
      review.textContent = '自动清理设置';
      review.onclick = async (e) => {
        if (!e.isTrusted || pendingRestore || phase !== 'idle' || marker !== pickerKey) return;
        try {
          assertCurrent();
          const navigate = opts.reviewCleanup;
          closePicker();
          await navigate();
        } catch {
          if (!gone) {
            closePicker();
            notice('请在「设置 → Hooks」里查看声笺。', 5300);
          }
        }
      };
    }
    const info = create(picker, 'div', 'vn-note');
    info.textContent = '正在查看语音版的本机录音…';
    const list = create(picker, 'div', 'vn-list');
    place();
    try {
      const api = opts.connect(localVoice, assertCurrent);
      const all = cached ?? await api.recent();
      assertCurrent();
      draft.paths = attachmentOrder();
      const byPath = new Map(all.map((item) => [item.path, item]));
      const attached = opts
        .files()
        .filter(isVoice)
        .map((file) => ({
          tag: file.label?.match(/^录音 \d+/)?.[0],
          item: byPath.get(file.fsPath || file.path)
        }));
      const used = new Set(draft.paths.split('\n'));
      const missing = attached.filter((row) => !row.item).length;
      const available = all.filter((item) => !used.has(item.path));
      const rows = [...attached, ...available.map((item) => ({ item }))];
      const sizeLabel = (size) =>
        size >= 1000000
          ? (size / 1000000).toFixed(2) + ' MB'
          : Math.max(1, Math.round(size / 1000)) + ' KB';
      if (attached.length) {
        title.textContent = '当前草稿 · ' + attached.length + ' 段';
        if (missing) {
          info.textContent = missing + ' 段缺少本机记录，无法确认总时长和录音模式。请核对附件。';
        } else {
          const size = attached.reduce((sum, { item }) => sum + item.size, 0);
          const ms = attached.reduce((sum, { item }) => sum + item.ms, 0);
          const tokens = attached.reduce((sum, { item }) => sum + Math.ceil(item.ms / 100), 0);
          info.textContent = lengthLabel(ms) + ' · ' + sizeLabel(size) + ' · 音频约 ' + tokens + ' token';
          info.title = '按本条音频时长粗估，不含文字和历史。实际用量由模型决定。';
        }
        const warning = orderWarning();
        if (waitingForFile()) info.textContent += ' 还有录音尚未确认，请先核对附件。';
        else if (warning) info.textContent += ' ' + warning;
        else if (cached && !missing) info.textContent += '。已加入并保留。可继续选择或关闭后回车。';
      } else {
        info.textContent = available.length ? '' : '没有其他可找回的录音。';
      }
      const fmt = new Intl.DateTimeFormat('zh-CN', {
        month: 'numeric',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hour12: false
      });
      let current;
      function playback(control, playing) {
        control.textContent = playing ? '停止' : '试听';
        control.setAttribute('aria-label', (playing ? '停止试听 ' : '试听 ') + control.dataset.label);
      }
      for (const [position, { item, tag }] of rows.entries()) {
        const inDraft = position < attached.length;
        if (position === attached.length) {
          create(list, 'div', 'vn-library-title').textContent = '找回本机录音';
          create(list, 'div', 'vn-note').textContent =
            '可能含已发送的录音。找回后会保留原音，避免影响其他草稿。';
        }
        const row = create(list, 'div', 'vn-choice');
        const what = create(row, 'div', 'vn-info');
        const label = inDraft
          ? tag || '录音 ' + pad(position + 1)
          : Number.isFinite(item.when) && Number.isFinite(new Date(item.when).getTime())
            ? fmt.format(item.when) : '时间未知';
        create(what, 'div', '').textContent = label;
        if (!item) {
          create(what, 'small', '').textContent = '缺少本机记录，无法试听。请核对是否含旁人声音。';
          continue;
        }
        create(what, 'small', '').textContent = lengthLabel(item.ms) + ' · ' + sizeLabel(item.size);
        const caution = item.full
          ? ['完整录音 · 未筛选声纹', noSignal(item)].filter(Boolean).join('。')
          : filterNote(item.filter);
        if (caution) {
          create(what, 'small', '').textContent = caution.replaceAll('。', '。\n').trimEnd();
        }
        const play = create(row, 'button', 'vn-alt');
        // Library times have second precision. Distinguish equal timestamps
        // for keyboard and screen-reader users without exposing file names.
        const actionLabel = inDraft ? label :
          label + ' · 第 ' + (position - attached.length + 1) + ' 段' + (item.full ? ' · 完整录音' : '');
        play.dataset.label = actionLabel;
        playback(play, false);
        play.onclick = async (e) => {
          if (!e.isTrusted || list.inert || marker !== pickerKey) return;
          const toggle = current === play;
          stopPlayer();
          if (current) playback(current, false);
          current = null;
          if (toggle) return;
          const stamp = previewKey;
          current = play;
          playback(play, true);
          try {
            const blob = await api.preview(item);
            assertCurrent();
            if (previewKey !== stamp) return;
            objectURL = URL.createObjectURL(blob);
            player = new Audio(objectURL);
            const finish = () => {
              if (previewKey === stamp) {
                current = null;
                playback(play, false);
                stopPlayer();
              }
            };
            player.onended = finish;
            player.onerror = () => {
              if (stamp === previewKey) info.textContent = '无法试听，请检查本机文件。';
              finish();
            };
            await player.play();
          } catch {
            if (stamp === previewKey) {
              stopPlayer();
              current = null;
              playback(play, false);
              info.textContent = '无法试听，请检查本机文件。';
            }
          }
        };
        if (inDraft) continue;
        const add = create(row, 'button', 'vn-alt vn-add');
        add.setAttribute('aria-label', '加入 ' + actionLabel);
        add.textContent = '加入';
        add.onclick = async (e) => {
          if (!e.isTrusted || list.inert || marker !== pickerKey) return;
          suspend(list);
          pendingRestore = marker;
          stopPlayer();
          if (current) playback(current, false);
          current = null;
          try {
            assertCurrent();
            const selected = await api.prepare(item, true);
            if (composing) {
              assertCurrent();
              await composing.promise;
            }
            assertCurrent();
            const ticket = (active = { ...draft, saved: selected, full: !!selected.full });
            try {
              append(ticket, selected);
            } catch (error) {
              if (syncAttachment(ticket)) return;
              throw error;
            } finally {
              if (!ticket.attached) clear(ticket);
            }
            if (marker !== pickerKey) return;
            if (available.length === 1) {
              closePicker();
              const warning = orderWarning();
              notice('已找回并保留。' + (warning || '可在声笺的「本机录音」取消保留。'), warning ? 8000 : 4700);
              noticeDraft.clipPath = selected.path;
            } else void restore(undefined, all);
          } catch (e) {
            if (marker === pickerKey) info.textContent = e.message || '没有加入录音。';
          } finally {
            if (pendingRestore === marker) pendingRestore = null;
            list.inert = false;
          }
        };
      }
      place();
    } catch (e) {
      if (marker === pickerKey) info.textContent = e.message || '无法查看录音。';
    }
  }
  function retryTake(event) {
    if (event.isTrusted && phase === 'recover') void save(active);
  }
  // The host exposes add and append separately, with no remove action. Once
  // the file is visible, retry only the instruction. A user removal is final.
  // A host may report an accepted file before updating its attachment list.
  // Only rebind unresolved file checks to this editor's matching draft.
  // Saving and recording callbacks never resume after navigation.
  // A thread may rebind either its editor or its scope. Home drafts can
  // share one editor, so only the original scope can identify a home draft.
  const reviewOwners = (t) => t.conversationId ? [t.editor, t.scope] : [t.scope];
  function pauseReview(t) {
    if (!t?.item || (!t.attached && !t.writing && !unconfirmed.has(t.item.path))) return;
    const buckets = reviewOwners(t).map((owner) => {
      if (!pausedReviews.has(owner)) pausedReviews.set(owner, new Set());
      return pausedReviews.get(owner);
    });
    const { conversationId, generation, target, appScope, label, skipped, full, route, pendingPrompt } = t;
    const review = {
      buckets, conversationId, generation, target, appScope, label, skipped, full, route, pendingPrompt,
      path: t.item.path, ms: t.item.ms, warning: takeWarning(t, t.item),
      observed: t.attached || t.observed || t.writing
    };
    for (const bucket of buckets) bucket.add(review);
  }
  function forgetReview(review) {
    for (const bucket of review.buckets) bucket.delete(review);
  }
  function pausedHere() {
    const matching = new Set();
    for (const owner of reviewOwners(opts)) {
      for (const review of pausedReviews.get(owner) || []) {
        if (review.appScope !== opts.appScope || review.conversationId !== opts.conversationId ||
            review.target !== opts.target || (!review.conversationId && review.route !== opts.route)) continue;
        if (review.generation !== opts.generation()) forgetReview(review);
        else matching.add(review);
      }
    }
    return matching;
  }
  const waitingForFile = () => [...unconfirmed.values()].some((ticket) => !ticket.skipped);
  function orderWarning() {
    const labels = opts.files().filter(isVoice)
      .map((f) => f.label?.match(/^录音 (\d+)/)?.[1]).filter(Boolean);
    return labels.some((id, n) => n && Number(id) <= Number(labels[n - 1]))
      ? '录音未按编号排列。请核对附件顺序，必要时移除后重新加入。' : '';
  }
  function resumeReviews(replacedPath) {
    for (const review of pausedHere()) {
      if (review.path === replacedPath) {
        forgetReview(review);
        continue;
      }
      // The route can return before the host restores this draft's files.
      // An absent, previously visible file must neither block text nor count
      // as a removal until we have seen it again in this view.
      if (review.observed && !findFile(review.path)) continue;
      forgetReview(review);
      const { path, ms, full, label, warning, skipped, observed, pendingPrompt } = review;
      const item = { path, full, ms };
      unconfirmed.set(path, { ...snapshot(), item, saved: item, full, label, warning, skipped, observed, pendingPrompt });
    }
  }
  function checkLateAttachments() {
    for (const [path, ticket] of unconfirmed) {
      if (sameDraft(ticket)) continue;
      pauseReview(ticket);
      unconfirmed.delete(path);
    }
    resumeReviews();
    for (const [path, ticket] of unconfirmed) {
      if (findFile(path)) {
        ticket.observed = true;
        if (phase === 'idle' && !active && !pendingRestore) {
          active = ticket;
          syncAttachment(ticket);
        }
      } else if (ticket.observed) unconfirmed.delete(path);
    }
  }
  function syncAttachment(t) {
    if (!t?.item || !same(t)) return false;
    const file = findFile(t.item.path);
    if (file) {
      unconfirmed.delete(t.item.path);
      if (phase === 'recover' && t.attached) return false;
      closePicker();
      t.attached = true;
      t.label = file.label || t.label;
      const label = file.label?.match(/^录音 \d+/)?.[0] || '录音';
      const next = t.pendingPrompt?.expected ? '请稍后重试核对，或选「保留附件」。' : '可重试填入，或从草稿移除该附件。';
      show('recover', label + ' 已在附件中，提示词未确认。' + (orderWarning() || next), 0, retryTake);
    } else if (t.attached) cancel('该录音已移出草稿。');
    else return false;
    return true;
  }
  function changeDraft(t, mutate) {
    // The host can synchronously navigate before the editor action returns.
    // Keep a check for the original file if the action loses its draft.
    t.writing = true;
    try {
      const result = mutate();
      checkDraft(t);
      return result;
    } finally {
      t.writing = false;
    }
  }
  function append(t, item) {
    check(t);
    t.item = item;
    const list = opts.files();
    const matched = (e) => (e?.fsPath || e?.path) === item.path;
    const before = list.filter(isVoice);
    if (!list.some(matched)) {
      if (t.attached) throw new Error('该录音已移出草稿。');
      if (unconfirmed.has(item.path)) throw new Error('已经请求添加该附件，请稍后核对。');
      const number =
        [...before, ...unconfirmed.values(), ...pausedHere()].reduce(
          (max, e) => Math.max(max, Number(e.label?.match(/录音\s*(\d+)/)?.[1]) || 0),
          before.length
        ) + 1;
      const attachment = {
        label: '录音 ' + pad(number) + '.webm',
        path: item.path,
        fsPath: item.path
      };
      t.label = attachment.label;
      let added;
      try {
        added = changeDraft(t, () => opts.add([attachment]));
      } catch (error) {
        // A host can enqueue a file before reporting an error. Never add it twice.
        if (!same(t) || findFile(item.path)) throw error;
      }
      if (!findFile(item.path)) {
        if (added === false) throw new Error('未能添加本机录音。');
        resumeReviews(item.path);
        unconfirmed.set(item.path, {
          ...snapshot(), saved: item, item, full: !!item.full, label: attachment.label,
          warning: takeWarning(t, item)
        });
        throw new Error('附件尚未确认，可能稍后出现。');
      }
    }
    // An explicit re-add of a missing file supersedes its paused review.
    resumeReviews(item.path);
    unconfirmed.delete(item.path);
    const current = opts.editor.getText();
    // A panel or legacy instruction may be reused before we write, but
    // cannot confirm an outstanding request for the current native prompt.
    if (t.pendingPrompt?.expected && !hasInstruction(current, [PROMPT]))
      throw new Error('提示词尚未显示。');
    const prior = before.some((e) => !matched(e) && !unconfirmed.has(e.fsPath || e.path));
    if (!current.trim() || ((t.attached || !prior) && !hasInstruction(current, defaults))) {
      const spacer = current && !/\s$/.test(current) ? ' ' : '';
      // Navigation can pause the review before append returns. Share only
      // the result with that review. Only explicit rejection permits a
      // second write, since even a thrown error can follow a queued edit.
      const receipt = (t.pendingPrompt = { expected: true });
      changeDraft(t, () => { receipt.expected = opts.append(spacer + PROMPT, 'append') !== false; });
      if (!receipt.expected) throw new Error('未能追加提示词。');
      if (!hasInstruction(opts.editor.getText(), [PROMPT])) throw new Error('提示词尚未显示。');
    }
    refocus();
    checkDraft(t);
  }
  // A reference never goes through voice_save, attachment or retry logic.
  async function enroll(t) {
    show('saving', '正在本机建立声纹…');
    try {
      check(t);
      const result = await t.api.enroll(t.pcm);
      check(t);
      if (!result?.installed || !result.enrolled || !result.revision)
        throw new Error('请重新检查本机声纹。');
      lastProfile = true;
      clear(t);
      show('idle', fullRecording
        ? '已录入声纹。关闭完整录音后生效。'
        : '已开启本人声纹筛选。录音后右键可试听。', 5300);
      refocus();
    } catch (e) {
      if (active === t) cancel(e?.message || '未能确认声纹，请重新检查。');
    } finally {
      t.pcm = null;
    }
  }
  function noSignal(item) {
    return item.full && Array.isArray(item.wave) && item.wave.length === 56 && item.wave.every(v => v === 0)
      ? '录音没有信号，请检查麦克风后补录。' : '';
  }
  function filterNote(filter) {
    let note = '';
    if (filter?.short_ms > 0) {
      // short_ms is a subset of removed_ms. Do not add overlapping counts.
      const seconds = (filter.short_ms / 1000).toFixed(2);
      note = '声纹略过短句约 ' + seconds + ' 秒。改口可整句补录。';
    } else if (filter?.removed_ms > 0) note = '已滤去部分人声。';
    if (filter?.uncertain_ms > 0) note += '部分声纹匹配不确定。';
    return note;
  }
  function takeWarning(t, item) {
    return t.warning ?? ((t.interrupted ? t.interrupted + '，已加入收到的部分。' : '') +
      (t.multichannel ? '多声道混为单声道，声音可能变轻或抵消。' : '') +
      (noSignal(item) || filterNote(item.filter)));
  }
  async function save(t) {
    if (!same(t)) return;
    if (t.reference) return;
    if (phase === 'recover' && syncAttachment(t)) return;
    if (phase === 'recover' && unconfirmed.has(t.item?.path)) {
      show('recover', '还未看到附件。录音已保存在本机，可稍后核对。', 0, retryTake);
      return;
    }
    show('saving', t.attached ? '正在填入提示词…' : t.full ? '正在保存完整录音…' : '正在处理人声…');
    try {
      check(t);
      const profile = t.profile;
      if (!t.saved) {
        t.saved = await t.api.save({ clip: t.clip, pcm: t.pcm, profile, full: t.full });
        t.pcm = null;
      }
      const item = t.attached ? t.item : await t.api.prepare(t.saved);
      if (composing) {
        check(t);
        notice('请先确认输入法文字，再加入录音。');
        await composing.promise;
      }
      check(t);
      append(t, item);
      clear(t);
      const note = takeWarning(t, item) + orderWarning();
      show('idle', note ? note + '发送前请右键试听。' : '', note ? 8000 : 0);
      const count = totalFiles();
      if (!note && t.full) notice('已加入完整录音 · ' + lengthLabel(item.ms), 2800, null, count);
      else if (!note && count > 1) notice('已加入 · 共 ' + count + ' 段录音', 1900, null, count);
      if (noticeDraft) noticeDraft.clipPath = item.path;
      if (!note) reviewPrompts();
    } catch (error) {
      if (gone || active !== t) return;
      if (syncAttachment(t)) return;
      const why = (error?.message || '录音处理失败。').slice(0, 140);
      const invalid = /没有听到|没听到|声纹已|声纹设置|太短|有效录音|没有检测到/.test(why);
      if (invalid || !same(t) || !ready()) {
        clear(t);
        show('idle', why, 6500);
      } else {
        const info = t.saved ? '已保存到「本机录音」。' : '';
        show('recover', why + info, 0, retryTake);
      }
    }
  }
  async function stop(t, reason = '') {
    if (active !== t) return;
    // Both a disconnect and the normal voiceprint time limit can arrive
    // before release on Cancel. The latter has no interruption message.
    if (t.cancelHold && !t.cancelHold.signal.aborted)
      return cancel('已取消本段录音。');
    if (phase === 'opening') return cancel(reason || '麦克风未就绪，请重试。');
    if (phase !== 'live') return;
    if (!same(t)) return cancel();
    show('saving', '正在结束录音…');
    // Release the device immediately. Only PCM already queued before the
    // worklet's stop marker may still arrive. Navigation cancels this take.
    const interruption = await t.audio.stop();
    if (active !== t) return;
    if (!same(t)) return cancel();
    t.multichannel ||= !!t.audio.multichannel;
    reason ||= interruption;
    if (t.reference && (reason || document.hidden || !ready())) {
      cancel('声纹录入已中断，未保存。');
      return;
    }
    t.interrupted = reason;
    try {
      t.pcm = t.audio.encode();
    } catch (error) {
      cancel(error.message);
      return;
    }
    t.audio.discard();
    t.audio = null;
    if (t.reference) void enroll(t);
    else void save(t);
  }
  async function start(reference = false) {
    if (dictating()) {
      notice('请先结束听写。', 3800);
      return;
    }
    if (!ready()) {
      notice('输入框暂不可用，请在本机对话里重试。', 4800);
      return;
    }
    const draft = snapshot();
    closePicker();
    clear(active);
    if (document.activeElement !== button) opts.editor.focus('end');
    if (!sameDraft(draft) || !ready()) return;
    const t = (active = {
      ...draft,
      reference,
      full: !reference && fullRecording,
      clip: reference ? null : crypto.randomUUID().replaceAll('-', '')
    });
    let prev = '';
    try {
      show('opening', '正在准备麦克风…');
      t.api = opts.connect(localVoice, () => check(t));
      if (reference) {
        const state = await t.api.speakerState();
        if (t !== active) return;
        check(t);
        if (state.enrolled) lastProfile = true;
        if (document.hidden || !state.installed || state.enrolled !== false)
          throw new Error('声纹状态有变，请重新检查。');
      } else {
        // Check the current profile before acquiring the device. A failed
        // profile read must never silently discard a take shown as live.
        t.profile = await t.api.profile(t.full);
        if (active !== t) return;
        check(t);
        if (document.hidden) return cancel();
        if (lastProfile && t.profile === false)
          throw new Error('声纹已清除。请检查「我的声音」，再重新打开对话。');
        lastProfile = !!t.profile;
      }
      t.audio = microphone(
        (seconds, peak, warning) => {
          if (!same(t)) {
            if (t === active) cancel();
            return;
          }
          if (phase !== 'live') return;
          if (!ready()) {
            t.hiddenSince ??= performance.now();
            if (performance.now() - t.hiddenSince >= 250) cancel('输入框已切换，录音已停止。');
            return;
          }
          t.hiddenSince = null;
          if (reference && !warning)
            warning = seconds >= 10 ? '声纹录入 · 可点停止完成' : '声纹录入 · 请独自说话';
          if (t.full && !warning) warning = '完整录音 · 含环境声';
          if (prev !== warning) {
            prev = warning;
            notice(warning);
          }
          time.textContent = duration(seconds);
          for (let i = 0; i < bars.length - 1; i++)
            bars[i].style.height = bars[i + 1].style.height || '4px';
          bars.at(-1).style.height = Math.round(3 + 16 * Math.min(1, Math.sqrt(peak) * 1.7)) + 'px';
        },
        (why) => void stop(t, why),
        reference,
        (multichannel) => {
          if (active !== t || phase !== 'opening') return;
          if (!same(t) || !ready() || document.hidden) return cancel();
          t.multichannel = !!multichannel;
          time.textContent = '00:00';
          bars.forEach((el) => (el.style.height = '4px'));
          show('live', reference ? '声纹录入 · 请独自说话' : t.full ? '完整录音 · 含环境声' : '');
        },
        t.full
      );
      notice('正在等待麦克风，计时后再说。再点可取消。');
      await t.audio.setup();
      if (active === t && phase === 'opening') check(t);
    } catch (error) {
      if (active !== t) return;
      if (error?.profileSeen === true) lastProfile = true;
      const reasons = {
        AbortError: '麦克风启动中断，请重试。',
        SecurityError: '系统已限制麦克风访问，请检查权限。',
        NotSupportedError: '当前环境不支持录音，请检查麦克风设置。',
        OverconstrainedError: '麦克风不支持所需的录音设置，请检查设备。',
        NotFoundError: '未找到麦克风，请检查设备。',
        NotAllowedError: '请允许 Codex 使用麦克风，然后再点录音。',
        NotReadableError: '麦克风被占用或已断开，请稍后重试。'
      };
      cancel(reasons[error?.name] || error?.message || '无法启动麦克风。');
    }
  }
  function toggle() {
    if (gone) return;
    if (phase === 'opening') cancel();
    else if (phase === 'live') stop(active);
    else if (phase === 'recover') void save(active);
    else if (phase === 'idle') void start();
  }
  box.addEventListener('mousedown', (e) => {
    if (e.button === 0) e.preventDefault();
  });
  button.onclick = (e) => {
    e.stopPropagation();
    if (e.isTrusted && !(phase === 'idle' && e.detail > 1)) toggle();
  };
  // A host may expose panel links as files or URIs. They can invalidate
  // a held Send, but never count as native clips for recovery or prompts.
  const visiblePath = (file) => [file?.fsPath, file?.path, file?.uri]
    .find((value) => typeof value === 'string' && value) || '';
  function visibleVoice(file) {
    if (isVoice(file)) return true;
    const path = visiblePath(file);
    try {
      return /\/Documents\/Codex\/语音提示\/(?:新对话|[0-9a-f]{24})\/[0-9a-f]{32}\.webm$/
        .test(path.startsWith('file:') ? decodeURI(path) : path);
    } catch {
      return false;
    }
  }
  const voiceDraft = () => phase !== 'idle' || pendingRestore || unconfirmed.size ||
    opts.files().some(visibleVoice) || hasInstruction(opts.editor.getText(), defaults);
  function sendSignature() {
    const text = opts.editor.getText(), files = opts.files();
    const direct = instructionCount(text, desktopPrompts), panel = instructionCount(text, panelPrompts);
    if (!direct && !panel && !files.some(visibleVoice)) return '';
    return JSON.stringify([direct, panel, files.map(visiblePath)]);
  }
  const stopAction = (button) => {
    const label = button?.getAttribute('aria-label');
    return !!label && label === opts.stopLabel?.();
  };
  // Space and a pointer activate a button on release. The host reuses
  // one button for Stop and Send, and can change the attachments in between.
  function press(target, event) {
    if (target === button && phase === 'opening' && event.isTrusted &&
        (event.type === 'keydown' || event.button === 0)) {
      active.cancelHold?.abort();
      const hold = (active.cancelHold = new AbortController());
      const listen = (type, fn) =>
        document.addEventListener(type, fn, { capture: true, signal: hold.signal });
      if (event.type === 'keydown') {
        listen('keyup', (up) => {
          if (up.key === ' ' || up.code === 'Space') hold.abort();
        });
      } else {
        const release = (up) => {
          if (up.pointerId === event.pointerId) hold.abort();
        };
        listen('pointerup', release);
        listen('pointercancel', release);
      }
    }
    if (target && box.contains(target))
      return { ...snapshot(), button: target, phase, title: target.title, take: active, revision,
        pointerId: event.pointerId };
    if (!target || !footer()?.lastElementChild?.contains(target)) return null;
    return {
      ...snapshot(), button: target, stop: stopAction(target), signature: sendSignature(),
      blocked: phase !== 'idle' || !!pendingRestore || waitingForFile() || blockedPrompt()
    };
  }
  function changed(press, button) {
    // Two consecutive takes can use the same draft, phase and button.
    if (press?.phase)
      return press.button !== button || press.phase !== phase || press.take !== active ||
        press.revision !== revision || press.title !== button.title || !sameDraft(press);
    // The composer may disappear on an intermediate render while the host
    // keeps its button. A release without a matching press is not consent.
    if (!press) return !!button && (box.contains(button) ||
      (footer()?.lastElementChild?.contains(button) && !stopAction(button) && voiceDraft()));
    if (!press.signature && !press.blocked && !voiceDraft()) return false;
    return press.button !== button || !sameDraft(press) || press.stop !== stopAction(button) ||
      (!press.stop && (press.blocked || press.signature !== sendSignature()));
  }
  function blockRelease(event, down, action) {
    block(event);
    // Explain a blocked Send, never an old Stop or a different button/draft.
    if (!event.isTrusted || down?.stop !== false || down.button !== action ||
        stopAction(action) || !footer()?.lastElementChild?.contains(action) || !sameDraft(down)) return;
    checkLateAttachments();
    remind(true);
  }
  // A release outside this composer will never reach guard(). Forget it so
  // a later press elsewhere cannot stop a take when it returns to the mic.
  const pressEvents = ['pointerdown', 'pointerup', 'pointercancel', 'keydown', 'keyup'];
  function outsidePress(e) {
    if ((!spacePress && !pointerPress) || (e.type !== 'pointercancel' && belongs(e.target))) return;
    if (e.pointerId != null && e.pointerId === pointerPress?.pointerId) pointerPress = null;
    if (e.key === ' ' || e.code === 'Space') spacePress = null;
  }
  function guard(e) {
    if (!belongs(e.target)) return;
    if (e.type === 'compositionstart') {
      if (opts.editor.view.dom.contains(e.target)) {
        composing ??= { ...snapshot(), ...Promise.withResolvers() };
        clearTimeout(composing.timer);
      }
      return;
    }
    if (e.type === 'compositionend' || e.type === 'focusout') {
      if (e.type === 'focusout' && e.target === button && active) {
        const take = active;
        take.restoreMicFocus = !e.relatedTarget;
        queueMicrotask(() => { if (button.isConnected) take.restoreMicFocus = false; });
      }
      if (e.type === 'focusout' && e.relatedTarget && spacePress?.button === e.target)
        spacePress = null;
      if (composing?.editor.view.dom.contains(e.target)) {
        // Chromium may run a promise continuation between capture and the
        // editor's own compositionend handler. Wait for its committed text.
        clearTimeout(composing.timer);
        composing.timer = setTimeout(() => {
          finishComposition();
          // Text mutations during composition were intentionally ignored.
          reviewPrompts();
        }, 0);
      }
      return;
    }
    const action = e.target.closest?.('button');
    // A press on Cancel still means cancel if the first frame arrives
    // before release. Never stop or save a later take.
    const cancelOpening = (down) => {
      if (e.isTrusted && action === button && down?.button === button &&
          down.phase === 'opening' && phase === 'live' && active &&
          down.take === active && sameDraft(down)) {
        block(e);
        cancel('已取消本段录音。');
        return true;
      }
      return false;
    };
    const enter = e.code === 'NumpadEnter' ? e.code : (e.key === 'Enter' || e.code === 'Enter') && 'Enter';
    const space = e.key === ' ' || e.code === 'Space';
    const native = e.target.closest?.('[data-dictation-button]');
    const host = native || action;
    if (host && (e.type === 'pointerdown' || (e.type === 'keydown' && space && !e.repeat))) {
      const held = e.type === 'pointerdown' ? blockedPointers : blockedSpaces;
      held.delete(host);
      if (native && (phase !== 'idle' || pendingRestore)) held.add(host);
    }
    if (host && ((e.type === 'click' && e.detail > 0 && blockedPointers.delete(host)) ||
        (e.type === 'keyup' && space && blockedSpaces.delete(host))) && !stopAction(action))
      return block(e);
    if (e.type === 'keyup') {
      if (enter) heldEnters.delete(enter);
      if (space) {
        const down = spacePress;
        spacePress = null;
        if (action && !cancelOpening(down)) {
          if (changed(down, action)) blockRelease(e, down, action);
          else if (e.isTrusted && down?.take && action === button &&
              (phase === 'opening' || phase === 'live')) {
            block(e);
            toggle();
          }
        }
      }
      return;
    }
    if (e.type === 'keydown' && (e.isComposing || e.keyCode === 229)) {
      if (enter && voiceDraft()) heldEnters.set(enter, 'ime');
      return;
    }
    if (space) {
      if (!e.repeat) spacePress = press(action, e);
      // The first keydown arms a native button. A repeat from another
      // input must not arm it, even if a previous keyup occurred elsewhere.
      else if ((native && voiceDraft()) ||
          (action && (box.contains(action) || footer()?.lastElementChild?.contains(action))))
        block(e);
      return;
    }
    if (enter) {
      // The editor's composition flag can lag behind focus. Let a voice
      // button activate once, then guard that physical key across refocus.
      const control = box.contains(e.target);
      const newline = opts.editor.view.dom.contains(e.target) &&
        e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey;
      if (!e.repeat) heldEnters.delete(enter);
      if (control) heldEnters.set(enter, 'button');
      const held = heldEnters.get(enter);
      if (e.repeat && !(newline && held === 'newline') &&
          (held || (!newline && voiceDraft() &&
            (native || opts.editor.view.dom.contains(e.target) || footer()?.lastElementChild?.contains(action)))))
        return block(e);
      if (control) return;
      // Keyboard users must still be able to remove an attachment, including
      // after a partially successful add. Repeats must not follow focus.
      if (action && !footer()?.lastElementChild?.contains(action) && (action.type === 'button' || !action.form) &&
          !action.closest('[data-dictation-button]')) {
        if (voiceDraft() || blockedPrompt()) heldEnters.set(enter, 'button');
        return;
      }
      if (newline) {
        // Repeating a newline is fine. Releasing Shift must not turn it into Send.
        if (voiceDraft()) heldEnters.set(enter, 'newline');
        return;
      }
    }
    if (e.type === 'keydown' && !enter && opts.editor.view.composing && !box.contains(e.target)) return;
    if (
      native &&
      (e.type === 'pointerdown' || e.type === 'click')
    ) {
      if (phase !== 'idle' || pendingRestore) {
        block(e);
        if (phase === 'live') notice('请先点红色按钮停止录音。');
      }
      return;
    }
    if (e.type === 'pointerdown') {
      pointerPress = press(action, e);
      return;
    }
    if (e.type === 'pointerup') {
      // Only finish a matching, already-active take on the original button.
      // The ordinary click, if delivered too, sees a changed revision.
      if (e.isTrusted && e.button === 0 && action === button &&
          pointerPress?.pointerId === e.pointerId && pointerPress?.take &&
          !cancelOpening(pointerPress) && !changed(pointerPress, action) &&
          (phase === 'opening' || phase === 'live')) toggle();
      return;
    }
    if (e.type === 'click' && e.detail > 0) {
      const down = pointerPress;
      pointerPress = null;
      if (cancelOpening(down)) return;
      if (changed(down, action)) return blockRelease(e, down, action);
    }
    if (!picker.hidden && e.type === 'keydown' && e.key === 'Escape') {
      block(e);
      closePicker();
      refocus();
      return;
    }
    if (e.type === 'keydown' && !['Enter', 'Escape'].includes(e.key)) return;

    // The last control can be Stop while the host is answering. It doesn't
    // submit a draft. Allow that action even during capture or processing.
    if (action && (e.type === 'click' || e.key === 'Enter') && footer()?.contains(action)) {
      if (stopAction(action)) {
        if (enter) heldEnters.set(enter, 'button');
        return;
      }
    }

    if (e.type === 'keydown' && e.key === 'Escape') {
      if (phase === 'opening' || phase === 'live' || (active?.reference && active.audio)) {
        block(e);
        cancel('已取消本段录音。');
      }
      return;
    }
    if (e.type === 'click') {
      if (box.contains(e.target)) return;
      const f = footer();
      if (!f?.contains(e.target) || !e.target.closest('button')) return;
      if (!f.lastElementChild?.contains(e.target)) return;
      if (e.detail > 1 && voiceDraft()) return block(e);
    }
    if (phase === 'recover') syncAttachment(active);
    checkLateAttachments();
    if (phase === 'idle' && !pendingRestore && !waitingForFile() && !blockedPrompt()) {
      // The host may leave the submitted files visible while acknowledging Send.
      if (enter && (opts.editor.view.dom.contains(e.target) || footer()?.lastElementChild?.contains(e.target)) &&
          voiceDraft()) heldEnters.set(enter, 'send');
      return;
    }
    if (enter) heldEnters.set(enter, 'blocked');
    block(e);
    if (phase === 'idle') {
      remind(true);
      return;
    }
    if (phase === 'saving') notice('正在添加录音，完成后按回车发送。');
    if (phase === 'live') notice('请先点停止，再按回车。');
  }
  function block(event) {
    event.preventDefault();
    event.stopImmediatePropagation();
  }
  const observer = new MutationObserver((mutations) => {
    if (phase === 'idle' && (noticeDraft?.prompt || mutations.some(({ target }) =>
        opts.editor.view.dom.contains(target) || (target === picker && picker.hidden)))) reviewPrompts();
    if (!box.isConnected || !footer()?.contains(box)) {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(anchor);
    }
  });
  const size = new ResizeObserver(() => {
    if (!gone) place();
  });
  function hide() {
    if (!document.hidden) return;
    closePicker();
    if (phase === 'opening') cancel();
    if (phase === 'saving' && active?.reference && active.audio) cancel('声纹录入已中断，未保存。');
    if (phase === 'live') stop(active, '窗口已隐藏');
  }
  function dispose() {
    if (gone) return;
    if (pointerPress?.signature || pointerPress?.blocked) blockedPointers.add(pointerPress.button);
    if (spacePress?.signature || spacePress?.blocked) blockedSpaces.add(spacePress.button);
    if (active?.attached || active?.writing) pauseReview(active);
    for (const ticket of unconfirmed.values()) pauseReview(ticket);
    gone = true;
    finishComposition();
    modeListeners.delete(renderMode);
    closePicker();
    conceal(banner);
    clearTimeout(recoveryReminder);
    clearTimeout(timeout);
    cancelAnimationFrame(raf);
    clear(active);
    observer.disconnect();
    size.disconnect();
    document.removeEventListener('visibilitychange', hide);
    window.removeEventListener('resize', place);
    window.removeEventListener('scroll', place, true);
    for (const ev of pressEvents) document.removeEventListener(ev, outsidePress, true);
    for (const ev of guardedEvents) root.removeEventListener(ev, guard, true);
    box.remove();
  }
  const guardedEvents = [
    'keydown', 'keyup', 'pointerdown', 'pointerup', 'click', 'submit', 'compositionstart', 'compositionend', 'focusout'
  ];
  for (const ev of pressEvents) document.addEventListener(ev, outsidePress, true);
  for (const ev of guardedEvents) root.addEventListener(ev, guard, true);
  document.addEventListener('visibilitychange', hide);
  window.addEventListener('resize', place);
  window.addEventListener('scroll', place, true);
  observer.observe(root, { childList: true, subtree: true, characterData: true });
  size.observe(root);
  size.observe(banner);
  size.observe(picker);
  recoveryReminder = setTimeout(remind, 1050);
  button.oncontextmenu = (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (!picker.hidden) closePicker();
    else if (phase === 'idle') void restore();
  };
  button.addEventListener('keydown', (e) => {
    if (e.key === 'F10' && e.shiftKey) {
      e.preventDefault();
      void restore();
      if (!picker.hidden) picker.focus({ preventScroll: true });
    }
  });
  modeListeners.add(renderMode);
  show('idle');
  anchor();
  checkLateAttachments();
  return {
    root,
    dispose,
    get expectsProfile() { return lastProfile; },
    refresh(next) {
      opts = next;
      if (composing && !sameDraft(composing)) finishComposition();
      if (pickerDraft && (!sameDraft(pickerDraft) ||
          (!active && pickerDraft.paths != null && pickerDraft.paths !== attachmentOrder()))) {
        const focused = sameDraft(pickerDraft) && picker.contains(document.activeElement);
        closePicker();
        if (focused && ready()) refocus();
      }
      if (
        (noticeDraft && !sameDraft(noticeDraft)) ||
        (shownCount && shownCount !== totalFiles()) ||
        (noticeDraft?.clipPath && !findFile(noticeDraft.clipPath))
      ) notice();
      if (active && !same(active)) {
        if (active.attached || active.writing) pauseReview(active);
        cancel();
      } else if (phase === 'recover') syncAttachment(active);
      checkLateAttachments();
      if (noticeDraft?.prompt) reviewPrompts();
      anchor();
    }
  };
}
function useVoiceLocal(opts) {
  const ref = p.useRef(null);
  function clear(state) {
    if (!state.control) return;
    // Preserve only consent state on a cached page or a temporary unmount.
    state.expectsProfile = state.control.expectsProfile;
    state.control.dispose();
    state.control = null;
  }
  function mount(state) {
    if (state.suspended) return;
    try {
      const root = composerRoot(state.opts);
      if (state.control && state.control.root !== root) clear(state);
      if (root && !state.control) state.control = createControl(root, state.opts, state.expectsProfile);
      else if (root) state.control.refresh(state.opts);
    } catch {
      clear(state);
    }
  }
  p.useLayoutEffect(() => {
    const state = (ref.current ??= { control: null, suspended: false });
    state.opts = opts;
    mount(state);
  });
  p.useLayoutEffect(() => {
    // A cached page can resume with the same editor and no React render.
    // Keep only its current options. Never resume capture or reattach audio.
    const state = ref.current;
    function pause() {
      state.suspended = true;
      clear(state);
    }
    function restore(event) {
      if (!event.persisted || !state.suspended) return;
      state.suspended = false;
      mount(state);
    }
    window.addEventListener('pagehide', pause);
    window.addEventListener('pageshow', restore);
    return () => {
      window.removeEventListener('pagehide', pause);
      window.removeEventListener('pageshow', restore);
      clear(state);
      ref.current = null;
    };
  }, []);
}
