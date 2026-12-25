import type { ReactNode } from 'react';

/** A page that exists so routing is real, with the phase that fills it in stated plainly. */
export function Placeholder({
  title,
  phase,
  children,
}: {
  title: string;
  phase: string;
  children?: ReactNode;
}) {
  return (
    <section className="page">
      <h1>{title}</h1>
      <p className="muted">Lands in {phase}.</p>
      {children}
    </section>
  );
}
