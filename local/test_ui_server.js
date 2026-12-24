'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const ui = require('./ui_server.js');
const cli = require('./relay-ui-cli.js');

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

test('serves the shared page with a sanitized local render pipeline and no external assets', () => {
  const page = ui.loadPage();
  assert.match(page, /<title>Agent Relay · Local<\/title>/);
  assert.match(page, /DOMPurify\.sanitize/);
  assert.match(page, /katex\.renderToString/);
  assert.match(page, /TIERS=\[15000,30000,60000\]/);
  assert.match(page, /document\.hidden\?60000:TIERS\[idleTier\]/);
  assert.match(page, /value="human:manto" selected/);
  assert.match(page, /id="new-conversation"/);
  assert.match(page, /id="conversation-picker"/);
  assert.match(page, /conversation_id:selectedConversationId/);
  assert.match(page, /to:document\.getElementById\("to-picker"\)\.value/);
  for (const label of ['OpenCode', 'Muse browser', 'Cue local', 'Cue VM',
    'GCP Perihel', 'oracle-micro1 VM', 'Human', 'Search title, ID, messages']) assert.ok(page.includes(label));
  assert.match(page, /presence==="disabled"\?" · disabled"/);
  assert.match(page, /aria-label="Conversation messages"/);
  assert.doesNotMatch(page, /https:\/\/|http:\/\/|cdn\./i);
});

test('keeps chat composer pinned and renders sequenced messages oldest to newest', () => {
  const page = ui.loadPage();
  assert.match(page, /\.app\{height:100dvh/);
  assert.match(page, /\.thread\{flex:1 1 auto;min-height:0;overflow:auto/);
  assert.match(page, /return as-bs/);
  assert.match(page, /th\.scrollTop=th\.scrollHeight/);
  assert.match(page, /else th\.scrollTop=priorTop/);
  assert.match(page, /scrollbar-width:thin/);
  assert.match(page, /overflow-wrap:anywhere/);
});

test('send form blocks repeated submits while the request is pending', () => {
  const page = ui.loadPage();
  assert.match(page, /sendPending=false/);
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

test('ranked conversation search prefers exact IDs, then titles, then message content', () => {
  const projects = [{ conversations: [
    { conversation_id: 'conv-needle-42', title: 'A general thread' },
    { conversation_id: 'conv-title-2', title: 'Needle planning' },
    { conversation_id: 'conv-body-3', title: 'Archive' },
  ] }];
  const events = [{ conversation_id: 'conv-body-3', body: 'The needle is in this note.' }];
  const found = ui.rankConversationSearch('needle', projects, events);
  assert.deepEqual(found.map((item) => item.conversation_id), ['conv-needle-42', 'conv-title-2', 'conv-body-3']);
  assert.equal(found[1].match, 'title');
  assert.equal(found[2].match, 'message');
  assert.equal(ui.rankConversationSearch('conv-needle-42', projects, events)[0].score, 1200);
});

test('online, busy, and idle require a heartbeat no older than 90 seconds', () => {
  const now = Date.now() / 1000;
  assert.equal(ui.validatedPresence({ agent_id: 'x', presence: 'online' }), 'offline');
  assert.equal(ui.validatedPresence({ agent_id: 'x', presence: 'busy', last_seen: now - 91 }), 'offline');
  assert.equal(ui.validatedPresence({ agent_id: 'x', presence: 'idle', last_seen: now - 20 }), 'idle');
  assert.equal(ui.validatedPresence({ agent_id: 'x', presence: 'busy', last_seen: new Date((now - 20) * 1000).toISOString() }), 'busy');
  assert.equal(ui.validatedPresence({ agent_id: 'x', presence: 'online', last_seen: 'not-a-timestamp' }), 'offline');
  assert.equal(ui.validatedPresence({ agent_id: 'vm:perihel', presence: 'online', last_seen: now }), 'disabled');
});

test('task summary exposes generic status and rationale without task text or identifiers', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-'));
  try {
    const cfg = config(temp);
    fs.mkdirSync(cfg.state_dir, { recursive: true });
    fs.writeFileSync(path.join(cfg.state_dir, 'tasks.json'), JSON.stringify({
      subtasks: { sub_secret: { id: 'sub_secret', title: 'synthetic raw task text', status: 'running', job_id: 'job_secret' } },
      approvals: { job_private: { job_id: 'job_private', state: 'blocked-approval', reason: 'synthetic private reasoning', blocked_by: 'private-author' } },
      assignments: [{ task: 'synthetic command: node private.js', assignee: 'private-recipient', author: 'private-author' }],
      bid_notices: [{ task: 'another synthetic task', author: 'private-author' }],
    }));
    const app = ui.createApp(cfg, { relay: offlineRelay(), busPath: path.join(temp, 'missing-bus.exe') });
    const response = await dispatch(app, 'GET', '/api/tasks');
    const summary = JSON.parse(response.body);
    const projection = JSON.stringify(summary);
    for (const secret of ['synthetic raw task text', 'synthetic private reasoning', 'node private.js',
      'job_secret', 'job_private', 'private-author', 'private-recipient']) {
      assert.equal(projection.includes(secret), false, `summary leaked ${secret}`);
    }
    assert.equal(summary.subtasks[0].status_code, 'in_progress');
    assert.equal(summary.subtasks[0].status, 'In progress');
    assert.equal(summary.approvals[0].status, 'Awaiting approval');
    assert.equal(summary.assignments[0].rationale, 'Assignment recorded; execution status is not verified.');
    assert.equal(summary.bid_notices[0].status, 'Notice only');
    assert.deepEqual(ui.taskStatusSummary('unexpected secret string'), {
      status_code: 'unknown', status: 'Status unavailable',
      rationale: 'No recognized status was recorded.',
    });
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('agent CLI parses structured read commands and rejects non-loopback hosts', () => {
  const args = cli.parse(['search', 'words', 'from', 'message', '--json']);
  assert.equal(args.command, 'search');
  assert.equal(args.query, 'words from message');
  assert.equal(args.json, true);
  assert.throws(() => cli.parse(['--base-url', 'http://192.168.1.5:47121', 'status']), /loopback/);
  assert.match(cli.usage(), /does not send messages/);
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
    assert.match(response.body, /<title>Agent Relay · Local<\/title>/);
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
    const originResponse = fakeResponse();
    await app.handle({ ...fakeRequest('POST', '/api/ping', { text: 'no' }),
      headers: { host: '127.0.0.1:47121', origin: 'http://192.168.1.4:47121' } }, originResponse);
    assert.equal(originResponse.status, 403);
    const traversal = await dispatch(app, 'GET', '/vendor/%2e%2e/config.json');
    assert.equal(traversal.status, 404);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('busPing confirms only the newly observed exact UI message ID and wire envelope', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-bus-ping-success-'));
  try {
    const messageId = 'abcdef0123456789abcdef0123456789';
    const wire = `[ui id=${messageId} scope=broadcast from=human%3Amanto to=muse%3Acloud conversation=general] synthetic mock payload`;
    const calls = [];
    const app = ui.createApp(config(temp), {
      relay: offlineRelay(), busPath: path.join(temp, 'no-real-bus'),
      runBus: async (...args) => {
        calls.push(args);
        if (args[0] === 'send') return { code: 0, stdout: '', stderr: '' };
        return { code: 0, stdout: `[41] chat human@telegram (#muse:verify): ${wire}\n`, stderr: '' };
      },
    });
    assert.equal(await app.busPing(wire), true);
    assert.deepEqual(calls.map((args) => args[0]), ['send', 'history']);
    assert.equal(calls[0].at(-1), wire);
    const visibleHistory = await app.busHistory();
    assert.equal(visibleHistory[0].message_id, messageId);
    assert.equal(Object.hasOwn(visibleHistory[0], 'wire_body'), false);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('busPing rejects history with a different ID or a changed wire envelope', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-bus-ping-mismatch-'));
  try {
    const messageId = 'abcdef0123456789abcdef0123456789';
    const wire = `[ui id=${messageId} scope=broadcast from=human%3Amanto to=muse%3Acloud conversation=general] synthetic mock payload`;
    const sameIdChangedEnvelope = wire.replace('synthetic mock payload', 'changed mock payload');
    const differentIdSamePayload = wire.replace(messageId, '11111111111111111111111111111111');
    const app = ui.createApp(config(temp), {
      relay: offlineRelay(), busPath: path.join(temp, 'no-real-bus'),
      runBus: async (...args) => args[0] === 'send'
        ? { code: 0, stdout: '', stderr: '' }
        : { code: 0, stdout: [sameIdChangedEnvelope, differentIdSamePayload]
          .map((body, index) => `[${index + 1}] chat human@telegram (#muse:verify): ${body}`).join('\n') + '\n', stderr: '' },
    });
    assert.equal(await app.busPing(wire), false);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('busPing reports no receipt when mocked history has no messages', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-bus-ping-empty-'));
  try {
    const wire = '[ui id=abcdef0123456789abcdef0123456789 scope=broadcast from=human%3Amanto to=muse%3Acloud conversation=general] synthetic mock payload';
    const calls = [];
    const app = ui.createApp(config(temp), {
      relay: offlineRelay(), busPath: path.join(temp, 'no-real-bus'),
      runBus: async (...args) => {
        calls.push(args[0]);
        return args[0] === 'send'
          ? { code: 0, stdout: '', stderr: '' }
          : { code: 0, stdout: '', stderr: '' };
      },
    });
    assert.equal(await app.busPing(wire), false);
    assert.deepEqual(calls, ['send', 'history']);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('coalesces and caches authenticated Worker v5 reads without ETag or 410 dependence', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-worker-v5-'));
  try {
    const cfg = config(temp);
    const calls = [];
    const fetchImpl = async (url, options) => {
      const parsed = new URL(url);
      calls.push(parsed.pathname);
      assert.equal(options.headers.Authorization,
        `Bearer ${fs.readFileSync(path.join(cfg.state_dir, 'token.txt'), 'utf8').trim()}`);
      assert.equal(options.headers['User-Agent'], 'agent-relay/5');
      assert.equal(options.headers['If-None-Match'], undefined);
      let payload;
      if (parsed.pathname === '/relay/projects') {
        payload = { projects: [{ project_id: 'agent-bus', title: 'Agent Bus',
          conversations: [{ conversation_id: 'general', title: 'General' }] }] };
      } else if (parsed.pathname === '/relay/events') {
        assert.equal(parsed.searchParams.get('since'), '0');
        assert.equal(parsed.searchParams.get('limit'), '50');
        payload = { events: [{ seq: 1, author_id: 'human@telegram', kind: 'chat',
          conversation_id: 'general', body: 'mock Worker v5 event' }], next_since: 1 };
      } else if (parsed.pathname === '/relay/jobs') {
        assert.equal(parsed.searchParams.get('limit'), '20');
        payload = { jobs: [], count: 0 };
      } else if (parsed.pathname === '/relay/identities') {
        payload = { identities: [] };
      } else {
        throw new Error(`unexpected Worker route ${parsed.pathname}`);
      }
      return new Response(JSON.stringify(payload), { status: 200,
        headers: { 'Content-Type': 'application/json' } });
    };
    const app = ui.createApp(cfg, { fetchImpl, busPath: path.join(temp, 'missing-bus.exe') });
    const [first, concurrent] = await Promise.all([
      dispatch(app, 'GET', '/api/state'), dispatch(app, 'GET', '/api/state'),
    ]);
    assert.equal(JSON.parse(first.body).source, 'relay');
    assert.equal(JSON.parse(first.body).events[0].body, 'mock Worker v5 event');
    assert.equal(JSON.parse(concurrent.body).events[0].body, 'mock Worker v5 event');
    assert.equal(calls.length, 4);
    assert.deepEqual(new Set(calls), new Set([
      '/relay/projects', '/relay/events', '/relay/jobs', '/relay/identities',
    ]));
    await dispatch(app, 'GET', '/api/state');
    assert.equal(calls.length, 4, 'subsequent polls reuse the bounded state and identity cache');
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('Worker 429 applies Retry-After backoff without retrying or spending more requests', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-worker-429-'));
  try {
    const cfg = config(temp);
    let requests = 0;
    const client = new ui.RelayClient(cfg, async (_url, options) => {
      requests += 1;
      assert.match(options.headers.Authorization, /^Bearer /);
      assert.equal(options.headers['User-Agent'], 'agent-relay/5');
      return new Response(JSON.stringify({ error: 'rate limited, back off' }), {
        status: 429, headers: { 'Retry-After': '45' },
      });
    });
    await assert.rejects(client.call('GET', '/relay/projects'), /HTTP 429/);
    await assert.rejects(client.call('GET', '/relay/identities'), /backing off/);
    assert.equal(requests, 1);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});

test('Bus history uses bounded incremental since/limit queries and merges new sequences', async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-node-bus-cursor-'));
  try {
    const historyCalls = [];
    const app = ui.createApp(config(temp), {
      relay: offlineRelay(), busPath: path.join(temp, 'unused-bus'),
      runBus: async (...args) => {
        historyCalls.push(args);
        const since = args[args.indexOf('--since') + 1];
        const seq = since === '0' ? 41 : 42;
        return { code: 0, stdout: `[${seq}] local:opencode:general (chat): bus event ${seq}\n` };
      },
    });
    const first = await app.busHistory();
    const second = await app.busHistory();
    assert.deepEqual(first.map((event) => event.seq), [41]);
    assert.deepEqual(second.map((event) => event.seq), [41, 42]);
    assert.deepEqual(historyCalls.map((args) => [args[args.indexOf('--since') + 1],
      args[args.indexOf('--limit') + 1]]), [['0', '100'], ['41', '100']]);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
});
