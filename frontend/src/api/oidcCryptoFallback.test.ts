import { describe, expect, it, vi } from "vitest";

import { getOidcCrypto, getRandomUUID, installOidcCryptoFallback } from "./oidcCryptoFallback";

function hex(buffer: ArrayBuffer) {
  return Array.from(new Uint8Array(buffer))
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("");
}

describe("OIDC WebCrypto fallback", () => {
  it("creates a local Pilot crypto fallback when crypto is missing entirely", async () => {
    const target = {
      location: { protocol: "http:", hostname: "127.0.0.1" },
    } as unknown as typeof globalThis;

    expect(installOidcCryptoFallback(target)).toBe("fallback");

    const bytes = new Uint8Array(4);
    expect(target.crypto.getRandomValues(bytes)).toBe(bytes);
    expect(bytes.some((byte) => byte !== 0)).toBe(true);

    const digest = await target.crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode("abc"),
    );
    expect(hex(digest)).toBe("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
  });

  it("returns an OIDC crypto surface even when the browser global cannot expose window.crypto", async () => {
    const target = {
      location: { protocol: "http:", hostname: "192.168.1.10" },
    } as unknown as typeof globalThis;

    const oidcCrypto = getOidcCrypto(target);

    const randomBytes = new Uint32Array(1);
    expect(oidcCrypto.getRandomValues(randomBytes)).toBe(randomBytes);
    const digest = await oidcCrypto.subtle.digest("SHA-256", new TextEncoder().encode("abc"));
    expect(hex(digest)).toBe("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
  });

  it("does not install insecure crypto fallback on public HTTP origins", () => {
    const target = {
      location: { protocol: "http:", hostname: "example.com" },
    } as unknown as typeof globalThis;

    expect(installOidcCryptoFallback(target)).toBe("unavailable");
    expect(target.crypto).toBeUndefined();
  });

  it("adds SHA-256 digest when a local Pilot browser lacks crypto.subtle", async () => {
    const getRandomValues = vi.fn((array: Uint8Array) => {
      array.fill(7);
      return array;
    });
    const target = {
      crypto: {
        getRandomValues,
      },
    } as unknown as typeof globalThis;

    expect(installOidcCryptoFallback(target)).toBe("fallback");

    const digest = await target.crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode("abc"),
    );

    expect(hex(digest)).toBe("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    const bytes = new Uint8Array(2);
    expect(target.crypto.getRandomValues(bytes)).toBe(bytes);
    expect(bytes).toEqual(new Uint8Array([7, 7]));
    expect(getRandomUUID(target)).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i,
    );
  });

  it("provides a UUID when browser crypto is present but cannot be extended", () => {
    const existingCrypto = {
      getRandomValues: (array: Uint8Array) => {
        array.fill(7);
        return array;
      },
    };
    Object.preventExtensions(existingCrypto);
    const target = {
      location: { protocol: "http:", hostname: "192.168.1.10" },
      crypto: existingCrypto,
    } as unknown as typeof globalThis;

    const value = getRandomUUID(target);

    expect(value).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i);
  });

  it("leaves native crypto.subtle untouched", () => {
    const digest = vi.fn();
    const subtle = { digest } as unknown as SubtleCrypto;
    const target = {
      crypto: {
        getRandomValues: vi.fn(),
        randomUUID: vi.fn(() => "native"),
        subtle,
      },
    } as unknown as typeof globalThis;

    expect(installOidcCryptoFallback(target)).toBe("native");
    expect(target.crypto.subtle).toBe(subtle);
  });
});
