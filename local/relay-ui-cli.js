#!/usr/bin/env node
'use strict';

// Safe first CLI surface for agents: local reads/search and local-only conversation creation.
// Message sending remains in the UI/API approval path; this CLI never sends messages.
const DEFAULT_BASE = 'http://127.0.0.1:47121';

function parse(argv) {
  const args = { command: '', json: false, base: process.env.AGENT_RELAY_UI_URL || DEFAULT_BASE };
  const positional = [];
  for (let i = 0; i < argv.length; i += 1) {
    const item = argv[i];
    if (item === '--json') args.json = true;
    else if (item === '--base-url' || item === '--title' || item === '--conversation' || item === '--query') {
      if (!argv[i + 1]) throw new Error(`missing value for ${item}`);
      const key = { '--base-url': 'base', '--title': 'title', '--conversation': 'conversation', '--query': 'query' }[item];
      args[key] = argv[++i];
    } else if (item.startsWith('-')) throw new Error(`unknown option: ${item}`);
    else positional.push(item);
  }
  args.command = positional.shift() || 'help';
  if (positional.length) args.query = args.query || positional.join(' ');
  const base = new URL(args.base);
  if (base.protocol !== 'http:' || !['127.0.0.1', 'localhost', '::1'].includes(base.hostname)) {
    throw new Error('--base-url must point to a loopback HTTP address');
  }
  args.base = base.toString().replace(/\/$/, '');
  return args;
}

async function request(base, pathname, options = {}) {
  let response;
  try { response = await fetch(`${base}${pathname}`, { ...options, signal: AbortSignal.timeout(8000) }); }
  catch (error) { throw new Error(`Local Agent Relay UI is unavailable at ${base} (${error.name || 'network error'})`); }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function usage() {
  return [
    'Agent Relay local CLI (read/search plus local conversation creation)',
    '',
    '  node local/relay-ui-cli.js status [--json]',
    '  node local/relay-ui-cli.js conversations [--json]',
    '  node local/relay-ui-cli.js search <ID, title, or message words> [--json]',
    '  node local/relay-ui-cli.js show --conversation <ID> [--json]',
    '  node local/relay-ui-cli.js new [--title "Title"] [--json]',
    '',
    'Optional: --base-url http://127.0.0.1:47121 or AGENT_RELAY_UI_URL.',
    'This CLI does not send messages or perform remote actions.',
  ].join('\n');
}

async function main(argv = process.argv.slice(2)) {
  const args = parse(argv);
  if (args.command === 'help' || args.command === '--help') { console.log(usage()); return; }
  let result;
  if (args.command === 'status') {
    const state = await request(args.base, '/api/state');
    result = { source: state.source, conversations: (state.projects || []).reduce((n, p) => n + (p.conversations || []).length, 0),
      identities: state.identities || [], tasks: state.tasks || {} };
  } else if (args.command === 'conversations') {
    const state = await request(args.base, '/api/state');
    result = (state.projects || []).flatMap((project) => (project.conversations || []).map((item) =>
      typeof item === 'string' ? { conversation_id: item, title: item } : item));
  } else if (args.command === 'search') {
    const query = args.query || '';
    if (!query.trim()) throw new Error('search needs a query (ID, title, or message words)');
    result = (await request(args.base, `/api/search?q=${encodeURIComponent(query)}`)).results || [];
  } else if (args.command === 'show') {
    if (!args.conversation) throw new Error('show needs --conversation <ID>');
    const state = await request(args.base, '/api/state');
    const events = (state.events || []).filter((event) => event.conversation_id === args.conversation);
    const conversation = (state.projects || []).flatMap((project) => project.conversations || [])
      .map((item) => typeof item === 'string' ? { conversation_id: item, title: item } : item)
      .find((item) => item.conversation_id === args.conversation);
    result = { conversation: conversation || null, messages: events };
  } else if (args.command === 'new') {
    const created = await request(args.base, '/api/conversations', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title: args.title || '' }),
    });
    result = created.conversation;
  } else {
    throw new Error(`unknown command: ${args.command}\n\n${usage()}`);
  }
  if (args.json) console.log(JSON.stringify(result, null, 2));
  else if (typeof result === 'string') console.log(result);
  else console.log(JSON.stringify(result, null, 2));
}

if (require.main === module) {
  main().catch((error) => { console.error(error.message); process.exitCode = 1; });
}
module.exports = { DEFAULT_BASE, main, parse, request, usage };
