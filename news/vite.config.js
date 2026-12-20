import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { VitePWA } from 'vite-plugin-pwa'

// FlensInfo PWA build. The app is served by its own nginx container (see
// Dockerfile / nginx.conf) which also mounts data/rss at /rss/, so the
// feeds are fetched same-origin — no CORS setup needed anywhere.
export default defineConfig({
  plugins: [
    vue(),
    VitePWA({
      registerType: 'autoUpdate',
      includeAssets: ['favicon.svg', 'apple-touch-icon.png'],
      manifest: {
        name: 'FlensInfo – Ratsinfos aus Flensburg',
        short_name: 'FlensInfo',
        description:
          'Tages-, Wochen- und Monatsrückblicke aus dem Ratsinformationssystem der Stadt Flensburg – automatisch recherchiert von Flenski.',
        lang: 'de-DE',
        dir: 'ltr',
        start_url: '/',
        scope: '/',
        display: 'standalone',
        orientation: 'portrait',
        background_color: '#f8fafc',
        theme_color: '#1e40af',
        categories: ['news', 'government', 'civic'],
        icons: [
          {
            src: '/icons/icon-192.png',
            sizes: '192x192',
            type: 'image/png',
            purpose: 'any',
          },
          {
            src: '/icons/icon-512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'any',
          },
          {
            src: '/icons/maskable-192.png',
            sizes: '192x192',
            type: 'image/png',
            purpose: 'maskable',
          },
          {
            src: '/icons/maskable-512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'maskable',
          },
        ],
      },
      workbox: {
        globPatterns: ['**/*.{js,css,html,svg,png,woff2}'],
        // Feed URLs must never fall back to the SPA shell: the default
        // navigateFallback (index.html) would otherwise answer /rss/…
        // with the cached app when a feed file is opened as a page
        // (or is missing, a 404). Same for the legal pages (/impressum,
        // /datenschutz): they are static pages outside the SPA — the
        // shell fallback would serve the app instead of the legal text
        // until a manual reload. Navigations to these paths go to the
        // network; only the app's own paths use the shell fallback.
        navigateFallbackDenylist: [/^\/rss\//, /^\/impressum\/?$/, /^\/datenschutz\/?$/],
        // Feed files: network first (fresh digests when online), cached for
        // offline reading (last fetched version) for at most a day.
        runtimeCaching: [
          {
            urlPattern: ({ url }) => url.pathname.startsWith('/rss/'),
            handler: 'NetworkFirst',
            options: {
              cacheName: 'flensnews-feeds',
              cacheableResponse: { statuses: [0, 200] },
              expiration: { maxEntries: 6, maxAgeSeconds: 60 * 60 * 24 },
            },
          },
        ],
        maximumFileSizeToCacheInBytes: 3 * 1024 * 1024,
      },
    }),
  ],
  server: {
    // Optional local dev: the feed files are only served by the nginx
    // container (default dev port 8083), so proxy /rss there.
    proxy: {
      '/rss': 'http://localhost:8083',
    },
  },
})
