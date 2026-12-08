"""Quick-draw status keeps task and provider timing separate."""

from pathlib import Path
import shutil
import subprocess

import pytest


def test_completed_quick_draw_displays_frozen_task_time_without_changing_provider_time():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for dashboard runtime tests")
    source = Path(__file__).resolve().parents[1] / "pages/dashboard/source/image_test.js"
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {
    textContent:'', innerHTML:'', style:{}, classList:{toggle:()=>{}},
  });
  return elements.get(id);
};
const context = vm.createContext({
  $:element, imageThumbs:()=>'', loadProtectedImages:()=>{},
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
const providerResult = Object.freeze({success:true, elapsed_seconds:34.15, used_model:'fixture/model'});
for (const [timestamps, total] of [
  [{started_ts:1000, finished_ts:1071.64}, 71.64],
  [{created_ts:1000, finished_ts:1071.64}, 71.64],
  [{started_ts:1000, finished_ts:1000}, 0],
  [{started_ts:1000}, null],
  [{started_ts:'invalid', finished_ts:1071.64}, null],
  [{started_ts:1000, finished_ts:999}, null],
]) {
  const task = Object.freeze({status:'succeeded', result:providerResult, ...timestamps});
  const result = context.testTaskResult(task);
  assert.equal(result.elapsed_seconds, 34.15);
  assert.equal(result.task_elapsed_seconds ?? null, total);
  context.renderImageTestResult(result);
  const status = element('testStatus').textContent;
  assert(status.includes('\u751f\u56fe\u8017\u65f6 34.15s'));
  if (total !== null) assert(status.includes(`\u4efb\u52a1\u8017\u65f6 ${total}s`));
  else assert(!status.includes('\u4efb\u52a1\u8017\u65f6'));
  assert(!status.includes('NaN'));
}
assert.equal(providerResult.task_elapsed_seconds, undefined);
"""
    result = subprocess.run(
        [node, "-e", script, str(source)], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
