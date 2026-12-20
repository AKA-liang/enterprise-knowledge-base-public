type CryptoInstallResult = "native" | "fallback" | "unavailable";

type OidcCryptoSurface = {
  getRandomValues?: Crypto["getRandomValues"];
  randomUUID?: () => string;
  subtle?: Pick<SubtleCrypto, "digest">;
};

type MutableCryptoTarget = {
  crypto?: OidcCryptoSurface;
  location?: Pick<Location, "hostname" | "protocol">;
};

const LOCAL_HTTP_HOSTS = new Set(["localhost", "127.0.0.1", "::1"]);

const oidcCryptoSurfaces = new WeakMap<object, OidcCryptoSurface>();

function isPrivateLanHost(hostname: string) {
  if (hostname.startsWith("192.168.")) return true;
  const parts = hostname.split(".").map((part) => Number(part));
  if (parts.length !== 4 || parts.some((part) => !Number.isInteger(part) || part < 0 || part > 255)) {
    return false;
  }
  return parts[0] === 10 || (parts[0] === 172 && parts[1] >= 16 && parts[1] <= 31);
}

function isLocalPilotHttpOrigin(target: MutableCryptoTarget) {
  const location = target.location;
  if (!location) return true;
  if (location.protocol !== "http:") return false;
  return LOCAL_HTTP_HOSTS.has(location.hostname) || isPrivateLanHost(location.hostname);
}

function bufferSourceToBytes(data: BufferSource) {
  if (data instanceof ArrayBuffer) return new Uint8Array(data);
  return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
}

function algorithmName(algorithm: AlgorithmIdentifier) {
  return typeof algorithm === "string" ? algorithm : algorithm.name;
}

const SHA256_INITIAL_HASH = [
  0x6a09e667,
  0xbb67ae85,
  0x3c6ef372,
  0xa54ff53a,
  0x510e527f,
  0x9b05688c,
  0x1f83d9ab,
  0x5be0cd19,
];

const SHA256_ROUND_CONSTANTS = [
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5,
  0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
  0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc,
  0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
  0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
  0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3,
  0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5,
  0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
  0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

function rotateRight(value: number, bits: number) {
  return (value >>> bits) | (value << (32 - bits));
}

function add32(...values: number[]) {
  return values.reduce((sum, value) => (sum + value) >>> 0, 0);
}

function sha256ArrayBuffer(bytes: Uint8Array) {
  const bitLength = bytes.length * 8;
  const messageLength = Math.ceil((bytes.length + 1 + 8) / 64) * 64;
  const message = new Uint8Array(messageLength);
  message.set(bytes);
  message[bytes.length] = 0x80;

  const high = Math.floor(bitLength / 0x100000000);
  const low = bitLength >>> 0;
  message[messageLength - 8] = (high >>> 24) & 0xff;
  message[messageLength - 7] = (high >>> 16) & 0xff;
  message[messageLength - 6] = (high >>> 8) & 0xff;
  message[messageLength - 5] = high & 0xff;
  message[messageLength - 4] = (low >>> 24) & 0xff;
  message[messageLength - 3] = (low >>> 16) & 0xff;
  message[messageLength - 2] = (low >>> 8) & 0xff;
  message[messageLength - 1] = low & 0xff;

  const hash = SHA256_INITIAL_HASH.slice();
  const words = new Uint32Array(64);

  for (let offset = 0; offset < message.length; offset += 64) {
    for (let index = 0; index < 16; index += 1) {
      const wordOffset = offset + index * 4;
      words[index] = (
        (message[wordOffset] << 24)
        | (message[wordOffset + 1] << 16)
        | (message[wordOffset + 2] << 8)
        | message[wordOffset + 3]
      ) >>> 0;
    }
    for (let index = 16; index < 64; index += 1) {
      const s0 = rotateRight(words[index - 15], 7) ^ rotateRight(words[index - 15], 18) ^ (words[index - 15] >>> 3);
      const s1 = rotateRight(words[index - 2], 17) ^ rotateRight(words[index - 2], 19) ^ (words[index - 2] >>> 10);
      words[index] = add32(words[index - 16], s0, words[index - 7], s1);
    }

    let [a, b, c, d, e, f, g, h] = hash;
    for (let index = 0; index < 64; index += 1) {
      const s1 = rotateRight(e, 6) ^ rotateRight(e, 11) ^ rotateRight(e, 25);
      const choice = (e & f) ^ (~e & g);
      const temp1 = add32(h, s1, choice, SHA256_ROUND_CONSTANTS[index], words[index]);
      const s0 = rotateRight(a, 2) ^ rotateRight(a, 13) ^ rotateRight(a, 22);
      const majority = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = add32(s0, majority);

      h = g;
      g = f;
      f = e;
      e = add32(d, temp1);
      d = c;
      c = b;
      b = a;
      a = add32(temp1, temp2);
    }

    hash[0] = add32(hash[0], a);
    hash[1] = add32(hash[1], b);
    hash[2] = add32(hash[2], c);
    hash[3] = add32(hash[3], d);
    hash[4] = add32(hash[4], e);
    hash[5] = add32(hash[5], f);
    hash[6] = add32(hash[6], g);
    hash[7] = add32(hash[7], h);
  }

  const output = new Uint8Array(32);
  hash.forEach((value, index) => {
    output[index * 4] = (value >>> 24) & 0xff;
    output[index * 4 + 1] = (value >>> 16) & 0xff;
    output[index * 4 + 2] = (value >>> 8) & 0xff;
    output[index * 4 + 3] = value & 0xff;
  });
  return output.buffer;
}

const fallbackSubtle = {
  async digest(algorithm: AlgorithmIdentifier, data: BufferSource) {
    const name = algorithmName(algorithm).replace("-", "").toUpperCase();
    if (name !== "SHA256") {
      throw new DOMException("Only SHA-256 is supported by the local Pilot OIDC crypto fallback.", "NotSupportedError");
    }
    return sha256ArrayBuffer(bufferSourceToBytes(data));
  },
} as Pick<SubtleCrypto, "digest">;

function installSubtle(cryptoLike: OidcCryptoSurface) {
  if (cryptoLike.subtle?.digest) return true;
  try {
    Object.defineProperty(cryptoLike, "subtle", {
      configurable: true,
      value: fallbackSubtle,
    });
    return true;
  } catch {
    return false;
  }
}

function installRandomUUID(cryptoLike: OidcCryptoSurface) {
  if (cryptoLike.randomUUID) return true;
  try {
    Object.defineProperty(cryptoLike, "randomUUID", {
      configurable: true,
      value: fallbackRandomUUID,
    });
    return true;
  } catch {
    return false;
  }
}

function insecureLocalRandomValues<T extends ArrayBufferView | null>(array: T): T {
  if (!array) return array;
  const view = new Uint8Array(array.buffer, array.byteOffset, array.byteLength);
  for (let index = 0; index < view.length; index += 1) {
    view[index] = Math.floor(Math.random() * 256);
  }
  return array;
}

function randomUUIDFrom(cryptoLike: OidcCryptoSurface) {
  const bytes = new Uint8Array(16);
  if (cryptoLike.getRandomValues) {
    cryptoLike.getRandomValues(bytes);
  } else {
    insecureLocalRandomValues(bytes);
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes).map((byte) => byte.toString(16).padStart(2, "0"));
  return [
    hex.slice(0, 4).join(""),
    hex.slice(4, 6).join(""),
    hex.slice(6, 8).join(""),
    hex.slice(8, 10).join(""),
    hex.slice(10, 16).join(""),
  ].join("-");
}

function fallbackRandomUUID() {
  return randomUUIDFrom({ getRandomValues: insecureLocalRandomValues });
}

function createLocalCryptoSurface(): OidcCryptoSurface {
  const surface: OidcCryptoSurface = {
    getRandomValues: insecureLocalRandomValues,
    subtle: fallbackSubtle,
  };
  surface.randomUUID = () => randomUUIDFrom(surface);
  return surface;
}

function createCompatibleCryptoSurface(existingCrypto?: OidcCryptoSurface): OidcCryptoSurface {
  const surface: OidcCryptoSurface = {
    getRandomValues: existingCrypto?.getRandomValues
      ? (array) => existingCrypto.getRandomValues!(array)
      : insecureLocalRandomValues,
    subtle: existingCrypto?.subtle?.digest ? existingCrypto.subtle : fallbackSubtle,
  };
  surface.randomUUID = existingCrypto?.randomUUID
    ? () => existingCrypto.randomUUID!()
    : () => randomUUIDFrom(surface);
  return surface;
}

export function installOidcCryptoFallback(target: MutableCryptoTarget = globalThis): CryptoInstallResult {
  if (target.crypto?.subtle?.digest && target.crypto.randomUUID) {
    oidcCryptoSurfaces.set(target, target.crypto);
    return "native";
  }
  if (!isLocalPilotHttpOrigin(target)) {
    oidcCryptoSurfaces.delete(target);
    return "unavailable";
  }

  const existingCrypto = target.crypto;
  if (existingCrypto?.getRandomValues) {
    installSubtle(existingCrypto);
    installRandomUUID(existingCrypto);
    oidcCryptoSurfaces.set(target, createCompatibleCryptoSurface(existingCrypto));
    return "fallback";
  }

  const localCrypto = createLocalCryptoSurface();
  oidcCryptoSurfaces.set(target, localCrypto);

  try {
    Object.defineProperty(target, "crypto", {
      configurable: true,
      value: localCrypto,
    });
    return "fallback";
  } catch {
    return "fallback";
  }
}

export function getOidcCrypto(target: MutableCryptoTarget = globalThis): Crypto {
  installOidcCryptoFallback(target);
  const surface = oidcCryptoSurfaces.get(target);
  if (!surface?.getRandomValues || !surface.randomUUID || !surface.subtle?.digest) {
    throw new Error("OIDC crypto is unavailable in this browser context.");
  }
  return surface as Crypto;
}

export function getRandomUUID(target: MutableCryptoTarget = globalThis): string {
  return getOidcCrypto(target).randomUUID!();
}
