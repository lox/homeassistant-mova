import { text } from 'node:stream/consumers';
import { MovaCloud } from 'homebridge-mova/dist/mova-cloud.js';

// The library normally retries authentication after a rejected device request.
class SingleSession extends MovaCloud {
  async login() {
    if (this.attempted) throw new Error('Session rejected');
    this.attempted = true;
    await super.login();
  }
}

const states = new Map([[1, 'mowing'], [2, 'idle'], [3, 'paused'], [4, 'error'],
  [5, 'returning'], [6, 'charging'], [13, 'charged']]);

async function main() {
  if (process.stdin.isTTY) throw new Error('Use npm start');
  const [email, password] = (await text(process.stdin)).split('\n');
  if (!email.trim() || !password) throw new Error('Missing input');
  const client = new SingleSession(email.trim(), password, { country: 'AU', region: 'sg' });
  await client.login();
  console.log('MOVAhome: signed in (AU / Singapore)');
  const devices = await client.getDevices();
  const matches = devices.filter(d => d.model === 'mova.mower.g2584a');
  if (matches.length !== 1 || !matches[0].did) {
    console.error(`Expected one LiDAX Ultra 2000 AWD. Found ${matches.length} matching records.`);
    process.exitCode = 1;
    return;
  }
  console.log('Found LiDAX Ultra 2000 AWD');
  const did = String(matches[0].did);
  // The vacuum client assumes one route. Mowers use their assigned numeric shard.
  const shard = matches[0].bindDomain?.split('.')[0];
  const endpoint = new URL(client.getCommandEndpoint());
  if (shard && /^\d+$/.test(shard)) {
    endpoint.pathname = endpoint.pathname.replace(/-\d+\//, `-${shard}/`);
  }
  // Request only the mower's state and battery, not the client's vacuum-specific fields.
  const id = Date.now() % 10000;
  const params = [{ did, siid: 2, piid: 1 }, { did, siid: 3, piid: 1 }];
  const reply = await client.postAuthenticated(endpoint.href, {
    did, id, data: { did, id, method: 'get_properties', params },
  }, false);
  if (reply?.code !== 0 || !Array.isArray(reply.data?.result)) throw new Error('No properties');
  function value(service) {
    return reply.data.result.find(r => r.siid === service && r.piid === 1 &&
      (r.did === undefined || String(r.did) === did) && (r.code === undefined || r.code === 0))?.value;
  }
  const battery = value(3);
  const state = states.get(value(2));
  const percent = Number.isInteger(battery) && battery >= 0 && battery <= 100 ? `${battery}%` : null;
  console.log(`State: ${state ?? 'unknown'} | Battery: ${percent ?? 'unknown'}`);
  if (!state || !percent) process.exitCode = 1;
}

main().catch(error => {
  // Only the client's sanitised diagnostics may leave this process.
  const { httpStatus, api, networkCode } = error.diagnostic ?? {};
  console.error('MOVA check stopped:', httpStatus ?? networkCode ?? 'no usable response',
    api?.error ?? '', api?.error_description ?? '');
  process.exitCode = 1;
});
