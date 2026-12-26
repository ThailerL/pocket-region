# The emulator and the plumbing to call it. Python owns no socket under Pyodide, so the
# ASGI app is driven directly: every "request" is an in-process function call.
import asyncio
import os
import sys
import tempfile
import types
from urllib.parse import unquote

from js import Object
from pyodide.ffi import to_js

# Temp files stay in MEMFS: under Vivari, writes through a node mount are corrupt
os.makedirs("/tmp", exist_ok=True)
tempfile.tempdir = "/tmp"

# STATE_ROOT is set by createRegion before this file runs. Object bodies persist through
# a switch of their own: with only PERSIST_STATE the buckets come back empty
STATE_DIR = f"{STATE_ROOT}/state"
S3_DATA_DIR = f"{STATE_ROOT}/objects"
os.makedirs(STATE_DIR, exist_ok=True)
os.makedirs(S3_DATA_DIR, exist_ok=True)
os.environ.update(
    PERSIST_STATE="1",
    STATE_DIR=STATE_DIR,
    S3_PERSIST="1",
    S3_DATA_DIR=S3_DATA_DIR,
    GATEWAY_PORT=str(REGION_PORT),
    # Read once, as ministack.app imports
    AUTH="true" if ENFORCE_IAM else "false",
)

# hypercorn.typing imports Event from here only to annotate, and Pyodide has no _multiprocessing
_synchronize = types.ModuleType("multiprocessing.synchronize")
_synchronize.Event = type("Event", (), {})
sys.modules["multiprocessing.synchronize"] = _synchronize

from ministack.core import responses

# Trims to a botocore shape, and the tree leaves botocore out. Set before any service imports it by name
responses.to_output_shape = lambda service, shape_name, value: value

from ministack.app import app, _build_persistence_save_dict
from ministack.core.persistence import save_all

# Without botocore, which the vendored tree leaves out, MiniStack's loader answers [] where callers expect {}
if ENFORCE_IAM:
    from ministack.core import iam_actions

    _load_botocore_model = iam_actions._load_botocore_model
    iam_actions._load_botocore_model = lambda service: _load_botocore_model(service) or {}

# _build_persistence_save_dict is private to ministack, but it is the same call its own
# lifespan shutdown makes; a patch release could move it
def region_save():
    save_all(_build_persistence_save_dict())


# The app expects one long-lived lifespan call, as a real ASGI server gives it: startup is
# delivered once and it then blocks on the queue until shutdown. Answering every receive()
# with startup instead puts it in an infinite loop
_lifespan_queue = asyncio.Queue()
_lifespan_reached = {}
_lifespan_task = None


async def _lifespan_send(message):
    # "lifespan.startup.complete" -> "startup"
    _lifespan_reached.setdefault(message["type"].split(".")[1], asyncio.Event()).set()


async def lifespan(phase):
    global _lifespan_task
    if _lifespan_task is None:
        _lifespan_task = asyncio.ensure_future(
            app({"type": "lifespan", "asgi": {"version": "3.0"}}, _lifespan_queue.get, _lifespan_send)
        )
    reached = _lifespan_reached.setdefault(phase, asyncio.Event())
    await _lifespan_queue.put({"type": f"lifespan.{phase}"})
    # No timeout: under Pyodide a cancelled asyncio timer still holds Node open for its delay
    await reached.wait()


async def asgi_request(method, target, headers, body):
    path, _, query = target.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": unquote(path),
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 443),
        "scheme": "http",
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], start.get("headers", []), payload


# One data-plane request, forwarded verbatim. headers and body arrive as a JS object and
# Uint8Array; the answer goes back as a plain JS object
async def region_dispatch(method, target, headers, body):
    status, raw_headers, payload = await asgi_request(method, target, headers.to_py(), body.to_bytes())
    kept = {k.decode(): v.decode() for k, v in raw_headers if k.lower() != b"content-length"}
    return to_js({"status": status, "headers": kept, "body": payload}, dict_converter=Object.fromEntries)
