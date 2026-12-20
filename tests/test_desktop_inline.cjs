#!/usr/bin/env node
/**
 * node tests/test_desktop_inline.cjs [MARKETPLACE] [--chrome /path/to/google-chrome]
 *
 * Use a private headless Chromium page with a synthetic microphone. Exercise
 * the real desktop control and audio graph, with simulated editor actions,
 * local file service, and Enter handling. No account, network, or app profile.
 */
'use strict';
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { parseArgs } = require('node:util');

const { positionals, values } = parseArgs({
  allowPositionals: true,
  options: { chrome: { type: 'string', default: '/usr/bin/google-chrome' } }
});
const market = path.resolve(positionals[0] || path.join(__dirname, '..'));
const read = (name) => fs.readFileSync(path.join(market, 'desktop', name), 'utf8');
const lib = ['transport.js', 'capture.js', 'voice.js']
  .map(read)
  .join('\n')
  .replace('/* MIC STYLE */', () => read('voice.css'));
const origin = 'https://voice-fixture.invalid';
const html = `<!doctype html><html><meta charset="utf-8"><style>
body {margin:10px;font:14px sans-serif}
main {width:74%;margin:100px auto;border:1px solid #ddd;padding:10px;border-radius:20px}
[data-composer-input] {min-height:40px}
[data-composer-trailing-controls] {display:flex;justify-content:end}
.FooterActions-test {display:flex;align-items:center}
#send {margin-left:8px;border-radius:50%;width:28px;height:28px}
</style><body>
<button id="other">Project menu</button><input id="search">
<main id="composer" data-codex-composer-root data-composer-placement="home">
 <div data-composer-input><div id="editor" role="textbox" contenteditable="true">手写内容。</div></div>
 <div data-composer-trailing-controls><div class="FooterActions-test">
   <div id="spacer"></div><div><button id="send" aria-label="Send">↑</button></div>
 </div></div>
</main></body></html>`;

// Serialized into a fresh page. No editor or tool data leaves the fixture.
function fixture() {
  const root = document.querySelector('#composer');
  const input = document.querySelector('#editor');
  const qa = (window.qa = {
    root,
    input,
    tracks: [],
    clips: [],
    saved: [],
    prepared: [],
    recordingModes: [],
    mediaOptions: [],
    sent: [],
    appendCount: 0,
    profile: false,
    fault: '',
    count: 0,
    generation: 0
  });
  qa.recent = ['a', 'b'].map((letter, i) => {
    const clip = letter.repeat(32);
    return {
      clip,
      path: '/tmp/Documents/Codex/语音提示/新对话/' + clip + '.webm',
      ms: 2250 + i,
      size: 5400,
      when: 1750101985000 - i * 14000
    };
  });
  qa.orphan = () => {
    input.textContent = PROMPT;
  };
  const get = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  navigator.mediaDevices.getUserMedia = async (options) => {
    qa.mediaOptions.push(options.audio);
    if (qa.deny) throw new DOMException('denied', 'NotAllowedError');
    if (qa.waitPermission)
      await new Promise((resolve) => {
        qa.permit = resolve;
      });
    const stream = await get(options);
    qa.tracks.push(...stream.getTracks());
    return stream;
  };
  const send = () => qa.sent.push(qa.clips.length);
  root.querySelector('#send').onclick = send;
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      send();
    }
  });
  function fail(name) {
    if (qa.fault !== name) return false;
    qa.fault = '';
    return true;
  }
  const opts = (qa.opts = {
    editor: {
      view: { dom: input, editable: true, isDestroyed: false },
      isInputActive: true,
      getText: () => input.innerText,
      focus: () => input.focus()
    },
    scope: { value: { kind: 'new', entrypoint: 'home' } },
    inHome: true,
    inThread: false,
    conversationId: null,
    home: true,
    unavailable: false,
    cloud: false,
    hostId: 'local',
    localId: 'local',
    route: 'first',
    target: 'local',
    appScope: {},
    stopLabel: () => '停止',
    append(text, mode) {
      if (mode !== 'append') throw new Error('Attempted to replace the existing draft');
      if (fail('append')) return false;
      qa.appendCount++;
      input.textContent += text;
      return true;
    },
    files: () => qa.clips,
    generation: () => qa.generation,
    add(files) {
      if (fail('add')) return false;
      qa.clips.push(...files);
      return true;
    },
    connect(_api, check) {
      return {
        async profile() {
          check();
          if (qa.waitProfile)
            await new Promise((_, reject) => {
              qa.failProfile = () => reject(new Error('无法确认声纹设置'));
            });
          return qa.profile;
        },
        async save({ clip, pcm, profile, full = false }) {
          check();
          qa.recordingModes.push({ full, profile });
          qa.count++;
          if (qa.waitSave)
            await new Promise((resolve) => {
              qa.finish = resolve;
            });
          if (fail('save')) throw new Error('写入磁盘失败');
          if (!/^[0-9a-f]{32}$/.test(clip)) throw new Error('Invalid recording ID');
          const bytes = atob(pcm).length;
          if (bytes < 4800 || bytes % 2) throw new Error('Invalid PCM');
          if (!qa.saved.includes(clip)) qa.saved.push(clip);
          if (fail('ack')) throw new Error('没有收到保存确认');
          check();
          const path = '/tmp/Documents/Codex/语音提示/新对话/' + clip + '.webm';
          return { clip, path, ms: Math.round(bytes / 32), full, filter: qa.filtered, wave: qa.wave };
        },
        async recent() {
          check();
          if (qa.waitList)
            await new Promise((resolve) => {
              qa.acceptList = resolve;
            });
          check();
          return qa.recent;
        },
        async preview() {
          check();
          qa.previewed = (qa.previewed || 0) + 1;
          if (qa.waitPreview)
            await new Promise((resolve) => {
              qa.playNow = resolve;
            });
          check();
          return new Blob([Uint8Array.from(atob(qa.sample || ''), (c) => c.charCodeAt(0))], {
            type: 'audio/webm'
          });
        },
        async prepare(item) {
          if (qa.waitPrepare)
            await new Promise((resolve) => {
              qa.finishPrepare = resolve;
            });

          if (fail('prepare')) throw new Error('准备文件失败');
          check();
          qa.prepared.push(item.clip);
          return item;
        }
      };
    }
  });
  // Exercise the actual mount gate. The host hook keeps a ref, runs one layout
  // effect per render and registers a second effect for unmount.
  const ref = { current: null };
  let unmount;
  window.p = {
    useRef: () => ref,
    useLayoutEffect(effect, deps) {
      if (deps === undefined) effect();
      else if (!unmount) unmount = effect();
    }
  };
  qa.controller = { dispose: () => unmount?.() };
  qa.refresh = (changes) => useVoiceLocal({ ...opts, ...changes });
  qa.local = (id) => ({
    kind: 'local',
    placement: 'main',
    conversationId: id,
    routeConversationId: id,
    clientThreadId: id
  });
  qa.thread = (id) => {
    root.dataset.composerPlacement = 'thread';
    Object.assign(opts, {
      home: false,
      inHome: false,
      inThread: true,
      conversationId: id,
      scope: { value: qa.local(id) },
      route: 'route-' + id,
      target: JSON.stringify([id, 'local'])
    });
    qa.refresh();
  };
  qa.refresh();
  qa.inspect = () => ({
    phase: document.querySelector('[data-voice-notes]')?.dataset.phase,
    mounts: root.querySelectorAll('[data-voice-notes]').length,
    focus: document.activeElement.id,
    tracks: qa.tracks.length,
    live: qa.tracks.filter((t) => t.readyState === 'live').length,
    saveCalls: qa.count,
    saved: qa.saved.length,
    files: qa.clips.length,
    sent: qa.sent.length,
    sentSizes: qa.sent.join(','),
    handwritten: input.innerText.startsWith('手写内容。'),
    prompts: input.innerText.split(PROMPT).length - 1,
    appended: qa.appendCount,
    ordered: qa.clips.every(
      (file, i) => file.fsPath === file.path && file.path.endsWith('/' + qa.saved[i] + '.webm')
    ),
    unique: new Set(qa.clips.map((c) => c.label)).size === qa.clips.length
  });
  input.focus();
}

async function main() {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'voice-ui-'));
  const problems = [];
  const failures = [];
  let browser, page;
  const inspect = () => page.evaluate(() => qa.inspect());
  const wait = (fn) => page.waitForFunction(fn);
  const phase = (value) => page.waitForFunction((v) => qa.inspect().phase === v, value);
  const click = () => page.locator('.vn-mic').click();
  const live = async () => {
    await click();
    await phase('live');
    await page.waitForTimeout(360);
  };
  const stop = async () => {
    await click();
    await phase('idle');
  };
  const expect = async (expected) => {
    const actual = await inspect();
    for (const [key, value] of Object.entries(expected)) {
      assert.equal(actual[key], value, key + ' in ' + JSON.stringify(actual));
    }
  };
  async function test(name, run, narrow = false) {
    if (page) await page.close();
    page = await browser.newPage({
      viewport: { width: narrow ? 320 : 920, height: 540 },
      locale: 'zh-CN'
    });
    page.setDefaultTimeout(4000);
    page.on('pageerror', (error) => problems.push(name + ': ' + error.message));
    await page.route('**/*', (route) => {
      const url = route.request().url();
      if (url === origin + '/') {
        return route.fulfill({ contentType: 'text/html; charset=utf-8', body: html });
      }
      if (url === origin + '/assets/voice-notes-pcm-1.4.js') {
        return route.fulfill({ contentType: 'text/javascript', body: read('audio-processor.js') });
      }
      problems.push('Unexpected request outside test fixtures');
      return route.abort();
    });
    try {
      await page.goto(origin + '/');
      await page.addScriptTag({ content: lib + '\n(' + fixture.toString() + ')();' });
      await expect({ mounts: 1, phase: 'idle', tracks: 0, files: 0, sent: 0 });
      await run();
      console.log('PASS', name);
    } catch (e) {
      failures.push(name);
      console.error('FAIL', name, e.message.split('\n')[0]);
    } finally {
      await page.evaluate(() => window.qa?.controller?.dispose());
    }
  }
  try {
    const env = {
      HOME: tmp,
      LANG: 'C.UTF-8',
      PATH: '/usr/bin:/bin',
      TMPDIR: tmp,
      XDG_CONFIG_HOME: tmp + '/config',
      XDG_CACHE_HOME: tmp + '/cache',
      PULSE_SERVER: 'unix:' + tmp + '/none'
    };
    browser = await chromium.launch({
      headless: true,
      chromiumSandbox: true,
      executablePath: values.chrome,
      args: [
        '--use-fake-device-for-media-stream',
        '--use-fake-ui-for-media-stream',
        '--mute-audio',
        '--disable-background-networking',
        '--disable-dev-shm-usage',
        '--no-first-run',
        '--host-resolver-rules=MAP * ~NOTFOUND'
      ],
      env
    });

    await test('restoring a cached page mounts once without reopening the microphone', async () => {
      await live();
      await page.evaluate(() => {
        window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
        qa.refresh();
      });
      await expect({ mounts: 0, live: 0, saved: 0, sent: 0 });
      await page.evaluate(() => {
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
      });
      await expect({ mounts: 1, phase: 'idle', live: 0, tracks: 1, files: 0, sent: 0 });
      await live();
      await stop();
      await expect({ mounts: 1, live: 0, files: 1, prompts: 1, sent: 0 });
    });
    await test('cached composer rechecks locality and unmounts cleanly', async () => {
      await page.evaluate(() => {
        window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
        qa.refresh({ hostId: 'ssh', cloud: true });
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
      });
      await expect({ mounts: 0, tracks: 0 });
      await page.evaluate(() => qa.refresh());
      await expect({ mounts: 1, tracks: 0 });
      await page.evaluate(() => {
        window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
        qa.controller.dispose();
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
      });
      await expect({ mounts: 0, tracks: 0 });
    });
    const picker = () => page.locator('.vn-picker');
    const choice = () => picker().getByRole('button', { name: /^加入/ });
    const play = () => picker().getByRole('button', { name: /^试听/ });
    const openPicker = async () => {
      await page.locator('.vn-mic').click({ button: 'right' });
      await choice().first().waitFor();
    };
    const fullSwitch = () => picker().getByRole('switch', { name: '完整录音' });
    await test('complete takes preserve the speaker setting, work across drafts and never auto-send', async () => {
      await page.evaluate(() => { qa.profile = 'test-profile'; });
      await openPicker();
      assert.equal(await fullSwitch().getAttribute('aria-checked'), 'false');
      assert.match(await picker().innerText(), /旁人/);
      await fullSwitch().evaluate((el) => el.click());
      assert.equal(await fullSwitch().getAttribute('aria-checked'), 'false');
      await fullSwitch().click();
      assert.equal(await fullSwitch().getAttribute('aria-checked'), 'true');
      await expect({ tracks: 0, files: 0 });
      await page.keyboard.press('Escape');
      await live();
      assert.match(await page.locator('.vn-status').innerText(), /完整录音/);
      await stop();
      await expect({ tracks: 1, files: 1, prompts: 1, sent: 0 });
      assert.match(await page.locator('#editor').innerText(), /听不清.*补录/);
      await page.evaluate(() => { qa.fault = 'ack'; });
      await live();
      await click();
      await phase('recover');
      await click();
      await phase('idle');
      await expect({ tracks: 2, files: 2, prompts: 1, sent: 0 });
      await page.evaluate(() => {
        qa.generation++;
        qa.clips = [];
        qa.input.textContent = '';
        qa.thread('new-round');
      });
      assert.match(await page.locator('.vn-mic').getAttribute('title'), /完整录音/);
      await openPicker();
      assert.equal(await fullSwitch().getAttribute('aria-checked'), 'true');
      await fullSwitch().focus();
      await page.keyboard.press('Space');
      assert.equal(await fullSwitch().getAttribute('aria-checked'), 'false');
      await page.keyboard.press('Escape');
      await live();
      await stop();
      await expect({ tracks: 3, files: 1, prompts: 1, sent: 0 });
      assert.deepEqual(await page.evaluate(() => qa.recordingModes),
        [true, true, true, false].map(full => ({ full, profile: 'test-profile' })));
      assert.deepEqual(await page.evaluate(() => qa.mediaOptions.map(a =>
        [a.echoCancellation, a.autoGainControl, a.noiseSuppression])),
        [[false,false,false], [false,false,false], [true,true,true]]);
    }, true);
    await test('silent full recordings are kept and flagged for review without auto-send', async () => {
      await page.evaluate(() => { qa.wave = Array(56).fill(0); });
      await openPicker();
      await fullSwitch().click();
      await page.keyboard.press('Escape');
      await live();
      await stop();
      await expect({ tracks: 1, files: 1, prompts: 1, sent: 0 });
      assert.match(await page.locator('.vn-status').innerText(), /没有信号.*补录/);
    });
    await test('a fresh window defaults to ordinary, full history entries remain visibly marked', async () => {
      await page.evaluate(() => { qa.recent[0].full = true; });
      await openPicker();
      assert.equal(await fullSwitch().getAttribute('aria-checked'), 'false');
      assert.match(await picker().locator('.vn-choice').first().innerText(), /完整录音/);
      await choice().first().click();
      await wait(() => qa.clips.length === 1);
      await expect({ tracks: 0, sent: 0, prompts: 1 });
    });
    const transformedThread = () => page.evaluate(() => {
      qa.thread('transformed');
      Object.assign(document.querySelector('#composer').style, {
        transform: 'translate3d(0,0,0)',
        overflow: 'auto',
        marginTop: '340px',
        contain: 'layout paint'
      });
    });
    const visibleAboveComposer = async (selector) => {
      const state = await page.evaluate((css) => {
        const root = document.querySelector('#composer');
        const panel = root.querySelector(css);
        const rect = panel.getBoundingClientRect();
        return {
          inside: rect.width > 0 && rect.height > 0 && rect.top >= 0 && rect.left >= 0 &&
            rect.right <= innerWidth && rect.bottom <= innerHeight,
          clickable: panel.contains(document.elementFromPoint(rect.x + 20, rect.y + 12)),
          horizontal: root.scrollWidth - root.clientWidth,
          vertical: root.scrollHeight - root.clientHeight
        };
      }, selector);
      assert.deepEqual(state, { inside: true, clickable: true, horizontal: 0, vertical: 0 });
    };
    await test('thread picker escapes transformed scroll container', async () => {
      await transformedThread();
      await openPicker();
      await visibleAboveComposer('.vn-picker');
      await page.evaluate(() => {
        const box = document.querySelector('[data-voice-notes]');
        box.parentNode.append(box);
        qa.refresh();
      });
      await visibleAboveComposer('.vn-picker');
      await page.keyboard.press('Escape');
      await picker().waitFor({ state: 'hidden' });
      await expect({ phase: 'idle', sent: 0, tracks: 0 });
      await page.locator('.vn-mic').focus();
      await page.keyboard.press('Shift+F10');
      await choice().first().waitFor();
      await visibleAboveComposer('.vn-picker');
      await page.locator('#other').click();
      await picker().waitFor({ state: 'hidden' });
      await expect({ phase: 'idle', files: 0, sent: 0, tracks: 0 });
    }, true);
    await test('thread meter and warnings escape transformed scroll container', async () => {
      await transformedThread();
      await page.evaluate(() => { qa.filtered = { short_ms: 380, removed_ms: 380 }; });
      await live();
      const selector = '.vn-banner:not(.vn-picker)';
      await visibleAboveComposer(selector);
      await stop();
      await visibleAboveComposer(selector);
      assert.match(await page.locator('.vn-status').innerText(), /0\.38 秒/);
      await page.locator('.vn-dismiss').click();
      await page.locator(selector).waitFor({ state: 'hidden' });
      await expect({ files: 1, sent: 0, prompts: 1, live: 0 });
    });
    const addDictation = async (state = 'idle') =>
      page.evaluate((s) => {
        const team = document.querySelector('#spacer');
        const d = document.createElement('button');
        d.dataset.dictationButton = s;
        d.id = 'mic2';
        d.textContent = 'Dictate';
        team.append(d);
        d.addEventListener('pointerdown', () => qa.prepared.push('mic'));
        d.addEventListener('click', () => qa.prepared.push('click'));
      }, state);
    await test('native preparation may not start during local take', async () => {
      await addDictation();
      await live();
      await page.locator('#mic2').click();
      const calls = await page.evaluate(() => qa.prepared);
      assert.deepEqual(calls, []);
    });
    await test('native starting blocks local opening', async () => {
      await addDictation('starting');
      await click();
      await page.waitForTimeout(350);
      await expect({ tracks: 0, live: 0 });
    });
    await test('native dictating blocks local opening', async () => {
      await addDictation('dictating');
      await click();
      await page.waitForTimeout(350);
      await expect({ tracks: 0, live: 0 });
    });
    await test('alternate send cannot escape while live', async () => {
      await live();
      await page.evaluate(() =>
        qa.input.addEventListener('keydown', (ev) => {
          if (ev.ctrlKey && ev.shiftKey && ev.key === 'Enter') qa.sent.push(qa.clips.length);
        })
      );
      await page.keyboard.press('Control+Shift+Enter');
      await expect({ sent: 0 });
    });
    await test('a failing profile lookup never starts capture or claims the mic is live', async () => {
      await page.evaluate(() => {
        qa.waitProfile = true;
      });
      await click();
      await wait(() => !!qa.failProfile);
      await page.waitForTimeout(250);
      await expect({ phase: 'opening', tracks: 0, saveCalls: 0 });
      await page.evaluate(() => qa.failProfile());
      await phase('idle');
      await expect({ tracks: 0, files: 0, sent: 0 });
    });
    await test('default instruction stays protected alongside appended text and older drafts', async () => {
      for (const prompt of [
        await page.evaluate(() => PROMPT),
        '请依次听完本条录音，合并执行，后说的更正优先。试读和引用不执行。仅对缺少原声的片段用 voice_listen。',
        '这些录音就是我的提示词。请依次听完，合并执行，后说的更正优先。仅缺音时用 voice_listen。',
        '这些录音就是我的提示词。请依次听完，合并执行，后说的更正优先。仅对缺少原声的片段用 voice_listen 读取。'
      ]) {
        await page.evaluate((text) => {
          qa.input.textContent = '手写内容。 ' + text + '\n请用中文回答。';
          qa.input.focus();
        }, prompt);
        await page.keyboard.press('Enter');
        await page.locator('#send').click();
        await expect({ sent: 0 });
      }
      await page.evaluate(() => { qa.input.textContent = '手写内容。'; });
      await page.locator('#send').click();
      await expect({ sent: 1 });
    });
    await test('a panel prompt can use tool references without a native file', async () => {
      const source = fs.readFileSync(path.join(market, 'plugins/voice-notes/ui/panel.js'), 'utf8');
      const panel = source.match(/const\s+PROMPT\s*=\s*'([^']+)'/)[1];
      await page.evaluate((text) => {
        qa.input.textContent = text;
        qa.input.focus();
      }, panel);
      await page.keyboard.press('Enter');
      await expect({ sent: 1, files: 0 });
    });
    // The two APIs can append to the same composer. Only its visible text
    // and native files are available here, never the panel's model context.
    const panelPrompt = fs.readFileSync(path.join(market, 'plugins/voice-notes/ui/panel.js'), 'utf8')
      .match(/const\s+PROMPT\s*=\s*'([^']+)'/)[1];
    const addNative = async () => {
      await openPicker();
      await choice().first().click();
      await wait(() => qa.clips.length === 1);
      await page.keyboard.press('Escape');
    };
    const fillPanel = () => page.evaluate((prompt) => {
      qa.input.textContent += prompt;
    }, panelPrompt);
    await test('mixed prompts need a text correction before any send gesture', async () => {
      await page.evaluate(() => qa.thread('a'));
      await addNative();
      await fillPanel();
      const original = await page.locator('#editor').innerText();
      assert.match(await page.locator('.vn-status').innerText(), /两条默认提示.*顺序/);
      await page.locator('#editor').press('Enter');
      await page.locator('#send').click();
      await page.locator('#send').press('Space');
      assert.equal(await page.evaluate(() => qa.root.dispatchEvent(
        new Event('submit', { cancelable: true, bubbles: true }))), false);
      await openPicker();
      await page.locator('#editor').press('Enter');
      assert.equal(await picker().isVisible(), false);
      assert.match(await page.locator('.vn-status').innerText(), /两条默认提示.*顺序/);
      await expect({ sent: 0, files: 1, handwritten: true, tracks: 0 });
      assert.equal(await page.locator('#editor').innerText(), original);
      await page.evaluate((prompt) => {
        qa.input.textContent = qa.input.textContent.replace(prompt, '先听输入框，再听面板。');
      }, panelPrompt);
      await page.locator('#editor').press('Enter');
      await expect({ sent: 1, files: 1, prompts: 1, handwritten: true });
      assert.equal(await page.locator('.vn-status').isVisible(), false);
    }, true);
    await test('mixed prompts after native removal explain which instruction to remove', async () => {
      await addNative();
      await fillPanel();
      await page.evaluate(() => { qa.clips = []; qa.refresh(); });
      await page.locator('#editor').press('Enter');
      await expect({ sent: 0, files: 0, handwritten: true });
      assert.match(await page.locator('.vn-status').innerText(), /已移出.*删.*本条录音.*面板/);
      await page.evaluate(() => { qa.input.textContent = qa.input.textContent.replace(PROMPT, ''); });
      await page.locator('#send').click();
      await expect({ sent: 1, files: 0, prompts: 0, handwritten: true });
    });
    await test('panel first keeps one instruction and warns about separate clip numbering', async () => {
      await page.evaluate(() => qa.thread('a'));
      await fillPanel();
      await addNative();
      await expect({ sent: 0, files: 1, appended: 0, handwritten: true });
      assert.match(await page.locator('.vn-status').innerText(), /面板.*编号.*顺序/);
      assert.equal(await page.locator('#editor').innerText(), '手写内容。' + panelPrompt);
      await page.locator('#editor').press('Enter');
      await expect({ sent: 1, files: 1, prompts: 0 });
    });
    await test('mixed prompt checks ignore quoted defaults and respect user edits', async () => {
      await addNative();
      await page.evaluate((prompt) => { qa.input.textContent += '原文是「' + prompt + '」。'; }, panelPrompt);
      await page.locator('#editor').press('Enter');
      await expect({ sent: 1, prompts: 1, files: 1 });
      await fillPanel();
      await page.locator('#editor').press('Enter');
      await expect({ sent: 1, prompts: 1, files: 1 });
      await page.evaluate((prompt) => {
        qa.input.textContent = '手写内容。“' + PROMPT + '” ' + prompt + '我已标明顺序。';
      }, panelPrompt);
      await page.locator('#editor').press('Enter');
      await expect({ sent: 2, handwritten: true, files: 1 });
    });
    await test('mixed legacy instructions cannot carry a warning into another draft', async () => {
      await addNative();
      await page.evaluate(() => {
        qa.input.textContent = previousPrompt + previousPrompt.replace('本条录音', '面板录音');
      });
      await page.locator('#editor').press('Enter');
      await expect({ sent: 0, files: 1 });
      await page.evaluate(() => {
        qa.clips = [];
        qa.input.textContent = '手写内容。';
        qa.generation++;
        qa.thread('b');
      });
      assert.equal(await page.locator('.vn-status').isVisible(), false);
      await page.locator('#editor').press('Enter');
      await expect({ sent: 1, files: 0, handwritten: true, tracks: 0 });
    });
    await test('duplicate defaults from the same entry require a single unquoted instruction', async () => {
      for (const native of [false, true]) {
        if (native) await addNative();
        const prompt = native ? await page.evaluate(() => PROMPT) : panelPrompt;
        await page.evaluate((text) => {
          qa.input.textContent = '手写内容。' + text + ' 《示例》 ' + text;
        }, prompt);
        await page.locator('#editor').press('Enter');
        await expect({ sent: Number(native), handwritten: true });
        await page.evaluate((text) => {
          qa.input.textContent = '手写内容。' + text + ' 示例“' + text + '”';
        }, prompt);
        await page.locator('#editor').press('Enter');
        await expect({ sent: Number(native) + 1, handwritten: true });
        await page.evaluate(() => { qa.input.textContent = '手写内容。'; });
      }
    });
    for (const timing of [
      'during append', 'after remount', 'after a thread switch', 'with an old instruction',
      'after a thrown error', 'without a return value'
    ]) {
      await test('a pending desktop instruction needs its own echo ' + timing, async () => {
        await page.evaluate(([timing, panel]) => {
          qa.thread('a');
          const append = qa.opts.append;
          qa.writes = 0;
          qa.opts.append = (text, mode) => {
            qa.writes++;
            qa.arrive = () => append(text, mode);
            if (timing === 'during append') qa.input.textContent += panel;
            if (timing === 'after a thrown error') throw new Error('No receipt');
            if (timing === 'without a return value') return;
            if (timing === 'after a thread switch') {
              qa.earlier = qa.clips;
              qa.clips = [];
              qa.thread('b');
            }
            return true;
          };
          qa.refresh();
        }, [timing, panelPrompt]);
        await openPicker();
        await choice().first().click();
        await wait(() => !!qa.arrive);
        if (timing === 'after a thread switch') {
          await expect({ phase: 'idle', files: 0, sent: 0 });
          await page.evaluate(() => { qa.clips = qa.earlier; qa.thread('a'); });
        } else if (timing === 'after remount') {
          await page.evaluate(() => {
            window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
            window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
          });
        }
        const retry = page.getByRole('button', { name: '重试', exact: true });
        if (timing === 'after a thrown error' || timing === 'without a return value') {
          await retry.click();
          assert.equal(await page.evaluate(() => qa.writes), 1);
        }
        if (timing === 'with an old instruction') await page.evaluate(() => { qa.input.textContent += previousPrompt; });
        else if (timing !== 'during append') await fillPanel();
        await expect({ phase: 'recover', files: 1, prompts: 0, sent: 0 });
        await retry.click();
        await page.locator('#editor').press('Enter');
        await page.locator('#send').click();
        await expect({ phase: 'recover', files: 1, prompts: 0, sent: 0, handwritten: true });
        await page.evaluate(() => qa.arrive());
        await retry.click();
        await page.locator('#editor').press('Enter');
        await expect({ phase: 'idle', files: 1, prompts: 1, appended: 1, sent: 0 });
        assert.match(await page.locator('.vn-status').innerText(), /两条默认提示/);
        assert.equal(await page.evaluate(() => qa.writes), 1);
        await page.evaluate(() => { qa.input.textContent = '手写内容。先听输入框，再听面板。' + PROMPT; });
        await page.locator('#editor').press('Enter');
        await expect({ sent: 1, files: 1, tracks: 0 });
      });
    }
    await test('a rejected desktop instruction can reuse a later panel instruction', async () => {
      await page.evaluate(() => { qa.fault = 'append'; });
      await addNative();
      await fillPanel();
      await page.getByRole('button', { name: '重试', exact: true }).click();
      await expect({ phase: 'idle', files: 1, prompts: 0, appended: 0, sent: 0 });
      await page.locator('#editor').press('Enter');
      await expect({ sent: 1, files: 1, handwritten: true, tracks: 0 });
    });
    await test('empty audio with prefix is also an orphan', async () => {
      await live();
      await stop();
      await page.evaluate(() => {
        qa.clips.length = 0;
        qa.generation++;
        qa.refresh({});
      });
      await page.keyboard.press('Enter');
      await expect({ sent: 0 });
    });
    await test('a Chinese prefix or an earlier quote cannot hide an orphaned instruction', async () => {
      await openPicker();
      await choice().first().click();
      await wait(() => qa.clips.length === 1);
      await page.keyboard.press('Escape');
      await page.evaluate(() => {
        qa.input.textContent = '请用中文回答。' + PROMPT;
        qa.clips = [];
        qa.refresh();
      });
      await page.keyboard.press('Enter');
      await page.locator('#send').click();
      await expect({ prompts: 1, files: 0, sent: 0 });
      await page.evaluate(() => {
        qa.input.textContent = '原文是“' + PROMPT + '”。 ' + PROMPT;
        qa.input.focus();
      });
      await page.keyboard.press('Enter');
      await expect({ prompts: 2, sent: 0 });
      await page.evaluate(() => { qa.input.textContent = '请解释“' + PROMPT + '”的含义。'; });
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '0' });
    });
    await test('orphan protection survives temporary recorder unavailability', async () => {
      await page.evaluate(() => {
        qa.orphan();
        qa.refresh({ unavailable: true });
      });
      await page.keyboard.press('Enter');
      await page.locator('#send').click();
      await expect({ sent: 0, files: 0 });
      await page.evaluate(() => { qa.input.textContent = '只保留文字。'; });
      await page.locator('#send').click();
      await expect({ sent: 1, sentSizes: '0' });
    });

    await test('native dictation keeps working when the local recorder is idle', async () => {
      await addDictation();
      await page.locator('#mic2').click();
      assert.deepEqual(await page.evaluate(() => qa.prepared), ['mic', 'click']);
      await expect({ tracks: 0, live: 0 });
    });
    await test('input method composition and plain Shift Enter stay in the editor', async () => {
      await live();
      const passed = await page.evaluate(() => {
        const keys = [];
        qa.input.addEventListener('keydown', (ev) => keys.push(ev.key), true);
        const press = (flags) =>
          qa.input.dispatchEvent(
            new KeyboardEvent('keydown', {
              key: 'Enter',
              bubbles: true,
              cancelable: true,
              ...flags
            })
          );
        press({ isComposing: true });
        press({ shiftKey: true });
        press({ metaKey: true, shiftKey: true });
        return keys;
      });
      assert.deepEqual(passed, ['Enter', 'Enter']);
      await page.evaluate(() => { qa.opts.editor.view.composing = true; });
      await page.keyboard.press('Control+Enter');
      await expect({ live: 1, sent: 0 });
    });
    await test('a save waits for IME text and a held confirmation cannot send', async () => {
      await page.evaluate(() => {
        qa.waitSave = true;
        getSelection().collapse(qa.input, qa.input.childNodes.length);
        qa.input.addEventListener('keydown', (e) => {
          if (e.isComposing && e.key === 'Enter') e.preventDefault();
        });
      });
      await live();
      await click();
      await wait(() => !!qa.finish);
      const cdp = await page.context().newCDPSession(page);
      await cdp.send('Input.imeSetComposition', { text: 'xiugai', selectionStart: 6, selectionEnd: 6 });
      await page.evaluate(() => qa.finish());
      await wait(() => qa.prepared.length === 1);
      await expect({ sent: 0, appended: 0 });
      await page.keyboard.down('Enter');
      await cdp.send('Input.insertText', { text: '修改' });
      await phase('idle');
      assert.equal(await page.evaluate(() => qa.input.innerText === '手写内容。修改 ' + PROMPT), true);
      await page.keyboard.down('Enter');
      await page.keyboard.up('Enter');
      await expect({ files: 1, prompts: 1, sent: 0 });
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '1' });
    });
    await test(
      'draft preview plays ordered takes without creating a second reference',
      async () => {
        const sample = fs
          .readFileSync(path.join(market, 'tests', 'sample.webm'))
          .toString('base64');
        await page.evaluate((value) => {
          qa.sample = value;
          qa.recent[0].filter = { short_ms: 1180, removed_ms: 1510 };
          qa.clips = qa.recent
            .slice()
            .reverse()
            .map((it, i) => ({ fsPath: it.path, label: '录音 0' + (i + 1) + '.webm' }));
          qa.orphan();
        }, sample);
        await page.locator('.vn-mic').click({ button: 'right' });
        await play().first().waitFor();
        assert.equal(await choice().count(), 0);
        assert.equal(await play().count(), 2);
        assert.equal(await play().first().getAttribute('aria-label'), '试听 录音 01');
        assert.match(await picker().innerText(), /11 KB/);
        assert.match(await picker().innerText(), /短句.*1\.18 秒。\n改口可整句补录/);
        assert.ok(await picker().locator('.vn-info small + small').evaluate((note) => {
          const meta = note.previousElementSibling;
          return note.getBoundingClientRect().top >= meta.getBoundingClientRect().bottom;
        }), 'the filter warning must start below the size and duration');
        await play().first().click();
        await wait(() => qa.previewed === 1);
        await page.keyboard.press('Escape');
        await picker().waitFor({ state: 'hidden' });
        await expect({ sent: 0, files: 2, tracks: 0, prompts: 1 });
        await page.keyboard.press('Enter');
        await expect({ sent: 1, sentSizes: '2' });
      },
      true
    );
    await test('warning for uncertain filtering leaves Enter and attachments intact', async () => {
      await page.evaluate(() => {
        qa.filtered = { short_ms: 360, removed_ms: 360, uncertain_ms: 140 };
      });
      await live();
      await stop();
      assert.match(await page.locator('.vn-status').innerText(), /短句.*0\.36 秒.*补录.*不确定.*试听/);
      await expect({ files: 1, prompts: 1, live: 0, sent: 0 });
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '1' });
    });
    await test('a filtering notice is not shown in a different thread', async () => {
      await page.evaluate(() => {
        qa.thread('a');
        qa.filtered = { uncertain_ms: 560 };
      });
      await live();
      await stop();
      assert.match(await page.locator('.vn-status').innerText(), /不确定/);
      assert.doesNotMatch(await page.locator('.vn-status').innerText(), /短句|补录/);
      await page.evaluate(() => {
        qa.clips.length = 0;
        qa.input.textContent = '';
        qa.thread('b');
      });
      assert.equal(await page.locator('.vn-banner:not(.vn-picker)').isVisible(), false);
      await expect({ files: 0, prompts: 0 });
    });
    await test('removing the automatic instruction allows sending just handwritten text', async () => {
      await live();
      await stop();
      await page.evaluate(() => {
        qa.clips.length = 0;
        qa.input.textContent = '手写内容。';
        qa.refresh({});
      });
      await page.keyboard.press('Enter');
      await expect({ sent: 1, files: 0, handwritten: true, prompts: 0 });
    });
    await test('an orphaned prompt cannot be sent without its clips', async () => {
      await page.evaluate(() => qa.orphan());
      await page.keyboard.press('Enter');
      await page.locator('#send').click();
      await expect({ sent: 0, prompts: 1, tracks: 0, files: 0 });
    });
    await test(
      'restore two files by choice without recording or duplicating the prompt',
      async () => {
        await page.evaluate(() => qa.orphan());
        await openPicker();
        await choice().last().click();
        await wait(() => qa.clips.length === 1);
        await expect({ files: 1, prompts: 1, sent: 0 });
        await choice().first().click();
        await wait(() => qa.clips.length === 2);
        await picker().waitFor({ state: 'hidden' });
        await expect({ files: 2, prompts: 1, tracks: 0, unique: true, focus: 'editor', sent: 0 });
        assert.deepEqual(
          await page.evaluate(() => qa.clips.map((f) => f.path)),
          await page.evaluate(() => qa.recent.map((f) => f.path).reverse())
        );
        await page.keyboard.press('Enter');
        await expect({ sent: 1, sentSizes: '2' });
      },
      true
    );
    await test('pending recovery blocks Enter and click until the selected file is ready', async () => {
      await openPicker();
      await choice().first().click();
      await wait(() => qa.clips.length === 1);
      await page.evaluate(() => {
        qa.waitPrepare = true;
      });
      await choice().first().click();
      await wait(() => !!qa.finishPrepare);
      await page.keyboard.press('Enter');
      await page.locator('#send').click();
      await expect({ files: 1, sent: 0 });
      await page.evaluate(() => qa.finishPrepare());
      await wait(() => qa.clips.length === 2);
      await expect({ files: 2, prompts: 1, sent: 0 });
    });
    await test('late recovery response cannot append to a different draft', async () => {
      await openPicker();
      await page.evaluate(() => {
        qa.waitPrepare = true;
      });
      await choice().first().click();
      await wait(() => !!qa.finishPrepare);
      await page.evaluate(() => {
        qa.generation++;
        qa.refresh({ route: 'next' });
        qa.finishPrepare();
      });
      await picker().waitFor({ state: 'hidden' });
      await expect({ files: 0, prompts: 0, sent: 0, tracks: 0 });
    });
    await test('closing the recovery list cancels a delayed preview', async () => {
      await openPicker();
      await page.evaluate(() => {
        qa.waitPreview = true;
      });
      await play().first().click();
      await wait(() => !!qa.playNow);
      assert.equal(await picker().getByRole('button', { name: /^停止试听 / }).count(), 1);
      await picker().getByRole('button', { name: '关闭', exact: true }).click();
      await page.evaluate(() => qa.playNow());
      await picker().waitFor({ state: 'hidden' });
      await expect({ files: 0, prompts: 0, sent: 0, tracks: 0 });
    });
    await test('adding another file resets preview controls and releases playback', async () => {
      const sample = fs.readFileSync(path.join(market, 'tests', 'sample.webm')).toString('base64');
      await page.evaluate((value) => {
        qa.sample = value;
        const release = URL.revokeObjectURL;
        URL.revokeObjectURL = (url) => {
          qa.released = true;
          return release(url);
        };
      }, sample);
      await openPicker();
      await play().first().click();
      await wait(() => !!qa.previewed);
      await choice().last().click();
      await wait(() => qa.clips.length === 1);
      assert.equal(await play().first().textContent(), '试听');
      assert.equal(await page.evaluate(() => qa.released), true);
      await play().first().click();
      await wait(() => qa.previewed === 2);
      await page.keyboard.press('Escape');
      await picker().waitFor({ state: 'hidden' });
      await expect({ files: 1, sent: 0, tracks: 0 });
    });
    await test(
      'recovery picker fits a narrow screen',
      async () => {
        await openPicker();
        const bounds = await picker().boundingBox();
        assert(
          bounds.x >= 0 &&
            bounds.y >= 0 &&
            bounds.x + bounds.width <= 320 &&
            bounds.y + bounds.height <= 540,
          JSON.stringify(bounds)
        );
        await expect({ files: 0, prompts: 0, sent: 0, tracks: 0 });
      },
      true
    );
    await test('record button retries unsaved audio instead of dropping it', async () => {
      await page.evaluate(() => {
        qa.fault = 'save';
      });
      await live();
      await click();
      await phase('recover');
      await page.keyboard.press('Enter');
      await page.locator('#send').click();
      await expect({ tracks: 1, saved: 0, sent: 0 });
      await click();
      await phase('idle');
      await expect({ saved: 1, files: 1, tracks: 1, sent: 0, prompts: 1 });
    });
    await test('abandoning a failed capture explicitly allows a fresh recording', async () => {
      await page.evaluate(() => {
        qa.fault = 'save';
      });
      await live();
      await click();
      await page.getByRole('button', { name: '放弃本段', exact: true }).click();
      await expect({ phase: 'idle', tracks: 1, saved: 0, sent: 0 });
      await live();
      await stop();
      await expect({ tracks: 2, saved: 1, files: 1, sent: 0 });
    });
    await test('cleared prompt returns once when recording another segment', async () => {
      await live();
      await stop();
      await page.evaluate(() => {
        qa.input.textContent = '';
      });
      await live();
      await stop();
      await expect({ tracks: 2, saved: 2, files: 2, prompts: 1, sent: 0 });
    });
    await test('count after many clips is non-blocking and clears after removal', async () => {
      await page.evaluate(() => {
        for (let i = 0; i < 6; i++)
          qa.clips.push({
            ...qa.recent[0],
            path: '/tmp/Documents/Codex/语音提示/新对话/' + String(i).repeat(32) + '.webm'
          });
        qa.orphan();
      });
      await live();
      await stop();
      assert.match(await page.locator('.vn-count').innerText(), /共 7 段录音/);
      assert.equal(
        await page.locator('.vn-count').evaluate((el) => getComputedStyle(el).pointerEvents),
        'none'
      );
      await expect({ files: 7, prompts: 1, sent: 0 });
      await page.evaluate(() => {
        qa.clips.pop();
        qa.refresh({});
      });
      assert.equal(await page.locator('.vn-count').count(), 0);
    });
    await test('two ordered files, hand-written text, one prompt, Enter only', async () => {
      await live();
      await page.keyboard.press('Enter');
      await page.locator('#send').click();
      await expect({ live: 1, sent: 0, files: 0 });
      await stop();
      await expect({ live: 0, focus: 'editor', saved: 1, files: 1, prompts: 1, sent: 0 });
      await page.locator('#other').click();
      await live();
      await stop();
      await expect({
        focus: 'editor',
        live: 0,
        files: 2,
        saved: 2,
        prompts: 1,
        appended: 1,
        handwritten: true,
        sent: 0,
        unique: true,
        ordered: true
      });
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '2' });
    });
    await test('keyboard activation toggles recording, then refocuses the draft', async () => {
      await page.locator('.vn-mic').focus();
      await page.keyboard.press('Enter');
      await phase('live');
      await page.waitForTimeout(360);
      await expect({ focus: '', live: 1, sent: 0 });
      await page.keyboard.press('Enter');
      await phase('idle');
      await expect({ focus: 'editor', live: 0, saved: 1, files: 1, prompts: 1, sent: 0 });
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '1' });
    });
    // Repeated keyboard.down calls before keyup deliver native auto-repeat,
    // including after a button has returned focus to the editor.
    const repeatAfterRefocus = async (files) => {
      await wait(() => document.activeElement === qa.input);
      await expect({ phase: 'idle', live: 0, files, sent: 0 });
      await page.keyboard.down('Enter');
      await page.keyboard.down('Enter');
      await page.keyboard.up('Enter');
      await expect({ focus: 'editor', files, handwritten: true, prompts: files ? 1 : 0, sent: 0 });
      await page.keyboard.down('Enter');
      if (files) await page.keyboard.down('Enter');
      await page.keyboard.up('Enter');
      await expect({ sent: 1, sentSizes: String(files) });
    };
    await test('holding Enter to start recording never stops it on repeat', async () => {
      await page.keyboard.press('Tab');
      assert.ok(await page.locator('.vn-mic').evaluate((el) => document.activeElement === el));
      await page.keyboard.down('Enter');
      await phase('live');
      await page.waitForTimeout(360);
      await page.keyboard.down('Enter');
      await page.keyboard.down('Enter');
      await page.keyboard.up('Enter');
      await expect({ phase: 'live', tracks: 1, live: 1, saveCalls: 0, files: 0, sent: 0 });
      await page.keyboard.press('Enter');
      await phase('idle');
      await expect({ focus: 'editor', files: 1, prompts: 1, sent: 0 });
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '1' });
    });
    await test('holding Enter stays guarded if the host remounts the composer', async () => {
      await openPicker();
      await picker().getByRole('button', { name: '关闭', exact: true }).focus();
      await page.keyboard.down('Enter');
      await page.evaluate(() => {
        qa.refresh({ hostId: 'remote' });
        qa.refresh();
        qa.input.focus();
      });
      await repeatAfterRefocus(0);
    });
    await test('holding Enter on a control stays guarded across stale editor composition flags', async () => {
      await live();
      await page.locator('.vn-mic').focus();
      await page.evaluate(() => { qa.opts.editor.view.composing = true; });
      await page.keyboard.down('Enter');
      await phase('idle');
      await page.keyboard.down('Enter');
      await expect({ sent: 0 });
      await page.evaluate(() => { qa.opts.editor.view.composing = false; });
      await repeatAfterRefocus(1);
    });
    await test('a held newline cannot turn into a send after saving and releasing Shift', async () => {
      await page.evaluate(() => {
        qa.waitSave = true;
        qa.newlines = 0;
        qa.input.addEventListener('keydown', (e) => {
          if (e.shiftKey && e.key === 'Enter') qa.newlines++;
        });
      });
      await live();
      await click();
      await wait(() => !!qa.finish);
      await page.keyboard.down('Shift');
      await page.keyboard.down('Enter');
      await page.keyboard.down('Enter');
      await page.keyboard.up('Shift');
      assert.equal(await page.evaluate(() => qa.newlines), 2);
      await page.evaluate(() => qa.finish());
      await phase('idle');
      await repeatAfterRefocus(1);
    });
    await test('holding Enter to stop generation during a save cannot send the draft', async () => {
      await page.evaluate(() => { qa.waitSave = true; });
      await live();
      await click();
      await wait(() => !!qa.finish);
      await page.evaluate(() => {
        const button = qa.root.querySelector('#send');
        const submit = button.onclick;
        button.setAttribute('aria-label', '停止');
        button.onclick = () => {
          qa.stopped = true;
          button.setAttribute('aria-label', '发送');
          button.onclick = submit;
        };
        button.focus();
      });
      await page.keyboard.down('Enter');
      assert.equal(await page.evaluate(() => qa.stopped), true);
      await page.evaluate(() => qa.finish());
      await phase('idle');
      await repeatAfterRefocus(1);
    });
    for (const key of ['Shift+Enter', 'Space', 'pointer']) {
      await test('switching Stop to Send during a press ignores the release of ' + key, async () => {
        await openPicker();
        await choice().first().click();
        await wait(() => qa.clips.length === 1);
        await page.keyboard.press('Escape');
        const send = page.locator('#send');
        await send.evaluate((button) => {
          button.setAttribute('aria-label', '停止');
          const submit = button.onclick;
          button.onclick = () => {
            if (button.getAttribute('aria-label') === '停止') qa.stopped = true;
            else submit();
          };
        });
        await send.focus();
        if (key === 'pointer') {
          await send.hover();
          await page.mouse.down();
        } else if (key === 'Space') await page.keyboard.down('Space');
        else {
          await page.keyboard.down('Shift');
          await page.keyboard.down('Enter');
          assert.equal(await page.evaluate(() => qa.stopped), true);
        }
        await send.evaluate((button) => button.setAttribute('aria-label', '发送'));
        if (key === 'pointer') await page.mouse.up();
        else if (key === 'Space') await page.keyboard.up('Space');
        else {
          await page.keyboard.down('Enter');
          await page.keyboard.up('Shift');
          await page.keyboard.up('Enter');
        }
        await expect({ sent: 0, files: 1, prompts: 1 });
        if (key === 'pointer') await send.click();
        else await send.press(key);
        await expect({ sent: 1, sentSizes: '1' });
      });
    }
    await test('a pointer press during save cannot submit once the file arrives', async () => {
      await page.evaluate(() => { qa.waitSave = true; });
      await live();
      await click();
      await wait(() => !!qa.finish);
      const send = page.locator('#send');
      await send.hover();
      await page.mouse.down();
      await page.evaluate(() => qa.finish());
      await phase('idle');
      await page.mouse.up();
      await expect({ files: 1, sent: 0 });
      await send.click();
      await expect({ sent: 1, sentSizes: '1' });
    });
    await test('a second click after stopping cannot reopen the mic or resubmit a take', async () => {
      await page.evaluate(() => { qa.waitSave = true; });
      await live();
      await click();
      await wait(() => !!qa.finish);
      // Press on the button rim, outside its changing SVG icon.
      await page.locator('.vn-mic').hover({ position: { x: 3, y: 14 } });
      await page.mouse.down();
      await page.evaluate(() => qa.finish());
      await phase('idle');
      await page.mouse.up();
      await expect({ phase: 'idle', tracks: 1, files: 1, sent: 0 });
      const repeatClick = async (selector) => {
        await page.locator(selector).hover();
        await page.mouse.down({ clickCount: 2 });
        await page.mouse.up({ clickCount: 2 });
      };
      await repeatClick('.vn-mic');
      await expect({ phase: 'idle', tracks: 1, files: 1, sent: 0 });
      await page.locator('#send').click();
      await repeatClick('#send');
      await expect({ sent: 1, sentSizes: '1' });
    });
    for (const files of [1, 2]) {
      await test('holding Enter to stop requires a fresh press to send ' + files + ' clip(s)', async () => {
        if (files === 2) {
          await page.evaluate(() => qa.thread('a'));
          await openPicker();
          await fullSwitch().click();
          await page.keyboard.press('Escape');
          await live();
          await stop();
          await expect({ files: 1, sent: 0 });
        }
        await live();
        await page.locator('.vn-mic').focus();
        await page.keyboard.down('Enter');
        await phase('idle');
        await expect({ tracks: files, saved: files, ordered: true, unique: true, appended: 1 });
        assert.deepEqual(await page.evaluate(() => qa.recordingModes.map((m) => m.full)),
          Array(files).fill(files === 2));
        await repeatAfterRefocus(files);
      });
    }
    await test('holding Enter on retry never sends the saved draft', async () => {
      await page.evaluate(() => { qa.fault = 'save'; });
      await live();
      await click();
      await phase('recover');
      await page.getByRole('button', { name: '重试', exact: true }).focus();
      await page.keyboard.down('Enter');
      await phase('idle');
      await expect({ tracks: 1, saveCalls: 2, saved: 1, ordered: true });
      await repeatAfterRefocus(1);
    });
    for (const add of [true, false]) {
      await test('holding Enter on picker ' + (add ? 'add' : 'close') + ' never sends', async () => {
        await openPicker();
        const action = add ? choice().first() : picker().getByRole('button', { name: '关闭', exact: true });
        await action.focus();
        await page.keyboard.down('Enter');
        await repeatAfterRefocus(add ? 1 : 0);
        await expect({ tracks: 0, saved: 0 });
      });
    }
    await test('remove files and record again without duplicating the default prompt', async () => {
      await live();
      await stop();
      await page.evaluate(() => {
        qa.clips.length = 0;
        qa.generation++;
        qa.refresh({});
      });
      await live();
      await stop();
      await expect({ live: 0, saved: 2, files: 1, handwritten: true, prompts: 1, sent: 0 });
    });
    await test('no direct recording from a cloud or stale draft', async () => {
      await page.evaluate(() => qa.refresh({ cloud: true, hostId: 'remote' }));
      await expect({ mounts: 0, tracks: 0, files: 0, sent: 0 });
      await page.evaluate(() => {
        qa.refresh();
        // A stale click can reach a mounted button before the next layout effect.
        qa.opts.scope.value.kind = 'thread';
      });
      await click();
      await expect({ tracks: 0, files: 0, sent: 0 });
    });
    await test('home to thread: each of three sends gets only its own ordered recordings', async () => {
      const takes = [1, 2, 1];
      let saved = 0;
      for (const [turn, count] of takes.entries()) {
        if (turn) {
          // Host accepted Enter and cleared the draft. The second and third
          // turns share a route, a scope and a composer.
          await page.evaluate((firstReply) => {
            qa.input.textContent = '手写内容。';
            qa.clips = [];
            qa.generation++;
            if (firstReply) qa.thread('a');
            else qa.refresh();
          }, turn === 1);
        }
        await expect({ mounts: 1, phase: 'idle', files: 0, prompts: 0, tracks: saved, sent: turn });
        for (let i = 0; i < count; i++) {
          await live();
          await page.keyboard.press('Enter');
          await expect({ live: 1, sent: turn });
          await stop();
          saved++;
          await expect({
            sent: turn,
            files: i + 1,
            saved,
            prompts: 1,
            handwritten: true,
            live: 0,
            focus: 'editor'
          });
        }
        const { files, ids } = await page.evaluate(() => ({
          files: qa.clips,
          ids: qa.saved.slice(-qa.clips.length)
        }));
        assert.deepEqual(files.map((f) => f.label), ['录音 01.webm', '录音 02.webm'].slice(0, count));
        files.forEach((file, i) => {
          assert.equal(file.path, file.fsPath);
          assert(file.path.endsWith('/' + ids[i] + '.webm'));
        });
        await page.keyboard.press('Enter');
        await expect({ sent: turn + 1, sentSizes: takes.slice(0, turn + 1).join(',') });
      }
    });
    await test('opening an existing local thread mounts once and records on demand', async () => {
      await page.evaluate(() => {
        qa.controller.dispose();
        qa.thread('a');
        qa.refresh();
      });
      await expect({ mounts: 1, phase: 'idle', tracks: 0 });
      await live();
      await stop();
      await expect({ files: 1, ordered: true, prompts: 1, sent: 0, live: 0 });
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '1' });
    });
    await test('thread mounting excludes remote, side, unrelated and inconsistent editors', async () => {
      const mounts = await page.evaluate(() => {
        qa.thread('a');
        const cases = {
          cloud: { cloud: true },
          remote: { hostId: 'ssh' },
          work: { isWork: true },
          outside: { inThread: false },
          stale: { conversationId: 'b' },
          wrongRoute: { scope: { value: { ...qa.local('a'), routeConversationId: 'b' } } },
          missingRoute: { scope: { value: { ...qa.local('a'), routeConversationId: null } } },
          pending: {
            conversationId: null,
            scope: { value: { ...qa.local(null), clientThreadId: 'c' } }
          },
          side: { scope: { value: { ...qa.local('a'), placement: 'side' } } },
          chatgpt: { scope: { value: { ...qa.local('a'), kind: 'chatgpt' } } },
          task: { scope: { value: { kind: 'cloud', taskId: 'a' } } }
        };
        const invalid = qa.inspect().mounts === 1 ? [] : ['main thread unavailable'];
        for (const [name, changes] of Object.entries(cases)) {
          qa.refresh(changes);
          if (qa.inspect().mounts) invalid.push(name);
        }
        qa.root.dataset.composerPlacement = 'home';
        qa.refresh();
        if (qa.inspect().mounts) invalid.push('wrong DOM');
        // A side editor may be nested inside the main composer.
        qa.root.dataset.composerPlacement = 'thread';
        const nested = qa.input.parentNode;
        nested.dataset.codexComposerRoot = '';
        nested.dataset.composerPlacement = 'side';
        qa.refresh();
        if (qa.inspect().mounts) invalid.push('nested editor');
        return invalid;
      });
      assert.deepEqual(mounts, [], 'invalid recorder placement in ' + mounts.join(', '));
      await expect({ tracks: 0, sent: 0, files: 0 });
    });
    await test('main thread never uses a nested editor’s footer or blocks its Enter key', async () => {
      const borrowed = await page.evaluate(() => {
        qa.thread('a');
        const side = document.createElement('section');
        side.dataset.codexComposerRoot = '';
        side.dataset.composerPlacement = 'side';
        side.innerHTML = `
          <div data-composer-input><input id="side-input"></div>
          <div data-composer-trailing-controls><div class="FooterActions-side">
            <div><button id="side-send">Send</button></div>
          </div></div>`;
        qa.sideActions = [];
        side.querySelector('#side-input').onkeydown = (e) => qa.sideActions.push(e.key);
        side.querySelector('#side-send').onclick = () => qa.sideActions.push('click');
        qa.root.prepend(side);
        qa.refresh();
        return !!side.querySelector('.vn-mic');
      });
      assert.equal(borrowed, false, 'microphone moved into the nested composer');
      await expect({ mounts: 1 });
      await live();
      await page.locator('#side-input').press('Enter');
      await page.locator('#side-send').click();
      assert.deepEqual(await page.evaluate(() => qa.sideActions), ['Enter', 'click']);
      await expect({ live: 1, sent: 0 });
      await stop();
      await expect({ files: 1, live: 0, sent: 0 });
    });
    await test('thread stop-generation clicks and Enter pass while draft sends stay blocked', async () => {
      await page.evaluate(() => {
        qa.thread('a');
        qa.stops = 0;
        const send = qa.root.querySelector('#send');
        const submit = send.onclick;
        send.setAttribute('aria-label', '停止');
        send.onclick = () => {
          if (send.getAttribute('aria-label') === '停止') qa.stops++;
          else submit();
        };
      });
      await expect({ mounts: 1 });
      await live();
      const button = page.locator('#send');
      await button.click();
      await button.press('Enter');
      assert.equal(await page.evaluate(() => qa.stops), 2);
      await button.evaluate((el) => el.setAttribute('aria-label', '发送'));
      await button.click();
      await button.press('Enter');
      await page.locator('#editor').press('Enter');
      await expect({ live: 1, files: 0, sent: 0 });
      await stop();
      await button.click();
      await expect({ live: 0, files: 1, sentSizes: '1' });
    });
    await test('switching from a local thread to a remote host releases the microphone', async () => {
      await page.evaluate(() => qa.thread('a'));
      await expect({ mounts: 1 });
      await live();
      await page.evaluate(() => qa.refresh({ hostId: 'ssh' }));
      await expect({ mounts: 0, live: 0, files: 0, sent: 0, saveCalls: 0 });
    });
    await test('a reused scope cannot deliver an old save into a different thread', async () => {
      await page.evaluate(() => {
        qa.thread('a');
        qa.waitSave = true;
      });
      await expect({ mounts: 1 });
      await live();
      await click();
      await wait(() => !!qa.finish);
      await page.evaluate(() => {
        // The same editor and scope can be reused before route and target update.
        qa.opts.scope.value = qa.local('b');
        qa.opts.conversationId = 'b';
        qa.refresh();
        qa.finish();
      });
      await wait(() => qa.saved.length === 1);
      await expect({ phase: 'idle', live: 0, prompts: 0, files: 0, sent: 0 });
      assert.deepEqual(await page.evaluate(() => qa.prepared), []);
    });
    await test('switching local threads stops playback and closes the picker', async () => {
      await page.evaluate(() => {
        qa.thread('a');
        window.Audio = class {
          async play() {
            qa.playing = true;
          }
          pause() {
            qa.playing = false;
          }
          removeAttribute() {}
        };
      });
      await expect({ mounts: 1 });
      await openPicker();
      await play().first().click();
      await wait(() => qa.playing);
      await page.evaluate(() => qa.thread('b'));
      await picker().waitFor({ state: 'hidden' });
      assert.equal(await page.evaluate(() => qa.playing), false);
      await expect({ phase: 'idle', mounts: 1, prompts: 0, files: 0, sent: 0, tracks: 0 });
    });
    await test('saving blocks early submission without stealing a new input focus', async () => {
      await page.evaluate(() => {
        qa.waitSave = true;
      });
      await live();
      await click();
      await wait(() => !!qa.finish);
      await page.locator('.vn-mic').click({ force: true });
      await page.keyboard.press('Enter');
      await page.locator('#send').click();
      await expect({ phase: 'saving', live: 0, sent: 0, saveCalls: 1, files: 0 });
      await page.locator('#search').click();
      await page.evaluate(() => qa.finish());
      await phase('idle');
      await expect({ focus: 'search', files: 1, prompts: 1, sent: 0 });
    });
    await test('holding Enter across a save never sends without a fresh press', async () => {
      await page.evaluate(() => { qa.waitSave = true; });
      await live();
      await click();
      await wait(() => !!qa.finish);
      await page.keyboard.down('Enter');
      await page.evaluate(() => qa.finish());
      await phase('idle');
      await page.keyboard.down('Enter');
      await page.keyboard.up('Enter');
      await expect({ sent: 0, files: 1 });
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '1' });
    });
    await test('route change while saving never writes to the new draft', async () => {
      await page.evaluate(() => {
        qa.waitSave = true;
      });
      await live();
      await click();
      await wait(() => !!qa.finish);
      await page.evaluate(() => {
        qa.generation++;
        qa.input.textContent = '';
        qa.refresh({ route: 'new' });
        qa.finish();
      });
      await wait(() => qa.saved.length === 1);
      await expect({ phase: 'idle', live: 0, prompts: 0, files: 0, sent: 0 });
    });
    await test('permission denial and late microphone grant do not leak tracks', async () => {
      await page.evaluate(() => {
        qa.deny = true;
      });
      await click();
      await phase('idle');
      await expect({ tracks: 0, saved: 0, sent: 0 });
      await page.evaluate(() => {
        qa.deny = false;
        qa.waitPermission = true;
      });
      await click();
      await wait(() => !!qa.permit);
      await click();
      await page.evaluate(() => qa.permit());
      await wait(() => qa.tracks.length && qa.tracks.every((t) => t.readyState === 'ended'));
      await expect({ phase: 'idle', saved: 0, files: 0, sent: 0 });
    });
    await test(
      'transient footer remount keeps only one control',
      async () => {
        await live();
        await page.evaluate(() => {
          const row = qa.root.querySelector('[data-composer-trailing-controls]');
          // Replace with pristine host children, as the app does for layout changes.
          row.innerHTML =
            '<div class="FooterActions-test"><div><button id="send">Send</button></div></div>';
          for (let i = 0; i < 80; i++) qa.refresh({});
        });
        await page.waitForTimeout(140);
        await expect({ mounts: 1, phase: 'live' });
        await stop();
        await expect({ mounts: 1, files: 1, prompts: 1, live: 0, sent: 0 });
      },
      true
    );
    for (const initial of ['opening', 'live']) {
      for (const key of ['pointer', 'Space']) {
        await test('holding ' + key + ' during ' + initial + ' cannot stop a later take', async () => {
          if (initial === 'opening') {
            await page.evaluate(() => { qa.waitPermission = true; });
            await click();
            await wait(() => !!qa.permit);
          } else await live();
          const mic = page.locator('.vn-mic');
          await mic.focus();
          if (key === 'pointer') {
            await mic.hover();
            await page.mouse.down();
          } else await page.keyboard.down(key);
          await page.keyboard.press('Escape');
          await phase('idle');
          if (initial === 'opening') await page.evaluate(() => { qa.waitPermission = false; });
          await page.keyboard.press('Enter');
          await phase('live');
          await page.waitForTimeout(360);
          if (key === 'pointer') await page.mouse.up();
          else await page.keyboard.up(key);
          if (initial === 'opening') {
            await page.evaluate(() => qa.permit());
            await wait(() => qa.tracks.length === 2 && qa.inspect().live === 1);
          }
          await expect({ phase: 'live', live: 1, files: 0, sent: 0, saveCalls: 0 });
          await page.keyboard.press('Escape');
          await phase('idle');
          await expect({ live: 0, saveCalls: 0 });
        });
      }
    }
    await test('Escape cancels without saving, teardown releases microphone', async () => {
      await live();
      await page.keyboard.press('Escape');
      await expect({ phase: 'idle', live: 0, saved: 0, files: 0, sent: 0 });
      await live();
      await page.evaluate(() => qa.controller.dispose());
      await expect({ mounts: 0, live: 0, saved: 0, files: 0, sent: 0 });
    });
    for (const state of [
      'hidden',
      'inert',
      'aria-hidden',
      'invisible',
      'detached',
      'disabled',
      'removed-control'
    ]) {
      await test('microphone release when composer is ' + state, async () => {
        await live();
        await page.evaluate((value) => {
          if (value === 'detached') qa.root.remove();
          else if (value === 'aria-hidden') qa.root.setAttribute('aria-hidden', 'true');
          else if (value === 'invisible') qa.root.style.visibility = 'hidden';
          else if (value === 'disabled') qa.refresh({ unavailable: true });
          else if (value === 'removed-control')
            qa.root.querySelector('[data-composer-trailing-controls]').remove();
          else qa.root[value] = true;
        }, state);
        await page.waitForTimeout(950);
        await expect({ live: 0, sent: 0 });
      });
    }
    for (const fault of ['save', 'ack', 'prepare', 'add', 'append']) {
      await test(
        'retry without duplicate file or prompt after ' + fault + ' failure',
        async () => {
          await page.evaluate((value) => {
            qa.fault = value;
          }, fault);
          await live();
          await click();
          const retry = page.getByRole('button', { name: '重试', exact: true });
          await retry.waitFor();
          await expect({ sent: 0, tracks: 1, live: 0 });
          await retry.click();
          await phase('idle');
          await expect({
            tracks: 1,
            live: 0,
            saved: 1,
            files: 1,
            prompts: 1,
            appended: 1,
            focus: 'editor',
            ordered: true,
            sent: 0
          });
        },
        fault === 'save'
      );
    }
    await test('an attached recording needs an explicit choice if the instruction fails', async () => {
      await openPicker();
      await fullSwitch().click();
      await page.keyboard.press('Escape');
      await page.evaluate(() => { qa.fault = 'append'; });
      await live();
      await click();
      await phase('recover');
      await expect({ files: 1, prompts: 0, handwritten: true, sent: 0 });
      assert.match(await page.locator('.vn-status').innerText(), /附件.*提示词.*移除/);
      const keep = page.getByRole('button', { name: '保留附件', exact: true });
      await keep.evaluate((el) => el.click());
      await page.keyboard.press('Enter');
      await page.locator('#send').click();
      await expect({ phase: 'recover', files: 1, sent: 0 });
      await keep.click();
      await expect({ phase: 'idle', files: 1, prompts: 0, handwritten: true, sent: 0 });
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '1' });
    }, true);
    await test('removing a partially added recording keeps earlier attachments and text', async () => {
      await page.evaluate(() => {
        const form = document.createElement('form');
        qa.root.before(form);
        form.append(qa.root);
        qa.input.focus();
        qa.clips.push({ path: '/tmp/other.txt' });
        qa.fault = 'append';
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.id = 'remove';
        remove.onclick = () => {
          qa.clips.pop();
          qa.input.focus();
          qa.refresh();
        };
        qa.root.prepend(remove);
      });
      await live();
      await click();
      await phase('recover');
      await expect({ files: 2, prompts: 0, sent: 0 });
      await page.locator('#remove').focus();
      await page.keyboard.down('Enter');
      await page.keyboard.down('Enter');
      await page.keyboard.up('Enter');
      await expect({ phase: 'idle', files: 1, handwritten: true, saved: 1, prompts: 0, sent: 0 });
      assert.deepEqual(await page.evaluate(() => qa.clips), [{ path: '/tmp/other.txt' }]);
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '1' });
    });
    await test('restored audio with a failed instruction retries only the text', async () => {
      await page.evaluate(() => { qa.fault = 'append'; });
      await openPicker();
      await choice().first().click();
      await wait(() => qa.clips.length === 1);
      await page.keyboard.press('Escape');
      await page.locator('#editor').press('Enter');
      await page.locator('#send').click();
      await expect({ phase: 'recover', files: 1, tracks: 0, prompts: 0, sent: 0 });
      await page.getByRole('button', { name: '重试', exact: true }).click();
      await expect({ phase: 'idle', files: 1, prompts: 1, sent: 0, handwritten: true });
      assert.deepEqual(await page.evaluate(() => qa.prepared), ['a'.repeat(32)]);
      await page.keyboard.press('Enter');
      await expect({ sent: 1, sentSizes: '1' });
    });
    await test('a rejected attachment still offers to leave it out', async () => {
      await page.evaluate(() => { qa.fault = 'add'; });
      await live();
      await click();
      await phase('recover');
      await page.getByRole('button', { name: '暂不加入', exact: true }).click();
      await expect({ phase: 'idle', files: 0, saved: 1, prompts: 0, handwritten: true, sent: 0 });
    });
    for (const restore of [false, true]) {
      await test('a delayed ' + (restore ? 'restored' : 'recorded') + ' file still needs review', async () => {
        await page.evaluate(() => {
          qa.addCalls = 0;
          qa.opts.add = (files) => {
            ++qa.addCalls;
            qa.arrive = () => qa.clips.push(...files);
            return true;
          };
          qa.refresh();
        });
        if (restore) {
          await openPicker();
          await choice().first().click();
          await wait(() => !!qa.arrive);
          await choice().first().click();
          assert.equal(await page.evaluate(() => qa.addCalls), 1);
          await page.keyboard.press('Escape');
        } else {
          await live();
          await click();
          await phase('recover');
          await click();
          await phase('recover');
          assert.equal(await page.evaluate(() => qa.addCalls), 1);
          await page.locator('.vn-dismiss').click();
        }
        await expect({ phase: 'idle', files: 0, sent: 0 });
        await page.evaluate((refresh) => {
          qa.arrive();
          if (refresh) qa.refresh();
        }, restore);
        await page.locator('#editor').press('Enter');
        await page.locator('#send').click();
        await expect({ phase: 'recover', files: 1, prompts: 0, sent: 0, handwritten: true });
        await page.getByRole('button', { name: '重试', exact: true }).click();
        assert.equal(await page.evaluate(() => qa.addCalls), 1);
        await expect({ phase: 'idle', files: 1, prompts: 1, sent: 0 });
      });
    }
    await test('a missing save receipt does not imply the recording was discarded', async () => {
      await page.evaluate(() => { qa.fault = 'ack'; });
      await live();
      await click();
      await phase('recover');
      await page.getByRole('button', { name: '放弃本段', exact: true }).click();
      await expect({ phase: 'idle', files: 0, saved: 1, prompts: 0, sent: 0 });
      assert.match(await page.locator('.vn-status').innerText(), /本机录音/);
    });
    for (const beforeSave of [false, true]) {
      await test('removing a late attachment ' + (beforeSave ? 'before' : 'after') + ' the next save', async () => {
        await page.evaluate(() => {
          const add = qa.opts.add;
          qa.opts.add = (files) => {
            if (qa.arrive) return add(files);
            qa.arrive = () => qa.clips.push(...files);
            return true;
          };
          qa.refresh();
        });
        await openPicker();
        await choice().first().click();
        await wait(() => !!qa.arrive);
        await page.keyboard.press('Escape');
        await live();
        await page.evaluate(() => { qa.arrive(); qa.refresh(); });
        const remove = () => page.evaluate(() => { qa.clips.shift(); qa.refresh(); });
        if (beforeSave) await remove();
        await click();
        await page.waitForFunction((n) => qa.saved.length === 1 && qa.clips.length === n, beforeSave ? 1 : 2);
        if (!beforeSave) await remove();
        await expect({ phase: 'idle', files: 1, prompts: 1, ordered: true, sent: 0 });
        await openPicker();
        await choice().first().click();
        await expect({ files: 2, prompts: 1, unique: true, sent: 0 });
      });
    }
    await test('synchronous navigation when focusing cannot start a take for another draft', async () => {
      await page.evaluate(() => {
        qa.opts.editor.focus = () => qa.thread('different');
      });
      await click();
      await expect({ phase: 'idle', tracks: 0, files: 0, sent: 0 });
      assert.equal(await page.evaluate(() => qa.mediaOptions.length), 0);
    });
    await test('host navigation during attachment cannot write an instruction into another draft', async () => {
      await page.evaluate(() => {
        qa.opts.add = (files) => {
          qa.clips.push(...files);
          qa.input.textContent = '新草稿';
          qa.thread('different');
          return true;
        };
        qa.refresh();
      });
      await openPicker();
      await choice().first().click();
      await picker().waitFor({ state: 'hidden' });
      await expect({ phase: 'idle', prompts: 0, sent: 0 });
      assert.equal(await page.locator('#editor').innerText(), '新草稿');
    });
    await test('restored editor remembers the last enrolled profile across page hiding', async () => {
      await page.evaluate(() => { qa.profile = 'revision-1'; });
      await live();
      await page.evaluate(() => {
        window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
        qa.profile = false;
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
      });
      await click();
      await wait(() => qa.inspect().phase === 'idle');
      await expect({ live: 0, tracks: 1, sent: 0, saved: 0, files: 0 });
    });
    await test('voice profile removal between takes requires fresh consent', async () => {
      await page.evaluate(() => {
        qa.profile = 'revision-1';
      });
      await live();
      await stop();
      await page.evaluate(() => {
        qa.profile = false;
      });
      await click();
      await wait(() => qa.inspect().phase === 'idle' && qa.inspect().live === 0);
      await expect({ sent: 0, files: 1, saved: 1, saveCalls: 1 });
    });
    // The speaker service is simulated. Only the lengths of generated reference
    // clips enter the test trace; the synthetic mic still uses the real graph.
    const prefButton = (name) =>
      picker().getByRole('button', { name, exact: typeof name === 'string' });
    const voicePrep = async (settings = {}) => {
      await page.evaluate((config) => {
        const s = (qa.prefs = {
          reviews: 0,
          reads: 0,
          requests: 0,
          downloads: 0,
          forgot: [],
          enroll: [],
          uses: [],
          installed: true,
          ...config
        });
        qa.profile = s.initial || false;
        const state = () => ({
          installed: s.installed,
          enrolled: !!qa.profile,
          revision: qa.profile || ''
        });
        const originalMic = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
        navigator.mediaDevices.getUserMedia = (arg) => {
          ++s.requests;
          return originalMic(arg);
        };
        const connect = qa.opts.connect;
        qa.refresh({
          reviewCleanup: () => {
            ++s.reviews;
          },
          connect(api, check) {
            const existing = connect(api, check);
            return {
              ...existing,
              async save(data) {
                s.uses.push(data.profile);
                return existing.save(data);
              },
              async speakerState() {
                check();
                ++s.reads;
                if (s.holdRead)
                  await new Promise((resolve) => {
                    qa.resumeRead = resolve;
                  });
                check();
                return state();
              },
              async enroll(pcm) {
                check();
                s.enroll.push(atob(pcm).length / 32000);
                if (s.holdEnroll)
                  await new Promise((resolve) => {
                    qa.accept = resolve;
                  });
                check();
                if (s.registerError || qa.profile) throw new Error('声纹录入失败。');
                qa.profile = 'test-enrollment';
                return state();
              },
              async download() {
                check();
                ++s.downloads;
                s.installed = true;
                return state();
              },
              async forget(revision) {
                check();
                s.forgot.push(revision);
                if (qa.profile !== revision) throw new Error('声纹已更改。');
                qa.profile = false;
                return state();
              }
            };
          }
        });
      }, settings);
      await page.locator('.vn-mic').click({ button: 'right' });
      await prefButton('我的声音').waitFor();
    };
    const voiceSettings = async (settings) => {
      await voicePrep(settings);
      await prefButton('我的声音').click();
    };
    const recordProfile = () => prefButton('录入我的声纹');
    const beginProfile = async (settings) => {
      await voiceSettings(settings);
      await recordProfile().click();
      await phase('live');
    };
    const noVoiceDraft = async (n = 0) => {
      await expect({ sent: 0, prompts: 0, appended: 0, files: 0, saved: 0, saveCalls: 0, live: 0 });
      const result = await page.evaluate(() => [
        qa.input.innerText,
        qa.prepared.length,
        qa.prefs.enroll.length,
        qa.prefs.uses.length
      ]);
      assert.deepEqual(result, ['手写内容。', 0, n, 0]);
    };
    await test('Escape during keyboard recovery cancels a late attachment', async () => {
      await page.evaluate(() => { qa.waitPrepare = true; });
      await page.locator('.vn-mic').focus();
      await page.keyboard.press('Shift+F10');
      await choice().first().focus();
      await page.keyboard.press('Enter');
      await wait(() => !!qa.finishPrepare && !document.activeElement.closest('.vn-list'));
      await page.keyboard.press('Escape');
      await page.evaluate(() => qa.finishPrepare());
      await expect({ files: 0, prompts: 0, sent: 0, tracks: 0, focus: 'editor' });
      assert.equal(await picker().isVisible(), false);
    });
    await test('keyboard speaker confirmation keeps Escape inside the picker', async () => {
      await voiceSettings({ initial: 'test-enrollment' });
      await prefButton('清除声纹').focus();
      await page.keyboard.press('Enter');
      await prefButton('确认清除').waitFor();
      await page.keyboard.press('Escape');
      assert.equal(await picker().isVisible(), false);
      assert.deepEqual(await page.evaluate(() => qa.prefs.forgot), []);
      await expect({ focus: 'editor', sent: 0, tracks: 0 });
    });
    await test('recovery keeps current labels, totals and filtering warnings without a second read', async () => {
      await page.evaluate(() => {
        qa.clips = [{ fsPath: qa.recent[0].path, label: '录音 01.webm' }];
        qa.orphan();
        qa.recent[1].full = true;
        const clip = 'c'.repeat(32);
        const path = qa.recent[0].path.replace(qa.recent[0].clip, clip);
        qa.recent.push({ ...qa.recent[0], clip, path, when: qa.recent[1].when - 14000 });
      });
      await openPicker();
      await page.evaluate(() => { qa.waitList = true; });
      await choice().first().click();
      await wait(() => qa.clips.length === 2);
      assert.equal(await picker().locator('.vn-head strong').textContent(), '当前草稿 · 2 段');
      assert.match(await picker().innerText(), /4\.5 秒 · 11 KB · 音频约 46 token/);
      assert.match(await picker().locator('.vn-choice').nth(1).innerText(), /完整录音 · 未筛选声纹/);
      assert.equal(await play().nth(1).getAttribute('aria-label'), '试听 录音 02');
      assert.equal(await choice().count(), 1);
      assert.equal(await page.evaluate(() => !!qa.acceptList), false);
      await expect({ files: 2, prompts: 1, sent: 0, tracks: 0, focus: 'editor' });
    });
    await test('scripted clicks cannot play or attach a local recording', async () => {
      await openPicker();
      await play().first().evaluate((button) => button.click());
      await choice().first().evaluate((button) => button.click());
      assert.deepEqual(await page.evaluate(() => [qa.previewed || 0, qa.prepared.length]), [0, 0]);
      await expect({ files: 0, prompts: 0, sent: 0, tracks: 0 });
    });
    const fakePreview = () => page.evaluate(() => {
      window.Audio = class {
        async play() { qa.playing = true; }
        pause() { qa.playing = false; }
        removeAttribute() {}
      };
    });
    await test('disabling a composer stops its preview and closes its picker', async () => {
      await fakePreview();
      await openPicker();
      await play().first().click();
      await wait(() => qa.playing);
      await page.evaluate(() => qa.refresh({ unavailable: true }));
      assert.equal(await page.evaluate(() => qa.playing), false);
      assert.equal(await picker().isVisible(), false);
      await expect({ files: 0, prompts: 0, sent: 0, tracks: 0 });
    });
    await test('footer replacement reanchors the menu and preserves its current draft', async () => {
      await openPicker();
      await page.evaluate(() => {
        const f = document.querySelector('.FooterActions-test');
        const next = document.createElement('div');
        next.className = f.className;
        next.append(f.lastElementChild);
        f.replaceWith(next);
        qa.refresh();
      });
      assert.equal(await picker().isVisible(), true);
      assert.equal(await choice().count(), 2);
      await page.keyboard.press('Escape');
      assert.equal(await picker().isVisible(), false);
    });
    await test('hidden composer silences a still-open picker without a React refresh', async () => {
      await fakePreview();
      await openPicker();
      await play().first().click();
      await wait(() => qa.playing);
      await page.evaluate(async () => {
        qa.root.hidden = true;
        await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      });
      assert.equal(await page.evaluate(() => qa.playing), false);
      assert.equal(await picker().isVisible(), false);
    });
    await test('an inert or invisible ancestor silences the picker without layout changes', async () => {
      await fakePreview();
      for (const state of ['inert', 'invisible', 'footer']) {
        await openPicker();
        await play().first().click();
        await wait(() => qa.playing);
        await page.evaluate((state) => {
          const parent = qa.root.parentElement;
          if (state === 'footer') qa.root.querySelector('.FooterActions-test').style.visibility = 'hidden';
          else if (state === 'inert') parent.inert = true;
          else parent.style.visibility = 'hidden';
        }, state);
        assert.equal(await page.evaluate(() => qa.playing), false);
        assert.equal(await picker().isVisible(), false);
        await page.evaluate(() => {
          qa.root.querySelector('.FooterActions-test').style.visibility = '';
          qa.root.parentElement.inert = false;
          qa.root.parentElement.style.visibility = '';
        });
      }
    });
    await test('a second click landing on another recovery action does not select it', async () => {
      await openPicker();
      await choice().first().click();
      await wait(() => qa.clips.length === 1);
      // Model the second trusted press landing on the next row after reflow.
      const next = choice().first();
      await next.scrollIntoViewIfNeeded();
      const b = await next.boundingBox();
      await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2);
      await page.mouse.down({ clickCount: 2 });
      await page.mouse.up({ clickCount: 2 });
      await expect({ files: 1, prompts: 1, sent: 0, tracks: 0 });
      await next.click();
      await expect({ files: 2, prompts: 1, sent: 0, tracks: 0 });
    });
    await test('cleanup review needs a real click and never starts audio or approves the hook', async () => {
      await voicePrep();
      const review = prefButton('自动清理设置');
      await review.evaluate((b) => b.click());
      assert.equal(await page.evaluate(() => qa.prefs.reviews), 0);
      await review.click();
      await wait(() => qa.prefs.reviews === 1);
      assert.equal(await page.evaluate(() => qa.prefs.requests), 0);
      await noVoiceDraft();
    });
    await test(
      'speaker settings and a scripted click cannot open the mic',
      async () => {
        await voiceSettings();
        const record = recordProfile();
        await record.waitFor();
        await record.evaluate((b) => b.click());
        await page.waitForTimeout(175);
        assert.deepEqual(
          await page.evaluate(() => [qa.prefs.requests, qa.prefs.downloads, qa.prefs.forgot]),
          [0, 0, []]
        );
        await expect({ phase: 'idle', tracks: 0 });
        await noVoiceDraft();
      },
      true
    );
    await test('closing settings invalidates a pending speaker status response', async () => {
      await voiceSettings({ holdRead: true });
      await wait(() => !!qa.resumeRead);
      await page.keyboard.press('Escape');
      await page.evaluate(() => qa.resumeRead());
      await picker().waitFor({ state: 'hidden' });
      await expect({ phase: 'idle', tracks: 0 });
      await noVoiceDraft();
    });
    for (const leave of ['cancel', 'route', 'dispose']) {
      await test('late enrollment permission releases the device after ' + leave, async () => {
        await voiceSettings();
        await page.evaluate(() => {
          qa.waitPermission = true;
        });
        await recordProfile().click();
        await wait(() => !!qa.permit);
        if (leave === 'cancel') await page.keyboard.press('Escape');
        else if (leave === 'route')
          await page.evaluate(() => {
            qa.generation++;
            qa.refresh({ route: 'elsewhere' });
          });
        else await page.evaluate(() => qa.controller.dispose());
        await page.evaluate(() => qa.permit());
        await wait(() => qa.tracks.length === 1 && qa.tracks[0].readyState === 'ended');
        if (leave !== 'dispose') await expect({ phase: 'idle' });
        await noVoiceDraft();
      });
    }
    await test('denied enrollment leaves the draft intact without fallback recording', async () => {
      await voiceSettings();
      await page.evaluate(() => {
        qa.deny = true;
      });
      await recordProfile().click();
      await wait(() => qa.prefs.requests === 1 && qa.inspect().phase === 'idle');
      await expect({ tracks: 0 });
      await noVoiceDraft();
    });
    for (const event of ['Escape', 'route', 'disconnect', 'hidden', 'short-stop']) {
      await test('enrollment releases the mic without a file after ' + event, async () => {
        await beginProfile();
        await page.waitForTimeout(335);
        if (event === 'Escape') {
          await page.locator('#editor').focus();
          await page.keyboard.press('Enter');
          await page.locator('#send').click();
          await page.keyboard.press('Escape');
        }
        if (event === 'route')
          await page.evaluate(() => {
            qa.generation++;
            qa.refresh({ route: 'changed' });
          });
        if (event === 'disconnect')
          await page.evaluate(() => qa.tracks[0].dispatchEvent(new Event('ended')));
        if (event === 'hidden')
          await page.evaluate(() => {
            Object.defineProperty(document, 'hidden', { value: true, configurable: true });
            document.dispatchEvent(new Event('visibilitychange'));
          });
        if (event === 'short-stop') await click();
        await phase('idle');
        await expect({ tracks: 1 });
        await noVoiceDraft();
      });
    }
    await test('enrollment auto-stops and the next prompt uses the new voice profile', async () => {
      await beginProfile();
      await page.waitForFunction(
        () => qa.inspect().phase === 'idle' && qa.prefs.enroll.length,
        null,
        { timeout: 21500 }
      );
      await noVoiceDraft(1);
      const [seconds] = await page.evaluate(() => qa.prefs.enroll);
      assert(seconds >= 14.8 && seconds <= 15.5, 'unexpected duration ' + seconds);
      await live();
      await stop();
      await expect({ sent: 0, live: 0, saveCalls: 1, prompts: 1, files: 1, saved: 1, tracks: 2 });
      assert.deepEqual(await page.evaluate(() => qa.prefs.uses), ['test-enrollment']);
    });
    await test('install requires a trusted click and never opts in to a voice sample', async () => {
      await voiceSettings({ installed: false });
      const install = prefButton('安装声纹组件');
      await install.evaluate((button) => button.click());
      assert.equal(await page.evaluate(() => qa.prefs.downloads), 0);
      await install.click();
      await recordProfile().waitFor();
      assert.deepEqual(await page.evaluate(() => [qa.prefs.downloads, qa.prefs.requests]), [1, 0]);
      await noVoiceDraft();
    });
    await test('missing speaker component is repairable without changing the voiceprint', async () => {
      await voiceSettings({ installed: false, initial: 'saved-1' });
      const repair = prefButton('恢复声纹组件');
      assert.equal(await prefButton('清除声纹').count(), 0);
      await repair.evaluate((button) => button.click());
      assert.equal(await page.evaluate(() => qa.prefs.downloads), 0);
      await repair.click();
      await prefButton('清除声纹').waitFor();
      assert.deepEqual(
        await page.evaluate(() => [qa.profile, qa.prefs.downloads, qa.prefs.requests, qa.prefs.forgot]),
        ['saved-1', 1, 0, []]
      );
      await noVoiceDraft();
    });
    await test('a missing profile component cannot silently enable unfiltered recording', async () => {
      await page.evaluate(() => {
        const connect = qa.opts.connect;
        let missing = true;
        qa.refresh({
          connect(api, check) {
            return {
              ...connect(api, check),
              async profile() {
                if (!missing) return false;
                missing = false;
                throw Object.assign(new Error('缺少声纹组件'), { profileSeen: true });
              }
            };
          }
        });
      });
      for (let i = 0; i < 2; i++) {
        await click();
        await wait(() => qa.inspect().phase === 'idle');
        await expect({ live: 0, tracks: 0, sent: 0, saved: 0, files: 0 });
      }
    });
    await test('voice removal requires two trusted actions and uses the selected revision', async () => {
      await voiceSettings({ initial: 'saved-1' });
      await prefButton('清除声纹').click();
      const confirmForget = prefButton('确认清除');
      await confirmForget.evaluate((button) => button.click());
      assert.deepEqual(await page.evaluate(() => qa.prefs.forgot), []);
      await prefButton('取消').click();
      await prefButton('清除声纹').click();
      assert.deepEqual(await page.evaluate(() => qa.prefs.forgot), []);
      await confirmForget.click();
      await wait(() => qa.prefs.forgot.length === 1);
      assert.deepEqual(
        await page.evaluate(() => [qa.profile, qa.prefs.forgot, qa.prefs.requests]),
        [false, ['saved-1'], 0]
      );
      await noVoiceDraft();
    });
    await test('a replaced speaker profile cannot be erased by a stale confirmation', async () => {
      await voiceSettings({ initial: 'saved-1' });
      await prefButton('清除声纹').click();
      await page.evaluate(() => {
        qa.profile = 'saved-2';
      });
      await prefButton('确认清除').click();
      await prefButton('重新检查').waitFor();
      assert.equal(await page.evaluate(() => qa.profile), 'saved-2');
      await noVoiceDraft();
    });
    await test('late permission for cancelled enrollment cannot stop an ordinary take', async () => {
      await voiceSettings();
      await page.evaluate(() => {
        qa.waitPermission = true;
      });
      await recordProfile().click();
      await wait(() => !!qa.permit);
      await page.keyboard.press('Escape');
      await phase('idle');
      await page.evaluate(() => {
        qa.waitPermission = false;
      });
      await live();
      await page.evaluate(() => qa.permit());
      await wait(() => qa.tracks.length === 2 && qa.tracks[1].readyState === 'ended');
      await expect({ live: 1, saved: 0, prompts: 0 });
      await stop();
      await expect({ live: 0, saved: 1, files: 1, prompts: 1, sent: 0 });
      assert.deepEqual(await page.evaluate(() => qa.prefs.enroll), []);
    });
    // Deliver an extra synthetic block to the active audio processor. This exercises
    // the post-10-second boundary without sleeping through every negative case.
    const installSample = async () => {
      await page.evaluate(() => {
        const block = () => new Float32Array(11 * 16000).fill(0.1);
        const fallback = AudioContext.prototype.createScriptProcessor;
        AudioContext.prototype.createScriptProcessor = function (...args) {
          const node = fallback.apply(this, args);
          qa.feed = () => node.onaudioprocess({ inputBuffer: { getChannelData: block } });
          return node;
        };
        const NativeNode = window.AudioWorkletNode;
        if (!NativeNode) return;
        window.AudioWorkletNode = class extends NativeNode {
          constructor(...args) {
            super(...args);
            qa.feed = () =>
              this.port.dispatchEvent(
                new MessageEvent('message', {
                  data: block()
                })
              );
          }
        };
      });
    };
    const longSample = async (settings) => {
      await installSample();
      await beginProfile(settings);
      await page.evaluate(() => qa.feed());
      await page.waitForTimeout(190);
    };
    // Headless worklet fetches can bypass the page route. Load the same
    // processor from memory and assert the worklet actually ran.
    const useWorklet = (interrupt) => page.evaluate(({ source, interrupt }) => {
      const load = Worklet.prototype.addModule;
      Worklet.prototype.addModule = async function (name) {
        if (name !== '/assets/voice-notes-pcm-1.4.js') throw new Error('Unexpected processor');
        const url = URL.createObjectURL(new Blob([source], { type: 'text/javascript' }));
        try { await load.call(this, url); }
        finally { URL.revokeObjectURL(url); }
      };
      const NativeNode = window.AudioWorkletNode;
      window.AudioWorkletNode = class extends NativeNode {
        constructor(...args) {
          super(...args);
          const post = this.port.postMessage.bind(this.port);
          this.port.postMessage = (data) => {
            post(data);
            if (data !== 'stop') return;
            qa.stopping = true;
            if (interrupt === 'Escape')
              qa.input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
            if (interrupt === 'hide') {
              for (const value of [true, false]) {
                Object.defineProperty(document, 'hidden', { value, configurable: true });
                document.dispatchEvent(new Event('visibilitychange'));
              }
            }
          };
        }
      };
    }, { source: read('audio-processor.js'), interrupt });
    await test('a multichannel worklet take warns about the mono mix and keeps the recording', async () => {
      await useWorklet();
      await page.evaluate(() => {
        const settings = MediaStreamTrack.prototype.getSettings;
        MediaStreamTrack.prototype.getSettings = function () {
          return { ...settings.call(this), channelCount: 2 };
        };
      });
      await live();
      await stop();
      assert.equal(await page.evaluate(() => qa.stopping), true);
      await expect({ phase: 'idle', live: 0, files: 1, prompts: 1, sent: 0 });
      assert.match(await page.locator('.vn-status').innerText(), /多声道.*单声道.*试听/);
    });
    for (const event of ['Escape', 'hide']) {
      await test('speaker reference interrupted during worklet stop by ' + event, async () => {
        await useWorklet(event);
        await longSample();
        await stop();
        assert.equal(await page.evaluate(() => qa.stopping), true);
        await noVoiceDraft();
      });
    }
    for (const event of ['Escape', 'disconnect', 'hidden', 'route']) {
      await test('a usable long speaker reference is discarded after ' + event, async () => {
        await longSample();
        if (event === 'Escape') await page.keyboard.press('Escape');
        if (event === 'route')
          await page.evaluate(() => {
            qa.generation++;
            qa.refresh({ route: 'changed' });
          });
        if (event === 'disconnect')
          await page.evaluate(() => qa.tracks[0].dispatchEvent(new Event('ended')));
        if (event === 'hidden')
          await page.evaluate(() => {
            Object.defineProperty(document, 'hidden', { value: true, configurable: true });
            document.dispatchEvent(new Event('visibilitychange'));
          });
        await phase('idle');
        await noVoiceDraft();
      });
    }
    await test('manual stop after ten seconds never adds the voice reference to a draft', async () => {
      await longSample({ holdEnroll: true });
      await click();
      await wait(() => !!qa.accept);
      await page.keyboard.press('Enter');
      await page.locator('#send').click();
      await noVoiceDraft(1);
      await page.evaluate(() => qa.accept());
      await phase('idle');
      await noVoiceDraft(1);
      const [seconds] = await page.evaluate(() => qa.prefs.enroll);
      assert(seconds >= 11 && seconds < 15);
    });
    await test('failed enrollment cannot be retried as a normal audio attachment', async () => {
      await longSample({ registerError: true });
      await click();
      await phase('idle');
      await noVoiceDraft(1);
      await live();
      await stop();
      await expect({ files: 1, saved: 1, sent: 0, prompts: 1 });
      assert.deepEqual(await page.evaluate(() => qa.prefs.uses), [false]);
    });

    await test('new speaker status while entering setup invalidates stale UI', async () => {
      await voiceSettings();
      await page.evaluate(() => {
        qa.profile = 'parallel-instance';
      });
      await recordProfile().click();
      await page.waitForTimeout(320);
      await expect({ phase: 'idle', tracks: 0 });
      assert.equal(await page.evaluate(() => qa.prefs.requests), 0);
      await noVoiceDraft();
    });
    await test('late review data after the click cannot start a mic when hidden', async () => {
      await voiceSettings();
      await page.evaluate(() => {
        qa.prefs.holdRead = true;
      });
      await recordProfile().click();
      await wait(() => !!qa.resumeRead);
      await page.evaluate(() => {
        Object.defineProperty(document, 'hidden', { value: true, configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
        qa.resumeRead();
      });
      await phase('idle');
      assert.equal(await page.evaluate(() => qa.prefs.requests), 0);
      await noVoiceDraft();
    });
    await test('changed profile during active enrollment does not overwrite or attach reference', async () => {
      await longSample();
      await page.evaluate(() => {
        qa.profile = 'parallel-instance';
      });
      await click();
      await phase('idle');
      assert.equal(await page.evaluate(() => qa.profile), 'parallel-instance');
      await noVoiceDraft(1);
    });
    await test('pending attachment blocks review and settings actions', async () => {
      await voicePrep();
      await page.evaluate(() => {
        qa.waitPrepare = true;
      });
      await choice().first().click();
      await wait(() => !!qa.finishPrepare);
      await prefButton('自动清理设置').click();
      await prefButton('我的声音').click();
      await expect({ sent: 0, files: 0, tracks: 0 });
      assert.deepEqual(await page.evaluate(() => [qa.prefs.reviews, qa.prefs.reads]), [0, 0]);
      await page.evaluate(() => qa.finishPrepare());
      await wait(() => qa.clips.length === 1);
      await expect({ files: 1, sent: 0, tracks: 0 });
    });

    // Trusted key repeat can follow focus into the composer from outside.
    const restoreOne = async () => {
      await page.evaluate(() => { qa.recent.length = 1; });
      await openPicker();
      await choice().first().click();
      await wait(() => qa.inspect().files === 1 && qa.inspect().focus === 'editor');
    };
    for (const key of ['Enter', 'NumpadEnter']) {
      await test('held ' + key + ' from search cannot submit a voice draft', async () => {
        await restoreOne();
        await page.locator('#search').click();
        await page.keyboard.down(key);
        await page.locator('#editor').click();
        await page.keyboard.down(key);
        await page.keyboard.up(key);
        await expect({ sent: 0, files: 1, tracks: 0 });
        await page.keyboard.press(key);
        await expect({ sent: 1, sentSizes: '1' });
      });
    }
    for (const target of ['mic', 'send', 'context menu', 'IME']) {
      await test('Space repeat cannot activate a newly focused ' + target, async () => {
        if (target === 'send') await restoreOne();
        let cdp;
        if (target === 'IME') {
          await page.evaluate(() => {
            getSelection().collapse(qa.input, qa.input.childNodes.length);
            qa.input.addEventListener('keydown', (e) => {
              if (e.isComposing && e.code === 'Space') e.preventDefault();
            });
          });
          cdp = await page.context().newCDPSession(page);
          await cdp.send('Input.imeSetComposition', { text: 'xiugai', selectionStart: 6, selectionEnd: 6 });
        }
        await page.keyboard.down('Space');
        if (cdp) await cdp.send('Input.insertText', { text: '修改' });
        if (target === 'context menu' || cdp) await page.locator('.vn-mic').click({ button: 'right' });
        else await page.locator(target === 'send' ? '#send' : '.vn-mic').focus();
        await page.keyboard.down('Space');
        await page.keyboard.up('Space');
        await expect({ phase: 'idle', tracks: 0, sent: 0 });
        if (cdp) assert.equal(await page.locator('#editor').innerText(), '手写内容。修改');
        if (target === 'mic') {
          // Lose a keyup outside the composer, then repeat a new Space
          // into the very same button. An old press must not arm it.
          await page.keyboard.down('Space');
          await page.locator('#search').click();
          await page.keyboard.up('Space');
          await page.keyboard.down('Space');
          await page.locator('.vn-mic').click({ button: 'right' });
          await page.keyboard.down('Space');
          await page.keyboard.up('Space');
          await expect({ phase: 'idle', tracks: 0, sent: 0 });
        }
      });
    }
    await test('Space held on the same mic still starts once on release', async () => {
      await page.locator('.vn-mic').focus();
      await page.keyboard.down('Space');
      await page.keyboard.down('Space');
      await expect({ phase: 'idle', tracks: 0 });
      await page.keyboard.up('Space');
      await phase('live');
      await page.keyboard.press('Escape');
      await expect({ phase: 'idle', live: 0, tracks: 1, saveCalls: 0 });
    });
    const holdButton = async (button, key) => {
      await button.focus();
      if (key === 'pointer') {
        await button.hover();
        await page.mouse.down();
      } else await page.keyboard.down(key);
    };
    const releaseButton = (key) => key === 'pointer' ? page.mouse.up() : page.keyboard.up(key);
    for (const key of ['pointer', 'Space', 'Enter']) {
      await test('held generation Stop survives a recorder remount with ' + key, async () => {
        const send = page.locator('#send');
        await send.evaluate((el) => {
          const submit = el.onclick;
          el.setAttribute('aria-label', '停止');
          el.onclick = () => {
            if (el.getAttribute('aria-label') === '停止') qa.stopped = true;
            else submit();
          };
        });
        await holdButton(send, key);
        await page.evaluate(() => {
          qa.refresh({ hostId: 'remote' });
          if (qa.inspect().mounts) throw Error('expected a temporary unmount');
          qa.thread('next');
          qa.clips.push({ path: qa.recent[0].path, label: '录音 01.webm' });
          qa.orphan();
          document.querySelector('#send').setAttribute('aria-label', '发送');
        });
        if (key === 'Enter') {
          assert.equal(await page.evaluate(() => qa.stopped), true);
          await page.keyboard.down(key);
        }
        await releaseButton(key);
        await expect({ mounts: 1, files: 1, sent: 0 });
        await send.click();
        await expect({ sent: 1, sentSizes: '1' });
      });
    }
    for (const end of ['Escape', 'Enter']) {
      await test('old idle mouse press cannot reopen after ' + end, async () => {
        await holdButton(page.locator('.vn-mic'), 'pointer');
        await page.keyboard.press('Enter');
        await phase('live');
        await page.waitForTimeout(360);
        await page.keyboard.press(end);
        await phase('idle');
        await page.mouse.up();
        await expect({ phase: 'idle', tracks: 1, live: 0, files: end === 'Enter' ? 1 : 0, sent: 0 });
      });
    }
    const moveFooter = () => page.evaluate(() => {
      const mic = document.querySelector('.vn-mic');
      qa.root.querySelector('[data-composer-trailing-controls]').innerHTML =
        '<div class="FooterActions-test"><div><button id="send">Send</button></div></div>';
      qa.refresh();
      if (mic !== document.querySelector('.vn-mic')) throw Error('expected the original mic');
    });
    for (const key of ['pointer', 'Space']) {
      for (const event of ['first frame', 'footer move', 'disconnect']) {
        await test('held Cancel on ' + key + ' survives ' + event, async () => {
          await page.evaluate(() => { qa.waitPermission = true; });
          await click();
          await wait(() => !!qa.permit);
          await holdButton(page.locator('.vn-mic'), key);
          await page.evaluate(() => qa.permit());
          await phase('live');
          await page.waitForTimeout(360);
          if (event === 'footer move') await moveFooter();
          if (event === 'disconnect')
            await page.evaluate(() => qa.tracks[0].dispatchEvent(new Event('ended')));
          await releaseButton(key);
          await expect({ phase: 'idle', live: 0, files: 0, sent: 0, saveCalls: 0 });
        });
      }
    }
    await test('a Stop release still works over the original mic after the footer moves', async () => {
      await live();
      await page.locator('.vn-mic').hover();
      await page.mouse.down();
      await moveFooter();
      await page.mouse.up();
      await phase('idle');
      await expect({ files: 1, saved: 1, saveCalls: 1, tracks: 1, sent: 0 });
      await live();
      await holdButton(page.locator('.vn-mic'), 'Space');
      await moveFooter();
      await releaseButton('Space');
      await phase('idle');
      await expect({ files: 2, saved: 2, saveCalls: 2, tracks: 2, sent: 0 });
    });
    const delayOneAdd = () => page.evaluate(() => {
      const add = qa.opts.add;
      qa.opts.add = (files) => {
        if (qa.arrive) return add(files);
        const draft = qa.clips;
        qa.arrive = () => draft.push(...files);
        return true;
      };
      qa.refresh();
    });
    for (const first of [false, true]) {
      await test('cannot submit before restored clip ' + (first ? 1 : 2) + ' becomes visible', async () => {
        await openPicker();
        if (!first) {
          await choice().first().click();
          await wait(() => qa.clips.length === 1);
        }
        await delayOneAdd();
        await choice().first().click();
        await wait(() => !!qa.arrive);
        if (first) {
          await choice().last().click();
          await wait(() => qa.clips.length === 1);
          assert.doesNotMatch(await picker().innerText(), /关闭后回车/);
        }
        await page.keyboard.press('Escape');
        await page.locator('#editor').press('Enter');
        await page.locator('#send').click();
        await expect({ files: 1, prompts: 1, sent: 0 });
        await page.evaluate(() => { qa.arrive(); qa.refresh(); });
        await phase('recover');
        if (first) assert.match(await page.locator('.vn-status').innerText(), /核对附件顺序/);
        await page.getByRole('button', { name: '重试', exact: true }).click();
        await expect({ phase: 'idle', files: 2, prompts: 1, sent: 0 });
        if (first) {
          assert.match(await page.locator('.vn-status').innerText(), /核对附件顺序/);
          assert.deepEqual(await page.evaluate(() => qa.clips.map(f => f.label)), ['录音 02.webm', '录音 01.webm']);
        }
        await page.keyboard.press('Enter');
        await expect({ sent: 1, sentSizes: '2' });
      });
    }
    await test('explicitly skipping a pending clip keeps later arrivals subject to review', async () => {
      await delayOneAdd();
      await openPicker();
      await choice().first().click();
      await wait(() => !!qa.arrive);
      await page.keyboard.press('Escape');
      await page.locator('#editor').press('Enter');
      await expect({ phase: 'recover', files: 0, sent: 0 });
      await page.evaluate(() => {
        qa.refresh({ route: 'other-home', scope: { value: { kind: 'new', entrypoint: 'home' } } });
      });
      await expect({ phase: 'idle', files: 0, prompts: 0, sent: 0 });
      await page.evaluate(() => qa.refresh());
      await page.locator('#editor').press('Enter');
      await expect({ phase: 'recover', files: 0, sent: 0 });
      await page.getByRole('button', { name: '先不等这段', exact: true }).click();
      await page.keyboard.press('Enter');
      await expect({ phase: 'idle', sent: 1, sentSizes: '0', handwritten: true });
      await page.evaluate(() => { qa.arrive(); qa.refresh(); });
      await page.locator('#editor').press('Enter');
      await expect({ phase: 'recover', files: 1, prompts: 0, sent: 1 });
    });
    for (const key of ['Space', 'pointer']) {
      await test('a held attachment check cannot become Retry on ' + key, async () => {
        await delayOneAdd();
        await live();
        await click();
        await phase('recover');
        const check = page.getByRole('button', { name: '核对附件', exact: true }).last();
        await check.focus();
        if (key === 'pointer') {
          const r = await check.boundingBox();
          await page.mouse.move(r.x + 12, r.y + r.height / 2);
          await page.mouse.down();
        } else await page.keyboard.down(key);
        await page.evaluate(() => { qa.arrive(); qa.refresh(); });
        await releaseButton(key);
        await expect({ phase: 'recover', files: 1, prompts: 0, sent: 0 });
        await page.getByRole('button', { name: '重试', exact: true }).click();
        await expect({ phase: 'idle', files: 1, prompts: 1, sent: 0 });
      });
    }
    for (const fault of ['delayed', 'append']) {
      await test('return to an unresolved attachment after switching threads: ' + fault, async () => {
        await page.evaluate(() => qa.thread('a'));
        if (fault === 'delayed') await delayOneAdd();
        else await page.evaluate(() => { qa.fault = 'append'; });
        await live();
        await click();
        await phase('recover');
        await page.evaluate(() => {
          qa.firstDraft = qa.clips;
          qa.clips = [];
          qa.thread('b');
          qa.arrive?.();
        });
        await expect({ phase: 'idle', files: 0, prompts: 0, sent: 0 });
        await page.evaluate(() => { qa.clips = qa.firstDraft; qa.thread('a'); });
        await page.locator('#editor').press('Enter');
        await page.locator('#send').click();
        await expect({ phase: 'recover', files: 1, prompts: 0, sent: 0 });
        await page.getByRole('button', { name: '重试', exact: true }).click();
        await expect({ phase: 'idle', files: 1, prompts: 1, sent: 0, saveCalls: 1 });
      });
    }
    await test('missing library metadata cannot hide a draft attachment or imply a full total', async () => {
      await page.evaluate(() => {
        qa.clips = qa.recent.map((it, i) => ({ fsPath: it.path, label: '录音 0' + (i + 1) + '.webm' }));
        qa.orphan();
        qa.recent.shift();
      });
      await page.locator('.vn-mic').click({ button: 'right' });
      await play().first().waitFor();
      assert.equal(await picker().locator('.vn-head strong').innerText(), '当前草稿 · 2 段');
      assert.match(await picker().locator('.vn-choice').first().innerText(), /录音 01\n.*无法试听/);
      assert.doesNotMatch(await picker().innerText(), /音频约/);
      assert.equal(await play().count(), 1);
      assert.equal(await play().first().getAttribute('aria-label'), '试听 录音 02');
      await expect({ files: 2, sent: 0 });
      await play().first().focus();
      await page.evaluate(() => { qa.clips.pop(); qa.refresh(); });
      await expect({ focus: 'editor', files: 1, sent: 0 });
    });
    await test('preview decoder error is visible even before play rejects', async () => {
      await page.evaluate(() => {
        window.Audio = class {
          async play() { this.onerror(new Event('error')); throw Error('decoder'); }
          pause() {}
          removeAttribute() {}
        };
      });
      await openPicker();
      await play().first().click();
      assert.match(await picker().innerText(), /无法试听/);
      assert.equal(await play().count(), 2);
      await expect({ sent: 0, files: 0, tracks: 0 });
    });
    await test('keyboard menu opening cannot leave Enter on the microphone', async () => {
      await page.evaluate(() => { qa.recent[1].when = qa.recent[0].when; });
      await page.locator('.vn-mic').press('Shift+F10');
      await choice().first().waitFor();
      assert.notEqual(await choice().first().getAttribute('aria-label'), await choice().last().getAttribute('aria-label'));
      await page.keyboard.press('Enter');
      await expect({ phase: 'idle', sent: 0, tracks: 0 });
      assert.equal(await picker().evaluate((el) => el.contains(document.activeElement)), true);
    });
    await test('keyboard dismissal returns ordinary notices to the editor', async () => {
      await page.evaluate(() => qa.orphan());
      await page.keyboard.press('Enter');
      await page.locator('.vn-dismiss').press('Enter');
      await expect({ focus: 'editor', sent: 0, files: 0 });
    });

    const pendingChoice = async () => {
      await delayOneAdd();
      await openPicker();
      await choice().first().click();
      await wait(() => !!qa.arrive);
      await page.keyboard.press('Escape');
      await expect({ phase: 'idle', files: 0, sent: 0 });
    };
    await test('pending review on Space shows the same choices as Enter', async () => {
      await pendingChoice();
      const send = page.locator('#send');
      await send.press('Space');
      await expect({ phase: 'recover', files: 0, sent: 0 });
      assert.match(await page.locator('.vn-status').innerText(), /附件尚未确认/);
      await page.getByRole('button', { name: '先不等这段', exact: true }).press('Space');
      await send.press('Space');
      await expect({ phase: 'idle', sent: 1, sentSizes: '0', handwritten: true });
      await page.evaluate(() => { qa.arrive(); qa.refresh(); });
      await send.press('Space');
      await expect({ phase: 'recover', files: 1, sent: 1, prompts: 0 });
    });
    await test('pending review ignores an old Space pressed on generation Stop', async () => {
      await pendingChoice();
      const send = page.locator('#send');
      await send.evaluate((el) => el.setAttribute('aria-label', '停止'));
      await holdButton(send, 'Space');
      await send.evaluate((el) => el.setAttribute('aria-label', '发送'));
      await releaseButton('Space');
      await expect({ phase: 'idle', files: 0, sent: 0 });
      await send.press('Space');
      await expect({ phase: 'recover', files: 0, sent: 0 });
    });
    const returnBeforeFiles = async (record) => {
      await page.evaluate(() => { qa.thread('a'); qa.fault = 'append'; });
      if (record) {
        await live();
        await click();
      } else {
        await openPicker();
        await choice().first().click();
      }
      await phase('recover');
      await expect({ files: 1, prompts: 0, sent: 0 });
      await page.evaluate(() => {
        qa.earlier = qa.clips;
        qa.clips = [];
        qa.thread('b');
        qa.thread('a');
        qa.refresh();
      });
      await expect({ phase: 'idle', files: 0, prompts: 0, sent: 0 });
    };
    for (const record of [false, true]) {
      await test('pending review survives empty renders for a ' + (record ? 'new' : 'restored') + ' clip', async () => {
        await returnBeforeFiles(record);
        await page.evaluate(() => { qa.clips = qa.earlier; qa.refresh(); });
        await page.locator('#editor').press('Enter');
        await page.locator('#send').press('Space');
        await expect({ phase: 'recover', files: 1, prompts: 0, sent: 0 });
        await page.getByRole('button', { name: '重试', exact: true }).click();
        await expect({ phase: 'idle', files: 1, prompts: 1, appended: 1, sent: 0 });
        await page.keyboard.press('Enter');
        await expect({ sent: 1, sentSizes: '1' });
      });
    }
    await test('pending review for an absent file allows text and expires on the next turn', async () => {
      await returnBeforeFiles(false);
      await page.locator('#send').press('Space');
      await expect({ phase: 'idle', sent: 1, sentSizes: '0', handwritten: true });
      await page.evaluate(() => { qa.generation++; qa.refresh(); qa.clips = qa.earlier; qa.refresh(); });
      await expect({ phase: 'idle', files: 1, sent: 1 });
    });
    await test('pending review does not block manually restoring an absent file', async () => {
      await returnBeforeFiles(false);
      await openPicker();
      await choice().first().click();
      await wait(() => qa.inspect().prompts === 1);
      await page.keyboard.press('Escape');
      await page.evaluate(() => qa.refresh());
      await page.locator('#editor').press('Enter');
      await expect({ phase: 'idle', files: 1, prompts: 1, appended: 1, sent: 1 });
    });
    await test('pending review ends after removing the reappearing attachment', async () => {
      await returnBeforeFiles(false);
      await page.evaluate(() => { qa.clips = qa.earlier; qa.refresh(); });
      await expect({ phase: 'recover', files: 1, prompts: 0, sent: 0 });
      await page.evaluate(() => { qa.clips.length = 0; qa.refresh(); });
      await page.locator('#editor').press('Enter');
      await expect({ phase: 'idle', handwritten: true, sent: 1, sentSizes: '0' });
    });

    for (const key of ['pointer', 'Space']) {
      await test('held Cancel takes priority over the voiceprint time limit on ' + key, async () => {
        await installSample();
        await voiceSettings();
        await page.evaluate(() => { qa.waitPermission = true; });
        await recordProfile().click();
        await wait(() => !!qa.permit);
        await holdButton(page.locator('.vn-mic'), key);
        await page.evaluate(() => qa.permit());
        await phase('live');
        await page.evaluate(() => { qa.feed(); qa.feed(); });
        await phase('idle');
        await releaseButton(key);
        await expect({ phase: 'idle', tracks: 1 });
        await noVoiceDraft();
      });
      await test('a blocked Send cannot release into a text-only remount on ' + key, async () => {
        await page.evaluate(() => { qa.waitPermission = true; });
        await click();
        await wait(() => !!qa.permit);
        const send = page.locator('#send');
        await holdButton(send, key);
        await page.evaluate(() => {
          qa.refresh({ hostId: 'remote' });
          qa.input.textContent = '手写内容。下一份草稿';
          qa.thread('next');
        });
        await releaseButton(key);
        await expect({ phase: 'idle', files: 0, sent: 0, tracks: 0, handwritten: true });
        await send.click();
        await expect({ sent: 1, sentSizes: '0' });
      });
      await test('a blocked dictation press cannot activate on release after Escape on ' + key, async () => {
        await addDictation();
        await page.evaluate(() => { qa.waitPermission = true; });
        await click();
        await wait(() => !!qa.permit);
        const native = page.locator('#mic2');
        await holdButton(native, key);
        await page.keyboard.press('Escape');
        await releaseButton(key);
        await expect({ phase: 'idle', sent: 0, tracks: 0 });
        assert.deepEqual(await page.evaluate(() => qa.prepared), []);
        await native.click();
        assert.deepEqual(await page.evaluate(() => qa.prepared), ['mic', 'click']);
      });
    }
    for (const key of ['Enter', 'NumpadEnter']) {
      await test('an outside repeat cannot send a panel draft or trigger dictation on ' + key, async () => {
        await addDictation();
        const source = fs.readFileSync(path.join(market, 'plugins/voice-notes/ui/panel.js'), 'utf8');
        const panel = source.match(/const\s+PROMPT\s*=\s*'([^']+)'/)[1];
        await page.evaluate((text) => { qa.input.textContent += text; }, panel);
        await page.locator('#search').focus();
        await page.keyboard.down(key);
        await page.locator('#editor').focus();
        await page.keyboard.down(key);
        await page.locator('#mic2').focus();
        await page.keyboard.down(key);
        await page.keyboard.up(key);
        await expect({ phase: 'idle', sent: 0, files: 0, tracks: 0 });
        assert.deepEqual(await page.evaluate(() => qa.prepared), []);
        await page.locator('#editor').press(key);
        await expect({ sent: 1, sentSizes: '0' });
      });
    }
    for (const open of ['ContextMenu', 'right click']) {
      await test('opening with ' + open + ' keeps Enter off the mic during recovery', async () => {
        await page.evaluate(() => { qa.waitPrepare = true; });
        const mic = page.locator('.vn-mic');
        await mic.focus();
        if (open === 'ContextMenu') await page.keyboard.press(open);
        else await mic.click({ button: 'right' });
        await choice().first().click();
        await wait(() => !!qa.finishPrepare);
        await page.keyboard.press('Enter');
        await expect({ phase: 'idle', tracks: 0, files: 0, sent: 0 });
        assert.equal(await page.evaluate(() => qa.mediaOptions.length), 0);
        await page.evaluate(() => qa.finishPrepare());
        await wait(() => qa.clips.length === 1);
        await expect({ phase: 'idle', files: 1, prompts: 1, sent: 0 });
      });
    }
    await test('Escape still cancels keyboard recording after footer replacement', async () => {
      await page.locator('.vn-mic').press('Enter');
      await phase('live');
      await moveFooter();
      await page.keyboard.press('Escape');
      await expect({ phase: 'idle', tracks: 1, live: 0, saveCalls: 0, sent: 0 });
    });
    for (const action of ['add', 'delayed add', 'append']) {
      await test('an interrupted ' + action + ' still requires review on returning to the original thread', async () => {
        await page.evaluate((action) => {
          qa.thread('a');
          const leave = () => {
            qa.earlier = qa.clips;
            qa.clips = [];
            qa.thread('b');
          };
          if (action === 'append') qa.opts.append = () => { leave(); return false; };
          else qa.opts.add = (files) => {
            if (action === 'add') qa.clips.push(...files);
            else qa.arrive = () => qa.earlier.push(...files);
            leave();
            return true;
          };
          qa.refresh();
        }, action);
        await openPicker();
        await choice().first().click();
        await wait(() => qa.opts.conversationId === 'b');
        await expect({ phase: 'idle', files: 0, prompts: 0, sent: 0, tracks: 0 });
        await page.evaluate(() => {
          qa.arrive?.();
          qa.clips = qa.earlier;
          qa.opts.append = (text) => { qa.input.textContent += text; qa.appendCount++; return true; };
          qa.thread('a');
        });
        await page.locator('#editor').press('Enter');
        await expect({ phase: 'recover', files: 1, prompts: 0, sent: 0, handwritten: true });
        await page.getByRole('button', { name: '重试', exact: true }).click();
        await expect({ phase: 'idle', files: 1, prompts: 1, appended: 1, sent: 0 });
        assert.equal(await page.evaluate(() => qa.prepared.length), 1);
      });
    }
    for (const warning of ['duration', 'no signal', 'short phrase']) {
      await test('rejoining a pending review preserves the ' + warning + ' notice', async () => {
        await page.evaluate((kind) => {
          const item = qa.recent[0];
          item.full = kind !== 'short phrase';
          if (kind === 'no signal') item.wave = Array(56).fill(0);
          if (kind === 'short phrase') item.filter = { short_ms: 380 };
        }, warning);
        await returnBeforeFiles(false);
        await page.evaluate(() => { qa.clips = qa.earlier; qa.refresh(); });
        await page.getByRole('button', { name: '重试', exact: true }).click();
        await expect({ phase: 'idle', files: 1, prompts: 1, sent: 0, tracks: 0 });
        assert.match(await page.locator('.vn-status').innerText(),
          warning === 'duration' ? /完整录音.*2\.3 秒/ : warning === 'no signal' ? /没有信号/ : /0\.38 秒/);
      });
    }

    await test('a replacement editor shares a pending check only within its own thread draft', async () => {
      await page.evaluate(() => qa.thread('a'));
      await pendingChoice();
      await page.evaluate(() => {
        qa.previous = qa.opts.editor;
        qa.opts.editor = { ...qa.previous };
        qa.refresh();
        qa.arrive();
        qa.refresh();
      });
      await page.locator('#editor').press('Enter');
      await expect({ phase: 'recover', files: 1, sent: 0 });
      await page.evaluate(() => {
        qa.clips.length = 0;
        qa.refresh();
        qa.opts.editor = qa.previous;
        qa.refresh();
      });
      await page.locator('#editor').press('Enter');
      await expect({ phase: 'idle', files: 0, sent: 1, sentSizes: '0' });
    });
    await test('a returning clip keeps its own number while another is restored first', async () => {
      await returnBeforeFiles(false);
      await openPicker();
      await choice().last().click();
      await wait(() => qa.clips.length === 1);
      await page.evaluate(() => { qa.clips.push(...qa.earlier); qa.refresh(); });
      await expect({ phase: 'recover', files: 2, unique: true, sent: 0 });
      assert.deepEqual(await page.evaluate(() => qa.clips.map(f => f.label)), ['录音 02.webm', '录音 01.webm']);
      assert.match(await page.locator('.vn-status').innerText(), /核对附件顺序/);
    });
    await test('restoring the last choice still warns when the host prepends the file', async () => {
      await page.evaluate(() => {
        qa.opts.add = (files) => { qa.clips.unshift(...files); return true; };
        qa.refresh();
      });
      await openPicker();
      await choice().first().click();
      await choice().first().click();
      await picker().waitFor({ state: 'hidden' });
      await expect({ phase: 'idle', files: 2, prompts: 1, sent: 0 });
      assert.match(await page.locator('.vn-status').innerText(), /核对附件顺序/);
    });
    await test('adding a clip waits for the editor to commit its compositionend text', async () => {
      await page.evaluate(() => {
        qa.waitPrepare = true;
        qa.model = qa.input.innerText;
        qa.input.addEventListener('compositionend', () => { qa.model = qa.input.innerText; });
        qa.opts.editor.getText = () => qa.model;
        const append = qa.opts.append;
        qa.opts.append = (text, mode) => {
          qa.input.textContent = qa.model;
          const result = append(text, mode);
          qa.model = qa.input.textContent;
          return result;
        };
        qa.refresh();
      });
      await openPicker();
      await choice().first().click();
      await wait(() => !!qa.finishPrepare);
      await page.evaluate(() => {
        qa.input.focus();
        getSelection().collapse(qa.input, qa.input.childNodes.length);
      });
      const cdp = await page.context().newCDPSession(page);
      await cdp.send('Input.imeSetComposition', { text: 'xiugai', selectionStart: 6, selectionEnd: 6 });
      await page.evaluate(() => qa.finishPrepare());
      await wait(() => qa.prepared.length === 1);
      await expect({ files: 0, prompts: 0, sent: 0 });
      await cdp.send('Input.insertText', { text: '修改' });
      await wait(() => qa.clips.length === 1);
      assert.equal(await page.evaluate(() => qa.input.innerText === '手写内容。修改 ' + PROMPT), true);
      await expect({ files: 1, prompts: 1, sent: 0 });
    });
    for (const target of ['editor', 'search']) {
      await test('a delayed attachment preserves active typing in the composer ' + target, async () => {
        await page.evaluate(() => {
          qa.waitPrepare = true;
          qa.clips.push({ path: qa.recent[0].path, label: '录音 01.webm' });
          qa.root.prepend(document.querySelector('#search'));
          qa.opts.editor.focus = () => {
            qa.input.focus();
            getSelection().collapse(qa.input, qa.input.childNodes.length);
          };
          qa.refresh();
        });
        await openPicker();
        await choice().first().click();
        await wait(() => !!qa.finishPrepare);
        await page.locator('#' + target).focus();
        if (target === 'editor') await page.evaluate(() => getSelection().collapse(qa.input.firstChild, 2));
        await page.keyboard.insertText('中');
        await page.evaluate(() => qa.finishPrepare());
        await wait(() => qa.clips.length === 2);
        await page.keyboard.insertText('间');
        await expect({ focus: target, files: 2, sent: 0, appended: 0 });
        if (target === 'editor') assert.equal(await page.locator('#editor').innerText(), '手写中间内容。');
        else assert.equal(await page.locator('#search').inputValue(), '中间');
      });
    }
    for (const key of ['pointer', 'Space']) {
      await test('a panel instruction arriving during a held Send needs a new press on ' + key, async () => {
        const send = page.locator('#send');
        await holdButton(send, key);
        const source = fs.readFileSync(path.join(market, 'plugins/voice-notes/ui/panel.js'), 'utf8');
        const panel = source.match(/const\s+PROMPT\s*=\s*'([^']+)'/)[1];
        await page.evaluate((text) => { qa.input.textContent += text; }, panel);
        await releaseButton(key);
        await expect({ phase: 'idle', sent: 0, files: 0, tracks: 0 });
        await send.click();
        await expect({ sent: 1, sentSizes: '0' });
      });
    }
    await test('opening the recording menu invalidates an earlier mouse press on the mic', async () => {
      await holdButton(page.locator('.vn-mic'), 'pointer');
      await page.keyboard.press('Shift+F10');
      await choice().first().waitFor();
      await page.mouse.up();
      await expect({ phase: 'idle', sent: 0, tracks: 0 });
      assert.equal(await page.evaluate(() => qa.mediaOptions.length), 0);
    });

    await test('undated library entries still have distinct accessible actions', async () => {
      await page.evaluate(() => { delete qa.recent[0].when; qa.recent[1].when = null; });
      await page.locator('.vn-mic').click({ button: 'right' });
      await wait(() => !document.querySelector('.vn-note').textContent.includes('正在查看'));
      assert.equal(await choice().count(), 2);
      assert.match(await choice().first().getAttribute('aria-label'), /时间未知.*第 1 段/);
      assert.match(await play().last().getAttribute('aria-label'), /时间未知.*第 2 段/);
      await choice().last().click();
      await expect({ phase: 'idle', files: 1, prompts: 1, tracks: 0, sent: 0 });
      assert.deepEqual(await page.evaluate(() => qa.prepared), ['b'.repeat(32)]);
    });
    for (const key of ['Space', 'Enter']) {
      await test('repeated ' + key + ' cannot follow focus into native dictation', async () => {
        await addDictation();
        await restoreOne();
        await page.locator('#search').focus();
        await page.keyboard.down(key);
        await page.locator('#mic2').focus();
        await page.keyboard.down(key);
        await page.keyboard.up(key);
        assert.deepEqual(await page.evaluate(() => qa.prepared), ['a'.repeat(32)]);
        await page.keyboard.press(key);
        assert.deepEqual(await page.evaluate(() => qa.prepared), ['a'.repeat(32), 'click']);
      });
    }

    await test('release on Cancel wins over a disconnect before the click', async () => {
      await page.evaluate(() => { qa.waitPermission = true; });
      await click();
      await wait(() => !!qa.permit);
      await holdButton(page.locator('.vn-mic'), 'pointer');
      await page.evaluate(() => qa.permit());
      await phase('live');
      await page.waitForTimeout(360);
      await page.evaluate(() => {
        document.addEventListener('pointerup', () => qa.tracks[0].dispatchEvent(new Event('ended')),
          { once: true });
      });
      await page.mouse.up();
      await phase('idle');
      await expect({ live: 0, files: 0, sent: 0, saveCalls: 0 });
    });
    await test('microphone acquisition errors leave a usable local message and a fresh retry', async () => {
      await page.evaluate(() => {
        navigator.mediaDevices.getUserMedia = async () => {
          throw qa.problem && new DOMException('Device failed', qa.problem);
        };
      });
      for (const problem of ['AbortError', 'SecurityError', 'NotSupportedError', 'OverconstrainedError', null]) {
        await page.evaluate((value) => { qa.problem = value; }, problem);
        await click();
        await phase('idle');
        assert.match(await page.locator('.vn-status').innerText(), /麦克风|录音/);
        await expect({ files: 0, tracks: 0, sent: 0 });
      }
    });
    await test('stale composition flags cannot trap Escape on recording controls', async () => {
      await page.evaluate(() => { qa.opts.editor.view.composing = true; });
      await page.locator('.vn-mic').press('Shift+F10');
      await choice().first().waitFor();
      await page.keyboard.press('Escape');
      assert.equal(await picker().isVisible(), false);
      await page.locator('.vn-mic').press('Enter');
      await phase('live');
      await page.keyboard.press('Escape');
      await expect({ phase: 'idle', live: 0, saveCalls: 0, sent: 0 });
    });
    await test('a keyboard recording has a visible focus ring on a light background', async () => {
      await page.emulateMedia({ reducedMotion: 'reduce' });
      await page.evaluate(() => { document.body.style.backgroundColor = 'white'; });
      await page.keyboard.press('Tab');
      await page.keyboard.press('Enter');
      await phase('live');
      const visible = await page.locator('.vn-mic').evaluate((el) => el.matches(':focus-visible') &&
        getComputedStyle(el).outlineColor !== getComputedStyle(document.body).backgroundColor);
      assert.ok(visible);
      await page.keyboard.press('Escape');
      await expect({ phase: 'idle', live: 0, saveCalls: 0, sent: 0 });
    });

    for (const key of ['pointer', 'Space']) {
      await test('a second press from outside cannot stop a reanchored take on ' + key, async () => {
        await live();
        const mic = page.locator('.vn-mic');
        await holdButton(mic, key);
        if (key === 'pointer') await page.locator('#search').hover();
        else await page.mouse.click(10, 260);
        await releaseButton(key);
        await expect({ phase: 'live', files: 0 });
        if (key === 'pointer') await page.mouse.down();
        else await page.keyboard.down('Space');
        await moveFooter();
        if (key === 'pointer') await mic.hover();
        else {
          await mic.focus();
          await page.keyboard.down('Space');
        }
        await releaseButton(key);
        await expect({ phase: 'live', live: 1, files: 0, saveCalls: 0, sent: 0 });
        await mic.press('Escape');
      });
    }
    await test('a release on Stop survives a footer replacement before the Space click', async () => {
      await live();
      await holdButton(page.locator('.vn-mic'), 'Space');
      await page.evaluate(() => {
        document.addEventListener('keyup', () => {
          qa.root.querySelector('[data-composer-trailing-controls]').innerHTML =
            '<div class="FooterActions-test"><div><button id="send">Send</button></div></div>';
          qa.refresh();
        }, { once: true });
      });
      await releaseButton('Space');
      await phase('idle');
      await expect({ files: 1, prompts: 1, saveCalls: 1, live: 0, sent: 0 });
    });
    for (const fault of ['queued attachment', 'delayed instruction']) {
      await test('the original draft needs confirmation after a ' + fault, async () => {
        await page.evaluate((fault) => {
          qa.recent.length = 1;
          const { add, append } = qa.opts;
          if (fault === 'queued attachment') qa.opts.add = (files) => {
            qa.arrive = () => { add(files); qa.refresh(); };
            throw Error('No receipt');
          };
          else qa.opts.append = (text, mode) => {
            qa.arrive = () => { append(text, mode); qa.refresh(); };
            return true;
          };
          qa.refresh();
        }, fault);
        await openPicker();
        await choice().first().click();
        await wait(() => !!qa.arrive);
        if (await picker().isVisible()) await page.keyboard.press('Escape');
        if (fault === 'queued attachment') await page.evaluate(() => qa.arrive());
        await page.locator('#editor').press('Enter');
        await expect({ phase: 'recover', files: 1, prompts: 0, sent: 0 });
        if (fault === 'delayed instruction') await page.evaluate(() => qa.arrive());
        await page.getByRole('button', { name: '重试', exact: true }).click();
        await expect({ phase: 'idle', files: 1, prompts: 1, appended: 1, sent: 0 });
        assert.equal(await page.evaluate(() => qa.prepared.length), 1);
      });
    }
    for (const correct of [false, true]) {
      await test('an IME commit ' + (correct ? 'clears' : 'shows') + ' the duplicate prompt warning', async () => {
        await page.evaluate(({ correct, panel }) => {
          qa.clips.push({ path: qa.recent[0].path, label: '录音 01.webm' });
          qa.input.textContent += PROMPT + (correct ? panel : panel.replace('面板录音', '面板录文'));
          const index = qa.input.innerText.indexOf('面板录') + 3;
          const text = qa.input.firstChild;
          getSelection().setBaseAndExtent(text, index, text, index + 1);
        }, { correct, panel: panelPrompt });
        // Let the one-time reminder finish before editing the second instruction.
        await page.waitForTimeout(1100);
        const status = page.locator('.vn-status');
        assert.equal(/两条默认提示/.test(await status.textContent()), correct);
        const cdp = await page.context().newCDPSession(page);
        await cdp.send('Input.imeSetComposition', { text: correct ? 'wen' : 'yin', selectionStart: 3, selectionEnd: 3 });
        await cdp.send('Input.insertText', { text: correct ? '文' : '音' });
        await page.waitForFunction((correct) =>
          /两条默认提示/.test(document.querySelector('.vn-status').textContent) !== correct, correct);
        await expect({ phase: 'idle', files: 1, sent: 0, tracks: 0, handwritten: true, appended: 0 });
        await page.keyboard.press('Enter');
        await expect({ sent: Number(correct) });
      });
    }
    const panelFiles = (kind, prompt = panelPrompt) => page.evaluate(({ kind, prompt }) => {
      qa.thread('a');
      qa.input.textContent += prompt;
      const folder = '/' + 'd'.repeat(24) + '/';
      qa.panelFiles = qa.recent.map(({ path }) => ({ path: path.replace('/新对话/', folder) }));
      qa.opts.files = () => qa.clips.map(({ path }) => ({
        [kind]: kind === 'uri' ? encodeURI('file://' + path) : path
      }));
      qa.clips.push(qa.panelFiles[0]);
      qa.refresh();
    }, { kind, prompt });
    for (const key of ['pointer', 'Space']) {
      for (const kind of ['fsPath', 'path', 'uri']) {
        await test('a visible panel ' + kind + ' change during a held Send needs a new ' + key, async () => {
          await panelFiles(kind);
          const send = page.locator('#send');
          await holdButton(send, key);
          await page.evaluate(() => { qa.clips.push(qa.panelFiles[1]); qa.refresh(); });
          await releaseButton(key);
          await expect({ files: 2, sent: 0, tracks: 0, handwritten: true });
          await holdButton(send, key);
          await page.evaluate(() => { qa.clips.reverse(); qa.refresh(); });
          await releaseButton(key);
          await expect({ files: 2, sent: 0, tracks: 0, handwritten: true });
          assert.equal(await page.evaluate(() => qa.clips[0] === qa.panelFiles[1]), true);
          await send.click();
          await expect({ sent: 1, sentSizes: '2' });
        });
      }
      await test('a handwritten panel draft retains its held Send protection on ' + key, async () => {
        await panelFiles('uri', '按我写的顺序。');
        const send = page.locator('#send');
        await holdButton(send, key);
        await page.evaluate(() => { qa.clips[0] = qa.panelFiles[1]; qa.refresh(); });
        await releaseButton(key);
        await expect({ files: 1, sent: 0, tracks: 0, prompts: 0, handwritten: true });
        await send.click();
        await expect({ sent: 1, sentSizes: '1' });
      });
      await test('unrelated files leave ordinary text submission unchanged on ' + key, async () => {
        await page.evaluate(() => {
          qa.clips = [{ fsPath: '/tmp/notes.txt' }, { path: '/tmp/' + 'a'.repeat(32) + '.webm' }];
        });
        await holdButton(page.locator('#send'), key);
        await page.evaluate(() => { qa.clips.reverse(); qa.refresh(); });
        await releaseButton(key);
        await expect({ sent: 1, sentSizes: '2', files: 2, tracks: 0, handwritten: true });
      });
      await test('switching prompt sources during a held Send requires another ' + key, async () => {
        await page.evaluate(() => {
          qa.input.textContent += PROMPT;
          qa.clips.push({ path: qa.recent[0].path });
        });
        const send = page.locator('#send');
        await holdButton(send, key);
        await page.evaluate((text) => { qa.input.textContent = '手写内容。' + text; }, panelPrompt);
        await releaseButton(key);
        await expect({ sent: 0, files: 1, tracks: 0, handwritten: true });
        await send.click();
        await expect({ sent: 1, sentSizes: '1' });
      });
    }
    await test('an exposed panel file cannot satisfy a missing native instruction attachment', async () => {
      await panelFiles('fsPath', await page.evaluate(() => PROMPT));
      await page.locator('#editor').press('Enter');
      await page.locator('#send').click();
      await expect({ files: 1, sent: 0, tracks: 0, handwritten: true });
      assert.match(await page.locator('.vn-status').innerText(), /录音已移出/);
      await page.evaluate((text) => { qa.input.textContent = '手写内容。' + text; }, panelPrompt);
      await page.locator('#editor').press('Enter');
      await expect({ sent: 1, sentSizes: '1' });
    });

    if (problems.length) throw new Error(problems.join(', '));
    if (failures.length) throw new Error('Failed cases: ' + failures.join(', '));
  } finally {
    if (browser) await browser.close();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}
process.exitCode = 1;
main().then(() => {
  process.exitCode = 0;
}).catch((err) => {
  console.error(err.message);
  process.exitCode = 1;
});
