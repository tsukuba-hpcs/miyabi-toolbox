// Node 24+: node --test tests/pi-notify.test.mjs
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import extension from '../pi/miyabi-notify.ts';

test('only the idle, matching Pi session consumes mail, after message_end', async t => {
  const home = await mkdtemp(join(tmpdir(), 'miyabi-pi-'));
  const original = process.env.HOME;
  process.env.HOME = home;
  t.after(async () => {
    process.env.HOME = original;
    await rm(home, { recursive: true, force: true });
  });
  let tick, idle = false;
  t.mock.method(global, 'setInterval', callback => {
    tick = callback;
    return { unref() {} };
  });
  const hooks = {}, sent = [];
  extension({ on: (name, handler) => hooks[name] = handler,
    sendMessage: (message, options) => sent.push({ role: 'custom', ...message, options }) });
  const start = id => hooks.session_start({}, { hasUI: true, isIdle: () => idle,
    sessionManager: { getSessionId: () => id } });
  await start('first');
  hooks.session_shutdown();
  const file = join(home, '.pi/agent/miyabi-inbox/first', 'a'.repeat(64) + '.json');
  await writeFile(file, JSON.stringify({ message: 'job ended', msg_id: 'n:1' }));
  await start('second');
  idle = true;
  await tick();
  hooks.session_shutdown();
  await start('first');
  idle = false;
  await tick();
  assert.equal(sent.length, 0);
  idle = true;
  await tick();
  await tick();
  assert.equal(sent.length, 1);
  assert.match(sent[0].content, /job ended/);
  assert.deepEqual(sent[0].options, { triggerTurn: true, deliverAs: 'followUp' });
  await readFile(file);
  await hooks.message_end({ message: sent[0] });
  await assert.rejects(readFile(file), { code: 'ENOENT' });
  hooks.session_shutdown();
});
