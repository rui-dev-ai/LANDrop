"""
LAN File Sharing - backend (Python, TCP). Front end = web/index.html (pure HTML/CSS/JS)
Run:   python web_server.py [port] [folder]
Then open  http://<this-PC-IP>:8000  on any phone/laptop on the same Wi-Fi.
"""
import json
import mimetypes
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote

from fileshare_core import get_local_ip, safe_name

VERSION = "6.8"
NODE = None    # set by landrop.py: gives the phone page access to the radar and to TCP sending
UPLOADERS = {}  # saved file name -> IP of the phone that uploaded it (so a phone does not see its own uploads as 'received')
CLIENTS = {}   # phones/browsers that recently opened the page: ip -> {name, t}


def _device_name(ua):
    m = re.search(r"Android [\d.]+; ([^;)]+)", ua)
    if m: return m.group(1).strip()[:30]
    if "iPhone" in ua: return "iPhone"
    if "iPad" in ua: return "iPad"
    if "Android" in ua: return "Android phone"
    return "Browser device"


FOLDER = os.path.abspath("shared")      # folder the phone page reads from / saves into (landrop.py changes it)
CHUNK = 64 * 1024

INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")  # HTML front end


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print(f"[{self.client_address[0]}] {fmt % args}")

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _touch(self):
        """Remember this phone (so it shows on the radar) and the name it chose."""
        given = unquote(self.headers.get("X-Device-Name", "")).strip()[:30]
        CLIENTS[self.client_address[0]] = {"name": given or _device_name(self.headers.get("User-Agent", "")), "t": time.time()}

    def _path(self):
        return os.path.join(FOLDER, safe_name(unquote(self.path.split("?")[0][len("/files/"):])))

    def do_GET(self):
        if self.path == "/":
            with open(INDEX, "rb") as fh:
                body = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/inbox":
            self._touch()
            self._json(NODE.phone_inbox(self.client_address[0]) if NODE else [])
        elif self.path.startswith("/offer/"):
            try:
                _, _, oid, idx = self.path.split("?")[0].split("/")
                o, idx = NODE.phone_offers[oid], int(idx)
                f = o["files"][idx]
                if o["ip"] != self.client_address[0] or o["status"] != "accepted":
                    raise KeyError
                size = os.path.getsize(f["path"])
            except (KeyError, ValueError, OSError, AttributeError):
                return self._json({"error": "not found"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(f["name"])[0] or "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(f["name"]))
            self.send_header("Content-Length", str(size))
            self.end_headers()
            again = bool(o["served"].get(idx))                  # a re-download must not count twice
            sent = 0
            with open(f["path"], "rb") as fh:
                while True:
                    chunk = fh.read(CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    sent += len(chunk)
                    if not again:
                        o["tr"]["done"] = min(o["tr"]["total"], o["tr"]["done"] + len(chunk))
            if sent == size and not again:
                NODE.phone_served(o, idx, 0, True)
        elif self.path == "/api/devices":
            me = self.client_address[0]
            if NODE:
                host = {"name": NODE.name, "ip": get_local_ip()}
                peers = NODE.peer_list()
                phones = [p for p in NODE.phones() if p["ip"] != me]
            else:
                host, peers, phones = {"name": "Laptop", "ip": get_local_ip()}, [], []
            self._json({"host": host, "peers": peers, "phones": phones, "version": VERSION})
        elif self.path.startswith("/api/tstatus"):
            tid = self.path.partition("id=")[2]
            tr = NODE.transfers.get(tid) if NODE else None
            self._json({k: tr[k] for k in ("status", "done", "total", "error", "peer")} if tr else {"status": "unknown"})
        elif self.path == "/api/files":
            self._touch()
            me = self.client_address[0]
            fs = [{"name": n, "size": os.path.getsize(os.path.join(FOLDER, n)), "mtime": int(os.path.getmtime(os.path.join(FOLDER, n))),
                   "mine": UPLOADERS.get(n) == me}
                  for n in sorted(os.listdir(FOLDER)) if os.path.isfile(os.path.join(FOLDER, n)) and not n.endswith(".part")]
            self._json(fs)
        elif self.path.startswith("/files/"):
            try:
                p = self._path()
                size = os.path.getsize(p)
            except (OSError, ValueError):
                return self._json({"error": "not found"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(p)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(os.path.basename(p)))
            self.end_headers()
            with open(p, "rb") as f:
                while chunk := f.read(CHUNK):
                    self.wfile.write(chunk)
        else:
            self._json({"error": "not found"}, 404)

    def _unique(self, name, folder=None):
        """Do not overwrite: photo.jpg -> photo (1).jpg"""
        folder = folder or FOLDER
        base, ext = os.path.splitext(name)
        n, cand = 1, name
        while os.path.exists(os.path.join(folder, cand)):
            cand = f"{base} ({n}){ext}"
            n += 1
        return cand

    def do_POST(self):
        if self.path == "/api/inbox/respond":
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                o = NODE.phone_respond(self.client_address[0], str(req.get("id")), bool(req.get("accept")))
                if not o:
                    return self._json({"error": "this request is no longer pending"}, 410)
                files = [{"name": f["name"], "size": f["size"], "url": f"/offer/{o['id']}/{i}"} for i, f in enumerate(o["files"])] if req.get("accept") else []
                return self._json({"ok": True, "files": files})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if self.path != "/upload":
            return self._json({"error": "not found"}, 404)
        tmp = None
        tr = None
        who = CLIENTS.get(self.client_address[0], {}).get("name", "Phone")
        try:
            size = int(self.headers["Content-Length"])
            # X-Target: "self" (save on this laptop) | "phone|ip" (shared folder) | "peer|ip|port" (forward over TCP)
            target = unquote(self.headers.get("X-Target", "self")).split("|")
            fwd = None
            if target[0] == "peer" and NODE and len(target) == 3:
                fwd = next((p for p in NODE.peer_list() if p["ip"] == target[1] and str(p["port"]) == target[2]), None)
                if not fwd:
                    raise ValueError("that device is no longer visible")
            to_phone = NODE and target[0] == "phone" and len(target) == 2
            folder = NODE.outbox if (fwd or to_phone) else FOLDER
            name = self._unique(safe_name(unquote(self.headers.get("X-Filename", "file"))), folder)
            dest = os.path.join(folder, name)
            if NODE and not fwd and target[0] == "self":
                # phone -> this laptop: show it in the LANDrop window (Accept/Decline, progress, history) like any transfer
                tr = NODE.web_receive_begin(who, name, size)
                if tr is None:
                    left = size                                  # declined: drain the body so the connection stays clean
                    while left > 0:
                        d = self.rfile.read(min(CHUNK, left))
                        if not d:
                            break
                        left -= len(d)
                    return self._json({"error": "declined on the laptop"}, 403)
            tmp = dest + ".part"
            got = 0
            with open(tmp, "wb") as f:              # stream to disk in chunks
                while got < size:
                    data = self.rfile.read(min(CHUNK, size - got))
                    if not data:
                        raise ConnectionError("upload interrupted")
                    f.write(data)
                    got += len(data)
                    if tr: tr["done"] = got
            os.replace(tmp, dest)
            if tr:
                tr["status"], tr["t1"] = "done", time.time()
                NODE._hist("receive", who, name, size, "done", dest)
            if to_phone:                              # phone -> phone: the other phone gets an Accept/Decline popup
                pn = CLIENTS.get(target[1], {}).get("name", "Phone")
                tid = NODE.offer_to_phone(target[1], pn, [dest], from_name=who)
                return self._json({"status": "OK", "name": name, "size": size, "id": tid, "to": pn})
            if fwd:                                   # the laptop now acts as the sender: OFFER -> receiver accepts -> bytes
                who = CLIENTS.get(self.client_address[0], {}).get("name", "Phone")
                tid = NODE.send(fwd["ip"], int(fwd["port"]), [dest], from_name=who)
                return self._json({"status": "OK", "name": name, "size": size, "id": tid, "to": fwd["name"]})
            UPLOADERS[name] = self.client_address[0]
            self._json({"status": "OK", "name": name, "size": size})
            print(f"[{self.client_address[0]}] saved {name} ({size} bytes)")
        except Exception as e:
            print(f"[{self.client_address[0]}] UPLOAD ERROR: {e!r}")
            if tr and tr["status"] != "done":
                tr["status"], tr["error"], tr["t1"] = "failed", str(e), time.time()
            if tmp and os.path.exists(tmp):
                try: os.remove(tmp)
                except OSError: pass
            self.close_connection = True
            try:
                self._json({"error": str(e)}, 500)
            except OSError:
                pass

    def do_DELETE(self):
        try:
            os.remove(self._path())
            self._json({"status": "OK"})
        except (OSError, ValueError):
            self._json({"error": "not found"}, 404)


def serve(port):
    """Create the HTTP server (listens on a TCP port, one thread per client)."""
    os.makedirs(FOLDER, exist_ok=True)
    return ThreadingHTTPServer(("0.0.0.0", port), Handler)


if __name__ == "__main__":
    PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    if len(sys.argv) > 2:
        FOLDER = os.path.abspath(sys.argv[2])
    srv = serve(PORT)
    ip = get_local_ip()
    print(f"\n  Open on phone (same Wi-Fi):  http://{ip}:{PORT}\n  Shared folder: {FOLDER}\n  Ctrl+C to stop\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("stopped")
