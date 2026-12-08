FROM mirror.gcr.io/library/node:26-alpine@sha256:0b8e30cad39525bc7475b098af04fae90f37a981945a51bc129288087ec9129f AS build

# Keep CI/ACR logs focused on real build failures.
ENV NPM_CONFIG_UPDATE_NOTIFIER=false \
	NPM_CONFIG_AUDIT=false \
	NPM_CONFIG_FUND=false \
	NPM_CONFIG_LOGLEVEL=error

WORKDIR /app

COPY package*.json ./
RUN --mount=type=cache,target=/root/.npm \
    npm ci --no-audit --no-fund

COPY . ./
# Plain `docker run` without APP_CONFIG_* env vars sees this default; the real
# deploy path (docker-entrypoint.sh) regenerates the file at container start.
RUN node -e 'const fs=require("fs"); const ts=new Date().toISOString(); const content = `window.__APP_CONFIG__ = { apiBaseUrl: "", uploadBaseUrl: "", spaBaseUrl: "", azureAdTenantId: "", azureAdClientId: "", azureAdApiScope: "", authMode: "entra", buildTimestamp: "${ts}" };`; try{fs.writeFileSync("public/env.js", content)}catch(e){console.error("failed to write public/env.js",e); process.exit(1);} '
RUN npm run build
RUN mkdir -p build/decoder-licenses && \
    cp node_modules/@colorhythm/libraw-wasm/LibRaw/* build/decoder-licenses/ && \
    cp node_modules/@colorhythm/libraw-wasm/LICENSE build/decoder-licenses/JS-LICENSE && \
    cp decoder-source.txt build/decoder-licenses/

FROM mirror.gcr.io/library/nginx:1.31-alpine@sha256:7fc0fb4af7bf006aeb31aea88069976060f8f0a0a86b667126742cc17f4e31ae

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY security-headers.conf /etc/nginx/security-headers.conf
COPY csp.conf /etc/nginx/csp.conf
COPY origin-auth.conf /etc/nginx/origin-auth.conf
COPY docker-entrypoint.sh /docker-entrypoint.d/40-generate-env.sh
RUN chmod +x /docker-entrypoint.d/40-generate-env.sh

COPY --from=build /app/build /usr/share/nginx/html

EXPOSE 80
