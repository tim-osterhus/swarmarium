// Pure TypeScript SHA-256 for the SpacetimeDB V8 module isolate (no Node built-ins required).

function firstPrimes(count: number): number[] {
  const primes: number[] = [];
  let candidate = 2;
  while (primes.length < count) {
    let isPrime = true;
    for (let d = 2; d * d <= candidate; d += 1) {
      if (candidate % d === 0) {
        isPrime = false;
        break;
      }
    }
    if (isPrime) {
      primes.push(candidate);
    }
    candidate += 1;
  }
  return primes;
}

function frac32(value: number): number {
  return Math.floor((value - Math.floor(value)) * 4294967296) >>> 0;
}

const PRIMES_64 = firstPrimes(64);
const INIT_STATE = new Uint32Array(PRIMES_64.slice(0, 8).map((p) => frac32(Math.sqrt(p))));
const ROUND_KEYS = new Uint32Array(PRIMES_64.map((p) => frac32(Math.cbrt(p))));

function ror(x: number, bits: number): number {
  return (x >>> bits) | (x << (32 - bits));
}

function utf8Bytes(text: string): Uint8Array {
  const bytes: number[] = [];
  for (let i = 0; i < text.length; i += 1) {
    const cp = text.codePointAt(i)!;
    if (cp > 0xffff) {
      i += 1;
    }
    if (cp < 0x80) {
      bytes.push(cp);
    } else if (cp < 0x800) {
      bytes.push(0xc0 | (cp >> 6), 0x80 | (cp & 0x3f));
    } else if (cp < 0x10000) {
      bytes.push(
        0xe0 | (cp >> 12),
        0x80 | ((cp >> 6) & 0x3f),
        0x80 | (cp & 0x3f)
      );
    } else {
      bytes.push(
        0xf0 | (cp >> 18),
        0x80 | ((cp >> 12) & 0x3f),
        0x80 | ((cp >> 6) & 0x3f),
        0x80 | (cp & 0x3f)
      );
    }
  }
  return Uint8Array.from(bytes);
}

export function sha256Hex(input: string): string {
  const msg = utf8Bytes(input);
  const bitLen = BigInt(msg.length) * 8n;
  const paddedLen = Math.ceil((msg.length + 9) / 64) * 64;
  const buf = new Uint8Array(paddedLen);
  buf.set(msg);
  buf[msg.length] = 0x80;

  const view = new DataView(buf.buffer);
  view.setUint32(paddedLen - 8, Number((bitLen >> 32n) & 0xffffffffn), false);
  view.setUint32(paddedLen - 4, Number(bitLen & 0xffffffffn), false);

  let h0 = INIT_STATE[0];
  let h1 = INIT_STATE[1];
  let h2 = INIT_STATE[2];
  let h3 = INIT_STATE[3];
  let h4 = INIT_STATE[4];
  let h5 = INIT_STATE[5];
  let h6 = INIT_STATE[6];
  let h7 = INIT_STATE[7];

  const schedule = new Uint32Array(64);
  for (let offset = 0; offset < paddedLen; offset += 64) {
    for (let i = 0; i < 16; i += 1) {
      schedule[i] = view.getUint32(offset + i * 4, false);
    }
    for (let i = 16; i < 64; i += 1) {
      const s0 = ror(schedule[i - 15], 7) ^ ror(schedule[i - 15], 18) ^ (schedule[i - 15] >>> 3);
      const s1 = ror(schedule[i - 2], 17) ^ ror(schedule[i - 2], 19) ^ (schedule[i - 2] >>> 10);
      schedule[i] = (schedule[i - 16] + s0 + schedule[i - 7] + s1) >>> 0;
    }

    let a = h0;
    let b = h1;
    let c = h2;
    let d = h3;
    let e = h4;
    let f = h5;
    let g = h6;
    let h = h7;

    for (let i = 0; i < 64; i += 1) {
      const sum1 = ror(e, 6) ^ ror(e, 11) ^ ror(e, 25);
      const ch = (e & f) ^ (~e & g);
      const t1 = (h + sum1 + ch + ROUND_KEYS[i] + schedule[i]) >>> 0;
      const sum0 = ror(a, 2) ^ ror(a, 13) ^ ror(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (sum0 + maj) >>> 0;

      h = g;
      g = f;
      f = e;
      e = (d + t1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (t1 + t2) >>> 0;
    }

    h0 = (h0 + a) >>> 0;
    h1 = (h1 + b) >>> 0;
    h2 = (h2 + c) >>> 0;
    h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0;
    h5 = (h5 + f) >>> 0;
    h6 = (h6 + g) >>> 0;
    h7 = (h7 + h) >>> 0;
  }

  return [h0, h1, h2, h3, h4, h5, h6, h7]
    .map((word) => word.toString(16).padStart(8, '0'))
    .join('');
}
