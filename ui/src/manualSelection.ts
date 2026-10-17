import type { Category, Finding, ManualRedaction } from './types'

export interface SelectionSurface {
  id: string
  location: string
  text: string
  base: number
}

export interface ManualSelection {
  range: ManualRedaction
  globalStart: number
  globalEnd: number
  surface: SelectionSurface
}

export type ManualSelectionResult =
  | { ok: true; selection: ManualSelection }
  | { ok: false; message: string }

function codepointLength(value: string): number {
  return Array.from(value).length
}

function offsetAtPoint(root: HTMLElement, node: Node, offset: number): number {
  const before = document.createRange()
  before.selectNodeContents(root)
  before.setEnd(node, offset)
  return codepointLength(before.toString())
}

export function surfaceForOffsets(
  globalStart: number,
  globalEnd: number,
  surfaces: readonly SelectionSurface[],
): SelectionSurface | null {
  if (!Number.isInteger(globalStart) || !Number.isInteger(globalEnd) || globalEnd <= globalStart) return null
  return surfaces.find(candidate => {
    const surfaceEnd = candidate.base + codepointLength(candidate.text)
    return globalStart >= candidate.base && globalEnd <= surfaceEnd
  }) ?? null
}

export function getSelectionOffsets(root: HTMLElement): { anchor: number; focus: number } | null {
  const selection = window.getSelection()
  if (!selection?.anchorNode || !selection.focusNode ||
      !root.contains(selection.anchorNode) || !root.contains(selection.focusNode)) return null
  try {
    return {
      anchor: offsetAtPoint(root, selection.anchorNode, selection.anchorOffset),
      focus: offsetAtPoint(root, selection.focusNode, selection.focusOffset),
    }
  } catch {
    return null
  }
}

/** Read the current DOM selection as Unicode codepoint offsets in the rendered preview. */
export function readManualSelection(
  root: HTMLElement,
  surfaces: readonly SelectionSurface[],
): ManualSelectionResult {
  const selection = window.getSelection()
  if (!selection || selection.isCollapsed || selection.rangeCount === 0) {
    return { ok: false, message: 'Сначала выделите текст в оригинале.' }
  }
  const domRange = selection.getRangeAt(0)
  if (!root.contains(domRange.startContainer) || !root.contains(domRange.endContainer)) {
    return { ok: false, message: 'Выделите текст только в предпросмотре оригинала.' }
  }

  try {
    const globalStart = offsetAtPoint(root, domRange.startContainer, domRange.startOffset)
    const globalEnd = offsetAtPoint(root, domRange.endContainer, domRange.endOffset)
    if (globalEnd <= globalStart) return { ok: false, message: 'Выделите непустой фрагмент текста.' }
    const surface = surfaceForOffsets(globalStart, globalEnd, surfaces)
    if (!surface) {
      return { ok: false, message: 'Выделение пересекает границу поля или фрагмента. Выделите текст внутри одного поля.' }
    }
    const start = globalStart - surface.base
    const end = globalEnd - surface.base
    const excerpt = Array.from(surface.text).slice(start, end).join('')
    if (!/\S/u.test(excerpt)) return { ok: false, message: 'Выделение содержит только пробелы.' }
    return {
      ok: true,
      selection: { range: { surface_id: surface.id, start, end }, globalStart, globalEnd, surface },
    }
  } catch {
    return { ok: false, message: 'Не удалось прочитать выделение. Выделите текст в оригинале ещё раз.' }
  }
}

export function manualFindingId(range: ManualRedaction): string {
  return `manual:${range.surface_id}:${range.start}:${range.end}`
}

export function validateManualRange(
  range: ManualRedaction,
  surfaces: readonly SelectionSurface[],
  findings: readonly Finding[],
  existing: readonly ManualRedaction[],
): string | null {
  const surface = surfaces.find(candidate => candidate.id === range.surface_id)
  if (!surface) return 'Поле выделения больше не доступно. Добавьте файл заново.'
  const length = codepointLength(surface.text)
  if (!Number.isInteger(range.start) || !Number.isInteger(range.end) || range.start < 0 || range.end <= range.start || range.end > length) {
    return 'Выделение не совпадает с текстом предпросмотра. Выделите фрагмент ещё раз.'
  }
  const excerpt = Array.from(surface.text).slice(range.start, range.end).join('')
  if (!/\S/u.test(excerpt)) return 'Выделение содержит только пробелы.'
  const globalStart = surface.base + range.start
  const globalEnd = surface.base + range.end
  if (findings.some(finding => globalStart < finding.end && finding.start < globalEnd)) {
    return 'Выделение пересекает автоматическую или ручную находку. Выберите другой фрагмент.'
  }
  if (existing.some(item => item.surface_id === range.surface_id && range.start < item.end && item.start < range.end)) {
    return 'Выделение пересекает уже добавленное ручное выделение.'
  }
  if (existing.some(item => manualFindingId(item) === manualFindingId(range))) {
    return 'Это ручное выделение уже добавлено.'
  }
  if (existing.length >= 1000) return 'Можно добавить не более 1000 ручных выделений в один документ.'
  return null
}

const CATEGORY_LABELS: ReadonlyArray<readonly [Category, readonly string[]]> = [
  ['passport', ['паспорт', 'серия', 'серии', 'код подразделения']],
  ['inn', ['инн']],
  ['snils', ['снилс']],
  ['ogrn', ['огрн']],
  ['kpp', ['кпп']],
  ['phone', ['телефон', 'тел.', 'тел:', 'моб', 'факс']],
  ['email', ['почта', 'e-mail', 'email', 'эл. почт']],
  ['url', ['сайт', 'ссылка', 'url', 'http']],
  ['ip', ['ip-адрес', 'ip адрес', 'ip:', 'айпи']],
  ['address', ['адрес', 'проживает', 'зарегистрирован']],
  ['birthdate', ['дата рождения', 'родился', 'родилась', 'г.р.']],
  ['account', ['р/с', 'расчетный', 'расчётный', 'сч.', 'счет', 'счёт', 'карта']],
  ['vehicle', ['госномер', 'гос. номер', 'vin', 'автомобиль']],
  ['organization', ['организация', 'ооо', 'оао', 'пао', 'зао']],
  ['person', ['фио', 'ф.и.о', 'фамилия', 'имя', 'отчество', 'получатель', 'директор', 'подпись']],
  ['document', ['выдан']],
]
const NAME_WORD = /^(?:[А-ЯЁ][а-яё-]+\.?|(?:[А-ЯЁ]\.?){1,3})$/u

/** Mirrors engine/neitra_engine/manual.py:infer_category (offsets are code points). */
export function inferCategory(chars: readonly string[], start: number, end: number): Category {
  const selected = chars.slice(start, end).join('')
  const before = chars.slice(Math.max(0, start - 40), start).join('').toLowerCase()
  let best: Category | null = null
  let bestEnd = -1
  for (const [category, words] of CATEGORY_LABELS) {
    for (const word of words) {
      const at = before.lastIndexOf(word)
      if (at >= 0 && at + word.length > bestEnd) { best = category; bestEnd = at + word.length }
    }
  }
  if (best) return best
  const compact = selected.replace(/\s+/gu, '')
  if (selected.includes('@')) return 'email'
  const digits = (compact.match(/\p{Nd}/gu) ?? []).length
  if (compact && digits / Array.from(compact).length >= 0.6) {
    if (digits === 20) return 'account'
    if (digits === 11 && '78'.includes(compact.replace(/^\+/, '')[0])) return 'phone'
    if (digits === 10 || digits === 12) return 'inn'
    return 'document'
  }
  const words = selected.split(/\s+/u).filter(Boolean)
  if (words.length >= 1 && words.length <= 3 && words.every(word => NAME_WORD.test(word)) &&
      (words.length > 1 || words[0].endsWith('.'))) return 'person'
  return 'document'
}

export function makeManualFinding(selection: ManualSelection): Finding {
  const { range, globalStart, globalEnd, surface } = selection
  const chars = Array.from(surface.text)
  return {
    id: manualFindingId(range),
    category: inferCategory(chars, range.start, range.end),
    start: globalStart,
    end: globalEnd,
    value: chars.slice(range.start, range.end).join(''),
    context: chars.slice(Math.max(0, range.start - 42), Math.min(chars.length, range.end + 42)).join(''),
    confidence: 'possible',
    origin: 'visible_text',
    reason: 'manual.selection.v1',
    location: surface.location,
  }
}

function textNodes(root: HTMLElement): Text[] {
  const nodes: Text[] = []
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
  let node: Node | null
  while ((node = walker.nextNode())) nodes.push(node as Text)
  return nodes
}

function pointAtCodepoint(root: HTMLElement, offset: number): { node: Text; offset: number } | null {
  let remaining = offset
  const nodes = textNodes(root)
  for (const node of nodes) {
    const chars = Array.from(node.data)
    if (remaining <= chars.length) {
      return { node, offset: chars.slice(0, remaining).join('').length }
    }
    remaining -= chars.length
  }
  const last = nodes.at(-1)
  return last ? { node: last, offset: last.data.length } : null
}

/** Set an accessible caret or range without making the preview editable. */
export function setTextSelection(root: HTMLElement, anchor: number, focus: number): boolean {
  const anchorPoint = pointAtCodepoint(root, anchor)
  const focusPoint = pointAtCodepoint(root, focus)
  const selection = window.getSelection()
  if (!anchorPoint || !focusPoint || !selection) return false
  selection.removeAllRanges()
  if (typeof selection.extend === 'function') {
    selection.collapse(anchorPoint.node, anchorPoint.offset)
    selection.extend(focusPoint.node, focusPoint.offset)
  } else {
    const range = document.createRange()
    const before = anchor <= focus ? anchorPoint : focusPoint
    const after = anchor <= focus ? focusPoint : anchorPoint
    range.setStart(before.node, before.offset)
    range.setEnd(after.node, after.offset)
    selection.addRange(range)
  }
  return true
}
