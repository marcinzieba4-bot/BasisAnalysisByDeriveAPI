"""Minimal HTTPS relay for Derive REST. Event: {"path": "public/get_time", "headers": {...}, "body": "{...}"}.
Forwards POST to https://api.lyra.finance/<path> and returns {"status", "body", "headers"}. Holds no secrets."""
import json, urllib.request, urllib.error

BASE = "https://api.derive.xyz/v3"

def lambda_handler(event, context):
    path = event.get("path", "public/get_time").lstrip("/")
    body = event.get("body", "{}")
    if isinstance(body, (dict, list)):
        body = json.dumps(body)
    headers = {"content-type": "application/json", "accept": "application/json"}
    headers.update(event.get("headers") or {})
    req = urllib.request.Request(f"{BASE}/{path}", data=body.encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return {"status": r.status, "body": r.read().decode(), "headers": dict(r.headers)}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "body": e.read().decode(errors="replace"), "headers": dict(e.headers)}
