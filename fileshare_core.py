"""
Network File Sharing System - core (protocol + server + client logic)

Transport : TCP (SOCK_STREAM), one connection per request
Protocol  : 1 header line of JSON ending in '\n', followed by raw file bytes (if any)

  Client -> Server                           Server -> Client
  ----------------------------------------   --------------------------------------
  {"cmd":"LIST"}                             {"status":"OK","files":[{name,size},..]}
  {"cmd":"UPLOAD","name":..,"size":..,       {"status":"OK"}   (then client sends bytes)
   "sha256":..}                              {"status":"OK","message":"stored"} (final)
  {"cmd":"DOWNLOAD","name":..}               {"status":"OK","size":..,"sha256":..} + bytes
  {"cmd":"DELETE","name":..}                 {"status":"OK"}
Errors: {"status":"ERROR","message":"..."}
"""
import hashlib
import json
import os
import re
import socket
import threading

DEFAULT_PORT = 5001
CHUNK = 64 * 1024
MAX_HEADER = 8192


# ---------------------------------------------------------------- helpers
def get_local_ip():
    """Best-effort LAN IP of this machine (no packet is actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def send_json(sock, obj):
    sock.sendall((json.dumps(obj) + "\n").encode("utf-8"))


def recv_json(sock):
    """Read bytes until newline; return (dict, leftover_bytes)."""
    buf = b""
    while b"\n" not in buf:
        part = sock.recv(1024)
        if not part:
            raise ConnectionError("connection closed while reading header")
        buf += part
        if len(buf) > MAX_HEADER:
            raise ValueError("header too large")
    line, rest = buf.split(b"\n", 1)
    return json.loads(line.decode("utf-8")), rest


def safe_name(name):
    """Strip any path parts so clients cannot escape the shared folder."""
    name = os.path.basename(str(name).replace("\\", "/"))
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(" .")   # characters Windows forbids
    if name in ("", ".", ".."):
        raise ValueError("invalid file name")
    return name


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- server
class FileServer:
    def __init__(self, folder, port=DEFAULT_PORT, host="0.0.0.0", log=print):
        self.folder, self.port, self.host, self.log = folder, port, host, log
        self.sock = None
        self.running = False
        os.makedirs(folder, exist_ok=True)

    def start(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.host, self.port))
        self.sock.listen(10)                      # listen on the port
        self.running = True
        threading.Thread(target=self._accept_loop, daemon=True).start()
        self.log(f"Listening on {get_local_ip()}:{self.port}  (folder: {self.folder})")

    def stop(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.log("Server stopped")

    def _accept_loop(self):
        while self.running:
            try:
                conn, addr = self.sock.accept()
            except OSError:
                break
            # one thread per client -> several computers can connect at once
            threading.Thread(target=self._handle, args=(conn, addr), daemon=True).start()

    def _handle(self, conn, addr):
        ip = addr[0]
        try:
            conn.settimeout(30)
            req, rest = recv_json(conn)
            cmd = req.get("cmd")
            if cmd == "LIST":
                self._list(conn, ip)
            elif cmd == "UPLOAD":
                self._upload(conn, ip, req, rest)
            elif cmd == "DOWNLOAD":
                self._download(conn, ip, req)
            elif cmd == "DELETE":
                self._delete(conn, ip, req)
            else:
                send_json(conn, {"status": "ERROR", "message": "unknown command"})
        except Exception as e:
            self.log(f"[{ip}] error: {e}")
            try:
                send_json(conn, {"status": "ERROR", "message": str(e)})
            except OSError:
                pass
        finally:
            conn.close()

    def _list(self, conn, ip):
        files = []
        for n in sorted(os.listdir(self.folder)):
            p = os.path.join(self.folder, n)
            if os.path.isfile(p):
                files.append({"name": n, "size": os.path.getsize(p)})
        send_json(conn, {"status": "OK", "files": files})
        self.log(f"[{ip}] LIST ({len(files)} files)")

    def _upload(self, conn, ip, req, rest):
        name, size, digest = safe_name(req["name"]), int(req["size"]), req.get("sha256")
        dest = os.path.join(self.folder, name)
        tmp = dest + ".part"
        send_json(conn, {"status": "OK"})         # ready, send the bytes
        got = 0
        h = hashlib.sha256()
        with open(tmp, "wb") as f:
            if rest:
                f.write(rest[: size]); h.update(rest[: size]); got += len(rest[: size])
            while got < size:
                data = conn.recv(min(CHUNK, size - got))
                if not data:
                    raise ConnectionError("client disconnected mid-upload")
                f.write(data); h.update(data); got += len(data)
        if digest and h.hexdigest() != digest:
            os.remove(tmp)
            raise ValueError("checksum mismatch, upload rejected")
        os.replace(tmp, dest)
        send_json(conn, {"status": "OK", "message": "stored"})
        self.log(f"[{ip}] UPLOAD {name} ({size} bytes) verified")

    def _download(self, conn, ip, req):
        name = safe_name(req["name"])
        path = os.path.join(self.folder, name)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"{name} not found")
        size = os.path.getsize(path)
        send_json(conn, {"status": "OK", "size": size, "sha256": sha256_of(path)})
        with open(path, "rb") as f:
            while True:
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                conn.sendall(chunk)
        self.log(f"[{ip}] DOWNLOAD {name} ({size} bytes)")

    def _delete(self, conn, ip, req):
        name = safe_name(req["name"])
        path = os.path.join(self.folder, name)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"{name} not found")
        os.remove(path)
        send_json(conn, {"status": "OK"})
        self.log(f"[{ip}] DELETE {name}")


# ---------------------------------------------------------------- client
class FileClient:
    def __init__(self, host, port=DEFAULT_PORT):
        self.host, self.port = host, int(port)

    def _connect(self):
        s = socket.create_connection((self.host, self.port), timeout=10)
        s.settimeout(30)
        return s

    @staticmethod
    def _check(resp):
        if resp.get("status") != "OK":
            raise RuntimeError(resp.get("message", "server error"))
        return resp

    def list_files(self):
        with self._connect() as s:
            send_json(s, {"cmd": "LIST"})
            resp, _ = recv_json(s)
            return self._check(resp)["files"]

    def upload(self, path, progress=None):
        name, size = os.path.basename(path), os.path.getsize(path)
        with self._connect() as s:
            send_json(s, {"cmd": "UPLOAD", "name": name, "size": size, "sha256": sha256_of(path)})
            self._check(recv_json(s)[0])
            sent = 0
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    s.sendall(chunk)
                    sent += len(chunk)
                    if progress:
                        progress(sent, size)
            self._check(recv_json(s)[0])

    def download(self, name, dest_folder, progress=None):
        with self._connect() as s:
            send_json(s, {"cmd": "DOWNLOAD", "name": name})
            resp, rest = recv_json(s)
            self._check(resp)
            size, digest = resp["size"], resp["sha256"]
            dest = os.path.join(dest_folder, safe_name(name))
            h, got = hashlib.sha256(), 0
            with open(dest, "wb") as f:
                if rest:
                    f.write(rest); h.update(rest); got += len(rest)
                while got < size:
                    data = s.recv(min(CHUNK, size - got))
                    if not data:
                        raise ConnectionError("server disconnected mid-download")
                    f.write(data); h.update(data); got += len(data)
                    if progress:
                        progress(got, size)
            if h.hexdigest() != digest:
                os.remove(dest)
                raise ValueError("checksum mismatch, file discarded")
            return dest

    def delete(self, name):
        with self._connect() as s:
            send_json(s, {"cmd": "DELETE", "name": name})
            self._check(recv_json(s)[0])
