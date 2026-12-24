#!/usr/bin/env python3
"""Web page to switch the IO board's relays by hand, for bench tests and wiring checks.

    python3 relay_panel.py      (on the box; cnc-relay-panel.service runs it at boot)
    then open http://<box address>:8080 and log in with config.json username / password.

Each relay listed in config.json "relay_panel" can be switched on and off and stays that way until switched
again (or the box restarts: every pin starts off). It uses pinctrl, so it works next to cnc-demo, which owns the
Start and Stop relays: a Start or Stop pulse from the app also shows here, and ends with that relay off.
"""
from __future__ import annotations

import base64
import hmac
import json
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_RELAYS = [["DO4 · Start", 6], ["DO5 · Stop", 5]]  # DO1-DO3 are the box's lamps (leds.py): not switched here


def is_on(gpio: int) -> bool:
    """On = driven high. An input (as at boot) counts as off: the relay driver holds it low."""
    out = subprocess.run(["pinctrl", "get", str(gpio)], capture_output=True, text=True, timeout=5).stdout
    return " op " in f" {out} " and out.rstrip().split("//")[0].strip().endswith("hi")


def switch(gpio: int, on: bool) -> None:
    subprocess.run(["pinctrl", "set", str(gpio), "op", "dh" if on else "dl"], check=True, timeout=5)


class Panel(BaseHTTPRequestHandler):
    relays: dict[int, str] = {}
    login = b""

    def log_message(self, fmt, *args):  # one line per switch is enough; skip the 2 s refreshes
        pass

    def authorised(self) -> bool:
        got = self.headers.get("Authorization", "")
        if got.startswith("Basic ") and hmac.compare_digest(got[6:].encode(), self.login):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="CNC relays"')
        self.end_headers()
        return False

    def send(self, code: int, body: bytes, kind: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def state(self) -> bytes:
        return json.dumps([{"name": name, "gpio": gpio, "on": is_on(gpio)} for gpio, name in self.relays.items()]).encode()

    def do_GET(self):
        if not self.authorised():
            return
        if self.path == "/":
            self.send(200, PAGE.encode(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            self.send(200, self.state(), "application/json")
        else:
            self.send(404, b"not found", "text/plain")

    def do_POST(self):
        if not self.authorised():
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            msg = json.loads(self.rfile.read(length) if length else b"{}")
            on = msg["on"] is True
            pins = list(self.relays) if self.path == "/api/all" else [int(msg["gpio"])]
        except (ValueError, KeyError, TypeError):
            return self.send(400, b"bad request", "text/plain")
        if self.path not in ("/api/set", "/api/all") or any(p not in self.relays for p in pins):
            return self.send(404, b"not a relay on this panel", "text/plain")
        for p in pins:
            switch(p, on)
            print(f"{self.relays[p]} (GPIO {p}) {'on' if on else 'off'} from {self.client_address[0]}", flush=True)
        self.send(200, self.state(), "application/json")


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>CNC relays</title>
<style>
  :root { color-scheme: dark; --bg:#12181f; --card:#1c252f; --muted:#9aa8b6; --on:#35c46a; --off:#2e3a47; --red:#ef5b5b; }
  body { margin:0; font:16px/1.4 system-ui, sans-serif; background:var(--bg); color:#f2f5f8; }
  main { max-width:520px; margin:0 auto; padding:20px; }
  h1 { font-size:22px; margin:0 0 4px; } p { color:var(--muted); margin:0 0 16px; font-size:14px; }
  .relay { display:flex; align-items:center; gap:12px; background:var(--card); border-radius:12px; padding:14px 16px; margin-bottom:10px; }
  .relay .name { flex:1; } .relay .name b { display:block; font-size:18px; } .relay .name span { color:var(--muted); font-size:13px; }
  button { font:inherit; font-weight:700; border:0; border-radius:10px; cursor:pointer; }
  .toggle { min-width:96px; padding:12px 0; background:var(--off); color:#f2f5f8; }
  .toggle.on { background:var(--on); color:#12181f; }
  .alloff { width:100%; padding:14px; margin-top:8px; background:var(--red); color:#fff; }
  #note { min-height:20px; color:var(--red); font-size:14px; margin-top:10px; }
</style></head>
<body><main>
  <h1>CNC 1 relays</h1>
  <p>Tap to switch. A relay stays as you leave it until you switch it again or the box restarts.
     DO4 and DO5 go to the machine's Start and Stop inputs if they are wired.</p>
  <div id="relays"></div>
  <button class="alloff" onclick="post('/api/all', {on: false})">All off</button>
  <div id="note"></div>
</main>
<script>
  const box = document.getElementById("relays"), note = document.getElementById("note");
  function show(list) {
    box.replaceChildren(...list.map(r => {
      const row = document.createElement("div"); row.className = "relay";
      const name = document.createElement("div"); name.className = "name";
      const b = document.createElement("b"); b.textContent = r.name;
      const s = document.createElement("span"); s.textContent = "GPIO " + r.gpio;
      name.append(b, s);
      const t = document.createElement("button"); t.className = "toggle" + (r.on ? " on" : "");
      t.textContent = r.on ? "ON" : "OFF";
      t.onclick = () => post("/api/set", {gpio: r.gpio, on: !r.on});
      row.append(name, t); return row;
    }));
  }
  async function post(path, body) {
    try {
      const res = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
      if (!res.ok) throw new Error(await res.text());
      show(await res.json()); note.textContent = "";
    } catch (e) { note.textContent = "Not switched: " + e.message; }
  }
  async function refresh() {
    try { const res = await fetch("/api/state"); if (res.ok) { show(await res.json()); note.textContent = ""; } }
    catch (e) { note.textContent = "Box not reachable"; }
  }
  refresh(); setInterval(refresh, 2000);
</script>
</body></html>
"""


def main():
    config = json.loads((HERE / "config.json").read_text())
    panel = config.get("relay_panel", {})
    Panel.relays = {int(gpio): str(name) for name, gpio in panel.get("relays", DEFAULT_RELAYS)}
    Panel.login = base64.b64encode(f"{config['username']}:{config['password']}".encode())
    port = int(panel.get("port", 8080))
    print(f"Relay panel on port {port}: " + ", ".join(f"{n} = GPIO {g}" for g, n in Panel.relays.items()), flush=True)
    ThreadingHTTPServer(("", port), Panel).serve_forever()


if __name__ == "__main__":
    main()
