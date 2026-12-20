#!/bin/sh --
# Open only the registered local extension. No message, prompt or file paths.
set -eu
url='codex://plugins/voice-notes@voice-local/app/voice_start'
if command -v xdg-open >/dev/null 2>&1 && [ "$(xdg-mime query default x-scheme-handler/codex 2>/dev/null || :)" = chatgpt.desktop ]; then
    if xdg-open "$url"; then exit 0; fi
fi
if [ -x /usr/bin/chatgpt ]; then
    exec /usr/bin/chatgpt "$url"
fi
if command -v chatgpt >/dev/null 2>&1; then
    exec chatgpt "$url"
fi
message='未找到 Codex 桌面端。请打开左侧栏的「更多」，选择「声笺」。'
if command -v zenity >/dev/null 2>&1; then
    zenity --info --no-markup --title='声笺' --text="$message"
else
    printf '%s\n' "$message" >&2
fi
exit 1
