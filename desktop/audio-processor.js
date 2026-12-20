// Same-origin worklet. No output channels and no disk or network access.
registerProcessor(
  'voice-notes-pcm',
  class extends AudioWorkletProcessor {
    constructor() {
      super();
      this.port.onmessage = ({ data }) => {
        if (data !== 'stop' || this.stopped) return;
        this.stopped = true;
        // The receiver sees this marker after all PCM already posted on this port.
        this.port.postMessage('stopped');
      };
    }
    process(inputs) {
      if (this.stopped) return false;
      const mono = inputs[0]?.[0];
      if (mono?.length) {
        // Structured cloning copies the entire buffer, including samples outside a view.
        this.port.postMessage(mono.byteLength === mono.buffer.byteLength ? mono : mono.slice());
      }
      return true;
    }
  }
);
