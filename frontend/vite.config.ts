import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  build: {
    // Clients open the website on old phones too: write JavaScript and CSS they understand
    // (iOS 11+, Chrome / Android 61+, Firefox 60+, Edge 79+). src/compat.ts adds the rest.
    target: ['es2015', 'chrome61', 'safari11', 'ios11', 'firefox60', 'edge79'],
    cssTarget: ['chrome61', 'safari11', 'ios11', 'firefox60', 'edge79'],
  },
  server: {
    port: 5173,
    host: '127.0.0.1',
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
        ws: true,
      },
    },
  },
})
