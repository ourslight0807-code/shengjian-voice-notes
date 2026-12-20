'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
// Only run trusted local adapters: node tests/test_local_voice.cjs [desktop/transport.js]
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(
  process.argv[2] || path.join(__dirname, '../desktop/transport.js'),
  'utf8'
);
const localVoice = vm.compileFunction(source + '\nreturn localVoice;')();
const names = ['voice_profile', 'voice_save', 'voice_prepare'];
const service = {
  name: 'voicenotes',
  pluginId: 'voice-notes@voice-local',
  environmentId: 'local',
  httpOrigin: null,
  httpUrl: null,
  tools: Object.fromEntries(
    names.map((name) => [
      name,
      {
        name,
        _meta: { ui: { visibility: ['app'] } },
        inputSchema: { properties: {} }
      }
    ])
  )
};
service.tools.voice_prepare.inputSchema.properties.native = { type: 'boolean', const: true };
function session(mutate, options = {}) {
  const {
    changeAt = -1, catalogue, expectedModels, route, recover = false, referenceLength = 640000,
    replies = {}, adapter = localVoice, clientAt = -1, inventoryReply
  } = options;
  const trace = [], sent = [];
  let checks = 0;
  let clients = 0;
  let count = 0;
  const scope = {};
  const clip = 'a'.repeat(32);
  const path = '/virtual/User One/Documents/Codex/语音提示/新对话/' + clip + '.webm';
  const saved = {
    clip,
    path,
    uri: new URL('file://' + path).href,
    read: false,
    fromStart: true,
    ms: 2500,
    size: 5100
  };
  const prepared = { prepared: true, nativePrepared: true, keep: recover };
  const status = { installed: false, enrolled: false };
  const api = adapter({
    scope,
    hostId: 'local',
    localId: 'local',
    assertCurrent() {
      if (++checks === changeAt) throw new Error('stale draft');
    },
    rpc: {
      V(s, id) {
        assert.equal(s, scope);
        assert.equal(id, 'local');
        if (++clients === clientAt) throw new Error('missing client');
        return {
          async sendRequest(method, args) {
            assert.equal(method, 'model/list');
            if (!catalogue) throw new Error('unavailable');
            return catalogue(args);
          },
          async listMcpServers(p) {
            assert.deepEqual(p, { serverName: 'voicenotes', detail: 'toolsAndAuthOnly' });
            const inventory = structuredClone(service);
            const page = { data: [inventory] };
            mutate?.(inventory, ++count, page);
            return inventoryReply ? inventoryReply(page) : page;
          }
        };
      }
    },
    routes: {
      aV({ tools, toolName, server, toolScope }) {
        assert.equal(toolScope, null);
        assert.equal(server, 'voicenotes');
        const tool = tools.find((t) => t.name === toolName);
        return { tool: route ? route(tool) : tool, name: toolName };
      }
    },
    mcp: {
      async W1(s, id, server, name, args, opts) {
        assert.equal(s, scope);
        assert.equal(id, 'local');
        assert.equal(server, 'voicenotes');
        assert.equal(opts.transportRecovery, 'none');
        assert.equal(opts.tool.name, name);
        assert.equal(opts.threadId, undefined);
        opts.assertRequestCurrent();
        trace.push(name);
        sent.push(args);
        if (name === 'voice_download') {
          assert.deepEqual(args, {});
          assert.ok(opts.requestOptions.timeoutMs >= 180000);
          return { structuredContent: { installed: true, enrolled: false } };
        }
        if (name === 'voice_register') {
          assert.deepEqual(Object.keys(args), ['pcm']);
          assert.equal(args.pcm.length, referenceLength);
          return { structuredContent: { installed: true, enrolled: true, revision: 'one-1' } };
        }
        if (name === 'voice_forget') {
          assert.deepEqual(args, { action: 'forget', revision: 'one-1' });
          return { structuredContent: { installed: true, enrolled: false } };
        }
        if (name === 'voice_profile') {
          assert.deepEqual(args, { action: 'status', pcm: '' });
          return { structuredContent: status, ...replies.voice_profile };
        }
        if (name === 'voice_library') {
          assert.deepEqual(args, { place: 'start' });
          return { structuredContent: { clips: [{ ...saved, ...prepared }] }, ...replies.voice_library };
        }
        if (name === 'voice_preview') {
          assert.deepEqual(args, { place: 'start', clip });
          const bytes = Buffer.alloc(saved.size);
          bytes.set([26, 69, 223, 163]);
          return { structuredContent: { mimeType: 'audio/webm', data: bytes.toString('base64') } };
        }
        if (name === 'voice_save') {
          assert.ok(opts.requestOptions.timeoutMs >= 180000);
          assert.equal(args.place, 'start');
          return { structuredContent: saved, ...replies.voice_save };
        }
        if (name === 'voice_prepare') {
          assert.deepEqual(args, {
            clips: [clip],
            native: true,
            ...(recover ? { recover: true } : {}),
            ...(saved.full ? { fullClips: [clip] } : {}),
            ...(expectedModels ? { audioModels: expectedModels } : {})
          });
          return {
            structuredContent: { clips: [{ ...saved, ...prepared }] },
            ...replies.voice_prepare
          };
        }
        assert.fail('unexpected tool');
      }
    }
  });
  return { api, clip, saved, prepared, status, trace, sent };
}

// A host-fixture AssertionError must never count as the adapter's expected refusal.
const expectRejection = (promise, label) => assert.rejects(promise, { name: 'Error' }, label);
const encode = (bytes) => Buffer.alloc(bytes, 17).toString('base64');
const reference = 'A'.repeat(640000);
const sample = encode(2500 * 32);

function preferences(inventory) {
  for (const name of [
    'voice_register', 'voice_forget', 'voice_download', 'voice_library', 'voice_preview'
  ]) {
    inventory.tools[name] = { ...structuredClone(inventory.tools.voice_profile), name };
  }
  inventory.tools.voice_forget.inputSchema.properties.revision = { type: 'string' };
}

async function checkEnrollment() {
  const settings = session(preferences);
  const minimum = encode(320000);
  const lower = session(preferences, { referenceLength: minimum.length });
  assert.equal((await lower.api.enroll(minimum)).revision, 'one-1');
  for (const bad of [encode(319999), encode(320001)]) {
    assert.equal(bad.length, minimum.length);
    await expectRejection(lower.api.enroll(bad));
  }
  assert.deepEqual(lower.trace, ['voice_register']);
  assert.deepEqual(await settings.api.speakerState(), {
    installed: false,
    enrolled: false,
    revision: ''
  });
  assert.equal((await settings.api.download()).installed, true);
  assert.equal((await settings.api.enroll(reference)).revision, 'one-1');
  assert.equal((await settings.api.forget('one-1')).enrolled, false);
  for (const bad of ['', false, null, 'A'.repeat(640004), 'x'.repeat(640000) + '\n'])
    await expectRejection(settings.api.enroll(bad));
  for (const bad of ['', false, null, 'z'.repeat(60), 'none', ' abc', '.abc', 'abc\n', 'a/b'])
    await expectRejection(settings.api.forget(bad));
  assert.deepEqual(settings.trace, [
    'voice_profile',
    'voice_download',
    'voice_register',
    'voice_forget'
  ]);
  const older = session((v) => {
    preferences(v);
    delete v.tools.voice_forget.inputSchema.properties.revision;
    v.tools.voice_register._meta.ui.visibility.push('model');
    v.tools.voice_download._meta.ui.visibility.push('model');
  });
  await expectRejection(older.api.forget('one-1'));
  await expectRejection(older.api.enroll(reference));
  await expectRejection(older.api.download());
  assert.deepEqual(older.trace, []);
  const unguarded = session((v) => {
    preferences(v);
    v.tools.voice_forget.inputSchema.required = ['action'];
  });
  await expectRejection(unguarded.api.forget('one-1'));
  assert.deepEqual(unguarded.trace, []);
  const routed = session(preferences, {
    route(tool) {
      const changed = structuredClone(tool);
      changed.inputSchema.required = ['action'];
      return changed;
    }
  });
  await expectRejection(routed.api.forget('one-1'));
  assert.deepEqual(routed.trace, []);
  const orphan = session(preferences);
  Object.assign(orphan.status, { installed: false, enrolled: true, revision: 'saved-1' });
  await assert.rejects(orphan.api.profile(), (error) =>
    /缺少声纹组件/.test(error.message) && error.profileSeen === true
  );
  await assert.rejects(orphan.api.speakerState(), /缺少声纹组件/);
  assert.equal((await orphan.api.speakerState(false, true)).revision, 'saved-1');
  assert.deepEqual(orphan.trace, ['voice_profile', 'voice_profile', 'voice_profile']);
  orphan.status.revision = 'none';
  await expectRejection(orphan.api.speakerState(false, true));
  for (const revision of ['none', 'a/b', 'abc\n']) {
    const invalid = session();
    Object.assign(invalid.status, { enrolled: true, installed: true, revision });
    await expectRejection(invalid.api.profile());
  }
  const inconsistent = session();
  Object.assign(inconsistent.status, { installed: true, enrolled: false, revision: 'one-1' });
  await expectRejection(inconsistent.api.profile());
}

function fullTools(inventory) {
  inventory.tools.voice_save.inputSchema.properties.full = { type: 'boolean', const: true };
  inventory.tools.voice_prepare.inputSchema.properties.fullClips = { type: 'array' };
}

async function checkRecordings() {
  const r = session();
  Object.assign(r.saved, { ms: 400, rawMs: 2500 });
  const profile = await r.api.profile();
  const saved = await r.api.save({ clip: r.clip, pcm: sample, profile });
  assert.equal((await r.api.prepare(saved)).path, r.saved.path);
  assert.deepEqual(r.trace, ['voice_profile', 'voice_save', 'voice_prepare']);
  assert.equal(Object.hasOwn(r.sent[1], 'full'), false);
  await expectRejection(r.api.profile(true));
  const guarded = session(fullTools);
  Object.assign(guarded.status, {
    installed: true, enrolled: true, revision: 'one-1', supportsFull: false
  });
  await expectRejection(guarded.api.profile(true));
  const ordinary = { clip: guarded.clip, pcm: sample, profile: await guarded.api.profile() };
  guarded.saved.filtered = false;
  await expectRejection(guarded.api.save(ordinary));
  guarded.saved.filtered = true;
  const matched = await guarded.api.save(ordinary);
  assert.equal((await guarded.api.prepare(matched)).filtered, true);
  guarded.prepared.filtered = false;
  await expectRejection(guarded.api.prepare(matched));
  // An older save reply may omit the status. An explicit downgrade at
  // preparation still contradicts the profile used for this recording.
  const partial = session();
  const olderReply = await partial.api.save(ordinary);
  partial.prepared.filtered = false;
  await expectRejection(partial.api.prepare(olderReply));
  for (const malformed of [
    (tools) => (tools.voice_save.inputSchema.properties.full.type = 'string'),
    (tools) => (tools.voice_prepare.inputSchema.properties.fullClips.items = { type: 'number' }),
    (tools) => (tools.voice_profile._meta.ui.visibility = 'app'),
    (tools) => (tools.voice_save._meta.ui.visibility = ['app', 'model']),
    (tools) => (tools.voice_prepare._meta.ui.visibility = ['app', 'app'])
  ]) {
    const wrong = session((inventory) => {
      fullTools(inventory);
      malformed(inventory.tools);
    });
    await expectRejection(wrong.api.profile(true));
    assert.deepEqual(wrong.trace, []);
  }
  const legacy = session((inventory) => {
    fullTools(inventory);
    delete inventory.tools.voice_save.inputSchema.properties.full.type;
    delete inventory.tools.voice_prepare.inputSchema.properties.native.type;
  });
  assert.equal(await legacy.api.profile(true), false);
  const f = session(fullTools);
  const data = { clip: f.clip, pcm: sample, profile: await f.api.profile(true), full: true };
  await expectRejection(f.api.save(data));
  Object.assign(f.saved, { full: true, rawMs: 2600 });
  await expectRejection(f.api.save(data));
  f.saved.rawMs = f.saved.ms;
  assert.ok((await f.api.prepare(await f.api.save(data))).full);
  assert.deepEqual(f.sent.at(-2), { ...data, place: 'start' });
  f.saved.filtered = true;
  await expectRejection(f.api.save(data));
  f.saved.filtered = false;
  await expectRejection(f.api.save({ ...data, full: false }));
  await expectRejection(f.api.save({ ...data, full: 'true' }));
  f.saved.filter = { matched: true };
  await expectRejection(f.api.save(data));
  // The server rounds half milliseconds to even. Compare both reported durations
  // with the original PCM, including a reply where both agree on the wrong value.
  for (const [samples, ms] of [[2400, 150], [2402, 150], [16008, 1000], [16024, 1002]]) {
    Object.assign(f.saved, { ms, rawMs: ms, filter: {} });
    assert.equal((await f.api.save({ ...data, pcm: encode(samples * 2) })).ms, ms);
  }
  for (const [samples, ms] of [
    [16000, 250], [16000, 1300], [16009, 1000], [15991, 1000], [16008, 1001], [16024, 1001]
  ]) {
    Object.assign(f.saved, { ms, rawMs: ms });
    await expectRejection(f.api.save({ ...data, pcm: encode(samples * 2) }));
  }
  const calls = f.trace.length;
  for (const bad of [
    null, sample.slice(1), '!' + sample.slice(1), '=' + sample.slice(1),
    encode(2500 * 32 - 1), encode(150 * 32 - 2)
  ])
    await expectRejection(f.api.save({ ...data, pcm: bad }));
  assert.equal(f.trace.length, calls);
}

async function checkRecordingReceipts() {
  const r = session();
  const args = { clip: r.clip, pcm: sample, profile: false };
  const incompatible = session((v) => {
    fullTools(v);
    v.tools.voice_save.inputSchema.required = ['clip', 'pcm', 'profile', 'full'];
  });
  await expectRejection(incompatible.api.save(args));
  assert.deepEqual(incompatible.trace, []);
  for (const pcm of [null, '', '!' + sample.slice(1), encode(4798), encode(4801)])
    await expectRejection(r.api.save({ ...args, pcm }));
  assert.deepEqual(r.trace, []);
  for (const rawMs of [null, '2500', 0, 2500.5, 2501]) {
    r.saved.rawMs = rawMs;
    await expectRejection(r.api.save(args));
  }
  // A join may pad the retained audio. Only rawMs characterizes the input.
  Object.assign(r.saved, { ms: 2600, rawMs: 2500, when: 23, filtered: false, filter: {} });
  const saved = await r.api.save(args);
  assert.equal((await r.api.prepare(saved)).ms, 2600);
  for (const change of [
    { rawMs: 400 }, { rawMs: undefined }, { when: 24 }, { filtered: undefined },
    { reserved: true }, { keep: 'false' }, { filter: { short_ms: 50 } }
  ]) {
    Object.assign(r.prepared, change);
    await expectRejection(r.api.prepare(saved), Object.keys(change)[0]);
    for (const key of Object.keys(change)) delete r.prepared[key];
  }
  const legacy = session();
  const partial = await legacy.api.save(args);
  assert.equal((await legacy.api.prepare(partial)).clip, legacy.clip);
  legacy.prepared.rawMs = 2400;
  await expectRejection(legacy.api.prepare(partial));

  const voice = session();
  for (const change of [
    { prepared: 'true' }, { prepared: false, nativePrepared: true }, { nativePrepared: 1 },
    { when: '23' }, { when: 8640000000000001 }, { wave: Array(56).fill(101) },
    { filter: { short_ms: 50, removed_ms: 10 } }, { filter: { removed_ms: '0' } },
    { filter: { short_ms: { toString: null }, removed_ms: 100 } }
  ]) {
    const broken = session();
    Object.assign(broken.saved, change);
    await expectRejection(broken.api.save({ ...args, profile: 'one-1' }));
  }
  Object.assign(voice.saved, { filtered: true, filter: { short_ms: 100, removed_ms: 120 } });
  const matched = await voice.api.save({ ...args, profile: 'one-1' });
  voice.prepared.filter = { removed_ms: 120, short_ms: 100 };
  assert.equal((await voice.api.prepare(matched)).filtered, true);
  for (const filter of [{}, { removed_ms: 120, short_ms: 0 }, { short_ms: '100' }, undefined]) {
    voice.prepared.filter = filter;
    await expectRejection(voice.api.prepare(matched));
  }
  const silent = session(fullTools);
  const wave = Array(56).fill(0);
  Object.assign(silent.saved, { full: true, rawMs: 2500, wave });
  const full = await silent.api.save({ ...args, full: true, pcm: Buffer.alloc(80000).toString('base64') });
  silent.prepared.wave = [...wave];
  assert.deepEqual((await silent.api.prepare(full)).wave, wave);
  for (const altered of [undefined, [], ['0'], [...wave.slice(1), 1], Array(56).fill(100)]) {
    silent.prepared.wave = altered;
    await expectRejection(silent.api.prepare(full));
  }
}

async function checkReplyErrors() {
  const ok = session(undefined, { replies: { voice_profile: { isError: false } } });
  assert.equal(await ok.api.profile(), false);
  for (const reply of [
    { error: { code: -1 } }, { isError: 0 }, { isError: '' }, { isError: true, content: {} }
  ]) {
    const replies = { voice_profile: reply, voice_save: reply, voice_prepare: reply };
    const x = session(undefined, { replies });
    await expectRejection(x.api.profile());
    await expectRejection(x.api.save({ clip: x.clip, pcm: sample, profile: false }));
    await expectRejection(x.api.prepare(x.saved));
  }
  // Only an unambiguous tool error may tell the editor to discard this take.
  const error = { isError: true, content: [{ type: 'text', text: '没有检测到人声' }] };
  const callSave = (reply) => {
    const x = session(undefined, { replies: { voice_save: reply } });
    return x.api.save({ clip: x.clip, pcm: sample, profile: false });
  };
  await assert.rejects(callSave({ ...error, structuredContent: undefined }), /没有检测到人声/);
  for (const reply of [error, { ...error, isError: 'false' }, { ...error, content: [{ type: 'text', text: 1 }] }])
    await assert.rejects(callSave(reply), /本机声笺暂时不可用/);
}

async function checkIsolation() {
  for (const mutate of [
    (x) => (x.pluginId = 'elsewhere'),
    (x) => (x.environmentId = 'elsewhere'),
    (x) => (x.httpUrl = 'http://other.invalid'),
    (x) => (x.toolsError = 'failed to load'),
    (_x, _count, page) => (page.error = 'partial'),
    (_x, _count, page) => (page.nextCursor = 'more'),
    (x) => delete x.tools.voice_prepare,
    (x) => delete x.tools.voice_prepare.inputSchema.properties.native,
    (x) => (x.tools.voice_prepare.inputSchema.properties.native.type = 'string'),
    (x) => (x.tools.voice_save._meta.ui.visibility = ['model']),
    (x) => (x.tools.alias = structuredClone(x.tools.voice_profile)),
    (x) => (x.tools.voice_save.name = 'voice_forget')
  ]) {
    const x = session(mutate);
    await expectRejection(x.api.profile());
    assert.deepEqual(x.trace, []);
  }
  for (const visibility of [['app', 'model'], ['app', 'app'], 'app']) {
    for (const [tool, invoke] of [
      ['voice_profile', (x) => x.api.profile()],
      ['voice_save', (x) => x.api.profile()],
      ['voice_prepare', (x) => x.api.profile()],
      ['voice_register', (x) => x.api.enroll(reference)],
      ['voice_forget', (x) => x.api.forget('one-1')],
      ['voice_download', (x) => x.api.download()],
      ['voice_library', (x) => x.api.recent()],
      ['voice_preview', (x) => x.api.preview(x.saved)]
    ]) {
      const item = session((v) => {
        preferences(v);
        v.tools[tool]._meta.ui.visibility = visibility;
      });
      await expectRejection(invoke(item), tool);
      assert.deepEqual(item.trace, []);
    }
  }
  const routed = session(undefined, {
    route: (tool) => ({ ...tool, _meta: { ui: { visibility: ['model'] } } })
  });
  await expectRejection(routed.api.profile());
  assert.deepEqual(routed.trace, []);
  const browser = session(preferences, { route: (tool) => structuredClone(tool) });
  browser.saved.filtered = null; // A legacy recording has unknown capture state.
  const [recent] = await browser.api.recent();
  assert.equal(recent.clip, browser.clip);
  assert.equal((await browser.api.preview(recent)).size, browser.saved.size);
  assert.deepEqual(browser.trace, ['voice_library', 'voice_preview']);
  // Even an unprepared row must not contradict an entry offered for recovery.
  for (const change of [{ full: true, rawMs: recent.ms }, { read: true }, { prepared: false }]) {
    const clips = [recent, { ...recent, ...change }];
    const replies = { voice_library: { structuredContent: { clips } } };
    const conflict = session(preferences, { replies });
    await expectRejection(conflict.api.recent());
    assert.deepEqual(conflict.trace, ['voice_library']);
  }
  for (const recover of [undefined, { type: 'string', const: true }]) {
    const old = session((v) => {
      if (recover) v.tools.voice_prepare.inputSchema.properties.recover = recover;
    }, { recover: true });
    await expectRejection(old.api.prepare(old.saved, true));
    assert.deepEqual(old.trace, []);
  }
  const fresh = session((v) => {
    v.tools.voice_prepare.inputSchema.properties.recover = { type: 'boolean', const: true };
  }, { recover: true });
  await expectRejection(fresh.api.prepare(fresh.saved, 'false'));
  assert.deepEqual(fresh.trace, []);
  assert.equal((await fresh.api.prepare(fresh.saved, true)).keep, true);
  for (const field of ['fromStart', 'prepared', 'nativePrepared', 'keep']) {
    fresh.prepared[field] = 'false';
    await expectRejection(fresh.api.prepare(fresh.saved, true), field);
    fresh.prepared[field] = true;
  }
  const x = session((v, count) => {
    if (count === 2) v.pluginId = 'changed';
  });
  await x.api.profile();
  await expectRejection(x.api.save({ clip: x.clip, pcm: sample, profile: false }));
  assert.deepEqual(x.trace, ['voice_profile']);
  for (const n of [1, 2, 3]) {
    const y = session(undefined, { changeAt: n });
    await expectRejection(y.api.profile());
    assert.deepEqual(y.trace, []);
  }
  for (const n of [4, 5, 6, 7]) {
    const y = session(
      (v) => {
        v.tools.voice_prepare.inputSchema.properties.audioModels = { type: 'array' };
      },
      { changeAt: n, catalogue: () => ({ data: [] }) }
    );
    await expectRejection(y.api.prepare(y.saved));
    assert.deepEqual(y.trace, n === 7 ? ['voice_prepare'] : []);
  }
  const z = session();
  await expectRejection(z.api.save({ clip: z.clip, pcm: sample, profile: 'none' }));
  await expectRejection(z.api.prepare({ ...z.saved, clip: [z.clip] }));
  await expectRejection(z.api.prepare({ ...z.saved, uri: [z.saved.uri] }));
  await expectRejection(z.api.prepare({ ...z.saved, uri: 'https://example.com/a.webm' }));
  for (const slash of ['%2F', '%2f']) {
    const uri = z.saved.uri.replace('/' + z.clip, slash + z.clip);
    await expectRejection(z.api.prepare({ ...z.saved, uri }));
  }
  for (const uri of ['not a URI', 'file:///tmp/%zz'])
    await expectRejection(z.api.prepare({ ...z.saved, uri }));
  const percent = session();
  percent.saved.path = percent.saved.path.replace('User One', 'User%2F');
  percent.saved.uri = percent.saved.uri.replace('User%20One', 'User%252F');
  assert.equal((await percent.api.prepare(percent.saved)).path, percent.saved.path);
  await expectRejection(z.api.prepare({ ...z.saved, path: '/etc/passwd' }));
  assert.deepEqual(z.trace, []);
}

async function checkModels() {
  const upgrade = (x) => {
    x.tools.voice_prepare.inputSchema.properties.audioModels = { type: 'array' };
  };
  const good = { model: 'test-audio', id: 'unrelated', inputModalities: ['text', 'audio'] };
  const other = { model: 'test-other', inputModalities: ['text', 'image'] };
  const noInventory = session(upgrade, { clientAt: 1 });
  await expectRejection(noInventory.api.prepare(noInventory.saved));
  assert.deepEqual(noInventory.trace, []);
  const noModels = session(upgrade, { clientAt: 2 });
  assert.equal((await noModels.api.prepare(noModels.saved)).clip, noModels.clip);
  assert.deepEqual(noModels.trace, ['voice_prepare']);
  let inventory;
  const changed = session((v) => {
    upgrade(v);
    inventory = v;
  }, { catalogue: () => {
    inventory.environmentId = 'elsewhere';
    return { data: [] };
  } });
  await expectRejection(changed.api.prepare(changed.saved));
  assert.deepEqual(changed.trace, []);
  for (const [catalogue, expected] of [
    [undefined, undefined],
    [
      () => ({ data: Array.from({ length: 17 }, (_, i) => ({ ...good, model: 'm' + i })) }),
      undefined
    ],
    [() => ({ data: [{ ...good, model: 'x'.repeat(97) }] }), undefined],
    [() => ({ data: [good, good, other] }), ['test-audio']],
    [() => ({ data: [good, null] }), undefined],
    [() => ({ data: [good, { ...other, inputModalities: ['audio', 1] }] }), undefined],
    [() => ({ data: [good, { ...other, inputModalities: ['text', ' '] }] }), undefined],
    [() => ({ data: [good, { ...other, model: 'bad\nname' }] }), undefined],
    [() => ({ data: [other] }), undefined],
    [() => ({ data: [good, { ...good, inputModalities: ['text'] }] }), undefined],
    [() => ({ data: [good], nextCursor: 'loop' }), undefined],
    [() => ({ data: [good], error: 'partial' }), undefined],
    [
      ({ cursor }) => (cursor ? { data: [good] } : { data: [good], nextCursor: 'x'.repeat(4097) }),
      undefined
    ],
    [
      ({ cursor }) => (cursor ? { data: [good] } : { data: [other], nextCursor: 'second-page' }),
      ['test-audio']
    ],
    [() => ({ data: [{ model: 'bad\nname', inputModalities: ['audio'] }] }), undefined]
  ]) {
    const y = session(upgrade, { catalogue, expectedModels: expected });
    assert.equal((await y.api.prepare(y.saved)).clip, y.clip);
  }
  for (const schema of [{ type: 'string' }, { type: 'array', items: { type: 'boolean' } }]) {
    const unsupported = session((v) => {
      v.tools.voice_prepare.inputSchema.properties.audioModels = schema;
    }, { catalogue: () => ({ data: [good] }) });
    assert.equal((await unsupported.api.prepare(unsupported.saved)).clip, unsupported.clip);
  }
}

async function checkCatalogDeadlines() {
  // Simulate a host that ignores timeoutMs, then replies after the local deadline.
  const deadlines = [];
  const adapter = vm.compileFunction(source + '\nreturn localVoice;', ['setTimeout', 'clearTimeout'])(
    (fn, ms) => {
      deadlines.push(ms);
      return setImmediate(fn);
    },
    clearImmediate
  );
  let finishInventory, finishModels;
  const inventoryReply = (page) => new Promise((resolve) => { finishInventory = () => resolve(page); });
  const required = session(undefined, { adapter, inventoryReply });
  await expectRejection(required.api.profile());
  finishInventory();
  const catalogue = () => new Promise((resolve) => {
    finishModels = () => resolve({ data: [{ model: 'late', inputModalities: ['audio'] }] });
  });
  const optional = session((v) => {
    v.tools.voice_prepare.inputSchema.properties.audioModels = { type: 'array' };
  }, { adapter, catalogue });
  assert.equal((await optional.api.prepare(optional.saved)).clip, optional.clip);
  finishModels();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(deadlines, [15000, 15000, 2500]);
  assert.deepEqual(required.trace, []);
  assert.deepEqual(optional.trace, ['voice_prepare']);
  assert.equal(Object.hasOwn(optional.sent[0], 'audioModels'), false);
}

async function run() {
  await checkEnrollment();
  console.log('PASS local enrollment boundaries and versioned voice removal');
  await checkRecordings();
  await checkRecordingReceipts();
  await checkReplyErrors();
  console.log('PASS full-take negotiation, explicit flags and uncut duration checks');
  await checkIsolation();
  await checkModels();
  await checkCatalogDeadlines();
  console.log('PASS model filtering, unknown or incomplete model fallback, pagination');
  console.log('PASS isolation, status, path, draft guard, owner and app-only protections');
}

// A pending Promise alone does not keep Node alive. Only a completed run passes.
process.exitCode = 1;
run().then(
  () => {
    process.exitCode = 0;
  },
  (error) => console.error(error)
);
