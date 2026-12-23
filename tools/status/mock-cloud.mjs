import axios from 'axios';

// Loaded only in test subprocesses. No request reaches the network.
axios.defaults.adapter = async ({ url, data, maxRedirects }) => {
  const { origin, pathname } = new URL(url);
  if (origin !== 'https://sg.iot.mova-tech.com:13267' || maxRedirects !== 0) throw Error();
  const scenario = process.env.SCENARIO;
  const mower = { did: 'private-id', model: 'mova.mower.g2584a', bindDomain: '10000.example.invalid' };
  if (pathname.endsWith('/token')) {
    console.log('mock: login', new URLSearchParams(data).get('country'));
    if (scenario === 'reject') {
      throw new axios.AxiosError('private-error', 'ERR_BAD_REQUEST', null, null, {
        status: 401, data: { error: 'invalid_user', error_description: 'private-email' },
      });
    }
    return { data: { access_token: 'private-token', expires_in: 3600 } };
  }
  if (pathname.endsWith('/listV2')) {
    if (scenario === 'expired') {
      throw new axios.AxiosError('private-error', 'ERR_BAD_REQUEST', null, null, { status: 401 });
    }
    const records = [{ model: 'mova.vacuum.other' }, mower];
    if (scenario === 'ambiguous') records.push({ ...mower, did: 'second' });
    return { data: { data: { page: { records } } } };
  }
  if (pathname !== '/dreame-iot-com-10000/device/sendCommand') throw Error();
  const request = JSON.parse(data).data;
  console.log('mock:', request.method);
  if (request.did !== mower.did || request.method !== 'get_properties') throw Error();
  const result = [
    { siid: 3, piid: 1, did: 'other', code: 0, value: 12 },
    { siid: 3, piid: 1, did: mower.did, code: scenario === 'partial' ? -1 : 0, value: 73 },
    { siid: 2, piid: 1, did: mower.did, code: 0, value: 6 },
  ];
  if (request.params.map(p => `${p.siid}/${p.piid}`).sort().join() !== '2/1,3/1') throw Error();
  return { data: { code: 0, data: { result } } };
};
