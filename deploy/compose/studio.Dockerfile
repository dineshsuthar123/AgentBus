FROM node:22-alpine AS build
WORKDIR /build/studio
COPY studio/package.json studio/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY studio ./
COPY extensions/vscode/src/generated/protocol.ts /build/extensions/vscode/src/generated/protocol.ts
RUN npm run build:enterprise

FROM nginx:1.28-alpine
COPY deploy/compose/nginx.conf /etc/nginx/nginx.conf
COPY --from=build /build/studio/dist/enterprise /usr/share/nginx/html/enterprise/
USER 101:101
ENTRYPOINT ["nginx"]
CMD ["-g", "daemon off;"]
