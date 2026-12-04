import json, urllib.request, urllib.error
BASE = "https://api.derive.xyz/v3/"
def handler(event, context):
    path = event["path"].lstrip("/")
    if not (path.startswith("public/") or path.startswith("private/")) or ".." in path:
        return {"status": 400, "body": "bad path"}
    data = json.dumps(event.get("body") or {}).encode()
    headers = {"content-type": "application/json", "accept": "application/json", "user-agent": "python-requests/2.32"}
    headers.update(event.get("headers") or {})
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return {"status": r.status, "body": r.read().decode()}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "body": e.read().decode()[:4000]}
