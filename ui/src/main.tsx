import React, { Component, lazy, Suspense, type ErrorInfo, type ReactNode } from 'react'
import { createRoot } from 'react-dom/client'
import './styles.css'
import './motion.css'
import './theme.css'
import './bento.css'
import { initializeMotionPreference } from './motionPreferences'

initializeMotionPreference()

type StartupState = { failed: boolean; diagnostic: string }

function localDiagnostic(error: Error, componentStack: string): string {
  const errorName = /^[A-Za-z][A-Za-z0-9]*$/.test(error.name) ? error.name : 'Error'
  const frame = error.stack?.split('\n').slice(1)
    .map(line => line.match(/([A-Za-z0-9_.-]+\.(?:m?js|tsx?)):(\d+):(\d+)/))
    .find((match): match is RegExpMatchArray => match !== null)
  const components = componentStack.split('\n')
    .map(line => line.match(/^\s*at\s+([A-Za-z_$][A-Za-z0-9_.$]*)/)?.[1])
    .filter((name): name is string => Boolean(name))
    .slice(0, 8)
  return [
    'Версия: 0.2.1',
    `Тип ошибки: ${errorName}`,
    `Файл: ${frame ? `${frame[1]}:${frame[2]}:${frame[3]}` : 'недоступен'}`,
    `Компоненты: ${components.length ? components.join(' → ') : 'недоступны'}`,
  ].join('\n')
}

const App = lazy(() => import('./App'))

class StartupBoundary extends Component<{ children: ReactNode }, StartupState> {
  state: StartupState = { failed: false, diagnostic: '' }

  static getDerivedStateFromError() {
    return { failed: true, diagnostic: '' }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // Keep diagnostics local and exclude error messages, props, and document values.
    const diagnostic = localDiagnostic(error, info.componentStack ?? '')
    console.error('Neitra local interface diagnostic:', diagnostic)
    this.setState({ diagnostic })
  }

  render() {
    if (this.state.failed) {
      return (
        <main className="startup-error" role="alert">
          <div className="startup-error-mark" aria-hidden="true">N</div>
          <h1>Не удалось запустить интерфейс</h1>
          <p>Перезапустите приложение. Если ошибка повторится, передайте локальную диагностику в поддержку.</p>
          {this.state.diagnostic && <details className="startup-diagnostic">
            <summary>Показать локальную диагностику</summary>
            <pre>{this.state.diagnostic}</pre>
            <p>Содержимое документов и найденных значений не включается.</p>
          </details>}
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
        <Suspense fallback={<div className="startup-state" role="status"><img src="./neitra-mark.svg" alt="" /><span>Запускаем Нейтру…</span></div>}>
          <App />
        </Suspense>
      </StartupBoundary>
    </React.StrictMode>,
  )
}
