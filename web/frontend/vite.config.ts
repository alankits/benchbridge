import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

const apiAddress = `127.0.0.1:${process.env.BENCH_API_PORT || '8000'}`

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    // Loopback unless a host is passed (web/start.sh passes the bench address).
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': { target: `http://${apiAddress}`, changeOrigin: true, timeout: 180000, proxyTimeout: 180000 },
      '/ws': { target: `ws://${apiAddress}`, changeOrigin: true, ws: true, timeout: 180000, proxyTimeout: 180000 },
    },
  },
})
