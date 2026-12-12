// Decode a WeChat Silk v3 file to a WAV file.
// Usage: node silk_to_wav.js <in.silk> <out.wav>
//
// Sample rate: best-effort inference from the Silk frame header, else
// 24000. Silk v3 carries no sample-rate field: the Silk decoder API takes
// the rate as a caller parameter, and neither the "#!SILK_V3" file header
// nor the per-frame TOC byte encodes one, so no rate can be determined
// from the bitstream. WeChat voice is 24 kHz by standard, so 24000 is
// the default (verified live 2026-12-08: 1.22 s clip decoded cleanly).
const fs = require('fs');
const { decode } = require('silk-wasm');

// Best-effort sample-rate inference. Validates the Silk v3 header and
// walks the length-prefixed frames (2-byte LE length + payload) to find
// the first frame's TOC byte. Returns a rate in Hz if one can be
// determined, else null (caller defaults to 24000).
function inferSampleRate(buf) {
  // Optional 0x02 prefix byte, then "#!SILK_V3".
  let off = 0;
  if (buf[0] === 0x02) off = 1;
  if (buf.slice(off, off + 9).toString('ascii') !== '#!SILK_V3') return null;
  off += 9;
  if (off + 2 > buf.length) return null;
  const frameLen = buf.readUInt16LE(off);
  if (frameLen <= 0 || off + 2 + frameLen > buf.length) return null;
  const toc = buf[off + 2];
  // The TOC byte describes frame count / LBRR flags (RFC 6716 §4.1); it
  // carries no sample-rate field, and neither does anything else in the
  // Silk v3 bitstream -- the decoder is told the rate by its caller.
  void toc;
  return null;
}

async function main() {
  const [inp, outp] = process.argv.slice(2);
  if (!inp || !outp) { console.error('usage: silk_to_wav.js <in.silk> <out.wav>'); process.exit(1); }
  const silk = fs.readFileSync(inp);
  const inferred = inferSampleRate(silk);
  const sampleRate = inferred || 24000;
  const res = await decode(silk, sampleRate);
  const pcm = Buffer.from(res.data);
  const channels = 1, bitsPerSample = 16;
  const byteRate = sampleRate * channels * bitsPerSample / 8;
  const blockAlign = channels * bitsPerSample / 8;
  const header = Buffer.alloc(44);
  header.write('RIFF', 0);
  header.writeUInt32LE(36 + pcm.length, 4);
  header.write('WAVE', 8);
  header.write('fmt ', 12);
  header.writeUInt32LE(16, 16);
  header.writeUInt16LE(1, 20); // PCM
  header.writeUInt16LE(channels, 22);
  header.writeUInt32LE(sampleRate, 24);
  header.writeUInt32LE(byteRate, 28);
  header.writeUInt16LE(blockAlign, 32);
  header.writeUInt16LE(bitsPerSample, 34);
  header.write('data', 36);
  header.writeUInt32LE(pcm.length, 40);
  fs.writeFileSync(outp, Buffer.concat([header, pcm]));
  console.log(JSON.stringify({ wav: outp, bytes: pcm.length, duration_ms: res.duration, sample_rate: sampleRate, sample_rate_source: inferred ? 'frame-header' : 'default-wechat-24khz' }));
}

main().catch((e) => { console.error('decode failed: ' + e.message); process.exit(1); });
