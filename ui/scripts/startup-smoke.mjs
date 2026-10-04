import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { createElement } from 'react'
import { renderToString } from 'react-dom/server'
import { createServer } from 'vite'

const server = await createServer({
  configFile: 'vite.config.ts',
  optimizeDeps: { noDiscovery: true, include: [] },
  server: { middlewareMode: true, watch: null },
  appType: 'custom',
})
try {
  const {
    default: App, DocumentText, FindingCard, ReviewBatchAction, decideForExactValue,
    hideUnreviewedFindings, structuredView,
  } = await server.ssrLoadModule('/src/App.tsx')
  const { buildReplacementLabels } = await server.ssrLoadModule('/src/replacementLabels.ts')
  const { makeManualFinding, manualFindingId, surfaceForOffsets, validateManualRange } = await server.ssrLoadModule('/src/manualSelection.ts')
  const html = renderToString(createElement(App))
  const styles = await readFile(new URL('../src/styles.css', import.meta.url), 'utf8')
  const motionStyles = await readFile(new URL('../src/motion.css', import.meta.url), 'utf8')
  const { initializeMotionPreference } = await server.ssrLoadModule('/src/motionPreferences.ts')
  assert.doesNotThrow(() => initializeMotionPreference(), 'Motion initialization is safe without a browser')
  const appSource = await readFile(new URL('../src/App.tsx', import.meta.url), 'utf8')
  assert.match(html, /Обезличивание файлов/)
  assert.match(html, /ЛОКАЛЬНОЕ РАБОЧЕЕ ПРОСТРАНСТВО/)
  assert.match(html, /class="app-shell app-shell-empty"/)
  assert.match(html, /<button type="button" class="brand brand-home" aria-label="На главную страницу" title="Главная">/)
  assert.match(html, /class="prism-stage"/)
  assert.match(html, /class="format-chips"/)
  assert.match(html, /class="home-actions"/)
  assert.doesNotMatch(html, /Находки появятся здесь/)
  assert.match(html, /Выбрать файлы/)
  assert.match(html, /src="\/neitra-mark\.svg"/)
  assert.match(html, /class="motion-scene"[^>]*aria-hidden="true"/)
  assert.match(html, /Интерфейс 0\.2\.1/)
  assert.match(motionStyles, /prefers-reduced-motion/)
  assert.match(motionStyles, /data-motion="off"/)
  assert.match(motionStyles, /data-motion="minimal"/)
  assert.match(html, /PNG · JPEG/)
  assert.match(appSource, /Скрыть выделенное/)
  assert.match(html, /aria-label="Включить тёмную тему"/)
  assert.match(styles, /:root\[data-theme="dark"\] \.drop-area/)
  assert.match(styles, /--button-start:#9167ed/)
  assert.match(styles, /\.app-shell-empty,\.app-shell-secondary\{grid-template-columns:164px minmax\(0,1fr\)\}/)
  assert.match(styles, /@media\(max-width:1100px\)/)
  assert.match(styles, /\.nav-chevron\{display:none/)
  assert.match(styles, /\.findings-scroll\{min-height:240px;max-height:500px;flex:none\}/)
  assert.match(styles, /@media\(max-width:620px\)/)
  assert.match(styles, /prefers-reduced-motion:reduce/)
  assert.match(styles, /\.brand-home:focus-visible/)
  assert.match(styles, /\.home-actions\{display:flex;align-items:center;flex-wrap:wrap;gap:10px\}/)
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
  const resultV4 = {
    ...result, v: 4,
    document: { ...result.document, coverage: 'complete', export_allowed: true, block_codes: [] },
    declared_losses: ['pdf-raster-pages.v1'], warnings: ['OCR может ошибаться.'],
  }
  assert.equal(structuredView(resultV4).findings[0].location, '/1')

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
  const keyboardTextHtml = renderToString(createElement(DocumentText, {
    text: 'keyboard selection', findings: [], decisions: {}, view: 'before', selectionEnabled: true,
  }))
  assert.match(keyboardTextHtml, /tabindex="0"/)
  assert.match(keyboardTextHtml, /Shift\+ArrowLeft/)
  const cardHtml = renderToString(createElement(FindingCard, {
    finding, onDecision: () => {}, onShow: () => {}, active: true, previewAvailable: true,
  }))
  assert.match(cardHtml, /id="active-finding-card"[^>]*aria-current="true"[^>]*is-active/)

  const candidate = (id, value, category = 'inn') => ({
    id, category, start: 0, end: value.length, value, context: value,
    confidence: 'possible', origin: 'visible_text', reason: 'synthetic',
  })
  const manyPending = Array.from({ length: 139 }, (_, index) => candidate(`bulk-${index}`, `value-${index}`))
  const emptyChoices = {}
  const allPendingPlan = hideUnreviewedFindings(manyPending, emptyChoices)
  assert.equal(allPendingPlan.pendingCount, 139)
  assert.equal(allPendingPlan.redactedCount, 139)
  assert.equal(allPendingPlan.inheritedKeepCount, 0)
  assert.equal(allPendingPlan.unresolvedCount, 0)
  assert.equal(Object.keys(allPendingPlan.decisions).length, 139)
  assert.deepEqual(emptyChoices, {})
  assert.equal(Object.keys(allPendingPlan.decisions).every(id => allPendingPlan.decisions[id] === 'redact'), true)

  const pendingKeep = candidate('pending-keep', 'same-private-value')
  const priorKeep = candidate('prior-keep', 'same-private-value')
  const priorRedact = candidate('prior-redact', 'redact-value')
  const pendingRedact = candidate('pending-redact', 'redact-value')
  const standalone = candidate('standalone', 'new-value')
  const priorChoices = { 'prior-keep': 'keep', 'prior-redact': 'redact' }
  const priorChoicesCopy = { ...priorChoices }
  const preservedPlan = hideUnreviewedFindings(
    [pendingKeep, priorKeep, priorRedact, pendingRedact, standalone], priorChoices,
  )
  assert.deepEqual(preservedPlan.decisions, {
    'prior-keep': 'keep', 'pending-keep': 'keep',
    'prior-redact': 'redact', 'pending-redact': 'redact', standalone: 'redact',
  })
  assert.equal(preservedPlan.inheritedKeepCount, 1)
  assert.equal(preservedPlan.redactedCount, 2)
  assert.equal(preservedPlan.unresolvedCount, 0)
  assert.deepEqual(priorChoices, priorChoicesCopy)

  const emptyPlan = hideUnreviewedFindings([], {})
  assert.deepEqual(emptyPlan, {
    decisions: {}, pendingCount: 0, redactedCount: 0, inheritedKeepCount: 0, unresolvedCount: 0,
  })
  const conflicting = [candidate('old-keep', 'conflict'), candidate('old-redact', 'conflict'), candidate('still-pending', 'conflict')]
  const conflictingChoices = { 'old-keep': 'keep', 'old-redact': 'redact' }
  const conflictPlan = hideUnreviewedFindings(conflicting, conflictingChoices)
  assert.equal(conflictPlan.unresolvedCount, 1)
  assert.equal(conflictPlan.decisions['still-pending'], undefined)
  assert.deepEqual(conflictingChoices, { 'old-keep': 'keep', 'old-redact': 'redact' })

  const exactRepeats = [candidate('same-a', 'exact value'), candidate('same-b', 'exact value', 'person'), candidate('similar', 'exact value ')]
  const originalExactChoices = { similar: 'keep' }
  const repeatedChoices = decideForExactValue(exactRepeats, originalExactChoices, 'same-a', 'redact')
  assert.deepEqual(repeatedChoices, { similar: 'keep', 'same-a': 'redact', 'same-b': 'redact' })
  assert.deepEqual(originalExactChoices, { similar: 'keep' })
  assert.deepEqual(decideForExactValue(exactRepeats, originalExactChoices, 'missing', 'keep'), originalExactChoices)

  const surface = { id: 'surface:0', location: '/0', text: '😀 alice alice', base: 0 }
  const firstManualRange = { surface_id: surface.id, start: 2, end: 7 }
  const secondManualRange = { surface_id: surface.id, start: 8, end: 13 }
  const firstManual = makeManualFinding({ range: firstManualRange, globalStart: 2, globalEnd: 7, surface })
  const secondManual = makeManualFinding({ range: secondManualRange, globalStart: 8, globalEnd: 13, surface })
  assert.equal(firstManual.id, 'manual:surface:0:2:7')
  assert.equal(firstManual.value, 'alice')
  assert.equal(firstManual.category, 'document')
  assert.equal(firstManual.start, 2)
  assert.equal(manualFindingId(secondManualRange), secondManual.id)
  assert.equal(validateManualRange(firstManualRange, [surface], [], []), null)
  assert.match(validateManualRange({ surface_id: surface.id, start: 1, end: 2 }, [surface], [], []) ?? '', /только пробелы/)
  assert.match(validateManualRange({ surface_id: surface.id, start: 2, end: 5 }, [surface], [candidate('auto-overlap', 'alice', 'inn')], []) ?? '', /пересекает/)
  assert.match(validateManualRange(firstManualRange, [surface], [], Array.from({ length: 1000 }, () => ({ surface_id: surface.id, start: 8, end: 9 }))) ?? '', /не более 1000/)
  assert.equal(surfaceForOffsets(0, 2, [surface])?.id, surface.id)
  assert.equal(surfaceForOffsets(1, 4, [
    { id: 'left', location: '/0', text: 'ab', base: 0 },
    { id: 'right', location: '/1', text: 'cd', base: 3 },
  ]), null)
  const manualChoice = decideForExactValue([firstManual, secondManual, candidate('auto-alice', 'alice')], {}, firstManual.id, 'keep')
  assert.deepEqual(manualChoice, { [firstManual.id]: 'keep' })
  const separateManualBatch = hideUnreviewedFindings(
    [firstManual, secondManual], { [firstManual.id]: 'keep' },
  )
  assert.deepEqual(separateManualBatch.decisions, { [firstManual.id]: 'keep', [secondManual.id]: 'redact' })
  assert.equal(separateManualBatch.inheritedKeepCount, 0)

  const labelsInAnalysisOrder = [
    candidate('email-kept-first', 'alice@example.invalid', 'email'),
    candidate('email-exact-repeat', 'alice@example.invalid', 'email'),
    candidate('emoji-label', 'alice@example.invalid', 'email'),
    candidate('email-next', 'other@example.invalid', 'email'),
    candidate('phone-after-collision', '+70000000000', 'phone'),
    candidate('inn-independent-counter', '1234567894', 'inn'),
  ]
  const labelPlan = buildReplacementLabels(labelsInAnalysisOrder, [
    'Original surface with a reserved [ПОЧТА 1]',
    'Separate DOCX/XML surface with [ТЕЛЕФОН 1]',
  ])
  assert.equal(labelPlan.get('email-kept-first'), '[ПОЧТА 2]')
  assert.equal(labelPlan.get('email-exact-repeat'), '[ПОЧТА 2]')
  assert.equal(labelPlan.get('email-next'), '[ПОЧТА 3]')
  assert.equal(labelPlan.get('phone-after-collision'), '[ТЕЛЕФОН 2]')
  assert.equal(labelPlan.get('inn-independent-counter'), '[ИНН 1]')

  const emojiFinding = { ...candidate('emoji-label', 'alice@example.invalid', 'email'), start: 2, end: 23 }
  const labelPreviewHtml = renderToString(createElement(DocumentText, {
    text: '😀 alice@example.invalid', findings: [emojiFinding], decisions: { 'emoji-label': 'redact' },
    view: 'after', replacementMode: 'labels.v1', replacementLabels: labelPlan,
  }))
  assert.match(labelPreviewHtml, /😀 <mark[^>]*>\[ПОЧТА 2\]<\/mark>/)
  const keptPreviewHtml = renderToString(createElement(DocumentText, {
    text: '😀 alice@example.invalid', findings: [emojiFinding], decisions: { 'emoji-label': 'keep' },
    view: 'after', replacementMode: 'labels.v1', replacementLabels: labelPlan,
  }))
  assert.match(keptPreviewHtml, /😀 <mark[^>]*>alice@example\.invalid<\/mark>/)
  const maskPreviewHtml = renderToString(createElement(DocumentText, {
    text: '😀 alice@example.invalid', findings: [emojiFinding], decisions: { 'emoji-label': 'redact' },
    view: 'after', replacementMode: 'mask', replacementLabels: labelPlan,
  }))
  assert.match(maskPreviewHtml, /😀 <mark[^>]*>\[СКРЫТО\]<\/mark>/)
  const manualMarkHtml = renderToString(createElement(DocumentText, {
    text: '😀 alice@example.invalid', findings: [{ ...emojiFinding, reason: 'manual.selection.v1' }],
    decisions: { 'emoji-label': 'redact' }, view: 'before',
  }))
  assert.match(manualMarkHtml, /mark-manual[^>]*>/)

  const disabledBatchHtml = renderToString(createElement(ReviewBatchAction, {
    ready: false, plan: allPendingPlan, onApply: () => {},
  }))
  assert.match(disabledBatchHtml, /disabled/)
  assert.match(disabledBatchHtml, /Для всего текущего файла, включая другие страницы/)
  const readyBatchHtml = renderToString(createElement(ReviewBatchAction, {
    ready: true, plan: allPendingPlan, onApply: () => {},
  }))
  assert.doesNotMatch(readyBatchHtml, /<button[^>]*disabled/)
  assert.match(readyBatchHtml, /Скрыть все оставшиеся <span>139<\/span>/)
  const emptyBatchHtml = renderToString(createElement(ReviewBatchAction, {
    ready: true, plan: emptyPlan, onApply: () => {},
  }))
  assert.match(emptyBatchHtml, /<button[^>]*disabled/)
  const repeatedCardHtml = renderToString(createElement(FindingCard, {
    finding: exactRepeats[0], repeatCount: 2, onDecision: () => {}, onShow: () => {},
    active: false, previewAvailable: false,
  }))
  assert.match(repeatedCardHtml, /Выбор применится ко всем таким совпадениям/)

  console.log('PASS: App renders the empty initial session.')
  console.log('PASS: structured preview preserves Unicode offsets and rejects inconsistent surfaces.')
  console.log('PASS: active findings are highlighted and announced in the text and review list.')
  console.log('PASS: batch review handles all 139 findings, preserves choices, and leaves conflicting legacy groups pending.')
  console.log('PASS: individual choices apply to exact repeated values and the batch action is scoped and disabled correctly.')
  console.log('PASS: stable labels use analysis order, exact repeats, category counters, cross-surface collision skips, and Unicode-safe previews.')
} finally {
  await server.close()
}
