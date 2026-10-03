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
  const { default: App, DocumentText, FindingCard, structuredView } = await server.ssrLoadModule('/src/App.tsx')
  const html = renderToString(createElement(App))
  assert.match(html, /Обезличивание файлов/)
  assert.match(html, /Находки появятся здесь/)
  assert.match(html, /Добавить файлы/)
  assert.match(html, /src="\.\/neitra-logo\.svg"/)
  assert.doesNotMatch(html, /Не удалось запустить интерфейс/)
  const result = {
    v: 3, ok: true,
    document: { sha256: 'a'.repeat(64), size: 50, profile: 'json.tree.v1', coverage: 'complete', export_allowed: true },
    preview: '😀\nalice@example.invalid',
    surfaces: [{ id: 's0', location: '/0', text: '😀' }, { id: 's1', location: '/1', text: 'alice@example.invalid' }],
    manifest_digest: 'b'.repeat(64),
    findings: [{ id: 'f1', category: 'email', start: 2, end: 23, value: 'alice@example.invalid',
      context: 'alice@example.invalid', confidence: 'possible', origin: 'visible_text', reason: 'synthetic',
      surface_id: 's1', local_start: 0, local_end: 21 }],
  }
  assert.equal(structuredView(result).findings[0].location, '/1')
  assert.throws(() => structuredView({ ...result, preview: 'wrong' }))
  assert.throws(() => structuredView({ ...result, findings: [{ ...result.findings[0], start: 3 }] }))
  assert.throws(() => structuredView({ ...result, surfaces: [result.surfaces[0], result.surfaces[0]] }))

  const finding = {
    id: 'f-highlight', category: 'inn', start: 4, end: 14,
    value: '1234567894', context: 'ИНН: 1234567894', confidence: 'possible',
    origin: 'visible_text', reason: 'synthetic',
  }
  const textHtml = renderToString(createElement(DocumentText, {
    text: 'ИНН: 1234567894', findings: [finding], decisions: {}, view: 'before',
    activeFindingId: finding.id,
  }))
  assert.match(textHtml, /class="text-mark mark-active mark-pending"/)
  assert.match(textHtml, /id="active-document-hit"[^>]*aria-current="true"/)
  const cardHtml = renderToString(createElement(FindingCard, {
    finding, onDecision: () => {}, onShow: () => {}, active: true, previewAvailable: true,
  }))
  assert.match(cardHtml, /id="active-finding-card"[^>]*aria-current="true"[^>]*is-active/)
  console.log('PASS: App renders the empty initial session.')
  console.log('PASS: structured preview preserves Unicode offsets and rejects inconsistent surfaces.')
  console.log('PASS: active findings are highlighted and announced in the text and review list.')
} finally {
  await server.close()
}
