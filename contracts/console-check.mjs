// Standalone fixture consumer. No browser, application services or npm packages.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createHmac } from 'node:crypto';

const read = file => readFileSync(new URL('./fixtures/' + file, import.meta.url), 'utf8');
const {scenarios} = JSON.parse(read('scenarios.json'));
const approved = scenarios.find(row => row.name === 'approved');

const frames = read('approved.sse').replaceAll('\r\n', '\n').split('\n\n');
const events = frames.filter(frame => frame.startsWith('id: ')).map(frame => {
  const fields = Object.fromEntries(frame.split('\n').map(line => {
    const i = line.indexOf(':');
    return [line.slice(0, i), line.slice(i + 1).trimStart()];
  }));
  const event = JSON.parse(fields.data);
  assert.equal(fields.id, event.event_id);
  assert.equal(fields.event, 'action.changed');
  assert.equal(fields.event, event.type);
  return event;
});
assert.deepEqual(events, approved.events);
assert.equal(events[0].action_id, approved.receipt.body.action_id);

for (const {name, receipt, events, action} of scenarios) {
  // A stale event delivered after reconnect must not overwrite the latest snapshot.
  let view = {action_id: receipt.body.action_id, version: 0};
  for (const event of [...events, events[0]]) {
    assert.equal(event.action_id, view.action_id);
    if (event.version <= view.version) continue;
    assert.equal(event.version, view.version + 1);
    view = event;
  }
  assert.equal(view.status, action.status);
  assert.equal(view.version, action.version);
  console.log(name.padEnd(18), events.map(e => e.status).join(' -> '));
}

const v = JSON.parse(read('signing.json'));
for (const [payload, expected] of [[v.raw_body, v.execute_signature], ['GET.' + v.get_path, v.get_signature]]) {
  const digest = createHmac('sha256', v.test_secret).update(v.timestamp + '.' + payload).digest('hex');
  assert.equal(digest, expected);
}
console.log('OK: SSE, ' + scenarios.length + ' snapshots, 2 signing vectors');
