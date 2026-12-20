#!/usr/bin/env node
/**
 * Headless integration test for 声笺. Real browser media API, real local MCP
 * server and a sandboxed, cross-site frame. The composer is a test double.
 * No personal profile, physical microphone, model turn or real send.
 *
 * node test_panel.cjs MARKETPLACE [--wav fake-speech.wav] [--artifacts dir]
 *   --edges      Library actions, grants, teardown and simulated voiceprint changes
 *   --speaker-archives DIR  Install a predownloaded voice matcher in a disposable profile
 *   --faults     Inject recoverable host failures (separate scenario)
 *   --capture-only  Exercise the panel recorder with synthetic frames, without a browser
 *   --text       Reject resource_link and require titled-text fallback
 *   --compact    Render a narrow 265px panel
 *   --touch      Use tap gestures on the microphone
 *   --noecho     Do not echo successful attachment changes back to the app
 * Requires Playwright, Chrome, Python 3, GStreamer and libespeak-ng if no
 * sample WAV is provided. Run against trusted plugin bundles only.
 */
'use strict';
const { waitForAudio, failureCode } = require('./panel_clock.cjs');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn, execFileSync } = require('node:child_process');
const { createInterface } = require('node:readline');
const { parseArgs } = require('node:util');
const crypto = require('node:crypto');
const assert = require('node:assert/strict');
const http = require('node:http');

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    wav: { type: 'string' },
    'speaker-archives': { type: 'string' },
    artifacts: { type: 'string' },
    chrome: { type: 'string', default: '/usr/bin/google-chrome' },
    verbose: { type: 'boolean' },
    text: { type: 'boolean' },
    faults: { type: 'boolean' },
    'capture-only': { type: 'boolean' },
    touch: { type: 'boolean' },
    edges: { type: 'boolean' },
    compact: { type: 'boolean' },
    noecho: { type: 'boolean' },
    legacy: { type: 'boolean' }
  }
});
const market = path.resolve(positionals[0] || path.resolve(__dirname, '..'));
const program = path.join(market, 'plugins', 'voice-notes', 'server.py');
assert(fs.existsSync(program), 'Pass the root directory containing plugins/voice-notes/server.py');
const output = values.artifacts && path.resolve(values.artifacts);
if (output) fs.mkdirSync(output, { recursive: true, mode: 0o700 });
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'voice-panel-'));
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
const thread = crypto.randomUUID();
function log(stage, details = {}) {
  const row = { stage, ...details };
  timeline.push(row);
  if (values.verbose) console.log(JSON.stringify(row));
}
function synthesizeSample() {
  const target = path.join(temp, 'sample.wav');
  // Use a synthetic, public test sentence. No speech recording needed.
  execFileSync(
    'python3',
    [
      '-I',
      '-B',
      '-c',
      String.raw`
import ctypes as c,wave,sys
e=c.CDLL('libespeak-ng.so.1')
sr=e.espeak_Initialize(2,0,None,0x8000); assert sr>0
chunks=[]
@c.CFUNCTYPE(c.c_int,c.POINTER(c.c_short),c.c_int,c.c_void_p)
def cb(p,n,ev):
    if p and n: chunks.append(c.string_at(p,2*n))
    return 0
e.espeak_SetSynthCallback(cb)
assert e.espeak_SetVoiceByName(b"cmn")==0
text="请帮我做一个录音插件。点击一下开始录音。再点一下，停止录音。".encode()
assert e.espeak_Synth(text,len(text)+1,0,1,0,1,None,None)==0
e.espeak_Synchronize()
with wave.open(sys.argv[1],"wb") as w:
    w.setnchannels(1);w.setframerate(sr);w.setsampwidth(2);w.writeframes(b"".join(chunks))
`,
      target
    ],
    { env, cwd: temp }
  );
  return target;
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
  async function call(name, args = {}) {
    if (values['speaker-archives'] && ['voice_register', 'voice_forget'].includes(name)) {
      assert.equal(env.HOME, temp);
    } else assert.match(name, /^voice_(?:panel|library|save|preview|profile|reuse|keep|delete)$/);
    if (name === 'voice_save' && values['speaker-archives'])
      assert.equal(typeof args.profile, 'string');
    if (name === 'voice_profile')
      assert.equal(args.action, 'status', 'No voiceprint downloads or enrollment in this test');
    const result = await rpc('tools/call', { name, arguments: args, _meta: { threadId: thread } });
    const item = result.structuredContent;
    log('tool', {
      name,
      clip: args.clip,
      pcmLength: args.pcm?.length,
      ms: item?.ms,
      rawMs: item?.rawMs,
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
      if (req.url !== '/') {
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
// Top-level test double stores draft text independently from replace-all context.
// Enter is handled by the fake composer, never by the plugin or an actual app.
function testHost(options) {
  const field = document.querySelector('textarea'),
    iframe = document.querySelector('iframe');
  const st = (window.host = {
    fail: '',
    messages: [],
    context: null,
    sent: [],
    attemptedSend: 0,
    calls: [],
    nonce: 0,
    unknown: []
  });
  const post = (message) =>
    iframe.contentWindow.postMessage({ jsonrpc: '2.0', ...message }, options.src);
  const notify = (ctx) => post({ method: 'ui/notifications/host-context-changed', params: ctx });
  const contextKey = 'openai/modelContext';
  window.setAttachments = (content) => {
    st.context = content.length ? { content, updateId: 'u' + ++st.nonce } : null;
    notify({ [contextKey]: st.context });
  };
  window.setTheme = (theme) => notify({ theme });
  function redraw() {
    document.querySelector('output').textContent = JSON.stringify({
      sent: st.sent.length,
      count: st.context?.content?.length ?? 0
    });
  }
  field.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      st.sent.push({ text: field.value, content: st.context?.content || [] });
      field.value = '';
      window.setAttachments([]);
      redraw();
    }
  });
  window.addEventListener('message', async (e) => {
    if (e.source !== iframe.contentWindow || e.origin !== options.src) return;
    const { method, params = {}, id } = e.data ?? {};
    if (!method) return;
    st.calls.push(method);
    if (id === undefined) return;
    let result = {},
      echo;
    try {
      if (method === 'ui/initialize') {
        result = {
          protocolVersion: '2026-01-26',
          hostInfo: { name: 'isolated-panel-test', version: '1' },
          hostCapabilities: {
            serverTools: {},
            sandbox: { permissions: { microphone: {} } },
            message: { text: {}, resourceLink: {} },
            updateModelContext: { text: {}, resourceLink: {} },
            experimental: options.legacy
              ? { 'openai/message': {} }
              : { 'openai/message': {}, [contextKey]: {} }
          },
          hostContext: {
            theme: 'light',
            platform: 'desktop',
            displayMode: 'fullscreen',
            locale: 'zh-CN',
            [contextKey]: st.context
          }
        };
      } else if (method === 'tools/call' && st.fail === 'reference' && params.name === 'voice_profile') {
        if (st.referenceMs?.length === 2) throw Error('无法确认本机声纹设置。');
        result = { structuredContent: { installed: true, enrolled: false } };
      } else if (method === 'tools/call' && st.fail === 'reference' && params.name === 'voice_register') {
        // Only count samples. Never register even a virtual voice in this scenario.
        (st.referenceMs ??= []).push(atob(params.arguments.pcm).length / 32);
        if (st.referenceMs.length === 1) throw Error('No enrollment in this fixture');
        result = { structuredContent: { installed: true, enrolled: true } }; // Missing revision.
      } else if (method === 'tools/call') {
        result = await window.fixtureCall(params.name, params.arguments || {});
        if (params.name === 'voice_save' && st.skippedFixture && result.structuredContent) {
          result.structuredContent.filter = st.skippedFixture;
          st.skippedFixture = null;
        }
        if (params.name === 'voice_save' && st.fail === 'saved')
          throw Error('lost local save acknowledgment');
      } else if (method === 'ui/update-model-context') {
        if (st.fail === 'attach') throw Error('attach rejected');
        if (options.text && params.content.some((x) => x.type === 'resource_link'))
          throw Error('Text-only composer');
        const updateId = 'u' + ++st.nonce;
        st.context = params.content?.length ? { content: params.content, updateId } : null;
        result = { _meta: { [contextKey]: { updateId } } };
        echo = st.context;
      } else if (method === 'ui/message') {
        const spec = params._meta?.['openai/message'];
        if (spec?.send !== false || spec.target !== 'active' || params.role !== 'user') {
          st.attemptedSend++;
          throw Error('unsafe draft request');
        }
        if (st.fail === 'prompt') throw Error('prompt rejected');
        st.messages.push(params);
        field.value += params.content
          .filter((c) => c.type === 'text' && !c._meta?.['openai/title'])
          .map((c) => c.text)
          .join('');
      } else if (method !== 'ping' && method !== 'ui/notifications/size-changed') {
        st.unknown.push(method);
        throw Error('unknown test-host method ' + method);
      }
      if (method === 'ui/message' && st.fail === 'committed') throw Error('draft ack lost');
      post({ id, result });
      redraw();
      if (!options.noecho && echo !== undefined) notify({ [contextKey]: echo });
    } catch (error) {
      post({ id, error: { code: -32000, message: error.message } });
    }
  });
  iframe.src = options.src;
}
function hostPage(src, width) {
  return (
    '<!doctype html><meta charset="utf-8"><style>body{margin:0;font-family:system-ui}textarea{width:450px;height:160px;}iframe{position:absolute;top:0;right:0;border:none;height:760px;width:' +
    width +
    'px}</style>' +
    '<textarea aria-label="模拟输入框"></textarea><output></output><iframe title="测试面板" allow="microphone *" sandbox="allow-scripts allow-same-origin"></iframe><script>(' +
    testHost.toString() +
    ')(' +
    JSON.stringify({ src, legacy: !!values.legacy, noecho: !!values.noecho, text: !!values.text }) +
    ')</script>'
  );
}
// Run the panel capture functions and the worklet they register. Hold its final
// frame in the FIFO until after the stop click, without depending on UI timing.
async function captureTests() {
  const vm = require('node:vm');
  const panel = fs.readFileSync(path.join(path.dirname(program), 'ui/panel.js'), 'utf8');
  const begin = panel.indexOf('function release(rec)');
  const end = panel.indexOf('async function reviewProfile()', begin);
  assert(begin >= 0 && end > begin);
  const noop = () => {};
  async function setup(enroll = false, stalledDevice = false, fullRecording = false, channels, legacy = false, options = {}) {
    const access = { state: 'granted', onchange: null };
    const hint = {};
    const track = {
      readyState: 'live', enabled: true, muted: false,
      getSettings: () => ({ channelCount: channels }),
      stop() { this.readyState = 'ended'; }
    };
    const stream = { getTracks: () => [track], getAudioTracks: () => [track] };
    const graph = { connect: noop, disconnect: noop };
    const events = [], saved = [], deadlines = new Map(), listeners = {}, configs = [], requests = [];
    let worker, tick, now = 0;
    const advance = (ms) => { now += ms; };
    const port = {
      close: noop,
      postMessage(data) { worker.port.onmessage?.({ data }); }
    };
    const ctx = {
      state: 'running', sampleRate: options.rate || 16000, currentTime: options.audioTime,
      resume() { return options.resume || Promise.resolve(); },
      async close() { this.state = 'closed'; },
      createMediaStreamSource: () => graph,
      audioWorklet: {
        async addModule(blob) {
          if (options.module) await options.module;
          vm.runInNewContext(await blob.text(), {
            AudioWorkletProcessor: class {
              constructor() { this.port = { postMessage: (data) => events.push(data) }; }
            },
            registerProcessor(name, Processor) { worker = new Processor(); }
          });
        }
      }
    };
    if (legacy) {
      delete ctx.audioWorklet;
      if (!options.noScript) ctx.createScriptProcessor = () => graph;
    }
    let late;
    const mock = {
      AudioContext: function (config) {
        configs.push(config);
        if (config.sinkId && options.rejectSink) throw options.rejectSink;
        return ctx;
      },
      AudioWorkletNode: function () { return { ...graph, port }; },
      addEventListener(type, handler) { listeners[type] = handler; }
    };
    if (options.sink) Object.defineProperty(mock.AudioContext.prototype, 'sinkId', { value: '' });
    const s = {
      ...mock, window: mock, document: mock, fullRecording,
      navigator: {
        permissions: { query: async () => access },
        mediaDevices: {
          getUserMedia: async ({ audio }) => {
            requests.push(audio);
            if (options.error) throw options.error;
            for (const field of ['noiseSuppression', 'echoCancellation', 'autoGainControl'])
              assert.equal(audio[field], enroll || !fullRecording, field);
            return stalledDevice
              ? new Promise((resolve) => { late = () => resolve(stream); })
              : stream;
          }
        }
      },
      Blob, URL: { createObjectURL: (blob) => blob, revokeObjectURL: noop },
      setTimeout(fn, ms) { deadlines.set(fn, ms); return fn; },
      clearTimeout: (fn) => deadlines.delete(fn),
      setInterval(fn) { tick = fn; return 1; },
      clearInterval: noop, paint: noop, duration: noop, performance: { now: () => now }, btoa, crypto: crypto.webcrypto,
      Date: { now: () => now },
      phase: 'idle', sequence: 0, revision: 0, SR: 16000, MAX: 900,
      pending: null, timer: null, busy: false, gone: false, requireProfile: false, calls: new Map(),
      tool: async () => options.profile || ({ installed: true, enrolled: false, supportsFull: true }),
      heldCancel: () => false, stopPlayback: noop, renderSpeaker: noop, $: (id) => id === 'hint' ? hint : {},
      setPhase: (phase, text = '') => { s.phase = phase; hint.textContent = text; },
      notice: (text) => { s.message = text; },
      save: () => saved.push(s.pending)
    };
    vm.runInNewContext(panel.slice(begin, end), s);
    const launch = s.start(enroll);
    if (stalledDevice || options.profile || options.module) await new Promise((resolve) => setImmediate(resolve));
    else await launch;
    const deliver = () => {
      for (const data of events.splice(0)) port.onmessage?.({ data });
    };
    function frame(level, count = 128) {
      const samples = new Float32Array(count).fill(level);
      if (legacy) graph.onaudioprocess?.({ inputBuffer: { getChannelData: () => samples } });
      else worker.process([[samples]]);
    }
    function expire(max) {
      assert.equal(deadlines.size, 1);
      const [[fn, ms]] = deadlines;
      assert(ms > 0 && ms <= max);
      deadlines.delete(fn);
      fn();
    }
    return { s, ctx, track, events, saved, frame, deliver, advance, expire, deadlines, listeners,
      late, launch, access, hint, configs, requests, tick: () => tick() };
  }
  for (const enrollment of [false, true]) {
    const t = await setup(enrollment, false, true);
    t.frame(0.3, enrollment ? 160000 : 3800);
    t.deliver();
    t.s.fullRecording = false; // A later UI preference must not relabel a take.
    const end = t.s.finish();
    t.deliver();
    await end;
    assert.equal(t.saved[0].full, !enrollment);
    assert.equal(t.saved[0].enroll, enrollment);
    t.s.dismiss();
  }
  for (const legacy of [true, false]) {
    for (const [enroll, full] of [[false, false], [false, true], [true, false]]) {
      for (const delay of [0.032, 0.48]) {
        for (const resume of [false, true]) {
          const t = await setup(enroll, false, full, 1, legacy);
          t.ctx.currentTime = 0;
          for (let i = 0; i < 313; i++) {
            t.ctx.currentTime += 0.032;
            t.frame(0.25, 512);
            t.deliver();
          }
          t.ctx.currentTime += delay;
          if (resume) {
            t.frame(-0.5, 512);
            t.deliver();
            t.ctx.currentTime += 0.032;
          }
          const stop = t.s.finish();
          t.deliver();
          await stop;
          const risk = legacy && delay === 0.48;
          if (risk && enroll) {
            assert.equal(t.saved.length, 0);
            assert.match(t.s.message, /卡顿.*未保存/);
          } else {
            assert.equal(t.saved.length, 1);
            if (risk) assert.match(t.saved[0].interruption, /卡顿.*缺失.*重复/);
            else assert.equal(t.saved[0].interruption, '');
            const pcm = Buffer.from(t.saved[0].pcm, 'base64');
            assert.equal(pcm.length, (313 + Number(resume)) * 1024);
            assert.equal(pcm.readInt16LE(pcm.length - 2), resume ? -16384 : 8192);
            assert.equal(t.saved[0].full, full);
          }
          assert.equal(t.ctx.state, 'closed');
          assert.equal(t.track.readyState, 'ended');
        }
      }
    }
    // A returning frame or a click can beat the 80 ms watchdog at the reference deadline.
    for (const elapsed of [17000, 17008]) {
      for (const atLimit of [false, true]) {
        const t = await setup(true, false, false, 1, legacy);
        for (let i = 0; i < 18; i++) {
          if (i) t.advance(i === 17 ? elapsed - 16000 : 1000);
          t.frame(0.25, i === 17 && atLimit ? 36000 : 12000);
          t.deliver();
        }
        const stop = t.s.finish();
        t.deliver();
        await stop;
        await new Promise((resolve) => setImmediate(resolve));
        assert.equal(t.saved.length, elapsed === 17000 ? 1 : 0);
        if (elapsed > 17000) assert.match(t.s.message, /声纹录入超时.*未保存/);
        assert.equal(t.ctx.state, 'closed');
      }
    }
  }
  console.log('PASS: fallback delays and reference deadline at stop.');
  for (const level of [0, 1e-7, 1 / 32767]) {
    const t = await setup(false, false, true);
    for (let i = 0; i < 130; i++) {
      t.frame(level, 512);
      t.deliver();
      t.advance(32);
    }
    t.tick();
    assert.equal(/没有声音/.test(t.hint.textContent), level < 1 / 32767);
    t.s.dismiss();
  }
  const sparse = await setup(false, false, true);
  for (let i = 0; i <= 901; i++) {
    sparse.frame(0.1);
    sparse.deliver();
    sparse.advance(i === 901 ? 280 : 1000);
  }
  sparse.tick();
  sparse.deliver();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(sparse.saved[0].rawMs, 7216);
  assert.match(sparse.saved[0].interruption, /15 分钟.*不完整/);
  console.log('PASS: sub-quantization noise and an underfilled timed-out recording.');
  const privateSettings = await setup();
  privateSettings.track.getSettings = () => { throw new Error('NotAllowedError'); };
  privateSettings.frame(0.25, 3200);
  privateSettings.deliver();
  const privateStop = privateSettings.s.finish();
  privateSettings.deliver();
  await privateStop;
  assert.equal(privateSettings.saved[0].rawMs, 200);
  assert.equal(privateSettings.track.readyState, 'ended');
  const blocked = await setup(false, true);
  blocked.expire(6000);
  await new Promise((resolve) => setImmediate(resolve));
  blocked.expire(10000);
  assert.equal(blocked.s.phase, 'idle');
  assert.equal(blocked.ctx.state, 'closed');
  assert.match(blocked.s.message, /超时/);
  blocked.late();
  await blocked.launch;
  assert.equal(blocked.track.readyState, 'ended');
  assert.equal(blocked.saved.length, 0);
  for (const end of ['timeout', 'denied', 'cancel', 'device']) {
    const t = await setup(false, true);
    const permission = (state) => {
      t.access.state = state;
      t.access.onchange?.();
    };
    permission('prompt');
    t.expire(6000);
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(t.deadlines.size, 0, 'The user may take time to grant permission');
    permission('granted');
    assert.deepEqual([...t.deadlines.values()], [10000]);
    permission('prompt');
    assert.equal(t.deadlines.size, 0);
    permission('granted');
    if (end === 'timeout') {
      t.expire(10000);
      assert.match(t.s.message, /超时/);
    } else if (end === 'denied') {
      permission('denied');
      assert.match(t.s.message, /授权|权限/);
    } else if (end === 'cancel') t.s.dismiss();
    if (end !== 'device') assert.equal(t.access.onchange, null, end);
    t.late();
    await t.launch;
    assert.equal(t.access.onchange, null, end);
    if (end === 'device') {
      assert.equal(t.track.readyState, 'live');
      t.s.dismiss();
    }
    assert.equal(t.track.readyState, 'ended', end);
    assert.equal(t.ctx.state, 'closed', end);
    assert.equal(t.deadlines.size, 0, end);
    assert.equal(t.saved.length, 0, end);
  }
  const stalled = await setup();
  stalled.expire(3000);
  stalled.frame(0.5);
  stalled.deliver();
  assert.equal(stalled.s.phase, 'idle');
  assert.match(stalled.s.message, /超时/);
  assert.equal(stalled.track.readyState, 'ended');
  assert.equal(stalled.ctx.state, 'closed');
  for (const legacy of [false, true]) {
    for (const [enroll, full] of [[false, false], [false, true], [true, false]]) {
      for (const elapsed of [2999, 3001, 20000, -1, NaN]) {
        // A queued message can beat the timeout task when the UI thread resumes.
        const t = await setup(enroll, false, full, 1, legacy, { audioTime: 0.136 });
        t.advance(elapsed);
        t.frame(0.3, 3200);
        t.deliver();
        if (elapsed === 2999) {
          assert.equal(t.s.phase, enroll ? 'enrolling' : 'recording');
          t.s.dismiss();
        } else {
          assert.equal(t.s.phase, 'idle', 'A delayed first frame cannot start a take');
          assert.match(t.s.message, /未保存.*重试/);
          if (elapsed > 3000) assert.match(t.s.message, /等待麦克风信号超时/);
        }
        assert.equal(t.saved.length, 0);
        assert.equal(t.requests.length, 1);
        assert.equal(t.track.readyState, 'ended');
        assert.equal(t.ctx.state, 'closed');
        assert.equal(t.deadlines.size, 0);
      }
    }
  }
  for (const problem of ['frozen', 'moving', 'unknown', 'muted', 'ended']) {
    const t = await setup(false, false, false, 1, false, { audioTime: problem === 'unknown' ? undefined : 0.136 });
    if (problem === 'moving') t.ctx.currentTime += 3;
    if (problem === 'muted') t.track.muted = true;
    if (problem === 'ended') t.track.stop();
    t.advance(3000);
    t.expire(3000);
    assert.equal(t.s.phase, 'idle');
    if (problem === 'muted') assert.match(t.s.message, /静音/);
    else if (problem === 'ended') assert.match(t.s.message, /断开/);
    else assert.match(t.s.message, /等待麦克风信号超时/);
    assert.equal(t.s.message.includes('音频时钟未推进'), problem === 'frozen');
    assert.match(t.s.message, /未保存.*重试/);
    assert.equal(t.requests.length, 1);
    assert.equal(t.saved.length, 0);
    assert.equal(t.track.readyState, 'ended');
    assert.equal(t.ctx.state, 'closed');
  }
  for (const mode of ['old', 'supported', 'unsupported', 'denied']) {
    const rejectSink = mode === 'denied' ? new DOMException('', 'SecurityError') :
      mode === 'unsupported' ? new DOMException('', 'NotSupportedError') : null;
    const t = await setup(false, false, false, 1, false, { sink: mode !== 'old', rejectSink });
    assert.equal(t.configs[0].sinkId?.type, mode === 'old' ? undefined : 'none');
    assert.equal(t.configs.length, mode === 'unsupported' ? 2 : 1);
    if (mode === 'unsupported') assert.equal(t.configs[1].sinkId, undefined);
    assert.equal(t.requests.length, mode === 'denied' ? 0 : 1);
    if (mode === 'denied') {
      assert.equal(t.s.phase, 'idle');
      assert.match(t.s.message, /权限|授权/);
    } else {
      t.frame(0.3);
      t.deliver();
      assert.equal(t.s.phase, 'recording');
      t.s.dismiss();
    }
  }
  for (const problem of ['rate', 'processor']) {
    const options = problem === 'rate' ? { rate: 48000 } : { noScript: true };
    const t = await setup(false, true, false, 1, true, options);
    assert.equal(t.requests.length, 0);
    assert.equal(t.s.phase, 'idle');
    assert.match(t.s.message, problem === 'rate' ? /16 kHz/ : /音频处理|录音/);
    assert.equal(t.ctx.state, 'closed');
    assert.equal(t.deadlines.size, 0);
  }
  for (const name of ['SecurityError', 'AbortError', 'OverconstrainedError', 'NotSupportedError', 'UnknownError']) {
    const t = await setup(false, false, false, 1, false, { error: new DOMException('', name) });
    assert.equal(t.s.phase, 'idle');
    assert.match(t.s.message, /麦克风|录音/);
    assert.equal(t.ctx.state, 'closed');
    assert.equal(t.deadlines.size, 0);
  }
  for (const stage of ['profile', 'permission', 'cancel']) {
    let finishProfile, rejectResume;
    const profile = stage === 'profile' && new Promise((resolve) => { finishProfile = resolve; });
    const resume = new Promise((resolve, reject) => { rejectResume = reject; });
    const t = await setup(false, true, false, 1, false, { profile, resume });
    if (stage === 'cancel') t.s.dismiss();
    rejectResume(new Error('resume failed'));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(t.s.phase, 'idle');
    if (stage === 'cancel') assert.equal(t.s.message, undefined);
    else assert.match(t.s.message, /启动.*重试/);
    assert.equal(t.ctx.state, 'closed');
    assert.equal(t.deadlines.size, 0);
    if (stage === 'profile') finishProfile({ installed: true, enrolled: false });
    else {
      let settled = false;
      t.launch.then(() => { settled = true; });
      await new Promise((resolve) => setImmediate(resolve));
      assert(settled, 'Cancellation cannot depend on a late permission grant');
      t.late();
    }
    await t.launch;
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(t.requests.length, stage === 'profile' ? 0 : 1);
    if (stage !== 'profile') assert.equal(t.track.readyState, 'ended');
    assert.equal(t.saved.length, 0);
  }
  for (const device of [true, false]) {
    for (const late of [false, true]) {
      let complete;
      const module = !device && new Promise((resolve) => { complete = resolve; });
      const t = await setup(false, device, false, 1, false, { module });
      if (device) {
        t.expire(6000);
        await new Promise((resolve) => setImmediate(resolve));
      }
      t.advance(late ? 10001 : 9999);
      if (device) t.late();
      else complete();
      await t.launch;
      if (late) {
        assert.equal(t.s.phase, 'idle');
        assert.match(t.s.message, /超时/);
      } else {
        assert.equal(t.s.phase, 'asking');
        assert.equal(t.track.readyState, 'live');
        t.s.dismiss();
      }
      assert.equal(t.track.readyState, 'ended');
      assert.equal(t.ctx.state, 'closed');
      assert.equal(t.deadlines.size, 0);
    }
  }
  for (const action of ['pagehide', 'reference', 'short', 'save']) {
    // The Permissions API can still be waiting after the device has arrived.
    let answer;
    const t = await setup(action === 'reference', true);
    t.s.navigator.permissions.query = () => new Promise((resolve) => { answer = resolve; });
    t.expire(6000);
    t.late();
    await t.launch;
    t.frame(0.25, action === 'short' ? 128 : 160000);
    t.deliver();
    const old = t.s.capture, pcm = old.chunks[0];
    assert.equal(pcm[0], 8192);
    if (action === 'pagehide') t.listeners.pagehide();
    else {
      if (action === 'reference') t.track.muted = true;
      const stop = t.s.finish();
      t.deliver();
      await stop;
    }
    assert.equal(t.saved.length, action === 'save' ? 1 : 0);
    if (action === 'save') assert.equal(Buffer.from(t.saved[0].pcm, 'base64').readInt16LE(0), 8192);
    assert.equal(old.chunks.length, 0);
    assert(pcm.every((sample) => sample === 0));
    assert.equal(old.history.length, 0);
    answer(t.access);
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(t.access.onchange, null);
    assert.equal(t.deadlines.size, 0);
  }
  console.log('PASS: first-frame deadlines, silent output, startup failure and late grants.');
  // The host may require a draft check while the device is opening or
  // while a take is in flight. Run the actual notices and save handoff.
  const section = (from, to) => {
    const start = panel.indexOf(from), stop = panel.indexOf(to, start);
    assert(start >= 0 && stop > start);
    return panel.slice(start, stop);
  };
  const guardCode = section('function notice(', 'const report =') +
    section('function setPhase(', 'function updateButtons(') +
    section('async function save(openAfter', 'function toggleRecording(');
  for (const clear of [false, true]) {
    for (const fault of ['permission', 'timeout', 'short', 'suspended', 'saved', 'enrolled', 'rejected']) {
      const enroll = fault === 'enrolled';
      const t = await setup(enroll, fault === 'permission', false, 1, false, { audioTime: 0.136 });
      const s = t.s, notice = { firstElementChild: {} };
      let labels = [], savedCount = 0;
      const ids = {
        notice, actions: { replaceChildren: (...buttons) => { labels = buttons; } },
        deck: { classList: { toggle: noop } }, record: { setAttribute: noop }, glyph: { setAttribute: noop }
      };
      Object.assign(s, {
        $: (id) => ids[id] || {}, fresh: false, states: {}, player: null, queue: [], attached: false,
        checkClear: clear, unknownContext: !clear, checkWrite: null, failedAttachment: null,
        unresolved: false, draft: 'empty', stagePending: () => false, needsPrompt: () => false,
        button: (title) => title, show: noop, updateButtons: noop, stageState: noop,
        replace: noop, render: noop, validClip: () => true, sameMode: () => true,
        tool: async (name, args) => {
          assert.equal(name, enroll ? 'voice_register' : 'voice_save');
          if (fault === 'rejected')
            throw Object.assign(new Error('没有听到清晰人声，未生成文件。'), { rejectedTake: true });
          savedCount++;
          if (enroll) return { installed: true, enrolled: true, revision: 'test' };
          return { clip: args.clip };
        }
      });
      s.document.querySelectorAll = () => [];
      s.revision++;
      vm.runInContext(guardCode, s);
      const late = s.capture.processor?.port.onmessage;
      if (fault === 'permission') {
        t.access.state = 'denied';
        t.expire(6000);
        await new Promise((resolve) => setImmediate(resolve));
        t.late();
      } else if (fault === 'timeout') {
        t.advance(3001);
        t.frame(0.25);
        t.deliver();
      } else {
        t.frame(0.25, enroll ? 160000 : fault === 'short' ? 128 : 4000);
        t.deliver();
        if (fault === 'suspended') {
          t.ctx.state = 'suspended';
          t.ctx.onstatechange();
        } else {
          const stop = s.finish();
          t.deliver();
          await stop;
        }
      }
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(s.phase, 'idle');
      assert.equal(t.track.readyState, 'ended');
      assert.equal(t.ctx.state, 'closed');
      assert.equal(savedCount, Number(enroll || fault === 'suspended' || fault === 'saved'));
      const message = notice.firstElementChild.textContent;
      assert.match(message, {
        permission: /未获授权/, timeout: /等待麦克风信号超时.*音频时钟未推进.*未保存/,
        short: /太短.*未生成/, suspended: /中断.*已存到本机.*试听/, saved: /已存到本机/,
        enrolled: /已启用声纹筛选/, rejected: /没.*听到.*未生成/
      }[fault]);
      assert.match(message, clear ? /较晚的清空通知/ : /过期的草稿通知/);
      assert.doesNotMatch(message, /再点录音|重试保存|加入当前草稿/);
      const expected = clear ? ['输入框已清空', '沿用当前草稿'] : ['重新核对草稿'];
      assert.deepEqual(labels, expected);
      assert.equal(ids.record.disabled, true);
      late?.({ data: new Float32Array(16000) });
      assert.equal(notice.firstElementChild.textContent, message);
      // A subsequent render never accumulates or replays the old outcome.
      s.notice('旧的提示', [['重试保存', noop]]);
      assert.deepEqual(labels, expected);
      assert.doesNotMatch(notice.firstElementChild.textContent, /旧的提示|麦克风|已存到本机|太短|声纹筛选|未生成/);
    }
  }
  console.log('PASS: draft checks retain the current capture outcome and only their own actions.');
  const { s, ctx, track, events, saved, frame, deliver } = await setup();
  try {
    assert.equal(s.phase, 'asking', 'Live indicator requires a frame');
    track.muted = true;
    frame(1);
    deliver();
    assert.equal(s.phase, 'asking');
    track.muted = false;
    frame(-0.5);
    for (let i = 1; i < 18; i++) frame(0.25);
    deliver();
    assert.equal(s.phase, 'recording');
    frame(0.75);
    const stopping = s.finish();
    assert.equal(track.readyState, 'ended', 'Release the device before draining');
    assert.equal(events.at(-1), 'stopped');
    frame(1);
    assert.equal(events.length, 2, 'No new frames after stop');
    assert.equal(saved.length, 0);
    await s.finish();
    deliver();
    await stopping;
    assert.equal(saved.length, 1);
    const raw = Buffer.from(saved[0].pcm, 'base64');
    assert.equal(raw.length, 19 * 128 * 2);
    assert.equal(raw.readInt16LE(0), -16384);
    assert.equal(raw.readInt16LE(raw.length - 2), 24575);
    assert.equal(ctx.state, 'closed');
  } finally {
    s.dismiss();
  }
  for (const fault of ['ended', 'muted', 'disabled', 'suspended', 'timeout', 'pagehide']) {
    const t = await setup(fault !== 'pagehide');
    t.frame(0.1, 160000);
    t.deliver();
    if (fault === 'ended') t.track.stop();
    if (fault === 'muted') t.track.muted = true;
    if (fault === 'disabled') t.track.enabled = false;
    if (fault === 'suspended') t.ctx.state = 'suspended';
    const stop = t.s.finish();
    if (fault === 'pagehide') t.listeners.pagehide();
    if (fault === 'timeout') t.expire(500);
    else t.deliver();
    await stop;
    assert.equal(t.saved.length, 0, fault);
    assert.equal(t.ctx.state, 'closed', fault);
    if (fault !== 'pagehide') assert.match(t.s.message, /未保存/, fault);
  }
  // Give every reference enough samples to save. An invalid sample can
  // still arrive from the worklet while the stop handler drains the FIFO.
  for (const [enroll, full] of [[true, false], [false, false], [false, true]]) {
    for (const tail of [false, true]) {
      const t = await setup(enroll, false, full);
      const samples = 160000;
      t.frame(0.25, samples);
      t.deliver();
      for (const sample of [NaN, Infinity, -Infinity, -0.5]) t.frame(sample, 1);
      if (!tail) t.deliver();
      const stopping = t.s.finish();
      t.deliver();
      await stopping;
      if (enroll) {
        assert.equal(t.saved.length, 0, 'Reject a reference even if the invalid frame was buffered');
        assert.match(t.s.message, /未保存/);
      } else {
        assert.equal(t.saved.length, 1);
        const pcm = Buffer.from(t.saved[0].pcm, 'base64');
        assert.equal(pcm.length, (samples + 4) * 2);
        assert.equal(pcm.readInt16LE(0), 8192);
        for (let i = 0; i < 3; i++) assert.equal(pcm.readInt16LE((samples + i) * 2), 0);
        assert.equal(pcm.readInt16LE(pcm.length - 2), -16384);
        assert.equal(t.saved[0].full, full);
        assert(t.saved[0].interruption);
      }
    }
    // A click or a returning frame must not hide an interruption between timer ticks.
    for (const event of ['pause', 'stop-after-gap', 'frame-after-gap', 'mute', 'suspend', 'wall-stop', 'wall-frame']) {
      const t = await setup(enroll, false, full);
      const label = (enroll ? 'reference' : full ? 'full' : 'ordinary') + ' ' + event;
      t.frame(0.3, 160000);
      t.deliver();
      if (event === 'mute') {
        t.track.muted = true;
        t.track.onmute?.();
        t.advance(8);
        t.track.muted = false;
        t.track.onunmute?.();
      } else if (event.startsWith('wall-')) {
        const clock = t.s.Date.now;
        t.s.Date.now = () => clock() + 120000;
        if (event === 'wall-frame') {
          t.frame(-0.5);
          t.deliver();
          t.s.Date.now = clock;
          if (!enroll) assert.equal(t.track.readyState, 'live');
        }
      } else if (event === 'suspend') {
        t.ctx.state = 'suspended';
        t.ctx.onstatechange?.();
        t.advance(8);
        if (t.ctx.state === 'suspended') {
          t.ctx.state = 'running';
          t.ctx.onstatechange?.();
        }
      } else {
        t.advance(event === 'pause' ? 2992 : 3016);
        if (event !== 'stop-after-gap') {
          t.frame(0.1);
          t.deliver();
        }
      }
      if (event === 'frame-after-gap' || event === 'suspend')
        assert.equal(t.track.readyState, 'ended', label + ' should stop without another click');
      const stopping = t.s.finish();
      t.deliver();
      await stopping;
      await new Promise((resolve) => setImmediate(resolve));
      if (enroll && event !== 'pause') {
        assert.equal(t.saved.length, 0, label);
        assert.match(t.s.message, /未保存/, label);
      } else {
        assert.equal(t.saved.length, 1, label);
        assert.equal(t.saved[0].full, full, label);
        assert.equal(!!t.saved[0].interruption, event !== 'pause', label);
        if (event.startsWith('wall-')) assert.match(t.saved[0].interruption, /系统时间/);
        if (event === 'wall-frame') {
          const pcm = Buffer.from(t.saved[0].pcm, 'base64');
          assert.equal(pcm.length, (160000 + 128) * 2);
          assert.equal(pcm.readInt16LE(pcm.length - 2), -16384);
        }
      }
      assert.equal(t.ctx.state, 'closed', label);
      assert.equal(t.track.readyState, 'ended', label);
    }
  }
  for (const channels of [1, 2]) {
    const t = await setup(false, false, false, channels);
    t.frame(0.2, 3200);
    t.deliver();
    assert.equal(t.s.phase, 'recording');
    assert.equal(/多声道.*单声道/.test(t.hint.textContent), channels === 2);
    const stop = t.s.finish();
    t.deliver();
    await stop;
    assert.equal(t.saved[0].multichannel, channels === 2);
    assert.equal(t.saved[0].interruption, '');
  }
  for (const legacy of [false, true]) for (const immediate of [false, true]) {
    const t = await setup(false, false, true, 1, legacy);
    t.frame(0.2, 3200);
    t.deliver();
    t.track.getSettings = () => ({ channelCount: 2 });
    if (!immediate) {
      t.advance(540);
      t.tick();
      assert.match(t.hint.textContent, /多声道.*单声道/);
      t.track.getSettings = () => ({ channelCount: 1 });
    }
    const stop = t.s.finish();
    t.deliver();
    await stop;
    assert.equal(t.saved[0].multichannel, true);
    assert.equal(t.saved[0].interruption, '');
    assert.equal(Buffer.from(t.saved[0].pcm, 'base64').length, 6400);
  }
  console.log('PASS: permission changes, multichannel warning, invalid samples and brief interruptions.');
  const partial = await setup();
  partial.frame(0, 2400);
  partial.deliver();
  assert.equal(partial.s.phase, 'recording', 'Silence is still a valid input frame');
  const stop = partial.s.finish();
  partial.expire(500);
  await stop;
  partial.deliver();
  assert.equal(partial.saved.length, 1);
  assert.match(partial.saved[0].interruption, /尾段/);
  console.log('PASS: first unmuted frame, FIFO tail, single save, interrupted references and teardown.');
}
async function run() {
  let browser, page, frame, child, host, service, speaker;
  const width = values.compact ? 265 : 366;
  const shot = async (name) => {
    if (output && page && !page.isClosed())
      await page
        .locator('iframe')
        .screenshot({ path: path.join(output, name + '.png'), timeout: 3500 });
  };
  const snapshot = async (label) => {
    const hostData = await page.evaluate(() => ({
      focus: document.activeElement.tagName,
      draft: document.querySelector('textarea').value,
      messages: host.messages.length,
      context: host.context,
      sends: host.sent.length,
      unsafe: host.attemptedSend,
      recentCalls: host.calls.slice(-7),
      unknown: host.unknown
    }));
    const ui = await frame.evaluate(() => ({
      phase: document.querySelector('#phase').textContent,
      hint: document.querySelector('#hint').textContent,
      rows: document.querySelectorAll('#clips .row').length,
      notice: document.querySelector('#notice').hidden
        ? ''
        : document.querySelector('#notice').innerText,
      overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
      tracks: window.testTracks.map((t) => t.readyState)
    }));
    log(label, { ...hostData, ...ui });
    return { ...hostData, ...ui };
  };
  try {
    if (values.faults || values['capture-only']) await captureTests();
    if (values['capture-only']) return;
    const { chromium } = require('playwright');
    const wave = values.wav ? path.resolve(values.wav) : synthesizeSample();
    assert(
      fs.statSync(wave).size > 1024 && fs.readFileSync(wave).subarray(0, 4).toString() === 'RIFF'
    );
    const matcher = path.join(temp, '.local', 'share', 'voice-notes-speaker');
    if (values['speaker-archives']) {
      const result = JSON.parse(
        execFileSync(
          'python3',
          [
            '-I',
            '-B',
            path.join(path.dirname(program), 'speaker/install_speaker.py'),
            'install',
            '--archive-dir',
            path.resolve(values['speaker-archives']),
            '--root',
            matcher
          ],
          { env, cwd: temp, encoding: 'utf8' }
        )
      );
      assert(result.ok && result.installed && !result.enrolled);
    }
    service = backend();
    await service.rpc('initialize', {
      protocolVersion: '2025-06-18',
      capabilities: {},
      clientInfo: { name: 'panel-test', version: '1' }
    });
    const tools = (await service.rpc('tools/list')).tools;
    const opener = tools.find((t) =>
      t._meta?.['openai/ui']?.entrypoints?.some((e) => e.type === 'thread')
    );
    assert(opener);
    assert(!(await service.call(opener.name)).isError);
    const { contents } = await service.rpc('resources/read', { uri: opener._meta.ui.resourceUri });
    assert(contents[0]._meta.ui.permissions.microphone);
    child = await serve(contents[0].text, true);
    const src = 'http://localhost:' + child.port;
    host = await serve(hostPage(src, width), false);
    browser = await chromium.launch({
      executablePath: values.chrome,
      env: { ...env, TMPDIR: os.tmpdir() },
      headless: true,
      chromiumSandbox: true,
      args: [
        '--use-fake-device-for-media-stream',
        '--use-fake-ui-for-media-stream',
        '--use-file-for-fake-audio-capture=' + wave,
        '--mute-audio',
        '--disable-background-networking',
        '--disable-dev-shm-usage',
        '--no-first-run',
        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1'
      ]
    });
    page = await browser.newPage({
      hasTouch: !!values.touch,
      viewport: { width: 1030, height: 800 },
      deviceScaleFactor: 1,
      locale: 'zh-CN'
    });
    // Browser-level grants apply only to this disposable context. The fake
    // device flags above ensure no physical microphone is used.
    await page.context().grantPermissions(['microphone']);
    page.setDefaultTimeout(15000);
    page.on('pageerror', (e) => failures.push(e.message));
    page.on('console', (e) => {
      if (['warning', 'error'].includes(e.type())) log('console', { text: e.text().slice(0, 240) });
    });
    const allowed = new Set([src, 'http://127.0.0.1:' + host.port]);
    await page.route('**/*', (route) => {
      const url = new URL(route.request().url());
      if (allowed.has(url.origin) || ['data:', 'blob:'].includes(url.protocol))
        return route.continue();
      failures.push('Unexpected network request');
      return route.abort();
    });
    await page.exposeBinding('fixtureCall', ({ frame }, name, args) => {
      assert(frame === page.mainFrame());
      if (speaker && name === 'voice_profile') {
        ++speaker.reads;
        return { structuredContent: speaker.status };
      }
      if (speaker && name === 'voice_download') {
        speaker.downloads = (speaker.downloads || 0) + 1;
        speaker.status = { ...speaker.status, installed: true };
        return { structuredContent: speaker.status };
      }
      if (speaker && name === 'voice_forget') {
        speaker.changes.push(args);
        if (args.revision !== (speaker.status.revision || 'none'))
          throw Error('声纹已更改。请重新检查。');
        speaker.status = { installed: args.action !== 'uninstall', enrolled: false, revision: '' };
        return { structuredContent: speaker.status };
      }
      if (speaker && name === 'voice_save')
        speaker.saves.push({ clip: args.clip, profile: args.profile, full: args.full });
      return service.call(name, args);
    });
    // Instrument track lifetime without replacing getUserMedia or capturing its data.
    await page.addInitScript(() => {
      window.testTracks = [];
      window.testAudio = [];
      const media = navigator.mediaDevices;
      if (media) {
        const gum = media.getUserMedia.bind(media);
        media.getUserMedia = async (constraints) => {
          window.testAudio.push(constraints.audio);
          const stream = await gum(constraints);
          window.testTracks.push(...stream.getTracks());
          return stream;
        };
      }
    });
    async function openPanel() {
      await page.goto('http://127.0.0.1:' + host.port);
      await page.frameLocator('iframe').locator('#record').waitFor();
      frame = page.frames().find((f) => f.url().startsWith(src));
      assert(frame, 'Cross-site recorder missing');
      await frame.waitForFunction(() => !document.querySelector('#record').disabled);
    }
    await openPanel();
    const record = frame.locator('#record');
    const toggle = () => (values.touch ? record.tap() : record.click());
    await page.locator('textarea').fill('我的补充意见。');
    await page.locator('textarea').focus();
    const before = await snapshot('idle');
    assert.deepEqual(before.tracks, []);
    assert.equal(before.messages, 0);
    await shot('01-idle');
    async function stopAfterTwoSeconds() {
      const stop = await waitForAudio(frame, 2);
      if (values.touch) await stop.tap();
      else await stop.click();
    }
    async function take(n, expectedRows, expectedMessages) {
      await toggle();
      await frame.waitForFunction(() => document.querySelector('#deck').classList.contains('hot'));
      await page.waitForTimeout(1450);
      const hot = await snapshot('recording-' + n);
      assert.equal(hot.focus, 'TEXTAREA', 'Parent focus lost on start');
      assert.equal(hot.tracks.filter((s) => s === 'live').length, 1);
      if (n === 1) await shot('02-recording');
      await stopAfterTwoSeconds();
      const result = await frame.waitForFunction(
        (expected) => {
          if (!document.querySelector('#notice').hidden) return 'notice';
          return document.querySelectorAll('#clips .row').length === expected &&
            !document.querySelector('#ready').hidden &&
            !document.querySelector('#record').disabled;
        },
        expectedRows,
        { timeout: 12000 }
      );
      assert.equal(await result.jsonValue(), true, 'Panel reported an error while adding audio');
      const end = await snapshot('saved-' + n);
      assert.equal(end.tracks.length, hot.tracks.length, 'Stop unexpectedly opened a new track');
      assert(!end.overflow, 'Panel horizontal overflow');
      assert.equal(end.focus, 'TEXTAREA', 'Parent focus lost on stop');
      assert.equal(end.tracks.filter((s) => s !== 'ended').length, 0);
      assert.equal(end.unsafe, 0);
      assert.equal(end.messages, expectedMessages);
      assert.equal(end.sends, expectedMessages - 1);
      assert.equal(end.context?.content.length, expectedRows);
      assert(
        end.context.content.every((item) =>
          values.text
            ? item.type === 'text' && /\b[a-f0-9]{32}\.webm/.test(item.text)
            : item.type === 'resource_link' && item.mimeType === 'audio/webm'
        )
      );
      const clips = (await service.call('voice_library')).structuredContent.clips;
      assert.equal(clips.length, n);
      for (const clip of clips) {
        assert(clip.path.startsWith(temp + path.sep));
        assert.equal(fs.statSync(clip.path).mode & 0o777, 0o600);
        assert.equal(fs.statSync(clip.path).size, clip.size);
        assert(clip.ms > 150 && clip.ms <= clip.rawMs + 50);
        const pcm = execFileSync(
          'gst-launch-1.0',
          [
            '-q',
            'fdsrc',
            'fd=0',
            '!',
            'matroskademux',
            '!',
            'opusdec',
            '!',
            'audioconvert',
            '!',
            'audioresample',
            '!',
            'audio/x-raw,format=S16LE,rate=16000,channels=1',
            '!',
            'fdsink',
            'fd=1'
          ],
          { input: fs.readFileSync(clip.path), env, cwd: temp }
        );
        assert(Math.abs(pcm.length / 32 - clip.ms) < 65, 'Opus duration mismatch');
      }
      return end;
    }
    const ref = (block) => block.uri || block.text.match(/[a-f0-9]{32}\.webm/)[0];
    // Wait for the browser to publish initial cross-process iframe hit-test regions.
    await frame.evaluate(
      () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    );
    await page.waitForTimeout(220);
    if (output) {
      await frame.locator('#options summary').click();
      await frame.locator('#options').screenshot({
        path: path.join(
          output,
          values['speaker-archives'] ? 'setup-enroll.png' : 'setup-install.png'
        )
      });
      await frame.locator('#options summary').click();
    }
    if (values['speaker-archives']) {
      const choose = (label) =>
        frame.locator('#speakerButtons').getByRole('button', { name: label, exact: true }).click();
      const confirm = () => frame.locator('#yes').click();
      await frame.locator('#options summary').click();
      await choose('录入我的声纹');
      assert.deepEqual((await snapshot('profile-before-approval')).tracks, []);
      await confirm();
      const endEnrollment = await waitForAudio(frame, 11, { starting: true, timeout: 19000 });
      if (values.touch) await endEnrollment.tap();
      else await endEnrollment.click();
      await frame.waitForFunction(
        () => document.querySelector('#mode').textContent === '已筛选声纹',
        null,
        { timeout: 21000 }
      );
      const enrolled = await snapshot('profile-enrolled');
      assert.equal(enrolled.messages, 0);
      assert.equal(enrolled.sends, 0);
      assert.equal(enrolled.rows, 0);
      assert.equal(enrolled.context, null);
      assert.equal((await service.call('voice_library')).structuredContent.clips.length, 0);
      const stamp = path.join(matcher, 'voiceprint-v1.bin');
      assert.equal(fs.statSync(stamp).size, 820);
      assert.equal(fs.statSync(stamp).mode & 0o777, 0o600);
      await shot('10-profile');
      if (output)
        await frame.locator('#options').screenshot({ path: path.join(output, 'setup-done.png') });
      await page.locator('textarea').focus();
      await take(1, 1, 1);
      const clip = (await service.call('voice_library')).structuredContent.clips[0];
      assert.equal(typeof clip.filter.removed_ms, 'number');
      await choose('清除声纹');
      await frame.locator('#cancel').click();
      assert(fs.existsSync(stamp));
      await choose('清除声纹');
      await confirm();
      await frame.waitForFunction(() => document.querySelector('#mode').textContent === '人声优先');
      assert(!fs.existsSync(stamp));
      await choose('卸载组件');
      await confirm();
      await frame.getByRole('button', { name: '设置声纹筛选', exact: true }).waitFor();
      assert.equal(fs.readdirSync(matcher).length, 0);
      assert(fs.existsSync(clip.path));
      const final = await snapshot('profile-uninstalled');
      assert(final.tracks.every((t) => t === 'ended'));
      assert.equal(final.sends, 0);
      assert.equal(final.unsafe, 0);
      assert.equal(final.messages, 1);
      assert.equal(final.rows, 1);
      assert.deepEqual(failures, []);
      console.log(
        'PASS: real local speaker enrollment from a fake mic, no reference clip in draft, filtered speech, cancel, forget, uninstall preserving original draft.'
      );
      return;
    }
    if (values.faults) {
      const fail = (code) => page.evaluate((code) => (window.host.fail = code), code);
      // The browser has already opened a virtual mic. Delay the worklet long
      // enough to exercise cancellation, disconnection and the startup limit.
      await frame.evaluate(() => {
        window.delayed = [];
        window.pendingUrls = new Set();
        const revoke = URL.revokeObjectURL;
        URL.revokeObjectURL = (url) => {
          window.pendingUrls.delete(url);
          revoke.call(URL, url);
        };
        const Original = window.AudioContext;
        window.AudioContext = class extends Original {
          constructor(options) {
            super(options);
            window.lastContext = this;
            this.audioWorklet.addModule = (url) => {
              if (window.delayed.length === 3) {
                window.AudioContext = Original;
                return Promise.reject(new Error('Worklet unavailable'));
              }
              window.pendingUrls.add(url);
              return new Promise((resolve) => window.delayed.push(resolve));
            };
          }
        };
      });
      for (const [i, cause] of ['timeout', 'cancel', 'ended'].entries()) {
        await toggle();
        await frame.waitForFunction((n) => window.delayed.length === n, i + 1);
        assert.equal((await snapshot('waiting-' + cause)).tracks.at(-1), 'live');
        if (cause === 'cancel') await toggle();
        if (cause === 'ended')
          await frame.evaluate(() => {
            const track = window.testTracks.at(-1);
            track.stop();
            track.dispatchEvent(new Event('ended'));
          });
        await frame.waitForFunction(
          () => window.lastContext.state === 'closed' && window.pendingUrls.size === 0,
          null,
          { timeout: cause === 'timeout' ? 13000 : 2000 }
        );
        const idle = await snapshot('released-' + cause);
        assert(idle.tracks.every((state) => state === 'ended'));
        assert.equal(idle.phase, '开始录音');
        assert.equal(idle.rows, 0);
        assert.equal(idle.messages, 0);
        if (cause === 'timeout') assert.match(idle.notice, /超时/);
        if (cause === 'ended') assert.match(idle.notice, /断开/);
      }
      await fail('saved');
      await toggle();
      await frame.waitForFunction(() => document.querySelector('#deck').classList.contains('hot'));
      await frame.evaluate(() => window.delayed.forEach((complete) => complete()));
      assert.deepEqual((await snapshot('fallback-after-setup')).tracks, ['ended', 'ended', 'ended', 'live']);
      await stopAfterTwoSeconds();
      await frame.waitForFunction(() =>
        document.querySelector('#notice').innerText.includes('lost local save acknowledgment')
      );
      const first = await snapshot('save-response-lost');
      assert.equal(first.messages, 0);
      assert.equal(first.rows, 0);
      assert(!first.context);
      assert(first.tracks.every((state) => state === 'ended'));
      console.log('PASS: stalled worklet, cancellation, device loss, late results and fallback recording.');
      await shot('01-save-failure');
      await fail('attach');
      await frame.locator('#actions button').first().click();
      await frame.waitForFunction(() =>
        document.querySelector('#notice').innerText.includes('attach rejected')
      );
      await shot('02-attachment-failure');
      const second = await snapshot('attach-failed');
      assert.equal(second.messages, 0);
      assert.equal(second.rows, 0);
      assert(!second.context);
      assert.equal(
        (await service.call('voice_library')).structuredContent.clips.length,
        1,
        'Duplicate physical file'
      );
      await fail('committed');
      await frame.locator('#actions button').first().click();
      await frame.waitForFunction(() =>
        document.querySelector('#notice').innerText.includes('输入框')
      );
      const third = await snapshot('prompt-ack-lost');
      assert.equal(third.messages, 1);
      assert.equal(third.rows, 1);
      assert.equal(third.context.content.length, 1);
      await shot('03-prompt-ambiguous');
      await fail('');
      await frame.locator('#actions button').first().click();
      await frame.locator('#ready').waitFor();
      const fourth = await snapshot('saved');
      assert.equal(fourth.messages, 1);
      assert.equal(fourth.sends, 0);
      assert.equal(fourth.unsafe, 0);
      assert.equal(fourth.focus, 'TEXTAREA');
      await page.keyboard.press('Enter');
      await frame.waitForFunction(() => document.querySelector('#queue').hidden);
      await fail('prompt');
      await frame.locator('#showFiles').click();
      await frame.locator('#local [aria-label=加入当前草稿]').click();
      await frame.waitForFunction(() =>
        document.querySelector('#notice').innerText.includes('输入框')
      );
      assert.equal((await snapshot('prompt-rejected')).messages, 1);
      await fail('');
      await frame.locator('#actions button').last().click();
      await frame.locator('#ready').waitFor();
      const fifth = await snapshot('prompt-retried');
      assert.equal(fifth.messages, 2);
      assert.equal(fifth.draft.trim(), fourth.draft.slice('我的补充意见。'.length).trim());
      assert.equal(fifth.sends, 1);
      assert.equal(fifth.unsafe, 0);
      assert.deepEqual(failures, []);
      console.log(
        'PASS: lost save ACK, attachment rejection, lost draft ACK, rejected prompt, explicit recovery, exactly one file and one prompt per user message.'
      );
      await fail('reference');
      await frame.evaluate(() => location.reload());
      await frame.locator('#options summary').click();
      const enroll = async () => {
        await frame.getByRole('button', { name: '录入我的声纹', exact: true }).click();
        await frame.locator('#yes').click();
        await frame.locator('#deck.hot').waitFor();
      };
      await enroll();
      await waitForAudio(frame, 1);
      await toggle();
      await frame.locator('#notice').waitFor();
      assert.deepEqual(await page.evaluate(() => host.referenceMs || []), []);
      await enroll();
      await frame.evaluate(() => { window.testTracks.at(-1).enabled = false; });
      await frame.locator('#notice').waitFor({ timeout: 3000 });
      assert.match((await snapshot('muted-reference')).notice, /静音/);
      assert.deepEqual(await page.evaluate(() => host.referenceMs || []), []);
      await enroll();
      await frame.locator('#notice').waitFor({ timeout: 19000 });
      assert.deepEqual(await page.evaluate(() => host.referenceMs), [15000]);
      const done = await snapshot('reference-limit');
      assert(done.tracks.every((state) => state === 'ended'));
      assert.equal(done.messages, 2);
      assert.equal(done.sends, 1);
      // The second registration returns a malformed success, then even a
      // fresh status request fails. The old empty profile is no longer known.
      await enroll();
      const stopReference = await waitForAudio(frame, 10);
      await stopReference.click();
      await frame.waitForFunction(
        (phase) => document.querySelector('#phase').textContent === phase, done.phase
      );
      const registrations = await page.evaluate(() => host.referenceMs);
      assert.equal(registrations.length, 2);
      assert(registrations[1] >= 10000 && registrations[1] <= 15000);
      assert.notEqual(await frame.locator('#mode').innerText(), '已筛选声纹');
      const unconfirmed = await snapshot('invalid-registration');
      assert.match(unconfirmed.notice, /声纹/);
      const controls = frame.locator('#speakerButtons');
      assert.equal(await controls.getByRole('button', { name: /清除|卸载/ }).count(), 0);
      assert(await controls.getByRole('button', { name: '重新检查声纹' }).isVisible());
      assert.equal(unconfirmed.messages, done.messages);
      assert.equal(unconfirmed.sends, done.sends);
      assert.deepEqual(unconfirmed.context, done.context);
      assert(unconfirmed.tracks.every((state) => state === 'ended'));
      assert.equal((await service.call('voice_library')).structuredContent.clips.length, 1);
      assert.deepEqual(failures, []);
      console.log('PASS: short, muted or unconfirmed references rejected, 15s auto-stop, no draft change.');
      return;
    }
    if (values.legacy) {
      const prompt = await frame.locator('#prompt').textContent();
      assert(prompt.trim());
      const saved = [];
      for (const i of [1, 2]) {
        await toggle();
        await frame.waitForFunction(() =>
          document.querySelector('#deck').classList.contains('hot')
        );
        await stopAfterTwoSeconds();
        await frame.waitForFunction(
          (n) =>
            document.querySelectorAll('#clips .row').length === n &&
            !document.querySelector('#record').disabled,
          i
        );
        // Observe each save independently. The library may list newest first.
        const clips = (await service.call('voice_library')).structuredContent.clips;
        assert.equal(clips.length, i);
        const added = clips.filter((c) => !saved.some((prior) => prior.clip === c.clip));
        assert.equal(added.length, 1);
        saved.push(added[0]);
      }
      assert.equal((await snapshot('legacy-batch')).messages, 0);
      await frame.locator('#stage').click();
      await page.waitForFunction(() => host.messages.length === 1);
      const batch = await page.evaluate(() => host.messages[0].content);
      assert.equal(batch.length, 3);
      assert.equal(batch[0].type, 'text');
      assert.equal(batch[0].text, prompt);
      for (const [index, clip] of saved.entries()) {
        const block = batch[index + 1];
        assert.equal(block.type, 'resource_link');
        assert.match(block.name, /^[a-f0-9]{32}\.webm$/);
        assert.equal(block.name, clip.clip + '.webm');
        assert.equal(block.uri, clip.uri);
        assert.equal(block.mimeType, 'audio/webm');
        assert.equal(block.size, clip.size);
      }
      const filled = await snapshot('legacy-filled');
      assert.equal(filled.draft, before.draft + prompt);
      assert.equal(filled.messages, 1);
      assert.equal(filled.unsafe, 0);
      assert.equal(filled.sends, 0);
      assert.deepEqual(failures, []);
      console.log('PASS legacy: one safe draft request containing one prompt and two clips.');
      return;
    }
    if (values.edges || values.touch)
      await page.evaluate(() => {
        host.skippedFixture = { short_ms: 360, removed_ms: 930, uncertain_ms: 720 };
      });
    const one = await take(1, 1, 1);
    if (values.edges || values.touch) {
      const warning = await frame.locator('#clips .caution').first().textContent({ timeout: 2500 });
      assert.match(warning, /短句.*0\.36 秒.*补录.*不确定.*试听/);
    }
    assert(one.draft.startsWith('我的补充意见。') && one.draft.length > '我的补充意见。'.length);
    await shot('03-first');
    const two = await take(2, 2, 1);
    if (values.edges || values.touch)
      assert.equal(await frame.locator('#clips .row').last().locator('.caution').count(), 0);
    assert.equal(two.draft, one.draft);
    assert.equal(ref(two.context.content[0]), ref(one.context.content[0]));
    assert.notEqual(ref(two.context.content[1]), ref(one.context.content[0]));
    await shot('04-second');
    await page.evaluate(() => window.setTheme('dark'));
    await page.waitForTimeout(120);
    await shot('05-dark');
    await page.evaluate(() => window.setTheme('light'));
    const firstRow = frame.locator('#clips .row').first();
    if (!values.touch) {
      const waveform = firstRow.locator('.wave');
      await waveform.click();
      await frame.waitForFunction(() => document.querySelector('.wave.active'));
      await frame.waitForFunction(() =>
        document.querySelector('.wave.active')?.style.getPropertyValue('--position')
      );
      await firstRow.locator('.play').click();
      assert.equal(await frame.locator('.wave.active').count(), 0);
    }
    await firstRow.locator('button').last().click();
    await page.waitForFunction(() => host.context?.content.length === 1);
    const removed = await snapshot('removed-one');
    assert.equal(removed.focus, 'TEXTAREA');
    assert.equal(ref(removed.context.content[0]), ref(two.context.content[1]));
    assert.equal(removed.draft, two.draft);
    assert.equal(
      (await service.call('voice_library')).structuredContent.clips.length,
      2,
      'Removing a reference deleted its file'
    );
    await shot('06-removed');
    await page.keyboard.press('Enter');
    await frame.waitForFunction(() => document.querySelector('#queue').hidden);
    const sent = await page.evaluate(() => host.sent);
    assert.equal(sent.length, 1);
    assert.equal(sent[0].text, one.draft);
    assert.equal(sent[0].content.length, 1);
    assert.equal(ref(sent[0].content[0]), ref(two.context.content[1]));
    await snapshot('sent-by-enter');
    await shot('07-reset');
    const three = await take(3, 1, 2);
    assert.equal(three.draft.trim(), one.draft.slice('我的补充意见。'.length).trim());
    assert(!two.context.content.some((x) => ref(x) === ref(three.context.content[0])));
    await frame.locator('#showFiles').click();
    await frame.locator('#files').waitFor();
    await frame.waitForFunction(() => document.querySelectorAll('#local .row').length === 3);
    await shot('08-library');
    await frame.locator('#closeFiles').click();
    await frame.locator('#options summary').click();
    await frame.locator('#words summary').click();
    await page.waitForTimeout(200);
    await shot('09-options');
    if (values.edges) {
      await frame.locator('#options summary').click();
      await frame.locator('#words summary').click();
      await frame.locator('#clips .play').first().click();
      await frame.locator('#clips .play.running').waitFor();
      await frame.waitForFunction(() => !document.querySelector('.running'));
      assert(await frame.locator('#notice').isHidden(), 'Playback failed');
      await frame.locator('#showFiles').click();
      await frame.locator('#local .row [aria-pressed=false]').first().click();
      await frame.locator('#local .row [aria-pressed=true]').waitFor();
      let list = (await service.call('voice_library')).structuredContent.clips;
      assert.equal(list.filter((c) => c.keep).length, 1);
      const trash = frame.locator('#local [aria-label*=删除]').last();
      await trash.click();
      await frame.locator('#cancel').click();
      assert.equal((await service.call('voice_library')).structuredContent.clips.length, 3);
      await trash.click();
      await frame.locator('#yes').click();
      await frame.waitForFunction(() => document.querySelectorAll('#local .row').length === 2);
      assert.equal((await service.call('voice_library')).structuredContent.clips.length, 2);
      await frame.locator('#closeFiles').click();
      // Test permission denial, permission dialog cancellation and late media.
      await frame.evaluate(() => {
        const devices = navigator.mediaDevices;
        window.initialGUM = devices.getUserMedia.bind(devices);
        devices.getUserMedia = async () => {
          throw new DOMException('denied', 'NotAllowedError');
        };
      });
      await toggle();
      await frame.waitForFunction(() => /授权/.test(document.querySelector('#notice').innerText));
      await snapshot('permission-denied');
      await frame.evaluate(() => {
        navigator.mediaDevices.getUserMedia = async (constraints) => {
          await new Promise((r) => (window.givePermission = r));
          return window.initialGUM(constraints);
        };
      });
      await toggle();
      await frame.waitForFunction(() => typeof window.givePermission === 'function');
      await toggle();
      await frame.evaluate(() => window.givePermission());
      await frame.waitForFunction(
        () =>
          window.testTracks.length === 4 && window.testTracks.every((t) => t.readyState === 'ended')
      );
      await frame.evaluate(() => {
        navigator.mediaDevices.getUserMedia = window.initialGUM;
      });
      await snapshot('late-permission-cancelled');
      // Give the real media graph a test-only gain control. Silence still
      // delivers frames, unlike an interrupted context or an ended device.
      await frame.evaluate(() => {
        const NativeAudioContext = window.AudioContext;
        window.AudioContext = class extends NativeAudioContext {
          createMediaStreamSource(stream) {
            window.testContext = this;
            window.testGain = this.createGain();
            super.createMediaStreamSource(stream).connect(window.testGain);
            return window.testGain;
          }
        };
      });
      async function interruptedTake(kind, expectedRows, warning) {
        await toggle();
        const stop = await waitForAudio(frame, 2, { starting: true });
        if (kind === 'pause-and-mute') {
          await frame.evaluate(() => {
            window.testGain.gain.value = 0;
          });
          await frame.waitForFunction(() =>
            document.querySelector('#hint').textContent.includes('暂时没有声音')
          );
          assert.equal((await snapshot('silent-pause')).phase, '正在录音');
          await frame.evaluate(() => {
            window.testGain.gain.value = 1;
            window.testTracks.at(-1).enabled = false;
          });
          await frame.waitForFunction(() =>
            document.querySelector('#hint').textContent.includes('麦克风已静音')
          );
          await frame.evaluate(() => {
            window.testTracks.at(-1).enabled = true;
          });
          await frame.waitForFunction(() =>
            document.querySelector('#hint').textContent.includes('再点一次停止')
          );
          await page.waitForTimeout(1000);
          if (values.touch) await stop.tap();
          else await stop.click();
        } else if (kind === 'stall') {
          await frame.evaluate(() => window.testContext.suspend());
        } else {
          await frame.evaluate(() => {
            const track = window.testTracks.at(-1);
            track.stop();
            track.dispatchEvent(new Event('ended'));
          });
        }
        await frame.waitForFunction(
          (n) =>
            document.querySelectorAll('#clips .row').length === n &&
            !document.querySelector('#ready').hidden &&
            !document.querySelector('#record').disabled,
          expectedRows
        );
        const state = await snapshot(kind);
        assert.match(await frame.locator('#hint').innerText(), warning);
        assert.equal(state.unsafe, 0);
        assert.equal(state.sends, 1);
        assert.equal(state.messages, 2);
        assert.equal(state.context.content.length, expectedRows);
        assert(state.tracks.every((s) => s === 'ended'));
        const saved = (await service.call('voice_library')).structuredContent.clips;
        assert.equal(saved.length, expectedRows + 1);
        assert(saved.at(-1).ms > 500 && fs.existsSync(saved.at(-1).path));
      }
      await interruptedTake('pause-and-mute', 2, /曾静音.*补录/);
      await interruptedTake('stall', 3, /信号已中断.*补录/);
      await interruptedTake('disconnected', 4, /麦克风已断开.*补录/);
      console.log(
        'PASS: silence remains live, mute and recovery, stalled context, removed device, partial clips saved and no sends.'
      );
      await toggle();
      await frame.waitForFunction(() => document.querySelector('#deck').classList.contains('hot'));
      await page.evaluate(() =>
        document
          .querySelector('iframe')
          .contentWindow.postMessage(
            { jsonrpc: '2.0', method: 'ui/resource-teardown', id: 'bye', params: {} },
            '*'
          )
      );
      await frame.waitForFunction(
        () =>
          window.testTracks.length === 8 && window.testTracks.every((t) => t.readyState === 'ended')
      );
      assert.equal((await service.call('voice_library')).structuredContent.clips.length, 5);
      await snapshot('teardown');
      console.log(
        'PASS: playback, pin, delete/cancel, permission denied, late permission cancelled and resource teardown.'
      );
    }
    const last = await snapshot('finished');
    assert.equal(last.messages, 2);
    assert.equal(last.sends, 1);
    assert.equal(last.unsafe, 0);
    assert.deepEqual(failures, []);
    console.log(
      'PASS: virtual mic, 3 captures, one prompt per message, 2 simultaneous files, removal without deletion, native focus retained on click, Enter in simulated composer, no automatic send, playable WebM files.'
    );
    if (values.edges) {
      // The shared profile is a fixture. Device requests, encoding and storage
      // still run through the regular panel and the isolated local service.
      const profile = (revision) => ({
        installed: true, enrolled: !!revision, revision, supportsFull: true
      });
      speaker = { status: { installed: true, enrolled: true }, reads: 0, changes: [], saves: [] };
      await openPanel();
      await frame.locator('#options summary').click();
      const controls = frame.locator('#speakerButtons');
      const choose = (name) => controls.getByRole('button', { name, exact: true }).click();
      const yes = frame.locator('#yes');
      const destructive = controls.getByRole('button', { name: /清除|卸载/ });
      assert.equal(await destructive.count(), 0);
      for (const status of [profile('none'), profile(' '), { ...profile('1-a'), enrolled: false }]) {
        speaker.status = status;
        const reads = speaker.reads;
        await choose('重新检查声纹');
        await frame.waitForFunction(() => !document.querySelector('#record').disabled);
        assert(speaker.reads > reads);
        assert.equal(await destructive.count(), 0);
      }
      speaker.status = { ...profile('1-a'), installed: false };
      await choose('重新检查声纹');
      await frame.waitForFunction(() => !document.querySelector('#record').disabled);
      assert.equal(await destructive.count(), 0);
      assert.equal(await frame.locator('#mode').innerText(), '声纹不可用');
      await choose('恢复声纹组件');
      await frame.locator('#cancel').click();
      assert.equal(speaker.downloads, undefined);
      await choose('恢复声纹组件');
      await yes.click();
      await frame.waitForFunction(() => !document.querySelector('#record').disabled);
      assert.deepEqual(speaker.status, profile('1-a'));
      assert.equal(speaker.downloads, 1);
      assert.deepEqual(await frame.evaluate(() => window.testAudio), []);
      await choose('清除声纹');
      await frame.locator('#cancel').click();
      assert.deepEqual(speaker.changes, []);
      async function change(action, replacement) {
        const revision = speaker.status.revision || 'none';
        await choose(action === 'forget' ? '清除声纹' : '卸载组件');
        const reads = speaker.reads;
        if (replacement) speaker.status = profile(replacement);
        await yes.click();
        await frame.waitForFunction(() => !document.querySelector('#record').disabled);
        assert.deepEqual(speaker.changes.at(-1), { action, revision });
        if (replacement) {
          assert.equal(speaker.status.revision, replacement);
          assert(speaker.reads > reads, 'Re-read the current profile after a stale confirmation');
          assert.match(await frame.locator('#notice').innerText(), /声纹/);
        } else assert.equal(speaker.status.enrolled, false);
      }
      await change('forget', '2-b');
      await change('uninstall', '3-c');
      await change('forget');
      await change('uninstall', '4-d');
      await change('forget');
      await change('uninstall');
      assert.equal(speaker.status.installed, false);
      assert.equal(speaker.changes.length, 6);
      assert.deepEqual(await frame.evaluate(() => window.testAudio), []);
      console.log('PASS: missing revision, cancellation, stale and current forget and uninstall requests.');

      speaker.status = profile('5-e');
      await openPanel();
      await frame.locator('#options summary').click();
      const full = frame.locator('#fullRecording');
      await full.click();
      speaker.status = profile('');
      await frame.locator('#record').click();
      await frame.locator('#cancel').click();
      assert.equal(await full.getAttribute('aria-checked'), 'true');
      await frame.locator('#record').click();
      const ordinary = frame.getByRole('button', { name: '改用普通录音', exact: true });
      await ordinary.waitFor();
      assert.deepEqual(await frame.evaluate(() => window.testAudio), []);
      await ordinary.click();
      const stop = await waitForAudio(frame, 2, { starting: true });
      assert.equal(await full.getAttribute('aria-checked'), 'false');
      assert.equal(await frame.locator('#phase').innerText(), '正在录音');
      const requests = await frame.evaluate(() => window.testAudio);
      assert.equal(requests.length, 1);
      for (const key of ['noiseSuppression', 'echoCancellation', 'autoGainControl'])
        assert.equal(requests[0][key], true, key);
      await stop.click();
      await frame.locator('#ready').waitFor();
      assert.equal(speaker.saves.length, 1);
      const [save] = speaker.saves;
      assert.equal(save.profile, false);
      assert.equal(save.full, undefined);
      const clips = (await service.call('voice_library')).structuredContent.clips;
      const clip = clips.find((c) => c.clip === save.clip);
      assert(clip && !clip.full && clip.ms > 0);
      const ordinaryState = await snapshot('ordinary-after-profile-loss');
      assert.equal(ordinaryState.messages, 1);
      assert.equal(ordinaryState.sends, 0);
      assert.equal(ordinaryState.unsafe, 0);
      assert.deepEqual(failures, []);
      console.log('PASS: confirming ordinary mode clears full capture, processing and save flags.');
    }
  } catch (error) {
    if (page && frame) {
      try {
        const detail = await snapshot('failure');
        console.error('PANEL_CHECK ' + failureCode(detail));
        console.error('Panel state:', detail);
        await shot('failure');
      } catch {}
    }
    if (failures.length) console.error(failures);
    throw error;
  } finally {
    if (output)
      fs.writeFileSync(
        path.join(output, 'trace.json'),
        JSON.stringify({ timeline, failures }, null, 2)
      );
    await browser?.close();
    host?.close();
    child?.close();
    await service?.close();
    fs.rmSync(temp, { recursive: true, force: true });
  }
}
// Node can exit with an unresolved promise if its last handle disappears.
process.exitCode = 1;
run().then(() => { process.exitCode = 0; }, (error) => console.error(error));
