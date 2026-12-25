import { Component, type ErrorInfo, type ReactNode } from 'react';

/**
 * One bad document must not cost the whole application.
 *
 * React unmounts the entire tree when a render throws and nothing catches it. On 2026-09-12
 * that is exactly what happened: a job created on 2026-09-04 had no `estimatedCostUsd`,
 * `Object.values(undefined)` threw inside a table cell, and the result was a blank window —
 * no table, no heading, and no navigation, so the only way off the page was to edit the URL.
 * The page reads "often empty", which is what a crash looks like when it takes the chrome
 * with it.
 *
 * This is placed inside the layout rather than around it on purpose. Wrapping the whole app
 * would catch the same throws and leave the reader in the same position: a message where the
 * application used to be. Inside, the header and nav survive, so a page that fails is a page
 * you can navigate away from — which is the difference between a broken screen and a broken
 * product.
 *
 * Deliberately a class component. Error boundaries are the one thing hooks still cannot do.
 */

interface Props {
  children: ReactNode;
  /** Remounts the boundary when it changes, so navigating away from a bad page clears it. */
  resetKey?: string;
}

interface State {
  error: Error | null;
}

export class ErrorBoundary extends Component<Props, State> {
  override state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  override componentDidUpdate(previous: Props): void {
    // A boundary that stays tripped after the reader navigates elsewhere turns one broken
    // page into a broken session.
    if (previous.resetKey !== this.props.resetKey && this.state.error) {
      this.setState({ error: null });
    }
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    // The console is the only place this can go — the browser has no writer for anything
    // else here, and a reporting call from a crashed tree is a second thing to go wrong.
    console.error('render failed', error, info.componentStack);
  }

  override render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;

    return (
      <section className="page">
        <h1>This page could not be displayed</h1>
        <p className="muted">
          Something in the data this page reads was not the shape it expected, so the page
          stopped rather than showing you something wrong. Everything else still works — the
          links above will take you elsewhere.
        </p>
        {/* Shown rather than hidden behind a toggle: there is one reader of this app and he
            is the person who would have to debug it. A message he can paste is worth more
            than a tidier panel. */}
        <pre className="mono small">{error.message}</pre>
        <button type="button" onClick={() => this.setState({ error: null })}>
          Try again
        </button>
      </section>
    );
  }
}
