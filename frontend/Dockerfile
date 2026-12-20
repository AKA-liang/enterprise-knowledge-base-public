FROM node:24-alpine AS build
WORKDIR /app
ARG NPM_REGISTRY=https://registry.npmmirror.com
RUN npm install --global pnpm@11.9.0 --registry "$NPM_REGISTRY"
COPY package.json pnpm-workspace.yaml pnpm-lock.yaml ./
COPY frontend/package.json ./frontend/package.json
RUN pnpm install --frozen-lockfile --registry "$NPM_REGISTRY"
COPY frontend ./frontend
WORKDIR /app/frontend
ARG VITE_RESTART_OIDC_AUTHORITY=http://127.0.0.1:18082/realms/rag-restart
ENV VITE_RESTART_OIDC_AUTHORITY=$VITE_RESTART_OIDC_AUTHORITY
RUN node -e 'const u=new URL(process.env.VITE_RESTART_OIDC_AUTHORITY); if(!["http:","https:"].includes(u.protocol)||!/^\/realms\/[^/]+$/.test(u.pathname)||["rag","master"].includes(u.pathname.split("/").pop()))process.exit(1)' \
    && pnpm build
FROM nginx:1.27-alpine
COPY frontend/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/frontend/dist /usr/share/nginx/html
EXPOSE 80
