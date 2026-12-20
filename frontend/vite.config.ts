import { loadEnv } from "vite";
import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import type { Plugin } from "vite";

declare const process: { env: Record<string, string | undefined> };

function oidcCryptoFallbackPlugin(): Plugin {
  return {
    name: "rag-oidc-crypto-fallback",
    enforce: "pre",
    transform(code, id) {
      const normalizedId = id.replace(/\\/g, "/");
      if (!normalizedId.endsWith("/oidc-client-ts/dist/esm/oidc-client-ts.js")) return null;
      return {
        code:
          'import { getOidcCrypto } from "/src/api/oidcCryptoFallback.ts";\n' +
          code.replace(/\bwindow\.crypto\./g, "getOidcCrypto().").replace(/\bcrypto\./g, "getOidcCrypto()."),
        map: null,
      };
    },
  };
}

export default defineConfig(({ mode }) => {
  const environment = {
    ...loadEnv("restart", "..", ""),
    ...loadEnv("restart", ".", ""),
    ...loadEnv(mode, "..", ""),
    ...loadEnv(mode, ".", ""),
    ...process.env,
  };
  const apiProxyTarget = environment.VITE_RESTART_API_PROXY_TARGET ?? "http://127.0.0.1:18083";
  const oidcAuthority = environment.VITE_RESTART_OIDC_AUTHORITY ?? "http://127.0.0.1:18082/realms/rag-restart";
  return {
    plugins: [oidcCryptoFallbackPlugin(), react()],
    define: {
      __RAG_DEFAULT_OIDC_AUTHORITY__: JSON.stringify(oidcAuthority),
      ...(mode === "test" ? {} : {
        "import.meta.env.VITE_OIDC_AUTHORITY": JSON.stringify(oidcAuthority),
        "import.meta.env.VITE_OIDC_CLIENT_ID": JSON.stringify("rag-restart-web"),
        "import.meta.env.VITE_AUTH_MODE": JSON.stringify(environment.VITE_RESTART_AUTH_MODE ?? "oidc"),
        "import.meta.env.VITE_DEV_SUBJECT": JSON.stringify(environment.VITE_RESTART_DEV_SUBJECT ?? ""),
        "import.meta.env.VITE_FRONTEND_TEST_DATA": JSON.stringify("false"),
        "import.meta.env.VITE_RESTART_DEMO": JSON.stringify(environment.VITE_RESTART_DEMO ?? "false"),
        "import.meta.env.VITE_RESTART_PROJECT_DOCUMENTS": JSON.stringify(environment.VITE_RESTART_PROJECT_DOCUMENTS ?? "false"),
      }),
    },
    server: {
      proxy: {
        "/api": apiProxyTarget,
      },
    },
    build: {
      rollupOptions: {
        input: {
          main: "index.html",
          "logout-callback": "logout-callback.html",
          "silent-renew": "silent-renew.html",
        },
      },
    },
    test: {
      environment: "jsdom",
      include: ["src/**/*.test.{ts,tsx}"],
      setupFiles: "./src/test/setup.ts",
      maxWorkers: 2,
    },
  };
});
