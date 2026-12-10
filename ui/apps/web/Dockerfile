# syntax=docker/dockerfile:1
# RootTrail UI image: the SPA build served by unprivileged nginx on port 8080.
# Build from the repo root (the API client is generated from specs/.../contracts/openapi.yaml):
#   docker build -f ui/apps/web/Dockerfile -t roottrail-ui:local .

FROM node:22.21.1-bookworm-slim AS build
RUN npm install --global pnpm@10.34.9
WORKDIR /src
COPY specs/001-investigate-mvp/contracts/openapi.yaml specs/001-investigate-mvp/contracts/openapi.yaml
COPY ui/package.json ui/pnpm-lock.yaml ui/pnpm-workspace.yaml ui/
COPY ui/apps/web/package.json ui/apps/web/
COPY ui/packages/api-client/package.json ui/packages/api-client/
WORKDIR /src/ui
RUN pnpm install --frozen-lockfile
COPY ui/ /src/ui/
RUN pnpm -r build

FROM nginxinc/nginx-unprivileged:1.27.3-alpine AS runtime
COPY ui/apps/web/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /src/ui/apps/web/dist /usr/share/nginx/html
USER 101
EXPOSE 8080
