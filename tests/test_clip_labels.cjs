'use strict';
// No audio, no app session. Check identifiers visible with attachment metadata removed.
const fs = require('node:fs'),
  path = require('node:path'),
  assert = require('node:assert/strict');
const { pathToFileURL } = require('node:url');
const root = path.resolve(process.argv[2] || path.join(__dirname, '..'));
const panel = fs.readFileSync(path.join(root, 'plugins/voice-notes/ui/panel.js'), 'utf8');
const starts = panel.indexOf('function blocks('),
  ends = panel.indexOf('let links =', starts);
assert(starts >= 0 && ends > starts);
const blocks = new Function(
  'fmt',
  'lengthLabel',
  'bytes',
  panel.slice(starts, ends) + ';return blocks;'
)((s) => String(s).padStart(2, '0'), String, String);
const sample = ['b', 'a'].map((x) => {
  const clip = x.repeat(32),
    name = '/tmp/用户 测试/声笺/' + clip + '.webm';
  return { clip, path: name, uri: pathToFileURL(name).href, ms: 1000, size: 2200 };
});
const ids = sample.map((x) => x.clip);
function toIds(lines) {
  return lines.map((v) => v?.match(/[0-9a-f]{32}(?=\.webm\b)/)?.[0] || null);
}
for (const links of [false, true]) {
  const cleaned = blocks(sample, links).map(({ _meta, ...v }) => v);
  assert.equal(cleaned.length, 2);
  const reps = links ? ['uri', 'name'] : ['text'];
  for (const field of reps) {
    const resolved = toIds(cleaned.map((q) => q[field]));
    if (JSON.stringify(resolved) !== JSON.stringify(ids)) {
      process.exitCode = 1;
      console.error('FAIL:', field, 'alone has no exact clip IDs.');
    } else console.log('PASS:', field, 'alone preserves clip IDs and order.');
  }
}

// The same templates serve the start and thread panels. A collapsed library
// and the details of a destructive action must be identifiable before any RPC.
const html = fs.readFileSync(path.join(root, 'plugins/voice-notes/ui/panel.html'), 'utf8');
const element = (id) => html.match(new RegExp('<[^>]*\\bid="' + id + '"[^>]*>'))?.[0] || '';
assert.match(element('confirm'), /aria-labelledby="question"/);
assert.match(element('confirm'), /aria-describedby="detail"/);
assert.ok(element('detail') && element('question'));
assert.match(element('showFiles'), /aria-controls="files"/);
assert.match(element('showFiles'), /aria-expanded="false"/);
assert.match(element('files'), /\bhidden\b/);
assert.match(element('files'), /aria-labelledby="filesTitle"/);
assert.ok(element('filesTitle'));
console.log('PASS: library controls and confirmation details are linked to their labels.');

// Allow the test runner to report a bounded diagnosis, never the full device message.
const { failureCode } = require('./panel_clock.cjs');
for (const [notice, code] of [
  ['等待麦克风信号超时，未保存。请检查输入设备后重试。', 'first_frame'],
  ['等待麦克风信号超时，音频时钟未推进。', 'clock_stalled'],
  ['麦克风启动超时，已关闭。请重试。', 'startup_timeout'],
  ['已获授权，但麦克风响应超时，请检查设备后重试。', 'device_wait'],
  ['录音处理已中断', 'interrupted'],
  ['麦克风未获授权。', 'permission'],
  ['其他提示', 'other_notice']
]) assert.equal(failureCode({ notice, tracks: [], hint: '', phase: '' }), code);

// Both sides of the savings indicator use the same per-clip estimate.
const a = panel.indexOf('function audioEstimate(');
const z = panel.indexOf('function render()', a);
assert(a >= 0 && z > a);
const estimate = new Function(panel.slice(a, z) + ';return audioEstimate;')();
for (const [rows, used, saved] of [
  [[], 0, 0],
  [Array.from({length: 18}, () => ({rawMs: 1480, ms: 1424})), 270, 0],
  [[{rawMs: 2464, ms: 2464}, {rawMs: 3536, ms: 3536}], 61, 0],
  [[{rawMs: 1101, ms: 100}, {rawMs: 910, ms: 910}], 11, 11],
  [[{rawMs: 98, ms: 103}, {rawMs: 2201, ms: 101}], 4, 20],
  [[{rawMs: 2340, ms: 1301}, {rawMs: 2261, ms: 1221}], 27, 20],
]) assert.deepEqual(estimate(rows), {used, saved});
console.log('PASS: consistent per-clip audio estimates and first-frame diagnostics.');
