"""The interactive WebAuthn guard script, run in Node's vm against fake navigators (no browser).

Covers the three shapes a browser can present: a native CredentialsContainer, no
navigator.credentials at all on a secure page (Camoucat with WebAuthn prefs off),
and no navigator.credentials on an insecure page.
"""

import json
import shutil
import subprocess

import pytest

from shoplens_mcp.interactive import MAIN_WORLD_PREFIX, WEBAUTHN_OFF_JS

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")

HARNESS = r"""
const vm = require('vm');
const src = require('fs').readFileSync(0, 'utf8');
const METHODS = ['create', 'get', 'store', 'preventSilentAccess'];

async function run({ secure, native }) {
  class Navigator {}
  const nav = new Navigator();
  let nativeCalls = 0;
  if (native) {
    // As in browsers: a CredentialsContainer reached through a Navigator.prototype getter.
    const container = Object.fromEntries(METHODS.map((m) => [m, () => { nativeCalls++; return Promise.resolve('native'); }]));
    Object.defineProperty(Navigator.prototype, 'credentials', { get: () => container, configurable: true });
  }
  const touched = [];
  const sb = { navigator: nav, isSecureContext: secure, DOMException,
               spy: new Proxy({}, { get: (t, k) => { touched.push(String(k)); return undefined; } }) };
  sb.window = sb;
  vm.createContext(sb);
  vm.runInContext(src, sb);
  const out = { pk: vm.runInContext('typeof PublicKeyCredential', sb),
                creds: vm.runInContext('typeof navigator.credentials', sb) };
  if (out.creds === 'object') {
    for (const m of METHODS) {
      // A direct call never throws synchronously; it returns a rejected promise.
      out[m] = await vm.runInContext(`navigator.credentials.${m}(spy).then(() => 'resolved', (e) => e.name)`, sb);
    }
    out.after_overwrite = await vm.runInContext(
      "try { navigator.credentials.create = () => Promise.resolve('x'); } catch (e) {}" +
      "try { delete navigator.credentials; } catch (e) {}" +
      "navigator.credentials.create({}).then(() => 'resolved', (e) => e.name)", sb);
    out.constructible = vm.runInContext(
      "(() => { try { new navigator.credentials.create(); return true; } catch (e) { return false; } })()", sb);
  }
  out.native_calls = nativeCalls;
  out.touched = touched;
  return out;
}

(async () => {
  const res = {
    secure_missing: await run({ secure: true, native: false }),
    insecure_missing: await run({ secure: false, native: false }),
    secure_native: await run({ secure: true, native: true }),
  };
  process.stdout.write(JSON.stringify(res));
})();
"""


def run_guard(script: str) -> dict:
    proc = subprocess.run([NODE, "-e", HARNESS], input=script, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


DENIED = {m: "NotAllowedError" for m in ("create", "get", "store", "preventSilentAccess")}


@pytest.mark.parametrize("prefix", ["", MAIN_WORLD_PREFIX])
def test_direct_calls_reject_with_not_allowed_whatever_the_browser_exposes(prefix):
    res = run_guard(prefix + WEBAUTHN_OFF_JS)  # "mw:" is a valid JS label, so both forms must run
    for case in ("secure_missing", "secure_native"):
        out = res[case]
        assert out["pk"] == "undefined" and out["creds"] == "object"
        assert {m: out[m] for m in DENIED} == DENIED
        assert out["after_overwrite"] == "NotAllowedError"  # page scripts cannot swap the denial out
        assert out["constructible"] is False  # no constructor of any kind
        assert out["touched"] == []  # arguments are never read
    assert res["secure_native"]["native_calls"] == 0  # the real container is never reached
    # Insecure pages are left exactly as the browser made them.
    assert res["insecure_missing"]["creds"] == "undefined" and res["insecure_missing"]["pk"] == "undefined"
