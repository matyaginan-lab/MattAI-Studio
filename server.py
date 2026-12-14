import base64, html, json, mimetypes, os, re, sys, threading, time, uuid, urllib.error, urllib.parse, urllib.request, webbrowser
import truststore
truststore.inject_into_ssl()
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
RES = getattr(sys, "_MEIPASS", BASE)
ASSETS, REFS = os.path.join(BASE, "assets"), os.path.join(BASE, "refs")
os.makedirs(ASSETS, exist_ok=True); os.makedirs(REFS, exist_ok=True)
CFG, IDX, CACHE = os.path.join(BASE, "config.json"), os.path.join(ASSETS, "index.json"), os.path.join(BASE, "models_cache.json")
LIB = os.path.join(BASE, "library.json")
PROJ = os.path.join(BASE, "projects.json")
PIPES = os.path.join(BASE, "pipes.json")
PIPE_SESSIONS = os.path.join(BASE, "pipe_sessions.json")
LIB_TYPES = ("character", "location", "prop")
API = os.environ.get("SIRAY_API", "https://api.siray.ai")
DOCS = os.environ.get("SIRAY_DOCS", "https://docs.siray.ai")
UA = "MattAIStudio/2.0"
lock = threading.RLock()
jobs, active = {}, [0]
cancelled_runs = set()
sync_state = {"running": False, "code": "", "n": 0, "text": ""}
model_cache, llm_cache, owners_cache = [], [], {}
doc_schema_cache, spec_cache, model_price_cache = {}, {}, {}
acct = {"data": None, "t": 0, "err": None, "busy": False}


class Err(Exception):
    def __init__(self, code, text=""):
        super().__init__(text or code); self.code, self.text = code, text


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f: return json.load(f)
    except Exception: return default

def save(path, value):
    with lock:
        with open(path, "w", encoding="utf-8") as f: json.dump(value, f, ensure_ascii=False, indent=1)

def cfg_update(fn):
    with lock:
        c = load(CFG, {}); fn(c); save(CFG, c)

def api(key, method, path, body=None, timeout=120):
    headers = {"Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": UA}
    data = None
    if body is not None:
        data = json.dumps(body).encode(); headers["Content-Type"] = "application/json"
    req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response: code, raw = response.status, response.read()
    except urllib.error.HTTPError as e: code, raw = e.code, e.read()
    except Exception as e: return 0, {"message": str(e)}
    try: return code, json.loads(raw or b"{}")
    except Exception: return code, {"message": raw.decode("utf-8", "replace")[:1000]}

def http_text(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/json,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r: return r.read().decode("utf-8", "replace")

def infer_kind(mid):
    x = mid.lower()
    if any(t in x for t in ("video", "-t2v", "-i2v", "-r2v", "-v2v", "ref2v", "se2v", "seedance", "veo-", "kling-", "wan-2.", "wan-3.", "sora-")): return "video"
    if any(t in x for t in ("image", "-t2i", "-i2i", "ref2i", "flux", "ideogram", "seedream", "z-image", "banana", "midjourney", "-edit")): return "image"
    return None

def add_common_controls(props, kind, model_id=""):
    props.setdefault("aspect_ratio", {"type": "string", "default": "1:1", "enum": ["1:1", "16:9", "9:16", "4:3", "3:4"]})
    if kind == "image":
        props.setdefault("n", {"type": "integer", "default": 1, "minimum": 1, "maximum": 4})
    else:
        low = model_id.lower()
        durations = [5, 10] if "kling" in low else ([6, 10] if "hailuo" in low else ([4, 5, 8, 10, 15, 20, 25, 30] if "seedance" in low else [5, 10, 15, 30]))
        props.setdefault("duration", {"type": "integer", "default": durations[0], "enum": durations})
        props.setdefault("resolution", {"type": "string", "default": "720p", "enum": ["480p", "720p", "1080p"]})
        props.setdefault("audio" if "kling" in low else "generate_audio", {"type": "boolean", "default": True})
    return props

def model_doc_schema(model_id):
    if model_id in doc_schema_cache: return doc_schema_cache[model_id]
    result = {"properties": {}, "required": []}
    url = "https://console.siray.ai/model-detail/" + urllib.parse.quote(model_id, safe="/-._")
    try:
        request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read().decode("utf-8", "replace")
        raw = re.sub(r"(?is)</?code[^>]*>", "`", raw)
        text = html.unescape(re.sub(r"<[^>]+>", "\n", raw))
        text = re.sub(r"[ \t]+", " ", text)
        start = re.search(r"(?i)Input Schema", text)
        if start:
            remaining = text[start.end():]
            end = re.search(r"(?i)Output Schema", remaining)
            section = remaining[:end.start()] if end else remaining
            headers = list(re.finditer(r"`([a-zA-Z_][\w-]*)`\s*`((?:string|integer|number|boolean|array|object)(?:\[\])?)`", section, re.I))
            for i, head in enumerate(headers):
                name, raw_type = head.group(1), head.group(2).strip().lower()
                if name in ("model",) or not re.fullmatch(r"[a-zA-Z_][\w-]*", name): continue
                tail_end = headers[i + 1].start() if i + 1 < len(headers) else len(section)
                field_text = section[head.end():tail_end]
                if raw_type.startswith("boolean"): typ = "boolean"
                elif raw_type.startswith("integer"): typ = "integer"
                elif raw_type.startswith("number"): typ = "number"
                elif raw_type.startswith("array") or raw_type.endswith("[]"): typ = "array"
                else: typ = "string"
                prop = {"type": typ}
                enum_match = re.search(r"(?i)(?:Possible enum values|Available options|Allowed values)\s*:?\s*", field_text)
                if enum_match:
                    enum_text = field_text[enum_match.end():]
                    vals = re.findall(r"`([^`]+)`", enum_text)
                    if vals:
                        converted = []
                        for value in vals:
                            if typ == "integer" and re.fullmatch(r"-?\d+", value): converted.append(int(value))
                            elif typ == "number" and re.fullmatch(r"-?\d+(?:\.\d+)?", value): converted.append(float(value))
                            else: converted.append(value)
                        prop["enum"] = converted
                default = re.search(r"(?i)Default\s*:\s*`?([^\n`]+)", field_text)
                if default:
                    value = default.group(1).strip().split()[0]
                    if typ == "integer" and re.fullmatch(r"-?\d+", value): value = int(value)
                    elif typ == "boolean": value = value.lower() == "true"
                    prop["default"] = value
                if re.search(r"(?i)\brequired\b", field_text[:160]): result["required"].append(name)
                result["properties"][name] = prop
    except Exception:
        pass
    if not result["properties"]:
        result = {}
    doc_schema_cache[model_id] = result
    return result


def model_spec(mid):
    """Official per-model OpenAPI spec from docs.siray.ai (authoritative request schema)."""
    if mid in spec_cache: return spec_cache[mid]
    res = {}
    try:
        spec = json.loads(http_text(f"{DOCS}/api-reference/openapi-spec/{urllib.parse.quote(mid.split('/')[-1])}.json"))
        for path, ops in (spec.get("paths") or {}).items():
            post = (ops or {}).get("post")
            if not post: continue
            sch = (((post.get("requestBody") or {}).get("content") or {}).get("application/json") or {}).get("schema") or {}
            props = {k: v for k, v in (sch.get("properties") or {}).items() if k != "model" and isinstance(v, dict)}
            if props:
                res = {"properties": props, "required": [k for k in sch.get("required", []) if k != "model"], "path": path, "source": "spec"}; break
    except Exception: pass
    spec_cache[mid] = res
    return res

def best_schema(mid):
    spec = model_spec(mid) or model_doc_schema(mid)
    # The public model catalog cache predates the multi-reference ref2i schema.
    # Keep generation functional when the live OpenAPI spec is unavailable.
    if mid == "bytedance/seedream-4.5-ref2i" and not any(k == "images" and v.get("type") == "array" for k, v in (spec.get("properties") or {}).items()):
        spec = {"properties": {
            "prompt": {"type": "string"},
            "images": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10},
            "size": {"type": "string", "enum": ["1728x2304", "2048x2048", "3024x1296", "2304x1728", "2560x1440", "1440x2560", "2496x1664", "1664x2496"]}
        }, "required": ["prompt", "images", "size"], "path": spec.get("path", "/v1/images/generations/async"), "source": "spec"}
    # Seedance 2.0 Ref2V accepts multiple image/video/audio references. The public
    # model catalog cache may only contain the old scalar image_url schema, so keep
    # a conservative official-schema fallback when Siray docs are temporarily down.
    if mid == "bytedance/seedance-2.0-ref2v-spicy" and not any(k == "images" and v.get("type") == "array" for k, v in (spec.get("properties") or {}).items()):
        spec = {"properties": {
            "prompt": {"type": "string"},
            "images": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 9},
            "videos": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
            "audios": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
            "aspect_ratio": {"type": "string", "default": "9:16", "enum": ["1:1", "16:9", "9:16", "4:3", "3:4"]},
            "duration": {"type": "integer", "default": 8, "enum": [4, 5, 8, 10, 15]},
            "resolution": {"type": "string", "default": "720p", "enum": ["480p", "720p", "1080p"]},
            "generate_audio": {"type": "boolean", "default": True}
        }, "required": ["prompt"], "path": "/v1/video/generations", "source": "spec-fallback"}
    return spec

def model_pricing(mid):
    """Read Siray's public model-detail pricing and normalize common billing units."""
    cached = model_price_cache.get(mid)
    if cached and time.time() - cached.get("checked", 0) < 21600: return cached["data"]
    url = "https://console.siray.ai/model-detail/" + urllib.parse.quote(mid, safe="/-._")
    result = {"source": "siray", "url": url}
    try:
        raw = http_text(url, timeout=12)
        # Keep table cell boundaries: model pages often publish per-resolution cost tables.
        text = html.unescape(re.sub(r"(?is)<(?:br|/p|/div|/h[1-6]|/li|/tr)\b[^>]*>", "\n", raw))
        text = re.sub(r"(?is)</t[dh]\s*>", " | ", text)
        text = re.sub(r"(?is)<[^>]+>", " ", text)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n\s*", "\n", text)
        pricing_text = text
        pricing_at = re.search(r"(?i)\bpricing\b", text)
        if pricing_at: pricing_text = text[pricing_at.end():]
        # Prices are USD in the Siray model catalog.
        m = re.search(r"(?is)(?:input|prompt)(?:\s+tokens?)?.{0,100}?\$\s*([\d.]+)\s*(?:/\s*M|per\s+(?:1\s*)?million)", text)
        if m: result["input_per_million"] = float(m.group(1))
        m = re.search(r"(?is)(?:output|completion)(?:\s+tokens?)?.{0,100}?\$\s*([\d.]+)\s*(?:/\s*M|per\s+(?:1\s*)?million)", text)
        if m: result["output_per_million"] = float(m.group(1))
        m = re.search(r"(?is)\$\s*([\d.]+)\s*(?:per\s+)?(?:1\s*)?million\s+characters?", text)
        if m: result["per_million_characters"] = float(m.group(1))
        m = re.search(r"(?is)\$\s*([\d.]+)\s*(?:per\s+)?(?:1\s*)?k\s+characters?", text)
        if m: result["per_thousand_characters"] = float(m.group(1))
        m = re.search(r"(?is)generated\s+images?.{0,100}?\$\s*([\d.]+)\s*(?:each|per\s+image|/\s*image)", pricing_text)
        if not m: m = re.search(r"(?is)\$\s*([\d.]+)\s*(?:per\s+image|/\s*image)", pricing_text)
        if m: result["per_image"] = float(m.group(1))
        # Prefer explicit resolution rates from the pricing section, then generic model rate.
        for res, val in re.findall(r"(?i)(480p|540p|720p|768p|1080p|2k|4k)[^$\n]{0,140}?\$\s*([\d.]+)\s*(?:per\s+second|/\s*s(?:ec(?:ond)?)?)", pricing_text):
            result.setdefault("per_second_by_resolution", {})[res.lower()] = float(val)
        m = re.search(r"(?i)\$\s*([\d.]+)\s*(?:per\s+second|/\s*s(?:ec(?:ond)?)?)", pricing_text)
        if not m: m = re.search(r"(?i)(?:rate|billed|billing)[^$\n]{0,100}?\$\s*([\d.]+)\s*(?:per\s+second|/\s*s(?:ec(?:ond)?)?)", text)
        if m: result["per_second"] = float(m.group(1))
        # Fixed output prices, including models billed by generated clip.
        m = re.search(r"(?is)\$\s*([\d.]+)\s*(?:per\s+video|/\s*video)", pricing_text)
        if m: result["per_video"] = float(m.group(1))
        # Capture the official conversion matrix when rendered as a markdown-like table.
        matrix = {}
        for line in text.splitlines():
            if not re.search(r"\b\d+\s*(?:s|sec|seconds?)\b", line, re.I): continue
            duration = re.search(r"(\d+)\s*(?:s|sec|seconds?)\b", line, re.I)
            vals = re.findall(r"\$\s*([\d.]+)", line)
            ress = re.findall(r"480p|540p|720p|768p|1080p|2k|4k", line, re.I)
            if duration and len(vals) >= 1 and ress:
                for i, res in enumerate(ress):
                    if i < len(vals): matrix.setdefault(str(int(duration.group(1))), {})[res.lower()] = float(vals[i])
        if matrix: result["video_matrix"] = matrix
        if len(result) > 2: result["checked"] = int(time.time())
    except Exception:
        pass
    result.pop("checked", None)
    model_price_cache[mid] = {"checked": time.time(), "data": result}
    return result

def models(): return model_cache[:]

def sync_models():
    sync_state.update(running=True, code="loading", n=0, text="")
    try:
        key = load(CFG, {}).get("key", "")
        if not key: raise Err("no_key")
        if job.get("cancel_requested") or req.get("pipeline_run") in cancelled_runs: raise Err("cancelled", "Cancelled before provider submission; no generation request was sent.")
        code, result = api(key, "GET", "/v1/models")
        if code >= 300: raise Err("http", explain_error(result, code))
        found, llm, owners = [], [], {}
        for row in result.get("data", []):
            mid, types = row.get("id", ""), row.get("supported_endpoint_types") or []
            if row.get("status") == "retired": continue
            owners[row.get("owned_by") or "?"] = owners.get(row.get("owned_by") or "?", 0) + 1
            kind = "image" if "image-generation" in types else ("video" if "video-generation" in types else (infer_kind(mid) if not types else None))
            if not kind:
                if "openai" in types and "embed" not in mid.lower() and "rerank" not in mid.lower(): llm.append(mid)
                continue
            props = {"prompt": {"type": "string"}, "image" if kind == "image" else "image_url": {"type": "string"}}
            add_common_controls(props, kind, mid)
            found.append({"name": mid, "kind": kind, "endpoint": mid, "schema": {"properties": props, "required": ["prompt"]}})
        if not found and not llm: raise Err("empty")
        global model_cache, llm_cache, owners_cache
        model_cache = sorted(found, key=lambda x: (x["kind"], x["name"].lower())); llm_cache = sorted(llm); owners_cache = owners
        save(CACHE, {"time": time.time(), "models": model_cache, "llm": llm_cache, "owners": owners_cache})
        sync_state.update(code="done", n=len(found))
    except Err as e: sync_state.update(code="error", text=e.text or e.code)
    except Exception as e: sync_state.update(code="error", text=str(e))
    finally: sync_state["running"] = False

_c = load(CACHE, {})
model_cache = [m for m in _c.get("models", []) if infer_kind(m.get("endpoint", "")) == m.get("kind") or m.get("kind") in ("image", "video")]
llm_cache, owners_cache = _c.get("llm", []), _c.get("owners", {})
for _m in model_cache:
    _p = _m.setdefault("schema", {}).setdefault("properties", {})
    _p.pop("size", None); _p.setdefault("image" if _m["kind"] == "image" else "image_url", {"type": "string"})
    add_common_controls(_p, _m["kind"], _m.get("endpoint", ""))

def data_url(path):
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    with open(path, "rb") as f: return "data:" + mime + ";base64," + base64.b64encode(f.read()).decode("ascii")

def result_urls(result):
    data = result.get("data") or {}
    outputs = data.get("outputs") or result.get("outputs") or []
    if isinstance(outputs, dict): outputs = list(outputs.values())
    urls = []
    for item in outputs:
        if isinstance(item, str): urls.append(item)
        elif isinstance(item, dict):
            u = item.get("url") or item.get("content_url") or item.get("video_url")
            if u: urls.append(u)
    for item in data.get("images", []) or result.get("images", []):
        if isinstance(item, dict) and item.get("url"): urls.append(item["url"])
    for key in ("url", "video_url", "image_url"):
        u = data.get(key) or result.get(key)
        if u: urls.append(u)
    return list(dict.fromkeys(urls))

def explain_error(payload, code=None):
    value = payload
    if isinstance(payload, dict):
        for key in ("detail", "error", "fail_reason", "message"):
            if payload.get(key): value = payload[key]; break
        if isinstance(payload, dict) and payload.get("fail_code") and isinstance(value, str): value += f" [{payload['fail_code']}]"
    if isinstance(value, dict):
        message = value.get("message") or value.get("detail") or value.get("type")
        text = str(message) if message else json.dumps(value, ensure_ascii=False)
        extras = {k: v for k, v in value.items() if k not in ("message", "detail", "type") and v not in (None, "")}
        if extras: text += "\n" + json.dumps(extras, ensure_ascii=False)
    elif isinstance(value, (list, tuple)): text = json.dumps(value, ensure_ascii=False)
    else: text = str(value)
    if code: text = f"Siray HTTP {code}: {text}"
    return text[:3000]

def find_cost(value):
    if isinstance(value, dict):
        for key in ("cost", "price", "total_cost", "credit_cost"):
            if isinstance(value.get(key), (int, float)): return float(value[key])
        for child in value.values():
            found = find_cost(child)
            if found is not None: return found
    elif isinstance(value, list):
        for child in value:
            found = find_cost(child)
            if found is not None: return found
    return None

# ---------- account, balance, ledger ----------
def fetch_account(force=False):
    key = load(CFG, {}).get("key", "")
    if not key: acct.update(data=None, err=None); return None
    if not force and acct["data"] and time.time() - acct["t"] < 25: return acct["data"]
    code, r = api(key, "GET", "/v1/account/balance", timeout=20)
    d = r.get("data") if code < 300 else None
    if isinstance(d, dict): acct.update(data=d, t=time.time(), err=None)
    else: acct["err"] = explain_error(r, code)
    return acct["data"]

def funds(d):
    try: return round(float(d.get("balance", 0)) + float(d.get("coupon_balance", 0)), 4) if d else None
    except Exception: return None

def frozen(d):
    try: return float(d.get("frozen_balance", 0)) if d else None
    except Exception: return None

SIG_KEYS = ("size", "resolution", "quality", "image_size", "aspect_ratio", "duration", "n", "image_count", "candidate_count", "batch_size", "fps", "format", "output_format", "generate_audio", "audio", "audio_enable")

def add_ledger(kind, model, usd, approx, secs, sig=None):
    cfg_update(lambda c: c.setdefault("spend", []).append({"t": time.time(), "kind": kind, "model": model, "usd": usd, "approx": approx, "secs": secs, "sig": sig or {}}))

def price_log():
    """Per-model history of real costs with the parameters used: the basis for the cost estimate in node pipes."""
    out = {}
    for x in load(CFG, {}).get("spend", []):
        if x.get("usd") is None or x.get("model") is None: continue
        out.setdefault(x["model"], []).append({"usd": x["usd"], "sig": x.get("sig") or {}})
    return {k: v[-40:] for k, v in out.items()}

def stats():
    sp, now = load(CFG, {}).get("spend", []), time.time()
    tot = lambda since=0, kind=None: round(sum(x.get("usd") or 0 for x in sp if x["t"] >= since and (not kind or x["kind"] == kind)), 4)
    by = {}
    for x in sp:
        m = by.setdefault(x["model"], {"n": 0, "usd": 0.0, "priced": 0, "secs": 0.0})
        m["n"] += 1; m["secs"] += x.get("secs") or 0
        if x.get("usd") is not None: m["usd"] += x["usd"]; m["priced"] += 1
    return {"total": tot(), "day": tot(now - 86400), "week": tot(now - 7 * 86400), "month": tot(now - 30 * 86400),
            "image": tot(0, "image"), "video": tot(0, "video"), "llm": tot(0, "llm"), "audio": tot(0, "audio"), "count": len(sp),
            "models": {k: {"n": v["n"], "usd": round(v["usd"], 4), "avg": round(v["usd"] / v["priced"], 4) if v["priced"] else None,
                           "avg_secs": round(v["secs"] / v["n"], 1)} for k, v in by.items()}}

def assets(): return load(IDX, [])

# ---------- node pipes ----------
def pipes(): return load(PIPES, [])

def pipe_sessions(scope):
    scope = str(scope or "")[:180]
    items = [x for x in load(PIPE_SESSIONS, []) if x.get("scope") == scope]
    return sorted(items, key=lambda x: -x.get("updated", 0))

def pipe_session_save(body):
    scope = str(body.get("scope") or "")[:180]
    graph = body.get("graph")
    if not scope or not isinstance(graph, dict): raise Err("session_bad")
    label = re.sub(r"\s+", " ", str(body.get("label") or "Session")).strip()[:80] or "Session"
    with lock:
        items = load(PIPE_SESSIONS, [])
        sid = str(body.get("id") or "")
        item = next((x for x in items if x.get("id") == sid and x.get("scope") == scope), None) if sid else None
        if not item:
            item = {"id": uuid.uuid4().hex[:10], "scope": scope, "created": time.time()}
            items.append(item)
        item.update(label=label, graph=graph, updated=time.time())
        save(PIPE_SESSIONS, items)
    return {"id": item["id"], "scope": item["scope"], "label": item["label"], "created": item["created"], "updated": item["updated"]}

def pipe_save(body):
    name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip()[:60] or "Pipe"
    graph = body.get("graph")
    if not isinstance(graph, dict): raise Err("pipe_bad")
    with lock:
        items, pid = pipes(), body.get("id")
        item = next((x for x in items if x["id"] == pid), None) if pid else None
        if not item:
            item = {"id": uuid.uuid4().hex[:8], "created": time.time()}; items.append(item)
        item.update(name=name, graph=graph, updated=time.time())
        save(PIPES, items)
    return item

# ---------- projects: folders with their own rules ----------
def projects(): return load(PROJ, [])

def proj_ok(pid): return bool(pid) and any(x["id"] == pid for x in projects())

def proj_save(body):
    name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip()[:40]
    if not name: raise Err("proj_name")
    with lock:
        items, pid = projects(), body.get("id")
        if any(x["id"] != pid and x["name"].casefold() == name.casefold() for x in items): raise Err("proj_dup", name)
        item = next((x for x in items if x["id"] == pid), None) if pid else None
        if pid and not item: raise Err("proj_missing")
        if not item:
            item = {"id": uuid.uuid4().hex[:8], "created": time.time()}; items.append(item)
        item["name"] = name
        for k in ("style", "camera", "motion", "extra"): item[k] = str(body.get(k) or "").strip()[:2000]
        save(PROJ, items)
    return item

def proj_delete(pid):
    """Deleting a project never deletes content: its elements and assets simply become unassigned."""
    with lock:
        save(PROJ, [x for x in projects() if x["id"] != pid])
        lib = library()
        for e in lib:
            if e.get("project") == pid: e["project"] = ""
        save(LIB, lib)
        idx = assets()
        for a in idx:
            if a.get("project") == pid: a["project"] = ""
        save(IDX, idx)
        cfg_update(lambda c: c.update(active_project="") if c.get("active_project") == pid else None)

# ---------- library: characters / locations / props ----------
def library(): return load(LIB, [])

def lib_handle(v):
    """Element name as an @-handle: no leading @, no spaces (-> _), only letters/digits/_/-/. ."""
    v = re.sub(r"\s+", "_", str(v or "").strip().lstrip("@").strip())
    return re.sub(r"[^\w.-]", "", v).strip(".")[:40]

def lib_view():
    """Library for the UI; images whose files were deleted are hidden (nothing is removed from disk)."""
    out = []
    for e in library():
        imgs = [i for i in e.get("images", []) if os.path.isfile(os.path.join(ASSETS if i.get("t") == "asset" else REFS, os.path.basename(str(i.get("file", "")))))]
        out.append({**e, "name": lib_handle(e.get("name")) or e.get("name", ""), "images": imgs})
    return out

def lib_save(body):
    name = lib_handle(body.get("name"))
    typ = body.get("type")
    if not name: raise Err("lib_name")
    if typ not in LIB_TYPES: raise Err("lib_type")
    imgs = []
    for im in (body.get("images") or [])[:12]:
        kind, f = im.get("t"), os.path.basename(str(im.get("file") or ""))
        if kind in ("asset", "ref") and os.path.isfile(os.path.join(ASSETS if kind == "asset" else REFS, f)): imgs.append({"t": kind, "file": f})
    pj = body.get("project") if proj_ok(body.get("project")) else ""
    with lock:
        items, eid = library(), body.get("id")
        if any(x["id"] != eid and x["name"].casefold() == name.casefold() and (x.get("project") or "") == pj for x in items): raise Err("lib_dup", name)
        item = next((x for x in items if x["id"] == eid), None) if eid else None
        if eid and not item: raise Err("lib_missing")
        if not item:
            item = {"id": uuid.uuid4().hex[:10], "created": time.time()}; items.append(item)
        item.update(type=typ, name=name, desc=str(body.get("desc") or "").strip()[:1500], images=imgs, project=pj)
        save(LIB, items)
    return item

# ---------- generation ----------
def run(jid, req):
    job, started, kind, model = jobs[jid], time.time(), req["kind"], req["model"]
    with lock: active[0] += 1; overlap = [active[0] > 1]
    try:
        key = load(CFG, {}).get("key", "")
        if not key: raise Err("no_key")
        params = dict(req.get("params") or {}); params["model"] = model
        for name, items in (req.get("refs") or {}).items():
            refs = []
            for item in items:
                if item.get("t") == "url" and str(item.get("file") or "").startswith(("https://", "http://")):
                    refs.append(item["file"]); continue
                path = os.path.join(ASSETS if item["t"] == "asset" else REFS, os.path.basename(item["file"]))
                if not os.path.isfile(path): raise Err("ref_missing", item["file"])
                job["status"] = "prep"; refs.append(data_url(path))
            if refs: params[name] = refs if (req.get("multi") or {}).get(name) else refs[0]
        path = model_spec(model).get("path") or ("/v1/images/generations/async" if kind == "image" else "/v1/video/generations")
        a0 = fetch_account(True); before, fz0 = funds(a0), frozen(a0)
        if job.get("cancel_requested") or req.get("pipeline_run") in cancelled_runs: raise Err("cancelled", "Cancelled before provider submission; no generation request was sent.")
        job["status"] = "submit"
        code, response = api(key, "POST", path, params)
        if code >= 300 or code == 0: raise Err("http", explain_error(response, code))
        data = response.get("data") or {}
        task_id = data.get("task_id") or response.get("task_id") or response.get("id")
        if not task_id: raise Err("no_task", str(response)[:700])
        est = None
        a1 = fetch_account(True)
        if a1 and fz0 is not None and not overlap[0]:
            est = round(frozen(a1) - fz0, 4)
            if est <= 0: est = None
        job["est"] = est; job["status"] = "queued"
        poll = path + "/" + urllib.parse.quote(str(task_id), safe="")
        end = time.time() + 1800
        while time.time() < end:
            if job.get("cancel_requested") or req.get("pipeline_run") in cancelled_runs: raise Err("cancelled", "Cancelled after provider submission; provider-side charges may still apply.")
            time.sleep(2)
            if active[0] > 1: overlap[0] = True
            code, response = api(key, "GET", poll)
            if code >= 300: raise Err("http", explain_error(response, code))
            data = response.get("data") or {}
            status = (data.get("status") or response.get("status") or "").lower()
            job["status"] = {"queued": "queued", "pending": "queued", "submitted": "queued", "not_start": "queued"}.get(status, "running")
            urls = result_urls(response)
            if status in ("failed", "failure", "error", "cancelled", "canceled"): raise Err("http", explain_error(data or response))
            if status in ("completed", "succeeded", "success", "finished") or urls:
                if not urls: raise Err("nourl", str(response)[:700])
                break
        else: raise Err("timeout")
        job["status"] = "download"
        actual = None
        a2 = fetch_account(True)
        if before is not None and funds(a2) is not None and not overlap[0]:
            actual = round(before - funds(a2), 4)
            if actual <= 0: actual = None
        usd, approx = (actual, False) if actual else ((est, True) if est else (find_cost(response), True))
        job["cost"], job["cost_approx"] = usd, approx
        saved = []
        for url in urls:
            if not url.startswith(("https://", "http://")): continue
            ext = os.path.splitext(urlparse(url).path)[1] or (".mp4" if kind == "video" else ".png")
            aid, filename = uuid.uuid4().hex[:12], uuid.uuid4().hex[:12] + ext
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=300) as fr: content = fr.read()
            with open(os.path.join(ASSETS, filename), "wb") as f: f.write(content)
            saved.append({"id": aid, "kind": kind, "file": filename, "prompt": req.get("shown_prompt") or params.get("prompt", ""), "model": model,
                          "params": {k: v for k, v in params.items() if k not in ("model", "image", "image_url", "images", "end_image")},
                          "created": time.time(), "duration_seconds": round(time.time() - started, 1),
                          "cost": round(usd / len(urls), 4) if usd else None, "cost_approx": approx, "project": req.get("project") if proj_ok(req.get("project")) else ""})
        if not saved: raise Err("nourl")
        save(IDX, assets() + saved)
        job["files"] = [{"id": s["id"], "file": s["file"], "kind": s["kind"]} for s in saved]
        add_ledger(kind, model, usd, approx, round(time.time() - started, 1), {k: params[k] for k in SIG_KEYS if k in params})
        job["status"], job["done"] = "done", True
    except Err as e: job.update(status="error", error=e.text or e.code, error_code=e.code, done=True)
    except Exception as e: job.update(status="error", error=str(e), error_code="", done=True)
    finally:
        with lock: active[0] -= 1
        job["duration_seconds"] = round(time.time() - started, 1)

def llm_chat(body):
    run_id = str(body.get("pipeline_run") or "")
    if run_id and run_id in cancelled_runs: raise Err("cancelled", "Cancelled before provider submission; no LLM request was sent.")
    key = load(CFG, {}).get("key", "")
    if not key: raise Err("no_key")
    payload = {"model": body.get("model"), "messages": body.get("messages") or []}
    if body.get("temperature") is not None: payload["temperature"] = float(body["temperature"])
    attachments = body.get("attachments") or []
    if attachments and payload["messages"]:
        msg = next((m for m in reversed(payload["messages"]) if m.get("role") == "user"), None)
        if msg:
            text = msg.get("content") or ""
            parts = [{"type": "text", "text": str(text)}]
            for item in attachments[:16]:
                kind, ref_type = item.get("kind"), item.get("t")
                if kind not in ("image", "video", "audio"): continue
                port, element_tag = str(item.get("port") or ""), str(item.get("elementTag") or "").strip().lstrip("@")
                if port or element_tag:
                    label = "Attached " + kind
                    if port: label += " on input " + port
                    if element_tag: label += " with element handle @" + element_tag
                    parts.append({"type": "text", "text": "\n[" + label + "]"})
                if ref_type == "url":
                    uri = str(item.get("url") or item.get("file") or "")
                    if not uri.startswith(("https://", "http://", "data:")): continue
                else:
                    folder = ASSETS if ref_type == "asset" else REFS
                    path = os.path.join(folder, os.path.basename(str(item.get("file") or "")))
                    if not os.path.isfile(path): continue
                    uri = data_url(path)
                if kind == "image": parts.append({"type": "image_url", "image_url": {"url": uri}})
                elif kind == "video":
                    video = {"url": uri}
                    if body.get("video_fps"): video["fps"] = body["video_fps"]
                    if body.get("video_media_resolution"): video["resolution"] = body["video_media_resolution"]
                    parts.append({"type": "video_url", "video_url": video})
                elif kind == "audio": parts.append({"type": "input_audio", "input_audio": {"data": uri, "format": "mp3"}})
            msg["content"] = parts
    clean, t0 = active[0] == 0, time.time()
    before = funds(fetch_account(True)) if clean else None
    if run_id and run_id in cancelled_runs: raise Err("cancelled", "Cancelled before provider submission; no LLM request was sent.")
    with lock: active[0] += 1
    try: code, resp = api(key, "POST", "/v1/chat/completions", payload)
    finally:
        with lock: active[0] -= 1
    if code >= 300 or code == 0: raise Err("http", explain_error(resp, code))
    text = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    if isinstance(text, list): text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
    usd = None
    if before is not None and active[0] == 0:
        after = funds(fetch_account(True))
        if after is not None and before - after > 0: usd = round(before - after, 4)
    add_ledger("llm", payload["model"], usd, usd is None, round(time.time() - t0, 1))
    return {"text": text, "usage": resp.get("usage"), "cost": usd, "secs": round(time.time() - t0, 1)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def out(self, code, obj=None, raw=None, ctype="application/json"):
        body = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")
    def do_GET(self):
        p = urlparse(self.path).path
        if p == "/":
            with open(os.path.join(RES, "index.html"), "rb") as f: return self.out(200, raw=f.read(), ctype="text/html; charset=utf-8")
        if p == "/api/state":
            cfg = load(CFG, {})
            if cfg.get("key") and time.time() - acct["t"] > 30 and not acct["busy"]:
                acct["busy"] = True
                threading.Thread(target=lambda: (fetch_account(True), acct.update(busy=False)), daemon=True).start()
            return self.out(200, {"key_hint": ("…" + cfg["key"][-4:]) if cfg.get("key") else "", "account": acct["data"], "account_err": acct["err"],
                "stats": stats(), "assets": sorted(assets(), key=lambda x: -x["created"]), "library": lib_view(), "projects": projects(), "active_project": cfg.get("active_project", ""), "pipe_cur": cfg.get("pipe_cur", ""), "price_log": price_log(), "prompt_fs": cfg.get("prompt_fs", 17), "models": models(), "llm": llm_cache, "owners": owners_cache,
                "synced": bool(models()), "jobs": list(jobs.values())[-30:], "lang": cfg.get("lang"), "fx3d": cfg.get("fx3d", True), "qpref": cfg.get("qpref")})
        if p == "/api/account":
            fetch_account(True); return self.out(200, {"account": acct["data"], "err": acct["err"]})
        if p == "/api/sync-status": return self.out(200, sync_state)
        if p == "/api/pipes": return self.out(200, {"pipes": sorted(pipes(), key=lambda x: -x.get("updated", 0))})
        if p == "/api/sessions":
            scope = urllib.parse.parse_qs(urlparse(self.path).query).get("scope", [""])[0]
            return self.out(200, {"sessions": [{k: x.get(k) for k in ("id", "scope", "label", "created", "updated")} for x in pipe_sessions(scope)]})
        if p.startswith("/api/sessions/"):
            sid = p.split("/")[3]
            item = next((x for x in load(PIPE_SESSIONS, []) if x.get("id") == sid), None)
            return self.out(200 if item else 404, item or {"detail": "no session"})
        if p.startswith("/api/jobs/") and p.count("/") == 3:
            j = jobs.get(p.split("/")[3])
            return self.out(200 if j else 404, j or {"detail": "no job"})
        if p == "/api/model-options":
            mid = urllib.parse.parse_qs(urlparse(self.path).query).get("model", [""])[0]
            if not mid or len(mid) > 200: return self.out(400, {"detail": "model?"})
            return self.out(200, {"schema": best_schema(mid), "pricing": model_pricing(mid)})
        if p.startswith("/assets/") or p.startswith("/refs/"):
            path = os.path.join(ASSETS if p.startswith("/assets/") else REFS, os.path.basename(urllib.parse.unquote(p)))
            if os.path.isfile(path):
                with open(path, "rb") as f: return self.out(200, raw=f.read(), ctype=mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.out(404, {"detail": "not found"})
    def do_POST(self):
        try: self._post()
        except Err as e: self.out(400, {"detail": e.text or e.code, "code": e.code})
        except Exception as e: self.out(500, {"detail": str(e)})
    def _post(self):
        u = urlparse(self.path)
        if u.path == "/api/ref":
            q = urllib.parse.parse_qs(u.query); ext = os.path.splitext(q.get("name", [""])[0])[1].lower()[:6] or ".png"
            filename = uuid.uuid4().hex[:12] + ext; n = int(self.headers.get("Content-Length") or 0)
            with open(os.path.join(REFS, filename), "wb") as f: f.write(self.rfile.read(n))
            return self.out(200, {"file": filename, "url": "/refs/" + filename})
        body = self.body()
        if u.path == "/api/ref-json":
            raw = base64.b64decode(str(body.get("data") or "").split(",")[-1] or "")
            if not raw: raise Err("empty_file")
            ext = os.path.splitext(str(body.get("name") or ""))[1].lower()[:6]
            if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext): ext = ".png"
            filename = uuid.uuid4().hex[:12] + ext
            with open(os.path.join(REFS, filename), "wb") as f: f.write(raw)
            return self.out(200, {"file": filename, "url": "/refs/" + filename})
        if u.path == "/api/config":
            def f(c):
                if body.get("key"): c["key"] = body["key"].strip(); acct.update(data=None, t=0)
                for k in ("lang", "fx3d", "qpref", "active_project", "prompt_fs", "pipe_cur"):
                    if k in body: c[k] = body[k]
            cfg_update(f); return self.out(200, {"ok": True})
        if u.path == "/api/sync-models":
            if not sync_state["running"]: threading.Thread(target=sync_models, daemon=True).start()
            return self.out(200, sync_state)
        if u.path == "/api/llm/chat": return self.out(200, llm_chat(body))
        if u.path == "/api/library": return self.out(200, lib_save(body))
        if u.path == "/api/projects": return self.out(200, proj_save(body))
        if u.path == "/api/pipes": return self.out(200, pipe_save(body))
        if u.path == "/api/sessions": return self.out(200, pipe_session_save(body))
        if u.path == "/api/library-move":
            pj = body.get("project") if proj_ok(body.get("project")) else ""
            if not pj: raise Err("proj_missing")
            moved = skipped = 0
            with lock:
                items = library()
                names = {x["name"].casefold() for x in items if x.get("project") == pj}
                for e in items:
                    if e.get("project"): continue
                    if e["name"].casefold() in names: skipped += 1
                    else: e["project"] = pj; names.add(e["name"].casefold()); moved += 1
                save(LIB, items)
            return self.out(200, {"moved": moved, "skipped": skipped})
        if u.path == "/api/asset-project":
            pj = body.get("project") if proj_ok(body.get("project")) else ""
            with lock:
                idx = assets()
                for a in idx:
                    if a["id"] == body.get("id"): a["project"] = pj
                save(IDX, idx)
            return self.out(200, {"ok": True})
        if u.path == "/api/jobs/cancel":
            run_id = str(body.get("run_id") or "")
            if run_id:
                cancelled_runs.add(run_id)
                for job in jobs.values():
                    if not job.get("done") and job.get("pipeline_run") == run_id: job["cancel_requested"] = True
            else:
                for job in jobs.values():
                    if not job.get("done"): job["cancel_requested"] = True
            return self.out(200, {"ok": True})
        if u.path == "/api/audio":
            run_id = str(body.get("pipeline_run") or "")
            if run_id and run_id in cancelled_runs: raise Err("cancelled", "Cancelled before provider submission; no audio request was sent.")
            key = load(CFG, {}).get("key", "")
            if not key: raise Err("no_key")
            text = str(body.get("text") or "").strip()
            if not text: raise Err("prompt")
            model = str(body.get("model") or "gpt-4o-mini-tts")
            voice = str(body.get("voice") or "alloy")
            before = funds(fetch_account(True))
            if run_id and run_id in cancelled_runs: raise Err("cancelled", "Cancelled before provider submission; no audio request was sent.")
            payload_data = {"model": model, "input": text, "voice": voice, "response_format": "mp3"}
            instructions = str(body.get("instructions") or "").strip()
            if model.startswith("gpt-4o-mini-tts") and instructions:
                payload_data["instructions"] = instructions
            payload = json.dumps(payload_data).encode()
            req = urllib.request.Request(API + "/v1/audio/speech", data=payload, method="POST", headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "audio/mpeg", "User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=180) as response: audio = response.read()
            except urllib.error.HTTPError as e: raise Err("http", e.read().decode("utf-8", "replace")[:700])
            if not audio: raise Err("nourl")
            filename = uuid.uuid4().hex[:12] + ".mp3"
            with open(os.path.join(ASSETS, filename), "wb") as f: f.write(audio)
            after = funds(fetch_account(True))
            cost = round(before - after, 4) if before is not None and after is not None and before > after else None
            item = {"id": uuid.uuid4().hex[:12], "kind": "audio", "file": filename, "prompt": text, "model": model, "voice": voice, "created": time.time(), "duration_seconds": 0, "cost": cost, "cost_approx": cost is None, "project": body.get("project") if proj_ok(body.get("project")) else ""}
            save(IDX, assets() + [item])
            add_ledger("audio", model, cost, cost is None, 0, {"voice": voice})
            return self.out(200, {"file": filename, "cost": cost})
        if u.path == "/api/generate":
            if not load(CFG, {}).get("key"): raise Err("no_key")
            jid = uuid.uuid4().hex[:8]
            jobs[jid] = {"id": jid, "kind": body["kind"], "model": body["model"], "prompt": body.get("shown_prompt") or (body.get("params") or {}).get("prompt", ""), "status": "start", "done": False, "created": time.time(), "pipeline_run": str(body.get("pipeline_run") or ""), "cancel_requested": str(body.get("pipeline_run") or "") in cancelled_runs}
            threading.Thread(target=run, args=(jid, body), daemon=True).start(); return self.out(200, {"id": jid})
        if u.path.startswith("/api/jobs/") and u.path.endswith("/dismiss"):
            jobs.pop(u.path.split("/")[3], None); return self.out(200, {"ok": True})
        self.out(404, {"detail": "not found"})
    def do_DELETE(self):
        p = urlparse(self.path).path
        if p.startswith("/api/pipes/"):
            pid = p.split("/")[3]
            with lock: save(PIPES, [x for x in pipes() if x["id"] != pid])
            return self.out(200, {"ok": True})
        if p.startswith("/api/projects/"):
            proj_delete(p.split("/")[3]); return self.out(200, {"ok": True})
        if p.startswith("/api/library/"):
            eid = p.split("/")[3]
            with lock: save(LIB, [x for x in library() if x["id"] != eid])
            return self.out(200, {"ok": True})
        if p.startswith("/api/assets/"):
            aid = p.split("/")[3]; items = assets()
            for item in items:
                if item["id"] == aid:
                    try: os.remove(os.path.join(ASSETS, item["file"]))
                    except FileNotFoundError: pass
            save(IDX, [x for x in items if x["id"] != aid]); return self.out(200, {"ok": True})
        self.out(404, {"detail": "not found"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8787"))
    while True:
        try: server = ThreadingHTTPServer(("127.0.0.1", port), Handler); break
        except OSError: port += 1
    url = f"http://127.0.0.1:{port}"
    print("MattAI Studio:", url, "(close this window to stop)")
    if "--no-browser" not in sys.argv: threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    server.serve_forever()


