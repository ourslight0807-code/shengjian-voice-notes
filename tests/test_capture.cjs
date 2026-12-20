/*
 * node tests/test_capture.cjs [path-to-desktop/capture.js]
 * Pure, deterministic media simulation. No browser, sound hardware, temporary
 * files, accounts or network. Run the production processor in the same rig.
 */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const source = path.resolve(process.argv[2] || path.join(__dirname, '../desktop/capture.js'));
const renderer = fs.readFileSync(source, 'utf8');
const worker = fs.readFileSync(path.join(path.dirname(source), 'audio-processor.js'), 'utf8');
function deferred() {
  let resolve, reject;
  const promise = new Promise((ok, fail) => {
    resolve = ok;
    reject = fail;
  });
  return { promise, resolve, reject };
}
const flush = () => new Promise((resolve) => setImmediate(resolve));

function rig(options = {}) {
  const tracks = [];
  const contexts = [];
  const processors = [];
  const modules = [];
  const feeds = [];
  const constraints = [];
  const ticks = [];
  const stops = [];
  const timers = new Map();
  let now = 1,
    counter = 0;
  function timer(fn, wait = 0, repeat = false) {
    const interval = Math.max(1, Number(wait) || 0);
    timers.set(++counter, { fn, interval, repeat, at: now + interval });
    return counter;
  }
  function advance(ms) {
    const end = now + ms;
    for (;;) {
      const next = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
      if (!next || next[1].at > end) break;
      const [id, t] = next;
      now = t.at;
      if (t.repeat) t.at += t.interval;
      else timers.delete(id);
      t.fn();
    }
    now = end;
  }
  const stream = () => {
    const t = {
      readyState: 'live',
      muted: false,
      enabled: true,
      stops: 0,
      onended: null,
      stop() {
        this.stops++;
        this.readyState = 'ended';
      }
    };
    tracks.push(t);
    return { getTracks: () => [t], getAudioTracks: () => [t] };
  };
  class Context {
    constructor(opts) {
      options.configs?.push(opts);
      if (opts.sinkId && options.rejectSink) throw options.rejectSink;
      contexts.push(this);
      assert.equal(opts.sampleRate, 16000);
      this.sampleRate = options.sampleRate || 16000;
      this.currentTime = options.audioTime;
      if (options.noScript) this.createScriptProcessor = undefined;
      this.state = 'running';
      this.closes = 0;
      this.destination = {};
      if (!options.legacy)
        this.audioWorklet = {
          addModule: (url) => {
            modules.push(url);
            if (options.denyModule) return Promise.reject(new Error('Module blocked'));
            return options.module || Promise.resolve();
          }
        };
    }
    resume() {
      return options.resume || Promise.resolve();
    }
    close() {
      this.state = 'closed';
      this.closes++;
      return Promise.resolve();
    }
    createMediaStreamSource() {
      const src = {
        disconnects: 0,
        disconnect() {
          this.disconnects++;
        },
        connect(node) {
          this.node = node;
        }
      };
      feeds.push(src);
      return src;
    }
    createScriptProcessor(_size, inputs, outputs) {
      assert.equal(inputs, 1);
      assert.equal(outputs, 1);
      const proc = {
        disconnects: 0,
        disconnect() {
          this.disconnects++;
        },
        connect: (target) => assert.equal(target, this.destination),
        push: (f) => proc.onaudioprocess?.({ inputBuffer: { getChannelData: () => f } })
      };
      processors.push(proc);
      return proc;
    }
  }
  if (options.sink) Object.defineProperty(Context.prototype, 'sinkId', { value: '' });
  class Worklet {
    constructor(_context, name, opts) {
      assert.equal(name, 'voice-notes-pcm');
      assert.equal(opts.numberOfOutputs, 0);
      assert.equal(opts.channelCount, 1);
      if (options.denyProcessor) throw new DOMException('Processor unavailable', 'InvalidStateError');
      this.requests = [];
      this.port = {
        closes: 0,
        postMessage: (message) => {
          if (options.brokenPort) throw new Error('Port unavailable');
          this.requests.push(message);
        },
        close() {
          this.closes++;
        }
      };
      this.disconnects = 0;
      this.push = (f) => this.port.onmessage?.({ data: f });
      processors.push(this);
    }
    disconnect() {
      this.disconnects++;
    }
  }
  const fake = {
    window: { AudioContext: Context, AudioWorkletNode: Worklet },
    AudioContext: Context,
    AudioWorkletNode: Worklet,
    performance: { now: () => (options.clock ? options.clock(now) : now) },
    Date: { now: () => (options.wall ? options.wall(now) : now) },
    navigator: {
      permissions: options.permissions,
      mediaDevices: {
        getUserMedia: async (config) => {
          constraints.push(config);
          if (options.error) throw options.error;
          return options.permission?.promise || stream();
        }
      }
    },
    setTimeout: (fn, ms) => timer(fn, ms),
    clearTimeout: (id) => timers.delete(id),
    setInterval: (fn, ms) => timer(fn, ms, true),
    clearInterval: (id) => timers.delete(id),
    btoa,
    Math,
    Int16Array,
    Uint8Array
  };
  if (options.fixedBuffers) {
    fake.ArrayBuffer = class FixedArrayBuffer {
      constructor(size) {
        return new ArrayBuffer(size);
      }
    };
  }
  // Pass the fakes as lexical bindings so the 15-minute sample loop runs
  // without a VM global proxy lookup for every individual sample.
  const microphone = vm.compileFunction(
    renderer + '\nreturn microphone;',
    Object.keys(fake)
  )(...Object.values(fake));
  const device = microphone(
    (...args) => ticks.push(args),
    (reason) => {
      stops.push(reason);
      // The composer may ignore callbacks for a draft that has changed.
      if (!options.staleDraft) device.close();
    },
    options.reference,
    options.onReady,
    options.full
  );
  const push = (arr) => processors.at(-1).push(arr);
  const samples = (durationMs, peak = 0.3) => push(new Float32Array(16 * durationMs).fill(peak));
  function clean() {
    assert.equal(timers.size, 0, 'capture timer leaked');
    for (const track of tracks) {
      assert.equal(track.readyState, 'ended');
      assert.equal(track.stops, 1);
      assert.equal(track.onended ?? null, null);
      assert.equal(track.onmute ?? null, null);
      assert.equal(track.onunmute ?? null, null);
    }
    for (const ctx of contexts) {
      assert.equal(ctx.closes, 1);
      assert.equal(ctx.onstatechange ?? null, null);
    }
    for (const src of feeds) assert.equal(src.disconnects, 1);
    for (const node of processors) {
      assert.equal(node.disconnects, 1);
      if (node.port) {
        assert.equal(node.port.closes, 1);
        assert.equal(node.port.onmessage, null);
      } else assert.equal(node.onaudioprocess, null);
    }
  }
  return {
    device,
    advance,
    stream,
    push,
    samples,
    tracks,
    processors,
    contexts,
    modules,
    timers,
    ticks,
    stops,
    constraints,
    clean
  };
}

function processor(postMessage) {
  let Klass;
  vm.runInNewContext(worker, {
    AudioWorkletProcessor: class {
      port = { postMessage };
    },
    registerProcessor: (name, k) => {
      assert.equal(name, 'voice-notes-pcm');
      Klass = k;
    }
  });
  return new Klass();
}

test('worklet forwards the first channel only and tolerates empty input', () => {
  const sent = [];
  const node = processor((m) => sent.push(structuredClone(m))),
    first = new Float32Array([-0.8, 0.2, 0.4, 0.8]).subarray(1, 3);
  assert.equal(node.process([]), true);
  assert.equal(node.process([[new Float32Array(0)]]), true);
  assert.equal(node.process([[first, new Float32Array([0.9])]]), true);
  assert.deepEqual(sent, [first]);
  assert.deepEqual(new Float32Array(sent[0].buffer), first, 'unexpected samples outside frame');
});

test('stop releases input now but encodes all PCM queued before the worklet acknowledgement', async () => {
  const r = rig();
  await r.device.setup();
  assert.deepEqual(r.modules, ['/assets/voice-notes-pcm-1.4.js']);
  const queue = [],
    worker = processor((message) => queue.push(message)),
    tail = new Float32Array(128).fill(0.75);
  r.samples(144, 0.25);
  worker.process([[tail]]);
  const first = r.device.stop(),
    second = r.device.stop();
  // Re-entering setup during the drain must not open a second device.
  await r.device.setup();
  assert.equal(r.constraints.length, 1);
  assert.equal(r.tracks[0].stops, 1);
  assert.equal(r.processors[0].port.closes, 0);
  assert.deepEqual(r.processors[0].requests, ['stop']);
  worker.port.onmessage({ data: 'stop' });
  assert.equal(worker.process([[tail]]), false);
  assert.deepEqual(queue, [tail, 'stopped']);
  for (const item of queue) r.push(item);
  r.samples(10, 0.125);
  assert.deepEqual(await Promise.all([first, second]), ['', '']);
  assert.equal(await r.device.stop(), '');
  assert.equal(r.stops.length, 0);
  const pcm = Buffer.from(r.device.encode(), 'base64');
  assert.equal(pcm.length, 152 * 32);
  assert.equal(pcm.readInt16LE(pcm.length - 2), 24575);
  r.clean();
});

test('full takes request unprocessed capture, without changing ordinary or enrollment constraints', async () => {
  for (const legacy of [false, true]) {
    for (const [full, reference] of [[true, false], [false, false], [false, true], [true, true]]) {
      const r = rig({ legacy, full, reference });
      await r.device.setup();
      const audio = r.constraints[0].audio;
      for (const k of ['noiseSuppression', 'echoCancellation', 'autoGainControl'])
        assert.equal(audio[k], reference || !full, k);
      if (full && !reference) {
        r.samples(8, 0.02);
        r.samples(2600, 0);
        r.samples(32, -0.02);
        const ending = r.device.stop();
        if (!legacy) r.push('stopped');
        assert.equal(await ending, '');
        const pcm = Buffer.from(r.device.encode(), 'base64');
        assert.equal(pcm.length, 2640 * 32);
        assert.equal(pcm.readInt16LE(0), 655);
        assert.equal(pcm.readInt16LE(pcm.length - 2), -655);
      }
      r.device.discard();
      r.clean();
    }
  }
});

test('ready fires once on the first enabled, unmuted frame and keeps even a silent frame', async () => {
  for (const legacy of [true, false]) {
    let calls = 0;
    const r = rig({ legacy, onReady: () => calls++ });
    await r.device.setup();
    const track = r.tracks[0];
    r.samples(0);
    track.muted = true;
    r.samples(8, 0);
    track.muted = false;
    track.enabled = false;
    r.samples(8, 0);
    track.enabled = true;
    assert.equal(calls, 0);
    r.samples(8, 0);
    assert.equal(calls, 1);
    r.samples(144, 0.5);
    assert.equal(calls, 1);
    const stopping = r.device.stop();
    if (!legacy) r.push('stopped');
    assert.equal(await stopping, '');
    const bytes = Buffer.from(r.device.encode(), 'base64');
    assert.equal(bytes.length, 152 * 32);
    assert.equal(bytes.readInt16LE(254), 0);
    assert.equal(bytes.readInt16LE(256), 16384);
    r.clean();
  }
});

test('ready identifies known multichannel input without requiring device details', async () => {
  for (const channels of [undefined, 1, 2, 6, 'blocked']) {
    const flags = [],
      r = rig({ onReady: (multi) => flags.push(multi) });
    await r.device.setup();
    if (channels) {
      r.tracks[0].getSettings = () => {
        if (channels === 'blocked') throw new DOMException('unavailable', 'NotAllowedError');
        return { channelCount: channels };
      };
    }
    r.samples(500);
    assert.deepEqual(flags, [channels > 1]);
    r.device.discard();
    r.clean();
  }
});

test('multichannel warning latches on route changes, including right before stop', async () => {
  for (const legacy of [false, true]) for (const immediate of [false, true]) {
    const ready = [];
    const r = rig({ legacy, full: true, onReady: (value) => ready.push(value) });
    await r.device.setup();
    let channels = 1;
    r.tracks[0].getSettings = () => ({ channelCount: channels });
    r.samples(450);
    channels = 2;
    if (!immediate) {
      r.advance(540);
      channels = 1;
    }
    const stopped = r.device.stop();
    if (!legacy) r.push('stopped');
    assert.equal(await stopped, '');
    assert.equal(r.device.multichannel, true);
    assert.deepEqual(ready, [false]);
    assert.equal(Buffer.from(r.device.encode(), 'base64').length, 450 * 32);
    r.clean();
  }
});

test('invalid samples preserve frame length, flag the take and invalidate enrollment', async () => {
  for (const legacy of [false, true]) {
    for (const mode of [{}, { full: true }, { reference: true }]) {
      const r = rig({ ...mode, legacy });
      await r.device.setup();
      r.samples(11000, 0.25);
      r.push(Float32Array.of(-0.5, NaN, Infinity, -Infinity, 0.5));
      r.advance(90);
      const stopping = r.device.stop();
      if (!legacy) r.push('stopped');
      assert.ok(await stopping);
      if (mode.reference) assert.throws(() => r.device.encode());
      else {
        assert.equal(r.ticks.at(-1)[1], 0.5);
        const pcm = Buffer.from(r.device.encode(), 'base64');
        assert.equal(pcm.length, 11000 * 32 + 10);
        assert.deepEqual(
          Array.from({ length: 5 }, (_, i) => pcm.readInt16LE(pcm.length - 10 + 2 * i)),
          [-16384, 0, 0, 0, 16384]
        );
      }
      r.clean();
    }
  }
});

test('startup cannot report ready or stay open indefinitely on muted input', async () => {
  let calls = 0;
  const r = rig({ onReady: () => calls++ });
  await r.device.setup();
  r.tracks[0].muted = true;
  for (let i = 0; i < 40; i++) {
    r.samples(100, 0);
    r.advance(100);
  }
  assert.equal(calls, 0);
  assert.equal(r.stops.length, 1);
  assert.throws(() => r.device.encode());
  r.clean();
});

test('startup mute does not spoil the take once usable frames arrive', async () => {
  for (const reference of [false, true]) {
    let ready = 0;
    const r = rig({ reference, full: !reference, onReady: () => ready++ });
    await r.device.setup();
    r.tracks[0].muted = true;
    r.samples(800, 0);
    r.advance(800);
    assert.equal(ready, 0);
    assert.deepEqual(r.stops, []);
    r.tracks[0].muted = false;
    r.samples(11000);
    assert.equal(ready, 1);
    const stopping = r.device.stop();
    r.push('stopped');
    assert.equal(await stopping, '');
    assert.equal(Buffer.from(r.device.encode(), 'base64').length, 11000 * 32);
    r.clean();
  }
});

test('no frames or a first frame already past the watchdog deadline cannot start a take', async () => {
  for (const legacy of [false, true]) {
    for (const lateFrame of [false, true]) {
      let ready = 0;
      const r = rig({ legacy, onReady: () => ready++ });
      await r.device.setup();
      r.advance(3232);
      if (lateFrame) r.samples(legacy ? 32 : 8);
      r.advance(90);
      assert.equal(ready, 0);
      assert.equal(r.stops.length, 1);
      assert.ok(r.stops[0]);
      assert.throws(() => r.device.encode());
      r.clean();
    }
  }
});

test('a failed first frame explains the input state and requires an explicit new take', async () => {
  for (const legacy of [false, true]) {
    for (const problem of ['frozen', 'moving', 'unknown', 'muted', 'disabled', 'ended']) {
      let ready = 0;
      const r = rig({ legacy, audioTime: problem === 'unknown' ? undefined : 0.136, onReady: () => ready++ });
      await r.device.setup();
      if (problem === 'moving') r.contexts[0].currentTime += 3;
      if (problem === 'muted') r.tracks[0].muted = true;
      if (problem === 'disabled') r.tracks[0].enabled = false;
      if (problem === 'ended') r.tracks[0].readyState = 'ended';
      r.advance(3300);
      r.samples(500);
      r.advance(60000);
      await r.device.setup();
      assert.equal(ready, 0);
      assert.equal(r.stops.length, 1);
      const message = r.stops[0];
      if (problem === 'ended') assert.match(message, /断开/);
      else if (problem === 'muted' || problem === 'disabled') assert.match(message, /静音/);
      else assert.match(message, /等待麦克风信号超时/);
      assert.equal(message.includes('音频时钟未推进'), problem === 'frozen');
      assert.match(message, /未保存.*重试/);
      assert.throws(() => r.device.encode());
      assert.equal(r.constraints.length, 1);
      r.clean();
    }
  }
});

test('capture uses a silent sink when available and falls back before any device request', async () => {
  for (const mode of ['old', 'supported', 'unsupported', 'denied']) {
    const configs = [];
    const rejectSink = mode === 'denied' ? new DOMException('', 'SecurityError') :
      mode === 'unsupported' ? new DOMException('', 'NotSupportedError') : null;
    if (mode === 'denied') {
      assert.throws(() => rig({ configs, sink: true, rejectSink }), { name: 'SecurityError' });
      assert.equal(configs.length, 1);
      continue;
    }
    const r = rig({ configs, sink: mode !== 'old', rejectSink });
    assert.equal(configs[0].sinkId?.type, mode === 'old' ? undefined : 'none');
    assert.equal(configs.length, mode === 'unsupported' ? 2 : 1);
    if (mode === 'unsupported') assert.equal(configs[1].sinkId, undefined);
    await r.device.setup();
    assert.equal(r.constraints.length, 1);
    r.samples(240);
    r.device.close();
    assert.equal(Buffer.from(r.device.encode(), 'base64').length, 240 * 32);
    r.clean();
  }
});

test('a slow first frame still permits all 15 seconds of speaker enrollment', async () => {
  for (const legacy of [false, true]) {
    let ready = 0;
    const r = rig({ reference: true, legacy, onReady: () => ready++ });
    await r.device.setup();
    r.advance(2400);
    assert.equal(ready, 0);
    const step = legacy ? 32 : 8;
    for (let ms = 0; ms < 15000; ms += step) {
      r.advance(step);
      r.samples(step);
    }
    assert.equal(ready, 1);
    assert.deepEqual(r.stops, ['']);
    assert.equal(Buffer.from(r.device.encode(), 'base64').length, 15000 * 32);
    r.clean();
  }
});

test('discard cancels a pending stop, ignores late queued frames and resolves the wait', async () => {
  const r = rig();
  await r.device.setup();
  r.samples(500);
  const late = r.processors[0].port.onmessage;
  const stopping = r.device.stop();
  assert.throws(() => r.device.encode(), /尚未结束/);
  r.device.discard();
  r.clean();
  late({ data: new Float32Array(4000) });
  late({ data: 'stopped' });
  r.advance(1000);
  await stopping;
  assert.throws(() => r.device.encode());
  assert.equal(r.stops.length, 0);
  r.clean();
});

test('an ordinary frame delivered alongside an interruption still counts toward 150 ms', async () => {
  const r = rig();
  await r.device.setup();
  r.samples(144);
  r.tracks[0].readyState = 'ended';
  r.samples(8, 0.5);
  assert.equal(r.stops.length, 1);
  assert.ok(r.stops[0]);
  assert.equal(Buffer.from(r.device.encode(), 'base64').length, 152 * 32);
  r.clean();
});

test('a device disconnect still drains posted samples for ordinary and full takes', async () => {
  for (const full of [false, true]) {
    const r = rig({ full, staleDraft: true });
    await r.device.setup();
    r.samples(144);
    r.tracks[0].readyState = 'ended';
    r.tracks[0].onended();
    assert.equal(r.tracks[0].stops, 1);
    assert.equal(r.stops.length, 1);
    const stopping = r.device.stop();
    r.samples(8, -0.75);
    r.push('stopped');
    assert.match(await stopping, /断开/);
    assert.equal(r.stops.length, 1);
    const pcm = Buffer.from(r.device.encode(), 'base64');
    assert.equal(pcm.length, 152 * 32);
    assert.equal(pcm.readInt16LE(pcm.length - 2), -24576);
    r.clean();
  }
});

test('audio errors release the mic and drain earlier ordinary PCM even without an acknowledgement', async () => {
  for (const fault of ['context', 'processor']) {
    for (const mode of [{}, { full: true }, { reference: true }]) {
      const r = rig({ ...mode, staleDraft: true });
      await r.device.setup();
      r.samples(mode.reference ? 11000 : 144);
      if (fault === 'context') r.contexts[0].onerror();
      else r.processors[0].onprocessorerror();
      assert.equal(r.tracks[0].stops, 1);
      assert.equal(r.stops.length, 1);
      const stopping = r.device.stop();
      r.samples(8, -0.75);
      r.advance(251);
      assert.match(await stopping, /中断|出错/);
      assert.equal(r.stops.length, 1);
      if (mode.reference) assert.throws(() => r.device.encode());
      else {
        const pcm = Buffer.from(r.device.encode(), 'base64');
        assert.equal(pcm.length, 152 * 32);
        assert.equal(pcm.readInt16LE(pcm.length - 2), -24576);
      }
      r.clean();
    }
  }
});

test('a brief interruption during reference capture is rejected even after recovery', async () => {
  for (const event of ['mute', 'disabled', 'watchdog']) {
    const r = rig({ reference: true });
    await r.device.setup();
    r.samples(11000);
    const track = r.tracks[0];
    if (event === 'mute') track.onmute();
    else {
      track.enabled = false;
      if (event === 'disabled') r.samples(8, 0);
      else r.advance(100);
      track.enabled = true;
    }
    r.samples(8);
    assert.equal(r.stops.length, 1);
    assert.match(r.stops[0], /静音/);
    assert.throws(() => r.device.encode());
    r.clean();
  }
});

test('failed finalization marks partial ordinary takes and discards speaker references', async () => {
  for (const failure of ['timeout', 'brokenPort', 'processor', 'suspended']) {
    for (const reference of [true, false]) {
      const r = rig({ reference, brokenPort: failure === 'brokenPort' });
      await r.device.setup();
      r.samples(11000);
      const stopping = r.device.stop();
      assert.equal(r.tracks[0].stops, 1);
      if (failure === 'timeout') r.advance(300);
      if (failure === 'processor') r.processors[0].onprocessorerror();
      if (failure === 'suspended') {
        r.contexts[0].state = 'suspended';
        r.push('stopped');
      }
      r.clean();
      assert.ok(await stopping);
      assert.deepEqual(r.stops, []);
      if (reference) assert.throws(() => r.device.encode());
      else assert.equal(Buffer.from(r.device.encode(), 'base64').length, 11000 * 32);
    }
  }
});

test('manual stops detect capture faults even before the next timer or event', async () => {
  for (const state of ['ended', 'muted', 'disabled', 'suspended']) {
    for (const reference of [true, false]) {
      const r = rig({ reference });
      await r.device.setup();
      r.samples(11000);
      const track = r.tracks[0];
      if (state === 'ended') track.readyState = 'ended';
      if (state === 'muted') track.muted = true;
      if (state === 'disabled') track.enabled = false;
      if (state === 'suspended') r.contexts[0].state = 'suspended';
      const stopping = r.device.stop();
      r.push('stopped');
      assert.match(await stopping, /断开|静音|中断/);
      if (reference) assert.throws(() => r.device.encode());
      else assert.equal(Buffer.from(r.device.encode(), 'base64').length, 11000 * 32);
      r.clean();
    }
  }
});

for (const resume of [false, true]) {
  const action = resume ? 'a resumed frame' : 'a manual stop';
  test(action + ' checks the last frame before the next watchdog tick', async () => {
    for (const legacy of [false, true]) {
      for (const mode of [{}, { full: true }, { reference: true }]) {
        for (const gap of [3200, 3232]) {
          const r = rig({ ...mode, legacy });
          await r.device.setup();
          // Finish on a 90 ms tick. The watchdog sees 3150 ms, then 3240 ms.
          for (let i = 0; i < 12; i++) {
            r.advance(960);
            r.samples(960);
          }
          r.advance(gap);
          assert.deepEqual(r.stops, []);
          if (resume) r.samples(legacy ? 32 : 8);
          const stopping = r.device.stop();
          if (!legacy) {
            // Draining a queued tail can cross 3200 ms after a valid stop.
            r.advance(45);
            if (!resume) r.samples(8);
            r.push('stopped');
          }
          const reason = await stopping;
          const stalled = gap > 3200;
          if (stalled) assert.match(reason, /中断/);
          else assert.equal(reason, '');
          assert.deepEqual(r.stops, stalled && resume ? [reason] : []);
          if (stalled && mode.reference) assert.throws(() => r.device.encode());
          else {
            const tail = legacy ? (resume ? 32 : 0) : 8;
            assert.equal(Buffer.from(r.device.encode(), 'base64').length, (11520 + tail) * 32);
          }
          r.clean();
        }
      }
    }
  });
}

test('a delayed ScriptProcessor warns at stop or on resumption without trimming PCM', async () => {
  for (const mode of [{}, { full: true }, { reference: true }]) {
    for (const delay of [0.032, 0.48]) {
      for (const resume of [false, true]) {
        for (const legacy of [true, false]) {
          const r = rig({ ...mode, legacy });
          await r.device.setup();
          const ctx = r.contexts[0];
          ctx.currentTime = 0;
          // Simulate normal 512-sample callbacks for just over ten seconds.
          for (let i = 0; i < 313; i++) {
            ctx.currentTime += 0.032;
            r.samples(32, 0.25);
          }
          ctx.currentTime += delay;
          if (resume) {
            r.samples(32, -0.5);
            ctx.currentTime += 0.032;
          }
          const stopping = r.device.stop();
          if (!legacy) r.push('stopped');
          const reason = await stopping;
          const risk = legacy && delay === 0.48;
          if (risk) assert.match(reason, /卡顿.*缺失.*重复/);
          else assert.equal(reason, '');
          if (risk && mode.reference) assert.throws(() => r.device.encode());
          else {
            const pcm = Buffer.from(r.device.encode(), 'base64');
            assert.equal(pcm.length, (313 + Number(resume)) * 1024);
            assert.equal(pcm.readInt16LE(0), 8192);
            assert.equal(pcm.readInt16LE(pcm.length - 2), resume ? -16384 : 8192);
          }
          r.clean();
        }
      }
    }
  }
});

test('a paused monotonic clock warns without dropping the resumed audio', async () => {
  for (const legacy of [false, true]) {
    for (const mode of [{}, { full: true }, { reference: true }]) {
      for (const action of ['stop', 'frame', 'watchdog', 'small', 'backwards']) {
        let offset = 0;
        const r = rig({ ...mode, legacy, wall: (now) => now + offset });
        await r.device.setup();
        r.samples(11000);
        offset = action === 'small' ? 800 : action === 'backwards' ? -120000 : 120000;
        if (action === 'watchdog') r.advance(90);
        if (action === 'frame' || action === 'watchdog') {
          if (action === 'watchdog') offset = 0; // The timer saw the jump before the next frame.
          r.samples(32, -0.5);
          offset = 0;
        }
        if (!mode.reference) assert.deepEqual(r.stops, []);
        const stopping = r.device.stop();
        if (!legacy) r.push('stopped');
        const reason = await stopping;
        if (action === 'small' || action === 'backwards') assert.equal(reason, '');
        else assert.match(reason, /系统时间/);
        if (mode.reference && reason) assert.throws(() => r.device.encode());
        else {
          const pcm = Buffer.from(r.device.encode(), 'base64');
          const resumed = action === 'frame' || action === 'watchdog';
          assert.equal(pcm.length, (11000 + (resumed ? 32 : 0)) * 32);
          if (resumed) assert.equal(pcm.readInt16LE(pcm.length - 2), -16384);
        }
        r.clean();
      }
    }
  }
});

test('a backwards capture clock cannot validate an interrupted speaker reference', async () => {
  for (const action of ['stop', 'frame', 'watchdog']) {
    let offset = 0;
    const r = rig({ reference: true, clock: (now) => now + offset });
    await r.device.setup();
    r.advance(900);
    r.samples(11000);
    offset = -300;
    if (action === 'frame') r.samples(8);
    if (action === 'watchdog') r.advance(90);
    const stopping = r.device.stop();
    r.push('stopped');
    assert.match(await stopping, /中断/);
    assert.throws(() => r.device.encode());
    r.clean();
  }
});

test('the final block at the speaker reference cap cannot hide an input fault', async () => {
  const r = rig({ reference: true });
  await r.device.setup();
  r.samples(14999);
  r.tracks[0].muted = true;
  r.samples(1, 0);
  assert.equal(r.stops.length, 1);
  assert.match(r.stops[0], /静音/);
  assert.throws(() => r.device.encode());
  r.clean();
});

test('the reference cap during a manual stop completes once, without a second callback', async () => {
  const r = rig({ reference: true });
  await r.device.setup();
  r.samples(14999);
  const stopping = r.device.stop();
  r.samples(8, 0.5);
  r.push('stopped');
  assert.equal(await stopping, '');
  assert.deepEqual(r.stops, []);
  assert.equal(Buffer.from(r.device.encode(), 'base64').length, 15000 * 32);
  r.clean();
});

test('mid-recording context interruption stops a take exactly once by event or watchdog', async () => {
  for (const byEvent of [false, true]) {
    for (const reference of [false, true]) {
      const r = rig({ reference, staleDraft: true });
      await r.device.setup();
      r.samples(11000);
      r.contexts[0].state = 'interrupted';
      if (byEvent) r.contexts[0].onstatechange();
      else r.advance(100);
      assert.equal(r.stops.length, 1);
      assert.match(r.stops[0], /中断/);
      assert.equal(await r.device.stop(), r.stops[0]);
      if (reference) assert.throws(() => r.device.encode());
      else assert.equal(Buffer.from(r.device.encode(), 'base64').length, 11000 * 32);
      r.clean();
    }
  }
});

for (const options of [{}, { legacy: true }, { denyModule: true }, { denyProcessor: true }]) {
  test(
    'mono PCM, amplitude clipping, chunk order and explicit release ' + JSON.stringify(options),
    async () => {
      const r = rig(options);
      assert.equal(r.constraints.length, 0);
      await r.device.setup();
      assert.equal(r.constraints.length, 1);
      const fallback = options.legacy || options.denyModule || options.denyProcessor;
      assert.equal(!!r.processors[0].port, !fallback);
      const config = r.constraints[0];
      assert.equal(config.video, false);
      for (const k of ['noiseSuppression', 'echoCancellation', 'autoGainControl'])
        assert.equal(config.audio[k], true);
      assert.equal(config.audio.channelCount.ideal, 1);
      r.push(Float32Array.from([-1.3, -1, -0.5, 0, 0.5, 1, 1.2]));
      r.samples(2000, 0.125);
      r.advance(100);
      const [s, peak] = r.ticks.at(-1);
      assert.equal(s, (32000 + 7) / 16000);
      assert.equal(peak, 1);
      r.device.close();
      r.device.close();
      r.push(Float32Array.from([1]));
      const bytes = Buffer.from(r.device.encode(), 'base64');
      assert.equal(bytes.length, (32000 + 7) * 2);
      assert.deepEqual(
        Array.from({ length: 7 }, (_, i) => bytes.readInt16LE(2 * i)),
        [-32768, -32768, -16384, 0, 16384, 32767, 32767]
      );
      assert.equal(bytes.readInt16LE(-2 + bytes.length), 4096);
      r.device.discard();
      assert.throws(() => r.device.encode());
      r.clean();
    }
  );
}

test('late permission after cancellation never starts a graph', async () => {
  const permission = deferred(),
    r = rig({ permission });
  const launch = r.device.setup();
  r.device.discard();
  permission.resolve(r.stream());
  await launch;
  assert.equal(r.processors.length, 0);
  assert.equal(r.stops.length, 0);
  r.clean();
});

test('stale activation cannot close a new recording', async () => {
  const permission = deferred(),
    old = rig({ permission }),
    fresh = rig();
  const launch = old.device.setup();
  old.device.discard();
  await fresh.device.setup();
  permission.resolve(old.stream());
  await launch;
  // The cancelled launch can settle before the deferred device callback.
  await flush();
  old.clean();
  assert.equal(fresh.tracks[0].readyState, 'live');
  fresh.samples(500);
  fresh.device.discard();
  fresh.clean();
});

for (const stage of ['module', 'resume']) {
  test('cancel during ' + stage + ' wait releases the acquired device immediately', async () => {
    const gate = deferred(),
      r = rig({ [stage]: gate.promise });
    const launch = r.device.setup();
    await flush();
    assert.equal(r.tracks.length, 1);
    r.device.discard();
    r.clean();
    gate.resolve();
    await launch;
    r.clean();
    assert.equal(r.processors.length, 0);
  });
}

test('a late device or graph cannot outrun the queued startup timeout', async () => {
  for (const stage of ['device', 'module', 'resume']) {
    for (const late of [false, true]) {
      let offset = 0;
      const gate = deferred();
      const options = stage === 'device'
        ? { permission: gate, permissions: { query: async () => ({ state: 'granted' }) } }
        : { [stage]: gate.promise };
      const r = rig({ ...options, clock: (now) => now + offset });
      const launch = r.device.setup();
      if (stage === 'device') r.advance(6000);
      await flush();
      offset += late ? 10001 : 9999;
      gate.resolve(stage === 'device' ? r.stream() : undefined);
      if (late) await assert.rejects(launch, /超时/);
      else await launch;
      assert.equal(r.processors.length, late ? 0 : 1);
      if (!late) r.device.discard();
      r.clean();
    }
  }
});

test('a rejected resume immediately cancels startup even when another API never settles', async () => {
  for (const granted of [false, true]) {
    const resume = deferred(), permission = deferred();
    const r = rig({ module: new Promise(() => {}), resume: resume.promise, permission });
    const launch = r.device.setup();
    if (granted) permission.resolve(r.stream());
    await flush();
    resume.reject(new Error('resume failed'));
    await flush();
    assert.equal(r.stops.length, 1);
    assert.match(r.stops[0], /启动.*重试/);
    assert.equal(r.processors.length, 0);
    r.clean();
    if (!granted) permission.resolve(r.stream());
    await launch;
    await flush();
    assert.equal(r.stops.length, 1);
    r.clean();
  }
});

test('a missing fallback processor fails with an actionable recording error', async () => {
  for (const legacy of [true, false]) {
    const r = rig({ legacy, denyProcessor: true, noScript: true });
    await assert.rejects(r.device.setup(), /音频处理|录音/);
    if (legacy) assert.equal(r.constraints.length, 0);
    r.clean();
  }
});

test('permission denial and wrong sampling rate cannot make a retained take', async () => {
  for (const options of [
    { error: Object.assign(new Error('denied'), { name: 'NotAllowedError' }) },
    { sampleRate: 44100 }
  ]) {
    const r = rig(options);
    await assert.rejects(() => r.device.setup());
    assert.throws(() => r.device.encode());
    r.device.discard();
    r.clean();
  }
});

test('an input that ended during startup cannot report a successful launch', async () => {
  const gate = deferred(),
    r = rig({ module: gate.promise });
  const launch = r.device.setup();
  await flush();
  r.tracks[0].readyState = 'ended';
  gate.resolve();
  await assert.rejects(launch, /断开/);
  assert.equal(r.processors.length, 0);
  r.clean();
});

test('disconnect during a stalled worklet load releases the device immediately', async () => {
  const gate = deferred(),
    r = rig({ module: gate.promise });
  const launch = r.device.setup();
  await flush();
  r.tracks[0].readyState = 'ended';
  r.tracks[0].onended?.();
  assert.equal(r.stops.length, 1);
  assert.match(r.stops[0], /断开/);
  r.clean();
  gate.resolve();
  await launch;
  assert.equal(r.processors.length, 0);
  r.clean();
});

test('a stalled mic releases itself even if the old editor ignores stop', async () => {
  const r = rig({ staleDraft: true });
  await r.device.setup();
  const lateDisconnect = r.tracks[0].onended;
  r.samples(210);
  r.advance(6000);
  lateDisconnect();
  r.samples(500);
  assert.equal(r.stops.length, 1);
  assert.equal(Buffer.from(r.device.encode(), 'base64').length, 210 * 32);
  r.clean();
  r.device.discard();
});

test('silence and mute still deliver frames; a stalled track terminates once', async () => {
  const r = rig();
  await r.device.setup();
  r.samples(500);
  for (let i = 0; i < 30; i++) {
    r.samples(250, 0);
    r.advance(250);
  }
  assert.equal(r.stops.length, 0);
  assert.match(r.ticks.at(-1)[2], /声音/);
  r.tracks[0].muted = true;
  for (let i = 0; i < 5; i++) {
    r.samples(250, 0);
    r.advance(250);
  }
  assert.match(r.ticks.at(-1)[2], /静音/);
  r.tracks[0].muted = false;
  r.samples(250);
  r.advance(150);
  assert.equal(r.ticks.at(-1)[2], '');
  r.advance(6000);
  assert.equal(r.stops.length, 1);
  assert.ok(r.device.encode().length > 100);
  r.device.discard();
  r.clean();
});

test('manual stop remembers a prolonged mute after recovery but ignores a short one', async () => {
  for (const ms of [300, 600, 601, 1000]) {
    const r = rig();
    await r.device.setup();
    r.samples(250);
    r.tracks[0].muted = true;
    r.samples(ms, 0);
    r.advance(ms);
    r.tracks[0].muted = false;
    r.samples(500);
    r.advance(100);
    assert.equal(r.ticks.at(-1)[2], '');
    assert.equal(r.stops.length, 0);
    assert.equal(r.device.close(), ms > 600 ? '录音期间麦克风曾静音' : '');
    assert.equal(Buffer.from(r.device.encode(), 'base64').length, (750 + ms) * 32);
    r.device.discard();
    r.clean();
  }
});

test('a mute event between frames still counts when recovery precedes a manual stop', async () => {
  for (const legacy of [false, true]) {
    const r = rig({ legacy, full: true });
    await r.device.setup();
    r.samples(300);
    const track = r.tracks[0];
    track.muted = true;
    track.onmute?.();
    r.advance(601);
    track.muted = false;
    track.onunmute?.();
    const closing = r.device.stop();
    if (!legacy) r.push('stopped');
    assert.match(await closing, /静音/);
    assert.equal(Buffer.from(r.device.encode(), 'base64').length, 300 * 32);
    r.clean();
  }
});

test('an interrupted speaker reference cannot become a usable profile', async () => {
  const r = rig({ reference: true });
  await r.device.setup();
  r.samples(11000);
  r.tracks[0].enabled = false;
  r.samples(1000, 0);
  r.advance(1000);
  assert.equal(r.stops.length, 1);
  assert.match(r.stops[0], /静音/);
  assert.throws(() => r.device.encode());
  r.device.discard();
  r.clean();
});

test('a complete speaker reference stops normally at 15s and keeps its last sample', async () => {
  const r = rig({ reference: true });
  await r.device.setup();
  r.samples(14999);
  r.samples(2, 0.5);
  assert.deepEqual(r.stops, ['']);
  const bytes = Buffer.from(r.device.encode(), 'base64');
  assert.equal(bytes.length, 15000 * 32);
  assert.equal(bytes.readInt16LE(bytes.length - 2), 16384);
  r.device.discard();
  r.clean();
});

for (const event of ['onended', 'onprocessorerror']) {
  test(event + ' preserves audio samples before disconnect', async () => {
    const r = rig();
    await r.device.setup();
    r.samples(200);
    if (event === 'onended') r.tracks[0].onended();
    else r.processors[0].onprocessorerror();
    r.advance(5000);
    assert.equal(r.stops.length, 1);
    assert.equal(Buffer.from(r.device.encode(), 'base64').length, 6400);
    r.device.discard();
    r.clean();
  });
}

test('clips shorter than 150ms never reach save', async () => {
  const r = rig();
  await r.device.setup();
  r.samples(149);
  assert.throws(() => r.device.encode());
  r.device.discard();
  r.clean();
});

for (const full of [false, true]) {
  const mode = full ? 'a slow-start full take' : 'an ordinary take';
  test('15 minute cap clamps the final block and stops once for ' + mode, async () => {
    const r = rig({ full });
    await r.device.setup();
    if (full) r.advance(2400);
    const buffer = new Float32Array(16000).fill(0.3);
    r.push(new Float32Array(100));
    for (let i = 0; i < 900; i++) {
      if (full) r.advance(1000);
      r.push(buffer);
    }
    assert.equal(r.stops.length, 1);
    assert.match(r.stops[0], /15 分钟/);
    const b64 = r.device.encode();
    assert.equal(b64.length, 38400000);
    r.device.discard();
    r.clean();
  });
}

test('sparse frames cannot keep an underfilled take open indefinitely', async () => {
  for (const reference of [false, true]) {
    const r = rig({ reference });
    await r.device.setup();
    r.samples(11000);
    for (let i = 0; i < (reference ? 18 : 902); i++) {
      r.advance(1000);
      r.samples(8);
    }
    assert.equal(r.stops.length, 1);
    assert.match(r.stops[0], reference ? /超时/ : /15 分钟/);
    if (reference) assert.throws(() => r.device.encode());
    else assert.equal(Buffer.from(r.device.encode(), 'base64').length, (11000 + 901 * 8) * 32);
    r.clean();
  }
});
for (const stage of ['module', 'resume']) {
  test('an acquired mic is released when ' + stage + ' never resolves', async () => {
    const r = rig({ [stage]: new Promise(() => {}) });
    const launch = assert.rejects(r.device.setup());
    await flush();
    assert.equal(r.tracks[0].readyState, 'live');
    r.advance(30000);
    await flush();
    assert.equal(r.tracks[0].readyState, 'ended', 'A pending setup left live capture open');
    await launch;
    r.device.discard();
    r.clean();
    assert.equal(r.processors.length, 0);
  });
}

for (const fixedBuffers of [false, true]) {
  test(
    'arbitrary block sizes preserve sample order with ' +
      (fixedBuffers ? 'fixed' : 'expandable') +
      ' buffers',
    async () => {
      const r = rig({ fixedBuffers });
      await r.device.setup();
      const source = Float32Array.from(
        { length: 16000 * 18 + 197 },
        (_, i) => (((i * 73) % 1009) - 503) / 488
      );
      const expected = Buffer.alloc(source.length * 2);
      source.forEach((x, i) => {
        const n = Math.min(1, Math.max(-1, x));
        expected.writeInt16LE(Math.round(n * (n < 0 ? 32768 : 32767)), 2 * i);
      });
      const sizes = [127, 13000, 512, 63, 34012, 1259, 65535, 234];
      let span = 0;
      for (let offset = 0; offset < source.length; ) {
        const n = sizes[span++ % sizes.length];
        r.push(source.subarray(offset, offset + n));
        offset += n;
      }
      r.device.close();
      assert.ok(Buffer.from(r.device.encode(), 'base64').equals(expected), 'PCM contents changed');
      r.device.discard();
      r.device.discard();
      r.clean();
    }
  );
}
test('long user permission wait is independent of acquired-device timeout', async () => {
  const permission = deferred(),
    r = rig({ permission });
  const launch = r.device.setup();
  r.advance(60000);
  assert.equal(r.tracks.length, 0);
  permission.resolve(r.stream());
  await launch;
  assert.equal(r.tracks[0].readyState, 'live');
  r.device.discard();
  r.clean();
});

test('granted permission with no device response times out and releases late media', async () => {
  for (const state of ['granted', 'prompt', 'unsupported']) {
    const permission = deferred();
    const permissions = {
      async query({ name }) {
        assert.equal(name, 'microphone');
        if (state === 'unsupported') throw new Error('unsupported');
        return { state };
      }
    };
    const r = rig({ permission, permissions });
    const launch = r.device.setup();
    r.advance(6000);
    await flush();
    r.advance(11000);
    await flush();
    const granted = state === 'granted';
    assert.equal(r.stops.length, granted ? 1 : 0);
    if (granted) assert.match(r.stops[0], /超时/);
    permission.resolve(r.stream());
    await launch;
    // A timeout can settle launch before the deferred getUserMedia callback.
    await flush();
    assert.equal(r.processors.length, granted ? 0 : 1);
    if (granted) assert.equal(r.tracks[0].readyState, 'ended');
    r.device.discard();
    r.clean();
  }
});

test('an audio device error while permission is pending releases any late track', async () => {
  const permission = deferred();
  const r = rig({ permission });
  const launch = r.device.setup();
  r.contexts[0].onerror?.();
  assert.equal(r.stops.length, 1);
  permission.resolve(r.stream());
  await launch;
  assert.equal(r.processors.length, 0);
  assert.equal(r.tracks[0].readyState, 'ended');
  r.clean();
});

function delayedPermission(state = 'prompt', query) {
  const access = Object.assign(new EventTarget(), { state }),
    permission = deferred(),
    r = rig({ permission, permissions: { query: async () => query?.promise || access } });
  const launch = r.device.setup();
  r.advance(6000);
  function change(next) {
    access.state = next;
    access.dispatchEvent(new Event('change'));
  }
  function detached() {
    assert.equal(require('node:events').getEventListeners(access, 'change').length, 0);
  }
  return { ...r, launch, permission, access, change, detached };
}

test('a late grant starts one device deadline after an unlimited prompt', async () => {
  const r = delayedPermission();
  await flush();
  r.advance(120000);
  assert.deepEqual(r.stops, []);
  r.change('granted');
  r.advance(9999);
  r.change('granted');
  assert.deepEqual(r.stops, []);
  r.advance(1);
  assert.equal(r.stops.length, 1);
  assert.match(r.stops[0], /超时/);
  r.detached();
  r.permission.resolve(r.stream());
  await r.launch;
  assert.equal(r.processors.length, 0);
  r.clean();
});

test('cancelling an unresolved device request releases setup and stops an eventual grant', async () => {
  const r = delayedPermission();
  await flush();
  r.device.discard();
  await flush();
  const pending = Symbol();
  assert.notEqual(await Promise.race([r.launch, Promise.resolve(pending)]), pending);
  r.detached();
  r.clean();
  r.permission.resolve(r.stream());
  await flush();
  assert.equal(r.processors.length, 0);
  r.clean();
});

test('renewed permission prompts pause device deadlines and denial stops acquisition', async () => {
  const r = delayedPermission('granted');
  await flush();
  r.advance(9900);
  r.change('prompt');
  r.advance(30000);
  assert.deepEqual(r.stops, []);
  r.change('granted');
  r.advance(9999);
  assert.deepEqual(r.stops, []);
  r.change('denied');
  assert.equal(r.stops.length, 1);
  assert.match(r.stops[0], /允许|授权/);
  r.detached();
  r.permission.resolve(r.stream());
  await r.launch;
  assert.equal(r.processors.length, 0);
  r.clean();
});

test('permission watchers detach on every exit, including a late status query', async () => {
  for (const slow of [false, true]) {
    for (const exit of ['success', 'cancel', 'reject']) {
      const query = slow ? deferred() : null,
        r = delayedPermission('prompt', query);
      await flush();
      if (exit === 'cancel') r.device.discard();
      if (exit === 'reject') {
        r.permission.reject(new DOMException('unavailable', 'NotReadableError'));
        await assert.rejects(r.launch, { name: 'NotReadableError' });
      } else {
        r.permission.resolve(r.stream());
        await r.launch;
      }
      query?.resolve(r.access);
      await flush();
      r.detached();
      r.change('granted');
      assert.deepEqual(r.stops, []);
      if (exit === 'success') {
        assert.equal(r.tracks[0].readyState, 'live');
        r.device.discard();
      }
      r.clean();
    }
  }
});
