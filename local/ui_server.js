#!/usr/bin/env node
'use strict';

/**
 * Canonical local UI server for Agent Relay.
 *
 * Serves the shared ui_page.html also used by the Python fallback. The server and all API routes bind to
 * 127.0.0.1 only. Relay credentials stay on the server; the browser receives
 * only the page/API JSON. Agent Bus sends are reported as received only after
 * an exact match is visible in room history.
 *
 * Run from any directory:
 *   node local/ui_server.js [--port 47121] [--config local/config.json]
 */
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const crypto = require('node:crypto');
const { execFile } = require('node:child_process');
const { promisify } = require('node:util');

const execFileAsync = promisify(execFile);
const LOCAL_EVENTS_MAX = 80;
const MAX_EVENTS = 80;
const MAX_BODY_CHARS = 20000;
const STATE_CACHE_MS = 15000;
const UPSTREAM_BACKOFF_MS = 30000;
const BUS_HISTORY_LIMIT = 100;
const BUS_AGENT_ID = 'human@telegram';
const UI_MESSAGE_RE = /^\[ui id=([0-9a-f]+) ([^\]]+)\]\s?/;
const HISTORY_RE = /^\[(\d+)\]\s+(\S+)\s+(\S+)\s+\(([^)]+)\):\s?(.*)$/;
const HISTORY_RE_ALT = /^\[(\d+)\]\s+(\S+)\s+\(([^)]+)\):\s?(.*)$/;
const RELAY_PREFIX = '[relay->bus] ';
const BUS_PREFIX = '[bus->relay] ';
const LOCAL_AUTHOR = 'local:opencode:general';
const ALLOWED_AUTHORS = new Set(['human:manto', 'computer:manto', 'phone:manto']);
// Known IDs come from the local identity registry. The three Cue/VM labels
// absent from that registry remain display-key tags, not invented agent IDs.
const RECIPIENT_ROSTER = [
  { value: 'local:opencode:general', label: 'OpenCode', disabled: false, fromAllowed: false },
  { value: 'muse:cloud', label: 'Muse browser', disabled: false, fromAllowed: false },
  { value: 'Cue local', label: 'Cue local', disabled: false, fromAllowed: false },
  { value: 'Cue VM', label: 'Cue VM', disabled: false, fromAllowed: false },
  { value: 'vm:perihel', label: 'GCP Perihel', disabled: true, fromAllowed: false },
  { value: 'oracle-micro1 VM', label: 'oracle-micro1 VM', disabled: false, fromAllowed: false },
  { value: 'human:manto', label: 'Human', disabled: false, fromAllowed: true },
];
const ALLOWED_RECIPIENTS = new Set(RECIPIENT_ROSTER.filter((item) => !item.disabled).map((item) => item.value));
const PALETTE = ['#2563eb', '#059669', '#7c3aed', '#db2777', '#ea580c',
  '#0891b2', '#65a30d', '#9333ea', '#0f766e', '#b45309'];

function parseArgs(argv) {
  const args = { port: 47121, config: path.join(__dirname, 'config.json') };
  for (let i = 0; i < argv.length; i += 1) {
    const key = argv[i];
    if (key === '--port' || key === '--config') {
      const value = argv[i + 1];
      if (!value) throw new Error(`missing value for ${key}`);
      if (key === '--port') args.port = Number(value);
      else args.config = path.resolve(value);
      i += 1;
    } else if (key === '-h' || key === '--help') {
      args.help = true;
    } else {
      throw new Error(`unknown argument: ${key}`);
    }
  }
  if (!args.help && (!Number.isInteger(args.port) || args.port < 1 || args.port > 65535)) {
    throw new Error('--port must be an integer from 1 to 65535');
  }
  return args;
}

function loadConfig(configPath) {
  const cfg = JSON.parse(fs.readFileSync(configPath, 'utf8'));
  for (const key of ['root', 'state_dir', 'relay_base_url']) {
    if (typeof cfg[key] !== 'string' || !cfg[key]) throw new Error(`config missing ${key}`);
  }
  const relayUrl = new URL(cfg.relay_base_url);
  if (relayUrl.protocol !== 'https:' || relayUrl.username || relayUrl.password) {
    throw new Error('relay_base_url must be an HTTPS URL without embedded credentials');
  }
  return cfg;
}

function readJson(filePath, fallback) {
  try {
    return JSON.parse(fs.readFileSync(filePath, 'utf8'));
  } catch {
    return fallback;
  }
}

function ensureToken(stateDir) {
  const filePath = path.join(stateDir, 'token.txt');
  try {
    const token = fs.readFileSync(filePath, 'utf8').trim();
    if (token) return token;
  } catch {}
  fs.mkdirSync(stateDir, { recursive: true });
  const token = crypto.randomBytes(32).toString('base64url');
  fs.writeFileSync(filePath, token, { encoding: 'utf8', flag: 'wx', mode: 0o600 });
  return token;
}

function loadPage() {
  return fs.readFileSync(path.join(__dirname, 'ui_page.html'), 'utf8');
}

function parseBusHistory(text) {
  const out = [];
  for (const line of String(text || '').split(/\r?\n/)) {
    let match = HISTORY_RE.exec(line);
    if (match && match[3].includes('@')) {
      out.push({ seq: Number(match[1]), author_id: match[3], kind: match[2], body: match[5] });
      continue;
    }
    match = HISTORY_RE_ALT.exec(line);
    if (match) {
      out.push({ seq: Number(match[1]), author_id: match[2], kind: match[3], body: match[4] });
    }
  }
  return out;
}

function unwrapUiMessage(event) {
  const copy = { ...event };
  const match = UI_MESSAGE_RE.exec(String(copy.body || ''));
  if (match) {
    copy.message_id = match[1];
    const metadata = match[2].trim().split(/\s+/);
    const fields = Object.fromEntries(metadata.filter((part) => part.includes('='))
      .map((part) => { const at = part.indexOf('='); return [part.slice(0, at), part.slice(at + 1)]; }));
    try { if (fields.conversation) copy.conversation_id = decodeURIComponent(fields.conversation); } catch {}
    try { if (fields.to) copy.to = decodeURIComponent(fields.to); } catch {}
    if (fields.scope) copy.scope = fields.scope;
    copy.body = String(copy.body).slice(match[0].length);
    copy.delivery_status = 'Local bus receipt confirmed; recipient delivery and Cue wake unverified.';
  }
  return copy;
}

function busEventMirrored(busEvent, relayEvents) {
  const seq = busEvent.seq;
  const author = busEvent.author_id || '';
  const kind = busEvent.kind || '';
  const body = String(busEvent.body || '');
  for (const remote of relayEvents) {
    const remoteBody = String(remote.body || '');
    if (remoteBody.startsWith(BUS_PREFIX) &&
        remoteBody.includes(`seq=${seq} from=${author} kind=${kind}\n`)) return true;
    if (body.startsWith(RELAY_PREFIX) && remote.seq != null) {
      const marker = `${RELAY_PREFIX}seq=${remote.seq} author=${remote.author_id} `;
      if (body.startsWith(marker)) return true;
    }
  }
  return false;
}

function mergeMessageSources(relayEvents, busEvents, localEvents = []) {
  const merged = [...relayEvents];
  for (const event of busEvents) {
    if (!busEventMirrored(event, relayEvents)) merged.push(event);
  }
  const sourceBodies = merged.map((event) => String(event.body || ''));
  for (const event of localEvents.slice(-LOCAL_EVENTS_MAX)) {
    const messageId = event.message_id;
    if (messageId && sourceBodies.some((body) => body.includes(messageId))) continue;
    merged.push(event);
    sourceBodies.push(String(event.body || ''));
  }
  return merged;
}

function capEvents(events) {
  return events.slice(-MAX_EVENTS).map((event) => {
    const copy = { ...event };
    const body = copy.body || '';
    if (body.length > MAX_BODY_CHARS) {
      copy.body = body.slice(0, MAX_BODY_CHARS);
      copy.body_truncated = true;
    }
    return copy;
  });
}

function colorFor(agentId, familyColor) {
  if (familyColor) return familyColor;
  const digest = crypto.createHash('sha256').update(agentId).digest('hex');
  return PALETTE[Number(BigInt(`0x${digest}`) % BigInt(PALETTE.length))];
}

function symbolFor(displayName, explicit) {
  if (explicit) return explicit.slice(0, 3).toUpperCase();
  const parts = displayName.replaceAll('-', ' ').split(/\s+/).filter(Boolean);
  if (parts.length >= 2) return `${parts[0][0]}${parts[1][0]}`.toUpperCase();
  return displayName.slice(0, 2).toUpperCase();
}

function makeIdentity(agentId, displayName, kind, trust, options = {}) {
  const color = colorFor(agentId, options.familyColor);
  return {
    agent_id: agentId,
    display_name: displayName,
    kind,
    symbol: symbolFor(displayName, options.symbol),
    avatar: { type: 'initials', seed: agentId, color },
    parent_id: options.parentId || null,
    harness: options.harness || '',
    device: options.device || '',
    trust,
    capabilities: options.capabilities || [],
    presence: options.presence || 'offline',
    last_seen: options.lastSeen ?? null,
  };
}

function seedIdentities(generalSessionId = '', generalTitle = '') {
  const familyColor = '#2563eb';
  const seeds = [
    makeIdentity('human:manto', 'Man To', 'human', 'owner', {
      harness: 'browser', device: 'windows-a', capabilities: ['approve', 'type', 'route'],
      symbol: 'MT', presence: 'offline',
    }),
    makeIdentity('phone:manto', 'Man To (phone)', 'human-device', 'owner', {
      parentId: 'human:manto', symbol: 'MT', familyColor,
    }),
    makeIdentity('computer:manto', 'Man To (computer)', 'human-device', 'owner', {
      parentId: 'human:manto', symbol: 'MT', familyColor,
    }),
    makeIdentity('muse:cloud', 'Muse', 'agent', 'trusted-agent', {
      harness: 'muse', device: 'cloud', capabilities: ['plan', 'research', 'relay'], symbol: 'MC',
    }),
    makeIdentity('local:opencode:general', 'OpenCode general', 'agent', 'trusted-agent', {
      harness: 'opencode', device: 'windows-a', capabilities: ['local-work', 'route'],
      symbol: 'OC', presence: 'offline',
    }),
    makeIdentity('vm:perihel', 'Perihel relay', 'service', 'service', {
      harness: 'relay', device: 'cloud', symbol: 'VP', capabilities: ['relay', 'queue'],
      presence: 'disabled',
    }),
    makeIdentity('web:search-ai', 'Search AI', 'web-agent', 'untrusted-output', {
      capabilities: ['search'], symbol: 'SA',
    }),
  ];
  if (generalSessionId) {
    seeds.push(makeIdentity('local:opencode:general-chat', generalTitle || 'OpenCode general chat',
      'conversation', 'trusted-agent', {
        parentId: 'local:opencode:general', harness: 'opencode', device: 'windows-a',
        symbol: 'OC', familyColor: colorFor('local:opencode:general'), presence: 'busy',
      }));
  }
  return seeds;
}

function normalizeIdentities(relayIdentities, cfg) {
  if (Array.isArray(relayIdentities) && relayIdentities.length) {
    return relayIdentities.map((item) => ({
      agent_id: item.agent_id,
      display_name: item.display_name,
      kind: item.kind,
      symbol: item.symbol,
      color: (item.avatar || {}).color || item.color,
      parent_id: item.parent_id,
      presence: validatedPresence(item),
      last_seen: item.last_seen,
      harness: item.harness,
      device: item.device,
      capabilities: item.capabilities,
      trust: item.trust,
    }));
  }
  return seedIdentities(cfg.current_session_id || '', cfg.general_title || '').map((item) => ({
    agent_id: item.agent_id,
    display_name: item.display_name,
    kind: item.kind,
    symbol: item.symbol,
    color: (item.avatar || {}).color,
    parent_id: item.parent_id,
    presence: validatedPresence(item),
    last_seen: item.last_seen,
    harness: item.harness,
    device: item.device,
    capabilities: item.capabilities,
    trust: item.trust,
  }));
}

function validatedPresence(item) {
  if (item.disabled === true || item.presence === 'disabled' || item.agent_id === 'vm:perihel') return 'disabled';
  const presence = item.presence;
  const rawSeen = item.last_seen;
  const seen = typeof rawSeen === 'number' ? rawSeen
    : (typeof rawSeen === 'string' && rawSeen.trim() !== ''
      ? (/^-?\d+(?:\.\d+)?$/.test(rawSeen.trim()) ? Number(rawSeen) : Date.parse(rawSeen) / 1000)
      : NaN);
  const age = Date.now() / 1000 - seen;
  if (['online', 'busy', 'idle'].includes(presence) && Number.isFinite(seen) && age >= -5 && age <= 90) return presence;
  return 'offline';
}

function rankConversationSearch(query, projects, events) {
  const q = String(query || '').trim().toLocaleLowerCase();
  if (!q) return [];
  const conversations = new Map();
  for (const project of projects || []) {
    for (const item of project.conversations || []) {
      const conversation = typeof item === 'object' && item !== null
        ? item : { conversation_id: String(item), title: String(item) };
      if (conversation.conversation_id) conversations.set(conversation.conversation_id, conversation);
    }
  }
  const texts = new Map();
  for (const event of events || []) {
    const id = event.conversation_id || 'general';
    if (!conversations.has(id)) continue;
    texts.set(id, `${texts.get(id) || ''}\n${String(event.body || event.final_text || '')}`);
  }
  const results = [];
  for (const [id, conversation] of conversations) {
    const title = String(conversation.title || id);
    const idText = id.toLocaleLowerCase();
    const titleText = title.toLocaleLowerCase();
    const body = texts.get(id) || '';
    const bodyText = body.toLocaleLowerCase();
    let score = 0;
    let match = '';
    let snippet = '';
    if (idText === q) { score = 1200; match = 'ID'; }
    else if (idText.startsWith(q)) { score = 900; match = 'ID'; }
    else if (idText.includes(q)) { score = 750; match = 'ID'; }
    else if (titleText === q) { score = 700; match = 'title'; }
    else if (titleText.startsWith(q)) { score = 600; match = 'title'; }
    else if (titleText.split(/\s+/).some((word) => word.startsWith(q))) { score = 500; match = 'title'; }
    else if (titleText.includes(q)) { score = 400; match = 'title'; }
    else if (bodyText.includes(q)) {
      score = 100; match = 'message';
      const at = bodyText.indexOf(q);
      snippet = body.slice(Math.max(0, at - 55), Math.min(body.length, at + q.length + 90)).replace(/\s+/g, ' ').trim();
    }
    if (score) results.push({ conversation_id: id, title, score, match, snippet });
  }
  return results.sort((a, b) => b.score - a.score || a.conversation_id.localeCompare(b.conversation_id)).slice(0, 30);
}

function readConversationMap(stateDir) {
  const data = readJson(path.join(stateDir, 'conversations.json'), {});
  return data && typeof data === 'object' && !Array.isArray(data) ? data : {};
}

function uiConversationStore(stateDir) {
  const data = readJson(path.join(stateDir, 'ui-conversations.json'), []);
  return Array.isArray(data) ? data.filter((item) => item && typeof item.conversation_id === 'string') : [];
}

function saveUiConversationStore(stateDir, conversations) {
  fs.mkdirSync(stateDir, { recursive: true });
  const filePath = path.join(stateDir, 'ui-conversations.json');
  const temporary = `${filePath}.${process.pid}.tmp`;
  fs.writeFileSync(temporary, JSON.stringify(conversations, null, 1), { encoding: 'utf8', mode: 0o600 });
  fs.renameSync(temporary, filePath);
}

function createUiConversation(stateDir, requestedTitle = '') {
  const conversations = uiConversationStore(stateDir);
  const title = String(requestedTitle || '').replace(/[\u0000-\u001f\u007f]/g, ' ').trim().slice(0, 100)
    || `New conversation ${conversations.length + 1}`;
  const conversation = {
    conversation_id: `ui-${crypto.randomBytes(12).toString('hex')}`,
    title,
    folder: '.',
    session_id: null,
    created_at: Date.now() / 1000,
  };
  conversations.push(conversation);
  saveUiConversationStore(stateDir, conversations.slice(-200));
  return conversation;
}

function mergeUiConversations(projects, stateDir) {
  const additions = uiConversationStore(stateDir);
  if (!additions.length) return projects;
  let target = projects.find((project) => project.project_id === 'agent-bus');
  if (!target && projects.length) target = projects[0];
  if (!target) {
    target = { project_id: 'agent-bus', title: 'agent-bus (general)', conversations: [] };
    projects.push(target);
  }
  const existing = new Set((target.conversations || []).map((item) =>
    typeof item === 'object' ? item.conversation_id : item));
  target.conversations = [...(target.conversations || []), ...additions.filter((item) =>
    !existing.has(item.conversation_id))];
  return projects;
}

function taskStore(stateDir) {
  const data = readJson(path.join(stateDir, 'tasks.json'), {});
  return {
    ...data,
    assignments: Array.isArray(data.assignments) ? data.assignments : [],
    bid_notices: Array.isArray(data.bid_notices) ? data.bid_notices : [],
    subtasks: data.subtasks && typeof data.subtasks === 'object' ? data.subtasks : {},
    approvals: data.approvals && typeof data.approvals === 'object' ? data.approvals : {},
  };
}

function saveTaskStore(stateDir, data) {
  fs.mkdirSync(stateDir, { recursive: true });
  const filePath = path.join(stateDir, 'tasks.json');
  const temporary = `${filePath}.${process.pid}.tmp`;
  fs.writeFileSync(temporary, JSON.stringify(data, null, 1), { encoding: 'utf8', mode: 0o600 });
  fs.renameSync(temporary, filePath);
}

function taskStatusSummary(value) {
  const state = String(value || '').toLowerCase();
  const known = {
    pending: ['queued', 'Queued', 'Work is waiting to start.'],
    queued: ['queued', 'Queued', 'Work is waiting to start.'],
    running: ['in_progress', 'In progress', 'Work is underway.'],
    active: ['in_progress', 'In progress', 'Work is underway.'],
    done: ['completed', 'Completed', 'Work is marked complete.'],
    completed: ['completed', 'Completed', 'Work is marked complete.'],
    succeeded: ['completed', 'Completed', 'Work is marked complete.'],
    failed: ['blocked', 'Blocked', 'Progress needs attention.'],
    blocked: ['blocked', 'Blocked', 'Progress needs attention.'],
    'blocked-approval': ['awaiting_approval', 'Awaiting approval', 'The next step is waiting for approval.'],
    approved: ['approved', 'Approved', 'Approval was recorded.'],
    rejected: ['declined', 'Declined', 'The request was declined.'],
    expired: ['expired', 'Expired', 'The approval window has expired.'],
  };
  const [status_code, status, rationale] = known[state] ||
    ['unknown', 'Status unavailable', 'No recognized status was recorded.'];
  return { status_code, status, rationale };
}

function tasksSummary(stateDir) {
  const store = taskStore(stateDir);
  return {
    subtasks: Object.values(store.subtasks).map((item) => taskStatusSummary(item.status)),
    approvals: Object.values(store.approvals).map((item) => taskStatusSummary(item.state)),
    assignments: store.assignments.slice(-10).map(() => ({
      status_code: 'assigned', status: 'Assigned',
      rationale: 'Assignment recorded; execution status is not verified.',
    })),
    bid_notices: store.bid_notices.slice(-10).map(() => ({
      status_code: 'notice_only', status: 'Notice only',
      rationale: 'Notice only; no automatic reassignment.',
    })),
  };
}

class RelayClient {
  constructor(cfg, fetchImpl = globalThis.fetch) {
    this.base = cfg.relay_base_url.replace(/\/$/, '');
    this.token = ensureToken(cfg.state_dir);
    this.fetchImpl = fetchImpl;
    this.backoffUntil = 0;
  }

  async call(method, requestPath, body, timeoutMs = 4000, headers = {}) {
    if (Date.now() < this.backoffUntil) {
      throw new Error('Relay temporarily rate-limited; backing off');
    }
    const requestHeaders = { Authorization: `Bearer ${this.token}`, 'User-Agent': 'agent-relay/5', ...headers };
    const options = { method, headers: requestHeaders, signal: AbortSignal.timeout(timeoutMs) };
    if (body !== undefined) {
      requestHeaders['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await this.fetchImpl(`${this.base}${requestPath}`, options);
    } catch (error) {
      throw new Error(`Relay request unavailable (${error.name || 'network error'})`);
    }
    if (response.status === 304) return {};
    if (response.status === 429) {
      const retryAfter = response.headers.get('retry-after');
      let delay = retryAfter && /^\d+(?:\.\d+)?$/.test(retryAfter.trim())
        ? Number(retryAfter) * 1000
        : (retryAfter ? Date.parse(retryAfter) - Date.now() : NaN);
      if (!Number.isFinite(delay) || delay < 1000) delay = UPSTREAM_BACKOFF_MS;
      this.backoffUntil = Math.max(this.backoffUntil,
        Date.now() + Math.min(delay, 5 * 60 * 1000));
      throw new Error('Relay HTTP 429; backing off');
    }
    if (!response.ok) throw new Error(`Relay HTTP ${response.status}`);
    const text = await response.text();
    return text ? JSON.parse(text) : {};
  }

  async listEvents(since = null, limit = 50) {
    const boundedLimit = Math.max(1, Math.min(Number(limit) || 50, 50));
    const requestPath = `/relay/events?limit=${boundedLimit}${since !== null ? `&since=${since}` : ''}`;
    // Worker v5 does not promise ETag/304 or a 410 cursor-reset response.
    // Keep reads incremental and bounded without relying on either feature.
    const result = await this.call('GET', requestPath, undefined, 15000);
    return result.events || [];
  }
}

function createApp(cfg, options = {}) {
  const page = options.page || loadPage();
  const busPath = options.busPath || path.join(cfg.root, 'doing-projects', 'agent-bus', 'target', 'debug', 'bus.exe');
  const fetchImpl = options.fetchImpl || globalThis.fetch;
  const relay = options.relay || new RelayClient(cfg, fetchImpl);
  const localEvents = [];
  let eventCursor = 0;
  let eventCache = [];
  let busCursor = 0;
  let busEventCache = [];
  let busHistoryInFlight = null;
  let stateCache = null;
  let stateCacheAt = 0;
  let stateInFlight = null;
  let stateGeneration = 0;
  let identityCache = null;
  let identityCacheAt = 0;
  let identityInFlight = null;

  function invalidateStateCache() {
    stateGeneration += 1;
    stateCache = null;
    stateCacheAt = 0;
    stateInFlight = null;
  }

  async function relayTry(requestPath, timeoutMs = 4000) {
    return relay.call('GET', requestPath, undefined, timeoutMs);
  }

  async function runBus(...args) {
    if (typeof options.runBus === 'function') return options.runBus(...args);
    if (!fs.existsSync(busPath)) return null;
    try {
      const result = await execFileAsync(busPath, args, {
        cwd: cfg.root,
        encoding: 'utf8',
        timeout: 10000,
        maxBuffer: 2 * 1024 * 1024,
        windowsHide: true,
        env: { ...process.env, AGENT_ID: BUS_AGENT_ID },
      });
      return { code: 0, stdout: result.stdout || '', stderr: result.stderr || '' };
    } catch (error) {
      return { code: error.code === 'ETIMEDOUT' ? -1 : (error.code || 1),
        stdout: error.stdout || '', stderr: error.stderr || error.message || '' };
    }
  }

  async function readBusHistory(since = busCursor) {
    if (busHistoryInFlight) return busHistoryInFlight;
    busHistoryInFlight = (async () => {
      const result = await runBus('history', '--room', '#muse:verify',
        '--since', String(Math.max(0, Number(since) || 0)), '--limit', String(BUS_HISTORY_LIMIT));
      if (!result || result.code !== 0) return [...busEventCache].slice(-40);
      const parsed = parseBusHistory(result.stdout);
      const seen = new Set(busEventCache.map((message) => message.seq));
      for (const message of parsed) {
        busCursor = Math.max(busCursor, Number(message.seq) || 0);
        if (!seen.has(message.seq)) {
          busEventCache.push(unwrapUiMessage({
            seq: message.seq, author_id: message.author_id, kind: message.kind,
            conversation_id: 'general', body: message.body,
            wire_body: message.body,
          }));
          seen.add(message.seq);
        }
      }
      busEventCache = busEventCache.slice(-80);
      return [...busEventCache].slice(-40);
    })();
    try { return await busHistoryInFlight; }
    finally { busHistoryInFlight = null; }
  }

  async function busHistory() {
    return (await readBusHistory(busCursor)).map(({ wire_body, ...message }) => message);
  }

  async function busPing(text) {
    if (typeof options.busPing === 'function') return Boolean(await options.busPing(text));
    const before = busCursor;
    const sendResult = await runBus('send', '--room', '#muse:verify', '--kind', 'chat', '--text', text);
    if (!sendResult || sendResult.code !== 0) return false;
    const expectedEnvelope = UI_MESSAGE_RE.exec(String(text));
    if (!expectedEnvelope) return false;
    // A successful CLI exit is not receipt. Match a newly observed message's
    // parsed ID and complete raw envelope; recipient delivery remains unverified.
    const messages = await readBusHistory(before);
    return messages.some((message) => message.seq > before &&
      message.message_id === expectedEnvelope[1] && message.wire_body === text);
  }

  async function fetchEventsIncremental() {
    const events = await relay.listEvents(eventCursor, 50) || [];
    for (const event of events) eventCursor = Math.max(eventCursor, Number(event.seq) || 0);
    if (events.length) {
      const seen = new Set(eventCache.map((event) => event.seq));
      for (const event of events) {
        if (!seen.has(event.seq)) {
          eventCache.push(event);
          seen.add(event.seq);
        }
      }
      eventCache = eventCache.slice(-80);
    }
    return [...eventCache];
  }

  async function collectStateUncached() {
    try {
      const projectResult = await relayTry('/relay/projects');
      const projects = projectResult.projects || projectResult.data || [];
      const localMap = readConversationMap(cfg.state_dir);
      for (const project of projects) {
        project.conversations = (project.conversations || []).map((item) => {
          const conversation = typeof item === 'object' && item !== null
            ? { ...item }
            : { conversation_id: item, session_id: null, folder: null, title: item };
          const local = localMap[conversation.conversation_id] || {};
          if (!conversation.session_id) conversation.session_id = local.session_id;
          if (!conversation.folder) conversation.folder = local.folder_rel;
          if (!conversation.title || conversation.title === conversation.conversation_id) {
            conversation.title = local.title || conversation.title;
          }
          return conversation;
        });
      }
      mergeUiConversations(projects, cfg.state_dir);
      let events;
      try {
        events = await fetchEventsIncremental();
      } catch {
        events = [...eventCache];
      }
      try {
        const jobs = (await relayTry('/relay/jobs?limit=20')).jobs || [];
        for (const job of [...jobs].reverse()) {
          events.push({ author_id: job.author_id || 'muse:cloud', kind: 'message',
            conversation_id: job.conversation_id, job_id: job.job_id,
            body: `[${job.title || job.job_id}] ${job.instruction || ''}` });
          if (job.result && job.result.final_text) {
            events.push({ author_id: job.result.author_id || 'local:opencode:general',
              kind: 'message', conversation_id: job.conversation_id, job_id: job.job_id,
              body: job.result.final_text });
          }
        }
      } catch {}
      if (projects.length) {
        return { source: 'relay', projects,
          events: mergeMessageSources(events, await busHistory(), localEvents) };
      }
    } catch {}

    const localMap = readConversationMap(cfg.state_dir);
    const conversations = Object.entries(localMap).sort(([a], [b]) => a.localeCompare(b))
      .map(([conversationId, entry]) => ({ conversation_id: conversationId,
        session_id: entry.session_id, folder: entry.folder_rel || '.', title: entry.title }));
    if (cfg.current_session_id && !conversations.some((item) => item.session_id === cfg.current_session_id)) {
      conversations.unshift({ conversation_id: cfg.general_conversation_id || 'general',
        session_id: cfg.current_session_id, folder: cfg.current_folder_rel || '.',
        title: cfg.general_title || 'OpenCode general' });
    }
    conversations.push(...uiConversationStore(cfg.state_dir).filter((item) =>
      !conversations.some((existing) => existing.conversation_id === item.conversation_id)));
    return { source: 'local-fallback',
      projects: [{ project_id: 'agent-bus', title: 'agent-bus (general)', conversations }],
      events: mergeMessageSources([], await busHistory(), localEvents) };
  }

  async function collectState() {
    if (stateCache && Date.now() - stateCacheAt < STATE_CACHE_MS) return stateCache;
    if (stateInFlight) return stateInFlight;
    const generation = stateGeneration;
    const pending = (async () => {
      const state = await collectStateUncached();
      if (generation === stateGeneration) {
        stateCache = state;
        stateCacheAt = Date.now();
      }
      return state;
    })();
    stateInFlight = pending;
    try { return await pending; }
    finally { if (stateInFlight === pending) stateInFlight = null; }
  }

  async function identitiesView() {
    if (identityCache && Date.now() - identityCacheAt < STATE_CACHE_MS) return identityCache;
    if (identityInFlight) return identityInFlight;
    identityInFlight = (async () => {
      let result;
      try { result = await relayTry('/relay/identities'); } catch {}
      identityCache = result && result.identities && result.identities.length
        ? normalizeIdentities(result.identities, cfg) : normalizeIdentities([], cfg);
      identityCacheAt = Date.now();
      return identityCache;
    })();
    try { return await identityInFlight; }
    finally { identityInFlight = null; }
  }

  async function capabilityCards() {
    const folders = [...new Set(Object.values(readConversationMap(cfg.state_dir))
      .map((entry) => entry.folder_rel || '.'))].sort();
    const identities = await identitiesView();
    return identities.map((item) => ({
      agent_id: item.agent_id, display_name: item.display_name,
      harness: item.harness, device: item.device,
      capabilities: item.capabilities || [], presence: item.presence,
      last_seen: item.last_seen, trust: item.trust,
      folder_scopes: folders.length ? folders : ['.'], parent_id: item.parent_id,
    }));
  }

  async function relayEvent(kind, body, mentions = []) {
    try {
      const result = await relay.call('POST', '/relay/events', {
        project_id: 'agent-bus', kind, visibility: 'project', mentions, body,
      }, 15000);
      return { seq: result.seq, event_id: result.event_id };
    } catch (error) {
      return { error: String(error.message || error).slice(0, 200) };
    }
  }

  async function taskPost(request, pathname) {
    const author = request.author_id || 'human:manto';
    if (!ALLOWED_AUTHORS.has(author)) {
      return { status: 403, body: { ok: false, error: `channel cannot stamp author ${JSON.stringify(author)}` } };
    }
    const store = taskStore(cfg.state_dir);
    if (pathname === '/api/assign') {
      const assignee = String(request.assignee || 'local:opencode:general').slice(0, 200);
      const text = String(request.text || '').slice(0, 4000);
      if (!text.trim()) return { status: 400, body: { ok: false, error: 'empty text' } };
      const record = { kind: 'direct_assign', task: text.slice(0, 2000), assignee, author, ts: Date.now() / 1000 };
      store.assignments.push(record);
      saveTaskStore(cfg.state_dir, store);
      const event = await relayEvent('message', `[direct-assign] to=${assignee} by=${author}: ${text}`);
      return { status: 200, body: { ok: true, record, event } };
    }
    if (pathname === '/api/bid-notice') {
      const text = String(request.text || '').slice(0, 4000);
      if (!text.trim()) return { status: 400, body: { ok: false, error: 'empty text' } };
      const record = { kind: 'bid_notice', task: text.slice(0, 2000), author,
        ts: Date.now() / 1000, note: 'fallback notice only; no auto-reassign without approval' };
      store.bid_notices.push(record);
      saveTaskStore(cfg.state_dir, store);
      const event = await relayEvent('message', `[bid-notice] by=${author}: ${text} (notice only, no auto-assign)`);
      return { status: 200, body: { ok: true, record, event } };
    }
    const jobId = String(request.job_id || '');
    if (!jobId) return { status: 400, body: { ok: false, error: 'job_id required' } };
    const record = store.approvals[jobId];
    if (!record) return { status: 400, body: { ok: false, error: `"${jobId}"` } };
    if (Date.now() / 1000 > record.expires_at) {
      record.state = 'expired';
      saveTaskStore(cfg.state_dir, store);
      return { status: 400, body: { ok: false, error: `approval expired for ${jobId}` } };
    }
    record.decision = request.approve === undefined ? 'approved' : (request.approve ? 'approved' : 'rejected');
    record.state = record.decision;
    record.decided_by = author;
    record.decided_at = Date.now() / 1000;
    saveTaskStore(cfg.state_dir, store);
    const event = await relayEvent('message', `[approval] job=${jobId} ${record.decision} by=${author}`);
    return { status: 200, body: { ok: true, record, event } };
  }

  async function readBody(request) {
    const chunks = [];
    let size = 0;
    for await (const chunk of request) {
      size += chunk.length;
      if (size > 65536) throw Object.assign(new Error('request body too large'), { status: 413 });
      chunks.push(chunk);
    }
    if (!size) return {};
    try {
      return JSON.parse(Buffer.concat(chunks).toString('utf8'));
    } catch {
      throw Object.assign(new Error('bad json'), { status: 400 });
    }
  }

  function jsonResponse(response, status, object) {
    const body = Buffer.from(JSON.stringify(object));
    response.writeHead(status, {
      'Content-Type': 'application/json; charset=utf-8',
      'Content-Length': body.length,
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
      'Referrer-Policy': 'no-referrer',
    });
    response.end(body);
  }

  function rejectUntrustedHost(request, response) {
    let host;
    try {
      host = new URL(`http://${request.headers.host || ''}`).hostname.toLowerCase();
    } catch {
      jsonResponse(response, 400, { ok: false, error: 'invalid host' });
      return true;
    }
    if (!['127.0.0.1', 'localhost'].includes(host)) {
      jsonResponse(response, 403, { ok: false, error: 'loopback host required' });
      return true;
    }
    if (request.headers.origin) {
      try {
        const origin = new URL(request.headers.origin);
        if (origin.protocol !== 'http:' || !['127.0.0.1', 'localhost'].includes(origin.hostname.toLowerCase()) ||
            origin.host !== request.headers.host) {
          jsonResponse(response, 403, { ok: false, error: 'same-origin request required' });
          return true;
        }
      } catch {
        jsonResponse(response, 403, { ok: false, error: 'same-origin request required' });
        return true;
      }
    }
    return false;
  }

  function serveVendor(requestPath, response) {
    let relative;
    try {
      relative = decodeURIComponent(requestPath.slice('/vendor/'.length));
    } catch {
      jsonResponse(response, 404, { ok: false, error: 'not found' });
      return;
    }
    const segments = relative.replaceAll('\\', '/').split('/');
    if (!relative || relative.startsWith('/') || segments.includes('..')) {
      jsonResponse(response, 404, { ok: false, error: 'bad path' });
      return;
    }
    const contentTypes = { '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.woff2': 'font/woff2' };
    const ext = path.extname(relative).toLowerCase();
    if (!contentTypes[ext]) {
      jsonResponse(response, 404, { ok: false, error: 'not found' });
      return;
    }
    const base = path.resolve(__dirname, 'vendor');
    const fullPath = path.resolve(base, ...segments);
    const rel = path.relative(base, fullPath);
    if (rel.startsWith('..') || path.isAbsolute(rel)) {
      jsonResponse(response, 404, { ok: false, error: 'not found' });
      return;
    }
    let stat;
    try { stat = fs.statSync(fullPath); } catch {
      jsonResponse(response, 404, { ok: false, error: 'not found' });
      return;
    }
    if (!stat.isFile()) {
      jsonResponse(response, 404, { ok: false, error: 'not found' });
      return;
    }
    const body = fs.readFileSync(fullPath);
    response.writeHead(200, {
      'Content-Type': contentTypes[ext],
      'Content-Length': body.length,
      'Cache-Control': 'private, max-age=3600',
      'X-Content-Type-Options': 'nosniff',
      'Referrer-Policy': 'no-referrer',
    });
    response.end(body);
  }

  async function handle(request, response) {
    if (rejectUntrustedHost(request, response)) return;
    const url = new URL(request.url, 'http://127.0.0.1');
    const pathname = url.pathname;
    if (request.method === 'GET' && (pathname === '/' || pathname === '/index.html')) {
      const body = Buffer.from(page, 'utf8');
      response.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Content-Length': body.length,
        'Cache-Control': 'no-store',
        'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        'X-Content-Type-Options': 'nosniff',
        'Referrer-Policy': 'no-referrer',
      });
      response.end(body);
      return;
    }
    if (request.method === 'GET' && pathname.startsWith('/vendor/')) {
      serveVendor(pathname, response);
      return;
    }
    if (request.method === 'GET' && pathname === '/api/search') {
      const state = await collectState();
      const results = rankConversationSearch(url.searchParams.get('q'), state.projects, state.events);
      jsonResponse(response, 200, { query: String(url.searchParams.get('q') || ''), results });
      return;
    }
    if (request.method === 'GET' && pathname.startsWith('/api/state')) {
      const state = await collectState();
      jsonResponse(response, 200, { ...state, events: capEvents(state.events),
        identities: await identitiesView(), tasks: tasksSummary(cfg.state_dir) });
      return;
    }
    if (request.method === 'GET' && pathname.startsWith('/api/capabilities')) {
      jsonResponse(response, 200, { capabilities: await capabilityCards() });
      return;
    }
    if (request.method === 'GET' && pathname.startsWith('/api/tasks')) {
      jsonResponse(response, 200, tasksSummary(cfg.state_dir));
      return;
    }
    if (request.method !== 'POST' || !['/api/ping', '/api/conversations', '/api/assign', '/api/bid-notice', '/api/approve'].includes(pathname)) {
      jsonResponse(response, 404, { ok: false, error: 'not found' });
      return;
    }
    let requestBody;
    try {
      requestBody = await readBody(request);
    } catch (error) {
      jsonResponse(response, error.status || 400, { ok: false, error: error.message || 'bad json' });
      return;
    }
    if (pathname === '/api/conversations') {
      const conversation = createUiConversation(cfg.state_dir, requestBody.title);
      invalidateStateCache();
      jsonResponse(response, 201, { ok: true, conversation });
      return;
    }
    if (pathname !== '/api/ping') {
      const result = await taskPost(requestBody, pathname);
      if (result.status === 200) invalidateStateCache();
      jsonResponse(response, result.status, result.body);
      return;
    }
    const author = requestBody.author_id || 'human:manto';
    if (!ALLOWED_AUTHORS.has(author)) {
      jsonResponse(response, 403, { ok: false, error: `channel cannot stamp author ${JSON.stringify(author)}` });
      return;
    }
    const conversationId = String(requestBody.conversation_id || cfg.general_conversation_id || 'general');
    if (!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(conversationId)) {
      jsonResponse(response, 400, { ok: false, error: 'invalid conversation_id' });
      return;
    }
    const recipient = String(requestBody.to || 'muse:cloud');
    if (!ALLOWED_RECIPIENTS.has(recipient)) {
      jsonResponse(response, 400, { ok: false, error: 'unknown or unavailable recipient' });
      return;
    }
    const scope = requestBody.scope === 'broadcast' ? 'broadcast' : 'conversation';
    const text = String(requestBody.text || '').slice(0, 4000);
    if (!text.trim()) {
      jsonResponse(response, 400, { ok: false, error: 'empty text' });
      return;
    }
    const messageId = crypto.randomBytes(16).toString('hex');
    const wire = `[ui id=${messageId} scope=${scope} from=${encodeURIComponent(author)} ` +
      `to=${encodeURIComponent(recipient)} conversation=${encodeURIComponent(conversationId)}] ${text}`;
    const delivered = await busPing(wire);
    const deliveryStatus = delivered
      ? 'Local bus receipt confirmed; recipient delivery and Cue wake unverified.'
      : 'Local echo only; bus receipt, recipient delivery, and Cue wake unverified.';
    const event = { author_id: author, kind: 'message', conversation_id: conversationId,
      to: recipient, body: text, scope, message_id: messageId, delivery_status: deliveryStatus };
    if (!delivered) {
      localEvents.push(event);
      if (localEvents.length > LOCAL_EVENTS_MAX) localEvents.splice(0, localEvents.length - LOCAL_EVENTS_MAX);
    }
    invalidateStateCache();
    jsonResponse(response, 200, { ok: true, delivered_via: delivered ? 'local-bus' : 'local-echo',
      delivery_status: deliveryStatus, message_id: messageId, author_id: author, scope,
      conversation_id: conversationId, to: recipient });
  }

  function createServer() {
    return http.createServer((request, response) => {
      handle(request, response).catch((error) => {
        if (!response.headersSent) jsonResponse(response, 500, { ok: false, error: 'internal server error' });
        else response.destroy();
        // Do not log request bodies, tokens, or full error objects.
        console.error(`agent-relay UI request failed: ${error.name || 'Error'}`);
      });
    });
  }

  return { handle, createServer, busHistory, busPing, collectState, identitiesView,
    capabilityCards, tasksSummary: () => tasksSummary(cfg.state_dir), relayEvent };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.help) {
    console.log('Usage: node local/ui_server.js [--port 47121] [--config local/config.json]');
    return;
  }
  const cfg = loadConfig(args.config);
  const app = createApp(cfg);
  const server = app.createServer();
  server.on('error', (error) => {
    console.error(`agent-relay UI could not listen on 127.0.0.1:${args.port}: ${error.code || error.name}`);
    process.exitCode = 1;
  });
  server.listen(args.port, '127.0.0.1', () => {
    console.log(`agent-relay UI on http://127.0.0.1:${args.port}/ (loopback only)`);
  });
  const close = () => server.close(() => process.exit(0));
  process.once('SIGINT', close);
  process.once('SIGTERM', close);
}

if (require.main === module) {
  main().catch((error) => {
    console.error(`agent-relay UI startup failed: ${error.message}`);
    process.exitCode = 1;
  });
}

module.exports = {
  RelayClient, ALLOWED_AUTHORS, ALLOWED_RECIPIENTS, RECIPIENT_ROSTER, capEvents, colorFor, createApp, createUiConversation,
  loadConfig, loadPage, makeIdentity, mergeMessageSources, normalizeIdentities, parseArgs, rankConversationSearch, taskStatusSummary, validatedPresence,
  parseBusHistory, seedIdentities, symbolFor, taskStore, tasksSummary, unwrapUiMessage,
};
