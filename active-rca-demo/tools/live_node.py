"""
Live node for the bench rig (source S4): drives the 775 motor and publishes one pdm.telemetry.v1.1
document per 2 s window, so the bridge, the AI and the dashboard work on the real motor exactly as they do
on the replayed machines S1-S3.

    python tools/live_node.py                  # starts the motor at D55, warms it up 3 min, then publishes
    python tools/live_node.py --op D30 --cond OK --warmup 60

The ESP32 runs firmware/s4rec: it reads the sensors and drives the motor; this script cuts the USB stream
into windows, computes the 18 features with common/pdmfeat.py (the same maths as training) and talks MQTT.

/cmd from the dashboard or the bridge:
    scenario  {src: "S4", cond, op}   cond is a label for what the operator did to the rig (OK, UB, FR);
                                      op sets the drive level. The label is ground truth for scoring only.
    test      {id, op, hold_s}        run at another drive level for hold_s, then return
    abort                             end a running test
Ctrl-C stops the motor. The board also stops it by itself 3 s after it last heard from this script.
"""
from __future__ import annotations

import argparse
import json
import queue
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import paho.mqtt.client as mqtt

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "common"))
sys.path.insert(0, str(ROOT / "tools"))
import pdmfeat as pf  # noqa: E402
from record_s4 import Link, Stream, build_window, physical, WIN_S  # noqa: E402

MAN = json.loads((ROOT / "bridge" / "model" / "manifest.json").read_text())
SRC = "S4"
SETTLE_S = 3.5          # after a drive change: the board ramps (1 % per 30 ms), then the speed settles


class LiveNode:
    def __init__(self, a, cfg):
        self.a, self.cfg, self.s = a, cfg, MAN["sources"][SRC]
        self.root = f"pccoe/arca/{cfg['site_id']}/{cfg['device_id']}"
        self.cond = a.cond or self.s["healthy"]
        self.base_op = self.op = a.op or self.s["default_op"]
        self.epoch, self.seq, self.win = 1, 0, 0
        self.test = None
        self.pend: queue.Queue = queue.Queue()
        self.ack = {"id": "", "ok": True, "msg": ""}
        self.t0 = time.time()
        self.fs = 3049
        self.fs_track: list = []
        self.skip_until = 0.0
        self.board_msg = ""

        print(f"[board] connecting on {a.port} ...")
        self.link = Link(a.port)
        self.stream = Stream()
        t = time.time()
        while self.link.last_aux is None and time.time() - t < 5:
            time.sleep(0.1)
        if self.link.last_aux is None:
            raise SystemExit("no data from the board: is firmware/s4rec flashed and the port free?")
        aux = self.link.last_aux
        print(f"[board] up: supply {aux[5] / 1000:.2f} V, can {aux[6] / 100:.1f} C")
        if aux[5] < 9000:
            raise SystemExit("the 12 V supply is off: switch it on and start again")

        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"arca-live-{int(time.time()) % 10000}")
        b = cfg["broker"]
        if b.get("username"):
            c.username_pw_set(b["username"], b.get("password"))
        if b.get("tls", True):
            c.tls_set()
        c.will_set(f"{self.root}/status", json.dumps({"online": False, "device_id": cfg["device_id"]}), 1, True)
        c.on_connect = lambda cl, u, f, r, p: (cl.subscribe(f"{self.root}/cmd", 1), self.status(),
                                               print(f"[mqtt] connected to {b['host']} root={self.root}"))
        c.on_message = lambda cl, u, m: self.on_cmd(m.payload)
        c.connect(b["host"], b["port"], 30)
        c.loop_start()
        self.c = c

    # ------------------------------------------------------------------ motor
    def drive(self, op):
        duty = self.s["ops"][op]["duty"]
        self.link.cmd(f"run {duty}")
        self.skip_until = time.time() + SETTLE_S
        self.stream.drop()
        print(f"[motor] {op}: {duty} % drive")

    # ------------------------------------------------------------------ commands (same rules as the replay node)
    def on_cmd(self, payload):
        try:
            d = json.loads(payload)
        except json.JSONDecodeError:
            return self.set_ack("", False, "bad json")
        if d.get("v") != 1:
            return self.set_ack(d.get("id", ""), False, "need v:1")
        cmd, cid = d.get("cmd"), d.get("id", "")
        if cmd == "scenario":
            if d.get("src", SRC) != SRC:
                return self.set_ack(cid, False, "this node is the live rig: S4 only")
            cond, op = d.get("cond", self.s["healthy"]), d.get("op", self.s["default_op"])
            if cond not in self.s["conds"] or op not in self.s["ops"]:
                return self.set_ack(cid, False, "unknown cond/op")
            self.pend.put(("scenario", cond, op))
            self.set_ack(cid, True, "scenario queued")
        elif cmd == "test":
            op = d.get("op", "")
            if not cid:
                return self.set_ack(cid, False, "test needs id")
            if self.test:
                return self.set_ack(cid, False, "busy: test running")
            if op not in self.s["ops"] or op == self.base_op:
                return self.set_ack(cid, False, "unknown op" if op not in self.s["ops"] else "op equals current op")
            hold = max(4, min(60, int(d.get("hold_s", 20))))
            self.pend.put(("test", cid, op, (hold + 1) // 2))
            self.set_ack(cid, True, "test queued")
        elif cmd == "abort":
            self.pend.put(("abort",))
            self.set_ack(cid, True, "abort queued")
        else:
            self.set_ack(cid, False, "unknown cmd")

    def set_ack(self, i, ok, msg):
        self.ack = {"id": i, "ok": ok, "msg": msg}
        print(f"[cmd] {i} {'ok' if ok else 'REJECTED'} {msg}")
        self.status()

    def status(self, online=True):
        a = self.link.last_aux
        self.c.publish(f"{self.root}/status", json.dumps({
            "online": online, "device_id": self.cfg["device_id"], "fw": "live-rig s4rec", "src": SRC,
            "cond": self.cond, "op": self.op, "base_op": self.base_op, "scn": self.epoch,
            "test": ({"id": self.test["id"], "op": self.test["op"], "hold": self.test["hold"], "done": self.test["done"]}
                     if self.test else None),
            "supply_v": round(a[5] / 1000, 2) if a else None, "board": self.board_msg or None,
            "ack": self.ack, "uptime_s": int(time.time() - self.t0)}), qos=1, retain=True)

    def end_test(self, why):
        print(f"[test] {self.test['id']} {why}")
        self.test = None
        self.op = self.base_op
        self.drive(self.op)
        self.status()

    def apply_pending(self):
        while not self.pend.empty():
            p = self.pend.get()
            if p[0] == "scenario":
                if self.test:
                    self.test = None
                    print("[test] cancelled by scenario change")
                _, self.cond, op = p
                self.epoch += 1
                print(f"[scn] #{self.epoch} {SRC} {self.cond} {op}")
                if op != self.base_op or self.op != op:
                    self.base_op = self.op = op
                    self.drive(op)
            elif p[0] == "abort" and self.test:
                self.end_test("aborted")
            elif p[0] == "test" and not self.test:
                self.test = {"id": p[1], "op": p[2], "hold": p[3], "done": 0, "settle": True}
                self.op = p[2]
                self.drive(self.op)
                print(f"[test] {p[1]} -> {p[2]} for {p[3]} windows")
            self.status()

    # ------------------------------------------------------------------ loop
    def pump(self):
        c, a = self.link.take()
        self.stream.feed(c, a)
        if a:
            self.fs_track.append((a[-1][0], a[-1][1]))
            if len(self.fs_track) > 400:
                del self.fs_track[:200]

    def board_fault(self):
        a = self.link.last_aux
        if not self.link.alive:
            return "USB link to the board lost"
        if a and a[8] & 2:
            return "over-current trip: the board stopped the motor (restart the node to clear)"
        if a and a[8] & 4:
            return "the board stopped the motor: keep-alive lost"
        return None

    def run(self):
        self.drive(self.op)
        if self.a.warmup > 0:   # the baseline was recorded on a warm motor; a cold one draws ~10 % more current
            print(f"[node] warming the motor up for {self.a.warmup:.0f} s before publishing")
            self.skip_until = time.time() + self.a.warmup
        last_status = time.time()
        while True:
            time.sleep(0.1)
            if self.a.seconds and time.time() - self.t0 > self.a.seconds:
                print(f"[node] {self.a.seconds:.0f} s run finished")
                return
            self.pump()
            why = self.board_fault()
            if why:
                self.board_msg = why
                self.status(online=False)
                raise SystemExit(why)
            self.apply_pending()
            if time.time() - last_status > 10:
                last_status = time.time(); self.status()
            if time.time() < self.skip_until:
                self.stream.drop()
                continue
            if len(self.fs_track) > 20:
                (ta, ia), (tb, ib) = self.fs_track[-min(len(self.fs_track), 200)], self.fs_track[-1]
                if tb > ta:
                    self.fs = int(round((ib - ia) / ((tb - ta) / 1000.0)))
            w = self.stream.window(self.fs * WIN_S)
            if w is None:
                continue
            built = build_window(*w, self.fs * WIN_S, self.fs)
            if built is None:
                continue
            hdr, data, info = built
            phase, left = None, 0
            if self.test:
                phase = "settle" if self.test["settle"] else "run"
                left = self.test["hold"] - self.test["done"] - (0 if self.test["settle"] else 1)
            f = pf.features(physical(hdr, data), hdr, self.s["pole_pairs"])
            self.publish(hdr, f, phase, left)
            self.win += 1
            if self.test:
                if self.test["settle"]:
                    self.test["settle"] = False
                else:
                    self.test["done"] += 1
                if self.test["done"] >= self.test["hold"]:
                    self.end_test("done")

    def publish(self, hdr, f, phase, left):
        self.seq += 1
        now = datetime.now(timezone.utc)
        tv = hdr.temp_valid
        doc = {
            "schema": "pdm.telemetry.v1.1", "device_id": self.cfg["device_id"], "src": SRC, "fw": "live-rig s4rec",
            "seq": self.seq, "ts": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"), "ts_synced": True,
            "t_edge_ms": int(now.timestamp() * 1000), "uptime_s": int(time.time() - self.t0),
            "label": self.cond, "scn": self.epoch, "op": self.op,
            "temp": {"c": round(hdr.temp_c, 3) if tv else 0.0, "valid": tv},
            "vib": {"rms_ms2": f["rms"], "peak_ms2": f["peak"], "crest": f["crest"], "valid": True, "cal_ok": True,
                    "x_rms": f["x_rms"], "y_rms": f["y_rms"], "z_rms": f["z_rms"]},
            "spec": {k: f[k] for k in ["kurt", "skew", "b0", "b1", "b2", "b3", "bhf", "a1x", "a2x", "app", "fdom", "df", "frames"]},
            "cur": {"rms_a": f["cur_rms"], "mean_a": f["cur_mean"], "peak_a": f["cur_peak"], "valid": True, "cal_ok": True},
            "rpm": {"avg": hdr.rpm, "inst": hdr.rpm, "supply_v": round(hdr.aux, 3)},
            "win": {"ms": 2000, "n": hdr.n, "sample_hz": hdr.fs, "dropped": 0, "t0_s": self.win * 2},
            "net": {"tls": True},
        }
        if phase:
            doc["test"] = {"id": self.test["id"], "phase": phase, "left": left}
        self.c.publish(f"{self.root}/telemetry", json.dumps(doc), qos=0)
        print(f"[pub] #{self.seq} {self.cond} {self.op} {hdr.rpm:5.0f} rpm rms={f['rms']:.3g} 1x={f['a1x'] or 0:.3g} "
              f"I={f['cur_mean']:.3f} A T={hdr.temp_c:.1f} C {phase or ''}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(ROOT / "bridge" / "config.json"))
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--cond", choices=list(MAN["sources"][SRC]["conds"]), help="label for what is on the rig (default OK)")
    ap.add_argument("--op", choices=list(MAN["sources"][SRC]["ops"]), help="drive level to start at (default D55)")
    ap.add_argument("--seconds", type=float, default=0, help="stop the motor and exit after this long (0 = run until Ctrl-C)")
    ap.add_argument("--warmup", type=float, default=180, help="run the motor this long before publishing (default 180 s)")
    a = ap.parse_args()
    node = LiveNode(a, json.loads(Path(a.config).read_text()))
    try:
        node.run()
    except KeyboardInterrupt:
        print("\n[motor] stopping")
    finally:
        node.link.close()
        try:
            node.status(online=False); time.sleep(0.5)
        except Exception:
            pass


if __name__ == "__main__":
    main()
