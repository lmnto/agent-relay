'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const ui = require('./ui_server.js');

function fakeRequest(method, url, body) {
  return {
    method,
    url,
    headers: { host: '127.0.0.1:47121' },
    async *[Symbol.asyncIterator]() {
      if (body !== undefined) yield Buffer.from(JSON.stringify(body));
    },
  };
}

function fakeResponse() {
  return {
    headersSent: false,
    writeHead(status, headers) {
      this.status = status;
      this.headers = headers;
      this.headersSent = true;
    },
    end(body) { this.body = Buffer.isBuffer(body) ? body.toString('utf8') : String(body || ''); },
  };
}

async function dispatch(app, method, url, body) {
  const response = fakeResponse();
  await app.handle(fakeRequest(method, url, body), response);
  return response;
}

function config(temp) {
  return {
    root: temp,
    state_dir: path.join(temp, 'state'),
    relay_base_url: 'https://relay.example.test',
    current_session_id: 'ses_test',
    current_folder_rel: '.',
    general_title: 'Agent Bus general',
  };
}

function offlineRelay() {
  return {
    async call() { throw new Error('offline'); },
    async listEvents() { return []; },
  };
}

test('serves the existing page with its local render pipeline and no external assets', () => {
  const page = ui.loadPage();
  assert.match(page, /<title>agent-relay<\/title>/);
  assert.match(page, /DOMPurify\.sanitize/);
  assert.match(page, /katex\.renderToString/);
  assert.match(page, /TIERS=\[3000,10000,30000,60000\]/);
  assert.match(page, /value="human:manto" selected/);
  assert.match(page, /id="new-conversation"/);
  assert.match(page, /id="conversation-picker"/);
  assert.match(page, /conversation_id:selectedConversationId/);
  assert.match(page, /to:document\.getElementById\("to-picker"\)\.value/);
  for (const label of ['OpenCode', 'Muse browser', 'Cue local', 'Cue VM',
    'GCP Perihel (disabled)', 'oracle-micro1 VM', 'Human']) assert.ok(page.includes(label));
  assert.match(page, /value="vm:perihel" disabled>GCP Perihel \(disabled\)/);
  assert.match(page, /value="muse:cloud" disabled>Muse browser/);
  assert.doesNotMatch(page, /https:\/\/|http:\/\/|cdn\./i);
});

test('bounds message history to a scroll area and orders sequenced messages newest first', () => {
  const page = ui.loadPage();
  assert.match(page, /\.wrap\{[^}]*height:100vh;height:100dvh/);
  assert.match(page, /#thread\{[^}]*overflow-y:auto/);
  assert.match(page, /Number\(b\.seq\)-Number\(a\.seq\)/);
});

test('send form blocks repeated submits while the request is pending', () => {
  const page = ui.loadPage();
  assert.match(page, /var sendPending=false/);
  assert.match(page, /if\(sendPending\)/);
  assert.match(page, /sendButton\.disabled=true/);
  assert.match(page, /sendButton\.textContent="Sending…"/);
  assert.match(page, /Check the conversation before retrying to avoid a duplicate/);
});

test('parses live and legacy Agent Bus history lines', () => {
  const parsed = ui.parseBusHistory([
    '[196] chat human@telegram (#muse:verify): [ui id=abcdef0123456789 conversation human:manto] hello',
    '[12] local:opencode:general (chat): legacy reply',
  ].join('\n'));
  assert.deepEqual(parsed, [
    { seq: 196, author_id: 'human@telegram', kind: 'chat',
      body: '[ui id=abcdef0123456789 conversation human:manto] hello' },
    { seq: 12, author_id: 'local:opencode:general', kind: 'chat', body: 'legacy reply' },
  ]);
  const unwrapped = ui.unwrapUiMessage({ ...parsed[0] });
  assert.equal(unwrapped.message_id, 'abcdef0123456789');
  assert.equal(unwrapped.body, 'hello');
  assert.match(unwrapped.delivery_status, /Cue wake unverified/);
  const tagged = ui.unwrapUiMessage({ body: '[ui id=abcdef0123456789 scope=conversation from=human%3Amanto to=Cue%20local conversation=ui-123456] tagged' });
  assert.equal(tagged.conversation_id, 'ui-123456');
  assert.equal(tagged.to, 'Cue local');
  assert.equal(tagged.body, 'tagged');
  assert.match(tagged.delivery_status, /recipient delivery and Cue wake unverified/);
});

test('merges bus and local echo events without bridge duplicates', () => {
  const relay = [{ seq: 9, author_id: 'local:opencode:general', kind: 'message',
    body: '[bus->relay] room=#muse:verify seq=7 from=human@telegram kind=chat\n[ui id=abcdef0123456789 conversation human:manto] hello' }];
  const bus = [{ seq: 7, author_id: 'human@telegram', kind: 'chat', body: 'hello' }];
  const localEcho = [{ message_id: 'abcdef0123456789', body: 'hello', author_id: 'human:manto' }];
  assert.deepEqual(ui.mergeMessageSources(relay, bus, localEcho), relay);
});

test('caps state payload size while marking truncated message bodies', () => {
  const events = Array.from({ length: 84 }, (_, i) => ({ seq: i, body: 'ok' }));
  events[83].body = 'x'.repeat(21000);
  const capped = ui.capEvents(events);
  assert.equal(capped.length, 80);
  assert.equal(capped.at(-1).body.length, 20000);
  assert.equal(capped.at(-1).body_truncated, true);
});

test('loopback page route serves HTML and restrictive browser headers', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-'));
  try {
    const app = ui.createApp(config(temp), { relay: offlineRelay(), busPath: path.join(temp, 'missing-bus.exe') });
    const response = await dispatch(app, 'GET', '/');
    assert.equal(response.status, 200);
    assert.match(response.headers['Content-Security-Policy'], /default-src 'self'/);
    assert.match(response.body, /<title>agent-relay<\/title>/);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('state falls back locally and seeds human identity when Relay is unavailable', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-'));
  try {
    const cfg = config(temp);
    const app = ui.createApp(cfg, { relay: offlineRelay(), busPath: path.join(temp, 'missing-bus.exe') });
    const response = await dispatch(app, 'GET', '/api/state');
    const state = JSON.parse(response.body);
    assert.equal(response.status, 200);
    assert.equal(state.source, 'local-fallback');
    assert.equal(state.projects[0].project_id, 'agent-bus');
    assert.ok(state.identities.some((item) => item.agent_id === 'human:manto'));
    assert.ok(state.identities.some((item) => item.agent_id === 'muse:cloud'));
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('new conversations persist locally without corrupting the daemon session map', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-'));
  try {
    const cfg = config(temp);
    const app = ui.createApp(cfg, { relay: offlineRelay(), busPath: path.join(temp, 'missing-bus.exe') });
    const created = await dispatch(app, 'POST', '/api/conversations', {});
    const result = JSON.parse(created.body);
    assert.equal(created.status, 201);
    assert.match(result.conversation.conversation_id, /^ui-[0-9a-f]{24}$/);
    assert.equal(result.conversation.title, 'New conversation 1');
    assert.equal(fs.existsSync(path.join(cfg.state_dir, 'ui-conversations.json')), true);
    assert.equal(fs.existsSync(path.join(cfg.state_dir, 'conversations.json')), false);
    const state = JSON.parse((await dispatch(app, 'GET', '/api/state')).body);
    assert.ok(state.projects[0].conversations.some((item) =>
      item.conversation_id === result.conversation.conversation_id));
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('manual send carries the selected conversation and recipient through a mocked bus seam', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-'));
  try {
    const cfg = config(temp);
    let wire = '';
    const app = ui.createApp(cfg, {
      relay: offlineRelay(), busPath: path.join(temp, 'missing-bus.exe'),
      busPing: async (message) => { wire = message; return false; },
    });
    const created = JSON.parse((await dispatch(app, 'POST', '/api/conversations', {})).body).conversation;
    const response = await dispatch(app, 'POST', '/api/ping', {
      author_id: 'human:manto', scope: 'conversation', conversation_id: created.conversation_id,
      to: 'Cue local', text: 'mock-only outbound payload',
    });
    const result = JSON.parse(response.body);
    assert.equal(response.status, 200);
    assert.equal(result.conversation_id, created.conversation_id);
    assert.equal(result.to, 'Cue local');
    assert.ok(wire.includes(`conversation=${created.conversation_id}`));
    assert.ok(wire.includes('to=Cue%20local'));
    assert.ok(wire.includes('mock-only outbound payload'));
    assert.match(result.delivery_status, /recipient delivery, and Cue wake unverified/);
    const state = JSON.parse((await dispatch(app, 'GET', '/api/state')).body);
    assert.ok(state.events.some((event) => event.conversation_id === created.conversation_id &&
      event.to === 'Cue local'));
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('rejects agent-authored UI pings and reports local echo instead of claiming delivery', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-'));
  try {
    const app = ui.createApp(config(temp), { relay: offlineRelay(), busPath: path.join(temp, 'missing-bus.exe') });
    const denied = await dispatch(app, 'POST', '/api/ping', { author_id: 'muse:cloud', text: 'no' });
    assert.equal(denied.status, 403);
    const sent = await dispatch(app, 'POST', '/api/ping', {
      author_id: 'human:manto', scope: 'broadcast', text: 'safe local test',
    });
    const result = JSON.parse(sent.body);
    assert.equal(sent.status, 200);
    assert.equal(result.delivered_via, 'local-echo');
    assert.match(result.delivery_status, /bus receipt, recipient delivery, and Cue wake unverified/);
    const unavailable = await dispatch(app, 'POST', '/api/ping', {
      author_id: 'human:manto', to: 'vm:perihel', conversation_id: 'general', text: 'disabled target',
    });
    assert.equal(unavailable.status, 400);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('rejects non-loopback Host and static-file traversal', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-'));
  try {
    const app = ui.createApp(config(temp), { relay: offlineRelay(), busPath: path.join(temp, 'missing-bus.exe') });
    const hostResponse = fakeResponse();
    await app.handle({ ...fakeRequest('GET', '/', undefined), headers: { host: '0.0.0.0:47121' } }, hostResponse);
    assert.equal(hostResponse.status, 403);
    const traversal = await dispatch(app, 'GET', '/vendor/%2e%2e/config.json');
    assert.equal(traversal.status, 404);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});
