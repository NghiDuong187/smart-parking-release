// Build CSS và sao chép icon cục bộ; không phụ thuộc Internet khi chạy dashboard.
const { cpSync, mkdirSync } = require('node:fs');
const { join } = require('node:path');
const { execFileSync } = require('node:child_process');
const root = __dirname;
mkdirSync(join(root, 'assets'), { recursive: true });
const cli = require.resolve('tailwindcss/lib/cli.js', { paths: [root] });
execFileSync(process.execPath, [cli, '-c', 'tailwind.config.cjs', '-i', 'tailwind.input.css', '-o', 'assets/tailwind.css', '--minify'], { cwd: root, stdio: 'inherit' });
const faRoot = join(root, 'node_modules', '@fortawesome', 'fontawesome-free');
cpSync(join(faRoot, 'css', 'all.min.css'), join(root, 'assets', 'fontawesome', 'css', 'all.min.css'), { force: true, recursive: true });
cpSync(join(faRoot, 'webfonts'), join(root, 'assets', 'fontawesome', 'webfonts'), { force: true, recursive: true });
console.log('[DASHBOARD] CSS va icon da duoc build cuc bo.');
