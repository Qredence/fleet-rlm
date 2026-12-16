import { defineConfig } from '@playwright/test'

// Runs against a live development stack: `make dev-backend` with projects enabled and
// `make dev-frontend`. Set FLEET_E2E_URL to use another frontend address.
export default defineConfig({
  testDir: 'e2e',
  fullyParallel: false,
  workers: 1,
  timeout: 60_000,
  reporter: 'list',
  use: {
    baseURL: process.env.FLEET_E2E_URL ?? 'http://localhost:5173',
    channel: process.env.FLEET_E2E_CHANNEL,
    trace: 'off',
  },
})
