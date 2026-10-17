import { useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type PointerEvent as ReactPointerEvent } from 'react'
import { Maximize2, MousePointer2, Minimize2, PenLine } from 'lucide-react'
import { categoryNames, type Decision, type Finding, type ManualRedaction, type ReplacementMode, type ScreenshotGeometry } from './types'
import type { SelectionSurface } from './manualSelection'

/** [left, top, right, bottom] in source-image pixels. */
export type Rect = [number, number, number, number]

const DRAG_THRESHOLD_PX = 5

/** Union of the character boxes of [start, end); null when none is mapped. */
export function rectForRange(boxes: readonly number[], start: number, end: number): Rect | null {
  let rect: Rect | null = null
  for (let index = start; index < end; index += 1) {
    const base = index * 4
    if (base + 3 >= boxes.length || boxes[base] < 0) continue
    const [x0, y0, x1, y1] = [boxes[base], boxes[base + 1], boxes[base + 2], boxes[base + 3]]
    rect = rect ? [Math.min(rect[0], x0), Math.min(rect[1], y0), Math.max(rect[2], x1), Math.max(rect[3], y1)] : [x0, y0, x1, y1]
  }
  return rect
}

/** Geometry is display-only; reject it unless it describes exactly the analysed text. */
export function geometryMatches(
  geometry: ScreenshotGeometry,
  surfaces: readonly { id: string; text: string }[],
  sha256: string,
): boolean {
  if (geometry.source_sha256 !== sha256 || geometry.surfaces.length !== surfaces.length) return false
  const byId = new Map(geometry.surfaces.map(item => [item.id, item.boxes]))
  if (byId.size !== surfaces.length) return false
  return surfaces.every(surface => byId.get(surface.id)?.length === Array.from(surface.text).length * 4)
}

export function findingRects(
  geometry: ScreenshotGeometry,
  surfaces: readonly SelectionSurface[],
  findings: readonly Finding[],
): Map<string, Rect> {
  const boxesById = new Map(geometry.surfaces.map(item => [item.id, item.boxes]))
  const result = new Map<string, Rect>()
  for (const finding of findings) {
    const surface = surfaces.find(candidate => finding.start >= candidate.base &&
      finding.end <= candidate.base + Array.from(candidate.text).length)
    const boxes = surface && boxesById.get(surface.id)
    if (!surface || !boxes) continue
    const rect = rectForRange(boxes, finding.start - surface.base, finding.end - surface.base)
    if (rect) result.set(finding.id, rect)
  }
  return result
}

export interface AreaPlan {
  /** Existing findings the area touches; they should all be hidden. */
  touched: string[]
  /** New manual ranges for text in the area that no finding covers yet. */
  ranges: ManualRedaction[]
}

/** Turn a mouse-drawn rectangle into decisions on findings and new manual ranges. */
export function planAreaSelection(
  geometry: ScreenshotGeometry,
  surfaces: readonly SelectionSurface[],
  findings: readonly Finding[],
  area: Rect,
): AreaPlan {
  const boxesById = new Map(geometry.surfaces.map(item => [item.id, item.boxes]))
  const touched = new Set<string>()
  const ranges: ManualRedaction[] = []
  for (const surface of surfaces) {
    const boxes = boxesById.get(surface.id)
    if (!boxes) continue
    const chars = Array.from(surface.text)
    const selected = new Set<number>()
    for (let index = 0; index < chars.length; index += 1) {
      if (boxes[index * 4] < 0) continue
      const cx = (boxes[index * 4] + boxes[index * 4 + 2]) / 2
      const cy = (boxes[index * 4 + 1] + boxes[index * 4 + 3]) / 2
      if (cx >= area[0] && cx <= area[2] && cy >= area[1] && cy <= area[3]) selected.add(index)
    }
    if (!selected.size) continue
    const blocked = new Set<number>()
    for (const finding of findings) {
      const start = Math.max(0, finding.start - surface.base)
      const end = Math.min(chars.length, finding.end - surface.base)
      if (end <= start) continue
      for (let index = start; index < end; index += 1) {
        blocked.add(index)
        if (selected.has(index)) touched.add(finding.id)
      }
    }
    const free = [...selected].filter(index => !blocked.has(index)).sort((a, b) => a - b)
    let runStart = -1
    let previous = -1
    const flush = () => {
      if (runStart < 0) return
      let from = runStart
      let to = previous + 1
      while (from < to && /\s/u.test(chars[from])) from += 1
      while (to > from && /\s/u.test(chars[to - 1])) to -= 1
      if (to > from) ranges.push({ surface_id: surface.id, start: from, end: to })
      runStart = -1
    }
    for (const index of free) {
      // Bridge single gaps made only of spaces so "Иванов Пётр" stays one range.
      // A wide gap is a table column boundary, so it starts a new range.
      const narrow = (at: number) => boxes[at * 4] < 0 || boxes[at * 4 + 2] - boxes[at * 4] <= 0.9 * (boxes[at * 4 + 3] - boxes[at * 4 + 1])
      const gap = previous >= 0 && index - previous > 1 &&
        chars.slice(previous + 1, index).every((char, offset) => /\s/u.test(char) && !blocked.has(previous + 1 + offset) && narrow(previous + 1 + offset))
      if (runStart >= 0 && index !== previous + 1 && !gap) flush()
      if (runStart < 0) runStart = index
      previous = index
    }
    flush()
  }
  return { touched: [...touched], ranges }
}

function clamp(value: number, low: number, high: number): number {
  return Math.min(high, Math.max(low, value))
}

export interface ScreenshotReviewProps {
  geometry: ScreenshotGeometry
  surfaces: readonly SelectionSurface[]
  findings: readonly Finding[]
  decisions: Record<string, Decision>
  view: 'before' | 'after'
  activeFindingId?: string
  replacementMode: ReplacementMode
  replacementLabels?: ReadonlyMap<string, string>
  editable: boolean
  onToggle: (findingId: string) => void
  onSelectArea: (area: Rect) => void
  /** Hand-drawn pixel areas (always hidden) and the callbacks to add or remove them. */
  areas?: readonly Rect[]
  onAddArea?: (area: Rect) => void
}

export default function ScreenshotReview({
  geometry, surfaces, findings, decisions, view, activeFindingId, replacementMode, replacementLabels,
  editable, onToggle, onSelectArea, areas = [], onAddArea,
}: ScreenshotReviewProps) {
  const svg = useRef<SVGSVGElement>(null)
  const start = useRef<{ x: number; y: number; cx: number; cy: number } | null>(null)
  const suppressClick = useRef(false)
  const [marquee, setMarquee] = useState<Rect | null>(null)
  const [fit, setFit] = useState(true)
  const [pixelMode, setPixelMode] = useState(false)
  const selectArea = useRef(onSelectArea)
  selectArea.current = onSelectArea
  const addArea = useRef(onAddArea)
  addArea.current = onAddArea
  const pixelRef = useRef(pixelMode)
  pixelRef.current = pixelMode
  const dragging = marquee !== null
  const { width, height } = geometry
  const rects = useMemo(() => findingRects(geometry, surfaces, findings), [geometry, surfaces, findings])
  const href = useMemo(() => `data:${geometry.image_mime};base64,${geometry.image_b64}`, [geometry])

  const toImage = (clientX: number, clientY: number): [number, number] => {
    const bounds = svg.current?.getBoundingClientRect()
    if (!bounds || !bounds.width || !bounds.height) return [0, 0]
    return [clamp((clientX - bounds.left) / bounds.width * width, 0, width),
      clamp((clientY - bounds.top) / bounds.height * height, 0, height)]
  }

  useEffect(() => {
    if (!dragging) return
    const move = (event: PointerEvent) => {
      const origin = start.current
      if (!origin) return
      if (Math.hypot(event.clientX - origin.cx, event.clientY - origin.cy) < DRAG_THRESHOLD_PX && !suppressClick.current) return
      suppressClick.current = true
      const [x, y] = toImage(event.clientX, event.clientY)
      setMarquee([Math.min(origin.x, x), Math.min(origin.y, y), Math.max(origin.x, x), Math.max(origin.y, y)])
    }
    const finish = (event: PointerEvent) => {
      const origin = start.current
      start.current = null
      if (origin && suppressClick.current) {
        const [x, y] = toImage(event.clientX, event.clientY)
        const rect: Rect = [Math.min(origin.x, x), Math.min(origin.y, y), Math.max(origin.x, x), Math.max(origin.y, y)]
        // Pixel mode (or Shift) paints over the picture itself, even where OCR found no text.
        if ((pixelRef.current || event.shiftKey) && addArea.current) addArea.current(rect)
        else selectArea.current(rect)
        window.setTimeout(() => { suppressClick.current = false }, 0)
      }
      setMarquee(null)
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', finish)
    window.addEventListener('pointercancel', finish)
    return () => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', finish)
      window.removeEventListener('pointercancel', finish)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dragging])

  const onPointerDown = (event: ReactPointerEvent<SVGSVGElement>) => {
    if (!editable || event.button !== 0) return
    const [x, y] = toImage(event.clientX, event.clientY)
    start.current = { x, y, cx: event.clientX, cy: event.clientY }
    suppressClick.current = false
    // A zero-size marquee switches on the window listeners.
    setMarquee([x, y, x, y])
  }

  const toggle = (id: string) => {
    if (!editable || suppressClick.current) return
    onToggle(id)
  }
  const onKeyDown = (event: ReactKeyboardEvent<SVGGElement>, id: string) => {
    if (event.key !== 'Enter' && event.key !== ' ') return
    event.preventDefault()
    toggle(id)
  }

  return <div className="shot-review">
    <div className="shot-toolbar">
      <span><MousePointer2 size={14} /> {editable
        ? pixelMode
          ? 'Протяните мышью по месту, которое нужно закрасить: рукописный текст, печать, подпись.'
          : 'Нажмите на рамку, чтобы скрыть или оставить. Протяните мышью, чтобы скрыть область. С Shift область закрашивается как есть.'
        : 'Просмотр без изменений.'}</span>
      {editable && onAddArea && <button type="button" className="shot-zoom" onClick={() => setPixelMode(value => !value)} aria-pressed={pixelMode}
        title="Закрасить любое место на картинке, даже если текст там не распознан">
        <PenLine size={14} /> {pixelMode ? 'Режим: закрасить место' : 'Закрасить место'}
      </button>}
      <button type="button" className="shot-zoom" onClick={() => setFit(value => !value)} aria-pressed={!fit}>
        {fit ? <><Maximize2 size={14} /> Реальный размер</> : <><Minimize2 size={14} /> По ширине</>}
      </button>
    </div>
    <div className={fit ? 'shot-stage shot-fit' : 'shot-stage'}>
      <svg ref={svg} className={editable ? 'shot-svg is-editable' : 'shot-svg'} viewBox={`0 0 ${width} ${height}`}
        width={fit ? undefined : width} height={fit ? undefined : height} role="group"
        aria-label="Скриншот с найденными данными" onPointerDown={onPointerDown}>
        <image href={href} x="0" y="0" width={width} height={height} />
        {findings.map(finding => {
          const rect = rects.get(finding.id)
          if (!rect) return null
          const decision = decisions[finding.id]
          const pad = 2
          const x = rect[0] - pad, y = rect[1] - pad, w = rect[2] - rect[0] + pad * 2, h = rect[3] - rect[1] + pad * 2
          const replaced = view === 'after' && decision === 'redact'
          const label = replacementMode === 'labels.v1' ? replacementLabels?.get(finding.id) ?? '[СКРЫТО]' : '[СКРЫТО]'
          const fontSize = Math.max(6, Math.min(h * 0.74, 28))
          const tight = label.length * fontSize * 0.56 > w - 4
          const state = decision === 'redact' ? 'redact' : decision === 'keep' ? 'keep' : 'pending'
          const name = `${finding.reason === 'manual.selection.v1' ? 'Ручное выделение' : categoryNames[finding.category] ?? finding.category}: ${decision === 'redact' ? 'скрыть' : decision === 'keep' ? 'оставить' : 'решение не принято'}`
          return <g key={finding.id} className={`shot-box shot-${state}${replaced ? ' is-replaced' : ''}${finding.id === activeFindingId ? ' is-active' : ''}`}
            role="button" tabIndex={editable ? 0 : -1} aria-pressed={decision === 'redact'} aria-label={name}
            onClick={() => toggle(finding.id)} onKeyDown={event => onKeyDown(event, finding.id)}>
            <title>{name}</title>
            <rect x={x} y={y} width={w} height={h} rx={3} />
            {replaced && <text x={x + w / 2} y={y + h / 2} fontSize={fontSize} textAnchor="middle" dominantBaseline="central"
              textLength={tight ? Math.max(4, w - 4) : undefined} lengthAdjust={tight ? 'spacingAndGlyphs' : undefined}>{label}</text>}
          </g>
        })}
        {areas.map((area, index) => {
          const hidden = view === 'after'
          return <g key={`area-${index}`} className={`shot-area${hidden ? ' is-hidden' : ''}`} aria-label={`Закрашенная область ${index + 1}`}>
            <title>{`Закрашенная область ${index + 1}`}</title>
            <rect x={area[0]} y={area[1]} width={area[2] - area[0]} height={area[3] - area[1]} rx={3} />
          </g>
        })}
        {marquee && <rect className="shot-marquee" x={marquee[0]} y={marquee[1]}
          width={marquee[2] - marquee[0]} height={marquee[3] - marquee[1]} />}
      </svg>
    </div>
  </div>
}
