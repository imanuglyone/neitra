import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react'
import {
  AlertCircle, ArrowLeft, ArrowRight, Check, CheckCircle2, ChevronDown, ChevronRight,
  CircleHelp, Clock3, FileCheck2, FilePlus2, FileText, FolderOpen, Info, ListFilter,
  LockKeyhole, Moon, Plus, Redo2, Search, Settings2, ShieldCheck, Sun, Trash2, Undo2, X,
} from 'lucide-react'
import { categoryNames, type AnalyzeResult, type AnalyzeV2, type AnalyzeStructured, type Category, type Decision, type FileEntry, type Finding, type ReplacementMode } from './types'
import { buildReplacementLabels } from './replacementLabels'
import { chooseFiles, chooseOutputDirectory, confirmDocxLoss, demoAnalyze, desktop, engineRequest, readPreview, readVerifiedOutput } from './transport'

type Page = 'home' | 'work' | 'history' | 'settings' | 'help'
type Filter = 'all' | 'possible' | 'certain' | 'unreviewed'
type CategoryFilter = Category | 'all'
type View = 'before' | 'after' | 'result'
type Theme = 'light' | 'dark'
type TextSize = 'comfortable' | 'large' | 'largest'
const PREVIEW_LIMIT = 1024 * 1024
const FINDINGS_PER_PAGE = 50
const MAX_DECISION_HISTORY = 50

type DecisionSnapshot = Record<string, Decision>
interface DecisionHistory {
  past: DecisionSnapshot[]
  future: DecisionSnapshot[]
}

function sameDecisions(left: DecisionSnapshot, right: DecisionSnapshot): boolean {
  const leftIds = Object.keys(left)
  if (leftIds.length !== Object.keys(right).length) return false
  return leftIds.every(id => left[id] === right[id])
}

export interface BatchReviewPlan {
  decisions: Record<string, Decision>
  pendingCount: number
  redactedCount: number
  inheritedKeepCount: number
  unresolvedCount: number
}

/** Apply an explicit single-card choice to exact repeated values in this file. */
export function decideForExactValue(
  findings: Finding[],
  decisions: Record<string, Decision>,
  findingId: string,
  action: Decision,
): Record<string, Decision> {
  const target = findings.find(finding => finding.id === findingId)
  if (!target) return { ...decisions }
  const next = { ...decisions }
  for (const finding of findings) {
    if (finding.value === target.value) next[finding.id] = action
  }
  return next
}

/** Fill pending findings without overwriting choices already made by the user. */
export function hideUnreviewedFindings(
  findings: Finding[],
  decisions: Record<string, Decision>,
): BatchReviewPlan {
  const next = { ...decisions }
  const pendingByValue = new Map<string, Finding[]>()
  const priorByValue = new Map<string, Set<Decision>>()
  let pendingCount = 0
  for (const finding of findings) {
    const choice = decisions[finding.id]
    if (choice) {
      const prior = priorByValue.get(finding.value)
      if (prior) prior.add(choice)
      else priorByValue.set(finding.value, new Set([choice]))
      continue
    }
    pendingCount += 1
    const pending = pendingByValue.get(finding.value)
    if (pending) pending.push(finding)
    else pendingByValue.set(finding.value, [finding])
  }

  let redactedCount = 0
  let inheritedKeepCount = 0
  let unresolvedCount = 0
  for (const [value, pending] of pendingByValue) {
    const priorActions = priorByValue.get(value) ?? new Set<Decision>()
    // Preserve conflicting old choices and leave their pending duplicates
    // unresolved; the user can resolve the whole exact-value group explicitly.
    if (priorActions.size > 1) {
      unresolvedCount += pending.length
      continue
    }
    const action: Decision = priorActions.values().next().value ?? 'redact'
    for (const finding of pending) {
      next[finding.id] = action
      if (action === 'redact') redactedCount += 1
      else inheritedKeepCount += 1
    }
  }

  return { decisions: next, pendingCount, redactedCount, inheritedKeepCount, unresolvedCount }
}

export function ReviewBatchAction({ ready, plan, onApply, buttonRef }: {
  ready: boolean; plan: BatchReviewPlan; onApply: () => void; buttonRef?: RefObject<HTMLButtonElement | null>
}) {
  const disabled = !ready || plan.pendingCount === 0
  return <div className="bulk-review">
    <button ref={buttonRef} type="button" className="hide-pending-button button-secondary" onClick={onApply} disabled={disabled}
      aria-describedby="hide-pending-scope">
      <LockKeyhole size={16} /> Скрыть все оставшиеся <span>{plan.pendingCount}</span>
    </button>
    <p id="hide-pending-scope" className="hide-pending-scope">
      Для всего текущего файла, включая другие страницы. Прежние решения сохраняются; точные повторы наследуют уже выбранное действие.
    </p>
  </div>
}

function repeatCountLabel(count: number): string {
  const lastTwo = count % 100
  const last = count % 10
  if (last === 1 && lastTwo !== 11) return `${count} раз`
  if (last >= 2 && last <= 4 && (lastTwo < 12 || lastTwo > 14)) return `${count} раза`
  return `${count} раз`
}

function errorText(error: unknown): string {
  if (typeof error === 'string') return error
  if (error && typeof error === 'object' && 'message' in error && typeof error.message === 'string') {
    return error.message
  }
  return 'Операция не завершена. Повторите попытку.'
}

function engineError(response: { error: { code: string; message: string } }): string {
  return `${response.error.message} · ${response.error.code}`
}

function savedTheme(): Theme {
  try {
    return window.localStorage.getItem('neitra.theme') === 'dark' ? 'dark' : 'light'
  } catch {
    return 'light'
  }
}

function persistTheme(theme: Theme): void {
  try {
    window.localStorage.setItem('neitra.theme', theme)
  } catch {
    // Theme selection still works for the current app session.
  }
}

function savedTextSize(): TextSize {
  try {
    const value = window.localStorage.getItem('neitra.textSize')
    return value === 'large' || value === 'largest' ? value : 'comfortable'
  } catch {
    return 'comfortable'
  }
}

function fileName(path: string): string {
  return path.split(/[\\/]/).pop() || 'Документ'
}

function sizeLabel(bytes?: number): string {
  if (bytes === undefined) return ''
  return bytes < 1024 ? `${bytes} Б` : bytes < 1024 * 1024 ? `${Math.round(bytes / 1024)} КБ` : `${(bytes / (1024 * 1024)).toFixed(1)} МБ`
}

function scrollBehavior(): ScrollBehavior {
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'
}

function docxView(result: AnalyzeV2): { preview: string; findings: Finding[] } {
  const bases = new Map<string, number>()
  const texts = new Map<string, string>()
  const surfaces = new Map<string, string>()
  let offset = 0
  for (const entry of result.texts) {
    if (texts.has(entry.id)) throw new Error('Повторный идентификатор текстового фрагмента.')
    bases.set(entry.id, offset)
    texts.set(entry.id, entry.text)
    surfaces.set(entry.id, entry.surface_id)
    offset += Array.from(entry.text).length + 1
  }
  const spans = new Map(result.spans.map(span => [span.id, span]))
  if (spans.size !== result.spans.length) throw new Error('Повторный идентификатор диапазона.')
  const findings = result.findings.map(finding => {
    if (finding.span_ids.length !== 1) throw new Error('Неоднозначное положение находки.')
    const span = spans.get(finding.span_ids[0])
    if (!span) throw new Error('Положение находки отсутствует.')
    const base = bases.get(span.logical_text_id)
    const content = texts.get(span.logical_text_id)
    if (base === undefined || content === undefined || span.surface_id !== surfaces.get(span.logical_text_id) ||
        span.start < 0 || span.end <= span.start || span.end > Array.from(content).length ||
        Array.from(content).slice(span.start, span.end).join('') !== finding.value) {
      throw new Error('Положение находки не совпадает с извлечённым текстом.')
    }
    return {
      id: finding.id, category: finding.category, start: base + span.start, end: base + span.end,
      value: finding.value, context: finding.context, confidence: finding.confidence,
      origin: 'visible_text' as const, reason: finding.reason,
    }
  })
  return { preview: result.texts.map(entry => entry.text).join('\n'), findings }
}

function badgeCategory(category: Finding['category']) {
  return categoryNames[category] ?? category
}

export function structuredView(result: AnalyzeStructured): { preview: string; findings: Finding[] } {
  const surfaces = new Map<string, { text: string; location: string; base: number }>()
  let base = 0
  for (const surface of result.surfaces) {
    if (surfaces.has(surface.id)) throw new Error('Повторный идентификатор поля.')
    surfaces.set(surface.id, { ...surface, base })
    base += Array.from(surface.text).length + 1
  }
  const preview = result.surfaces.map(surface => surface.text).join('\n')
  if (preview !== result.preview) throw new Error('Предпросмотр не совпадает с полями документа.')
  const findings = result.findings.map(finding => {
    const surface = surfaces.get(finding.surface_id)
    if (!surface || finding.local_start < 0 || finding.local_end <= finding.local_start ||
        finding.local_end > Array.from(surface.text).length ||
        finding.start !== surface.base + finding.local_start || finding.end !== surface.base + finding.local_end ||
        Array.from(surface.text).slice(finding.local_start, finding.local_end).join('') !== finding.value) {
      throw new Error('Положение находки не совпадает с полем документа.')
    }
    return { ...finding, location: surface.location }
  })
  return { preview, findings }
}

export function DocumentText({ text, findings, decisions, view, activeFindingId, replacementMode = 'labels.v1', replacementLabels }: {
  text: string; findings: Finding[]; decisions: Record<string, Decision>; view: View; activeFindingId?: string
  replacementMode?: ReplacementMode; replacementLabels?: ReadonlyMap<string, string>
}) {
  const chars = Array.from(text)
  const elements: ReactNode[] = []
  let cursor = 0
  for (const finding of [...findings].sort((a, b) => a.start - b.start)) {
    if (finding.start < cursor || finding.end > chars.length || finding.start < 0) continue
    elements.push(chars.slice(cursor, finding.start).join(''))
    const decision = decisions[finding.id]
    const replacement = view === 'after' && decision === 'redact'
    elements.push(
      <mark
        key={finding.id}
        id={finding.id === activeFindingId ? 'active-document-hit' : undefined}
        tabIndex={finding.id === activeFindingId ? -1 : undefined}
        className={`text-mark ${finding.id === activeFindingId ? 'mark-active ' : ''}${decision === 'redact' ? 'mark-redact' : decision === 'keep' ? 'mark-keep' : 'mark-pending'}`}
        title={`${badgeCategory(finding.category)} · ${decision === 'redact' ? 'скрыть' : decision === 'keep' ? 'оставить' : 'решение не принято'}`}
        aria-current={finding.id === activeFindingId ? 'true' : undefined}
      >{replacement ? replacementMode === 'labels.v1' ? replacementLabels?.get(finding.id) ?? '[СКРЫТО]' : '[СКРЫТО]' : chars.slice(finding.start, finding.end).join('')}</mark>,
    )
    cursor = finding.end
  }
  elements.push(chars.slice(cursor).join(''))
  return <div className="document-text">{elements}</div>
}

export function FindingCard({ finding, decision, onDecision, onShow, active, previewAvailable, repeatCount = 1 }: {
  finding: Finding; decision?: Decision; onDecision: (action: Decision) => void
  onShow: () => void; active: boolean; previewAvailable: boolean; repeatCount?: number
}) {
  const index = finding.context.indexOf(finding.value)
  const context = index >= 0 ? <>
    {finding.context.slice(0, index)}<strong>{finding.value}</strong>{finding.context.slice(index + finding.value.length)}
  </> : finding.context
  return (
    <article id={active ? 'active-finding-card' : undefined} aria-current={active ? 'true' : undefined}
      className={`finding-card ${decision ? 'is-reviewed' : ''} ${active ? 'is-active' : ''}`}>
      <div className="finding-top">
        <span className={`confidence ${finding.confidence}`}>{finding.confidence === 'certain' ? 'Уверенная находка' : 'Возможно'}</span>
        <span className="finding-type">{badgeCategory(finding.category)}</span>
      </div>
      <div className="finding-value">{finding.value}</div>
      <p className="finding-context">…{context}…</p>
      {repeatCount > 1 && <p className="finding-repeat-note">
        Это точное значение повторяется {repeatCountLabel(repeatCount)} в текущем файле. Выбор применится ко всем таким совпадениям.
      </p>}
      <div className="finding-meta">{finding.location ? `Поле ${finding.location}` : 'Текст документа'} · символы {finding.start + 1}–{finding.end}</div>
      <button type="button" className="finding-locate" onClick={onShow} disabled={!previewAvailable}
        aria-label={`Показать в тексте: ${badgeCategory(finding.category)}, символы ${finding.start + 1}–${finding.end}`}>
        <Search size={14} /> Показать в тексте
      </button>
      <div className="decision-row" role="group" aria-label={`Решение: ${finding.value}`}>
        <button type="button" className={decision === 'redact' ? 'decision selected-redact' : 'decision'} onClick={() => onDecision('redact')} aria-pressed={decision === 'redact'}>
          <LockKeyhole size={14} /> Скрыть
        </button>
        <button type="button" className={decision === 'keep' ? 'decision selected-keep' : 'decision'} onClick={() => onDecision('keep')} aria-pressed={decision === 'keep'}>
          <Check size={15} /> Оставить
        </button>
      </div>
    </article>
  )
}

export default function App() {
  const [theme, setTheme] = useState<Theme>(savedTheme)
  const [textSize, setTextSize] = useState<TextSize>(savedTextSize)
  const [page, setPage] = useState<Page>('work')
  const [items, setItems] = useState<FileEntry[]>([])
  const [selected, setSelected] = useState<string | null>(null)
  const [filter, setFilter] = useState<Filter>('all')
  const [categoryFilter, setCategoryFilter] = useState<CategoryFilter>('all')
  const [searchQuery, setSearchQuery] = useState('')
  const [view, setView] = useState<View>('before')
  const [replacementMode, setReplacementMode] = useState<ReplacementMode>('labels.v1')
  const [findingPage, setFindingPage] = useState(0)
  const [focusTarget, setFocusTarget] = useState<{ fileKey: string; findingId: string } | null>(null)
  const [dragging, setDragging] = useState(false)
  const [queueTick, setQueueTick] = useState(0)
  const [globalError, setGlobalError] = useState('')
  const [pendingLossKey, setPendingLossKey] = useState<string | null>(null)
  const [pendingBatchReview, setPendingBatchReview] = useState<{ fileKey: string; pendingCount: number } | null>(null)
  const [reviewNotice, setReviewNotice] = useState<{ fileKey: string; message: string } | null>(null)
  const input = useRef<HTMLInputElement>(null)
  const searchInput = useRef<HTMLInputElement>(null)
  const batchReviewTrigger = useRef<HTMLButtonElement>(null)
  const batchReviewDialog = useRef<HTMLDivElement>(null)
  const batchReviewCancel = useRef<HTMLButtonElement>(null)
  const processing = useRef(new Set<string>())
  const decisionHistory = useRef(new Map<string, DecisionHistory>())
  const seq = useRef(0)
  const [historyRevision, setHistoryRevision] = useState(0)

  useEffect(() => {
    document.documentElement.dataset.theme = theme
    persistTheme(theme)
  }, [theme])

  useEffect(() => {
    document.documentElement.dataset.textSize = textSize
    try {
      window.localStorage.setItem('neitra.textSize', textSize)
    } catch {
      // Text size still works when local storage is unavailable.
    }
  }, [textSize])

  const addPaths = useCallback((paths: string[]) => {
    if (!paths.length) return
    const created = paths.map(path => ({
      key: `native-${++seq.current}`,
      name: fileName(path), path, status: 'queued' as const, decisions: {},
    }))
    setItems(old => [...old, ...created])
    setSelected(old => old ?? created[0].key)
    setPage('work')
    setGlobalError('')
  }, [])

  const addBrowserFiles = useCallback((files: FileList | File[]) => {
    const created = Array.from(files).map(source => ({
      key: `browser-${++seq.current}`,
      name: source.name, path: source.name, size: source.size, source,
      status: 'queued' as const, decisions: {},
    }))
    if (!created.length) return
    setItems(old => [...old, ...created])
    setSelected(old => old ?? created[0].key)
    setPage('work')
    setGlobalError('')
  }, [])

  const addFiles = async () => {
    if (!desktop) { input.current?.click(); return }
    try { addPaths(await chooseFiles()) } catch { setGlobalError('Не удалось открыть системный диалог выбора файлов.') }
  }

  const updateItem = useCallback((key: string, change: Partial<FileEntry>) => {
    setItems(old => old.map(item => item.key === key ? { ...item, ...change } : item))
  }, [])

  useEffect(() => {
    const next = items.find(item => item.status === 'queued' && !processing.current.has(item.key))
    if (!next || processing.current.size) return
    processing.current.add(next.key)
    updateItem(next.key, { status: 'analyzing' })
    void (async () => {
      if (!/\.(txt|docx|xml|csv|json)$/i.test(next.name)) {
        updateItem(next.key, { status: 'unsupported', error: 'Выберите TXT, DOCX, XML, CSV или JSON. Этот формат пока не поддерживается.' })
        return
      }
      if (!desktop) {
        if (!/\.txt$/i.test(next.name)) {
          updateItem(next.key, { status: 'unsupported', error: 'DOCX, XML, CSV и JSON обрабатываются в настольной версии.' })
          return
        }
        if (!next.source) throw new Error('Файл недоступен')
        const bytes = new Uint8Array(await next.source.arrayBuffer())
        const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes).replace(/^\uFEFF/, '')
        const result = demoAnalyze(text)
        updateItem(next.key, { result, displayFindings: result.findings, preview: text, status: 'ready' })
        return
      }
      const response = await engineRequest({ v: /\.docx$/i.test(next.name) ? 2 : /\.(xml|csv|json)$/i.test(next.name) ? 3 : 1, op: 'analyze', path: next.path })
      if (!response.ok) {
        updateItem(next.key, { status: 'error', error: engineError(response) })
        return
      }
      if (!('document' in response)) {
        updateItem(next.key, { status: 'error', error: 'Неполный результат анализа. Экспорт заблокирован.' })
        return
      }
      if (response.v === 2) {
        const result = response as AnalyzeV2
        const mapped = docxView(result)
        const blockedReason = !result.document.export_allowed || result.document.coverage !== 'complete' ||
          result.document.block_codes.length > 0 || result.uninspected.length > 0
          ? `Некоторые части документа пока не удалось проверить (${result.uninspected.length}). Сохранение для этого файла недоступно.`
          : undefined
        updateItem(next.key, {
          status: 'ready', result, size: result.document.size, preview: mapped.preview,
          displayFindings: mapped.findings, blockedReason,
        })
        return
      }
      if (response.v === 3) {
        const mapped = structuredView(response)
        updateItem(next.key, { status: 'ready', result: response, size: response.document.size,
          preview: mapped.preview, displayFindings: mapped.findings })
        return
      }
      if (response.document.coverage !== 'complete') {
        updateItem(next.key, { status: 'error', error: 'Неполный результат анализа. Экспорт заблокирован.' })
        return
      }
      const result = response as AnalyzeResult
      if (result.document.size > PREVIEW_LIMIT) {
        updateItem(next.key, { status: 'ready', result, displayFindings: result.findings, size: result.document.size,
          previewError: 'Файл больше 1 МБ. Проверьте находки по фрагментам и просмотрите результат перед передачей.' })
        return
      }
      try {
        const preview = await readPreview(next.path)
        if (preview.sha256 !== result.document.sha256) {
          updateItem(next.key, { status: 'error', error: 'Файл изменился во время анализа. Добавьте его заново.' })
          return
        }
        updateItem(next.key, { status: 'ready', result, displayFindings: result.findings, size: result.document.size, preview: preview.text })
      } catch {
        updateItem(next.key, { status: 'error', error: 'Не удалось проверить предпросмотр файла. Добавьте его заново.' })
      }
    })().catch(error => {
      updateItem(next.key, { status: 'error', error: desktop ? 'Не удалось проверить файл или его внутренние части. Повторите попытку с поддерживаемым профилем.' : `Не удалось прочитать файл: ${errorText(error)}` })
    }).finally(() => { processing.current.delete(next.key); setQueueTick(value => value + 1) })
  }, [items, updateItem, queueTick])

  const active = items.find(item => item.key === selected) ?? items[0]
  const findings = active?.displayFindings ?? []
  const unreviewed = findings.filter(finding => !active?.decisions[finding.id]).length
  const sourceTexts = useMemo(() => {
    if (active?.result?.v === 2) return active.result.texts.map(entry => entry.text)
    if (active?.result?.v === 3) return active.result.surfaces.map(surface => surface.text)
    return active?.preview === undefined ? [] : [active.preview]
  }, [active?.result, active?.preview])
  const replacementLabels = useMemo(
    () => buildReplacementLabels(findings, sourceTexts),
    [findings, sourceTexts],
  )
  const repeatCounts = useMemo(() => {
    const counts = new Map<string, number>()
    for (const finding of findings) counts.set(finding.value, (counts.get(finding.value) ?? 0) + 1)
    return counts
  }, [findings])
  const batchReviewPlan = useMemo(
    () => hideUnreviewedFindings(findings, active?.decisions ?? {}),
    [findings, active?.decisions],
  )
  const normalizedSearch = searchQuery.toLocaleLowerCase()
  const showFindings = useMemo(() => findings.filter(finding => {
    if (filter !== 'all' && (filter === 'unreviewed' ? !!active?.decisions[finding.id] : finding.confidence !== filter)) return false
    if (categoryFilter !== 'all' && finding.category !== categoryFilter) return false
    if (!normalizedSearch) return true
    const searchable = `${finding.value}\n${finding.context}\n${badgeCategory(finding.category)}\n${finding.location ?? ''}`.toLocaleLowerCase()
    return searchable.includes(normalizedSearch)
  }), [findings, filter, active?.decisions, categoryFilter, normalizedSearch])
  const findingPageCount = Math.max(1, Math.ceil(showFindings.length / FINDINGS_PER_PAGE))
  const currentFindingPage = Math.min(findingPage, findingPageCount - 1)
  const pageFindings = showFindings.slice(currentFindingPage * FINDINGS_PER_PAGE, (currentFindingPage + 1) * FINDINGS_PER_PAGE)
  const activeFindingId = focusTarget && active && focusTarget.fileKey === active.key ? focusTarget.findingId : undefined
  const currentHistory = useMemo(
    () => decisionHistory.current.get(active?.key ?? ''),
    [active?.key, historyRevision],
  )
  const canUndo = active?.status === 'ready' && !!currentHistory?.past.length
  const canRedo = active?.status === 'ready' && !!currentHistory?.future.length
  const batchReviewOpen = !!pendingBatchReview && active?.key === pendingBatchReview.fileKey
  const completed = items.filter(item => item.status === 'ready' || item.status === 'exported').length
  const pending = items.filter(item => item.status === 'queued' || item.status === 'analyzing').length

  useEffect(() => {
    if (!activeFindingId || active?.preview === undefined || page !== 'work') return
    const frame = requestAnimationFrame(() => {
      const mark = document.getElementById('active-document-hit')
      mark?.scrollIntoView({ block: 'center', behavior: scrollBehavior() })
      mark?.focus({ preventScroll: true })
    })
    return () => cancelAnimationFrame(frame)
  }, [activeFindingId, active?.key, active?.preview, page, view])

  const showInText = (finding: Finding) => {
    if (!active || active.preview === undefined) return
    setView('before')
    setFocusTarget({ fileKey: active.key, findingId: finding.id })
    // Selecting the same card again should still bring the mark into view.
    requestAnimationFrame(() => document.getElementById('active-document-hit')?.scrollIntoView({ block: 'center', behavior: scrollBehavior() }))
  }

  const nextUnreviewed = () => {
    if (!active || !unreviewed) return
    const index = findings.findIndex(finding => finding.id === activeFindingId)
    const next = [...findings.slice(index + 1), ...findings.slice(0, index + 1)]
      .find(finding => !active.decisions[finding.id])
    if (!next) return
    const remaining = findings.filter(finding => !active.decisions[finding.id])
    setFilter('unreviewed')
    setCategoryFilter('all')
    setSearchQuery('')
    setFindingPage(Math.floor(remaining.findIndex(finding => finding.id === next.id) / FINDINGS_PER_PAGE))
    setView('before')
    setFocusTarget({ fileKey: active.key, findingId: next.id })
    requestAnimationFrame(() => document.getElementById('active-finding-card')?.scrollIntoView({ block: 'nearest', behavior: scrollBehavior() }))
  }

  const recordDecisionChange = (fileKey: string, before: DecisionSnapshot, after: DecisionSnapshot) => {
    if (sameDecisions(before, after)) return
    const history = decisionHistory.current.get(fileKey) ?? { past: [], future: [] }
    history.past.push({ ...before })
    if (history.past.length > MAX_DECISION_HISTORY) history.past.splice(0, history.past.length - MAX_DECISION_HISTORY)
    history.future = []
    decisionHistory.current.set(fileKey, history)
    setHistoryRevision(revision => revision + 1)
    updateItem(fileKey, { decisions: after })
  }

  const decide = (id: string, action: Decision) => {
    if (!active || active.status !== 'ready') return
    recordDecisionChange(active.key, active.decisions, decideForExactValue(findings, active.decisions, id, action))
    setReviewNotice(null)
  }

  const requestBatchReview = () => {
    if (!active || active.status !== 'ready' || !batchReviewPlan.pendingCount) return
    setPendingBatchReview({ fileKey: active.key, pendingCount: batchReviewPlan.pendingCount })
  }

  const hidePendingFindings = () => {
    if (!active || active.status !== 'ready' || !pendingBatchReview || pendingBatchReview.fileKey !== active.key || !unreviewed) return
    const plan = hideUnreviewedFindings(findings, active.decisions)
    recordDecisionChange(active.key, active.decisions, plan.decisions)
    setPendingBatchReview(null)
    const summary = [
      `Скрыто: ${plan.redactedCount}.`,
      plan.inheritedKeepCount ? `Оставлено по прежнему решению для повторов: ${plan.inheritedKeepCount}.` : '',
      plan.unresolvedCount ? `Остались без решения из-за противоречивых старых выборов: ${plan.unresolvedCount}.` : '',
    ].filter(Boolean).join(' ')
    setReviewNotice({ fileKey: active.key, message: summary })
  }

  const undoDecision = () => {
    if (!active || active.status !== 'ready') return
    const history = decisionHistory.current.get(active.key)
    const previous = history?.past.pop()
    if (!history || !previous) return
    history.future.push({ ...active.decisions })
    if (history.future.length > MAX_DECISION_HISTORY) history.future.splice(0, history.future.length - MAX_DECISION_HISTORY)
    decisionHistory.current.set(active.key, history)
    setHistoryRevision(revision => revision + 1)
    updateItem(active.key, { decisions: previous })
    setReviewNotice(null)
  }

  const redoDecision = () => {
    if (!active || active.status !== 'ready') return
    const history = decisionHistory.current.get(active.key)
    const next = history?.future.pop()
    if (!history || !next) return
    history.past.push({ ...active.decisions })
    if (history.past.length > MAX_DECISION_HISTORY) history.past.splice(0, history.past.length - MAX_DECISION_HISTORY)
    decisionHistory.current.set(active.key, history)
    setHistoryRevision(revision => revision + 1)
    updateItem(active.key, { decisions: next })
    setReviewNotice(null)
  }

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((!event.ctrlKey && !event.metaKey) || event.altKey || event.isComposing) return
      if (event.target instanceof HTMLElement && (event.target.isContentEditable || event.target.closest('input, textarea, select, [contenteditable="true"], [role="textbox"]'))) return
      const key = event.key.toLowerCase()
      const undo = key === 'z' && !event.shiftKey
      const redo = key === 'y' || (key === 'z' && event.shiftKey)
      if ((!undo && !redo) || page !== 'work' || active?.status !== 'ready' || pendingLossKey || pendingBatchReview) return
      if (undo ? !canUndo : !canRedo) return
      event.preventDefault()
      if (redo) redoDecision()
      else undoDecision()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [active, canRedo, canUndo, page, pendingBatchReview, pendingLossKey])

  useEffect(() => {
    if (!batchReviewOpen) return
    const dialog = batchReviewDialog.current
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    batchReviewCancel.current?.focus()
    const onDialogKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        setPendingBatchReview(null)
        return
      }
      if (event.key !== 'Tab' || !dialog) return
      const focusable = Array.from(dialog.querySelectorAll<HTMLElement>(
        'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      ))
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      if (!first || !last) {
        event.preventDefault()
        dialog.focus()
      } else if (event.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) {
        event.preventDefault()
        first.focus()
      }
    }
    window.addEventListener('keydown', onDialogKeyDown)
    return () => {
      window.removeEventListener('keydown', onDialogKeyDown)
      window.requestAnimationFrame(() => {
        const trigger = batchReviewTrigger.current
        if (trigger?.isConnected && !trigger.disabled) trigger.focus()
        else if (previousFocus?.isConnected && !(previousFocus instanceof HTMLButtonElement && previousFocus.disabled)) previousFocus.focus()
        else searchInput.current?.focus()
      })
    }
  }, [batchReviewOpen, pendingBatchReview?.fileKey])

  const exportFile = async (lossAccepted = false) => {
    if (!active || active.status !== 'ready' || !active.result || unreviewed || !desktop) return
    if (active.result.v === 2) {
      if (!active.result.document.export_allowed || active.result.document.coverage !== 'complete' ||
          active.result.document.block_codes.length > 0 || active.result.uninspected.length > 0) return
      if (!lossAccepted) { setPendingLossKey(active.key); return }
      if (pendingLossKey !== active.key) return
      setPendingLossKey(null)
    }
    setGlobalError('')
    let outputDir: string | null
    try { outputDir = await chooseOutputDirectory() } catch { setGlobalError('Не удалось выбрать папку для результата.'); return }
    if (!outputDir) return
    updateItem(active.key, { status: 'exporting', error: undefined })
    try {
      if (active.result.v === 2) {
        const confirmed = await confirmDocxLoss(
          active.path,
          active.result.document.sha256,
          active.result.document.manifest_digest,
        )
        if (!confirmed) {
          updateItem(active.key, { status: 'ready', error: undefined })
          return
        }
      }
      const request = active.result.v === 2 ? {
        v: 2, op: 'export', path: active.path, source_sha256: active.result.document.sha256,
        manifest_digest: active.result.document.manifest_digest,
        output_profile: 'docx.word-text-to-txt.v2',
        replacement_mode: replacementMode,
        output_dir: outputDir,
        decisions: active.result.findings.map(finding => ({ id: finding.id, action: active.decisions[finding.id] })),
      } : active.result.v === 3 ? {
        v: 3, op: 'export', path: active.path, source_sha256: active.result.document.sha256,
        profile: active.result.document.profile, manifest_digest: active.result.manifest_digest,
        replacement_mode: replacementMode,
        output_dir: outputDir,
        decisions: active.result.findings.map(finding => ({ id: finding.id, action: active.decisions[finding.id] })),
      } : {
        v: 1, op: 'export', path: active.path, source_sha256: active.result.document.sha256,
        replacement_mode: replacementMode,
        output_dir: outputDir,
        decisions: active.result.findings.map(finding => ({ id: finding.id, action: active.decisions[finding.id] })),
      }
      const response = await engineRequest(request)
      if (!response.ok) { updateItem(active.key, { status: 'ready', error: engineError(response) }); return }
      if (!('output' in response) || (response.v === 1 ? response.output.check !== 'passed' : response.v === 2 ? response.output.check.status !== 'passed' || !response.output.check.reopened : !response.output.verified || !response.output.reopened)) {
        updateItem(active.key, { status: 'ready', error: 'Проверка результата не завершена. Файл нельзя считать готовым.' })
        return
      }
      let verifiedPreview: string | undefined
      let verifiedPreviewError: string | undefined
      try {
        const opened = await readVerifiedOutput(response.output.path)
        if (opened.sha256 !== response.output.sha256) throw new Error('Хеш результата не совпал с проверенным экспортом.')
        verifiedPreview = opened.text
      } catch (error) {
        if (!errorText(error).includes('превышает предел просмотра 1 МиБ')) {
          updateItem(active.key, {
            status: 'error',
            error: `Файл был создан, но приложение не смогло повторно открыть и сверить результат. Не передавайте его. Путь для проверки: ${response.output.path}. ${errorText(error)}`,
          })
          return
        }
        verifiedPreviewError = `Повторный просмотр результата недоступен: ${errorText(error)} Проверьте файл перед передачей.`
      }
      updateItem(active.key, { status: 'exported', exportResult: response, verifiedPreview, verifiedPreviewError, error: undefined })
    } catch {
      updateItem(active.key, { status: 'ready', error: 'Не удалось завершить экспорт. Исходный документ не менялся.' })
    }
  }

  return (
    <div className={`app-shell${page !== 'work' ? ' app-shell-secondary' : ''}${page === 'work' && !active ? ' app-shell-empty' : ''}`} onDragOver={event => { if (!desktop) { event.preventDefault(); setDragging(true) } }}
      onDragLeave={event => { if (!desktop && !event.currentTarget.contains(event.relatedTarget as Node)) setDragging(false) }}
      onDrop={event => { if (!desktop) { event.preventDefault(); setDragging(false); addBrowserFiles(event.dataTransfer.files) } }}>
      <input ref={input} type="file" accept=".txt,text/plain" multiple hidden onChange={event => { if (event.target.files) addBrowserFiles(event.target.files); event.target.value = '' }} />
      <aside className="sidebar">
        <button type="button" className="brand brand-home" onClick={() => setPage('home')}
          aria-label="На главную страницу" title="Главная" aria-current={page === 'home' ? 'page' : undefined}>
          <img className="brand-mark" src="/neitra-mark.svg" alt="" aria-hidden="true" />
          <span className="brand-wordmark"><strong>Нейтра</strong><small>ОБЕЗЛИЧИВАНИЕ ДАННЫХ</small></span>
        </button>
        <div className="nav-group-label">РАБОЧЕЕ ПРОСТРАНСТВО</div>
        <nav aria-label="Основная навигация" className="navigation">
          <button className={page === 'work' ? 'nav-item active' : 'nav-item'} onClick={() => setPage('work')}><FileText size={18} /> Обработка <ChevronRight className="nav-chevron" size={15} /></button>
          <button className={page === 'history' ? 'nav-item active' : 'nav-item'} onClick={() => setPage('history')}><Clock3 size={18} /> Сеанс <span className="nav-count">{items.length}</span></button>
          <button className={page === 'settings' ? 'nav-item active' : 'nav-item'} onClick={() => setPage('settings')}><Settings2 size={18} /> Настройки</button>
          <button className={page === 'help' ? 'nav-item active' : 'nav-item'} onClick={() => setPage('help')}><CircleHelp size={18} /> О программе</button>
        </nav>
        <div className="sidebar-spacer" />
        <div className="sidebar-note"><span className="note-icon"><LockKeyhole size={17} /></span><strong>Локальная обработка</strong><p>TXT, DOCX, XML, CSV и JSON обрабатываются на этом устройстве.</p></div>
        <div className="sidebar-bottom"><span>Интерфейс 0.1.4</span><span className="sidebar-dot" /> <span>{desktop ? 'Настольная версия' : 'Демо интерфейса'}</span></div>
      </aside>

      <main className="workspace">
        <header className="topbar">
          <div className="command-title">
            <span className="command-kicker">{page === 'work' ? active ? 'ТЕКУЩИЙ ДОКУМЕНТ' : 'ЛОКАЛЬНОЕ РАБОЧЕЕ ПРОСТРАНСТВО' : page === 'home' ? 'ЛОКАЛЬНОЕ РАБОЧЕЕ ПРОСТРАНСТВО' : 'РАБОЧЕЕ ПРОСТРАНСТВО'}</span>
            <strong title={page === 'work' ? active?.name : undefined}>{page === 'work' ? active?.name ?? 'Обработка документов' : page === 'home' ? 'Главная' : page === 'history' ? 'Сеанс' : page === 'settings' ? 'Настройки' : 'О программе'}</strong>
          </div>
          <div className="topbar-actions">
            {page === 'work' && active && <span className="command-local"><LockKeyhole size={15} /> На этом устройстве</span>}
            <button className="theme-control" type="button" onClick={() => setTheme(theme === 'light' ? 'dark' : 'light')} aria-label={theme === 'light' ? 'Включить тёмную тему' : 'Включить светлую тему'} title={theme === 'light' ? 'Тёмная тема' : 'Светлая тема'}>{theme === 'light' ? <Moon size={18} /> : <Sun size={18} />}</button>
          </div>
        </header>

        {globalError && <div role="alert" className="global-error"><AlertCircle size={17} />{globalError}<button onClick={() => setGlobalError('')} aria-label="Закрыть сообщение"><X size={16} /></button></div>}

        {(page === 'work' || page === 'home') && <div className="work-content">
          {page === 'home' || items.length === 0 ? <div className="empty-stage">
            <section className={`drop-area ${dragging ? 'drop-active' : ''}`} aria-label="Добавление документов">
              <div className="empty-intro">
                <span className="eyebrow">ПРОВЕРКА ДОКУМЕНТОВ ОСТАЁТСЯ ЛОКАЛЬНО</span>
                <h1>Обезличивание файлов</h1>
                <p>{page === 'home' && items.length > 0 ? `Файлов в текущем сеансе: ${items.length}. Продолжите проверку с того же места.` : desktop ? 'Найдите личные данные, выберите, что скрыть, и сохраните проверенный результат.' : 'Перетащите TXT-файл сюда или выберите его на компьютере. Содержимое демо не отправляется.'}</p>
                <div className="home-actions">
                  <button type="button" className="button-primary" onClick={page === 'home' && items.length > 0 ? () => setPage('work') : addFiles}>{page === 'home' && items.length > 0 ? <ArrowRight size={18} /> : <FolderOpen size={18} />}{page === 'home' && items.length > 0 ? 'Продолжить проверку' : 'Выбрать файлы'}</button>
                  {page === 'home' && items.length > 0 && <button type="button" className="button-secondary" onClick={addFiles}><Plus size={18} /> Добавить файлы</button>}
                </div>
                <div className="drop-format"><span>Форматы</span><div className="format-chips"><span>TXT</span><span>DOCX</span><span>XML</span><span>CSV</span><span>JSON</span></div></div>
              </div>
              <div className="prism-stage">
                <div className="prism-halo" aria-hidden="true" />
                <img className="prism-art" src="/neitra-prism.svg" alt="" aria-hidden="true" />
                <div className="prism-caption"><span className="prism-caption-icon"><LockKeyhole size={16} /></span><span><strong>Под вашим контролем</strong><small>Сохранение — только после проверки</small></span></div>
              </div>
            </section>
            <div className="steps-row">
              <section className="step-card"><span className="step-number">01</span><div><strong>Добавьте файлы</strong><p>Можно выбрать несколько документов</p></div></section>
              <section className="step-card"><span className="step-number">02</span><div><strong>Проверьте находки</strong><p>Откройте фрагмент и решите по нему</p></div></section>
              <section className="step-card"><span className="step-number">03</span><div><strong>Сохраните результат</strong><p>Сверка файла перед завершением</p></div></section>
            </div>
          </div> : <>
            <h1 className="sr-only">Проверка и обезличивание документов</h1>
            <div className="queue-toolbar"><div><strong>Файлы в сеансе</strong><span>{completed} из {items.length} обработано{pending ? ` · ${pending} в очереди` : ''}</span></div><button className="button-quiet" onClick={addFiles}><Plus size={16} /> Добавить</button></div>
            <div className="file-strip" aria-label="Файлы сеанса">
              {items.map(item => <button key={item.key} type="button" className={`file-chip ${active?.key === item.key ? 'selected' : ''}`} onClick={() => { setSelected(item.key); setFilter('all'); setCategoryFilter('all'); setSearchQuery(''); setView('before'); setFindingPage(0); setFocusTarget(null); setPendingBatchReview(null); setReviewNotice(null) }}>
                <FileText size={17} /><span className="file-chip-name">{item.name}</span>
                <span className={`status-dot ${item.blockedReason ? 'unsupported' : item.status}`} aria-label={item.blockedReason ? 'Требует внимания' : item.status} />
              </button>)}
            </div>

            {active && <div className="document-panel">
              <div className="doc-toolbar"><div className="doc-icon"><FileText size={23} /></div><div className="doc-title"><strong title={active.name}>{active.name}</strong><span>{sizeLabel(active.size)}{active.size ? ' · ' : ''}{active.status === 'analyzing' ? 'Анализ…' : active.status === 'queued' ? 'Ожидает обработки' : active.status === 'unsupported' ? 'Формат не поддерживается' : active.status === 'error' ? 'Ошибка обработки' : active.status === 'exporting' ? 'Экспорт и проверка…' : active.status === 'exported' ? 'Результат создан' : `${findings.length} находок · ${unreviewed} без решения`}</span></div>
                <button className="icon-button remove-button" aria-label={`Убрать ${active.name} из сеанса`} title="Убрать из сеанса" onClick={() => { decisionHistory.current.delete(active.key); setHistoryRevision(revision => revision + 1); setPendingBatchReview(null); setFilter('all'); setCategoryFilter('all'); setSearchQuery(''); setView('before'); setFindingPage(0); setFocusTarget(null); setItems(old => old.filter(item => item.key !== active.key)); setSelected(null) }}><Trash2 size={17} /></button>
              </div>
              {(active.status === 'queued' || active.status === 'analyzing') && <div className="processing-state" role="status"><div className="spinner" /><strong>{active.status === 'queued' ? 'Ожидание очереди' : /\.docx$/i.test(active.name) ? 'Проверяем внутренние части DOCX' : 'Ищем находки в документе'}</strong><p>Обработка выполняется локально.</p></div>}
              {(active.status === 'unsupported' || active.status === 'error') && <div className="problem-state" role="alert"><AlertCircle size={24} /><strong>{active.status === 'unsupported' ? 'Профиль файла пока не поддерживается' : 'Не удалось обработать файл'}</strong><p>{active.error}</p><button className="button-secondary" onClick={addFiles}>Выбрать другой файл</button></div>}
              {(active.status === 'ready' || active.status === 'exporting' || active.status === 'exported') && <>
                <div className="summary-band"><span className="summary-icon"><Search size={19} /></span><div><small>{active.result?.v === 2 && !active.result.texts.length ? 'ПОИСК НЕ ВЫПОЛНЕН' : active.result?.v === 2 && active.result.document.coverage === 'incomplete' ? 'ПОИСК НЕПОЛНЫЙ' : 'ОБНАРУЖЕНО'}</small><strong>{active.result?.v === 2 && !active.result.texts.length ? '—' : `${findings.length} ${findings.length === 1 ? 'находка' : 'находок'}${active.result?.v === 2 && active.result.document.coverage === 'incomplete' ? ' в проверенном тексте' : ''}`}</strong></div><span className="summary-divider" /><div><small>НУЖНО РЕШЕНИЕ</small><strong>{unreviewed}</strong></div><span className="summary-tag">{active.result?.v === 2 ? active.result.document.export_allowed ? 'DOCX · текст документа' : 'DOCX · неполная проверка' : active.result?.v === 3 ? `${active.name.split('.').pop()?.toUpperCase()} · поля документа` : 'TXT · текст документа'}</span></div>
                {active.blockedReason && <div role="alert" className="inline-error"><AlertCircle size={17} />{active.blockedReason} Исходный файл не менялся.</div>}
                {active.result?.v === 2 && active.result.uninspected.length > 0 && <details className="coverage-details" aria-label="Подробности проверки">
                  <summary>Что осталось непроверенным · {active.result.uninspected.length}</summary>
                  <ul>{active.result.uninspected.map(surface => {
                    const node = active.result?.v === 2
                      ? active.result.manifest.nodes.find(candidate => candidate.id === surface.surface_id)
                      : undefined
                    return <li key={`${surface.surface_id}:${surface.code}`}><code>{node?.structural_path ?? surface.surface_id}</code><span>{surface.code}</span></li>
                  })}</ul>
                </details>}
                {active.result?.v === 2 && active.result.manifest.nodes.some(node =>
                  node.kind === 'filename' && node.coverage === 'excluded_by_policy' && node.extractor === 'generic-output-name.v1'
                ) && <div className="policy-notice"><Info size={16} /><span>Имя исходного файла не сканируется и не включается в TXT. Для результата создаётся случайное имя.</span></div>}
                <div className="preview-heading"><div><strong>Предпросмотр</strong><span>{view === 'result' ? 'Повторно открытый сохранённый файл, сверенный по SHA-256.' : view === 'after' ? `План замен по принятым решениям${replacementMode === 'labels.v1' ? ' с постоянными метками' : ' на [СКРЫТО]'}. Это не открытый выходной файл.` : 'Подсветка помогает проверить находки и не заменяет проверку выходного файла.'}</span></div><div className="segmented" aria-label="Режим предпросмотра"><button className={view === 'before' ? 'selected' : ''} onClick={() => setView('before')}>До</button><button className={view === 'after' ? 'selected' : ''} onClick={() => setView('after')}>План замен</button>{active.status === 'exported' && active.verifiedPreview !== undefined && <button className={view === 'result' ? 'selected' : ''} onClick={() => setView('result')}>Результат</button>}</div></div>
                <div className="paper-wrap"><div className="paper-label"><FileText size={14} /> {active.result?.v === 2 ? 'Текст DOCX' : active.result?.v === 3 ? 'Значения полей документа' : 'Текст документа'} <span>{view === 'result' ? 'Сохранённый файл' : view === 'after' ? replacementMode === 'labels.v1' ? 'План · метки, например [ПОЧТА 1]' : 'План · замена на [СКРЫТО]' : active.result?.v === 2 ? 'Представление, не оформление Word' : active.result?.v === 3 ? 'Поля; структура сохраняется при экспорте' : 'Оригинал'}</span></div>
                  {view === 'result' ? active.verifiedPreview !== undefined ? <div className="document-text">{active.verifiedPreview}</div> : <div className="preview-unavailable"><Info size={20} />Сохранённый файл не удалось повторно открыть.</div> : active.result?.v === 2 && !active.result.texts.length ? <div className="preview-unavailable"><Info size={20} />Текст DOCX пока не извлечён. Проверка внутренних частей не является поиском персональных данных.</div> : active.preview !== undefined ? <DocumentText text={active.preview} findings={findings} decisions={active.decisions} view={view} activeFindingId={activeFindingId} replacementMode={replacementMode} replacementLabels={replacementLabels} /> : <div className="preview-unavailable"><Info size={20} />{active.previewError ?? 'Загружаем предпросмотр…'}</div>}
                </div>
                {active.result?.v === 3 && <div className="policy-notice"><Info size={16} /><span>XML, CSV и JSON сохраняются с той же структурой полей. Пробелы, кавычки и оформление записи могут измениться.</span></div>}
                {active.error && <div role="alert" className="inline-error"><AlertCircle size={17} />{active.error}</div>}
                {active.status === 'exported' && active.exportResult && <div className="export-success" role="status"><CheckCircle2 size={21} /><div><strong>Результат сохранён и проверен</strong><p>{active.exportResult.output.path}</p><small>Скрыто: {active.exportResult.output.redacted} · Оставлено: {active.exportResult.output.kept} · Находок в результате: {active.exportResult.v === 2 ? active.exportResult.output.check.residual_findings : active.exportResult.output.residual_findings}. Это не гарантия отсутствия всех чувствительных данных.</small>{active.verifiedPreviewError && <p role="alert">{active.verifiedPreviewError}</p>}</div></div>}
                <div className="doc-actions"><div className="decision-progress"><span className="progress-track"><span style={{ width: `${findings.length ? ((findings.length - unreviewed) / findings.length) * 100 : 100}%` }} /></span><small>Решения: {findings.length - unreviewed} / {findings.length}</small></div>
                  <button className="button-primary" disabled={active.status !== 'ready' || unreviewed > 0 || !desktop || !!active.blockedReason} onClick={() => void exportFile()}>{active.status === 'exporting' ? 'Проверка результата…' : active.status === 'exported' ? 'Результат сохранён' : !desktop ? 'Экспорт в настольной версии' : active.blockedReason ? 'Экспорт заблокирован' : 'Выбрать папку и экспортировать'}<ArrowRight size={17} /></button>
                </div>
              </>}
            </div>}
          </>}
          {!desktop && <div className="demo-notice"><Info size={16} /> Демо интерфейса: показан только примерный план замен, экспорт недоступен. Для обработки и сохранения документов запустите настольное приложение.</div>}
        </div>}

        {page === 'history' && <div className="secondary-page"><span className="eyebrow">ТЕКУЩИЙ СЕАНС</span><h1>Файлы и результаты</h1><p>Здесь видны только файлы, добавленные с момента запуска. Содержимое документов в истории интерфейса не записывается.</p>{items.length ? <div className="session-list">{items.map(item => <button key={item.key} onClick={() => { setSelected(item.key); setPage('work'); setFilter('all'); setCategoryFilter('all'); setSearchQuery(''); setView('before'); setFindingPage(0); setFocusTarget(null); setPendingBatchReview(null) }}><FileText size={19} /><span><strong>{item.name}</strong><small>{item.status === 'exported' ? 'Экспортирован' : item.status === 'ready' ? 'Ожидает проверки' : item.status === 'error' || item.status === 'unsupported' ? 'Требует внимания' : 'Обработка'}</small></span><ChevronRight size={18} /></button>)}</div> : <div className="secondary-empty"><Clock3 size={28} /><strong>В этом сеансе файлов пока нет</strong><button className="button-secondary" onClick={() => setPage('work')}>Перейти к обработке <ArrowRight size={16} /></button></div>}</div>}
        {page === 'settings' && <div className="secondary-page"><span className="eyebrow">ПРЕДПОЧТЕНИЯ</span><h1>Настройки</h1><p>Параметры интерфейса для этого устройства.</p><section className="settings-card"><div><strong>Тема оформления</strong><span>Переключайте вручную в любое время.</span></div><button className="button-secondary" onClick={() => setTheme(theme === 'light' ? 'dark' : 'light')}>{theme === 'light' ? <Sun size={17} /> : <Moon size={17} />}{theme === 'light' ? 'Светлая' : 'Тёмная'}<ChevronDown size={16} /></button></section><section className="settings-card"><div><label htmlFor="text-size"><strong>Размер текста</strong></label><span>Увеличивает текст, кнопки и подписи во всём интерфейсе.</span></div><select id="text-size" className="text-size-select" value={textSize} onChange={event => setTextSize(event.target.value as TextSize)}><option value="comfortable">Комфортный</option><option value="large">Крупный</option><option value="largest">Очень крупный</option></select></section><section className="settings-card"><div><label htmlFor="replacement-mode"><strong>Замена при скрытии</strong></label><span>Метки остаются одинаковыми для точных повторов и нумеруются в исходном порядке. Режим виден в плане замен перед сохранением.</span></div><select id="replacement-mode" className="text-size-select" value={replacementMode} onChange={event => setReplacementMode(event.target.value as ReplacementMode)}><option value="labels.v1">Постоянные метки, например [ПОЧТА 1]</option><option value="mask">Общая метка [СКРЫТО]</option></select></section>{!desktop && <p className="settings-footnote">В демо можно посмотреть только план замен; экспорт недоступен.</p>}<section className="settings-card"><div><strong>Профиль обработки</strong><span>TXT UTF-8; текст обычных DOCX; поля XML, CSV и JSON. Непроверенные части отмечаются отдельно.</span></div><span className="settings-value">TXT · DOCX · XML · CSV · JSON</span></section><p className="settings-footnote">Тема и размер текста хранятся локально в браузерном хранилище интерфейса. Содержимое документов туда не записывается.</p></div>}
        {page === 'help' && <div className="secondary-page"><span className="eyebrow">СПРАВКА</span><h1>Как проверить документ</h1><p>Доступны TXT, DOCX, XML, CSV и JSON. DOCX сохраняется как текст; XML, CSV и JSON сохраняют структуру полей.</p><div className="help-grid"><section><FilePlus2 size={22} /><strong>1. Добавьте файлы</strong><p>Выберите несколько файлов{desktop ? ' TXT, DOCX, XML, CSV или JSON.' : ' TXT или перетащите их в окно.'}</p></section><section><ListFilter size={22} /><strong>2. Найдите и решите</strong><p>Ищите по тексту и выбирайте категорию. Решение для точного повтора применяется ко всем таким находкам; Ctrl+Z отменяет последнее решение, Ctrl+Y или Ctrl+Shift+Z возвращает его.</p></section><section><FileCheck2 size={22} /><strong>3. Создайте результат</strong><p>По умолчанию скрытые значения заменяются постоянными метками, например [ПОЧТА 1]. В настройках можно выбрать общую метку [СКРЫТО]. Перед сохранением просмотрите план; настольная версия повторно откроет и проверит новый файл.</p></section></div><div className="help-note"><AlertCircle size={19} />Автоматический поиск может пропустить данные. Перед передачей результата другому получателю просмотрите его целиком.</div><button className="button-primary" onClick={() => setPage('work')}><ArrowLeft size={17} /> К обработке</button></div>}
      </main>

      {page === 'work' && active && <aside className="inspector" aria-label="Панель находок">
        <div className="inspector-heading"><span className="inspector-icon"><ShieldCheck size={18} /></span><div><strong>Находки</strong><small>Проверка по документу</small></div><span className="inspector-count">{findings.length}</span><div className="review-history-actions" role="group" aria-label="История решений"><button type="button" onClick={undoDecision} disabled={!canUndo} aria-label="Отменить последнее решение" aria-keyshortcuts="Control+Z Meta+Z" title="Отменить последнее решение · Ctrl+Z"><Undo2 size={16} /></button><button type="button" onClick={redoDecision} disabled={!canRedo} aria-label="Повторить отменённое решение" aria-keyshortcuts="Control+Y Control+Shift+Z Meta+Shift+Z" title="Повторить отменённое решение · Ctrl+Y или Ctrl+Shift+Z"><Redo2 size={16} /></button></div></div>
        {!active || !active.result ? <div className="inspector-empty"><div className="inspector-illustration"><Search size={30} strokeWidth={1.5} /></div><h2>Находки появятся здесь</h2><p>После добавления файла покажем короткие фрагменты с контекстом и сообщим о непроверенных частях.</p><div className="inspector-separator" /><strong>В текущем срезе</strong><div className="scope-row"><span className="scope-dot" /> TXT/DOCX: электронная почта и телефоны</div><div className="scope-row"><span className="scope-dot" /> XML/CSV/JSON: ФИО, адреса и реквизиты по правилам</div><div className="scope-row"><span className="scope-dot" /> Возможные совпадения для ручной проверки</div><div className="scope-row"><span className="scope-dot" /> Повторная проверка сохранённого файла</div></div> : <>
          <div className="inspector-summary"><div><strong>{findings.length - unreviewed}<span> / {findings.length}</span></strong><small>решений принято</small></div><div className="mini-track"><span style={{ width: `${findings.length ? ((findings.length - unreviewed) / findings.length) * 100 : 100}%` }} /></div></div>
          <ReviewBatchAction ready={active.status === 'ready'} plan={batchReviewPlan} onApply={requestBatchReview} buttonRef={batchReviewTrigger} />
          {reviewNotice?.fileKey === active.key && <p className="batch-review-notice" role="status" aria-live="polite">{reviewNotice.message}</p>}
          <div className="filter-line" aria-label="Фильтр находок"><button className={filter === 'all' ? 'active' : ''} onClick={() => { setFilter('all'); setFindingPage(0) }}>Все</button><button className={filter === 'possible' ? 'active' : ''} onClick={() => { setFilter('possible'); setFindingPage(0) }}>Возможные</button><button className={filter === 'certain' ? 'active' : ''} onClick={() => { setFilter('certain'); setFindingPage(0) }}>Уверенные</button><button className={filter === 'unreviewed' ? 'active' : ''} onClick={() => { setFilter('unreviewed'); setFindingPage(0) }}>Без решения</button></div>
          <div className="finding-tools"><label className="finding-search"><Search size={15} /><input ref={searchInput} id="finding-search" type="search" value={searchQuery} onChange={event => { setSearchQuery(event.target.value); setFindingPage(0) }} aria-label="Поиск по находкам" placeholder="Поиск по тексту" /></label><label className="sr-only" htmlFor="finding-category">Категория находок</label><select id="finding-category" value={categoryFilter} onChange={event => { setCategoryFilter(event.target.value as CategoryFilter); setFindingPage(0) }} aria-label="Категория находок"><option value="all">Все категории</option>{Object.entries(categoryNames).map(([category, name]) => <option key={category} value={category}>{name}</option>)}</select></div>
          {unreviewed > 0 && <button type="button" className="next-unreviewed" onClick={nextUnreviewed}>Следующая без решения <ArrowRight size={15} /></button>}
          <div className="findings-range" aria-live="polite">{showFindings.length ? `${currentFindingPage * FINDINGS_PER_PAGE + 1}–${Math.min((currentFindingPage + 1) * FINDINGS_PER_PAGE, showFindings.length)} из ${showFindings.length} по фильтру` : '0 находок по фильтру'}</div>
          <div className="findings-scroll">{showFindings.length ? pageFindings.map(finding => <FindingCard key={finding.id} finding={finding} decision={active.decisions[finding.id]} onDecision={action => decide(finding.id, action)} onShow={() => showInText(finding)} active={activeFindingId === finding.id} previewAvailable={active.preview !== undefined} repeatCount={repeatCounts.get(finding.value) ?? 1} />) : <div className="no-findings"><CheckCircle2 size={24} /><strong>{findings.length ? 'По фильтру ничего нет' : active.blockedReason ? 'Проверка неполная' : 'Совпадений не обнаружено'}</strong><p>{findings.length ? 'Измените запрос или фильтр.' : active.blockedReason ? 'Есть непроверенные части. Отсутствие находок здесь не означает отсутствие данных в файле.' : 'Автоматический поиск не гарантирует отсутствие чувствительных данных. Просмотрите документ перед передачей.'}</p></div>}</div>
          {showFindings.length > FINDINGS_PER_PAGE && <div className="findings-pager" role="group" aria-label="Страницы находок"><button type="button" onClick={() => setFindingPage(currentFindingPage - 1)} disabled={currentFindingPage === 0} aria-label="Предыдущая страница находок"><ArrowLeft size={16} /></button><span>Страница {currentFindingPage + 1} из {findingPageCount}</span><button type="button" onClick={() => setFindingPage(currentFindingPage + 1)} disabled={currentFindingPage >= findingPageCount - 1} aria-label="Следующая страница находок"><ArrowRight size={16} /></button></div>}
          <div className="inspector-foot"><Info size={16} /><span>«Уверенно» означает оценку детектора, а не гарантированную правильность. Решение требуется для всех находок.</span></div>
        </>}
      </aside>}
      {pendingBatchReview && active?.key === pendingBatchReview.fileKey && <div className="loss-backdrop" role="presentation"><div ref={batchReviewDialog} className="loss-dialog" role="dialog" aria-modal="true" aria-labelledby="batch-review-title" tabIndex={-1}><h2 id="batch-review-title">Скрыть все оставшиеся?</h2><p>Будут обработаны {pendingBatchReview.pendingCount} находок без решения в текущем файле, включая другие страницы и категории. Точные повторы учтут прежний выбор; группы с противоречивыми решениями останутся без решения.</p><div className="loss-actions"><button ref={batchReviewCancel} type="button" className="button-secondary" onClick={() => setPendingBatchReview(null)}>Отмена</button><button type="button" className="button-primary" onClick={hidePendingFindings}>Применить решения</button></div></div></div>}
      {pendingLossKey && active?.key === pendingLossKey && <div className="loss-backdrop" role="presentation"><div className="loss-dialog" role="dialog" aria-modal="true" aria-labelledby="loss-title"><h2 id="loss-title">Экспорт DOCX в TXT</h2><p>В результат попадёт только текст документа, таблиц, колонтитулов и заметок. Оформление, изображения, стили и свойства документа не переносятся в TXT. Исходный DOCX останется без изменений. Экспорт начнётся только после выбора папки и повторной проверки результата.</p><div className="loss-actions"><button type="button" className="button-secondary" onClick={() => setPendingLossKey(null)}>Отмена</button><button type="button" className="button-primary" onClick={() => void exportFile(true)}>Понятно, продолжить</button></div></div></div>}
    </div>
  )
}
