// Encrypt one file AES-128-ECB + PKCS#7. Key (32 hex) via stdin, never argv.
// Usage: echo -n <32-hex-key> | node aes_ecb_encrypt.js <in> <out.enc>
const fs = require('fs');
const crypto = require('crypto');
function main() {
  const [inp, outp] = process.argv.slice(2);
  if (!inp || !outp) { console.error('usage: aes_ecb_encrypt.js <in> <out>'); process.exit(1); }
  const hex = fs.readFileSync(0, 'utf8').trim();
  if (!/^[0-9a-fA-F]{32}$/.test(hex)) { console.error('key must be 32 hex chars'); process.exit(1); }
  const cipher = crypto.createCipheriv('aes-128-ecb', Buffer.from(hex, 'hex'), null);
  const enc = Buffer.concat([cipher.update(fs.readFileSync(inp)), cipher.final()]);
  fs.writeFileSync(outp, enc, { mode: 0o600 });
}
main();
