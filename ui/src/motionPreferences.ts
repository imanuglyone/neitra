export type MotionPreference = 'full' | 'minimal' | 'off'

const MOTION_STORAGE_KEY = 'neitra.motion'

function isMotionPreference(value: unknown): value is MotionPreference {
  return value === 'full' || value === 'minimal' || value === 'off'
}

export function readMotionPreference(): MotionPreference {
  try {
    if (typeof window === 'undefined') return 'full'
    const stored = window.localStorage.getItem(MOTION_STORAGE_KEY)
    return isMotionPreference(stored) ? stored : 'full'
  } catch {
    return 'full'
  }
}

export function persistMotionPreference(preference: MotionPreference): void {
  try {
    if (typeof window !== 'undefined') window.localStorage.setItem(MOTION_STORAGE_KEY, preference)
  } catch {
    // The preference still applies for the current session if storage is unavailable.
  }
}

export function initializeMotionPreference(): MotionPreference {
  const preference = readMotionPreference()
  if (typeof document !== 'undefined') document.documentElement.dataset.motion = preference
  return preference
}
