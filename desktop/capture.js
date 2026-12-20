// The microphone is opened only inside the toggle handler. PCM is kept in
// memory until the local voice service has either saved the take or rejected it.
function microphone(onProgress, onStop, reference = false, onReady, full = false) {
  // The explicit full-take preference is never applied to voiceprint enrollment.
  const enhance = reference || !full;
  const sampleRate = 16000,
    scriptFrames = 512,
    limit = (reference ? 15 : 900) * sampleRate,
    deviceTimeout = '已获授权，但麦克风响应超时，请检查设备后重试。',
    noProcessor = '此设备不支持录音所需的音频处理。',
    muteWarning = '录音期间麦克风曾静音';
  const input = navigator.mediaDevices;
  if (!input?.getUserMedia || !window.AudioContext) throw new Error('此设备暂时不能录音。');
  // Capture has no playback. Use a silent sink so the graph's clock does
  // not wait for an output device. Older engines may only accept a device ID.
  const options = { sampleRate, latencyHint: 'interactive' };
  let context;
  if ('sinkId' in AudioContext.prototype) {
    try {
      context = new AudioContext({ ...options, sinkId: { type: 'none' } });
    } catch (error) {
      if (!['TypeError', 'NotSupportedError'].includes(error?.name)) throw error;
    }
  }
  context ??= new AudioContext(options);
  let stream,
    tracks = [],
    source,
    node,
    id,
    deviceWait,
    deviceDeadline,
    access,
    releaseWait,
    pendingStop,
    resolveStop,
    stopTimer,
    started = false,
    closed = false,
    count = 0;
  let lastFrame,
    graphTime,
    lastScriptTime,
    scriptLag = false,
    lastCheck,
    lastSignal,
    begin,
    wallStart,
    clockShift = false,
    currentPeak = 0,
    mutedSince,
    interruption = '';
  // Keep the samples in one expandable buffer. Only a single four-second
  // page is allocated for a short take. Grow in place where supported.
  const framePage = sampleRate * 4;
  const expandable = typeof ArrayBuffer.prototype.resize === 'function';
  let samples = expandable
    ? new Int16Array(new ArrayBuffer(framePage * 2, { maxByteLength: limit * 2 }))
    : new Int16Array(framePage);
  function grow(end) {
    if (end <= samples.length) return;
    const capacity = Math.min(limit, Math.ceil(end / framePage) * framePage);
    if (expandable) samples.buffer.resize(capacity * 2);
    else {
      const next = new Int16Array(Math.min(limit, Math.max(capacity, samples.length * 2)));
      next.set(samples);
      samples.fill(0);
      samples = next;
    }
  }
  function ended() {
    return tracks.some((t) => t.readyState === 'ended');
  }
  function muted() {
    return tracks.some((t) => t.muted || t.enabled === false);
  }
  function startupIssue() {
    let reason = '等待麦克风信号超时';
    if (ended()) reason = '麦克风已断开';
    else if (context.state !== 'running') reason = '音频启动已中断';
    else if (muted()) reason = '麦克风已静音';
    else if (Number.isFinite(graphTime) && context.currentTime === graphTime)
      reason += '，音频时钟未推进';
    const retry = reference ? '再点「录入我的声纹」重试。' : '再点录音重试。';
    return reason + '。麦克风已关闭，未保存。请检查设备后' + retry;
  }
  function checkMute(stamp) {
    if (!started) return false;
    const active = muted();
    if (active) mutedSince ??= stamp;
    // Account for a mute ending just before the next progress update.
    const warn = mutedSince != null && (reference || stamp - mutedSince > 600);
    if (warn) interruption ||= muteWarning;
    if (!active) mutedSince = null;
    return active && warn;
  }
  // A headset can change its channel count mid-take. Remember any observed
  // multichannel input even if it changes back or metadata later disappears.
  let multiInput = false, nextChannelCheck = 0;
  function multichannel() {
    if (!multiInput) {
      try {
        multiInput = tracks.some((t) => t.getSettings?.()?.channelCount > 1);
      } catch {
        // Channel details are optional. Keep recording if the host hides them.
      }
    }
    return multiInput;
  }
  // Check before accepting a new frame or stopping the device. The interval
  // alone misses a disconnect just before its next tick. Draining queued
  // samples after the device has stopped does not count as a frame gap.
  function timingIssue(stamp) {
    if (!Number.isFinite(stamp) || !Number.isFinite(lastCheck) || stamp < lastCheck)
      return started ? '声音采集已中断' : '录音计时异常，未保存。请重试。';
    if (stamp - lastFrame > 3200)
      return started ? '声音采集已中断' : startupIssue();
    lastCheck = stamp;
    // Some clocks stop during sleep. A forward clock adjustment looks the
    // same, so flag the take for review without stopping or dropping samples.
    if (started && Date.now() - wallStart - (stamp - begin) > 3200) clockShift = true;
    if (started && stamp - begin > (reference ? 17000 : 901200))
      return reference ? '声纹录入超时' : '已达到每段 15 分钟的上限';
    return '';
  }
  // ScriptProcessor can lose or replay blocks while the renderer is busy.
  // Allow four 32 ms blocks of jitter. Latch the risk even if callbacks catch
  // up later. A worklet has its own FIFO and does not need this heuristic.
  function checkScriptDelay() {
    const now = context.currentTime;
    if (started && lastScriptTime != null &&
        Math.round((now - lastScriptTime) * sampleRate) > 4 * scriptFrames)
      scriptLag = true;
    lastScriptTime = now;
  }
  function stopWatching() {
    clearTimeout(deviceWait);
    deviceWait = null;
    deviceDeadline = null;
    access?.removeEventListener?.('change', permissionChanged);
    access = null;
  }
  function permissionChanged() {
    if (!access || closed || stream) return;
    if (access.state === 'denied') return finish('请允许 Codex 使用麦克风，然后再点录音。');
    if (access.state !== 'granted') {
      clearTimeout(deviceWait);
      deviceWait = null;
      deviceDeadline = null;
      return;
    }
    deviceDeadline ??= performance.now() + 10000;
    deviceWait ??= setTimeout(() => {
      if (access?.state !== 'granted') return permissionChanged();
      if (!closed && !stream) finish(deviceTimeout);
    }, 10000);
  }
  function releaseInput() {
    stopWatching();
    clearInterval(id);
    releaseWait?.();
    if (!stream) return;
    // A track may change state just before stop, ahead of its event or the timer.
    if (lastFrame != null) {
      const stamp = performance.now();
      interruption ||= timingIssue(stamp);
      checkMute(stamp);
    }
    if (started) multichannel();
    if (started && !node.port) checkScriptDelay();
    if (scriptLag) interruption ||= '录音处理卡顿，声音可能缺失或重复';
    if (ended()) interruption ||= '麦克风已断开';
    else if (muted()) interruption ||= muteWarning;
    for (const track of stream.getTracks()) {
      track.onended = null;
      track.onmute = track.onunmute = null;
      track.stop();
    }
    stream = null;
  }
  function wipe() {
    samples?.fill(0);
    samples = null;
    count = 0;
  }
  function close() {
    if (closed) return interruption;
    closed = true;
    context.onstatechange = context.onerror = null;
    if (node && context.state !== 'running') interruption ||= '声音采集已中断';
    releaseInput();
    if (clockShift) interruption ||= '系统时间发生跳变，录音可能不完整';
    clearTimeout(stopTimer);
    if (node) {
      if (node.port) {
        node.onprocessorerror = null;
        node.port.onmessage = null;
        node.port.close();
      } else node.onaudioprocess = null;
      node.disconnect();
    }
    source?.disconnect();
    if (context.state !== 'closed') context.close().catch(() => {});
    // A pending browser promise can outlive this take indefinitely.
    // Do not retain the editor, its draft, or the old graph through it.
    onReady = onProgress = onStop = null;
    node = source = context = null;
    tracks = [];
    if (reference && interruption) wipe();
    resolveStop?.(interruption);
    return interruption;
  }
  function discard() {
    close();
    wipe();
  }
  function finish(reason, drain = false) {
    if (closed) return;
    const notify = onStop;
    // The editor may already belong to another draft and ignore the callback.
    // Release here, preserving partial ordinary takes but never a broken reference.
    interruption ||= reason;
    if (drain && !pendingStop && started && !reference && node?.port && count < limit) {
      // A device event may overtake already posted frames. The editor joins
      // this same bounded stop, and even a stale editor cannot keep it open.
      void stop();
      notify(interruption);
      return;
    }
    close();
    if (!pendingStop) notify(interruption);
  }
  async function stop() {
    if (pendingStop) return pendingStop;
    if (closed || !node?.port || context.state !== 'running') return close();
    // Stop the device immediately. Only leave the port open to drain earlier PCM.
    releaseInput();
    if (reference && interruption) return close();
    pendingStop = new Promise((resolve) => {
      resolveStop = resolve;
    });
    const failed = () => finish('录音末尾可能不完整');
    stopTimer = setTimeout(failed, 250);
    try {
      node.port.postMessage('stop');
    } catch {
      failed();
    }
    return pendingStop;
  }
  function receive(input) {
    if (closed || !input?.length) return;
    const stamp = performance.now();
    const issue = !pendingStop && timingIssue(stamp);
    if (!started && issue) return finish(issue);
    if (!started && !pendingStop) {
      if (ended() || context.state !== 'running') return finish(startupIssue());
      if (muted()) return;
    }
    const span = Math.min(input.length, limit - count);
    grow(count + span);
    let peak = 0;
    for (let i = 0; i < span; i++) {
      let x = input[i];
      if (!Number.isFinite(x)) {
        interruption ||= '录音中有无效采样';
        x = 0;
      }
      x = Math.min(1, Math.max(-1, x));
      samples[count + i] = Math.round(x * (x < 0 ? 32768 : 32767));
      peak = Math.max(peak, Math.abs(x));
    }
    count += span;
    currentPeak = Math.max(currentPeak, peak);
    lastFrame = stamp;
    if (peak > 0.0005) lastSignal = lastFrame;
    if (reference && interruption) return finish(interruption);
    if (!pendingStop) {
      // A frame already delivered can still complete a useful ordinary take.
      if (issue) return finish(issue, true);
      if (context.state !== 'running' || ended()) return finish('声音采集已中断', true);
      if (checkMute(stamp) && reference) return finish(muteWarning);
      if (!started) {
        started = true;
        begin = lastSignal = stamp;
        wallStart = Date.now();
        onReady?.(multichannel());
      }
    }
    if (count >= limit) finish(reference ? '' : '已达到每段 15 分钟的上限');
  }
  async function setup() {
    if (closed || releaseWait || stream || pendingStop) return;
    try {
      await connect();
    } catch (error) {
      discard();
      throw error;
    }
  }
  async function acquire() {
    const acquired = await input.getUserMedia({
      audio: {
        channelCount: { ideal: 1 },
        noiseSuppression: enhance,
        echoCancellation: enhance,
        autoGainControl: enhance
      },
      video: false
    });
    if (closed) {
      acquired.getTracks().forEach((track) => track.stop());
      return;
    }
    stream = acquired;
    if (access?.state === 'granted' && deviceDeadline != null && performance.now() > deviceDeadline)
      throw new Error(deviceTimeout);
    stopWatching();
    tracks = stream.getAudioTracks();
  }
  async function connect() {
    if (context.sampleRate !== sampleRate) throw new Error('系统不支持 16 kHz 录音。');
    if (!(context.audioWorklet && window.AudioWorkletNode) && !context.createScriptProcessor)
      throw new Error(noProcessor);
    // Worklet, permission and resume requests can proceed simultaneously.
    const resume = context.resume().then(
      () => true,
      () => {
        finish('麦克风暂时无法启动，请重试。');
        return false;
      }
    );
    const loaded =
      context.audioWorklet && window.AudioWorkletNode
        ? context.audioWorklet.addModule('/assets/voice-notes-pcm-1.4.js').then(
            () => true,
            () => false
          )
        : Promise.resolve(false);
    // Some drivers do not settle getUserMedia when the audio service
    // disappears. Do not time out a permission dialog or require the
    // Permissions API. An eventual grant after close is stopped in acquire.
    context.onerror = () => finish('系统音频设备出错，请检查麦克风后重试。', true);
    deviceWait = setTimeout(async () => {
      deviceWait = null;
      try {
        const status = await navigator.permissions?.query({ name: 'microphone' });
        if (!status || closed || stream) return;
        access = status;
        access.addEventListener?.('change', permissionChanged);
        permissionChanged();
      } catch {
        // Unknown permission state is user-paced and remains cancellable.
      }
    }, 6000);
    let startup;
    const fallback = new Promise((resolve) => {
      releaseWait = () => {
        clearTimeout(startup);
        resolve([false, false]);
      };
    });
    await Promise.race([acquire(), fallback]);
    if (closed) return;
    if (!tracks.length) throw new Error('没有可用的麦克风。');
    if (ended()) throw new Error('麦克风已断开，请重新连接后重试。');
    tracks.forEach((track) => {
      track.onended = () => {
        if (!closed) finish(started ? '麦克风已断开' : startupIssue(), true);
      };
      if (reference) {
        track.onmute = () => {
          if (started && !pendingStop) finish(muteWarning);
        };
      } else {
        track.onmute = track.onunmute = () => {
          if (!closed && !pendingStop) checkMute(performance.now());
        };
      }
    });
    source = context.createMediaStreamSource(stream);
    // Start the graph deadline only after we have the device.
    const deadline = performance.now() + 10000;
    startup = setTimeout(releaseWait, 10000);
    let ready, running;
    try {
      [ready, running] = await Promise.race([Promise.all([loaded, resume]), fallback]);
    } finally {
      clearTimeout(startup);
      releaseWait = null;
    }
    if (closed) return;
    if (performance.now() > deadline || !running)
      throw new Error('麦克风启动超时，已关闭。请重试。');
    if (context.state !== 'running')
      throw new Error('麦克风暂时无法启动，请重试。');
    if (ended()) throw new Error('麦克风已断开，请重新连接后重试。');
    if (ready) {
      try {
        node = new AudioWorkletNode(context, 'voice-notes-pcm', {
          numberOfInputs: 1,
          numberOfOutputs: 0,
          channelCount: 1,
          channelCountMode: 'explicit'
        });
      } catch {
        // A loaded module can still fail to register its processor.
        // Keep the same stream and use the same fallback as a blocked module.
      }
    }
    if (node) {
      node.port.onmessage = ({ data }) => {
        if (data === 'stopped' && pendingStop) close();
        else if (data instanceof Float32Array) receive(data);
      };
      node.onprocessorerror = () => finish(started ? '声音采集意外中断' : '录音处理已中断，未保存。请重试。', true);
    } else {
      if (!context.createScriptProcessor) throw new Error(noProcessor);
      node = context.createScriptProcessor(scriptFrames, 1, 1);
      node.onaudioprocess = (event) => {
        if (closed) return;
        checkScriptDelay();
        receive(event.inputBuffer.getChannelData(0));
      };
      node.connect(context.destination);
    }
    context.onstatechange = () => {
      if (!closed && context.state !== 'running') finish(started ? '声音采集已中断' : startupIssue());
    };
    graphTime = context.currentTime;
    source.connect(node);
    lastCheck = lastFrame = performance.now();
    id = setInterval(() => {
      if (closed || pendingStop) return;
      const stamp = performance.now();
      const issue = timingIssue(stamp);
      if (issue || context.state !== 'running' || ended())
        return finish(issue || (started ? '声音采集已中断' : startupIssue()), true);
      if (!started) return;
      if (!multiInput && stamp >= nextChannelCheck) {
        multichannel();
        nextChannelCheck = stamp + 400;
      }
      let warning = '';
      if (checkMute(stamp)) {
        if (reference) return finish(interruption);
        warning = '麦克风已静音';
      } else if (stamp - lastSignal > 5800) warning = '未检测到声音，请检查麦克风';
      onProgress(count / sampleRate, currentPeak, warning);
      currentPeak = 0;
    }, 90);
  }
  function encode() {
    if (pendingStop && !closed) throw new Error('录音尚未结束。');
    if (reference && count < sampleRate * 10) throw new Error('未录满 10 秒，没有保存声纹。');
    if (count < sampleRate * 0.15) throw new Error('这段太短了，请再说一次。');
    const bytes = new Uint8Array(samples.buffer, 0, count * 2);
    if (typeof bytes.toBase64 === 'function') return bytes.toBase64();
    const blocks = [];
    for (let i = 0; i < bytes.length; i += 24576)
      blocks.push(btoa(String.fromCharCode(...bytes.subarray(i, i + 24576))));
    return blocks.join('');
  }
  return { setup, stop, close, discard, encode, get multichannel() { return multiInput; } };
}
