/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_AUTH_MODE?: "dev" | "oidc";
  readonly VITE_DEV_SUBJECT?: string;
  readonly VITE_API_PROXY_TARGET?: string;
  readonly VITE_QUERY_API_PROXY_TARGET?: string;
  readonly VITE_OIDC_AUTHORITY?: string;
  readonly VITE_OIDC_CLIENT_ID?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
