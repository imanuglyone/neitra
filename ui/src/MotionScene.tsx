import { useId } from 'react'

/** Decorative illustration of a source document passing through protection. */
export default function MotionScene() {
  const prefix = useId().replace(/:/g, '')
  const glowId = `${prefix}-glow`
  const paperId = `${prefix}-paper`
  const shieldId = `${prefix}-shield`
  const safeId = `${prefix}-safe`

  return (
    <div className="motion-scene" aria-hidden="true">
      <svg className="motion-scene-art" viewBox="0 0 420 300" focusable="false" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <radialGradient id={glowId} cx="50%" cy="50%" r="50%">
            <stop offset="0" stopColor="#b8a3ff" stopOpacity=".43" />
            <stop offset=".58" stopColor="#d9ceff" stopOpacity=".22" />
            <stop offset="1" stopColor="#ebe6ff" stopOpacity="0" />
          </radialGradient>
          <linearGradient id={paperId} x1="0" y1="0" x2="1" y2="1">
            <stop stopColor="#fff" />
            <stop offset="1" stopColor="#f4f0ff" />
          </linearGradient>
          <linearGradient id={shieldId} x1="0" y1="0" x2="1" y2="1">
            <stop stopColor="#8c70ed" />
            <stop offset="1" stopColor="#6448c4" />
          </linearGradient>
          <linearGradient id={safeId} x1="0" y1="0" x2="1" y2="1">
            <stop stopColor="#f6f3ff" />
            <stop offset="1" stopColor="#eae3ff" />
          </linearGradient>
          <filter id={`${prefix}-shadow`} x="-25%" y="-20%" width="150%" height="160%">
            <feDropShadow dx="0" dy="12" stdDeviation="10" floodColor="#6650a8" floodOpacity=".14" />
          </filter>
          <marker id={`${prefix}-arrow`} viewBox="0 0 8 8" refX="6.5" refY="4" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M1 1 7 4 1 7" fill="none" stroke="#9a83e8" strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.5" />
          </marker>
        </defs>

        <ellipse className="motion-scene-glow" cx="210" cy="150" rx="198" ry="135" fill={`url(#${glowId})`} />
        <ellipse className="motion-orbit" cx="210" cy="151" rx="185" ry="112" fill="none" stroke="#aa98e8" strokeDasharray="2 7" strokeLinecap="round" strokeOpacity=".44" />
        <circle className="motion-orbit-dot" cx="54" cy="177" r="4" fill="#a48be9" />
        <circle className="motion-orbit-dot" cx="353" cy="92" r="3" fill="#c3b3f3" />
        <circle className="motion-orbit-dot" cx="292" cy="258" r="3.5" fill="#aa92ee" />

        <path className="motion-flow motion-flow-in" d="M133 149 C151 149 152 139 171 139" fill="none" stroke="#9a83e8" strokeDasharray="4 5" strokeLinecap="round" strokeWidth="2" markerEnd={`url(#${prefix}-arrow)`} />
        <path className="motion-flow motion-flow-out" d="M249 139 C267 139 268 149 286 149" fill="none" stroke="#9a83e8" strokeDasharray="4 5" strokeLinecap="round" strokeWidth="2" markerEnd={`url(#${prefix}-arrow)`} />

        <g className="motion-document" filter={`url(#${prefix}-shadow)`}>
          <path d="M38 77a15 15 0 0 1 15-15h58l29 29v127a15 15 0 0 1-15 15H53a15 15 0 0 1-15-15V77Z" fill={`url(#${paperId})`} stroke="#d9d0f2" strokeWidth="1.5" />
          <path className="motion-document-fold" d="M111 62v20a9 9 0 0 0 9 9h20" fill="#ebe5fb" stroke="#d9d0f2" strokeWidth="1.5" />
          <rect x="55" y="107" width="69" height="8" rx="4" fill="#d6cff0" />
          <rect x="55" y="126" width="54" height="7" rx="3.5" fill="#e5e0f3" />
          <rect x="55" y="150" width="15" height="15" rx="4" fill="#eee9fb" />
          <path className="motion-glyph" d="M59 157.5h7" stroke="#9580dc" strokeLinecap="round" strokeWidth="1.7" />
          <rect x="77" y="154" width="47" height="7" rx="3.5" fill="#cfc5ed" />
          <rect x="55" y="177" width="15" height="15" rx="4" fill="#eee9fb" />
          <path className="motion-glyph" d="M59 184.5h7" stroke="#9580dc" strokeLinecap="round" strokeWidth="1.7" />
          <rect x="77" y="181" width="36" height="7" rx="3.5" fill="#d7d0ef" />
          <rect className="motion-highlight" x="52" y="149" width="76" height="18" rx="7" fill="#e8e1ff" fillOpacity=".58" />
        </g>

        <g className="motion-shield" filter={`url(#${prefix}-shadow)`}>
          <circle className="motion-shield-halo" cx="210" cy="138" r="62" fill="#e8e0ff" fillOpacity=".74" />
          <path d="M210 76 254 93v35c0 31-20 54-44 66-24-12-44-35-44-66V93l44-17Z" fill={`url(#${shieldId})`} stroke="#fff" strokeOpacity=".8" strokeWidth="2" />
          <path className="motion-shield-inner" d="M210 89 242 101v27c0 22-13 39-32 49-19-10-32-27-32-49v-27l32-12Z" fill="none" stroke="#cfc3ff" strokeOpacity=".74" strokeWidth="1.5" />
          <path className="motion-glyph" d="m194 136 11 11 22-24" fill="none" stroke="#fff" strokeLinecap="round" strokeLinejoin="round" strokeWidth="5" />
          <circle className="motion-shield-spark" cx="245" cy="92" r="5" fill="#fff" />
        </g>

        <g className="motion-result" filter={`url(#${prefix}-shadow)`}>
          <path d="M286 77a15 15 0 0 1 15-15h58l29 29v127a15 15 0 0 1-15 15h-72a15 15 0 0 1-15-15V77Z" fill={`url(#${safeId})`} stroke="#d7cef2" strokeWidth="1.5" />
          <path d="M359 62v20a9 9 0 0 0 9 9h20" fill="#e9e2fb" stroke="#d7cef2" strokeWidth="1.5" />
          <rect x="303" y="106" width="66" height="8" rx="4" fill="#cfc5ec" />
          <rect x="303" y="126" width="47" height="7" rx="3.5" fill="#e1dbf1" />
          <rect x="303" y="152" width="72" height="12" rx="6" fill="#d8cef5" />
          <rect x="303" y="178" width="72" height="12" rx="6" fill="#d8cef5" />
          <rect x="303" y="204" width="46" height="9" rx="4.5" fill="#e5def5" />
          <g className="motion-reveal">
            <rect x="303" y="152" width="42" height="12" rx="6" fill="#8d75dc" />
            <rect x="303" y="178" width="53" height="12" rx="6" fill="#8d75dc" />
          </g>
          <circle className="motion-result-lock" cx="367" cy="207" r="14" fill="#fff" stroke="#d4caef" />
          <path d="M362 207v-3.5a5 5 0 0 1 10 0v3.5m-11 0h12v8h-12z" fill="none" stroke="#735bc7" strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.8" />
        </g>

        <path className="motion-scan" d="M42 145h94" fill="none" stroke="#8e72e8" strokeLinecap="round" strokeOpacity=".85" strokeWidth="2" />
      </svg>
    </div>
  )
}
