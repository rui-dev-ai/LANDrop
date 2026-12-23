"""Headless test of the peer-to-peer core: two nodes, accept, decline, checksum, traversal, UI security."""
import hashlib, json, os, tempfile, threading, time, urllib.request
from landrop import Node

tmp = tempfile.mkdtemp()
save_a, save_b = os.path.join(tmp, "A_inbox"), os.path.join(tmp, "B_inbox")
A = Node("Laptop-A", 5201, 5202, 8201, 0, save_a, ask=True, use_config=False)
B = Node("Phone-B", 5203, 5202, 0, 0, save_b, ask=True, use_config=False)
A.start(); B.start()

# 1. discovery (UDP broadcast) - fall back to HELLO by IP if the sandbox blocks broadcast
for _ in range(60):
    if A.peer_list() and B.peer_list(): break
    time.sleep(0.1)
print("UDP discovery:", [p["name"] for p in A.peer_list()], [p["name"] for p in B.peer_list()])
r = B.add_peer("127.0.0.1", 5201); print("HELLO ->", r["name"])

def mk(name, size):
    p = os.path.join(tmp, name); open(p, "wb").write(os.urandom(size)); return p
sha = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()
f1, f2, f3 = mk("big.bin", 20*1024*1024), mk("note.txt", 11), mk("photo.jpg", 300000)

def user_answers(node, accept, folder=None):
    def run():
        for _ in range(100):
            with node.lock: ids = list(node.incoming)
            if ids: node.respond(ids[0], accept, folder); return
            time.sleep(0.05)
    t = threading.Thread(target=run); t.start(); return t

def wait(node, tid):
    for _ in range(600):
        s = node.transfers[tid]["status"]
        if s not in ("waiting", "transferring"): return s
        time.sleep(0.05)
    return "timeout"

# 2. accept + user chooses a different save folder
custom = os.path.join(tmp, "chosen_by_user")
t = user_answers(A, True, custom)
tid = B.send("127.0.0.1", 5201, [f1, f2, f3]); st = wait(B, tid); t.join()
print("send/accept:", st)
assert st == "done", B.transfers[tid]
for f in (f1, f2, f3): assert sha(f) == sha(os.path.join(custom, os.path.basename(f))), f
assert not os.listdir(save_a) if os.path.isdir(save_a) else True
print("  3 files saved in user-chosen folder, SHA-256 identical")

# 3. decline
t = user_answers(A, False); tid = B.send("127.0.0.1", 5201, [f2]); st = wait(B, tid); t.join()
print("send/decline:", st); assert st == "declined"

# 4. duplicate name is not overwritten
t = user_answers(A, True, custom); tid = B.send("127.0.0.1", 5201, [f2]); assert wait(B, tid) == "done"; t.join()
assert os.path.exists(os.path.join(custom, "note (1).txt")); print("duplicate -> note (1).txt")

# 5. reverse direction, ask off (auto-accept)
B.ask = False; tid = A.send("127.0.0.1", 5203, [f3]); st = wait(A, tid)
assert st == "done" and sha(f3) == sha(os.path.join(save_b, "photo.jpg")); print("A -> B auto-accept:", st)

# 6. malicious sender: names with ../ are stripped
import socket
s = socket.create_connection(("127.0.0.1", 5203)); rf = s.makefile("rb")
s.sendall((json.dumps({"cmd": "OFFER", "from": "evil", "files": [{"name": "../../evil.txt", "size": 3}]}) + "\n").encode())
assert json.loads(rf.readline())["status"] == "ACCEPT"
s.sendall(b'{"name":"x","size":3}\nabc' + (json.dumps({"sha256": hashlib.sha256(b"abc").hexdigest()}) + "\n").encode())
print("traversal reply:", json.loads(rf.readline())["status"]); s.close()
assert os.path.exists(os.path.join(save_b, "evil.txt")) and not os.path.exists(os.path.join(tmp, "evil.txt"))

# 7. corrupted file is rejected (bad checksum)
s = socket.create_connection(("127.0.0.1", 5203)); rf = s.makefile("rb")
s.sendall((json.dumps({"cmd": "OFFER", "from": "x", "files": [{"name": "bad.bin", "size": 3}]}) + "\n").encode())
rf.readline(); s.sendall(b'{"name":"bad.bin","size":3}\nabc{"sha256":"00"}\n')
print("bad checksum reply:", json.loads(rf.readline())["status"]); s.close()
assert not os.path.exists(os.path.join(save_b, "bad.bin"))

# 8. UI server security
def http(path, method="GET", headers=None, host=None, data=None):
    req = urllib.request.Request("http://127.0.0.1:8201" + path, method=method, headers=headers or {}, data=data)
    if host: req.add_header("Host", host)
    try: return urllib.request.urlopen(req).status
    except urllib.error.HTTPError as e: return e.code
print("UI: page", http("/"), "| state", http("/api/state"), "| POST no header", http("/api/send", "POST", data=b"{}"),
      "| wrong Host", http("/", host="evil.com"),
      "| POST with header", http("/api/settings", "POST", {"X-LANDrop": "1"}, data=b'{"ask":true}'))
print("history:", [(h["dir"], h["name"], h["status"]) for h in A.history][:4])
print("ALL TESTS PASSED")
