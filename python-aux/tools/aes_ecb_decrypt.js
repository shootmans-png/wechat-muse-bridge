// Decrypt one AES-128-ECB file. The raw key (32 hex chars) is read from
// stdin, never from argv, so it never appears in `ps` output.
// Usage: echo -n <32-hex-key> | node aes_ecb_decrypt.js <in.enc> <out>
// Equivalent to: openssl enc -d -aes-128-ecb -K <hex>
// (openssl's -pass file: cannot be used here: it derives a key from a
// password via EVP_BytesToKey, which is NOT the raw key -- verified
// 2026-12-08: decrypting with -pass file:<hex> does not reproduce the
// plaintext. openssl enc has no key-file/stdin option for -K.)
const fs = require('fs');
const crypto = require('crypto');

function main() {
  const [inp, outp] = process.argv.slice(2);
  if (!inp || !outp) { console.error('usage: aes_ecb_decrypt.js <in.enc> <out>'); process.exit(1); }
  const hex = fs.readFileSync(0, 'utf8').trim();
  if (!/^[0-9a-fA-F]{32}$/.test(hex)) { console.error('key must be 32 hex chars'); process.exit(1); }
  const key = Buffer.from(hex, 'hex');
  const data = fs.readFileSync(inp);
  const decipher = crypto.createDecipheriv('aes-128-ecb', key, null);
  const plain = Buffer.concat([decipher.update(data), decipher.final()]);
  fs.writeFileSync(outp, plain);
}

main();
