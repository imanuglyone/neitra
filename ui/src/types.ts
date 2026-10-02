export type Category = 'email' | 'phone' | 'inn' | 'snils' | 'person'
export type Confidence = 'certain' | 'possible'
export type Decision = 'redact' | 'keep'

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
  manifest: { schema: 1; root_id: string; nodes: unknown[] }
  texts: { id: string; surface_id: string; text: string }[]
  spans: { id: string; surface_id: string; logical_text_id: string; start: number; end: number }[]
  findings: {
    id: string; category: Category; span_ids: string[]; value: string; context: string
    confidence: Confidence; origin: string; reason: string
  }[]
  uninspected: { surface_id: string; code: string }[]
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
    check: { status: 'passed' | 'failed'; residual_findings: number; reopened: boolean }
  }
}

export interface EngineFailure {
  v: 1 | 2
  ok: false
  error: { code: string; message: string }
}

export type EngineResponse = AnalyzeResult | AnalyzeV2 | ExportResult | ExportV2 | EngineFailure

export interface FileEntry {
  key: string
  name: string
  path: string
  size?: number
  source?: File
  status: 'queued' | 'analyzing' | 'ready' | 'unsupported' | 'error' | 'exporting' | 'exported'
  result?: AnalyzeResult | AnalyzeV2
  displayFindings?: Finding[]
  blockedReason?: string
  decisions: Record<string, Decision>
  preview?: string
  previewError?: string
  error?: string
  exportResult?: ExportResult | ExportV2
  verifiedPreview?: string
  verifiedPreviewError?: string
}

export const categoryNames: Record<Category, string> = {
  email: 'Электронная почта',
  phone: 'Телефон',
  inn: 'ИНН',
  snils: 'СНИЛС',
  person: 'ФИО',
}
