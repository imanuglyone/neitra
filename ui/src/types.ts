export type Category = 'email' | 'phone' | 'inn' | 'snils' | 'person' | 'address' | 'passport' | 'birthdate' | 'account' | 'organization' | 'ogrn' | 'kpp' | 'document' | 'vehicle' | 'ip' | 'url'
/** [left, top, right, bottom] in source-image pixels, integers. */
export type PixelArea = [number, number, number, number]
export type Confidence = 'certain' | 'possible'
export type Decision = 'redact' | 'keep'
export type ReplacementMode = 'mask' | 'labels.v1'

export interface Finding {
  id: string
  category: Category
  start: number
  end: number
  value: string
  context: string
  confidence: Confidence
  origin: 'visible_text'
  reason: string
  location?: string
}

export interface AnalyzeResult {
  v: 1
  ok: true
  document: { sha256: string; size: number; profile: 'txt.utf8.v1'; coverage: 'complete' }
  findings: Finding[]
  uninspected: string[]
}

export interface AnalyzeV2 {
  v: 2
  ok: true
  document: {
    sha256: string
    size: number
    profile: string
    coverage: 'complete' | 'incomplete'
    export_allowed: boolean
    block_codes: string[]
    manifest_digest: string
  }
  manifest: SurfaceManifest
  texts: { id: string; surface_id: string; text: string }[]
  spans: SpanV2[]
  findings: {
    id: string; category: Category; span_ids: string[]; value: string; context: string
    confidence: Confidence; origin: string; reason: string
  }[]
  uninspected: UninspectedSurface[]
}

export type SurfaceCoverage = 'inspected' | 'opaque' | 'unsupported' | 'error' | 'excluded_by_policy'

export interface SurfaceNode {
  id: string
  parent_id: string | null
  structural_path: string
  ordinal: number
  kind: string
  declared_type: string | null
  detected_type: string | null
  size: number | null
  sha256: string | null
  visibility: 'visible' | 'hidden' | 'metadata' | 'unknown'
  coverage: SurfaceCoverage
  extractor: string
  block_code: string | null
  links: SurfaceLink[]
}

export interface SurfaceLink {
  target_id: string | null
  external_target: string | null
  status: 'external' | 'resolved' | 'unresolved'
}

export interface SurfaceManifest {
  schema: 1
  root_id: string
  nodes: SurfaceNode[]
}

export interface SourceRangeV2 {
  node_path: string
  start: number
  end: number
}

export interface SpanV2 {
  id: string
  surface_id: string
  channel: string
  logical_text_id: string
  start: number
  end: number
  source_ranges: SourceRangeV2[]
  location: { type: string; part?: string; node_indices?: number[] }
  normalization_version: string
}

export interface UninspectedSurface {
  surface_id: string
  code: string
}

export interface PartCheckV2 {
  source_surface_id: string
  disposition: 'retained_verified' | 'replaced_verified' | 'removed_by_declared_policy' | 'blocked'
  output_surface_ids: string[]
  checks: string[]
}

export interface OutputCheckV2 {
  status: 'passed' | 'failed'
  source_sha256: string
  output_sha256: string | null
  output_profile: string
  verifier: string
  reopened: boolean
  part_checks: PartCheckV2[]
  residual_findings: number
  declared_losses: string[]
  failure_codes: string[]
}

export interface ExportResult {
  v: 1
  ok: true
  output: {
    path: string
    sha256: string
    profile: 'txt.utf8.v1'
    check: 'passed'
    redacted: number
    kept: number
    residual_findings: number
  }
}

export interface ExportV2 {
  v: 2
  ok: true
  output: {
    path: string; sha256: string; profile: string; redacted: number; kept: number
    check: OutputCheckV2
  }
}

export interface StructuredFinding extends Finding {
  surface_id: string
  local_start: number
  local_end: number
}

export interface AnalyzeStructured {
  v: 3
  ok: true
  document: { sha256: string; size: number; profile: string; coverage: 'complete'; export_allowed: true }
  preview: string
  findings: StructuredFinding[]
  surfaces: { id: string; location: string; text: string }[]
  manifest_digest: string
}

export interface AnalyzeV4 {
  v: 4
  ok: true
  document: {
    sha256: string; size: number; profile: string; coverage: 'complete' | 'incomplete'
    export_allowed: boolean; block_codes: string[]
  }
  preview: string
  findings: StructuredFinding[]
  surfaces: { id: string; location: string; text: string }[]
  manifest_digest: string
  declared_losses: string[]
  warnings: string[]
}

export interface ExportStructured {
  v: 3
  ok: true
  output: {
    path: string; sha256: string; profile: string; verified: true; reopened: true
    source_sha256: string; manifest_digest: string; redacted: number; kept: number
    residual_findings: number; declared_losses: string[]
  }
}

export interface ExportV4 {
  v: 4
  ok: true
  output: {
    path: string; sha256: string; profile: string; verified: true; reopened: true
    source_sha256: string; manifest_digest: string; redacted: number; kept: number
    residual_findings: number; declared_losses: string[]
  }
}

/** Display-only map of OCR characters to source pixels; never authorises an edit. */
export interface ScreenshotGeometry {
  width: number
  height: number
  image_mime: 'image/png' | 'image/jpeg'
  image_b64: string
  source_sha256: string
  /** Per surface: four numbers per codepoint, or -1 x4 when a space has no box. */
  surfaces: { id: string; boxes: number[] }[]
}

export interface GeometryResponse {
  v: 4
  ok: true
  geometry: ScreenshotGeometry
}

export interface ManualRedaction {
  surface_id: string
  start: number
  end: number
}

export interface EngineFailure {
  v: 1 | 2 | 3 | 4
  ok: false
  error: { code: string; message: string }
}

export type EngineResponse = GeometryResponse | AnalyzeResult | AnalyzeV2 | AnalyzeStructured | AnalyzeV4 | ExportResult | ExportV2 | ExportStructured | ExportV4 | EngineFailure

export interface FileEntry {
  key: string
  name: string
  path: string
  size?: number
  source?: File
  status: 'queued' | 'analyzing' | 'ready' | 'unsupported' | 'error' | 'exporting' | 'exported'
  result?: AnalyzeResult | AnalyzeV2 | AnalyzeStructured | AnalyzeV4
  displayFindings?: Finding[]
  blockedReason?: string
  decisions: Record<string, Decision>
  manualRedactions?: ManualRedaction[]
  /** Pixel rectangles hidden by hand on a screenshot (handwriting, stamps, unreadable text). */
  manualAreas?: PixelArea[]
  preview?: string
  previewError?: string
  error?: string
  exportResult?: ExportResult | ExportV2 | ExportStructured | ExportV4
  verifiedPreview?: string
  verifiedPreviewError?: string
  verifiedBinary?: { sha256: string; size: number }
  geometry?: ScreenshotGeometry
  geometryError?: string
}

export const categoryNames: Record<Category, string> = {
  email: 'Электронная почта',
  phone: 'Телефон',
  inn: 'ИНН',
  snils: 'СНИЛС',
  person: 'ФИО',
  address: 'Адрес',
  passport: 'Документ',
  birthdate: 'Дата рождения',
  account: 'Банковский счёт',
  organization: 'Организация',
  ogrn: 'ОГРН',
  kpp: 'КПП',
  document: 'Реквизиты документа',
  vehicle: 'Транспорт',
  ip: 'IP-адрес',
  url: 'Ссылка',
}
