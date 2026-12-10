FROM node:24-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY server.mjs vlyntro-start.mjs ./
# The checkout's file modes follow the builder's umask (0077 on the Mac worker); the node user must read the server.
RUN npm run build --if-present && npm prune --omit=dev --no-audit --no-fund && chmod -R a+rX,go-w /app

FROM node:24-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f
WORKDIR /app
ENV NODE_ENV=production HOST=0.0.0.0 PORT=3000
COPY --from=build --chown=root:root /app ./
USER node
EXPOSE 3000
CMD ["node", "vlyntro-start.mjs"]
