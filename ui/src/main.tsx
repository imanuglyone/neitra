import React, { Component, lazy, Suspense, type ErrorInfo, type ReactNode } from 'react'
import { createRoot } from 'react-dom/client'
import './styles.css'

const App = lazy(() => import('./App'))

class StartupBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  componentDidCatch(error: Error, _info: ErrorInfo) {
    // Avoid logging document content while keeping a useful, local diagnostic.
    console.error('Neitra interface failed to render:', error.name)
  }

  render() {
    if (this.state.failed) {
      return (
        <main className="startup-error" role="alert">
          <div className="startup-error-mark" aria-hidden="true">N</div>
          <h1>Не удалось запустить интерфейс</h1>
          <p>Перезапустите приложение. Если ошибка повторится, обратитесь в поддержку.</p>
          <button type="button" onClick={() => window.location.reload()}>Перезапустить</button>
        </main>
      )
    }
    return this.props.children
  }
}

const rootElement = document.getElementById('root')
if (!rootElement) {
  const fallback = document.createElement('main')
  fallback.className = 'startup-error'
  fallback.setAttribute('role', 'alert')
  const message = document.createElement('p')
  message.textContent = 'Не удалось открыть интерфейс приложения. Перезапустите Нейтру.'
  fallback.append(message)
  document.body.replaceChildren(fallback)
} else {
  createRoot(rootElement).render(
    <React.StrictMode>
      <StartupBoundary>
        <Suspense fallback={<div className="startup-state" role="status"><img src="/neitra-mark.svg" alt="" /><span>Запускаем Нейтру…</span></div>}>
          <App />
        </Suspense>
      </StartupBoundary>
    </React.StrictMode>,
  )
}
