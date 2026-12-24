import { writeFile } from 'node:fs/promises';
import { MovaCloud } from 'homebridge-mova/dist/mova-cloud.js';

// Only the static AU client headers. No account, session or network request.
const client = new MovaCloud('', '', { country: 'AU', region: 'sg' });
const headers = client.getHeaders();
const keys = ['user-agent', 'dreame-meta', 'dreame-rlc', 'tenant-id', 'authorization'];
const selected = {};
for (const key of keys) {
  if (!headers[key]) throw new Error(`Missing MOVA client header: ${key}`);
  selected[key] = headers[key];
}
await writeFile(new URL('../../custom_components/mova/client_headers.json', import.meta.url),
  JSON.stringify(selected), { mode: 0o600 });
