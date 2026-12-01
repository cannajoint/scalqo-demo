// WAV encoder for the demo's voice notes: Float32 microphone chunks -> 16-bit mono PCM WAV.
// WAV because Gemini reads it whatever the browser (MediaRecorder gives webm or mp4).
(function () {
  function encodeWav(chunks, sampleRate) {
    const n = chunks.reduce((sum, c) => sum + c.length, 0);
    const buf = new ArrayBuffer(44 + n * 2);
    const v = new DataView(buf);
    const str = (at, s) => { for (let i = 0; i < s.length; i++) v.setUint8(at + i, s.charCodeAt(i)); };
    str(0, "RIFF"); v.setUint32(4, 36 + n * 2, true); str(8, "WAVE");
    str(12, "fmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
    v.setUint32(24, sampleRate, true); v.setUint32(28, sampleRate * 2, true);
    v.setUint16(32, 2, true); v.setUint16(34, 16, true);
    str(36, "data"); v.setUint32(40, n * 2, true);
    let at = 44;
    for (const c of chunks) {
      for (let i = 0; i < c.length; i++, at += 2) {
        const s = Math.max(-1, Math.min(1, c[i]));
        v.setInt16(at, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      }
    }
    return buf;
  }
  // Microphones record at 44.1/48 kHz and Firefox can't record at 16 kHz directly:
  // average each group of samples down to the target rate (speech needs no more).
  function downsample(chunks, fromRate, toRate) {
    const n = chunks.reduce((sum, c) => sum + c.length, 0);
    const all = new Float32Array(n);
    let at = 0;
    for (const c of chunks) { all.set(c, at); at += c.length; }
    if (fromRate === toRate) return all;
    const ratio = fromRate / toRate, out = new Float32Array(Math.floor(n / ratio));
    for (let i = 0; i < out.length; i++) {
      const a = Math.floor(i * ratio), b = Math.min(n, Math.floor((i + 1) * ratio));
      let sum = 0;
      for (let j = a; j < b; j++) sum += all[j];
      out[i] = b > a ? sum / (b - a) : 0;
    }
    return out;
  }
  window.ScalqoWav = { encodeWav, downsample };
})();
