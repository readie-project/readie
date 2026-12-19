import {useEffect, useState, type ReactNode} from 'react';
import clsx from 'clsx';
import Layout from '@theme/Layout';
import Heading from '@theme/Heading';
import Link from '@docusaurus/Link';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import ServiceStatus from '../components/ServiceStatus';
import {fetchStats, statsUrl, type Percentiles, type Stats} from '../utils/fetchStats';

import styles from './stats.module.css';

// The service caches the statistics for a few minutes, so polling faster shows nothing new.
const REFRESH_MS = 5 * 60_000;

const GLOSSARY = '/docs/concepts/glossary#';

type State =
  | {kind: 'loading'}
  | {kind: 'unavailable'; reason: string}
  | {kind: 'ready'; stats: Stats};

function useStats(url: string | null): State {
  const [state, setState] = useState<State>({kind: 'loading'});

  useEffect(() => {
    if (!url) {
      setState({kind: 'unavailable', reason: 'The statistics service is offline or not configured for this build.'});
      return undefined;
    }
    let controller: AbortController | undefined;
    const load = () => {
      if (document.visibilityState === 'hidden') return;
      controller?.abort();
      controller = new AbortController();
      const {signal} = controller;
      fetchStats(url, signal)
        .then((stats) => setState({kind: 'ready', stats}))
        .catch(() => {
          // A failed refresh keeps the statistics already on screen.
          if (!signal.aborted) {
            setState((prev) =>
              prev.kind === 'ready' ? prev : {kind: 'unavailable', reason: 'The statistics cannot be loaded right now.'},
            );
          }
        });
    };
    load();
    const timer = setInterval(load, REFRESH_MS);
    document.addEventListener('visibilitychange', load);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', load);
      controller?.abort();
    };
  }, [url]);

  return state;
}

// Re-renders every minute, so "updated N minutes ago" stays current between refreshes.
function useMinuteTick(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 60_000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

const fullNumber = new Intl.NumberFormat('en-US');
const compactNumber = new Intl.NumberFormat('en-US', {notation: 'compact', maximumFractionDigits: 1});
const formatCount = (n: number) => (n < 10_000 ? fullNumber.format(n) : compactNumber.format(n));

function formatMs(ms: number): string {
  if (ms < 10) return `${ms.toFixed(1)} ms`;
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(ms < 10_000 ? 2 : 1)} s`;
}

function formatPercent(rate: number): string {
  const percent = rate * 100;
  return `${percent === 100 ? '100' : percent.toFixed(percent >= 99 ? 2 : 1)}%`;
}

function formatAge(generatedAt: string, now: number): string {
  const minutes = Math.max(0, Math.round((now - Date.parse(generatedAt)) / 60_000));
  if (minutes < 1) return 'Updated less than a minute ago';
  return `Updated ${minutes} minute${minutes === 1 ? '' : 's'} ago`;
}

const timeOfDay = (iso: string) => new Date(iso).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});

// Gridlines at a whole 1, 2 or 5 times a power of ten, at most four of them above zero, with the
// top one at or just above the maximum.
function niceTicks(max: number): number[] {
  const raw = Math.max(max, 1) / 4;
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = Math.max(1, [1, 2, 5, 10].map((m) => m * power).find((s) => s >= raw) ?? raw);
  const count = Math.max(1, Math.ceil(Math.max(max, 1) / step));
  return Array.from({length: count + 1}, (_, i) => (count - i) * step);
}

function Notice({loading, title, text}: {loading?: boolean; title: string; text: string}): ReactNode {
  return (
    <div className={styles.notice} role="status">
      <span className={clsx(styles.badge, loading && styles.badgeLoading)} aria-hidden="true">
        {loading ? <span className={styles.spinner} /> : '!'}
      </span>
      <p className={styles.noticeTitle}>{title}</p>
      <p className={styles.noticeText}>{text}</p>
    </div>
  );
}

function Empty(): ReactNode {
  return <p className={styles.empty}>No data for this period.</p>;
}

function Tile({label, value, note}: {label: string; value: string | null; note: string}): ReactNode {
  return (
    <div className={styles.tile}>
      <span className={styles.tileLabel}>{label}</span>
      <span className={clsx(styles.tileValue, value === null && styles.tileMissing)}>{value ?? 'No data'}</span>
      <span className={styles.tileNote}>{note}</span>
    </div>
  );
}

function Tiles({stats}: {stats: Stats}): ReactNode {
  const {requests, success_rate: rate, latency_ms: latency} = stats;
  return (
    <div className={styles.tiles}>
      <Tile
        label="Completed requests"
        value={requests ? formatCount(requests.total) : null}
        note={`Last ${stats.window_hours} hours`}
      />
      <Tile
        label="Success rate"
        value={rate === null ? null : formatPercent(rate)}
        note="Excludes invalid and cancelled requests"
      />
      <Tile
        label="Median router request time"
        value={latency.end_to_end ? formatMs(latency.end_to_end.p50) : null}
        note="Successful requests only"
      />
      <Tile
        label="Median sandbox-ready time"
        value={latency.sandbox_ready ? formatMs(latency.sandbox_ready.p50) : null}
        note="Through executor connection"
      />
    </div>
  );
}

function RequestsChart({hourly}: {hourly: NonNullable<Stats['requests']>['hourly']}): ReactNode {
  const [active, setActive] = useState<number | null>(null);
  const ticks = niceTicks(Math.max(...hourly.map((h) => h.count)));
  const top = ticks[0];
  const hour = active === null ? null : hourly[active];
  const busiest = hourly.reduce((best, h) => (h.count > best.count ? h : best), hourly[0]);

  return (
    <figure className={styles.figure}>
      <div
        className={styles.columns}
        role="img"
        aria-label={`Requests per hour over the last ${hourly.length} hours. The busiest hour, starting at ${timeOfDay(
          busiest.start,
        )}, had ${fullNumber.format(busiest.count)} completed requests.`}
        onMouseLeave={() => setActive(null)}>
        <div className={styles.grid} aria-hidden="true">
          {ticks.map((tick) => (
            <span key={tick} className={styles.gridLine}>
              <span className={styles.gridLabel}>{formatCount(tick)}</span>
            </span>
          ))}
        </div>
        <div className={styles.plot} aria-hidden="true">
          {hourly.map((h, i) => (
            <span key={h.start} className={styles.slot} onMouseEnter={() => setActive(i)}>
              <span
                className={clsx(styles.column, active === i && styles.columnActive)}
                // A small count keeps a visible column; an hour without requests draws none.
                style={{height: h.count > 0 ? `max(2px, ${(h.count / top) * 100}%)` : 0}}
              />
            </span>
          ))}
          {hour && active !== null && (
            <span
              className={clsx(
                styles.tooltip,
                active < 3 && styles.tooltipStart,
                active >= hourly.length - 3 && styles.tooltipEnd,
              )}
              style={{left: `${((active + 0.5) / hourly.length) * 100}%`}}>
              <span className={styles.tooltipTime}>
                {timeOfDay(hour.start)} to {timeOfDay(new Date(Date.parse(hour.start) + 3_600_000).toISOString())}
              </span>
              <span className={styles.tooltipValue}>
                {fullNumber.format(hour.count)} request{hour.count === 1 ? '' : 's'}
              </span>
            </span>
          )}
        </div>
      </div>
      <div className={styles.xAxis} aria-hidden="true">
        <span>{hourly.length} hours ago</span>
        <span>Now</span>
      </div>
      <details className={styles.table}>
        <summary>Show as a table</summary>
        <table>
          <thead>
            <tr>
              <th>Hour starting</th>
              <th>Requests</th>
            </tr>
          </thead>
          <tbody>
            {hourly.map((h) => (
              <tr key={h.start}>
                <td>{timeOfDay(h.start)}</td>
                <td>{fullNumber.format(h.count)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </figure>
  );
}

const PERCENTILES = [
  ['p50', 'Median (p50)'],
  ['p95', '95th percentile'],
  ['p99', '99th percentile'],
] as const;

function LatencyPanel({title, text, values, scale}: {
  title: string;
  text: ReactNode;
  values: Percentiles | null;
  scale: number;
}): ReactNode {
  return (
    <div className={styles.panel}>
      <Heading as="h3" className={styles.panelTitle}>
        {title}
      </Heading>
      <p className={styles.panelText}>{text}</p>
      {values ? (
        <ul className={styles.bars}>
          {PERCENTILES.map(([key, label]) => (
            <li key={key} className={styles.barRow}>
              <span className={styles.barLabel}>{label}</span>
              <span className={styles.barTrack}>
                <span className={styles.bar} style={{width: `${(values[key] / scale) * 100}%`}} />
                <span className={styles.barValue}>{formatMs(values[key])}</span>
              </span>
            </li>
          ))}
        </ul>
      ) : (
        <Empty />
      )}
    </div>
  );
}

function Latency({stats}: {stats: Stats}): ReactNode {
  const {end_to_end: router, sandbox_ready: ready} = stats.latency_ms;
  // One scale for both panels, so their bars compare directly. Room is left for the labels.
  const scale = Math.max(router?.p99 ?? 0, ready?.p99 ?? 0, 1) * 1.25;
  return (
    <div className={styles.panels}>
      <LatencyPanel
        title="Router request time"
        text={
          <>
            The <Link to={GLOSSARY + 'router'}>router</Link> measures successful requests from the start of its
            handler through completion. This excludes time spent in the client before or after the call.
          </>
        }
        values={router}
        scale={scale}
      />
      <LatencyPanel
        title="Sandbox-ready time"
        text={
          <>
            The <Link to={GLOSSARY + 'worker'}>worker</Link> measures from <Link to={GLOSSARY + 'sandbox'}>sandbox</Link>{' '}
            acquisition through connection to the executor. This includes warm reuse, checkpoint restores and cold starts,
            but excludes package installation and function execution. Each attempt that connects counts separately.
          </>
        }
        values={ready}
        scale={scale}
      />
    </div>
  );
}

function Dashboard({stats}: {stats: Stats}): ReactNode {
  const now = useMinuteTick();
  return (
    <>
      <section className={styles.section}>
        <div className={clsx('container', styles.wide)}>
          <p className={styles.updated}>
            <time dateTime={stats.generated_at}>{formatAge(stats.generated_at, now)}</time>
          </p>
          <Tiles stats={stats} />
        </div>
      </section>
      <section className={clsx(styles.section, styles.band)}>
        <div className={clsx('container', styles.wide)}>
          <Heading as="h2">Requests per hour</Heading>
          <p className={styles.sectionText}>
            Requests that the router completed in each of the last {stats.window_hours} hours, in your local time.
            The counts include rejections and cancellations and do not depend on trace sampling.
          </p>
          {stats.requests ? <RequestsChart hourly={stats.requests.hourly} /> : <Empty />}
        </div>
      </section>
      <section className={styles.section}>
        <div className={clsx('container', styles.wide)}>
          <Heading as="h2">Latency</Heading>
          <p className={styles.sectionText}>
            The percentiles cover the last {stats.window_hours} hours. Both charts use the same scale.
          </p>
          <Latency stats={stats} />
        </div>
      </section>
    </>
  );
}

export default function StatsPage(): ReactNode {
  const {siteConfig} = useDocusaurusContext();
  const state = useStats(statsUrl(String(siteConfig.customFields?.playgroundUrl ?? '')));

  return (
    <Layout
      title="Usage and performance statistics"
      description="Live usage and performance of Readie: completed requests, success rate and latency.">
      <main>
        <header className={clsx(styles.section, styles.header)}>
          <div className={clsx('container', styles.wide)}>
            <Heading as="h1">Usage and performance statistics</Heading>
            <p className={styles.lead}>
              Live usage and performance of <strong>Readie</strong>: completed requests, success rate and latency.
              The <Link to={GLOSSARY + 'router'}>router</Link> and <Link to={GLOSSARY + 'worker'}>workers</Link>{' '}
              measure these values directly, independent of trace sampling or client reports. The page refreshes while it is open.{' '}
              <Link to="/docs/architecture/request-lifecycle">Request lifecycle</Link> describes the path that a request
              takes through them.
            </p>
            <ServiceStatus pill className={styles.status} />
          </div>
        </header>
        {state.kind === 'ready' ? (
          <Dashboard stats={state.stats} />
        ) : (
          <section className={styles.section}>
            <div className={clsx('container', styles.wide)}>
              {state.kind === 'loading' ? (
                <Notice loading title="Loading statistics" text="Fetching the latest numbers from Readie." />
              ) : (
                <Notice title="Statistics are unavailable" text={state.reason} />
              )}
            </div>
          </section>
        )}
      </main>
    </Layout>
  );
}
