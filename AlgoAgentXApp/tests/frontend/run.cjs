/**
 * Minimal frontend test runner (no extra dependencies): transpiles .ts/.tsx with sucrase,
 * resolves the "@/..." path alias, then runs the node:test files in this folder.
 *
 *   npm run test:frontend
 */
const fs = require("fs");
const path = require("path");
const Module = require("module");
const { transform } = require("sucrase");

const ROOT = path.resolve(__dirname, "..", "..");

for (const ext of [".ts", ".tsx"]) {
  require.extensions[ext] = (module, filename) => {
    const source = fs.readFileSync(filename, "utf8");
    const { code } = transform(source, {
      transforms: ["typescript", "jsx", "imports"],
      jsxRuntime: "automatic",
      production: true,
      filePath: filename,
    });
    module._compile(code, filename);
  };
}

const originalResolve = Module._resolveFilename;
Module._resolveFilename = function resolve(request, parent, ...rest) {
  if (request.startsWith("@/")) request = path.join(ROOT, request.slice(2));
  return originalResolve.call(this, request, parent, ...rest);
};

// Browser globals some modules touch at import time.
globalThis.window = globalThis.window || undefined;

const files = fs.readdirSync(__dirname).filter((name) => /\.test\.(ts|tsx)$/.test(name));
for (const file of files) require(path.join(__dirname, file));
