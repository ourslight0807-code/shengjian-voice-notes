/**
 * Voice-only adapter for the desktop client's existing application services.
 * A new instance belongs to one interactively started recording. It does not
 * open the device, change the editor, create a turn, or read an earlier chat.
 */
function localVoice({ scope, hostId, localId, rpc, routes, mcp, assertCurrent, modelProvider }) {
  if (!scope || !localId || hostId !== localId || typeof assertCurrent !== 'function')
    throw new Error('请使用本机 Codex 的主对话输入框。');
  const server = 'voicenotes';
  const names = ['voice_profile', 'voice_save', 'voice_prepare'];
  const browsing = ['voice_library', 'voice_preview'];
  const personal = ['voice_register', 'voice_forget', 'voice_download'];
  // Legacy save replies can omit input duration and filtering status.
  // Retain just these expectations, never the captured PCM itself.
  const captures = new WeakMap();
  const stale = () => new Error('本机声笺暂时不可用。请检查插件是否已启用。');
  function appOnly(tool, name) {
    const visibility = tool?._meta?.ui?.visibility;
    return (
      tool?.name === name &&
      Array.isArray(visibility) &&
      visibility.length === 1 &&
      visibility[0] === 'app'
    );
  }
  function validRevision(value) {
    return (
      typeof value === 'string' &&
      value !== 'none' &&
      /^[A-Za-z0-9][A-Za-z0-9_.-]{0,58}$/.test(value)
    );
  }
  const explicitFlag = (field) =>
    field?.const === true && (field.type === undefined || field.type === 'boolean');
  const stringList = (field) =>
    field?.type === 'array' && (field.items === undefined || field.items?.type === 'string');
  function acceptsRequest(tool, args) {
    const schema = tool.inputSchema;
    const required = schema?.required;
    // Older catalogues can omit required. Never invent an argument such
    // as full or audioModels to satisfy an incompatible declaration.
    if (required !== undefined && (
      !Array.isArray(required) ||
      !required.every((key) => typeof key === 'string' && Object.hasOwn(args, key))
    ))
      return false;
    return tool.name !== 'voice_forget' || (
      schema?.properties?.revision?.type === 'string' &&
      (required === undefined || required.includes('revision'))
    );
  }
  // The capture format is 16 kHz mono S16LE. Count bytes without decoding
  // a second copy of up to fifteen minutes of audio in the renderer.
  function pcmBytes(pcm, minMs, maxMs) {
    if (typeof pcm !== 'string' || pcm.length % 4) return 0;
    const padding = pcm.endsWith('==') ? 2 : pcm.endsWith('=') ? 1 : 0;
    const bytes = (pcm.length / 4) * 3 - padding;
    if (bytes % 2 || bytes < minMs * 32 || bytes > maxMs * 32) return 0;
    return /^[a-zA-Z0-9+/]+={0,2}$/.test(pcm) ? bytes : 0;
  }
  // A late read must neither authorize a tool nor supply cleanup evidence.
  // The host also receives the deadline so it can cancel its own work.
  async function catalogue(timeoutMs, read) {
    let timer;
    try {
      return await Promise.race([
        read({ priority: 'interactive', timeoutMs }),
        new Promise((resolve) => { timer = setTimeout(resolve, timeoutMs); })
      ]);
    } finally {
      clearTimeout(timer);
    }
  }
  // model/list reads the host catalogue. It does not issue a model turn.
  // Incomplete, conflicting or unknown catalogues must not become cleanup proof.
  async function audioModels() {
    const seen = new Set();
    const collect = new Map();
    let client;
    let cursor = null;
    for (let page = 0; page < 4; page++) {
      assertCurrent();
      let response;
      try {
        client ??= rpc.V(scope, hostId);
        response = await catalogue(2500, (options) => client.sendRequest(
          'model/list',
          {
            includeHidden: true,
            cursor,
            limit: 100,
            ...(modelProvider ? { modelProvider } : {})
          },
          options
        ));
      } catch {
        return;
      }
      assertCurrent();
      if (!Array.isArray(response?.data) || response.error != null) return;
      for (const item of response.data) {
        const slug = item?.model;
        if (
          typeof slug !== 'string' ||
          !/^[a-zA-Z0-9][a-zA-Z0-9./:_+-]{0,95}$/.test(slug) ||
          !Array.isArray(item.inputModalities) ||
          !item.inputModalities.every((mode) => typeof mode === 'string' && mode.trim())
        )
          return;
        const audio = item.inputModalities.includes('audio');
        if (collect.has(slug) && collect.get(slug) !== audio) return;
        collect.set(slug, audio);
      }
      cursor = response.nextCursor;
      if (cursor == null) {
        const slugs = [...collect].filter(([, audio]) => audio).map(([slug]) => slug);
        return slugs.length && slugs.length <= 16 ? slugs : undefined;
      }
      if (typeof cursor !== 'string' || !cursor || cursor.length > 4096 || seen.has(cursor)) return;
      seen.add(cursor);
    }
  }
  function checkedTools(page, toolName, args, needFull) {
    if (!Array.isArray(page?.data) || page.nextCursor != null || page.error != null) throw stale();
    const matches = page.data.filter((s) => s?.name === server);
    const status = matches[0];
    if (
      matches.length !== 1 ||
      status.pluginId !== 'voice-notes@voice-local' ||
      status.environmentId !== 'local' ||
      status.httpUrl != null ||
      status.httpOrigin != null ||
      status.toolsError != null ||
      !status.tools ||
      ![...names, toolName].every((name) => appOnly(status.tools[name], name)) ||
      Object.entries(status.tools).some(([key, tool]) => tool && key !== tool.name)
    )
      throw stale();
    const caps = status.tools.voice_prepare.inputSchema?.properties;
    if (!explicitFlag(caps?.native)) throw new Error('请先更新并启用声笺，完整退出后重开 Codex。');
    if (needFull && (
      !explicitFlag(status.tools.voice_save.inputSchema?.properties?.full) ||
      !stringList(caps.fullClips)
    ))
      throw new Error('当前服务不支持完整录音，请更新声笺并重开 Codex。');
    if (toolName === 'voice_prepare' && args.recover && !explicitFlag(caps.recover))
      throw new Error('请先更新声笺并重新打开 Codex。');
    return status.tools;
  }
  async function call(toolName, args, needFull = false) {
    assertCurrent();
    if (!names.includes(toolName) && !browsing.includes(toolName) && !personal.includes(toolName))
      throw stale();
    const page = await catalogue(15000, (options) =>
      rpc.V(scope, hostId).listMcpServers({ serverName: server, detail: 'toolsAndAuthOnly' }, options)
    );
    assertCurrent();
    let tools = checkedTools(page, toolName, args, needFull);
    if (toolName === 'voice_prepare' && stringList(tools.voice_prepare.inputSchema.properties.audioModels)) {
      const models = await audioModels();
      assertCurrent();
      // A shared status page can be updated while waiting for the model list.
      tools = checkedTools(page, toolName, args, needFull);
      if (models && stringList(tools.voice_prepare.inputSchema.properties.audioModels))
        args = { ...args, audioModels: models };
    }
    if (!acceptsRequest(tools[toolName], args))
      throw new Error('请先更新声笺并重新打开 Codex。');
    const trusted = routes.aV({
      server,
      toolArguments: args,
      toolScope: null,
      toolName,
      tools: Object.values(tools).filter(Boolean)
    });
    if (trusted?.name !== toolName || !appOnly(trusted.tool, toolName) ||
        !acceptsRequest(trusted.tool, args))
      throw stale();
    const response = await mcp.W1(scope, hostId, server, toolName, args, {
      tool: trusted.tool,
      transportRecovery: 'none',
      assertRequestCurrent: assertCurrent,
      requestOptions: {
        timeoutMs:
          toolName === 'voice_download'
            ? 200000
            : toolName === 'voice_register'
              ? 125000
              : toolName === 'voice_save'
                ? 200000
                : 22000
      }
    });
    assertCurrent();
    const data = response?.structuredContent;
    if (response?.error != null) throw stale();
    if (response?.isError === true) {
      // The editor may discard a take on a definitive "no speech" error.
      // Contradictory or malformed replies must leave it available for retry.
      const content = response.content;
      if (data != null || !Array.isArray(content) || content.length !== 1 ||
          content[0]?.type !== 'text' || typeof content[0].text !== 'string')
        throw stale();
      throw new Error(content[0].text.slice(0, 220) || '声笺未能处理录音。');
    }
    if ((response?.isError != null && response.isError !== false) ||
        !data || typeof data !== 'object' || Array.isArray(data))
      throw stale();
    return data;
  }
  const filterKeys = ['removed_ms', 'short_ms', 'uncertain_ms'];
  function validFilter({ filter, full, filtered }) {
    if (filter === undefined) return true;
    if (!filter || typeof filter !== 'object' || Array.isArray(filter)) return false;
    if (full || filtered === false) return Object.keys(filter).length === 0;
    const valid = filterKeys.every((key) => {
      const value = filter[key];
      return value === undefined || (Number.isInteger(value) && value >= 0 && value <= 900000);
    });
    return valid && (filter.short_ms === undefined || filter.removed_ms === undefined ||
      filter.short_ms <= filter.removed_ms);
  }
  function matchingUri(uri, path) {
    try {
      const url = new URL(uri);
      return url.protocol === 'file:' && !url.host && !url.search && !url.hash &&
        !/%2f/i.test(url.pathname) && decodeURIComponent(url.pathname) === path;
    } catch {
      return false;
    }
  }
  function checkFile(file, clip) {
    const suffix = '/Documents/Codex/语音提示/新对话/' + clip + '.webm';
    if (
      typeof clip !== 'string' ||
      !/^[0-9a-f]{32}$/.test(clip) ||
      file?.fromStart !== true ||
      file.clip !== clip ||
      file.read !== false ||
      (file.keep !== undefined && typeof file.keep !== 'boolean') ||
      (file.prepared !== undefined && typeof file.prepared !== 'boolean') ||
      (file.nativePrepared !== undefined && typeof file.nativePrepared !== 'boolean') ||
      (file.nativePrepared && file.prepared === false) ||
      (file.reserved !== undefined && file.reserved !== false) ||
      (file.when !== undefined &&
        (!Number.isInteger(file.when) || file.when < 1 || file.when > 8640000000000000)) ||
      !Number.isInteger(file.ms) ||
      (file.rawMs !== undefined &&
        (!Number.isInteger(file.rawMs) || file.rawMs < 1 || file.rawMs > 900000)) ||
      (file.full !== undefined && typeof file.full !== 'boolean') ||
      (file.filtered != null && typeof file.filtered !== 'boolean') ||
      (file.full && (file.rawMs !== file.ms || file.ms < 150 || file.filtered === true)) ||
      !validFilter(file) ||
      (file.wave !== undefined &&
        (!Array.isArray(file.wave) || ![0, 56].includes(file.wave.length) ||
          !file.wave.every((v) => Number.isInteger(v) && v >= 0 && v <= 100))) ||
      file.ms < 1 ||
      file.ms > 900000 ||
      !Number.isInteger(file.size) ||
      file.size < 1 ||
      file.size > 6291456 ||
      typeof file.uri !== 'string' ||
      typeof file.path !== 'string' ||
      !file.path.startsWith('/') ||
      !file.path.endsWith(suffix) ||
      /[\0\r\n]/.test(file.path) ||
      file.path.split('/').some((s) => s === '.' || s === '..') ||
      !matchingUri(file.uri, file.path)
    )
      throw stale();
    return file;
  }
  function speaker(p, needFull = false, settings = false) {
    if (
      !p ||
      typeof p.enrolled !== 'boolean' ||
      typeof p.installed !== 'boolean' ||
      (p.enrolled && !validRevision(p.revision)) ||
      (!p.enrolled && p.revision !== undefined && p.revision !== '')
    )
      throw new Error('声纹状态未确认，本段未保存。');
    // The settings screen can offer recovery. Never treat this as a usable profile.
    if (p.enrolled && !p.installed && !settings) {
      const error = new Error('缺少声纹组件。请从「我的声音」恢复组件。');
      error.profileSeen = true;
      throw error;
    }
    if (needFull && p.supportsFull !== undefined && p.supportsFull !== true)
      throw new Error('当前服务不支持完整录音，请更新声笺并重开 Codex。');
    return { installed: p.installed, enrolled: p.enrolled, revision: p.enrolled ? p.revision : '' };
  }
  const speakerState = async (needFull = false, settings = false) =>
    speaker(await call('voice_profile', { action: 'status', pcm: '' }, needFull), needFull, settings);
  return Object.freeze({
    speakerState,
    async enroll(pcm) {
      if (!pcmBytes(pcm, 10000, 15000)) throw new Error('声纹录音需要 10 至 15 秒。');
      const p = speaker(await call('voice_register', { pcm }));
      if (!p.enrolled) throw stale();
      return p;
    },
    async download() {
      const p = speaker(await call('voice_download', {}));
      if (!p.installed) throw stale();
      return p;
    },
    async forget(revision) {
      if (!validRevision(revision)) throw stale();
      const p = speaker(await call('voice_forget', { action: 'forget', revision }));
      if (p.enrolled) throw stale();
      return p;
    },
    async profile(full = false) {
      const p = await speakerState(full);
      return p.enrolled ? p.revision : false;
    },
    async save({ clip, pcm, profile, full = false }) {
      if (
        typeof full !== 'boolean' ||
        typeof clip !== 'string' ||
        !/^[0-9a-f]{32}$/.test(clip) ||
        (profile !== false && !validRevision(profile))
      )
        throw stale();
      const bytes = pcmBytes(pcm, 150, 900000);
      if (!bytes) throw new Error('录音数据无效，请重新录制。');
      const args = { clip, pcm, profile, place: 'start', ...(full ? { full: true } : {}) };
      const file = checkFile(await call('voice_save', args, full), clip);
      if (!!file.full !== full) throw stale();
      const filtered = !full && profile !== false;
      if ((file.filtered !== undefined && file.filtered !== filtered) ||
          (!filtered && file.filter && Object.keys(file.filter).length))
        throw new Error('声纹筛选状态与录音设置不一致，未加入草稿。');
      // Python rounds ties to even. In ordinary mode the retained duration
      // may be shorter or longer, so compare only the unprocessed input.
      const lower = Math.floor(bytes / 32);
      const rawMs = bytes % 32 === 16 ? lower + (lower % 2) : Math.round(bytes / 32);
      if (file.rawMs !== undefined && file.rawMs !== rawMs)
        throw new Error('录音时长与采集不一致，未加入草稿。');
      captures.set(file, { filtered, rawMs });
      return file;
    },
    async recent() {
      const list = await call('voice_library', { place: 'start' });
      if (!Array.isArray(list.clips) || list.clips.length > 500) throw stale();
      // A hidden row with the same identifier can contradict the displayed mode.
      if (new Set(list.clips.map((file) => file?.clip)).size !== list.clips.length) throw stale();
      return list.clips
        .filter(
          (file) => file?.nativePrepared === true && file.prepared === true && file.read === false
        )
        .map((file) => checkFile(file, file.clip))
        .reverse();
    },
    async preview(item) {
      checkFile(item, item.clip);
      const result = await call('voice_preview', { place: 'start', clip: item.clip });
      if (
        typeof result.data !== 'string' ||
        result.data.length > 8388608 ||
        result.mimeType !== 'audio/webm'
      )
        throw stale();
      const data = Uint8Array.fromBase64
        ? Uint8Array.fromBase64(result.data)
        : Uint8Array.from(atob(result.data), (s) => s.charCodeAt(0));
      if (
        data.length !== item.size ||
        data[0] !== 26 ||
        data[1] !== 69 ||
        data[2] !== 223 ||
        data[3] !== 163
      )
        throw stale();
      return new Blob([data], { type: result.mimeType });
    },
    async prepare(saved, recover = false) {
      if (typeof recover !== 'boolean') throw stale();
      const { clip } = saved;
      checkFile(saved, clip);
      const { clips } = await call('voice_prepare', {
        clips: [clip],
        native: true,
        ...(saved.full ? { fullClips: [clip] } : {}),
        ...(recover ? { recover: true } : {})
      }, saved.full);
      if (!Array.isArray(clips) || clips.length !== 1) throw stale();
      const item = checkFile(clips[0], clip);
      const capture = recover ? undefined : captures.get(saved);
      const filtered = capture?.filtered ?? saved.filtered;
      if (
        (recover && item.keep !== true) ||
        item.prepared !== true ||
        item.nativePrepared !== true ||
        !!item.full !== !!saved.full ||
        (saved.filtered != null && item.filtered !== saved.filtered) ||
        (filtered != null && item.filtered !== undefined && item.filtered !== filtered) ||
        (filtered === false && item.filter && Object.keys(item.filter).length) ||
        (saved.rawMs !== undefined && item.rawMs !== saved.rawMs) ||
        (capture && item.rawMs !== undefined && item.rawMs !== capture.rawMs) ||
        (saved.when !== undefined && item.when !== saved.when) ||
        (saved.wave && (item.wave?.length !== saved.wave.length ||
          saved.wave.some((v, i) => item.wave[i] !== v))) ||
        (saved.filter && filterKeys.some((key) => item.filter?.[key] !== saved.filter[key])) ||
        item.ms !== saved.ms ||
        item.path !== saved.path ||
        item.size !== saved.size
      )
        throw stale();
      return item;
    }
  });
}
