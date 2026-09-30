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

export interface EngineFailure {
  v: 1
  ok: false
  error: { code: string; message: string }
}

export type EngineResponse = AnalyzeResult | ExportResult | EngineFailure

export interface FileEntry {
  key: string
  name: string
  path: string
  size?: number
  source?: File
  status: 'queued' | 'analyzing' | 'ready' | 'unsupported' | 'error' | 'exporting' | 'exported'
  result?: AnalyzeResult
  decisions: Record<string, Decision>
  preview?: string
  previewError?: string
  error?: string
  exportResult?: ExportResult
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
