import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { VitePWA } from 'vite-plugin-pwa'

// The header string is inlined on purpose: Workbox copies this function into
// the service worker, and a closed-over const would be undefined there.
// Keep it identical to CACHE_HEADER in src/utils/dataFreshness.js.
const markServiceWorkerCache = {
  cachedResponseWillBeUsed: async ({ cachedResponse }) => {
    if (!cachedResponse) return cachedResponse;
    try {
      const headers = new Headers(cachedResponse.headers);
      headers.set('X-Dugout-From-Cache', '1');
      return new Response(cachedResponse.body, {
        status: cachedResponse.status,
        statusText: cachedResponse.statusText,
        headers,
      });
    } catch {
      return cachedResponse;
    }
  },
};

// https://vite.dev/config/
export default defineConfig(({ mode }) => ({
  server: {
    proxy: {
      '/api': 'http://localhost:5000',
    },
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules/react/') || id.includes('node_modules/react-dom/')) return 'vendor';
          if (id.includes('node_modules/lucide-react')) return 'icons';
        },
      },
    },
  },
  plugins: [
    react(),
    VitePWA({
      registerType: 'autoUpdate',
      // Manual registration — we wrap it in main.jsx with stale-SW cleanup
      // and error handling. The auto-injected `script-defer` flavor was
      // racing the page load on slow connections and surfacing as
      // `AbortError: Failed to register a ServiceWorker`.
      injectRegister: null,
      includeAssets: ['favicon.ico', 'apple-touch-icon.png', 'mask-icon.svg'],
      workbox: {
        globPatterns: ['**/*.{js,css,html,ico,png,svg,woff2}'],
        cleanupOutdatedCaches: true,
        clientsClaim: true,
        skipWaiting: true,
        // When a precached JS/CSS chunk fetch fails (404/503 — usually a stale
        // hash served from disk cache after a deploy), fall back to fetching
        // index.html. The page reload in main.jsx will then pull the fresh
        // manifest with the current hashes.
        navigateFallback: '/index.html',
        // Never answer a navigation to an API/data/clip URL with index.html.
        navigateFallbackDenylist: [/^\/api\//, /^\/data\//, /^\/announcer-clips\//, /^\/audio\//],
        runtimeCaching: [
          {
            // JS/CSS chunks: NetworkFirst with 3s timeout. If network responds
            // (even with 404), we trust it over our cached copy. This prevents
            // the SW from serving a stale hash that the server has already
            // garbage-collected, which causes 503/404 cascades on deploy.
            urlPattern: ({ url, request }) =>
              (request.destination === 'script' || request.destination === 'style') &&
              /\/assets\/.+\.(js|css)$/.test(url.pathname),
            handler: 'NetworkFirst',
            options: {
              cacheName: 'js-chunks',
              networkTimeoutSeconds: 3,
              expiration: { maxEntries: 200, maxAgeSeconds: 7 * 24 * 60 * 60 },
              cacheableResponse: { statuses: [0, 200] },
            },
          },
          {
            // Cache static assets (fonts, images) with CacheFirst strategy
            urlPattern: ({ request }) => request.destination === 'image' || request.destination === 'font',
            handler: 'CacheFirst',
            options: {
              cacheName: 'static-assets',
              expiration: {
                maxEntries: 50,
                maxAgeSeconds: 30 * 24 * 60 * 60, // 30 Days
              },
            },
          },
          {
            // Cache announcer TTS clips with CacheFirst (1-year immutable after render)
            urlPattern: ({ url }) => url.pathname.startsWith('/announcer-clips/'),
            handler: 'CacheFirst',
            options: {
              cacheName: 'announcer-clips',
              expiration: {
                maxEntries: 300,
                maxAgeSeconds: 365 * 24 * 60 * 60,
              },
              cacheableResponse: { statuses: [0, 200] },
            },
          },
          {
            // Walk-up music hooks and soundboard effects — CacheFirst because
            // the files are immutable (song slug / random suffix / versioned
            // built-in in the URL). Keeps them instant when field Wi-Fi drops.
            urlPattern: ({ url }) =>
              url.pathname.startsWith('/audio/music/') ||
              url.pathname.startsWith('/audio/walkup/') ||
              url.pathname.startsWith('/audio/soundboard/'),
            handler: 'CacheFirst',
            options: {
              cacheName: 'walkup-music',
              expiration: {
                maxEntries: 200,
                maxAgeSeconds: 365 * 24 * 60 * 60,
              },
              cacheableResponse: { statuses: [0, 200, 206] },
              rangeRequests: true,
            },
          },
          {
            // Cache API data (GameChanger stats, SWOT, lineups) with NetworkFirst strategy.
            // /api/health and /api/sync/status stay uncached so a saved copy
            // cannot report the pipeline as current.
            urlPattern: ({ url }) =>
              url.pathname !== '/api/health' &&
              url.pathname !== '/api/sync/status' &&
              (url.pathname.startsWith('/api/') || url.pathname.endsWith('.json')),
            handler: 'NetworkFirst',
            options: {
              cacheName: 'api-data',
              networkTimeoutSeconds: 5,
              expiration: {
                maxEntries: 100,
                maxAgeSeconds: 24 * 60 * 60, // 24 Hours
              },
              cacheableResponse: {
                statuses: [0, 200],
              },
              plugins: [markServiceWorkerCache],
            },
          },
        ],
      },
      manifest: {
        name: 'The Sharks - Softball Dashboard',
        short_name: 'Sharks',
        description: 'Strategy & Training Aid for The Sharks (PCLL)',
        theme_color: '#046568',
        background_color: '#060d1c',
        display: 'standalone',
        display_override: ['standalone', 'minimal-ui'],
        // Was 'portrait', which locked the installed PWA upright and made the
        // whole landscape-mobile layout (the `orientation: landscape` block in
        // index.css and every `isLandscape` prop) unreachable once the app was
        // added to a home screen. 'any' lets a coach turn the phone sideways
        // for the two-column box score.
        orientation: 'any',
        // A stable id keeps the installed app identified across start_url
        // changes rather than installing a second copy.
        id: '/',
        scope: '/',
        start_url: '/',
        icons: [
          {
            src: 'pwa-192x192.png',
            sizes: '192x192',
            type: 'image/png'
          },
          {
            src: 'pwa-512x512.png',
            sizes: '512x512',
            type: 'image/png'
          },
          {
            src: 'pwa-512x512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'any maskable'
          }
        ]
      },
      devOptions: {
        enabled: mode !== 'production'
      }
    })
  ],
}))
