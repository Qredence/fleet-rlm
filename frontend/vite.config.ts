import { fileURLToPath } from 'node:url'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { configDefaults, defineConfig } from 'vitest/config'

const backend = 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [react(), tailwindcss()],
  // Browser specs in e2e/ run with `pnpm e2e` against a live stack.
  test: { exclude: [...configDefaults.exclude, 'e2e/**'] },
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
  },
  // The backend serves this folder, and its package includes it.
  build: { outDir: '../backend/web', emptyOutDir: true },
  server: {
    // Also check files that plugins load, not only direct requests.
    fs: { strict: 'extended' },
    proxy: {
      '/api': {
        target: backend,
        configure(proxy) {
          proxy.on('proxyRes', (response) => {
            if (response.headers['content-type']?.startsWith('text/event-stream')) {
              // Vite pipes the response as it arrives. Preserve this for upstream proxies.
              response.headers['x-accel-buffering'] = 'no'
            }
          })
        },
      },
      '/auth-config': backend,
      '/healthz': backend,
      '/readyz': backend,
    },
  },
})
