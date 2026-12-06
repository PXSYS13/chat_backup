import { copyFileSync, existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = dirname(fileURLToPath(import.meta.url))
const frontendDir = resolve(__dirname, '..')
const distDir = resolve(frontendDir, 'dist')
const repoRoot = resolve(frontendDir, '..')

const staticDir = resolve(repoRoot, 'chatbk', 'web', 'static')
const templatesDir = resolve(repoRoot, 'chatbk', 'web', 'templates')

const distJs = resolve(distDir, 'app.js')
const distCss = resolve(distDir, 'app.css')

if (!existsSync(distJs)) {
  console.error(`[sync-to-chatbk] Missing built JS bundle: ${distJs}`)
  process.exit(1)
}
if (!existsSync(distCss)) {
  console.error(`[sync-to-chatbk] Missing built CSS bundle: ${distCss}`)
  process.exit(1)
}

mkdirSync(staticDir, { recursive: true })
mkdirSync(templatesDir, { recursive: true })

const targetJs = resolve(staticDir, 'app.js')
const targetCss = resolve(staticDir, 'app.css')
const targetHtml = resolve(templatesDir, 'index.html')

copyFileSync(distJs, targetJs)
copyFileSync(distCss, targetCss)

// Pure inline SVG favicon in Porcelain & Graphite burgundy palette (ZERO external requests)
const faviconSvg =
  "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='16' fill='%237a2e3b'/%3E%3Cpath d='M16 20c0-3.3 2.7-6 6-6h20c3.3 0 6 2.7 6 6v16c0 3.3-2.7 6-6 6H28l-9 7v-7h-1c-1.1 0-2-.9-2-2V20z' fill='%23f7f7f5'/%3E%3Ccircle cx='25' cy='28' r='2.6' fill='%237a2e3b'/%3E%3Ccircle cx='32' cy='28' r='2.6' fill='%237a2e3b'/%3E%3Ccircle cx='39' cy='28' r='2.6' fill='%237a2e3b'/%3E%3C/svg%3E"

const indexHtml = `<!DOCTYPE html>
<html lang="ru" data-theme="light">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Чат БК — локальный архив переписок</title>
  <link rel="icon" type="image/svg+xml" href="${faviconSvg}">
  <link rel="stylesheet" href="/static/app.css">
  <script>
    (function () {
      try {
        var saved = localStorage.getItem('chatbk_theme');
        var prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
        var theme = saved === 'dark' || saved === 'light' ? saved : (prefersDark ? 'dark' : 'light');
        document.documentElement.setAttribute('data-theme', theme);
        if (theme === 'dark') document.documentElement.classList.add('dark');
      } catch (e) {}
    })();
  </script>
</head>
<body>
  <div id="root"></div>
  <script type="module" src="/static/app.js"></script>
</body>
</html>
`

writeFileSync(targetHtml, indexHtml, 'utf-8')

// Strict offline audit on built outputs
for (const [label, filePath] of [
  ['index.html', targetHtml],
  ['app.css', targetCss],
  ['app.js', targetJs],
]) {
  const text = readFileSync(filePath, 'utf-8')
  if (/fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.magicpatterns\.com|unsplash\.com/i.test(text)) {
    console.error(`[sync-to-chatbk] PRIVACY VIOLATION: external font/CDN URL found in ${label}!`)
    process.exit(1)
  }
}

const jsSize = (readFileSync(targetJs).byteLength / 1024).toFixed(1)
const cssSize = (readFileSync(targetCss).byteLength / 1024).toFixed(1)
console.log(`[sync-to-chatbk] Synced index.html, app.css (${cssSize} KB), app.js (${jsSize} KB)`)
