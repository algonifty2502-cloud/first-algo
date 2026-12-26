import { Component, ReactNode } from 'react'

type PageGuardProps = {
  /** Another value (another page, a refresh) tries to draw the page again. */
  resetKey: string
  children: ReactNode
}

/** Keeps the menu usable when a page cannot be drawn, instead of an empty screen. */
export class PageGuard extends Component<PageGuardProps, { failed: boolean }> {
  state = { failed: false }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  componentDidUpdate(before: PageGuardProps) {
    if (this.state.failed && before.resetKey !== this.props.resetKey) this.setState({ failed: false })
  }

  render() {
    if (!this.state.failed) return this.props.children
    return (
      <section className="panel full-panel" role="alert">
        <h2>This page could not be shown</h2>
        <p className="subheading">The website may have been updated a moment ago. Load it again; if that does not help, the server still runs an older version.</p>
        <button type="button" className="primary-button" onClick={() => window.location.reload()}>Load again</button>
      </section>
    )
  }
}
