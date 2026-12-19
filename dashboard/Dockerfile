# Base images are pinned by digest; Dependabot (docker) proposes new digests.
FROM node:22-alpine@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a AS build
WORKDIR /app
ARG VITE_API_BASE_URL=http://127.0.0.1:8847
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
# npm ci installs exactly what package-lock.json lists, with its integrity hashes.
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

FROM node:22-alpine@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a
WORKDIR /app
# The static file server is pinned in serve/package-lock.json too.
COPY serve/package.json serve/package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force
COPY --from=build /app/dist ./dist
# Fingerprinted files under assets/ never change, so browsers keep them for a year; pages are re-checked.
COPY serve/serve.json ./serve.json
EXPOSE 3847
CMD ["node_modules/.bin/serve", "-s", "dist", "-l", "3847", "--config", "/app/serve.json"]
