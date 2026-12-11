# Stage 1: Build the React application
FROM node:26.14.0-alpine AS build-stage

WORKDIR /app

# npm ci uses package-lock.json for exact, reproducible installs
COPY package*.json ./
RUN npm ci --prefer-offline

# Spotify public client ID — not a secret, safe to bake into the image.
ARG VITE_SPOTIFY_CLIENT_ID
ENV VITE_SPOTIFY_CLIENT_ID=$VITE_SPOTIFY_CLIENT_ID

# Copy source and build.
# VITE_SKIP_DATA_SYNC=1 suppresses the sync:data prebuild hook in Docker;
# data is mounted as a volume at runtime, not baked into the image.
COPY . .
RUN VITE_SKIP_DATA_SYNC=1 npm run build

# Stage 2: Serve with Nginx
FROM nginx:1.31.10-alpine

LABEL org.opencontainers.image.title="dugout-client" \
      org.opencontainers.image.description="Sharks softball dashboard frontend" \
      org.opencontainers.image.source="https://github.com/anchorgroupops/dugout" \
      org.opencontainers.image.vendor="The Sharks"

# Remove default placeholder; our nginx.conf is bind-mounted at runtime
RUN rm -f /etc/nginx/conf.d/default.conf

COPY --from=build-stage /app/dist /usr/share/nginx/html

# Drop root: configure nginx to run as non-root user
RUN addgroup -g 101 -S nginx 2>/dev/null || true && \
    adduser -S -D -H -u 101 -h /var/cache/nginx -s /sbin/nologin -G nginx nginx 2>/dev/null || true && \
    chown -R nginx:nginx /usr/share/nginx/html && \
    chown -R nginx:nginx /var/cache/nginx && \
    chown -R nginx:nginx /var/log/nginx && \
    touch /var/run/nginx.pid && chown nginx:nginx /var/run/nginx.pid

EXPOSE 8080

USER nginx

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD wget --spider -q http://127.0.0.1:8080/ || exit 1

CMD ["nginx", "-g", "daemon off;"]
