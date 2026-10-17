import { invoke } from '@tauri-apps/api/core'
import type { AnalyzeResult, EngineResponse, Finding, ScreenshotGeometry } from './types'

declare global {
  interface Window {
    __TAURI_INTERNALS__?: unknown
  }
}

export const desktop = typeof window !== 'undefined' && !!window.__TAURI_INTERNALS__

export const chooseFiles = async (): Promise<string[]> => {
  if (!desktop) return []
  return (await invoke<string[] | null>('select_files')) ?? []
}

/** Ctrl+V: hands pasted bytes to Rust, which stores them in an app-owned temp folder and registers the path. */
export const pasteFile = async (name: string, dataB64: string): Promise<string> => {
  if (!desktop) throw new Error('PASTE_UNAVAILABLE')
  return invoke<string>('paste_file', { name, dataB64 })
}

export const chooseOutputDirectory = async (): Promise<string | null> => {
  if (!desktop) return null
  return invoke<string | null>('select_output_dir')
}

export const confirmDocxLoss = async (
  sourcePath: string,
  sourceSha256: string,
  manifestDigest: string,
): Promise<boolean> => {
  if (!desktop) return false
  return invoke<boolean>('confirm_docx_loss', { sourcePath, sourceSha256, manifestDigest })
}

export const confirmBinaryLoss = async (
  sourcePath: string,
  sourceSha256: string,
  manifestDigest: string,
  profile: string,
): Promise<boolean> => {
  if (!desktop) return false
  return invoke<boolean>('confirm_binary_loss', { sourcePath, sourceSha256, manifestDigest, profile })
}

export const readPreview = async (path: string): Promise<{ text: string; sha256: string }> =>
  invoke<{ text: string; sha256: string }>('read_preview', { path })

export const readVerifiedOutput = async (path: string): Promise<{ text: string; sha256: string }> =>
  invoke<{ text: string; sha256: string }>('read_verified_output', { path })

export const readVerifiedBinaryOutput = async (path: string): Promise<{ sha256: string; size: number }> =>
  invoke<{ sha256: string; size: number }>('read_verified_binary_output', { path })

export const engineRequest = async (request: Record<string, unknown>): Promise<EngineResponse> =>
  invoke<EngineResponse>('engine_request', { request })

export const requestGeometry = async (path: string): Promise<ScreenshotGeometry> => {
  const response = await engineRequest({ v: 4, op: 'geometry', path })
  if (!response.ok || !('geometry' in response)) throw new Error('GEOMETRY_UNAVAILABLE')
  return response.geometry
}

/** Browser-only interface preview; this is not the document engine or an export verifier. */
export function demoAnalyze(text: string): AnalyzeResult {
  const matches: Array<{ category: Finding['category']; regex: RegExp; confidence: Finding['confidence'] }> = [
    { category: 'email', regex: /[\w.+-]+@[\w.-]+\.[A-Za-zА-Яа-я]{2,}/gu, confidence: 'certain' },
    { category: 'phone', regex: /(?:\+7|8)[\s()\-]*\d{3}[\s()\-]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}/gu, confidence: 'possible' },
  ]
  const findings: Finding[] = []
  for (const { category, regex, confidence } of matches) {
    for (const found of text.matchAll(regex)) {
      const index = found.index ?? 0
      const start = Array.from(text.slice(0, index)).length
      const end = start + Array.from(found[0]).length
      const codepoints = Array.from(text)
      findings.push({
        id: `demo-${category}-${start}`,
        category,
        start,
        end,
        value: found[0],
        context: codepoints.slice(Math.max(0, start - 42), Math.min(codepoints.length, end + 42)).join(''),
        confidence,
        origin: 'visible_text',
        reason: 'demo_pattern',
      })
    }
  }
  findings.sort((a, b) => a.start - b.start)
  return {
    v: 1,
    ok: true,
    document: { sha256: 'demo-only', size: new TextEncoder().encode(text).byteLength, profile: 'txt.utf8.v1', coverage: 'complete' },
    findings,
    uninspected: [],
  }
}
