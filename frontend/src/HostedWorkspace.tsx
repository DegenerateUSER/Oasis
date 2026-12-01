import { useEffect, useRef, useState } from 'react';
import { formatScore } from './data';
import './hosted.css';

type Account = { login: string };
type Bootstrap = { user: Account | null; gateway_ready: boolean; install_url: string };
type Profile = { preset: string; revision: string; name: string; budget_seconds: number };
type Repository = { id: string; name: string; private: boolean; connected: boolean; review_requested: boolean; profiles: Profile[] };
type Run = {
  id: string; repository: string; revision: string;
  state: 'queued' | 'dispatching' | 'running' | 'cancelling' | 'completed' | 'cancelled' | 'failed' | 'interrupted';
  created: number; updated: number; progress_at?: number; phase?: string; problem?: string;
  completed?: number; total?: number; modules_completed?: number; modules_total?: number;
  eta_seconds?: number; job_eta_seconds?: number; has_result: boolean; cancel_requested: boolean;
};
type Artifact = {
  csv_sha256: string;
  summary: { overall: { assertion_score: number | null; scored_mutants: number; survived: number } };
};

const active = new Set(['queued', 'dispatching', 'running', 'cancelling']);
const labels: Record<Run['state'], string> = {
  queued: 'Queued', dispatching: 'Waiting for Graftcode', running: 'Running', cancelling: 'Cancelling',
  completed: 'Completed', cancelled: 'Cancelled', failed: 'Failed', interrupted: 'Interrupted',
};
const phases: Record<string, string> = {
  preparing_source: 'Preparing source', checking: 'Checking the repository', discovering: 'Finding modules',
  initializing: 'Initializing engine', baseline: 'Running baseline tests', selecting: 'Selecting mutations',
  mutating: 'Testing mutations', finalizing: 'Finalizing report', draining: 'Restoring workspace',
  cleanup_blocked: 'Waiting for cleanup',
};
const problems: Record<string, string> = {
  connect_first: 'Connect the repository before starting a run.',
  active_run: 'You already have an active run. You can follow or cancel it below.',
  queue_full: 'The runner queue is full. Check again after a run finishes.',
  request_conflict: 'The previous request used a different revision. Refresh and try again.',
  rate_limited: 'GitHub is limiting requests. Wait a minute and refresh repositories.',
  selection_too_large: 'Ask the workspace owner to narrow the GitHub App installation.',
  github_unavailable: 'GitHub is unavailable. Refresh to check repository access again.',
  authorization_required: 'Your GitHub sign-in expired. Sign in again to continue.',
  worker_identity_mismatch: 'The worker reported a different revision. Ask the administrator to check the runner profile.',
  gateway_unavailable: 'The worker connection is unavailable. Oasis will retry with the same request ID.',
  artifact_integrity: 'The report could not be verified.',
  artifact_unverified: 'The report could not be verified.',
  artifact_too_large: 'The report exceeded the worker export limit.',
  budget_exhausted: 'The run reached its time limit before finishing.',
  runner_busy: 'The worker is finishing another evaluation.',
  capacity: 'The worker reached its retained-run limit. Ask the administrator to free capacity.',
  launch_uncertain: 'The worker restarted before it could confirm this run.',
  profile_changed: 'The approved revision changed. Ask the administrator for a new profile.',
};

class ApiError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}

async function api<T>(path: string, options: { post?: boolean; data?: object; signal?: AbortSignal } = {}): Promise<T> {
  const reply = await fetch(path, {
    method: options.post ? 'POST' : 'GET', signal: options.signal, cache: 'no-store',
    headers: options.data ? { 'Content-Type': 'application/json' } : undefined,
    body: options.data ? JSON.stringify(options.data) : undefined,
  });
  if (reply.status === 204) return undefined as T;
  const payload = await reply.json().catch(() => null);
  if (reply.ok && payload !== null) return payload as T;
  const detail = typeof payload?.detail === 'string' ? payload.detail : 'Request returned HTTP ' + reply.status + '.';
  throw new ApiError(reply.status, problems[detail] ?? detail);
}

function duration(value: number) {
  const seconds = Math.max(0, Math.round(value));
  if (seconds < 60) return seconds + ' sec';
  if (seconds < 3600) return Math.floor(seconds / 60) + ' min';
  const minutes = Math.floor(seconds % 3600 / 60);
  return Math.floor(seconds / 3600) + ' hr' + (minutes ? ' ' + minutes + ' min' : '');
}

function Stages({ run }: { run: Run }) {
  const stage = run.state === 'completed' || ['finalizing', 'draining', 'cleanup_blocked'].includes(run.phase ?? '') ? 3
    : ['selecting', 'mutating'].includes(run.phase ?? '') ? 2
    : run.state === 'running' || run.state === 'cancelling' ? 1 : 0;
  return <ol className="hosted-stages" aria-label="Run stages">
    {['Queue', 'Prepare and baseline', 'Test mutations', 'Verify report'].map((label, index) =>
      <li key={label} data-reached={index <= stage} aria-current={index === stage ? 'step' : undefined}>
        <span aria-hidden="true" />{label}
      </li>
    )}
  </ol>;
}

function RunDetail({ run, busy, artifact, loadResult, cancel }: {
  run: Run; busy: boolean; artifact: Artifact | null; loadResult: () => void; cancel: () => void;
}) {
  const inProgress = active.has(run.state);
  const latest = run.progress_at ?? run.updated;
  let estimate = 'Estimating from completed tests';
  if (Date.now() / 1000 - latest <= 120) {
    if (run.job_eta_seconds !== undefined) estimate = 'About ' + duration(run.job_eta_seconds) + ' for remaining modules';
    else if (run.eta_seconds !== undefined) estimate = 'About ' + duration(run.eta_seconds) + ' this module';
  }
  return <section className="hosted-run" aria-labelledby="current-run">
    <div className="hosted-row">
      <div><h2 id="current-run">{run.repository}</h2><code title={run.revision}>{run.revision.slice(0, 12)}</code></div>
      <span className="hosted-state" data-state={run.state}>{labels[run.state]}</span>
    </div>
    {(inProgress || run.state === 'completed') && <Stages run={run} />}
    {inProgress && <div className="hosted-progress">
      <div className="hosted-row"><strong>{phases[run.phase ?? ''] ?? labels[run.state]}</strong>
        {run.total !== undefined && <span>{run.completed} of {run.total} mutations this module</span>}</div>
      {run.total !== undefined && <progress aria-label="Mutations resolved in this module" max={run.total} value={run.completed} />}
      <dl className="hosted-timing">
        <div><dt>Elapsed</dt><dd>{duration(Date.now() / 1000 - run.created)}</dd></div>
        <div><dt>Modules finished</dt><dd>{run.modules_total === undefined ? 'Awaiting discovery' : run.modules_completed + ' of ' + run.modules_total}</dd></div>
        <div><dt>Time left</dt><dd>{estimate}</dd></div>
      </dl>
      <p className="hosted-subtle">Last update {new Date(latest * 1000).toLocaleTimeString()}. You can leave and return to the run.</p>
      <button type="button" disabled={busy || run.cancel_requested} onClick={cancel}>{run.cancel_requested ? 'Cancellation requested' : 'Cancel run'}</button>
    </div>}
    {run.problem && <p className="hosted-message" role="status">{problems[run.problem] ?? 'The worker could not complete this run.'}</p>}
    {run.state === 'completed' && run.has_result && <div className="hosted-result">
      {artifact && <><dl className="hosted-timing">
        <div><dt>Assertion score</dt><dd>{formatScore(artifact.summary.overall.assertion_score)}</dd></div>
        <div><dt>Mutations scored</dt><dd>{artifact.summary.overall.scored_mutants}</dd></div>
        <div><dt>Survivors</dt><dd>{artifact.summary.overall.survived}</dd></div>
      </dl><details><summary>Verified CSV digest</summary><code>{artifact.csv_sha256}</code></details></>}
      <div className="hosted-actions">
        <a className="hosted-button hosted-button-primary" href={'/api/hosted/runs/' + run.id + '/csv'}>Download CSV</a>
        {!artifact && <button disabled={busy} onClick={loadResult}>Show result summary</button>}
      </div>
    </div>}
  </section>;
}

export default function HostedWorkspace() {
  const [boot, setBoot] = useState<Bootstrap | null>(null);
  const [repos, setRepos] = useState<Repository[]>([]);
  const [runs, setRuns] = useState<Run[]>([]);
  const [opened, setOpened] = useState('');
  const [repoId, setRepoId] = useState('');
  const [preset, setPreset] = useState('');
  const [query, setQuery] = useState('');
  const [result, setResult] = useState<{ id: string; content: Artifact } | null>(null);
  const [gatewayReady, setGatewayReady] = useState(false);
  const [repoLoading, setRepoLoading] = useState(false);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [trackingError, setTrackingError] = useState('');
  const locked = useRef(false);
  const runMutation = useRef(0);
  const requestIds = useRef<Record<string, string>>({});

  function resetAccount() {
    setBoot(previous => previous ? { ...previous, user: null } : null);
    setRepos([]); setRuns([]); setOpened(''); setRepoId(''); setPreset(''); setResult(null); setTrackingError('');
  }

  function showError(failure: unknown) {
    if (failure instanceof ApiError && failure.status === 401) resetAccount();
    setError(failure instanceof Error ? failure.message : 'The workspace did not respond. Try again.');
  }

  async function loadSession(signal?: AbortSignal) {
    try {
      const next = await api<Bootstrap>('/api/hosted/session', { signal });
      setBoot(next); setGatewayReady(next.gateway_ready);
    } catch (failure) { if (!signal?.aborted) showError(failure); }
  }

  async function loadRepos(refresh = false, signal?: AbortSignal) {
    setRepoLoading(true);
    try {
      const data = await api<{ repositories: Repository[] }>('/api/hosted/repositories?refresh=' + refresh, { signal });
      setRepos(data.repositories);
      if (data.repositories.length === 1) setRepoId(previous => previous || data.repositories[0].id);
    } catch (failure) { if (!signal?.aborted) showError(failure); }
    finally { if (!signal?.aborted) setRepoLoading(false); }
  }

  useEffect(() => {
    const controller = new AbortController();
    const signIn = new URLSearchParams(window.location.search).get('signin');
    if (signIn) setError(signIn === 'expired' ? 'Sign-in did not finish. Start it again from this page.' : 'GitHub could not finish signing in. Try again.');
    void loadSession(controller.signal);
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (!boot?.user) return;
    const controller = new AbortController();
    let timer: number | undefined;
    void loadRepos(false, controller.signal);
    async function track() {
      let period = 5;
      const version = runMutation.current;
      try {
        const data = await api<{ runs: Run[]; gateway_ready: boolean; poll_seconds: number }>('/api/hosted/runs', { signal: controller.signal });
        if (controller.signal.aborted) return;
        if (version === runMutation.current) setRuns(data.runs);
        setGatewayReady(data.gateway_ready); setTrackingError('');
        period = data.poll_seconds;
      } catch (failure) {
        if (!controller.signal.aborted) {
          if (failure instanceof ApiError && failure.status === 401) showError(failure);
          else setTrackingError('Run history could not be refreshed. Oasis will try again.');
        }
      }
      if (!controller.signal.aborted) timer = window.setTimeout(track, Math.min(10, Math.max(3, period)) * 1000);
    }
    void track();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [boot?.user?.login]);

  async function act(message: string, perform: () => Promise<void>) {
    if (locked.current) return;
    locked.current = true; setBusy(message); setError('');
    try { await perform(); }
    catch (failure) { showError(failure); }
    finally { setBusy(''); locked.current = false; }
  }

  const repo = repos.find(item => item.id === repoId);
  const profile = repo?.profiles.find(item => item.preset === preset) ?? repo?.profiles[0];
  const chosen = runs.find(item => item.id === opened) ?? runs[0];
  const filtered = repos.filter(item => item.name.toLowerCase().includes(query.trim().toLowerCase()));
  const account = boot?.user;
  const hasActiveRun = runs.some(item => active.has(item.state));

  function connect() {
    if (!repo) return;
    void act('Connecting repository…', async () => {
      await api('/api/hosted/connect', { post: true, data: { repository_id: repo.id } });
      setRepos(previous => previous.map(item => item.id === repo.id ? { ...item, connected: true } : item));
    });
  }

  function requestRunner() {
    if (!repo) return;
    void act('Requesting a runner review…', async () => {
      await api('/api/hosted/runner-requests', { post: true, data: { repository_id: repo.id } });
      setRepos(previous => previous.map(item => item.id === repo.id ? { ...item, review_requested: true } : item));
    });
  }

  function start() {
    if (!profile || !account) return;
    void act('Adding the run to the queue…', async () => {
      const key = ['oasis-run', account.login, profile.preset, profile.revision].join(':');
      const clientId = requestIds.current[key] ?? sessionStorage.getItem(key) ?? crypto.randomUUID().replaceAll('-', '');
      requestIds.current[key] = clientId;
      sessionStorage.setItem(key, clientId);
      try {
        const run = await api<Run>('/api/hosted/runs', { post: true, data: { preset: profile.preset, client_id: clientId } });
        runMutation.current += 1;
        setOpened(run.id);
        setRuns(previous => [run, ...previous.filter(item => item.id !== run.id)]);
      } catch (failure) {
        if (!(failure instanceof ApiError) || failure.status >= 500 || failure.status === 429) throw failure;
        delete requestIds.current[key]; sessionStorage.removeItem(key);
        throw failure;
      }
      delete requestIds.current[key]; sessionStorage.removeItem(key);
    });
  }

  return <div className="hosted">
    <header className="app-header hosted-bar">
      <a className="brand" href="/workspace">Oasis <small>Workspace</small></a>
      {account && <div className="hosted-actions"><span>{account.login}</span>
        <button disabled={!!busy} onClick={() => void act('Signing out…', async () => {
          await api('/auth/logout', { post: true }); resetAccount();
        })}>Sign out</button></div>}
    </header>
    <main className="hosted-main">
      {error && <p role="alert" className="hosted-error">{error}</p>}
      {busy && <p role="status" className="hosted-subtle">{busy}</p>}
      {!boot && !error && <p role="status">Opening the workspace…</p>}
      {!boot && error && <button onClick={() => { setError(''); void loadSession(); }}>Try again</button>}
      {boot && !account && <section className="hosted-welcome">
        <h1>Test your Terraform assertions</h1>
        <p>Sign in with GitHub, connect a repository, and follow the mutation tests as Oasis runs them.</p>
        <a href="/auth/github" className="hosted-button hosted-button-primary">Continue with GitHub</a>
        <ol className="hosted-first-run">
          <li><strong>Connect a repository</strong><p>Choose a repository you can access through the Oasis GitHub App.</p></li>
          <li><strong>Run an evaluation</strong><p>Review the pinned revision and start its approved runner profile.</p></li>
          <li><strong>Open the report</strong><p>See which mutations the tests caught and download the evidence.</p></li>
        </ol>
      </section>}
      {account && boot && <>
        <div className="hosted-heading"><div><h1>Repository evaluations</h1><p>Run an approved revision and follow its evidence through Graftcode.</p></div>
          <span className="hosted-state" data-state={gatewayReady ? 'completed' : 'queued'}>{gatewayReady ? 'Gateway ready' : 'Gateway unavailable'}</span></div>
        <div className="hosted-grid">
          <section className="hosted-repos" aria-labelledby="hosted-repositories">
            <div className="hosted-row"><h2 id="hosted-repositories">Repositories</h2>
              <button disabled={repoLoading || !!busy} onClick={() => { setError(''); void loadRepos(true); }}>Refresh</button></div>
            <a href={boot.install_url} target="_blank" rel="noreferrer">Manage GitHub App access</a>
            {repos.length > 4 && <label>Find a repository<input type="search" value={query} onChange={event => setQuery(event.target.value)} /></label>}
            {repoLoading && <p role="status">Checking GitHub App access…</p>}
            {!repoLoading && !repos.length && <p className="hosted-subtle">Install the Oasis GitHub App on your repository, then refresh this list.</p>}
            {repos.length > 0 && !filtered.length && <p className="hosted-subtle">No matching repositories.</p>}
            <ul className="hosted-repository-list">{filtered.map(item => <li key={item.id}>
              <button aria-pressed={repoId === item.id} onClick={() => { setRepoId(item.id); setPreset(''); }}>
                <strong>{item.name}</strong><small>{item.connected ? 'Connected' : 'Available in GitHub'}{item.private ? ' · Private' : ''}</small>
              </button>
            </li>)}</ul>
          </section>
          <section className="hosted-evaluate" aria-labelledby="hosted-evaluate">
            <h2 id="hosted-evaluate">New evaluation</h2>
            {!repo && <p className="hosted-subtle">Choose a repository to get started.</p>}
            {repo && <div className="hosted-repo-detail"><h3>{repo.name}</h3>
              {!repo.connected ? <button className="primary" disabled={!!busy} onClick={connect}>Connect repository</button>
                : !profile ? <>
                  <p className="hosted-subtle">{repo.review_requested
                    ? 'Runner review requested. Refresh the repository list after your administrator approves it.'
                    : 'A workspace administrator needs to approve a runner profile before this repository can run.'}</p>
                  {!repo.review_requested && <button disabled={!!busy} onClick={requestRunner}>Request runner review</button>}
                </>
                : <>
                  {repo.profiles.length > 1 && <label>Runner profile<select value={profile.preset} onChange={event => setPreset(event.target.value)}>
                    {repo.profiles.map(item => <option key={item.preset} value={item.preset}>{item.name}</option>)}
                  </select></label>}
                  <dl className="hosted-provenance">
                    <div><dt>Profile</dt><dd>{profile.name}</dd></div>
                    <div><dt>Pinned revision</dt><dd><code>{profile.revision}</code></dd></div>
                    <div><dt>Time limit</dt><dd>{duration(profile.budget_seconds)}</dd></div>
                  </dl>
                  <button className="primary" disabled={!!busy || hasActiveRun} onClick={start}>Queue evaluation</button>
                  {!gatewayReady && <p className="hosted-subtle">Queued runs wait for the Graftcode worker to come online.</p>}
                  {hasActiveRun && <p className="hosted-subtle">Follow the current run below before starting another.</p>}
                </>}
            </div>}
          </section>
        </div>
        <section className="hosted-runs" aria-labelledby="hosted-runs">
          <h2 id="hosted-runs">Runs</h2>
          {trackingError && <p role="status" className="hosted-message">{trackingError}</p>}
          {!runs.length && <p className="hosted-subtle">Queued jobs, progress, and verified results will appear here.</p>}
          {!!runs.length && <div className="hosted-grid hosted-run-grid">
            <ul className="hosted-repository-list">{runs.map(job => <li key={job.id}><button aria-pressed={chosen?.id === job.id} onClick={() => setOpened(job.id)}>
              <strong>{job.repository}</strong><small>{labels[job.state]} · {new Date(job.created * 1000).toLocaleString()}</small>
            </button></li>)}</ul>
            {chosen && <RunDetail key={chosen.id} run={chosen} busy={!!busy} artifact={result?.id === chosen.id ? result.content : null}
              loadResult={() => void act('Reading verified result…', async () => {
                setResult({ id: chosen.id, content: await api<Artifact>('/api/hosted/runs/' + chosen.id + '/result') });
              })}
              cancel={() => void act('Requesting cancellation…', async () => {
                const run = await api<Run>('/api/hosted/runs/' + chosen.id + '/cancel', { post: true });
                runMutation.current += 1;
                setRuns(previous => previous.map(item => item.id === run.id ? run : item));
              })} />}
          </div>}
        </section>
      </>}
    </main>
  </div>;
}
