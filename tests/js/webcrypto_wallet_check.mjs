// Cross-check: a mandate signed with WebCrypto Ed25519 (same code path as safepay/static/wallet.html)
// prints {pub, m, sig}; tests/test_wallet.py::test_webcrypto_signature_verifies verifies it in Python.
const { subtle } = globalThis.crypto;
const canon = v => Array.isArray(v) ? '[' + v.map(canon).join(',') + ']'
  : (v && typeof v === 'object') ? '{' + Object.keys(v).sort().map(k => JSON.stringify(k) + ':' + canon(v[k])).join(',') + '}'
  : JSON.stringify(v);
const b64u = buf => Buffer.from(buf).toString('base64url');
const p = await subtle.generateKey({ name: 'Ed25519' }, false, ['sign', 'verify']);
const pub = b64u(await subtle.exportKey('raw', p.publicKey));
const m = { vct: 'safepay.mandate.user.1', id: 'UM-NODE1', merchant: 'x', customer: 'лена', max_amount: '2000.00',
  max_orders: 3, allowed_skus: ['трial', 'single'], iat: '2026-12-05T10:00:00Z', exp: '2026-12-10T10:00:00Z' };
const sig = b64u(await subtle.sign({ name: 'Ed25519' }, p.privateKey, new TextEncoder().encode(canon(m))));
console.log(JSON.stringify({ pub, m, sig }));
