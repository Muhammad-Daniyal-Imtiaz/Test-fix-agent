import { defineConfig } from 'vitest/config';
import { transformWithEsbuild } from 'vite';
import path from 'node:path';

function jsxInJs() {
  return {
    name: 'jsx-in-js',
    enforce: 'pre',
    async transform(code, id) {
      if (id.includes('/node_modules/') || !/\.m?js(?:\?|$)/.test(id) || !code.includes('<')) {
        return null;
      }
      const result = await transformWithEsbuild(code, id, {
        loader: 'jsx',
        jsx: 'automatic',
        sourcemap: true,
      });
      return { code: result.code, map: result.map };
    },
  };
}

export default defineConfig({
  plugins: [jsxInJs()],
  esbuild: { jsx: 'automatic' },
  resolve: { alias: {"@": path.resolve(process.cwd(), "src"), "~": path.resolve(process.cwd(), "src")} },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./test/setup.js'],
    exclude: ['**/node_modules/**', '**/.next/**', '**/e2e/**'],
  },
});
