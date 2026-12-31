import { Link } from 'react-router-dom';

export default function NotFound() {
  return (
    <section className="page">
      <h1>Not found</h1>
      <p>
        <Link to="/jobs/new">Back to New job</Link>
      </p>
    </section>
  );
}
