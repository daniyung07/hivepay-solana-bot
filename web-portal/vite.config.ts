import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

function runtimeEnvDevPlugin() {
  return {
    name: 'solabort-dev-env-config',
    configureServer(server: {
      middlewares: {
        use: (
          path: string,
          handler: (
            req: unknown,
            res: { setHeader: (k: string, v: string) => void; end: (b: string) => void }
          ) => void
        ) => void;
      };
    }) {
      server.middlewares.use('/env-config.js', (_req, res) => {
        res.setHeader('Content-Type', 'application/javascript; charset=utf-8');
        res.end('window.__SOLABORT_ENV__ = window.__HIVEPAY_ENV__ = {};');
      });
    },
  };
}

export default defineConfig({
  plugins: [react(), tailwindcss(), runtimeEnvDevPlugin()],
  server: {
    host: '0.0.0.0',
    port: 5173,
    proxy: {
      '/api': {
        target: process.env.VITE_BOT_API_URL || 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
});
