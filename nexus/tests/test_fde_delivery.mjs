// Tests the Reboot-and-unlock passphrase delivery in templates/main.html.
// Run: nix shell nixpkgs#nodejs -c node --test nexus/tests/test_fde_delivery.mjs
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

const html = readFileSync(new URL('../templates/main.html', import.meta.url), 'utf8');
const code = html.split('// BEGIN fde-delivery')[1].split('// END fde-delivery')[0];
const {createUnlockDelivery, unlockBaseUrl, readUnlockStatus, directBootState} = new Function(
  `${code}; return {createUnlockDelivery, unlockBaseUrl, readUnlockStatus, directBootState};`)();

// A scripted fde-unlockd: `script` is a list of status objects (or null for
// unreachable) served one per poll; the last one repeats.
function fakeMachine({script, onUnlock}) {
  const calls = [];
  let i = 0;
  let t = 0;
  const fetchImpl = async (url, init) => {
    calls.push({url, init});
    if (url.endsWith('/api/status')) {
      const s = script[Math.min(i++, script.length - 1)];
      if (s === null) throw new TypeError('Failed to fetch');
      return {ok: true, status: 200, json: async () => s};
    }
    const [status, body] = await onUnlock(JSON.parse(init.body).passphrase);
    if (status === 'throw') throw new TypeError('network error');
    return {ok: status === 200, status, json: async () => body};
  };
  return {calls, fetchImpl, now: () => t, sleep: async ms => { t += ms; }};
}

const awaiting = (failures = 5) => ({host: 'nx', state: 'awaiting', locked_out_seconds: 0, failures_remaining: failures});
const posts = calls => calls.filter(c => c.url.endsWith('/api/unlock'));
const start = (m, extra = {}) => createUnlockDelivery({host: 'nx', ip: '192.0.2.86', port: 443, passphrase: 'right',
  fetchImpl: m.fetchImpl, sleep: m.sleep, now: m.now, ...extra});

test('base URLs', () => {
  assert.equal(unlockBaseUrl('192.0.2.86', 443), 'https://192.0.2.86');
  assert.equal(unlockBaseUrl('fe80::1', 8443), 'https://[fe80::1]:8443');
});

test('waits through the reboot, then delivers once and finishes', async () => {
  const m = fakeMachine({script: [null, null, awaiting()], onUnlock: async () => [200, {result: 'accepted'}]});
  const d = start(m);
  await d.done;
  assert.equal(d.state, 'unlocked');
  const p = posts(m.calls);
  assert.equal(p.length, 1);
  assert.equal(p[0].url, 'https://192.0.2.86/api/unlock');
  assert.equal(p[0].init.mode, 'cors');
  assert.equal(p[0].init.credentials, 'omit');
  assert.deepEqual(JSON.parse(p[0].init.body), {passphrase: 'right'});
});

test('a rejection waits for a corrected passphrase and never resends the old one', async () => {
  const seen = [];
  let resupplied = false;
  const m = fakeMachine({script: [awaiting(5), awaiting(4)], onUnlock: async p => {
    seen.push(p);
    return [200, {result: p === 'right' ? 'accepted' : 'rejected'}];
  }});
  const d = start(m, {passphrase: 'rihgt', onUpdate: s => {
    if (s.state === 'rejected' && !resupplied) { resupplied = true; queueMicrotask(() => s.resupply('right')); }
  }});
  await d.done;
  assert.deepEqual(seen, ['rihgt', 'right']);
  assert.equal(d.state, 'unlocked');
});

test('refuses a page that answers as another machine', async () => {
  const m = fakeMachine({script: [{...awaiting(), host: 'agx'}], onUnlock: async () => assert.fail('must not send')});
  const d = start(m);
  await d.done;
  assert.equal(d.state, 'failed');
  assert.match(d.detail, /agx/);
});

test('a lost response is retried only if the passphrase was not consumed', async () => {
  let n = 0;
  const m = fakeMachine({script: [awaiting(5), awaiting(5), awaiting(5)], onUnlock: async () =>
    ++n === 1 ? ['throw'] : [200, {result: 'accepted'}]});
  const d = start(m);
  await d.done;
  assert.equal(d.state, 'unlocked');
  assert.equal(posts(m.calls).length, 2);

  const m2 = fakeMachine({script: [awaiting(5), awaiting(4)], onUnlock: async () => ['throw']});
  const d2 = start(m2, {onUpdate: s => { if (s.state === 'rejected') s.cancel(); }});
  await d2.done;
  assert.equal(posts(m2.calls).length, 1);
  assert.equal(d2.state, 'cancelled');
});

test('a lost response followed by the page closing means the boot continued', async () => {
  const m = fakeMachine({script: [awaiting(5), null], onUnlock: async () => ['throw']});
  const d = start(m);
  await d.done;
  assert.equal(d.state, 'unlocked');
  assert.equal(posts(m.calls).length, 1);
});

test('delivery attempts are bounded', async () => {
  const m = fakeMachine({script: [awaiting(5)], onUnlock: async () => [200, {result: 'unknown'}]});
  const d = start(m);
  await d.done;
  assert.equal(d.state, 'failed');
  assert.equal(posts(m.calls).length, 3);
});

test('expires without sending when the prompt never appears', async () => {
  const m = fakeMachine({script: [null], onUnlock: async () => assert.fail('must not send')});
  const d = start(m, {timeoutMs: 60000});
  await d.done;
  assert.equal(d.state, 'expired');
});

test('stops on a lockout', async () => {
  const m = fakeMachine({script: [{...awaiting(0), locked_out_seconds: 300}], onUnlock: async () => assert.fail('must not send')});
  const d = start(m);
  await d.done;
  assert.equal(d.state, 'locked_out');
  const m2 = fakeMachine({script: [awaiting(1)], onUnlock: async () => [429, {result: 'locked_out', retry_after_seconds: 42}]});
  const d2 = start(m2);
  await d2.done;
  assert.equal(d2.state, 'locked_out');
  assert.match(d2.detail, /42/);
});

test('cancel before the prompt never sends', async () => {
  const m = fakeMachine({script: [null, null, awaiting()], onUnlock: async () => assert.fail('must not send')});
  const d = start(m, {onUpdate: s => { if (s.state === 'waiting') s.cancel(); }});
  await d.done;
  assert.equal(d.state, 'cancelled');
});

test('an unlock from elsewhere ends a pending correction', async () => {
  const m = fakeMachine({script: [awaiting(5), awaiting(4), null], onUnlock: async () => [200, {result: 'rejected'}]});
  const d = start(m);
  await d.done;
  assert.equal(d.state, 'unlocked');
  assert.equal(posts(m.calls).length, 1);
});

test('direct reads map to boot states and check identity', async () => {
  const read = s => readUnlockStatus({host: 'ats', ip: '192.0.2.10', port: 443,
    fetchImpl: async url => {
      assert.equal(url, 'https://192.0.2.10/api/status');
      if (s === null) throw new TypeError('Failed to fetch');
      return {ok: true, json: async () => s};
    }});
  assert.equal(directBootState(await read(null)), 'offline');
  assert.equal(directBootState(await read({host: 'ats', state: 'awaiting', locked_out_seconds: 0})), 'awaiting_unlock');
  assert.equal(directBootState(await read({host: 'ats', state: 'checking'})), 'unlocking');
  assert.equal(directBootState(await read({host: 'ats', state: 'no_prompt'})), 'starting');
  assert.equal(directBootState(await read({host: 'ats', state: 'awaiting', locked_out_seconds: 9})), 'locked_out');
  assert.equal(directBootState(await read({host: 'nx', state: 'awaiting'})), 'unverified');
  assert.equal(directBootState(await read({unexpected: true})), 'offline');
});

test('an unlock after the fact delivers at once to a waiting machine', async () => {
  const m = fakeMachine({script: [awaiting()], onUnlock: async () => [200, {result: 'accepted'}]});
  const d = start(m);
  await d.done;
  assert.equal(d.state, 'unlocked');
  assert.equal(m.calls.filter(c => c.url.endsWith('/api/status')).length, 1);
});
