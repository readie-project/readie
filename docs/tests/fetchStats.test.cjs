const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const ts = require('typescript');
const source = fs.readFileSync(`${__dirname}/../src/utils/fetchStats.ts`, 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: {target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS},
}).outputText;
const sandbox = {exports: {}, fetch, URL, AbortController, setTimeout, clearTimeout};
vm.runInNewContext(compiled, sandbox);
const {statsUrl, parseStats, fetchStats} = sandbox.exports;

const stats = {
  version: 1,
  generated_at: '2026-12-04T15:30:00Z',
  window_hours: 24,
  requests: {total: 9, hourly: [{start: '2026-12-03T15:30:00Z', count: 9}]},
  success_rate: 0.97,
  latency_ms: {
    end_to_end: {p50: 500, p95: 950, p99: 990},
    sandbox_ready: {p50: 50, p95: 95, p99: 99},
  },
};
const json = (body, status = 200) => async () => new Response(JSON.stringify(body), {status});

test('the stats route sits next to the execution endpoint', () => {
  assert.equal(statsUrl('https://run.readie.org'), 'https://run.readie.org/stats');
  assert.equal(
    statsUrl('http://localhost:50051/playground/run'),
    'http://localhost:50051/playground/stats',
  );
  assert.equal(statsUrl(''), null);
  assert.equal(statsUrl('not a url'), null);
});

test('valid statistics are returned unchanged', async () => {
  const urls = [];
  const fetchRequest = async (url) => {
    urls.push(url);
    return new Response(JSON.stringify(stats));
  };
  const result = await fetchStats('https://run.readie.org/stats', new AbortController().signal, fetchRequest);
  assert.deepEqual(JSON.parse(JSON.stringify(result)), stats);
  assert.deepEqual(urls, ['https://run.readie.org/stats']);
});

test('sections without data are null', () => {
  const empty = {
    ...stats,
    requests: null,
    success_rate: null,
    latency_ms: {end_to_end: null, sandbox_ready: null},
  };
  assert.deepEqual(JSON.parse(JSON.stringify(parseStats(empty))), empty);
});

test('an unknown version or a malformed section is rejected', () => {
  assert.throws(() => parseStats({...stats, version: 2}));
  assert.throws(() => parseStats({...stats, success_rate: '97%'}));
  assert.throws(() => parseStats({...stats, latency_ms: {end_to_end: {p50: 1}, sandbox_ready: null}}));
  assert.throws(() => parseStats({...stats, requests: {total: 1, hourly: [{start: 1, count: 1}]}}));
  assert.throws(() => parseStats(null));
});

test('an HTTP error is an error', async () => {
  await assert.rejects(
    fetchStats('/stats', new AbortController().signal, json({detail: 'unavailable'}, 503)),
    /status 503/,
  );
});

test('aborting the caller signal cancels the request', async () => {
  const controller = new AbortController();
  const fetchRequest = (_url, init) => new Promise((_resolve, reject) => {
    init.signal.addEventListener('abort', () => reject(new Error('aborted')));
  });
  const pending = fetchStats('/stats', controller.signal, fetchRequest);
  controller.abort();
  await assert.rejects(pending, /aborted/);
});
