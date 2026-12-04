import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: [
      {
        find: 'jszip',
        replacement: 'jszip/dist/jszip.min.js',
      },
    ],
  },
  build: {
    outDir: 'build',
    emptyOutDir: true,
    // Increase chunk warning threshold (KB) and add manual chunking
    chunkSizeWarningLimit: 1000,
    rollupOptions: {
      output: {
        manualChunks(id: string) {
          if (id.includes('node_modules')) {
            if (id.includes('react') || id.includes('react-dom') || id.includes('@remix-run') || id.includes('@reduxjs')) {
              return 'vendor.react';
            }
            if (id.includes('lodash')) {
              return 'vendor.lodash';
            }
            if (id.includes('chart.js') || id.includes('d3')) {
              return 'vendor.charts';
            }
            return 'vendor';
          }
        },
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: './src/test/setup.ts',
    isolate: true,
    // Disable worker threads to avoid fork/worker timeouts in constrained CI/dev environments
    threads: false,
    // Increase default test timeout (ms) to allow slower startup in CI
    testTimeout: 120000,
  },
  server: {
    port: 3000,
  },
});
