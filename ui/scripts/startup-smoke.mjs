import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToString } from 'react-dom/server'
import { createServer } from 'vite'

const server = await createServer({
  configFile: 'vite.config.ts',
  server: { middlewareMode: true, watch: null },
  appType: 'custom',
})
try {
  const { default: App } = await server.ssrLoadModule('/src/App.tsx')
  const html = renderToString(createElement(App))
  assert.match(html, /Обезличивание файлов/)
  assert.match(html, /Находки появятся здесь/)
  assert.match(html, /Добавить файлы/)
  assert.doesNotMatch(html, /Не удалось запустить интерфейс/)
  console.log('PASS: App renders the empty initial session.')
} finally {
  await server.close()
}
