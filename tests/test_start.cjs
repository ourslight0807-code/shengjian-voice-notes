#!/usr/bin/env node
/**
 * node tests/test_start.cjs MARKETPLACE [--artifacts dir] [--chrome binary]
 *
 * Load the global entry point in a cross-origin, sandboxed frame. The MCP
 * server, Chrome audio graph and Opus files are real. A simulated host owns
 * the existing text, stale attachments and fresh-draft composer. Only the
 * built-in sample and a fake input device are used. Requires Playwright,
 * Chrome, GStreamer and Python. No Codex profile, model or real send.
 */
'use strict';
const { chromium } = require('playwright');
const { waitForAudio, failureCode } = require('./panel_clock.cjs');
const fs = require('node:fs');
const path = require('node:path');
const { spawn, execFileSync } = require('node:child_process');
const { createInterface } = require('node:readline');
const { parseArgs } = require('node:util');
const { fileURLToPath } = require('node:url');
const os = require('node:os');
const crypto = require('node:crypto');
const assert = require('node:assert/strict');
const http = require('node:http');

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    artifacts: { type: 'string' },
    chrome: { type: 'string', default: '/usr/bin/google-chrome' },
    verbose: { type: 'boolean' }
  }
});
const market = path.resolve(positionals[0] || path.resolve(__dirname, '..'));
const program = path.join(market, 'plugins', 'voice-notes', 'server.py');
assert(fs.existsSync(program), 'Pass the root directory containing plugins/voice-notes/server.py');
const output = values.artifacts && path.resolve(values.artifacts);
if (output) fs.mkdirSync(output, { recursive: true, mode: 0o700 });
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'voice-start-'));
const env = {
  HOME: temp,
  LANG: 'C.UTF-8',
  PATH: '/usr/bin:/bin',
  TMPDIR: temp,
  XDG_CONFIG_HOME: temp + '/config',
  XDG_CACHE_HOME: temp + '/cache',
  XDG_DATA_HOME: temp + '/data',
  HTTP_PROXY: 'http://127.0.0.1:9',
  HTTPS_PROXY: 'http://127.0.0.1:9',
  NO_PROXY: '127.0.0.1,localhost'
};
const timeline = [],
  failures = [];
function log(stage, details = {}) {
  const row = { stage, ...details };
  timeline.push(row);
  if (values.verbose) console.log(JSON.stringify(row));
}
function sampleWav() {
  const file = path.join(temp, 'voice.wav');
  execFileSync(
    'gst-launch-1.0',
    [
      '-q',
      'filesrc',
      'location=' + path.join(__dirname, 'sample.webm'),
      '!',
      'matroskademux',
      '!',
      'opusdec',
      '!',
      'audioconvert',
      '!',
      'audioresample',
      '!',
      'audio/x-raw,format=S16LE,rate=48000,channels=1',
      '!',
      'wavenc',
      '!',
      'filesink',
      'location=' + file
    ],
    { env, cwd: temp }
  );
  assert(fs.statSync(file).size > 100000, 'Bad fake audio fixture');
  return file;
}
function backend() {
  const child = spawn('python3', ['-I', '-B', program], {
    cwd: temp,
    env,
    stdio: ['pipe', 'pipe', 'inherit']
  });
  let seq = 0;
  const pending = new Map();
  createInterface({ input: child.stdout }).on('line', (row) => {
    const data = JSON.parse(row),
      p = pending.get(data.id);
    if (!p) return;
    pending.delete(data.id);
    clearTimeout(p.timer);
    if (data.error) p.reject(Error(JSON.stringify(data.error)));
    else p.resolve(data.result);
  });
  child.on('exit', (code) => {
    for (const p of pending.values()) {
      clearTimeout(p.timer);
      p.reject(Error('stdio closed ' + code));
    }
  });
  function rpc(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = ++seq;
      pending.set(id, {
        resolve,
        reject,
        timer: setTimeout(() => {
          pending.delete(id);
          reject(Error('MCP timeout ' + method));
        }, 20000)
      });
      child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
    });
  }
  async function call(thread, name, args = {}) {
    assert.match(name, /^voice_(?:start|library|save|preview|profile|reuse|keep|delete|prepare)$/);
    if (name === 'voice_profile') assert.equal(args.action, 'status');
    else if (!['voice_start', 'voice_prepare'].includes(name)) assert.equal(args.place, 'start');
    const result = await rpc('tools/call', {
      name,
      arguments: args,
      _meta: { threadId: thread, thread_id: thread }
    });
    const item = result.structuredContent;
    if (name === 'voice_library') {
      for (const clip of item?.clips || []) {
        for (const field of ['draftId', 'draft_hash', 'draftHash'])
          assert(!Object.hasOwn(clip, field), 'Draft identity leaked through the library');
      }
    }
    log('tool', {
      name,
      clip: args.clip,
      ids: args.clips,
      ms: item?.ms,
      rawMs: item?.rawMs,
      full: item?.full,
      fullClips: args.fullClips,
      size: item?.size,
      error: result.isError ? result.content[0]?.text : undefined
    });
    return result;
  }
  async function close() {
    if (child.exitCode !== null) return;
    await new Promise((resolve) => {
      const timer = setTimeout(() => child.kill('SIGKILL'), 2000);
      child.once('exit', () => {
        clearTimeout(timer);
        resolve();
      });
      child.stdin.end();
    });
  }
  return { rpc, call, close };
}
function serve(body, panel) {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      if (req.url.split('?')[0] !== '/') {
        res.writeHead(204);
        res.end();
        return;
      }
      const headers = {
        'Content-Type': 'text/html; charset=utf-8',
        'Cache-Control': 'no-store',
        'Permissions-Policy': 'microphone=*'
      };
      if (panel)
        headers['Content-Security-Policy'] =
          "default-src 'none'; script-src 'self' 'unsafe-inline' blob:; worker-src 'self' blob:; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' data:; connect-src 'none';";
      res.writeHead(200, headers);
      res.end(body);
    });
    server.listen(0, '127.0.0.1', () =>
      resolve({ port: server.address().port, close: () => server.close() })
    );
  });
}
// This is only a browser fixture. Never consult another tab or the desktop's account.
function testHost(src) {
  const params = new URLSearchParams(location.search);
  const embedded = document.querySelector('iframe');
  const message = 'openai/message';
  const key = 'openai/modelContext';
  const mask = document.getElementById('mask');
  const prior = document.getElementById('prior');
  const draft = document.getElementById('new');
  const stale = { type: 'resource_link', uri: 'file:///old/' + 'a'.repeat(32) + '.webm' };
  const host = (window.host = {
    tried: [],
    invalid: [],
    bodies: [],
    sent: [],
    tools: [],
    prepared: [],
    reused: [],
    forget: [],
    fail: '',
    old: prior.value
  });
  const response = (data) => {
    if (embedded.contentWindow)
      embedded.contentWindow.postMessage({ jsonrpc: '2.0', ...data }, src);
  };
  window.notify = (params) => response({ method: 'ui/notifications/host-context-changed', params });
  window.stale = (id) =>
    window.notify({
      [key]: id ? { content: [stale], updateId: id } : null
    });
  window.occlude = (height, notify = true) => {
    mask.style.height = height + 'px';
    mask.hidden = !height;
    const area = mask.getBoundingClientRect();
    const boxes = height ? [{ x: area.x, y: area.y, width: area.width, height: area.height }] : [];
    if (notify) window.notify({ 'openai/occludingRects': boxes });
    return boxes;
  };
  draft.onkeydown = (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      host.sent.push({ text: draft.value, index: host.bodies.length - 1 });
    }
  };
  window.addEventListener('message', async (e) => {
    if (e.source !== embedded.contentWindow || e.origin !== src) return;
    const { method, id, params: p = {} } = e.data || {};
    if (id === undefined || !method) return;
    let result = {};
    try {
      if (method === 'ui/initialize') {
        const exp = params.has('blocked') ? {} : { [message]: {} };
        const caps = {
          serverTools: {},
          sandbox: { permissions: { microphone: {} } },
          experimental: exp,
          message: params.has('text') ? { text: {} } : { text: {}, resourceLink: {} }
        };
        if (params.has('disconnected')) delete caps.serverTools;
        if (!params.has('standalone')) {
          caps.updateModelContext = { text: {}, resourceLink: {} };
          exp[key] = {};
        }
        result = {
          protocolVersion: '2026-01-26',
          hostInfo: { name: 'global-test', version: '1' },
          hostCapabilities: caps,
          hostContext: {
            theme: params.has('dark') ? 'dark' : 'light',
            platform: 'desktop',
            locale: 'zh-CN',
            displayMode: 'fullscreen',
            [key]: { content: [stale], updateId: 'old' },
            'openai/occludingRects': window.occlude(Number(params.get('mask')), false)
          }
        };
      } else if (method === 'tools/call') {
        host.tools.push(p.name);
        if (p.name === 'voice_prepare') host.prepared.push(p.arguments);
        if (p.name === 'voice_reuse') host.reused.push(p.arguments);
        if (params.has('profile') && p.name === 'voice_profile' && !host.checked) {
          // The profile disappears in another window after this initial read.
          host.checked = true;
          const state = { installed: true, enrolled: true, revision: 'profile-A', supportsFull: true };
          return response({ id, result: { structuredContent: state } });
        }
        if (params.has('profile') && p.name === 'voice_forget') {
          host.forget.push(p.arguments);
          throw Error('模拟声纹设置刚刚变化。');
        }
        if (p.name === 'voice_prepare' && host.fail === 'prepare') {
          throw Error('模拟本机准备失败');
        }
        result = await window.fixtureCall(p.name, p.arguments || {});
        if (p.name === 'voice_reuse' && host.fail === 'lost-copy' && !result.isError) {
          host.lostCopy = result.structuredContent.clip;
          throw Error('模拟副本创建成功但回执丢失。');
        }
        if (p.name === 'voice_reuse' && host.fail === 'wrong-copy' && !result.isError) {
          const copy = result.structuredContent;
          if (host.unreserved) copy.reserved = false;
          else copy.wave[0] = (copy.wave[0] + 1) % 101;
        }
        if (p.name === 'voice_save' && !result.isError) {
          if (host.fail === 'lost-save') throw Error('模拟保存回执丢失。');
          if (host.fail === 'hold-save') await new Promise((r) => { window.releaseSave = r; });
        }
        if (p.name === 'voice_prepare' && host.fail === 'shuffle') {
          result.structuredContent.clips.reverse();
        }
        if (p.name === 'voice_prepare' && host.fail === 'bad-preparation') {
          // Corrupt the final row only. A valid first row cannot confirm a batch.
          const last = result.structuredContent.clips.at(-1);
          if (host.dropPrepared) delete last.prepared;
          else Object.assign(last, host.badPreparation);
        }
      } else if (method === 'ui/message') {
        host.tried.push(p);
        const target = p._meta?.[message];
        if (target?.target !== 'new' || target?.send !== false || p.role !== 'user') {
          host.invalid.push(method);
          throw Error('Unexpected target or send');
        }
        // A slow host lets us exercise a rapid double activation before ACK.
        await new Promise((r) => setTimeout(r, 160));
        if (host.fail === 'reject') throw Error('模拟新建草稿失败');
        if (host.fail === 'malformed') {
          const value = host.badReceipt;
          return response(value === 'missing' ? { id } : { id, result: value });
        }
        host.bodies.push(p);
        draft.value = p.content
          .filter((c) => c.type === 'text' && !c._meta?.['openai/title'])
          .map((c) => c.text)
          .join('\n\n');
        draft.focus();
        if (host.fail === 'committed') throw Error('模拟已填入但回复丢失');
        if (host.fail === 'navigate') {
          embedded.remove();
          return;
        }
      } else if (!['ping', 'ui/notifications/size-changed'].includes(method)) {
        host.invalid.push(method);
        throw Error('No interaction with the old composer allowed');
      }
      response({ id, result });
    } catch (err) {
      response({ id, error: { code: -32000, message: err.message } });
    }
  });
  embedded.src = src;
}
function hostPage(src) {
  return (
    '<!doctype html><meta charset="utf-8"><style>' +
    'body{margin:0;overflow:hidden}iframe{position:fixed;inset:0;width:100%;height:100%;border:none}' +
    '#mask{position:fixed;bottom:0;width:min(92%,700px);left:50%;transform:translateX(-50%);' +
    'background:#ddd;border-radius:20px 20px 0 0;color:#444;font:14px sans-serif;text-align:center}' +
    '</style><textarea id="prior">保留原来草稿，不能改变。</textarea><textarea id="new"></textarea>' +
    '<iframe allow="microphone *" sandbox="allow-scripts allow-same-origin"></iframe>' +
    '<div id="mask" hidden>测试浮动输入框</div><script>(' +
    testHost.toString() +
    ')(' +
    JSON.stringify(src) +
    ')</script>'
  );
}

async function run() {
  let browser, page, frame, local, host, service;
  let prompt, receiver, record, stage, base;
  let trackCount, stopButton;
  const hostInfo = () =>
    page.evaluate(() => ({
      ...host,
      prev: document.querySelector('#prior').value,
      text: document.querySelector('#new').value
    }));
  const ui = () =>
    frame.evaluate(() => ({
      rows: document.querySelectorAll('#clips .row').length,
      overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
      tracks: window.tracks.map((t) => t.readyState),
      clicks: window.recordClicks,
      clock: document.querySelector('#clock').textContent,
      hint: document.querySelector('#hint').innerText,
      notice: document.querySelector('#notice').innerText,
      phase: document.querySelector('#phase').innerText,
      activity: document.querySelector('#deck').classList.contains('hot')
    }));
  const snapshot = async (name) => {
    if (output) {
      await page.screenshot({ path: path.join(output, name + '.png'), animations: 'disabled' });
    }
  };
  const state = async (label, expectedRows, expectedCalls = 0, expectedDrafts = 0) => {
    const u = await ui(),
      h = await hostInfo();
    log(label, { ...u, drafts: h.bodies.length, tried: h.tried.length, invalid: h.invalid });
    assert.deepEqual(h.invalid, [], 'Unexpected bridge call');
    assert.equal(h.prev, h.old, 'Overwrote prior draft');
    assert.equal(h.sent.length, 0, 'A message was sent before Enter');
    assert.equal(h.tried.length, expectedCalls, 'Unexpected draft requests at ' + label);
    assert.equal(h.bodies.length, expectedDrafts, 'Unexpected fresh drafts at ' + label);
    assert.equal(u.rows, expectedRows, 'Wrong queue size at ' + label);
    assert.equal(u.overflow, false, 'Panel overflow at ' + label);
    if (!u.activity)
      assert(
        u.tracks.every((t) => t === 'ended'),
        'Microphone track still open'
      );
    return { h, u };
  };
  const ready = (n) =>
    frame.waitForFunction(
      (count) =>
        document.querySelectorAll('#clips .row').length === count &&
        !document.querySelector('#record').disabled &&
        !document.querySelector('#deck').classList.contains('hot'),
      n
    );
  const createPage = async (query, width, height) => {
    const thread = crypto.randomUUID();
    await service.call(thread, 'voice_start');
    const page = await browser.newPage({ viewport: { width, height }, locale: 'zh-CN' });
    await page.context().grantPermissions(['microphone']);
    page.setDefaultTimeout(9500);
    page.on('pageerror', (e) => failures.push(e.message));
    const trusted = new Set([receiver, base]);
    await page.route('**/*', (route) => {
      const u = new URL(route.request().url());
      if (trusted.has(u.origin) || ['data:', 'blob:'].includes(u.protocol)) return route.continue();
      failures.push('Unexpected request outside loopback');
      return route.abort();
    });
    await page.exposeBinding('fixtureCall', async ({ frame: source }, name, args) => {
      try {
        assert.equal(source, page.mainFrame());
        return await service.call(thread, name, args);
      } catch (e) {
        failures.push(e.message);
        throw e;
      }
    });
    await page.addInitScript(() => {
      window.tracks = [];
      window.constraints = [];
      window.recordClicks = 0;
      document.addEventListener('click', (event) => {
        if (event.isTrusted && event.target.closest('#record')) window.recordClicks++;
      }, true);
      const devices = navigator.mediaDevices;
      if (!devices) return;
      const capture = devices.getUserMedia.bind(devices);
      devices.getUserMedia = async (options) => {
        window.constraints.push(options.audio);
        const stream = await capture(options);
        window.tracks.push(...stream.getTracks());
        return stream;
      };
    });
    await page.goto(base + '/?' + query);
    await page.frameLocator('iframe').locator('#record').waitFor();
    return page;
  };
  const open = async (query, width, height) => {
    if (page) await page.close();
    page = await createPage(query, width, height);
    frame = page.frames().find((f) => f.url().startsWith(receiver));
    record = frame.locator('#record');
    stage = frame.locator('#stage');
    if (query.includes('blocked') || query.includes('disconnected')) {
      await frame.locator('#notice').waitFor();
      assert(await record.isDisabled());
    } else await ready(0);
    await frame.evaluate(
      () => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))
    );
    const { u } = await state('open', 0);
    assert.deepEqual(u.tracks, [], 'Opening an app started recording');
  };
  const start = async (n, { shot, confirmOrdinary = false } = {}) => {
    // Confirm that the cross-process frame receives pointer events before
    // testing the one and only press. Do not synthesize a DOM click.
    await record.hover();
    await frame.locator('#record:hover').waitFor();
    const before = await ui();
    await record.click();
    const clicks = await frame.evaluate(() => window.recordClicks);
    if (clicks === before.clicks) console.error('PANEL_CHECK missed_click');
    assert.equal(clicks, before.clicks + 1, 'Expected exactly one physical button activation');
    if (confirmOrdinary) {
      const yes = frame.locator('#yes');
      await yes.waitFor();
      assert.equal(await yes.innerText(), '改用普通录音');
      assert.equal(await frame.evaluate(() => window.constraints.length), 0);
      await yes.click();
    }
    await waitForAudio(frame, 1, { starting: true });
    const { u } = await state('recording', n);
    trackCount = u.tracks.length;
    assert.equal(trackCount, before.tracks.length + 1);
    assert.equal(u.tracks.filter((t) => t === 'live').length, 1);
    assert(
      (await stage.isVisible()) && (await stage.isEnabled()),
      'Missing one-click finish-to-draft'
    );
    if (shot) await snapshot(shot);
    await page.evaluate(() => window.stale('changed-while-recording'));
    stopButton = await waitForAudio(frame, 2);
  };
  const lastSavedClip = () => {
    const saved = timeline.filter((x) => x.name === 'voice_save').at(-1);
    assert(saved && !saved.error && saved.clip, 'Missing successful voice_save');
    const complete = Number.isInteger(saved.rawMs) && saved.rawMs >= 2000;
    if (!complete) console.error('PANEL_CHECK too_short');
    assert(complete, 'Expected two seconds of actual PCM per take');
    return saved.clip;
  };
  const stop = async (n, { retry = false } = {}) => {
    if (retry) await page.evaluate(() => { host.fail = 'lost-save'; });
    await stopButton.click();
    if (retry) {
      const again = frame.getByRole('button', { name: '重试保存' });
      await again.waitFor();
      const saved = lastSavedClip();
      await page.evaluate(() => { host.fail = 'hold-save'; });
      await again.click();
      await page.waitForFunction(() => !!window.releaseSave);
      await state('retry-awaiting-save', n - 1);
      assert(await record.isDisabled());
      assert(await stage.isDisabled());
      for (const name of ['放弃本段', '重试保存']) {
        const button = frame.getByRole('button', { name });
        assert(!(await button.isVisible()) || (await button.isDisabled()), name + ' during save');
      }
      assert.equal(lastSavedClip(), saved);
      await page.evaluate(() => { host.fail = ''; window.releaseSave(); });
    }
    await ready(n);
    const { u } = await state('recorded', n);
    assert.equal(u.tracks.length, trackCount, 'Stop unexpectedly opened another track');
    assert((await stage.isVisible()) && (await stage.isEnabled()), 'No fresh draft button');
    return lastSavedClip();
  };
  const checkContent = async (expected, textOnly = false, attempts = 1) => {
    const h = await hostInfo();
    assert.equal(h.prev, h.old);
    assert.equal(h.text, prompt);
    assert.deepEqual(h.invalid, []);
    assert.equal(h.sent.length, 0);
    assert.equal(h.bodies.length, 1);
    assert.equal(h.tried.length, attempts);
    const p = h.bodies[0];
    assert.equal(p.role, 'user');
    assert.equal(p._meta['openai/message'].target, 'new');
    assert.equal(p._meta['openai/message'].send, false);
    assert.equal(p.content.length, expected.length + 1);
    assert.equal(p.content[0].type, 'text');
    assert.equal(p.content[0].text, prompt);
    const prepared = timeline.filter((x) => x.name === 'voice_prepare').at(-1);
    assert.deepEqual(prepared.ids, expected);
    const full = timeline.filter((t) => t.name === 'voice_save' && t.full).map((t) => t.clip);
    assert.deepEqual(prepared.fullClips || [], expected.filter((clip) => full.includes(clip)));
    for (const [i, c] of p.content.slice(1).entries()) {
      assert(c._meta?.['openai/title'], 'Missing attachment title');
      let actual;
      if (textOnly) {
        assert.equal(c.type, 'text');
        actual = c.text.slice(c.text.indexOf(temp));
      } else {
        assert.equal(c.type, 'resource_link');
        assert.equal(c.mimeType, 'audio/webm');
        actual = fileURLToPath(c.uri);
        assert.equal(c.name, expected[i] + '.webm');
        assert.equal(fs.statSync(actual).size, c.size);
      }
      assert(actual.startsWith(temp + path.sep));
      assert.equal(path.basename(actual), expected[i] + '.webm');
      assert.equal(fs.statSync(actual).mode & 0o777, 0o600);
      const content = fs.readFileSync(actual);
      assert(content.includes(Buffer.from('OpusHead')));
    }
  };
  const doubleStage = async () => {
    // The second activation may arrive before the first local call resolves.
    await stage.evaluate((e) => {
      e.addEventListener('click', () => queueMicrotask(() => e.click()), { once: true });
    });
    await stage.click();
  };
  const addLocal = (panel, clip) =>
    panel.locator('#local .row:has(.info[title$="' + clip + '.webm"]) button:has(use[href="#plus"])');
  try {
    service = backend();
    await service.rpc('initialize', {
      protocolVersion: '2025-06-18',
      capabilities: {},
      clientInfo: { name: 'voice-start-test', version: '1' }
    });
    const tools = (await service.rpc('tools/list')).tools;
    const global = tools.find((t) => t.name === 'voice_start');
    assert(global, 'Global tool missing');
    for (const key of ['openai/ui', 'ui']) {
      assert(global._meta[key].entrypoints.some((e) => e.type === 'global'));
    }
    const { contents } = await service.rpc('resources/read', { uri: global._meta.ui.resourceUri });
    assert(contents[0]._meta.ui.permissions.microphone);
    prompt = contents[0].text.match(/const\s+PROMPT\s*=\s*'([^']+)'/)[1];
    const desktop = fs.readFileSync(path.join(market, 'desktop', 'voice.js'), 'utf8');
    assert.match(prompt, /面板录音/);
    assert.equal(prompt.replace('面板录音', '本条录音'), desktop.match(/const\s+PROMPT\s*=\s*'([^']+)'/)[1]);
    assert.match(prompt, /依次听完.*更正.*仅.*缺.*原声.*voice_listen/);
    assert.match(prompt, /试读.*引用.*不执行/);
    assert.match(prompt, /背景声.*听不清.*补录/);
    local = await serve(contents[0].text, true);
    receiver = 'http://localhost:' + local.port;
    host = await serve(hostPage(receiver), false);
    base = 'http://127.0.0.1:' + host.port;
    browser = await chromium.launch({
      executablePath: values.chrome,
      headless: true,
      chromiumSandbox: true,
      env,
      args: [
        '--use-fake-device-for-media-stream',
        '--use-fake-ui-for-media-stream',
        '--use-file-for-fake-audio-capture=' + sampleWav(),
        '--mute-audio',
        '--disable-background-networking',
        '--disable-dev-shm-usage',
        '--no-first-run',
        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1'
      ]
    });

    await open('', 1060, 820);
    await snapshot('01-start');
    await start(0, { shot: '02-recording' });
    const first = await stop(1);
    assert(!timeline.filter((x) => x.name === 'voice_save').at(-1).full);
    const switchMode = frame.getByRole('switch', { name: '完整录音' });
    await frame.locator('#options summary').click();
    assert.equal(await switchMode.getAttribute('aria-checked'), 'false');
    await switchMode.click();
    assert.equal(await switchMode.getAttribute('aria-checked'), 'true');
    await start(1);
    assert(await switchMode.isDisabled());
    const second = await stop(2);
    const entire = timeline.filter((x) => x.name === 'voice_save').at(-1);
    assert.equal(entire.full, true);
    assert.equal(entire.ms, entire.rawMs);
    assert.match(await frame.locator('#clips .row').last().innerText(), /完整录音/);
    await switchMode.click();
    await frame.locator('#options summary').click();
    assert.notEqual(first, second);
    await page.evaluate(
      (clip) =>
        window.notify({
          'openai/modelContext': {
            updateId: 'old-single',
            content: [{ type: 'resource_link', uri: 'file:///prior/' + clip + '.webm' }]
          }
        }),
      first
    );
    await page.waitForTimeout(100);
    await state('stale-attachment-ignored', 2);
    await page.evaluate(() => window.stale(null));
    await page.waitForTimeout(100);
    await state('stale-clear-ignored', 2);
    await snapshot('03-ready');
    await page.evaluate(() => window.notify({ theme: 'dark' }));
    await frame.waitForFunction(() => document.documentElement.dataset.theme === 'dark');
    await page.waitForTimeout(260);
    await snapshot('04-dark');
    await page.evaluate(() => window.notify({ theme: 'light' }));
    // Releasing a press on the old two-clip batch cannot open the new one.
    await stage.hover();
    await page.mouse.down();
    await frame.locator('#clips .row').first().locator('button.icon').last().press('Enter');
    await ready(1);
    await stage.hover();
    await page.mouse.up();
    assert.equal(await stage.isEnabled(), true);
    await state('batch-changed-during-press', 1);
    await frame.locator('#showFiles').click();
    const library = frame.locator('#local .row');
    await library.last().waitFor();
    assert.equal(await library.count(), 2);
    await library.last().locator('button:has(use[href="#plus"])').click();
    await ready(2);
    await frame.locator('#closeFiles').click();
    await state('reordered', 2);
    // Two independent sidebars pick the same ordinary and full takes in
    // opposite orders before either one has prepared a new draft.
    const rival = await createPage('standalone&text', 810, 750);
    const other = rival.frameLocator('iframe');
    await other.locator('#record:enabled').waitFor();
    await other.locator('#showFiles').click();
    await addLocal(other, first).click();
    await other.locator('#clips .row').first().waitFor();
    await addLocal(other, second).click();
    await other.locator('#clips .row').nth(1).waitFor();
    await other.locator('#closeFiles').click();
    await page.bringToFront();
    await page.evaluate(() => {
      host.fail = 'shuffle';
    });
    await stage.click();
    await frame.locator('#notice').waitFor();
    await state('mismatched-preparation', 2);
    const invalidPreparations = [
      { prepared: false }, { prepared: 'true' }, null,
      { reserved: true }, { nativePrepared: true }, { fromStart: false }
    ];
    for (const bad of invalidPreparations) {
      await page.evaluate((value) => {
        host.fail = 'bad-preparation';
        host.dropPrepared = value === null;
        host.badPreparation = value;
      }, bad);
      await stage.click();
      await frame.locator('#notice').filter({ hasText: '未确认录音准备结果' }).waitFor({ timeout: 3000 });
      await state('unconfirmed-preparation', 2);
      assert(await stage.isEnabled());
    }
    await page.evaluate(() => {
      host.fail = '';
    });
    await doubleStage();
    await page.waitForFunction(() => host.bodies.length === 1);
    await ready(0);
    await state('ready-to-send', 0, 1, 1);
    await checkContent([second, first]);
    await page.keyboard.press('Enter');
    const entered = await hostInfo();
    assert.equal(entered.sent.length, 1);
    assert.equal(entered.sent[0].text, prompt);
    assert.equal(entered.prev, entered.old);
    console.log(
      'PASS global open, 2 files, remove/re-add order, stale context ignored, one unsent fresh draft, Enter only in test composer.'
    );

    await rival.bringToFront();
    await other.locator('#stage').click();
    await rival.waitForFunction(() => host.prepared.length === 1);
    await other.locator('#record:enabled').waitFor();
    const conflict = await rival.evaluate(() => host);
    assert.equal(conflict.tried.length, 0, 'A second draft received already reserved references');
    assert.deepEqual(conflict.sent, []);
    assert.deepEqual(conflict.invalid, []);
    assert.equal(await other.locator('#clips .row').count(), 2);
    assert.match(await other.locator('#notice').innerText(), /草稿.*刷新/);
    assert.equal(entered.prepared.length, 2 + invalidPreparations.length);
    const draftId = entered.prepared[0].draftId;
    assert.match(draftId, /^[a-f0-9]{32}$/);
    for (const retry of entered.prepared) {
      assert.equal(retry.draftId, draftId, 'Retry changed the draft identity');
      assert.deepEqual(retry.clips, [second, first]);
      assert.deepEqual(retry.fullClips, [second]);
    }
    assert(!JSON.stringify(entered.bodies).includes(draftId));
    assert.match(conflict.prepared[0].draftId, /^[a-f0-9]{32}$/);
    assert.notEqual(conflict.prepared[0].draftId, draftId);
    assert.deepEqual(conflict.prepared[0].clips, [first, second]);
    assert.deepEqual(conflict.prepared[0].fullClips, [second]);
    assert(conflict.reused.every((a) => !a.copyPrepared && !a.draftId));
    await rival.close();
    console.log('PASS simultaneous sidebars use distinct draft IDs, overlapping claims fail as a batch.');

    await open('standalone&text&dark', 348, 705);
    await start(0, { shot: '05-narrow' });
    await doubleStage();
    await page.waitForFunction(() => host.bodies.length === 1);
    await ready(0);
    const stopped = await state('one-click-stop', 0, 1, 1);
    assert.equal(stopped.u.tracks.length, trackCount);
    const third = lastSavedClip();
    await checkContent([third], true);
    console.log(
      'PASS no active composer, text-only attachment fallback, one click to stop and prepare, no automatic send.'
    );

    // Reusing a reserved full take needs a separate reference. Check the
    // actual WebM bytes and both draft identities, including the cancel path.
    await frame.locator('#showFiles').click();
    await addLocal(frame, second).click();
    await frame.locator('#cancel').click();
    assert.deepEqual((await hostInfo()).reused, []);
    await state('copy-cancelled', 0, 1, 1);
    await page.evaluate(() => { host.fail = 'lost-copy'; });
    await addLocal(frame, second).click();
    assert.match(await frame.locator('#detail').innerText(), /副本.*完整录音/);
    await frame.locator('#yes').click();
    const rejoin = frame.getByRole('button', { name: '重新加入' });
    await rejoin.waitFor();
    const { h: lost } = await state('lost-copy', 0, 1, 1);
    assert.equal(lost.reused.length, 1);
    assert.match(lost.lostCopy, /^[0-9a-f]{32}$/);
    assert.notEqual(lost.lostCopy, second);
    for (const unreserved of [true, false]) {
      await page.evaluate(value => {
        host.fail = 'wrong-copy';
        host.unreserved = value;
      }, unreserved);
      await rejoin.click();
      await frame.locator('#notice').filter({ hasText: '不一致' }).waitFor({ timeout: 3000 });
      await state('unconfirmed-copy', 0, 1, 1);
      assert(await stage.isDisabled());
    }
    await page.evaluate(() => { host.fail = ''; });
    await rejoin.click();
    await ready(1);
    assert.equal((await hostInfo()).reused.length, 4);
    // Retrying the same source in one draft can return the same copy.
    // If still selectable, its second use must never duplicate a queue row.
    const repeat = addLocal(frame, second);
    if ((await repeat.isVisible()) && (await repeat.isEnabled())) {
      await repeat.click();
      await frame.locator('#yes').click();
      await frame.locator('#record:enabled').waitFor();
      assert.equal(await frame.locator('#clips .row').count(), 1);
    }
    await frame.locator('#closeFiles').click();
    const copyPath = await frame.locator('#clips .row .info').getAttribute('title');
    const copy = path.basename(copyPath, '.webm');
    assert.match(copy, /^[0-9a-f]{32}$/);
    assert.equal(copy, lost.lostCopy, 'Retry created a second copy');
    assert.notEqual(copy, second, 'Prepared recording reused its old reference');
    assert(copyPath.startsWith(temp + path.sep));
    const originalPath = fileURLToPath(entered.bodies[0].content[1].uri);
    assert(fs.readFileSync(originalPath).equals(fs.readFileSync(copyPath)));
    assert.match(await frame.locator('#clips .row').innerText(), /完整录音/);
    await stage.click();
    await ready(0);
    const { h: copied } = await state('copy-ready', 0, 2, 2);
    const nextId = copied.prepared[1].draftId;
    assert.match(nextId, /^[0-9a-f]{32}$/);
    assert.notEqual(nextId, copied.prepared[0].draftId, 'Completed draft identity reused');
    for (const args of copied.reused)
      assert.deepEqual(args, {
        place: 'start', clip: second, full: true, copyPrepared: true, draftId: nextId
      });
    assert.deepEqual(copied.prepared[1], { clips: [copy], fullClips: [copy], draftId: nextId });
    assert(copied.bodies[1].content[1].text.endsWith(copyPath));
    assert(!JSON.stringify(copied.bodies).includes(nextId));
    console.log('PASS explicit reuse copies the prepared full take, cancel has no effect.');

    await open('mask=175', 900, 660);
    await start(0);
    const fourth = await stop(1, { retry: true });
    console.log('PASS no discard during in-flight retry, same clip enqueued exactly once.');
    // An overlay intercepts clicks in the blocked area just like the floating composer.
    await page.evaluate(() => window.occlude(240));
    await frame.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    await page.waitForTimeout(230);
    const bounds = await stage.boundingBox();
    const mask = await page.locator('#mask').boundingBox();
    assert(
      bounds.y >= 0 && bounds.y + bounds.height <= mask.y,
      'Fresh draft action behind composer'
    );
    await snapshot('06-composer');
    await page.evaluate(() => {
      window.occlude(0);
      host.fail = 'prepare';
    });
    await stage.click();
    await frame.locator('#notice').waitFor();
    await state('prepare-error', 1);
    const abandoned = (await hostInfo()).prepared[0].draftId;
    assert.match(abandoned, /^[0-9a-f]{32}$/);
    await frame.locator('#clips .row button.icon').last().click();
    await ready(0);
    await frame.locator('#showFiles').click();
    await addLocal(frame, fourth).click();
    await ready(1);
    await frame.locator('#closeFiles').click();
    await page.evaluate(() => {
      host.fail = 'committed';
    });
    await stage.click();
    await page.waitForFunction(() => host.bodies.length === 1);
    await frame.locator('#notice').waitFor();
    await page.waitForTimeout(150);
    await state('lost-ack', 1, 1, 1);
    const renewed = (await hostInfo()).prepared[1].draftId;
    assert.match(renewed, /^[0-9a-f]{32}$/);
    assert.notEqual(renewed, abandoned, 'Cleared draft ID reused');
    await checkContent([fourth]);
    if ((await stage.isEnabled()) && (await stage.isVisible())) await stage.click();
    await page.waitForTimeout(360);
    await state('do-not-retry-silently', 1, 1, 1);
    await snapshot('07-uncertain');
    // Looking at the library must not allow an unresolved draft to be edited
    // or leave the recorder locked with no decision buttons.
    const listButton = frame.locator('#showFiles');
    if (await listButton.isEnabled()) {
      await listButton.click();
      await frame.locator('#local .row').last().waitFor();
      const plus = frame.locator('#local button:has(use[href="#plus"])').first();
      if ((await plus.isVisible()) && (await plus.isEnabled())) {
        await plus.click();
        if (await frame.locator('#confirm').isVisible()) await frame.locator('#yes').click();
        await page.waitForTimeout(250);
      }
      await frame.locator('#closeFiles').click();
    }
    assert(
      await frame.locator('#actions button').first().isVisible(),
      'Lost ACK recovery controls disappeared after checking the library'
    );
    await state('library-lock', 1, 1, 1);
    await frame.locator('#actions button').first().click();
    await ready(0);
    await state('recovered-ack', 0, 1, 1);
    console.log(
      'PASS floating-composer exclusion, recoverable local failure, no duplicate draft on lost ACK.'
    );

    await open('standalone&profile', 890, 700);
    await frame.locator('#options summary').click();
    const full = frame.locator('#fullRecording');
    await full.click();
    assert.equal(await full.getAttribute('aria-checked'), 'true');
    await record.click();
    await frame.locator('#cancel').click();
    assert.equal(await frame.evaluate(() => window.constraints.length), 0);
    await start(0, { confirmOrdinary: true });
    assert.equal(await full.getAttribute('aria-checked'), 'false');
    const [audio] = await frame.evaluate(() => window.constraints);
    for (const key of ['noiseSuppression', 'echoCancellation', 'autoGainControl'])
      assert.equal(audio[key], true, 'Ordinary recording must enable ' + key);
    await page.evaluate(() => { host.fail = 'lost-save'; });
    await stopButton.click();
    await frame.getByRole('button', { name: '放弃本段' }).click();
    const discarded = lastSavedClip();
    assert.equal(timeline.filter((t) => t.name === 'voice_save').at(-1).full, false);
    const detail = await frame.locator('#detail').innerText();
    assert.doesNotMatch(detail, /尚未保存|放弃后无法找回/);
    assert.match(detail, /本机录音/);
    await frame.locator('#yes').click();
    await ready(0);
    await state('discard-after-lost-save', 0);
    await frame.locator('#showFiles').click();
    await addLocal(frame, discarded).waitFor();
    console.log('PASS ordinary mode after profile removal, discarded unacknowledged save stays out of draft.');

    await open('standalone', 890, 700);
    await start(0);
    const fifth = await stop(1);
    // A new app surface can recover an unsent file even after the transient
    // host thread disappears. No previously prepared item may be auto-selected.
    await open('standalone', 890, 700);
    await frame.locator('#showFiles').click();
    const recovered = frame.locator('#local .row').first();
    await recovered.waitFor();
    assert((await recovered.locator('.info').getAttribute('title')).includes(fifth));
    await recovered.locator('button:has(use[href="#plus"])').click();
    await ready(1);
    await frame.locator('#closeFiles').click();
    await state('unsent-recovered', 1);
    await page.evaluate(() => {
      host.fail = 'navigate';
    });
    await stage.click();
    await page.waitForFunction(() => host.bodies.length === 1);
    await checkContent([fifth]);
    console.log(
      'PASS unsent clip recovered after host restart, immediate navigation before ACK retains valid references.'
    );

    await open('standalone', 705, 540);
    await start(0);
    const last = await stop(1);
    await page.evaluate(() => {
      host.fail = 'reject';
    });
    await stage.click();
    await frame.locator('#actions button').last().waitFor();
    await state('host-rejected', 1, 1, 0);
    await frame.locator('#actions button').last().click();
    await ready(1);
    assert(await stage.isEnabled(), 'Host rejection cannot be retried');
    await state('manual-retry-ready', 1, 1, 0);
    const malformed = [
      'missing', null, false, [], { isError: 'false' }, { content: null }, { error: { message: '未确认' } },
      { _meta: 'bad' }
    ];
    for (const [i, receipt] of malformed.entries()) {
      await page.evaluate(value => {
        host.fail = 'malformed';
        host.badReceipt = value;
      }, receipt);
      await stage.click();
      await frame.locator('#actions button').last().waitFor();
      await state('malformed-draft-' + i, 1, 2 + i, 0);
      assert(await stage.isDisabled(), 'An unconfirmed draft must lock its batch');
      await frame.locator('#actions button').last().click();
      await ready(1);
    }
    console.log('PASS a malformed fresh-draft acknowledgement cannot discard the pending batch.');
    await page.evaluate(() => {
      host.fail = '';
    });
    await stage.click();
    await page.waitForFunction(() => host.bodies.length === 1);
    await ready(0);
    await checkContent([last], false, 2 + malformed.length);
    const retry = (await hostInfo()).prepared;
    assert.equal(retry.length, 2 + malformed.length);
    assert.match(retry[0].draftId, /^[0-9a-f]{32}$/);
    for (const attempt of retry)
      assert.deepEqual(attempt, retry[0], 'Explicit host retry changed the reservation');
    console.log(
      'PASS explicit retry after rejected draft, no duplication, malformed preparation blocked.'
    );

    for (const [label, action] of [['清除声纹', 'forget'], ['卸载组件', 'uninstall']]) {
      await open('profile', 840, 780);
      await frame.locator('#options summary').click();
      await frame.getByRole('button', { name: label, exact: true }).click();
      assert.deepEqual((await hostInfo()).forget, []);
      await frame.locator('#yes').click();
      await frame.locator('#notice').waitFor();
      const { h, u } = await state('changed-profile-' + action, 0);
      assert.deepEqual(h.forget, [{ action, revision: 'profile-A' }]);
      assert.match(u.notice, /声纹设置刚刚变化/);
    }
    console.log('PASS removal and uninstall bind the previously viewed profile revision.');

    await open('blocked', 335, 600);
    await state('missing-safe-draft', 0);
    await open('disconnected', 335, 600);
    await state('missing-local-tools', 0);
    assert.match(await frame.locator('#notice').innerText(), /左侧栏.*无需先发消息/);
    assert.deepEqual((await hostInfo()).tools, []);
    assert(await stage.isDisabled());
    assert.deepEqual(failures, []);
    const saves = timeline.filter((x) => x.name === 'voice_save');
    assert.equal(saves.length, 8);
    assert.equal(new Set(saves.map((x) => x.clip)).size, 7);
    console.log(
      'PASS missing local tools or safe drafts block recording, recovery requires no message.'
    );
  } catch (err) {
    if (frame && !frame.isDetached()) {
      try {
        await snapshot('failure');
        const h = await hostInfo();
        const detail = await ui();
        console.error('PANEL_CHECK ' + failureCode(detail));
        console.error('UI state:', detail, {
          tools: h.tools,
          invalid: h.invalid,
          drafts: h.bodies.length
        });
      } catch {}
    }
    if (failures.length) console.error('Browser/fixture errors:', failures);
    throw err;
  } finally {
    if (output)
      fs.writeFileSync(
        path.join(output, 'trace.json'),
        JSON.stringify({ timeline, failures }, null, 2)
      );
    await browser?.close();
    host?.close();
    local?.close();
    await service?.close();
    fs.rmSync(temp, { recursive: true, force: true });
  }
}
process.exitCode = 1;
run().then(() => {
  process.exitCode = 0;
}).catch((e) => {
  console.error(e);
});
