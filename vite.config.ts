import { fileURLToPath } from 'node:url';
import preact from '@preact/preset-vite';
import { defineConfig, type ProxyOptions } from 'vite';

// `npm run build` writes the GUI where credit-studio serves it from (credit-mcp's package data, DESIGN §8).
const outDir = fileURLToPath(new URL('../credit-mcp/src/credit_mcp/faces/static/gui', import.meta.url));

// `npm run dev` proxies the API to a studio: dev/fake_studio.py by default, or a real one with
// CREDIT_STUDIO_URL=http://127.0.0.1:8765. Log in through the proxy (http://localhost:5173/login?t=...) so the
// session cookie belongs to the dev origin.
const studio = process.env.CREDIT_STUDIO_URL ?? 'http://127.0.0.1:8766';

function toStudio(): ProxyOptions {
  return {
    target: studio,
    changeOrigin: true, // the studio accepts only its own Host
    configure: (proxy) => {
      // ...and only its own Origin: present the dev page as the studio's.
      proxy.on('proxyReq', (req) => {
        if (req.getHeader('origin')) req.setHeader('origin', studio);
      });
    },
  };
}

export default defineConfig({
  plugins: [preact()],
  build: {
    outDir,
    emptyOutDir: true,
    target: 'es2022',
    // The studio sends `default-src 'self'` (DESIGN §6): no data: URLs for fonts, no inline polyfill script.
    assetsInlineLimit: 0,
    modulePreload: { polyfill: false },
    sourcemap: false,
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: { '/api': toStudio(), '/events': toStudio(), '/login': toStudio() },
  },
});
