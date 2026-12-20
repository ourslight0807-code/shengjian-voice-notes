'use strict';
const assert = require('node:assert/strict');

// The displayed timer advances with received PCM. A loaded renderer can skip
// an entire second, whereas a live stream can still be waiting for frames.
async function waitForAudio(frame, seconds, { starting = false, ...options } = {}) {
  if (starting) {
    // The confirmation handler may still be handing off to the recorder.
    // Wait for an explicit transition. Never click again to force a start.
    await frame
      .locator('#record[aria-label="取消授权等待"], #deck.hot, #notice:not([hidden])')
      .first()
      .waitFor({ state: 'attached', ...options });
  }
  const result = await frame.waitForFunction(
    (minimum) => {
      const button = document.querySelector('#record');
      if (!document.querySelector('#notice').hidden) return 'notice';
      if (button.getAttribute('aria-label') === '取消授权等待') return false;
      const clock = document.querySelector('#deck.hot #clock');
      if (!clock) return 'inactive';
      const match = /^(\d{2}):([0-5]\d)$/.exec(clock.textContent);
      if (!match) return 'invalid_clock';
      return Number(match[1]) * 60 + Number(match[2]) >= minimum;
    },
    seconds,
    options
  );
  const state = await result.jsonValue();
  await result.dispose();
  if (state === 'inactive') console.error('PANEL_CHECK interrupted');
  if (state === 'invalid_clock') console.error('PANEL_CHECK invalid_clock');
  assert.equal(state, true, 'Virtual recorder did not reach required duration');
  // If capture ended, a second click on an unqualified button can start a
  // different recording and mask the original fault. Never retry the click.
  const stop = frame.locator('#deck.hot #record[aria-label="停止录音"]');
  assert.equal(await stop.count(), 1, 'Virtual recorder stopped unexpectedly');
  return stop;
}

function failureCode({ notice, tracks, phase, hint }) {
  if (/未获授权/.test(notice)) return 'permission';
  if (/音频时钟未推进/.test(notice)) return 'clock_stalled';
  if (/等待麦克风信号超时/.test(notice)) return 'first_frame';
  if (/麦克风响应超时/.test(notice)) return 'device_wait';
  if (/麦克风启动超时/.test(notice)) return 'startup_timeout';
  if (/已中断|已断开/.test(notice) || /已中断|已断开/.test(hint)) return 'interrupted';
  if (/没有听到|没听到/.test(notice)) return 'no_speech';
  if (/太短/.test(notice)) return 'too_short';
  if (/人声检测/.test(notice)) return 'detector';
  if (/草稿|输入框/.test(notice)) return 'draft';
  if (notice) return 'other_notice';
  if (phase === '等待授权') return tracks.includes('live') ? 'starting' : 'permission';
  return tracks.includes('live') ? 'capturing' : 'unknown';
}

module.exports = { waitForAudio, failureCode };
