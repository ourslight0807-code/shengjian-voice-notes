#!/usr/bin/env node
/**
 * Race tests for the 声笺 iframe. Node + Playwright, headless Chrome,
 * loopback fixture, no real user audio, no Codex access or network.
 * Usage: node test_races.cjs /path/to/marketplace
 * The backend is a deterministic stub with deliberately deferred replies.
 * This isolates races between notifications, user actions, and MCP replies.
 */
'use strict';
const fs = require('fs'),
  path = require('path'),
  { chromium } = require('playwright'),
  { waitForAudio } = require('./panel_clock.cjs'),
  http = require('http'),
  assert = require('node:assert/strict');
const project = path.resolve(process.argv[2] || path.join(__dirname, '..'));
const ui = path.join(project, 'plugins/voice-notes/ui');
if (!fs.existsSync(ui)) throw new Error('First argument must be the marketplace path.');
const load = (file) => fs.readFileSync(path.join(ui, file), 'utf8');
const source = load('panel.html')
  .replace('/* STYLE */', load('panel.css'))
  .replace('/* APPLICATION */', load('panel.js'));
const serve = (html) =>
  new Promise((resolve) => {
    const s = http
      .createServer((req, res) => {
        res.setHeader('Content-Type', 'text/html;charset=utf-8');
        res.end(html);
      })
      .listen(0, '127.0.0.1', () => resolve(s));
  });
function host(init) {
  const iframe = document.querySelector('iframe'),
    f = document.querySelector('input');
  const st = (window.st = {
    all: [],
    n: 0,
    ctx: null,
    older: null,
    legacy: location.search === '?legacy',
    messages: [],
    promptCnt: 0,
    mode: '',
    revision: '',
    saves: [],
    reused: [],
    writes: [],
    profileWaiting: false,
    input: f
  });
  const send = (data) => iframe.contentWindow.postMessage({ jsonrpc: '2.0', ...data }, '*');
  const notify = (c) =>
    send({ method: 'ui/notifications/host-context-changed', params: { 'openai/modelContext': c } });
  window.clearContext = () => {
    st.ctx = null;
    notify(null);
  };
  window.sendAgain = (c) => notify(c);
  const responses = {};
  window.waiting = (key) => !!responses[key];
  window.answer = (key) => {
    const reply = responses[key];
    delete responses[key];
    reply();
  };
  const simulate = (a, cb) => (responses[a] = cb);
  // Posted messages from this window are FIFO. A ping acknowledges receipt
  // of preceding notifications, including ones the panel must ignore.
  let ping = 0;
  window.barrier = () => {
    send({ method: 'ping', id: 'barrier' + ++ping });
    return ping;
  };
  window.addEventListener('message', (ev) => {
    const { id, method, params } = ev.data;
    if (!method && id === 'barrier' + ping) st.pong = ping;
    if (!method || !id) return;
    const ret = (result) => send({ id, result });
    const err = (message) => ret({ isError: true, content: [{ type: 'text', text: message }] });
    const tool = (obj) => ret({ structuredContent: obj, content: [{ type: 'text', text: 'ok' }] });
    if (method === 'ui/set-view-state') {
      st.viewState = params.state;
      return ret({});
    }
    if (method === 'ui/initialize')
      return ret({
        protocolVersion: '2026-01-26',
        hostCapabilities: {
          serverTools: {},
          message: { text: {}, resourceLink: {} },
          updateModelContext: { resourceLink: {}, text: {} },
          experimental: st.legacy
            ? { 'openai/message': {} }
            : { 'openai/modelContext': {}, 'openai/message': st.badCapability ? 'false' : {} }
        },
        hostContext: { 'openai/modelContext': st.ctx }
      });
    if (method === 'tools/call') {
      const { name, arguments: a } = params;
      if (name === 'voice_library') {
        const clips = structuredClone(st.all);
        const done = () => tool({ clips, folder: '/tmp/isotest' });
        if (st.mode === 'delayLibrary') {
          st.waiting = true;
          return simulate('library', done);
        }
        if (st.mode === 'delayNewLibrary') return simulate('newLibrary', done);
        return done();
      }
      if (name === 'voice_profile') {
        const revision = st.revision;
        const done = () => tool({ installed: true, enrolled: !!revision, revision,
                                  supportsFull: st.mode !== 'noFull' });
        if (st.mode === 'delayProfile') {
          st.profileWaiting = true;
          return simulate('profile', done);
        }
        if (st.mode === 'badProfile') return err('无法检查声纹。');
        if (st.mode === 'badRevision') return tool({ installed: true, enrolled: true });
        return done();
      }
      if (name === 'voice_save') {
        st.saves.push({ clip: a.clip, profile: a.profile, bytes: a.pcm.length, full: !!a.full });
        if (a.profile !== (st.revision || false))
          return err('声纹设置刚刚变化，请重新打开面板后录制。');
        if (st.mode === 'reject') return err('请先清理录音');
        if (st.mode === 'emptyError') return err([]);
        if (st.mode === 'partialSave') return send({
          id, error: { code: -32000, message: '分片太短，无法确认保存结果，请重试。' }
        });
        if (st.mode === 'mixedSave') return ret({ isError: true, content: [
          { type: 'text', text: '没有听到清晰人声，未生成文件。' },
          { type: 'text', text: '未收到本机保存回执，请重试。' }
        ] });
        if (st.mode === 'speechError') return err('没有听到清晰人声，未生成文件。');
        const existing = st.all.find((c) => c.clip === a.clip);
        if (existing) return tool(existing);
        const ms = st.mode === 'shortFull' ? 150 : Math.round(atob(a.pcm).length / 32);
        const entry = {
          clip: a.clip,
          ms: a.full ? ms : 1100,
          rawMs: a.full ? ms : 1200,
          full: st.mode === 'badFlag' ? 'false' : st.mode !== 'wrongFull' && !!a.full,
          filter: st.mode === 'filteredFull' ? { removed_ms: 500 } : {},
          wave: st.mode === 'silentFull' ? Array(56).fill(0) : [],
          uri: 'file:///tmp/' + a.clip + '.webm',
          path: '/tmp/' + a.clip + '.webm',
          size: 1122,
          when: Date.now(),
          keep: false
        };
        st.all.push(entry);
        if (st.mode === 'lostSave') return err('未收到本机保存回执');
        if (st.mode === 'delaySave') return simulate('save', () => tool(entry));
        return tool(entry);
      }
      if (name === 'voice_reuse') {
        st.reused.push(a.clip);
        const entry = st.all.find((c) => c.clip === a.clip);
        if (!entry) return err('文件不存在');
        if (st.mode === 'wrongId') return tool(st.all[1]);
        if (st.mode === 'wrongPath') return tool({ ...st.all[1], clip: a.clip });
        const done = () => tool(entry);
        return st.mode === 'delayReuse' ? simulate('reuse', done) : done();
      }
      if (name === 'voice_preview') return simulate('preview', () => tool({ data: 'AA==' }));
      if (name === 'voice_keep') {
        const entry = st.all.find((c) => c.clip === a.clip);
        entry.keep = a.keep;
        return tool(entry);
      }
      if (name === 'voice_delete') {
        if (a.confirm !== a.clip) throw Error('Deletion missing clip confirmation');
        if (st.mode === 'invalidDelete') return tool({ removed: 'false' });
        const done = () => {
          st.all = st.all.filter((c) => c.clip !== a.clip);
          tool({ removed: true });
        };
        return st.mode === 'delayDelete' ? simulate('delete', done) : done();
      }
    }
    if (method === 'ui/update-model-context') {
      const kind = params.content[0]?.type;
      st.writes.push(kind);
      if (kind === 'resource_link' && st.refusal) {
        const { message, structured } = st.refusal;
        const content = [{ type: 'text', text: message }];
        if (structured === 'code') return send({ id, error: { code: 'bad', message } });
        if (structured === 'answer') return ret({
          isError: true, content, structuredContent: { content: params.content, updateId: 'answer' }
        });
        if (structured === 'block') return ret({
          isError: true, content: [...content, { type: 'text', text: null }]
        });
        if (structured === 'contradictory') return ret({
          isError: true, content, _meta: { 'openai/modelContext': { updateId: 'contradiction' } }
        });
        return structured ? err(message) : send({ id, error: { code: -32000, message } });
      }
      if (st.mode === 'rejectClear' && !params.content.length) {
        st.clearing = true;
        return simulate('clear', () =>
          send({ id, error: { code: -32000, message: 'permission denied' } })
        );
      }
      const updateId = 'u' + ++st.n;
      st.older = st.ctx;
      st.ctx = params.content.length ? { content: params.content, updateId } : null;
      const sent = st.ctx;
      if (st.mode === 'receiptLost' || st.mode === 'echoThenError') {
        st.late = sent;
        if (st.mode === 'echoThenError') notify(sent);
        return err('未收到确认');
      }
      if (st.mode === 'invalidUpdate') return ret(null);
      if (st.mode === 'echoDenied' || st.mode === 'echoFormat') {
        notify(sent);
        return err(st.mode === 'echoDenied' ? 'permission denied' : 'unsupported resource_link');
      }
      if (st.mode === 'differentReceipt') {
        sent.content.reverse();
        return ret({ _meta: { 'openai/modelContext': sent } });
      }
      if (st.mode === 'badUpdateId') return ret({ _meta: { 'openai/modelContext': { updateId: {} } } });
      if (st.mode === 'nestedUpdateError') return ret({ error: { message: '未确认' } });
      if (st.mode === 'clearBoth' && !sent) f.value = '';
      if (!sent && st.mode.startsWith('emptyObject')) {
        f.value = '';
        const state = st.mode === 'emptyObjectId' ? { content: [], updateId } : { content: [] };
        if (st.mode === 'emptyObjectFirst') notify(state);
        ret({ _meta: { 'openai/modelContext': { updateId } } });
        if (st.mode !== 'emptyObjectFirst') notify(state);
        return;
      }
      const done = () => {
        ret(st.noAckId ? {} : { _meta: { 'openai/modelContext': { updateId } } });
        if (!st.mode.startsWith('noecho'))
          notify(st.noEchoId && sent ? { content: sent.content } : sent);
      };
      if (st.mode === 'delaySync') return simulate('sync', done);
      return done();
    }
    if (method === 'ui/message') {
      const spec = params._meta?.['openai/message'];
      if (spec?.send !== false || spec.target !== 'active' || params.role !== 'user')
        throw Error('unsafe draft request');
      if (st.mode === 'rejectPrompt') return err('cannot prefill');
      st.messages.push(params.content);
      if (st.mode === 'invalidMessage') return send({ id });
      if (st.mode === 'invalidContent') return ret({ content: null });
      if (st.mode === 'invalidBlock') return ret({ content: [null] });
      const prompt = params.content.find(b => b.type === 'text' && !b._meta?.['openai/title']);
      if (prompt) {
        st.promptCnt++;
        f.value += prompt.text;
      }
      if (st.mode === 'focusOnWrite') f.focus();
      if (st.mode === 'delayPrompt') return simulate('prompt', () => err('draft ack lost'));
      if (st.mode === 'committed') return err('draft ack lost');
      return ret({});
    }
  });
  iframe.src = init;
}
async function main() {
  const shell = await serve(source);
  const h = await serve(
    '<!doctype html><meta charset="utf-8"><input><iframe width=380 height=790 sandbox="allow-scripts allow-same-origin"></iframe><script>(' +
      host.toString() +
      ')("http://localhost:' +
      shell.address().port +
      '")</script>'
  );
  const browser = await chromium.launch({
    headless: true,
    executablePath: '/usr/bin/google-chrome',
    chromiumSandbox: true,
    args: [
      '--no-first-run',
      '--disable-background-networking',
      '--mute-audio',
      '--use-fake-device-for-media-stream',
      '--autoplay-policy=no-user-gesture-required',
      '--host-resolver-rules=MAP * ~NOTFOUND,EXCLUDE 127.0.0.1,EXCLUDE localhost'
    ]
  });
  const page = await browser.newPage({ locale: 'zh-CN', viewport: { width: 1000, height: 900 } });
  page.setDefaultTimeout(4500);
  await page.addInitScript(() => {
    window.micStarts = 0;
    navigator.mediaDevices.getUserMedia = async () => {
      window.micStarts++;
      if (window.denyMic) throw new DOMException('denied', 'NotAllowedError');
      let c = new AudioContext({ sampleRate: 16000 }),
        o = c.createOscillator(),
        dest = c.createMediaStreamDestination();
      o.connect(dest);
      o.start();
      window.fixtureTrack = dest.stream.getAudioTracks()[0];
      return dest.stream;
    };
  });
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  let frame;
  const reset = async (legacy) => {
    await page.goto('http://127.0.0.1:' + h.address().port + (legacy ? '/?legacy' : '/'));
    await page.frameLocator('iframe').locator('#record').waitFor();
    frame = page.frames().find((f) => f.url().startsWith('http://localhost'));
    await idle();
    // Confirm that pointer events reach the newly mounted cross-origin
    // recorder before the one and only start click.
    await find('#record').hover();
    await find('#record:hover').waitFor();
    await page.locator('input').focus();
  };
  const act = async (mode) => page.evaluate((m) => (st.mode = m), mode);
  const find = (s) => frame.locator(s),
    click = async (s) => find(s).first().click();
  const flush = async () => {
    const serial = await page.evaluate(() => barrier());
    await page.waitForFunction((n) => st.pong === n, serial);
  };
  const waitingFor = (key) => page.waitForFunction((k) => waiting(k), key);
  const idle = () => find('#deck:not(.hot) #record:enabled:not([aria-label="取消授权等待"])').waitFor();
  const reload = () =>
    Promise.all([frame.waitForNavigation(), frame.evaluate(() => location.reload())]);
  const finish = async (defer) => {
    const stop = await waitForAudio(frame, 1, { starting: true });
    await stop.click();
    if (defer) return waitingFor(defer);
    // Rejected saves intentionally keep the recorder locked until resolved.
    await frame.waitForFunction(() =>
      !document.querySelector('#record').disabled || document.querySelector('#actions button')
    );
    await flush();
  };
  const take = async (defer) => {
    await click('#record');
    await finish(defer);
  };
  const snap = async () => ({
    ...(await page.evaluate(() => ({
      input: st.input.value.length,
      focus: document.activeElement.tagName,
      prompts: st.promptCnt,
      ctx: st.ctx?.content?.length || 0,
      ids: (st.ctx?.content || []).map((b) =>
        (b.uri || b.text).match(/([a-f0-9]{32})\.webm\b/)?.[1]),
      files: st.all.length
    }))),
    ...(await frame.evaluate(() => ({
      phase: document.querySelector('#phase').textContent,
      disabled: document.querySelector('#record').disabled,
      queue: document.querySelectorAll('#clips .row').length,
      rows: Array.from(document.querySelectorAll('#clips .row .info'),
        (el) => el.title.split('/').at(-1).slice(0, -5)),
      ready: !document.querySelector('#ready').hidden,
      notice: document.body.innerText
    })))
  });

  const tests = [];
  const check = (name, run, legacy = false) => tests.push({ name, run, legacy });
  const cleared = () =>
    page.evaluate(() => {
      st.input.value = '';
      clearContext();
    });
  const reply = (k) => page.evaluate((key) => answer(key), k);
  const profile = (rev) => page.evaluate((v) => (st.revision = v), rev);
  const micStarts = () => frame.evaluate(() => window.micStarts);
  const saves = () => page.evaluate(() => st.saves);
  const assertDraft = async (indices, prompts) => {
    const items = await saves();
    const ids = indices.map((index) => items[index].clip);
    const state = await snap();
    assert.deepEqual(state.ids, ids, 'Wrong composer attachments');
    assert.deepEqual(state.rows, ids, 'Panel differs from composer');
    assert.equal(state.prompts, prompts, 'Wrong number of prompts');
    assert(state.input > 0 && state.ready, 'Missing prompt or unconfirmed attachments');
    assert.equal(await page.locator('input').inputValue(), await find('#prompt').textContent());
  };
  const switchDuringTake = async (next) => {
    await click('#record');
    const stop = await waitForAudio(frame, 1, { starting: true });
    await profile(next);
    await stop.click();
    await frame.waitForFunction(() => document.querySelector('#actions button'));
    await flush();
  };
  check('deferred update echo cannot resurrect clips', async () => {
    await act('noecho');
    await take();
    assert.equal((await snap()).queue, 2);
    await page.evaluate(() => sendAgain(st.older));
    await flush();
    assert.equal((await snap()).queue, 2);
  });
  check('context clear wins over stale update response', async () => {
    await act('delaySync');
    await take('sync');
    await cleared();
    await flush();
    await reply('sync');
    await flush();
    const state = await snap();
    assert.equal(state.queue, 0);
    assert.equal(state.ctx, 0);
    assert.equal(state.input, 0);
  });
  check('a second clear of an empty composer invalidates a pending save', async () => {
    await cleared();
    await flush();
    await act('delaySave');
    await take('save');
    await cleared();
    await flush();
    await reply('save');
    await idle();
    const state = await snap();
    assert.deepEqual([state.files, state.ctx, state.queue, state.input], [2, 0, 0, 0]);
    await act('');
    await click('#actions [aria-label="加入当前草稿"]');
    await idle();
    await assertDraft([1], 2);
  });
  const removeLast = async (review) => {
    await click('#clips button:last-child');
    if (review) await review();
    await idle();
    await flush();
    assert.deepEqual((await snap()).ids, []);
  };
  check('a delayed empty echo cannot silently replace the next attachment', async () => {
    await act('noecho');
    await removeLast();
    await act('');
    await take();
    await assertDraft([1], 1);
    await page.evaluate(() => sendAgain(st.older));
    await flush();
    assert.equal((await snap()).ready, false);
    await click('[aria-label="沿用当前草稿"]');
    await take();
    await assertDraft([1, 2], 1);
  });
  check('real clear after a missing echo needs a fresh prompt', async () => {
    await act('noecho');
    await removeLast();
    await cleared();
    await flush();
    await click('[aria-label="输入框已清空"]');
    await act('');
    await take();
    await assertDraft([1], 2);
    // A later, explicit restoration must invalidate the older clear choice.
    await act('noecho');
    await removeLast();
    await page.evaluate(() => sendAgain(null));
    await find('#actions [aria-label="输入框已清空"]').waitFor();
    await page.evaluate(() => {
      st.ctx = { ...st.older, updateId: 'restore' };
      sendAgain(st.ctx);
    });
    await flush();
    assert.equal(await find('#actions [aria-label="输入框已清空"]').count(), 0);
    await assertDraft([1], 2);
  });
  check('an acknowledged null cannot prove the prompt survived removing the last attachment', async () => {
    await removeLast();
    await take();
    assert.equal((await snap()).ready, false);
    await click('#actions [aria-label="已有提示词"]');
    await assertDraft([1], 1);
    await cleared();
    await flush();
    await click('#actions [aria-label="输入框已清空"]');
    await take();
    await assertDraft([2], 2);
  });
  check('a remount rejects the old echo of a removed recording', async () => {
    await removeLast();
    await reload();
    await idle();
    await page.evaluate(() => sendAgain(st.older));
    await flush();
    assert.deepEqual((await snap()).rows, []);
    await take();
    const state = await snap();
    assert.deepEqual(state.ids, [(await saves())[1].clip]);
    assert.deepEqual(state.rows, state.ids);
    assert.equal(state.prompts, 1, 'Do not insert a second prompt after reload');
    assert.equal(state.ready, false, 'The existing prompt has not been confirmed');
    await click('#actions [aria-label="已有提示词"]');
    await assertDraft([1], 1);
  });
  check('only an explicit format rejection may retry the update as text', async () => {
    await removeLast();
    await click('#showFiles');
    const reuse = async (message, structured = false) => {
      await page.evaluate((refusal) => {
        st.refusal = refusal;
        st.writes = [];
      }, { message, structured });
      await click('#local [aria-label="加入当前草稿"]');
      await idle();
      return page.evaluate(() => st.writes);
    };
    for (const [message, structured] of [
      ['User canceled', true],
      ['用户取消', true],
      ['User cancelled in text-only composer', false],
      ['已取消，不支持资源链接', true],
      ['unsupported resource_link', 'code'],
      ['unsupported resource_link', 'block'],
      ['unsupported resource_link', 'answer'],
      ['unsupported resource_link', 'contradictory'],
      ['Request timed out', false],
      ['AbortError: user aborted the operation', false]
    ]) {
      assert.deepEqual(await reuse(message, structured), ['resource_link'], message);
      const state = await snap();
      assert.deepEqual([state.ctx, state.queue, state.ready], [0, 0, false]);
      if (typeof structured === 'string') assert.match(state.notice, /重新核对草稿/);
    }
    assert.deepEqual(await reuse('Text-only composer'), ['resource_link', 'text']);
    await click('#actions [aria-label="已有提示词"]');
    await assertDraft([0], 1);
  });
  for (const when of ['before', 'after']) {
    check('composer clear ' + when + ' a rejected panel clear is preserved', async () => {
      await act('rejectClear');
      await click('#clips button:last-child');
      await page.waitForFunction(() => st.clearing);
      if (when === 'before') await cleared();
      await reply('clear');
      await frame.waitForFunction(() =>
        document.querySelector('#notice').innerText.includes('permission denied')
      );
      if (when === 'after') {
        assert.equal((await snap()).queue, 1);
        await cleared();
      }
      await flush();
      assert.equal((await snap()).queue, 0);
      await act('');
      await take();
      const state = await snap();
      assert.equal(state.ctx, 1);
      assert.equal(state.prompts, 2);
      assert(await page.evaluate(() => st.ctx.content[0].uri === st.all[1].uri));
    });
  }
  check('neither a missing attachment nor a stale prompt confirmation can overwrite edits', async () => {
    await page.evaluate(() => {
      st.before = st.ctx;
      const other = { ...st.ctx.content[0], uri: 'file:///tmp/' + 'f'.repeat(32) + '.webm' };
      st.ctx = { content: [...st.ctx.content, other], updateId: 'outside' };
      sendAgain(st.ctx);
    });
    await flush();
    assert.equal((await snap()).ready, false);
    await take();
    const state = await snap();
    assert.equal(state.files, 2);
    assert.equal(state.ctx, 2);
    assert.equal(await page.evaluate(() => st.ctx.updateId), 'outside');
    assert.equal(state.ready, false);
    await page.evaluate(() => {
      const other = { ...st.before.content[0] };
      other.uri = other.uri.replace('/tmp/', '/unrelated/');
      st.ctx = { content: [other], updateId: 'same-basename' };
      sendAgain(st.ctx);
    });
    await flush();
    assert.equal((await snap()).ready, false, 'A basename alone cannot identify a local attachment');
    await page.evaluate(() => {
      st.ctx = { ...st.before, updateId: 'fixed' };
      sendAgain(st.ctx);
    });
    await flush();
    await take();
    assert.equal((await snap()).queue, 2);
    assert.equal((await snap()).ready, true);
    await page.evaluate(() => { st.input.value = ''; });
    await click('#words summary');
    await click('#reinsert');
    await find('#yes').waitFor();
    await page.evaluate(() => {
      st.ctx = { ...st.before, updateId: 'another-edit' };
      st.input.value = '保留我的文字';
      sendAgain(st.ctx);
    });
    await flush();
    if (await find('#yes').isVisible()) await click('#yes');
    await idle();
    assert.equal((await snap()).prompts, 1);
    assert.equal(await page.locator('input').inputValue(), '保留我的文字');
  });
  check('recovery controls survive changes to other clips', async () => {
    // A is on disk only. B is in the draft. C cannot be saved until the
    // user frees space, which must remain possible while C awaits a retry.
    await take();
    await click('#clips button:last-child');
    await idle();
    await click('#showFiles');
    await find('#local [aria-label^="删除"]').waitFor();
    await act('reject');
    await take();
    const initial = await snap();
    assert(!initial.ready, 'A rejected recording cannot be reported as ready.');
    const remove = find('#clips button:last-child').first();
    if (await remove.isEnabled()) await remove.click();
    await flush();
    const state = await snap();
    assert.match(state.notice, /重试保存|重新保存|重试/, 'Lost the retry action.');
    assert.match(state.notice, /放弃|丢弃|取消本段/, 'Lost the abandon action.');
    const trash = find('#local .row').last().locator('[aria-label^="删除"]');
    assert(await trash.isEnabled(), 'Cannot free space while the take awaits retry');
    await trash.click();
    await click('#yes');
    await page.waitForFunction(() => st.all.length === 1);
    assert.equal(await page.evaluate(() => st.all[0].clip), (await saves())[1].clip);
    await act('');
    await click('#actions [aria-label="重试保存"]');
    await idle();
    const attempts = (await saves()).slice(2);
    assert.deepEqual(attempts[1], attempts[0]);
    assert.equal((await snap()).files, 2);
  });
  check('recovering a lost save receipt cannot duplicate the take or leave saving locked', async () => {
    await act('lostSave');
    await take();
    const previous = (await saves())[1];
    assert.equal((await snap()).files, 2);
    await act('');
    if (await find('#showFiles').isEnabled()) {
      await click('#showFiles');
      await flush();
      const add = find('#local [aria-label="加入当前草稿"]');
      if (await add.isVisible() && await add.isEnabled()) await add.click();
      await flush();
    }
    const retry = find('#actions [aria-label="重试保存"]');
    if (await retry.isVisible()) await retry.click();
    await idle();
    await assertDraft([0, 1], 1);
    assert.deepEqual((await saves()).at(-1), previous);
    assert.equal((await snap()).files, 2);
  });
  check('a delayed reuse result cannot refill a cleared composer', async () => {
    await removeLast();
    await click('#showFiles');
    await act('delayReuse');
    await click('#local [aria-label="加入当前草稿"]');
    await waitingFor('reuse');
    await cleared();
    await flush();
    await reply('reuse');
    await click('#actions [aria-label="输入框已清空"]');
    await idle();
    const state = await snap();
    assert.deepEqual([state.files, state.ctx, state.queue, state.input], [1, 0, 0, 0]);
  });
  check('reuse verifies both the requested clip and its location', async () => {
    await take();
    await click('#clips button:last-child');
    await idle();
    await click('#showFiles');
    for (const mode of ['wrongId', 'wrongPath']) {
      await act(mode);
      await click('#local [aria-label="加入当前草稿"]');
      await idle();
      const state = await snap();
      assert.deepEqual(state.ids, [(await saves())[1].clip], mode);
      assert.deepEqual(state.rows, state.ids);
    }
    assert.deepEqual(await page.evaluate(() => st.reused), Array(2).fill((await saves())[0].clip));
    await act('');
    await click('#local [aria-label="加入当前草稿"]');
    await idle();
    await assertDraft([1, 0], 1);
  });
  check('library pin is a stable toggle and preserves keyboard focus', async () => {
    await click('#showFiles');
    const pin = find('#local button[aria-pressed]');
    for (const state of ['true', 'false']) {
      await pin.press('Enter');
      await find('#local button[aria-pressed=' + state + ']:enabled').waitFor();
      await idle();
      assert.equal(await pin.getAttribute('aria-label'), '保留原音');
      assert.equal(await pin.evaluate(b => document.activeElement === b), true);
      assert.equal(await page.evaluate(() => st.all[0].keep), state === 'true');
    }
  });
  check('collapsing the library cancels only its own playback, including delayed previews', async () => {
    await frame.evaluate(() => {
      window.plays = 0;
      window.pauses = 0;
      window.Audio = class {
        play() { window.plays++; return Promise.resolve(); }
        pause() { window.pauses++; }
        load() {}
        removeAttribute() {}
      };
    });
    const counts = () => frame.evaluate(() => [window.plays, window.pauses]);
    await click('#showFiles');
    await click('#local .play');
    await waitingFor('preview');
    await find('#closeFiles').press('Enter');
    assert.equal(await find('#showFiles:focus').getAttribute('aria-expanded'), 'false');
    await reply('preview');
    await flush();
    assert.deepEqual(await counts(), [0, 1]);
    await click('#showFiles');
    await flush();
    await click('#local .play');
    await waitingFor('preview');
    await reply('preview');
    await flush();
    assert.deepEqual(await counts(), [1, 1]);
    await click('#showFiles');
    assert.deepEqual(await counts(), [1, 2]);
    await click('#showFiles');
    await flush();
    await click('#clips .play');
    await waitingFor('preview');
    await reply('preview');
    await flush();
    await click('#closeFiles');
    assert.deepEqual(await counts(), [2, 2]);
    await click('#clips .play');
    assert.deepEqual(await counts(), [2, 3]);
  });
  check('a pending file deletion excludes reattaching that file', async () => {
    await click('#clips button:last-child');
    await flush();
    await click('#showFiles');
    await flush();
    await act('delayDelete');
    await find('[aria-label^=删除]').first().click();
    await click('#yes');
    await flush();
    const insert = find('[aria-label^=加入当前草稿]').first();
    if ((await insert.count()) && (await insert.isEnabled())) await insert.click();
    await flush();
    await reply('delete');
    await flush();
    const state = await snap();
    assert.equal(state.files, 0);
    assert.equal(state.queue, 0);
    assert.equal(state.ctx, 0);
  });
  for (const when of ['before', 'during']) {
    check('the composer restores a reference ' + when + ' deletion', async () => {
      await removeLast();
      await click('#showFiles');
      await act('delayDelete');
      await click('#local [aria-label^="删除"]');
      if (when === 'during') {
        await click('#yes');
        await waitingFor('delete');
      }
      await page.evaluate(() => {
        st.ctx = { content: st.older.content, updateId: 'u' + ++st.n };
        sendAgain(st.ctx);
      });
      await find('#clips .row').waitFor();
      if (when === 'during') await reply('delete');
      else await click('#yes');
      await idle();
      if (when === 'before') {
        assert.equal((await snap()).files, 1);
        await click('#actions [aria-label="已有提示词"]');
        await assertDraft([0], 1);
        return;
      }
      await act('');
      const deleted = await snap();
      assert.equal(deleted.files, 0);
      assert.equal(deleted.ready, false, 'Deleted recording still marked ready');
      await click('#closeFiles');
      await click('#showFiles');
      await flush();
      assert.equal((await snap()).ready, false);
      await take();
      const state = await snap();
      assert.equal(state.files, 1, 'The new recording must remain on disk');
      assert.deepEqual(state.ids, [(await saves())[0].clip], 'Do not append to missing audio');
      assert.equal(state.ready, false);
    });
  }
  check('refresh and append recheck earlier attachments against the library', async () => {
    await page.evaluate(() => { st.all.length = 0; });
    await click('#showFiles');
    await frame.waitForFunction(() => !document.querySelector('#fileCount').textContent);
    const state = await snap();
    assert.equal(state.ctx, 1);
    assert.equal(state.ready, false);
    assert.match(state.notice, /未能核对|缺失/);
    await cleared();
    await flush();
    await take();
    await assertDraft([1], 2);
    // A different window can delete a file between recordings without
    // this panel ever opening the library again. C should only be saved.
    await click('#closeFiles');
    await page.evaluate(() => { st.all.length = 0; });
    await take();
    const after = await snap();
    assert.deepEqual(after.ids, [(await saves())[1].clip]);
    assert.deepEqual([after.ready, after.files, after.prompts], [false, 1, 2]);
    assert.equal(await page.evaluate(() => st.all[0].clip), (await saves())[2].clip);
    // Reusing a basename at another location cannot repair the first reference.
    await page.evaluate(() => {
      const clip = st.saves[1].clip;
      st.all.push({ ...st.all[0], clip, path: '/else/' + clip + '.webm',
        uri: 'file:///else/' + clip + '.webm' });
    });
    await click('#showFiles');
    await find('#local .row').nth(1).waitFor();
    assert.equal((await snap()).ready, false);
  });
  check('an older library snapshot cannot undo a newer refresh', async () => {
    await act('delayLibrary');
    await click('#showFiles');
    await waitingFor('library');
    await click('#closeFiles');
    await page.evaluate(() => { st.all.length = 0; });
    await act('');
    await click('#showFiles');
    await frame.waitForFunction(() => !document.querySelector('#fileCount').textContent);
    await reply('library');
    await flush();
    assert.equal(await find('#local .row').count(), 0);
    assert.equal((await snap()).ready, false);
  });
  check('an unacknowledged prompt cannot survive remount or a subsequent clear as confirmed', async () => {
    await cleared();
    await flush();
    await act('rejectPrompt');
    await take();
    const state = await snap();
    assert(!state.ready);
    assert.equal(state.input, 0);
    await reload();
    await idle();
    const restored = await snap();
    assert(restored.input > 0 || !restored.ready, 'A failed prompt appeared ready after remount.');
    await cleared();
    await flush();
    await act('delayPrompt');
    await take('prompt');
    await cleared();
    await flush();
    await reply('prompt');
    await idle();
    assert.equal(await find('#actions [aria-label="已有提示词"]').count(), 0);
    await act('');
    await take();
    await assertDraft([3], 3);
  });
  check('clear during panel initialization supersedes old snapshot', async () => {
    await act('delayLibrary');
    await reload();
    await waitingFor('library');
    await cleared();
    await flush();
    await reply('library');
    await idle();
    const state = await snap();
    assert.equal(state.queue, 0);
    assert.equal(state.input, 0);
  });
  check('a reply for the previous iframe cannot satisfy a new library request', async () => {
    await act('delayLibrary');
    await reload();
    await waitingFor('library');
    await page.evaluate(() => { st.all.length = 0; });
    await act('delayNewLibrary');
    await reload();
    await waitingFor('newLibrary');
    await reply('library');
    await flush();
    await reply('newLibrary');
    await idle();
    const state = await snap();
    assert.deepEqual([state.queue, state.files, state.ready], [0, 0, false]);
    assert.match(state.notice, /缺失|未能核对/);
  });
  check('an unacknowledged legacy draft locks exactly its own batch', async () => {
    await act('committed');
    await click('#stage');
    await find('#notice').waitFor();
    const first = (await saves())[0].clip;
    assert.deepEqual(await page.evaluate(() => st.messages.map((m) => m.slice(1).map((b) => b.name))),
      [[first + '.webm']]);
    assert(await find('#record').isDisabled(), 'A new take could join an unconfirmed batch');
    assert(await find('#clips button:last-child').isDisabled());
    await click('#stage');
    await click('[aria-label="已加入草稿"]');
    await idle();
    assert.equal((await snap()).queue, 0);
    await act('');
    await take();
    const later = await snap();
    assert.equal(later.prompts, 1);
    assert.deepEqual(later.rows, [(await saves())[1].clip]);
  }, true);
  check('a profile enrolled in another panel is used on the next single click', async () => {
    await profile('A');
    await take();
    assert.equal((await saves()).at(-1).profile, 'A');
    const state = await snap();
    assert.equal(state.queue, 2);
    assert.equal(state.prompts, 1);
    assert.equal(state.focus, 'INPUT');
  });
  const cancelWaiting = async () => {
    await act('delayProfile');
    await click('#record');
    await waitingFor('profile');
    await click('#record');
    await idle();
    await act('');
    await reply('profile');
    await flush();
  };
  for (const key of ['pointer', 'Space']) {
    const hold = async () => {
      await find('#record').focus();
      if (key === 'pointer') {
        await find('#record').hover();
        await page.mouse.down();
      } else await page.keyboard.down(key);
    };
    const release = async () => {
      if (key === 'pointer') await page.mouse.up();
      else await page.keyboard.up(key);
    };
    check('a held cancel still discards the take after permission via ' + key, async () => {
      await act('delayProfile');
      await click('#record');
      await waitingFor('profile');
      await hold();
      await act('');
      await reply('profile');
      await waitForAudio(frame, 1, { starting: true });
      await release();
      await idle();
      await flush();
      assert.equal((await saves()).length, 1);
      await assertDraft([0], 1);
    });
    check('a stale stop cannot reopen the microphone on release via ' + key, async () => {
      await click('#record');
      await waitForAudio(frame, 1, { starting: true });
      await hold();
      await page.keyboard.press('Enter');
      await idle();
      await flush();
      await release();
      await flush();
      await flush();
      assert.equal(await micStarts(), 2);
      assert.equal(await find('#record').getAttribute('aria-label'), '录下一段');
      await assertDraft([0, 1], 1);
    });
  }
  check('cancelling before microphone access restores prompt confirmation after reload', async () => {
    await reload();
    await idle();
    await cancelWaiting();
    assert.equal(await micStarts(), 0);
    assert.equal(await find('#actions [aria-label="已有提示词"]').count(), 1);
    await click('#actions [aria-label="已有提示词"]');
    await assertDraft([0], 1);
  });
  check('a failed addition can be retried after cancelling microphone access', async () => {
    await page.evaluate(() => { st.refusal = { message: '已取消添加', structured: true }; });
    await take();
    await cancelWaiting();
    const retry = '#actions [aria-label="重新加入"]';
    assert.equal(await find(retry).count(), 1);
    await page.evaluate(() => { st.refusal = null; });
    await click(retry);
    await idle();
    await assertDraft([0, 1], 1);
  });
  check('a rejected removal keeps both the reason and prompt confirmation', async () => {
    await take();
    await reload();
    await idle();
    await page.evaluate(() => { st.refusal = { message: '已取消移出录音', structured: true }; });
    await click('#clips button:last-child');
    await idle();
    await flush();
    const state = await snap();
    assert.equal(state.ready, false);
    assert.match(state.notice, /已取消移出录音/);
    await click('#actions [aria-label="已有提示词"]');
    await assertDraft([0, 1], 1);
  });
  for (const received of [false, true]) {
    check('deleting an unconfirmed addition rechecks the composer, received=' + received, async () => {
      await page.evaluate(() => { st.refusal = { message: '未收到确认', structured: true }; });
      await take();
      if (received) {
        // The composer may have applied the change without replying or broadcasting it.
        await page.evaluate(() => {
          const b = st.all[1];
          const block = { ...st.ctx.content[0], uri: b.uri, name: b.clip + '.webm' };
          st.ctx = { content: [...st.ctx.content, block], updateId: 'lost-ack' };
        });
      }
      await click('#showFiles');
      await click('#local [aria-label^="删除本机"]');
      await click('#yes');
      await idle();
      await flush();
      assert.equal((await snap()).ready, false);
      const recheck = '#actions [aria-label="重新核对草稿"]';
      assert.equal(await find(recheck).count(), 1);
      await cancelWaiting();
      assert.equal(await find(recheck).count(), 1);
      await Promise.all([frame.waitForNavigation(), click(recheck)]);
      await idle();
      await flush();
      const state = await snap();
      assert.equal(state.files, 1);
      assert.equal(state.ready, false);
      if (received) {
        assert.equal(state.ctx, 2);
        assert.match(state.notice, /有录音未能核对/);
      } else {
        await click('#actions [aria-label="已有提示词"]');
        await assertDraft([0], 1);
      }
    });
  }
  check('a cancelled pending profile check cannot start the microphone', async () => {
    await act('delayProfile');
    await click('#record');
    await page.waitForFunction(() => st.profileWaiting);
    assert.equal(await micStarts(), 1);
    await click('#record');
    await act('');
    await profile('B');
    await take();
    await reply('profile');
    await flush();
    assert.equal(await micStarts(), 2);
    assert.equal((await saves()).at(-1).profile, 'B');
    assert.equal((await snap()).queue, 2);
  });
  check('failed or malformed profile checks never open the microphone', async () => {
    for (const kind of ['badProfile', 'badRevision']) {
      await act(kind);
      await click('#record');
      await flush();
      assert.equal(await micStarts(), 1);
      assert.match((await snap()).notice, /未启动麦克风/);
    }
  });
  check('cleared profile needs explicit permission before an ordinary recording', async () => {
    await profile('A');
    await take();
    await profile('');
    await click('#record');
    await click('#cancel');
    assert.equal(await micStarts(), 2);
    await click('#record');
    await find('#yes').waitFor();
    assert.equal(await micStarts(), 2);
    await click('#yes');
    await finish();
    assert.equal(await micStarts(), 3);
    assert.equal((await saves()).at(-1).profile, false);
  });
  const setFull = async () => {
    await click('#options summary');
    await click('#fullRecording');
    assert.equal(await find('#fullRecording').getAttribute('aria-checked'), 'true');
  };
  check('a multichannel warning remains available after saving the recording', async () => {
    await frame.evaluate(() => {
      MediaStreamTrack.prototype.getSettings = () => ({ channelCount: 2 });
    });
    await setFull();
    await take();
    await assertDraft([0, 1], 1);
    assert.match(await find('#hint').textContent(), /多声道.*抵消.*试听/);
  });
  check('a stale service cannot start or silently downgrade a full recording', async () => {
    const before = await micStarts();
    await setFull();
    await act('noFull');
    await click('#record');
    await flush();
    assert.equal(await micStarts(), before);
    assert.match((await snap()).notice, /不支持完整录音/);
    await act('wrongFull');
    await take();
    assert.equal((await snap()).queue, 1);
    assert.match((await snap()).notice, /模式或时长/);
    assert.equal((await saves()).at(-1).full, true);
    assert(await find('#fullRecording').isDisabled());
  });
  check('a string cannot acknowledge an explicit full take', async () => {
    await setFull();
    await act('badFlag');
    await take();
    assert.equal((await snap()).queue, 1);
    assert.match((await snap()).notice, /模式或时长/);
  });
  for (const mode of ['shortFull', 'filteredFull', 'speechError']) {
    check('a full take stays recoverable after an invalid response: ' + mode, async () => {
      await setFull();
      await act(mode);
      await take();
      const state = await snap();
      assert.deepEqual([state.queue, state.ctx, state.ready], [1, 1, false]);
      assert((await saves()).at(-1).full);
      const retry = find('#actions [aria-label="重试保存"]');
      assert(await retry.isEnabled());
      assert(await find('#fullRecording').isDisabled());
      if (mode === 'speechError') {
        await act('');
        await retry.click();
        await idle();
        const attempts = (await saves()).slice(1);
        assert.deepEqual(attempts[0], attempts[1]);
        await assertDraft([0, 1], 1);
      }
    });
  }
  check('digital silence in a full take leaves the audio intact with a warning', async () => {
    await setFull();
    await act('silentFull');
    await take();
    assert.equal((await snap()).queue, 2);
    assert.match(await find('#queue').innerText(), /没有信号.*补录/);
  });
  check('a full take stays full across an explicit retry after a revision change', async () => {
    await profile('A');
    await setFull();
    await switchDuringTake('B');
    assert.equal((await snap()).files, 1);
    assert(await find('#fullRecording').isDisabled());
    await click('[aria-label="仍保存完整录音"]');
    await click('#cancel');
    assert.equal((await saves()).length, 2);
    await click('[aria-label="仍保存完整录音"]');
    await click('#yes');
    await flush();
    const saved = (await saves()).slice(1);
    assert.deepEqual(saved.map(x => x.profile), ['A', 'B']);
    assert.ok(saved.every(x => x.full && x.clip === saved[0].clip));
    assert.equal((await snap()).queue, 2);
    assert.equal(await micStarts(), 2);
  });
  check('mid-take revision changes require confirmation and retry the same take', async () => {
    await profile('A');
    await switchDuringTake('B');
    assert.equal((await snap()).files, 1);
    assert.equal((await saves()).at(-1).profile, 'A');
    await click('[aria-label="用新声纹筛选"]');
    await click('#cancel');
    assert.equal((await saves()).length, 2);
    await click('[aria-label="用新声纹筛选"]');
    await profile('C');
    await click('#yes');
    await flush();
    assert.equal((await snap()).files, 1);
    await click('[aria-label="用新声纹筛选"]');
    await click('#yes');
    await flush();
    const attempts = (await saves()).slice(1);
    assert.deepEqual(
      attempts.map((x) => x.profile),
      ['A', 'B', 'C']
    );
    assert(attempts.every((x) => x.clip === attempts[0].clip && x.bytes === attempts[0].bytes));
    assert.equal((await snap()).queue, 2);
    assert.equal(await micStarts(), 2);
  });
  check('profile removal mid-take never downgrades to unfiltered audio', async () => {
    await profile('A');
    await switchDuringTake('');
    await click('[aria-label="检查声纹"]');
    await flush();
    assert.equal((await saves()).length, 2);
    assert.equal((await snap()).files, 1);
    assert.equal((await snap()).disabled, true);
    await profile('B');
    await click('[aria-label="检查声纹"]');
    await click('[aria-label="用新声纹筛选"]');
    await click('#yes');
    await flush();
    assert.deepEqual(
      (await saves()).slice(1).map((x) => x.profile),
      ['A', 'B']
    );
    assert.equal((await snap()).queue, 2);
  });
  check('a prompt cleared with the last attachment requires explicit reinsertion', async () => {
    await act('clearBoth');
    await removeLast();
    await act('');
    await take();
    const before = await snap();
    assert.deepEqual([before.ready, before.input, before.prompts], [false, 0, 1]);
    await click('#actions [aria-label="填入提示词"]');
    await idle();
    await assertDraft([1], 2);
    await act('echoThenError');
    await removeLast(async () => {
      // The composer kept the prompt. Its anonymous empty notification
      // could also be the previous removal, so re-read the actual rows.
      await click('#actions [aria-label="沿用当前草稿"]');
      await Promise.all([frame.waitForNavigation(), click('#actions [aria-label="重新核对草稿"]')]);
    });
    await act('');
    await take();
    const restored = await snap();
    assert.deepEqual([restored.ready, restored.prompts], [false, 2]);
    await click('#actions [aria-label="已有提示词"]');
    await assertDraft([2], 2);
  });
  for (const mode of ['receiptLost', 'echoThenError', 'invalidUpdate']) {
    check('a later recording cannot overwrite a possibly committed attachment: ' + mode, async () => {
      await act(mode);
      await take();
      const ids = (await saves()).map(x => x.clip);
      const failed = await snap();
      assert.deepEqual(failed.ids, ids);
      assert.equal(failed.ready, false);
      assert(await find('#actions [aria-label="重新核对草稿"]').isVisible());
      await act('');
      await take();
      const next = await snap();
      assert.deepEqual(next.ids, ids);
      assert.equal(next.files, 3);
      assert.equal(next.ready, false);
      assert.equal(await page.evaluate(() => st.writes.length), 2);
      await click('#actions [aria-label="重新加入"]');
      await idle();
      await assertDraft([0, 1], 1);
      await click('#showFiles');
      await click('#local [aria-label="加入当前草稿"]');
      await idle();
      await assertDraft([0, 1, 2], 1);
    });
  }
  check('a cleared write with an error cannot reappear after a new recording', async () => {
    await act('receiptLost');
    await take();
    await cleared();
    await flush();
    await act('');
    await take();
    await assertDraft([2], 2);
    await page.evaluate(() => sendAgain(st.late));
    await flush();
    const s = await snap();
    assert.deepEqual(s.rows, s.ids);
    assert.equal(s.ready, false);
    assert.equal(s.disabled, true);
    await Promise.all([frame.waitForNavigation(), click('#actions [aria-label="重新核对草稿"]')]);
    await idle();
    await click('#actions [aria-label="已有提示词"]');
    await take();
    await assertDraft([2, 3], 2);
  });
  for (const missing of ['ack', 'echo']) {
    check('an old batch cannot replace a new one after reload with missing ' + missing + ' id', async () => {
      await page.evaluate(m => { st.noAckId = m === 'ack'; }, missing);
      await act('noecho');
      await take();
      await page.evaluate(m => {
        st.late = m === 'echo' ? { content: st.ctx.content } : st.ctx;
        st.noAckId = false;
      }, missing);
      await cleared();
      await flush();
      await reload();
      await idle();
      await act('');
      await take();
      await assertDraft([2], 2);
      await page.evaluate(() => sendAgain(st.late));
      await flush();
      const s = await snap();
      assert.deepEqual(s.rows, s.ids);
      assert.equal(s.ready, false);
      assert.equal(s.disabled, true);
      assert.match(s.notice, /重新核对草稿/);
    });
  }
  check('legacy batches ask before appending and never duplicate prompt or numbering', async () => {
    await click('#stage');
    await idle();
    await take();
    await click('#stage');
    await flush();
    assert.equal(await page.evaluate(() => st.messages.length), 1);
    await click('#actions [aria-label="还在，追加录音"]');
    await idle();
    assert.deepEqual(await page.evaluate(() => st.messages.map(m => m.at(-1).title)),
      ['录音 01.webm', '录音 02.webm']);
    assert.equal((await snap()).prompts, 1);
    await cleared();
    await take();
    await click('#stage');
    await click('#actions [aria-label="已清空，放入新一批"]');
    await idle();
    assert.equal((await snap()).prompts, 2);
    assert.equal(await page.evaluate(() => st.messages.at(-1).at(-1).title), '录音 01.webm');
  }, true);
  check('a malformed legacy receipt cannot clear a pending draft', async () => {
    await act('invalidMessage');
    await click('#stage');
    await find('#notice:not([hidden])').waitFor();
    const s = await snap();
    assert.equal(s.queue, 1);
    assert(s.disabled && !s.ready);
    assert.equal(s.prompts, 0);
    await click('#stage');
    await click('#actions [aria-label="仍未加入"]');
    await act('');
    await click('#stage');
    await idle();
    assert.equal((await snap()).prompts, 1);
  }, true);
  check('holding Enter on reuse cannot move focus to the composer before release', async () => {
    await cleared();
    await flush();
    // A previously read recording is eligible for a fresh prompt on reuse.
    await page.evaluate(() => { st.all[0].read = true; });
    await act('focusOnWrite');
    await click('#showFiles');
    await find('#local [aria-label="加入当前草稿"]').focus();
    await page.keyboard.down('Enter');
    await page.keyboard.down('Enter');
    await flush();
    const before = await snap();
    await page.keyboard.up('Enter');
    await find('#ready').waitFor();
    assert.deepEqual([before.prompts, before.ctx, before.focus], [1, 0, 'IFRAME']);
    assert.equal((await snap()).focus, 'INPUT');
    await assertDraft([0], 2);
  });
  check('denied input keeps the preceding attachment retry visible', async () => {
    await page.evaluate(() => { st.refusal = { message: '已取消添加', structured: true }; });
    await take();
    await frame.evaluate(() => { window.denyMic = true; });
    await click('#record');
    await frame.waitForFunction(() => document.querySelector('#notice').innerText.includes('未获授权'));
    await page.evaluate(() => { st.refusal = null; });
    await click('#actions [aria-label="重新加入"]');
    await idle();
    await assertDraft([0, 1], 1);
  });
  check('a newly observed voiceprint still requires consent after external removal', async () => {
    await click('#options summary');
    await click('#speakerButtons [aria-label="录入我的声纹"]');
    await profile('A');
    await click('#yes');
    await idle();
    assert.equal(await find('#mode').textContent(), '已筛选声纹');
    await click('#fullRecording');
    await click('#speakerButtons [aria-label="清除声纹"]');
    assert.match(await find('#detail').textContent(), /完整录音仍开启/);
    await click('#cancel');
    await click('#fullRecording');
    await profile('');
    await click('#record');
    await find('#yes').waitFor();
    assert.equal(await find('#yes').textContent(), '改用普通录音');
    assert.equal(await micStarts(), 1);
    await click('#cancel');
    await assertDraft([0], 1);
  });
  for (const key of ['pointer', 'Space']) {
    check('a device loss cannot save while a permission cancellation is held via ' + key, async () => {
      await act('delayProfile');
      await click('#record');
      await waitingFor('profile');
      await find('#record').focus();
      if (key === 'pointer') {
        await find('#record').hover();
        await page.mouse.down();
      } else await page.keyboard.down(key);
      await act('');
      await reply('profile');
      await waitForAudio(frame, 1, { starting: true });
      await frame.evaluate(() => window.fixtureTrack.stop());
      await idle();
      if (key === 'pointer') await page.mouse.up();
      else await page.keyboard.up(key);
      await flush();
      assert.equal((await saves()).length, 1);
      await assertDraft([0], 1);
    });
  }
  const mountedSnapshot = async () => {
    // Create a new history entry. No writes from this frame can explain
    // a subsequent replay of the initial host snapshot.
    await Promise.all([frame.waitForNavigation(), page.evaluate(() => {
      const f = document.querySelector('iframe');
      f.src += '?snapshot';
    })]);
    await idle();
    await click('#actions [aria-label="已有提示词"]');
    const saved = await frame.evaluate(() => JSON.stringify(history.state));
    for (const take of await saves()) assert(!saved.includes(take.clip));
    assert(!saved.includes('/tmp/'));
  };
  const recheck = async () => {
    assert.equal((await snap()).ready, false);
    assert.equal((await snap()).disabled, true);
    await Promise.all([frame.waitForNavigation(), click('#actions [aria-label="重新核对草稿"]')]);
    await idle();
    await click('#actions [aria-label="已有提示词"]');
  };
  check('an anonymous initial snapshot cannot replace a later append', async () => {
    await mountedSnapshot();
    await take();
    await page.evaluate(() => sendAgain({ content: st.older.content }));
    await flush();
    assert.deepEqual((await snap()).rows, (await snap()).ids);
    await recheck();
    await take();
    await assertDraft([0, 1, 2], 1);
  });
  for (const replay of ['initial', 'edited']) {
    check('an anonymous ' + replay + ' batch cannot undo a host removal', async () => {
      await take();
      await mountedSnapshot();
      await page.evaluate(() => {
        st.original = st.ctx.content;
        st.ctx = { content: [...st.original].reverse(), updateId: 'reorder' };
        sendAgain(st.ctx);
      });
      await flush();
      await assertDraft([1, 0], 1);
      await page.evaluate(() => {
        st.edited = st.ctx.content;
        // A previously unseen subset is an ordinary removal, even without an ID.
        st.ctx = { content: st.edited.slice(0, 1) };
        sendAgain(st.ctx);
      });
      await flush();
      await assertDraft([1], 1);
      await page.evaluate(which => sendAgain({
        content: which === 'initial' ? st.original : st.edited
      }), replay);
      await flush();
      assert.deepEqual((await snap()).rows, (await snap()).ids);
      await recheck();
      await take();
      await assertDraft([1, 2], 1);
    });
  }
  check('the old queue cannot resolve an unknown composer replacement', async () => {
    await take();
    await page.evaluate(() => {
      st.kept = { content: st.ctx.content.slice(0, 1) };
      st.ctx = { ...st.kept, updateId: 'remove-second' };
      sendAgain(st.ctx);
    });
    await flush();
    await assertDraft([0], 1);
    await page.evaluate(() => {
      const b = st.all[1];
      st.ctx = { content: [{ type: 'resource_link', uri: b.uri }], updateId: 'replacement' };
      sendAgain(st.ctx);
    });
    await flush();
    assert.equal((await snap()).disabled, true);
    await page.evaluate(() => sendAgain(st.kept));
    await flush();
    await recheck();
    await take();
    await assertDraft([1, 2], 1);
  });
  check('the old queue cannot settle a pending clear', async () => {
    await act('noecho');
    await removeLast();
    await take();
    await page.evaluate(() => { st.kept = { content: st.ctx.content }; });
    await cleared();
    await flush();
    await page.evaluate(() => sendAgain(st.kept));
    await flush();
    const s = await snap();
    assert.equal(s.ready, false);
    assert.equal(s.disabled, true);
    assert.match(s.notice, /输入框已清空/);
    await click('#actions [aria-label="输入框已清空"]');
    await act('');
    await take();
    await assertDraft([2], 2);
  });
  check('empty object clear cannot establish that the composer kept the prompt', async () => {
    const modes = ['emptyObjectFirst', 'emptyObjectAfter', 'emptyObjectId'];
    for (const [i, mode] of modes.entries()) {
      await act(mode);
      await removeLast();
      await act('');
      await take();
      const s = await snap();
      assert.deepEqual([s.ready, s.input, s.prompts], [false, 0, i + 1], mode);
      await click('#actions [aria-label="填入提示词"]');
      await idle();
      await assertDraft([i + 1], i + 2);
    }
  });
  const startWithDelayedLibrary = async () => {
    await act('delayLibrary');
    await Promise.all([frame.waitForNavigation(), page.evaluate(() => {
      document.querySelector('iframe').src += '?pending';
    })]);
    await waitingFor('library');
  };
  const finishConnection = async () => {
    await flush();
    await act('');
    await reply('library');
    await find('#actions button').first().waitFor();
  };
  check('connecting: a superseded startup snapshot cannot undo a removal', async () => {
    await take();
    await startWithDelayedLibrary();
    await page.evaluate(() => {
      const initial = st.ctx;
      st.reordered = { content: [...initial.content].reverse(), updateId: 'reorder' };
      sendAgain(st.reordered);
      st.ctx = { content: initial.content.slice(1), updateId: 'keep-second' };
      sendAgain(st.ctx);
      sendAgain(initial);
    });
    await finishConnection();
    await click('#actions [aria-label="已有提示词"]');
    await assertDraft([1], 1);
    await page.evaluate(() => sendAgain(st.reordered));
    await flush();
    await take();
    await assertDraft([1, 2], 1);
  });
  check('a conflicting startup announcement cannot replace the current draft', async () => {
    await take();
    await page.evaluate(() => {
      st.old = { content: st.ctx.content.slice(0, 1) };
      st.ctx = { content: st.ctx.content.slice(1), updateId: 'active' };
    });
    await startWithDelayedLibrary();
    await page.evaluate(() => sendAgain(st.old));
    await finishConnection();
    await recheck();
    await take();
    await assertDraft([1, 2], 1);
  });
  check('a late empty object during reload needs the same check as a null clear', async () => {
    await act('noecho');
    await removeLast();
    await take();
    await act('delayLibrary');
    await reload();
    await waitingFor('library');
    await page.evaluate(() => sendAgain({ content: [] }));
    await finishConnection();
    await click('#actions [aria-label="沿用当前草稿"]');
    await click('#actions [aria-label="已有提示词"]');
    await take();
    await assertDraft([1, 2], 1);
  });
  check('a reused receipt ID cannot hide a changed attachment order', async () => {
    await take();
    await page.evaluate(() => {
      st.ctx.content.reverse();
      sendAgain(st.ctx);
    });
    await flush();
    await recheck();
    await take();
    await assertDraft([1, 0, 2], 1);
  });
  check('a new context with the same files invalidates prompt reinsertion', async () => {
    await click('#words summary');
    await click('#reinsert');
    await find('#yes').waitFor();
    await page.evaluate(() => {
      st.input.value = '保留新的文字';
      st.ctx = { ...st.ctx, updateId: 'new-context' };
      sendAgain(st.ctx);
    });
    await flush();
    await click('#yes');
    await idle();
    assert.equal(await page.locator('input').inputValue(), '保留新的文字');
    assert.equal((await snap()).prompts, 1);
  });
  check('an absent context value never authorizes a replacement', async () => {
    await page.evaluate(() => sendAgain(undefined));
    await flush();
    await recheck();
    await take();
    await assertDraft([0, 1], 1);
  });
  check('duplicate recording identities cannot confirm active attachments', async () => {
    await page.evaluate(() => {
      const first = st.all[0], path = '/other/' + first.clip + '.webm';
      st.all.push({ ...first, path, uri: 'file://' + path });
    });
    await take();
    const state = await snap();
    assert.deepEqual([state.ctx, state.ready], [1, false]);
    await page.evaluate(() => st.all.splice(1, 1));
    await click('#showFiles');
    await find('#local [aria-label="加入当前草稿"]').first().waitFor();
    await click('#local [aria-label="加入当前草稿"]');
    await idle();
    await assertDraft([0, 1], 1);
  });
  check('empty object notifications invalidate pending saves and reuses on an empty draft', async () => {
    await cleared();
    await flush();
    await act('delaySave');
    await take('save');
    await page.evaluate(() => sendAgain({ content: [] }));
    await flush();
    await reply('save');
    await idle();
    assert.deepEqual((await snap()).ids, []);
    await act('delayReuse');
    await click('#actions [aria-label="加入当前草稿"]');
    await waitingFor('reuse');
    await page.evaluate(() => sendAgain({ content: [], updateId: 'another-empty' }));
    await flush();
    await reply('reuse');
    await idle();
    assert.deepEqual((await snap()).ids, []);
    await act('');
    await click('#actions [aria-label="重新加入"]');
    await idle();
    await assertDraft([1], 2);
  });
  check('a receipt with different attachments requires a fresh snapshot', async () => {
    await act('differentReceipt');
    await take();
    await act('');
    await recheck();
    await take();
    await assertDraft([1, 0, 2], 1);
  });
  for (const mode of ['echoDenied', 'echoFormat', 'badUpdateId', 'nestedUpdateError']) {
    check('an inconsistent receipt cannot authorize a second write: ' + mode, async () => {
      await act(mode);
      await take();
      const state = await snap();
      assert.equal(state.ready, false);
      assert.match(state.notice, /重新核对草稿/);
      await act('');
      if (!state.disabled) await take();
      assert.equal(await page.evaluate(() => st.writes.length), 2);
      assert.deepEqual((await snap()).ids, (await saves()).slice(0, 2).map(c => c.clip));
    });
  }
  check('mixed save errors and transport errors keep the original take for retry', async () => {
    for (const mode of ['partialSave', 'mixedSave']) {
      await act(mode);
      await take();
      const retry = find('#actions [aria-label="重试保存"]');
      assert(await retry.isVisible(), mode);
      const initial = (await saves()).at(-1);
      await act('');
      await retry.click();
      await idle();
      assert.deepEqual((await saves()).at(-1), initial);
    }
    await assertDraft([0, 1, 3], 1);
  });
  check('a malformed prompt result cannot show the draft as ready', async () => {
    await cleared();
    await flush();
    await act('invalidContent');
    await take();
    assert.equal((await snap()).ready, false);
    await act('');
    await click('#actions [aria-label="填入提示词"]');
    await idle();
    await assertDraft([1], 2);
  });
  check('a legacy frame reload retains the batch count without attachment details', async () => {
    await click('#stage');
    await idle();
    await reload();
    await idle();
    const saved = await frame.evaluate(() => JSON.stringify(history.state));
    assert(!saved?.includes((await saves())[0].clip));
    await take();
    await click('#stage');
    await flush();
    await idle();
    assert.equal(await page.evaluate(() => st.messages.length), 1);
    await click('#actions [aria-label="还在，追加录音"]');
    await idle();
    assert.equal((await snap()).prompts, 1);
    assert.equal(await page.evaluate(() => st.messages.at(-1).at(-1).title), '录音 02.webm');
  }, true);
  check('a malformed text error cannot lock the recorder without a retry', async () => {
    await act('emptyError');
    await take();
    assert(await find('#actions [aria-label="重试保存"]').isVisible());
    await act('');
    await click('#actions [aria-label="重试保存"]');
    await idle();
    await assertDraft([0, 1], 1);
  });
  check('the safe message capability cannot be a string', async () => {
    await page.evaluate(() => { st.badCapability = true; });
    await reload();
    await frame.waitForFunction(() => document.querySelector('#phase').textContent !== '正在连接');
    assert(await find('#record').isDisabled());
    assert.match((await snap()).notice, /缺少安全草稿接口/);
  });
  check('a legacy context change cancels an in-flight stage without losing files', async () => {
    await act('delayLibrary');
    await click('#stage');
    await waitingFor('library');
    await page.evaluate(() => sendAgain({ content: [] }));
    await flush();
    await act('');
    await reply('library');
    await idle();
    const s = await snap();
    assert.deepEqual([s.prompts, s.queue], [0, 1]);
    await click('#stage');
    await idle();
    assert.equal((await snap()).prompts, 1);
  }, true);
  check('an unsolicited partial replacement cannot silently restore a removed clip', async () => {
    await take();
    await page.evaluate(() => {
      st.earlier = st.ctx.content;
      st.ctx = { content: st.earlier.slice(1), updateId: 'edit' };
      sendAgain(st.ctx);
    });
    await flush();
    await assertDraft([1], 1);
    await page.evaluate(() => sendAgain({ content: st.earlier, updateId: 'new-id' }));
    await flush();
    await recheck();
    await take();
    await assertDraft([1, 2], 1);
  });
  check('a replayed empty receipt cannot settle a rejected later removal', async () => {
    await act('emptyObjectId');
    await removeLast();
    await page.evaluate(() => { st.late = { content: [], updateId: 'u' + st.n }; });
    await act('');
    await take();
    await click('#actions [aria-label="填入提示词"]');
    await idle();
    await assertDraft([1], 2);
    await act('rejectClear');
    await click('#clips button:last-child');
    await waitingFor('clear');
    await page.evaluate(() => sendAgain(st.late));
    await flush();
    await reply('clear');
    await idle();
    await assertDraft([1], 2);
    await act('');
    await take();
    await assertDraft([1, 2], 2);
  });
  check('a structured refusal after a removal echo cannot prove the text was cleared', async () => {
    await act('echoDenied');
    await removeLast();
    await act('');
    await take();
    const s = await snap();
    assert.deepEqual([s.ready, s.prompts], [false, 1]);
    await click('#actions [aria-label="已有提示词"]');
    await assertDraft([1], 1);
  });
  check('a legacy reload asks which batch was applied after a lost receipt', async () => {
    await click('#stage');
    await idle();
    await take();
    await click('#stage');
    await act('committed');
    await click('#actions [aria-label="还在，追加录音"]');
    await find('#notice').filter({ hasText: '未确认草稿结果' }).waitFor();
    await reload();
    await idle();
    await act('');
    await take();
    await click('#stage');
    await find('#actions [aria-label="已有 1 段，追加录音"]').waitFor();
    assert.equal(await page.evaluate(() => st.messages.length), 2);
    await click('#actions [aria-label="已有 2 段，追加录音"]');
    await idle();
    assert.equal((await snap()).prompts, 1);
    assert.deepEqual(await page.evaluate(() => st.messages.map(m => m.at(-1).title)),
      ['录音 01.webm', '录音 02.webm', '录音 03.webm']);
  }, true);
  check('a malformed success block cannot discard a legacy batch', async () => {
    await act('invalidBlock');
    await click('#stage');
    await flush();
    await frame.waitForFunction(() => document.querySelector('#phase').textContent !== '加入草稿');
    const s = await snap();
    assert.deepEqual([s.queue, s.disabled, s.prompts], [1, true, 0]);
    await click('#stage');
    await click('#actions [aria-label="仍未加入"]');
    await act('');
    await click('#stage');
    await idle();
    assert.equal((await snap()).prompts, 1);
  }, true);
  check('a string cannot confirm that the local recording was deleted', async () => {
    await cleared();
    await flush();
    await click('#showFiles');
    await act('invalidDelete');
    await click('#local [aria-label^="删除本机"]');
    await click('#yes');
    await idle();
    await flush();
    assert.equal(await find('#local .row').count(), 1);
    assert.match((await snap()).notice, /未能确认删除/);
  });
  check('a matching notification can follow an acknowledgement without an ID', async () => {
    await cleared();
    await flush();
    await page.evaluate(() => { st.noAckId = true; });
    await take();
    await assertDraft([1], 2);
    await take();
    await assertDraft([1, 2], 2);
  });
  const replayClear = async () => {
    await page.evaluate(() => { sendAgain(null); sendAgain(null); });
    await flush();
  };
  const keepAfterClear = async () => {
    const state = await snap();
    assert(state.disabled && !state.ready);
    assert.match(state.notice, /输入框已清空/);
    await click('#actions [aria-label="沿用当前草稿"]');
  };
  for (const mode of ['', 'emptyObjectId']) {
    check('replayed null after an acknowledged removal cannot discard a later take: ' +
        (mode || 'null'), async () => {
      await act(mode);
      await removeLast();
      await act('');
      // An idle empty list has nothing to lose. A duplicate notification
      // also says nothing about whether the previous prompt survived.
      await replayClear();
      assert.equal((await snap()).disabled, false);
      await take();
      const before = await snap();
      assert.deepEqual([before.prompts, before.ready], [1, false]);
      await click(mode ? '#actions [aria-label="填入提示词"]' : '#actions [aria-label="已有提示词"]');
      const prompts = mode ? 2 : 1;
      await assertDraft([1], prompts);
      for (let i = 0; i < 2; i++) {
        await replayClear();
        const s = await snap();
        assert.deepEqual(s.rows, s.ids);
        assert.equal(await page.evaluate(() => st.writes.length), 3);
        await keepAfterClear();
        await assertDraft([1], prompts);
      }
      await take();
      await assertDraft([1, 2], prompts);
      await cleared();
      await flush();
      await click('#actions [aria-label="输入框已清空"]');
      await take();
      await assertDraft([3], prompts + 1);
      // Once a real clear is confirmed, ordinary follow-ups stay automatic.
      await cleared();
      await flush();
      await take();
      await assertDraft([4], prompts + 2);
    });
  }
  check('the removal guard survives a reload without retaining file identities', async () => {
    await removeLast();
    await take();
    await click('#actions [aria-label="已有提示词"]');
    await reload();
    await idle();
    const saved = await frame.evaluate(() => JSON.stringify(history.state));
    for (const item of await saves()) assert(!saved.includes(item.clip));
    await click('#actions [aria-label="已有提示词"]');
    await replayClear();
    await keepAfterClear();
    await take();
    await assertDraft([1, 2], 1);
  });
  check('an anonymous clear during a later save keeps the new recording local', async () => {
    await removeLast();
    await act('delaySave');
    await take('save');
    await replayClear();
    await reply('save');
    await flush();
    await keepAfterClear();
    await idle();
    const s = await snap();
    assert.deepEqual([s.files, s.queue, s.ctx, s.prompts], [2, 0, 0, 1]);
    await act('');
    await click('#showFiles');
    await click('#local [aria-label="加入当前草稿"]');
    await click('#actions [aria-label="已有提示词"]');
    await assertDraft([1], 1);
  });
  check('an anonymous clear during a later write needs a snapshot before another append', async () => {
    await removeLast();
    await act('delaySync');
    await take('sync');
    await replayClear();
    await reply('sync');
    await flush();
    await keepAfterClear();
    await act('');
    await recheck();
    await take();
    await assertDraft([1, 2], 1);
  });
  check('an anonymous clear cannot settle a second rejected panel removal', async () => {
    await removeLast();
    await take();
    await click('#actions [aria-label="已有提示词"]');
    await act('rejectClear');
    await click('#clips button:last-child');
    await waitingFor('clear');
    await replayClear();
    await reply('clear');
    await flush();
    await keepAfterClear();
    if (await find('#actions [aria-label="已有提示词"]').isVisible())
      await click('#actions [aria-label="已有提示词"]');
    await assertDraft([1], 1);
    await act('');
    await take();
    await assertDraft([1, 2], 1);
  });
  // The virtual clock belongs to the browser context. Install it only after
  // all real-time recorder and message tests have run.
  check('a cleared draft stays empty after the update times out and its echo arrives', async () => {
    await page.clock.install();
    for (const missing of ['', 'ack', 'echo', 'both']) {
      if (missing) {
        await reset(false);
        await take();
      }
      await act('delaySync');
      await take('sync');
      assert.equal((await snap()).ctx, 2);
      await cleared();
      await flush();
      await page.clock.fastForward(16000);
      await idle();
      assert.equal((await snap()).queue, 0);
      await page.evaluate((key) => {
        st.noAckId = key === 'ack' || key === 'both';
        st.noEchoId = key === 'echo' || key === 'both';
        answer('sync');
      }, missing);
      await flush();
      const state = await snap();
      assert.deepEqual([state.queue, state.ctx, state.input], [0, 0, 0], missing);
      if (!missing) {
        await act('');
        await take();
        await assertDraft([2], 2);
      }
    }
  });
  let failures = 0;
  try {
    for (const { name, run, legacy } of tests) {
      try {
        errors.length = 0;
        await reset(legacy);
        await take();
        const baseline = await snap();
        assert.equal(baseline.queue, 1, 'Fixture must first record one clip');
        assert.equal(baseline.ctx, legacy ? 0 : 1, 'Incorrect initial context');
        assert.equal(baseline.focus, 'INPUT', 'Initial recording must preserve the composer focus');
        assert.equal(baseline.prompts, legacy ? 0 : 1, 'Incorrect initial prompt count');
        await run();
        assert.deepEqual(errors, []);
        console.log('PASS', name);
      } catch (e) {
        failures++;
        console.error('FAIL', name, ' ', e.message);
      }
    }
  } finally {
    await browser.close();
    h.close();
    shell.close();
  }
  process.exitCode = failures ? 1 : 0;
}
process.exitCode = 1;
main().catch((e) => {
  console.error(e.stack);
  process.exit(1);
});
