"""Assert which libraries the server process really loads, after real authenticated traffic.

Runs the real ASGI app (src.transports.mcp.http_server:app, what `main.py` serves) under
uvicorn in a thread of THIS process, then drives it with scripts/verify/client.py in a
SEPARATE process (the MCP client SDK imports its own auth stack; it must not pollute
this process). sys.modules of this process is printed after startup and again after the
authenticated /mcp store + retrieve.

Usage (inside the app image, same env as the app): python inproc_modules.py <admin-key> <project>
Rules: `jwt` must not be loaded. `cryptography` may be loaded only as the bare package
imported by redis.utils (redis 7 probes for it to set CRYPTOGRAPHY_AVAILABLE; it is
unused for auth) -- no cryptography submodule beyond the package itself and its
__about__ may be loaded (no hazmat, x509, fernet), and nobody but redis.utils may import it.
Exit 1 on a violation or a missing positive control.
"""

import importlib.abc
import subprocess
import sys
import threading
import time
import urllib.request

import uvicorn

FORBIDDEN = ("jwt",)
CONTROLS_STARTUP = ("uvicorn", "src.transports.mcp.http_server", "qdrant_client", "redis")
CONTROLS_TRAFFIC = CONTROLS_STARTUP + ("openai",)  # the embedder client loads lazily, on first use
CRYPTO_BARE = {"cryptography", "cryptography.__about__"}
crypto_importers: list[str] = []


class _Spy(importlib.abc.MetaPathFinder):
    """Record who first imports `cryptography` (module name of the importing frame)."""

    def find_spec(self, name, path, target=None):  # type: ignore[no-untyped-def]
        if name.split(".")[0] == "cryptography":
            f = sys._getframe(1)
            while f and f.f_globals.get("__name__", "").startswith("importlib"):
                f = f.f_back
            crypto_importers.append(f"{name} <- {f.f_globals.get('__name__') if f else '?'}")
        return None


sys.meta_path.insert(0, _Spy())
PORT = 9001

if len(sys.argv) != 3:
    sys.exit("usage: inproc_modules.py <admin-key> <project>")
KEY, PROJ = sys.argv[1:3]
CLIENT = sys.argv[0].rsplit("/", 1)[0] + "/client.py"


def loaded(prefix: str) -> list[str]:
    return sorted(m for m in sys.modules if m == prefix or m.startswith(prefix + "."))


def report(stage: str, controls: tuple[str, ...]) -> bool:
    ok = True
    crypto = loaded("cryptography")
    extra = sorted(set(crypto) - CRYPTO_BARE)
    bad_importer = [
        i
        for i in crypto_importers
        if not i.endswith("<- redis.utils") and " <- cryptography" not in i
    ]
    state = "bare package only" if crypto and not extra else (crypto or "not loaded")
    print(f"[{stage}] cryptography: {state}")
    if crypto:
        print(f"[{stage}]   imported via: {crypto_importers[:1]}")
    ok &= not extra and not bad_importer
    for name in FORBIDDEN:
        mods = loaded(name)
        print(f"[{stage}] {name}: {'LOADED ' + ', '.join(mods[:3]) if mods else 'not loaded'}")
        ok &= not mods
    missing = [c for c in controls if not loaded(c)]
    print(f"[{stage}] positive controls missing: {missing or 'none'}")
    return ok and not missing


server = uvicorn.Server(
    uvicorn.Config(
        "src.transports.mcp.http_server:app", host="127.0.0.1", port=PORT, log_level="warning"
    )
)
threading.Thread(target=server.run, daemon=True).start()
for _ in range(60):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health")
        break
    except Exception:
        time.sleep(1)
else:
    sys.exit("in-process server never answered /health")

ok = report("after startup", CONTROLS_STARTUP)
rc = subprocess.run([sys.executable, CLIENT, f"http://127.0.0.1:{PORT}/mcp", KEY, PROJ]).returncode
if rc:
    sys.exit(f"authenticated MCP store/retrieve failed (rc={rc})")
ok &= report("after authenticated /mcp store+retrieve", CONTROLS_TRAFFIC)
server.should_exit = True
sys.exit(0 if ok else 1)
