# LANDrop

**Peer-to-peer file sharing over your local network (LAN), built with plain Python sockets.**
No internet, no cloud, no accounts, no pip packages. Every computer runs the same program and can send and receive at the same time. Phones join through the browser.

Made for a Computer Networks PBL project (Network File Sharing System: TCP, file transfer, ports).

![Send tab with radar](docs/screenshots/01_send_radar.jpg)

## Features

- **Automatic discovery.** Nearby devices appear on a radar. No typing of IP addresses.
- **Permission first.** The receiver gets an Accept / Decline dialog. Nothing is saved without it.
- **Reliable transfer.** Files move over TCP in 64 KB chunks, so big files do not fill memory.
- **Integrity check.** A SHA-256 checksum is verified; damaged files are deleted.
- **Many at once.** One sender to many receivers, many senders to one receiver, several pairs together.
- **Phones without an app.** Open a web page in the phone browser to send and receive.
- **History** of every transfer, dark and light theme, responsive HTML front end.
- **Safe saving.** File names are cleaned (no `../`), existing files are never overwritten (`photo (1).jpg`).

| Accept / Decline | History | Phone |
|---|---|---|
| ![Accept dialog](docs/screenshots/04_accept_dialog.jpg) | ![History](docs/screenshots/07_history.jpg) | ![Phone](docs/screenshots/02_phone_send.jpg) |

## Quick start

Requirements: **Python 3.8+** (standard library only).

```bash
git clone <this-repo-url>
cd LANDrop
python landrop.py          # Windows: py landrop.py, or double-click START_LANDROP.bat
```

The screen opens at `http://127.0.0.1:8080`. Run the same on every laptop that is on the same Wi-Fi / LAN. They find each other automatically.

1. **Send** tab: choose files, click a device bubble.
2. The other device clicks **Accept**.
3. Received files are saved in `Downloads/LANDrop`.

**Phone:** open `http://<laptop-IP>:8000` in the phone browser (the address is shown in the laptop app). Both must be on the same network.

> On the first run Windows Firewall asks about Python. Choose **Allow access on private networks**. Some public Wi-Fi networks block devices from seeing each other (client isolation); a phone hotspot works.

### Options

```
python landrop.py --name "My-Laptop" --port 5001 --ui-port 8080 --web-port 8000 --no-browser
```

## How it works

| Port | Protocol | Purpose |
|---|---|---|
| 5001 | TCP | File transfer. Each node listens (`bind`, `listen`, `accept`), one thread per connection |
| 5002 | UDP | Discovery. Every 2 s a node broadcasts its name and TCP port |
| 8080 | HTTP | Local front end (answers only to 127.0.0.1) |
| 8000 | HTTP | Phone page |

Transfer protocol (JSON lines + raw bytes):

```
Sender                                   Receiver
  |---- TCP connect to port 5001 ---------->|
  |---- OFFER (names, sizes) --------------->|   dialog: Accept / Decline
  |<--- ACCEPT  (or DECLINE: stop) ----------|
  |---- file header (name, size) ------------>|
  |---- data in 64 KB pieces ---------------->|   written to a .part file
  |---- trailer (SHA-256) ------------------->|   checksum compared
  |<--- DONE ---------------------------------|   .part renamed to real name
```

Phone to laptop uses HTTP upload; laptop to phone and phone to phone use an offer that the phone page polls and then downloads after Accept.

## Project structure

```
LANDrop/
  landrop.py          main program: Node (discovery, TCP server/client, history, local web UI)
  web_server.py       phone web server (upload, inbox, download)
  fileshare_core.py   small helpers (local IP, safe file names)
  ui/index.html       laptop front end
  web/index.html      phone front end
  test_landrop.py     automatic tests
  START_LANDROP.bat   Windows launcher
```

## Tests

```bash
python test_landrop.py
```

Starts two nodes and checks: accepted transfer with identical SHA-256, decline, duplicate names, path traversal, bad checksum rejection, and the UI security rules (403 without the control header or with a wrong Host).

## Security notes

- Receiver must accept every transfer; offers expire after 60 seconds.
- The local screen only answers requests from the same computer and needs a custom header on every action, so websites cannot control it.
- **Data is not encrypted** and the phone page has no login. Use it on a trusted network, not on public Wi-Fi.

## Limitations / ideas

TLS encryption, pairing code for phones, resume of interrupted transfers, folder sending, choosing the save folder.

## License

MIT. See [LICENSE](LICENSE).
