import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import test from 'node:test';

function run(scenario, expectedExit = 1) {
  const { status, stdout, stderr } = spawnSync(process.execPath,
    ['--import', './mock-cloud.mjs', 'status.mjs'], {
      cwd: new URL('.', import.meta.url), encoding: 'utf8', env: { SCENARIO: scenario },
      input: 'private-email@example.invalid\nprivate-password\n', timeout: 5000,
    });
  const output = stdout + stderr;
  assert.doesNotMatch(output, /private-/);
  assert.equal(status, expectedExit, output);
  assert.deepEqual(output.match(/mock: login .*/g), ['mock: login AU']);
  return output;
}

test('reads only the matching mower, independent of property order', () => {
  assert.match(run('ok', 0), /mock: get_properties\nState: charging \| Battery: 73%/);
});
test('does not report a failed battery reading as a real value', () => {
  assert.match(run('partial'), /State: charging \| Battery: unknown/);
});
test('reports the safe login category without echoing vendor text', () => {
  assert.match(run('reject'), /401 invalid_user/);
});
test('does not retry authentication after inventory rejection', () => {
  assert.doesNotMatch(run('expired'), /mock: get_properties/);
});
test('does not choose between two mowers', () => {
  assert.match(run('ambiguous'), /Found 2 matching records/);
});
