"""
LANDrop - peer-to-peer file sharing on a LAN (like LocalSend)
=============================================================
Run the SAME program on every computer:   py landrop.py
Each computer can both SEND and RECEIVE. Received files are saved in Downloads/LANDrop.

  UDP 5002   discovery  every node broadcasts "I am here" every 2 s and listens for others
  TCP 5001   transfer   raw TCP: OFFER -> ACCEPT/DECLINE -> (header, bytes, SHA-256) per file
  HTTP 8080  local UI   the HTML front end, reachable only from this computer
  HTTP 8000  phone page web page so phones can send/receive through a browser (web_server.py)
"""
import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

import web_server
from fileshare_core import get_local_ip, safe_name

HERE = os.path.dirname(os.path.abspath(__file__))
UI_FILE = os.path.join(HERE, "ui", "index.html")
CONFIG = os.path.join(HERE, "landrop_config.json")
APP = "LANDrop"
CHUNK = 64 * 1024
OFFER_TIMEOUT = 60          # seconds the receiver has to accept


def jline(obj):
    return (json.dumps(obj) + "\n").encode("utf-8")


def unique_path(folder, name):
    """photo.jpg -> photo (1).jpg if it already exists (never overwrite)."""
    base, ext = os.path.splitext(name)
    cand, n = name, 1
    while os.path.exists(os.path.join(folder, cand)):
        cand = f"{base} ({n}){ext}"
        n += 1
    return os.path.join(folder, cand)


class Node:
    def __init__(self, name=None, tcp_port=5001, disc_port=5002, ui_port=8080, web_port=8000,
                 save_dir=None, ask=True, use_config=True):
        cfg = {}
        if use_config:
            try:
                cfg = json.load(open(CONFIG, encoding="utf-8"))
            except (OSError, ValueError):
                cfg = {}
        self.use_config = use_config
        self.name = (name or cfg.get("name") or socket.gethostname())[:40]
        # received files always go to  Downloads/LANDrop  (a sub-folder, so the phone page never exposes other downloads)
        self.save_dir = os.path.abspath(save_dir or os.path.join(os.path.expanduser("~"), "Downloads", "LANDrop"))
        self.ask = bool(cfg.get("ask", ask))
        self.id = uuid.uuid4().hex[:8]
        self.tcp_port, self.disc_port, self.ui_port, self.web_port = tcp_port, disc_port, ui_port, web_port
        self.lock = threading.RLock()
        self.peers, self.incoming, self.transfers, self.history = {}, {}, {}, []
        self.outbox = tempfile.mkdtemp(prefix="landrop_out_")
        self.phone_offers = {}                      # offers waiting for a phone to accept
        self.running = False

    # ------------------------------------------------------------ helpers
    def log(self, *a):
        print(time.strftime("%H:%M:%S"), *a, flush=True)

    def _save_config(self):
        if not self.use_config:
            return
        try:
            json.dump({"name": self.name, "ask": self.ask},
                      open(CONFIG, "w", encoding="utf-8"))
        except OSError:
            pass

    def _hist(self, direction, peer, name, size, status, path=""):
        with self.lock:
            self.history.insert(0, {"t": time.time(), "dir": direction, "peer": peer, "name": name,
                                    "size": size, "status": status, "path": path})
            del self.history[100:]

    def _new_transfer(self, direction, peer, files, total, status):
        tid = uuid.uuid4().hex[:8]
        label = files[0]["name"] + (f" +{len(files) - 1} more" if len(files) > 1 else "")
        tr = {"id": tid, "dir": direction, "peer": peer, "label": label, "count": len(files),
              "total": total, "done": 0, "status": status, "error": "", "t0": 0, "t1": 0}
        with self.lock:
            self.transfers[tid] = tr
            for old in list(self.transfers)[:-30]:
                del self.transfers[old]
        return tr

    # ------------------------------------------------------------ lifecycle
    def start(self):
        os.makedirs(self.save_dir, exist_ok=True)
        web_server.FOLDER = self.save_dir
        web_server.NODE = self                                     # lets the phone page see devices and forward files
        self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp.bind(("0.0.0.0", self.tcp_port))
        self.tcp.listen(10)                                   # listen for senders
        self.running = True
        for fn in (self._accept_loop, self._announce_loop, self._discover_loop):
            threading.Thread(target=fn, daemon=True).start()
        if self.ui_port:
            self.ui_srv = ThreadingHTTPServer(("127.0.0.1", self.ui_port), make_ui_handler(self))
            threading.Thread(target=self.ui_srv.serve_forever, daemon=True).start()
        if self.web_port:
            try:
                self.web_srv = web_server.serve(self.web_port)
                threading.Thread(target=self.web_srv.serve_forever, daemon=True).start()
            except OSError as e:
                self.log("phone page not started:", e)
                self.web_port = 0
        self.log(f"{self.name}: TCP {self.tcp_port}, UDP {self.disc_port}, saving to {self.save_dir}")

    def stop(self):
        self.running = False
        try:
            self.tcp.close()
        except OSError:
            pass
        for srv in (getattr(self, "ui_srv", None), getattr(self, "web_srv", None)):
            if srv:
                threading.Thread(target=srv.shutdown, daemon=True).start()

    # ------------------------------------------------------------ discovery (UDP broadcast)
    def _announce_loop(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        while self.running:
            msg = json.dumps({"app": APP, "id": self.id, "name": self.name, "port": self.tcp_port}).encode()
            ip = get_local_ip()
            targets = {"255.255.255.255", "127.0.0.1"}
            if not ip.startswith("127."):
                targets.add(ip.rsplit(".", 1)[0] + ".255")
            for t in targets:
                try:
                    s.sendto(msg, (t, self.disc_port))
                except OSError:
                    pass
            time.sleep(2)

    def _discover_loop(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        try:
            s.bind(("", self.disc_port))
        except OSError as e:
            self.log("discovery off (UDP port busy):", e)
            return
        s.settimeout(1)
        while self.running:
            try:
                data, addr = s.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                d = json.loads(data.decode("utf-8"))
                if d.get("app") != APP or d["id"] == self.id:
                    continue
                with self.lock:
                    old = self.peers.get(d["id"], {})
                    self.peers[d["id"]] = {"id": d["id"], "name": str(d["name"])[:40], "ip": addr[0],
                                           "port": int(d["port"]), "last": time.time(),
                                           "manual": old.get("manual", False)}
            except (ValueError, KeyError, TypeError):
                continue

    def add_peer(self, ip, port=None):
        """Fallback when broadcast is blocked: ask a known IP who it is (HELLO)."""
        port = int(port or self.tcp_port)
        with socket.create_connection((ip, port), timeout=4) as s:
            s.settimeout(4)
            s.sendall(jline({"cmd": "HELLO"}))
            r = json.loads(s.makefile("rb").readline(65536))
        if r.get("app") != APP:
            raise ValueError("that device is not running LANDrop")
        with self.lock:
            self.peers[r["id"]] = {"id": r["id"], "name": str(r["name"])[:40], "ip": ip, "port": port,
                                   "last": time.time(), "manual": True}
        return r

    def peer_list(self):
        now = time.time()
        with self.lock:
            for k in [k for k, p in self.peers.items() if not p["manual"] and now - p["last"] > 8]:
                del self.peers[k]
            return [{k: p[k] for k in ("id", "name", "ip", "port", "manual")} for p in self.peers.values()]

    # ------------------------------------------------------------ receiving (TCP)
    def _accept_loop(self):
        while self.running:
            try:
                conn, addr = self.tcp.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn, addr), daemon=True).start()   # one thread per sender

    def _handle(self, conn, addr):
        try:
            conn.settimeout(30)
            rf = conn.makefile("rb")
            line = rf.readline(65536)
            if not line:
                return
            req = json.loads(line)
            if req.get("cmd") == "HELLO":
                conn.sendall(jline({"status": "OK", "app": APP, "id": self.id, "name": self.name, "port": self.tcp_port}))
            elif req.get("cmd") == "OFFER":
                self._receive(conn, rf, addr[0], req)
            else:
                conn.sendall(jline({"status": "ERROR", "message": "unknown command"}))
        except Exception as e:
            self.log(f"[{addr[0]}] error: {e!r}")
        finally:
            conn.close()

    def _receive(self, conn, rf, ip, req):
        files = [{"name": safe_name(f["name"]), "size": int(f["size"])} for f in req["files"]][:500]
        if not files or any(f["size"] < 0 for f in files):
            raise ValueError("bad offer")
        sender = str(req.get("from", ip))[:40]
        total = sum(f["size"] for f in files)
        offer = {"id": uuid.uuid4().hex[:8], "from": sender, "ip": ip, "files": files, "total": total,
                 "t": time.time(), "event": threading.Event(), "accepted": None, "save_dir": self.save_dir}
        if self.ask:
            with self.lock:
                self.incoming[offer["id"]] = offer
            offer["event"].wait(OFFER_TIMEOUT)          # the user decides in the UI
            with self.lock:
                self.incoming.pop(offer["id"], None)
        else:
            offer["accepted"] = True
        if not offer["accepted"]:
            conn.sendall(jline({"status": "DECLINE"}))
            self._hist("receive", sender, files[0]["name"] + (f" +{len(files) - 1} more" if len(files) > 1 else ""),
                       total, "declined")
            return
        save = offer["save_dir"]
        os.makedirs(save, exist_ok=True)
        conn.sendall(jline({"status": "ACCEPT"}))
        tr = self._new_transfer("receive", sender, files, total, "transferring")
        tr["t0"] = time.time()
        conn.settimeout(60)
        tmp = ""
        try:
            for f in files:
                head = json.loads(rf.readline(65536))
                size = int(head["size"])
                if size != f["size"]:
                    raise ValueError("size mismatch")
                dest = unique_path(save, f["name"])
                tmp = dest + ".part"
                h, got = hashlib.sha256(), 0
                with open(tmp, "wb") as out:
                    while got < size:
                        data = rf.read(min(CHUNK, size - got))
                        if not data:
                            raise ConnectionError("sender disconnected")
                        out.write(data)
                        h.update(data)
                        got += len(data)
                        tr["done"] += len(data)
                if json.loads(rf.readline(65536)).get("sha256") != h.hexdigest():
                    raise ValueError(f"checksum mismatch for {f['name']}")
                os.replace(tmp, dest)
                tmp = ""
                self._hist("receive", sender, os.path.basename(dest), size, "done", dest)
            tr["status"] = "done"
            conn.sendall(jline({"status": "DONE", "count": len(files)}))
            self.log(f"received {len(files)} file(s) from {sender} -> {save}")
        except Exception as e:
            tr["status"], tr["error"] = "failed", str(e)
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
            try:
                conn.sendall(jline({"status": "ERROR", "message": str(e)}))
            except OSError:
                pass
            self.log("receive failed:", e)
        finally:
            tr["t1"] = time.time()

    # ------------------------------------------------------------ offers to phones (phone page asks Accept/Decline)
    def offer_to_phone(self, ip, phone_name, paths, from_name=None):
        files = [{"path": p, "name": safe_name(os.path.basename(p)), "size": os.path.getsize(p)} for p in paths if os.path.isfile(p)]
        if not files:
            raise ValueError("no files to send")
        tr = self._new_transfer("send", phone_name, files, sum(f["size"] for f in files), "waiting")
        oid = uuid.uuid4().hex[:8]
        with self.lock:
            self.phone_offers[oid] = {"id": oid, "ip": ip, "from": from_name or self.name, "files": files, "t": time.time(),
                                      "status": "pending", "tr": tr, "served": {}, "phone": phone_name}
            for old in list(self.phone_offers)[:-30]:
                del self.phone_offers[old]
        return tr["id"]

    def phone_inbox(self, ip):
        """Pending offers for the phone at this IP (the phone page polls this)."""
        now, out = time.time(), []
        with self.lock:
            offers = list(self.phone_offers.values())
        for o in offers:
            if o["status"] == "pending" and now - o["t"] > OFFER_TIMEOUT:
                o["status"], o["tr"]["status"], o["tr"]["error"], o["tr"]["t1"] = "expired", "failed", "phone did not answer", now
            if o["ip"] == ip and o["status"] == "pending":
                out.append({"id": o["id"], "from": o["from"], "total": sum(f["size"] for f in o["files"]),
                            "files": [{"name": f["name"], "size": f["size"]} for f in o["files"]],
                            "left": max(0, int(OFFER_TIMEOUT - (now - o["t"])))})
        return out

    def phone_respond(self, ip, oid, accept):
        o = self.phone_offers.get(oid)
        if not o or o["ip"] != ip or o["status"] != "pending":
            return None
        tr = o["tr"]
        if accept:
            o["status"], tr["status"], tr["t0"] = "accepted", "transferring", time.time()
        else:
            o["status"], tr["status"], tr["t1"] = "declined", "declined", time.time()
        return o

    def phone_served(self, o, idx, nbytes, finished):
        """The phone is downloading file idx of an accepted offer."""
        tr = o["tr"]
        tr["done"] += nbytes
        if finished:
            o["served"][idx] = True
            f = o["files"][idx]
            self._hist("send", o["phone"], f["name"], f["size"], "done", f["path"])
            if len(o["served"]) == len(o["files"]):
                tr["status"], tr["t1"] = "done", time.time()

    def web_receive_begin(self, sender, name, size):
        """A phone uploads straight to this laptop through the phone page. Ask the user (if 'ask' is on) exactly like a
        TCP offer, then return a transfer record to update, or None if declined."""
        files = [{"name": name, "size": size}]
        offer = {"id": uuid.uuid4().hex[:8], "from": sender, "ip": "phone page", "files": files, "total": size,
                 "t": time.time(), "event": threading.Event(), "accepted": None, "save_dir": self.save_dir}
        if self.ask:
            with self.lock:
                self.incoming[offer["id"]] = offer
            offer["event"].wait(OFFER_TIMEOUT)
            with self.lock:
                self.incoming.pop(offer["id"], None)
        else:
            offer["accepted"] = True
        if not offer["accepted"]:
            self._hist("receive", sender, name, size, "declined")
            return None
        tr = self._new_transfer("receive", sender, files, size, "transferring")
        tr["t0"] = time.time()
        return tr

    def respond(self, offer_id, accept, save_dir=None):
        with self.lock:
            offer = self.incoming.pop(offer_id, None)       # answered: remove at once so the dialog cannot reappear
        if not offer:
            return False
        if accept and save_dir:
            path = os.path.abspath(os.path.expanduser(save_dir))
            os.makedirs(path, exist_ok=True)
            offer["save_dir"] = path
        offer["accepted"] = bool(accept)
        offer["event"].set()
        return True

    # ------------------------------------------------------------ sending (TCP)
    def send(self, ip, port, paths, from_name=None):
        files = []
        for p in paths:
            if os.path.isfile(p):
                files.append({"path": p, "name": safe_name(os.path.basename(p)), "size": os.path.getsize(p)})
        if not files:
            raise ValueError("no files to send")
        with self.lock:
            label = next((p["name"] for p in self.peers.values() if p["ip"] == ip and p["port"] == int(port)), ip)
        tr = self._new_transfer("send", label, files, sum(f["size"] for f in files), "waiting")
        tr["from"] = from_name or self.name                       # shown to the receiver (e.g. the phone's name)
        threading.Thread(target=self._send_worker, args=(ip, int(port), files, tr), daemon=True).start()
        return tr["id"]

    def _send_worker(self, ip, port, files, tr):
        try:
            with socket.create_connection((ip, port), timeout=8) as s:
                s.settimeout(OFFER_TIMEOUT + 15)
                rf = s.makefile("rb")
                s.sendall(jline({"cmd": "OFFER", "from": tr.get("from") or self.name,
                                 "files": [{"name": f["name"], "size": f["size"]} for f in files]}))
                resp = json.loads(rf.readline(65536))              # waits while the receiver decides
                if resp.get("status") != "ACCEPT":
                    tr["status"] = "declined"
                    return
                tr["status"], tr["t0"] = "transferring", time.time()
                s.settimeout(60)
                for f in files:
                    s.sendall(jline({"name": f["name"], "size": f["size"]}))
                    h, sent = hashlib.sha256(), 0
                    with open(f["path"], "rb") as fh:
                        while True:
                            chunk = fh.read(CHUNK)
                            if not chunk:
                                break
                            s.sendall(chunk)
                            h.update(chunk)
                            sent += len(chunk)
                            tr["done"] += len(chunk)
                    if sent != f["size"]:
                        raise RuntimeError(f"{f['name']} changed while sending")
                    s.sendall(jline({"sha256": h.hexdigest()}))
                fin = json.loads(rf.readline(65536))
                if fin.get("status") != "DONE":
                    raise RuntimeError(fin.get("message", "receiver reported an error"))
                tr["status"] = "done"
                for f in files:
                    self._hist("send", tr["peer"], f["name"], f["size"], "done", f["path"])
        except Exception as e:
            tr["status"], tr["error"] = "failed", str(e)
            self.log("send failed:", e)
        finally:
            tr["t1"] = time.time()
            if tr["status"] == "declined":
                self._hist("send", tr["peer"], tr["label"], tr["total"], "declined")

    # ------------------------------------------------------------ state for the UI
    def phones(self):
        """Phones/browsers that have the phone page open right now (it polls every 3 s)."""
        now = time.time()
        return [{"ip": ip, "name": c["name"]} for ip, c in list(web_server.CLIENTS.items())
                if now - c["t"] < 8 and ip not in ("127.0.0.1", get_local_ip())]

    def state(self):
        now = time.time()
        with self.lock:
            trs = []
            for t in self.transfers.values():
                t = dict(t)
                end = t["t1"] or now
                t["speed"] = int(t["done"] / (end - t["t0"])) if t["t0"] and end > t["t0"] else 0
                trs.append(t)
            inc = [{"id": o["id"], "from": o["from"], "ip": o["ip"], "files": o["files"], "total": o["total"],
                    "left": max(0, int(OFFER_TIMEOUT - (now - o["t"]))), "save_dir": o["save_dir"]}
                   for o in self.incoming.values()]
            hist = list(self.history)
        return {"device": {"name": self.name, "ip": get_local_ip(), "tcp": self.tcp_port, "udp": self.disc_port,
                           "web": self.web_port, "ui": self.ui_port},
                "save_dir": self.save_dir, "ask": self.ask, "peers": self.peer_list(), "phones": self.phones(),
                "incoming": inc, "transfers": trs[::-1], "history": hist}


# ================================================================ local UI server (HTML front end)
PICK_FILES = ("import tkinter as tk, json; from tkinter import filedialog as f; r=tk.Tk(); r.withdraw(); "
              "r.attributes('-topmost',True); print(json.dumps(list(f.askopenfilenames(title='Choose files to send'))))")


def run_picker(code, *args):
    flags = 0x08000000 if sys.platform == "win32" else 0       # no console flash on Windows
    r = subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True,
                       timeout=600, creationflags=flags)
    if r.returncode != 0:
        raise RuntimeError("file dialog is not available on this computer")
    return r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""


def open_folder(path):
    if sys.platform == "win32":
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def make_ui_handler(node):
    class UI(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _local_ok(self):
            # block DNS-rebinding: only accept requests addressed to localhost
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            return host in ("127.0.0.1", "localhost")

        def do_GET(self):
            if not self._local_ok():
                return self._send(403, {"error": "forbidden"})
            path = urlparse(self.path).path
            if path == "/":
                with open(UI_FILE, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/state":
                return self._send(200, node.state())
            self._send(404, {"error": "not found"})

        def do_POST(self):
            # a web page on another site cannot add this header without our permission -> blocks CSRF
            if not self._local_ok() or self.headers.get("X-LANDrop") != "1":
                return self._send(403, {"error": "forbidden"})
            path = urlparse(self.path).path
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if path == "/api/stage":                          # file dropped in the page: save it to the outbox
                    name = safe_name(unquote(self.headers.get("X-Filename", "file")))
                    dest = unique_path(node.outbox, name)
                    got = 0
                    with open(dest, "wb") as out:
                        while got < n:
                            d = self.rfile.read(min(CHUNK, n - got))
                            if not d:
                                raise ConnectionError("upload interrupted")
                            out.write(d)
                            got += len(d)
                    return self._send(200, {"path": dest, "name": os.path.basename(dest), "size": got})
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                self._send(200, self._api(path, body))
            except Exception as e:
                self._send(400, {"error": str(e) or e.__class__.__name__})

        def _api(self, path, b):
            if path == "/api/pick-files":
                out = json.loads(run_picker(PICK_FILES) or "[]")
                return {"files": [{"path": p, "name": os.path.basename(p), "size": os.path.getsize(p)}
                                  for p in out if os.path.isfile(p)]}
            if path == "/api/settings":
                if "name" in b:
                    node.name = (str(b["name"]).strip() or node.name)[:40]
                if "ask" in b:
                    node.ask = bool(b["ask"])
                node._save_config()
                return {"ok": True}
            if path == "/api/add-peer":
                r = node.add_peer(str(b["ip"]).strip(), b.get("port"))
                return {"ok": True, "name": r["name"]}
            if path == "/api/send":
                paths = [str(p) for p in b["paths"]]
                return {"id": node.send(str(b["ip"]), int(b["port"]), paths)}
            if path == "/api/respond":
                return {"ok": node.respond(b["id"], bool(b["accept"]), b.get("save_dir"))}
            if path == "/api/open-folder":
                os.makedirs(node.save_dir, exist_ok=True)
                open_folder(node.save_dir)
                return {"ok": True}
            if path == "/api/share-phone":          # send to a phone: it gets an Accept/Decline popup on its page
                ip = str(b["ip"])
                nm = web_server.CLIENTS.get(ip, {}).get("name", "Phone")
                return {"id": node.offer_to_phone(ip, nm, [str(p) for p in b["paths"]])}
            if path == "/api/clear-history":
                with node.lock:
                    node.history.clear()
                return {"ok": True}
            raise ValueError("unknown endpoint")

    return UI


# ================================================================ main
def main():
    ap = argparse.ArgumentParser(description="LANDrop - LAN file sharing")
    ap.add_argument("--name", help="device name shown to others")
    ap.add_argument("--port", type=int, default=5001, help="TCP transfer port")
    ap.add_argument("--ui-port", type=int, default=8080)
    ap.add_argument("--web-port", type=int, default=8000, help="phone page port (0 = off)")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    node = Node(name=a.name, tcp_port=a.port, ui_port=a.ui_port, web_port=a.web_port)
    try:
        node.start()
    except OSError as e:
        sys.exit(f"Cannot start (is LANDrop already running?): {e}")
    ip = get_local_ip()
    print(f"\n  LANDrop v{web_server.VERSION} is running as '{node.name}'\n"
          f"  App (open on this computer):  http://localhost:{a.ui_port}\n"
          + (f"  Phone page (same Wi-Fi):      http://{ip}:{node.web_port}\n" if node.web_port else "")
          + "  Press Ctrl+C to stop\n", flush=True)
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(f"http://localhost:{a.ui_port}")).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    main()
