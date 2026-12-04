FROM node:24-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY index.html vite.config.js ./
COPY src ./src
RUN npm run build

FROM node:24-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f
WORKDIR /app
ENV NODE_ENV=production PORT=8080 STATIC_ROOT=/app/dist
# The checkout's file modes follow the builder's umask (0077 on the Mac worker); the node user must read the server.
COPY --chown=root:root --chmod=0444 serve.mjs ./
COPY --from=build --chown=root:root /app/dist ./dist
USER node
EXPOSE 8080
CMD ["node", "serve.mjs"]
