"""
Live node for the bench rig (source S4): drives the 775 motor and publishes one pdm.telemetry.v1.1
document per 2 s window, so the bridge, the AI and the dashboard work on the real motor exactly as they do
on the replayed machines S1-S3.

    python tools/live_node.py                  # warms up, learns today's normal (~3 min), then monitors at D55
    python tools/live_node.py --no-learn --warmup 180    # use the recorded normal instead

Self-commissioning: on a fresh start the motor warms up for --warmup s at the base drive level, then runs
--learn-s s at each drive level (30, 55, 80 %) and publishes what "normal" looks like on the rig today
(retained, topic .../baseline). The bridge uses it in place of the recorded baseline, so re-taping a sensor or
nudging the shaft magnet does not cause false alarms. Start the node with the motor HEALTHY: whatever is on the
rig while it learns becomes normal. A Reset after a diagnosis restarts the motor without re-learning, so a fault
applied while it was stopped is still caught. "Skip learning" on the dashboard (ctl skip_learn) ends the warm-up
and learning at once and keeps the normal learned last time (still retained on the broker), or the recorded one
if the rig has never learned. "Re-learn normal" (ctl reset with relearn) learns again on the warm motor: use it after
removing a fault, because the rig never goes back to exactly how it sat before and that residue can raise an alarm.

The ESP32 runs firmware/s4rec: it reads the sensors and drives the motor; this script cuts the USB stream
into windows, computes the 18 features with common/pdmfeat.py (the same maths as training) and talks MQTT.

Faults are applied to the motor by hand; nothing tells the system which one - the AI has to name it.
The motor stops by itself when the bridge publishes a final diagnosis, and starts again on Reset
(dashboard button, ctl reset). The OLED and LEDs on the board follow the bridge: green blinks per window,
blue = AI test running, red = a fault was diagnosed.

/cmd from the bridge:
    test      {id, op, hold_s}        run at another drive level for hold_s, then return
    abort                             end a running test
    scenario  {src: "S4", op}         change the drive level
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
from record_s4 import Link, Stream, VibGuard, build_window, physical, WIN_S  # noqa: E402

MAN = json.loads((ROOT / "bridge" / "model" / "manifest.json").read_text())
SRC = "S4"
SETTLE_S = 3.5          # after a drive change: the board ramps (1 % per 30 ms), then the speed settles
RESTART_WARM_S = 20     # after a restart the motor is still warm from the last run
BASE_FEATS = ["rms", "peak", "crest", "kurt", "x_rms", "y_rms", "z_rms", "b0", "b1", "b2", "b3", "bhf",
              "a1x", "a2x", "app", "fdom", "cur_rms", "cur_mean", "temp", "rpm"]


def trimmed(vals):
    """mean / sd after dropping glitch windows more than 5 MAD from the median (same rule as training)."""
    import statistics as st
    v = [x for x in vals if x is not None and x == x]
    if len(v) < 5:
        return None
    med = st.median(v)
    mad = 1.4826 * st.median([abs(x - med) for x in v])
    keep = [x for x in v if abs(x - med) <= 5 * mad] if mad > 0 else v
    return {"mu": st.fmean(keep), "sd": st.stdev(keep) if len(keep) > 1 else 0.0, "n": len(keep),
            "dropped": len(v) - len(keep)}
SHORT = {"healthy": "HEALTHY", "unbalance": "UNBALANCE", "mechanical_rub": "FRICTION", "looseness": "LOOSENESS",
         "bearing_or_brush_wear": "WEAR", "misalignment": "MISALIGN", "electrical_overload": "OVERLOAD",
         "sensor_mounting": "SENSOR", "unknown": "UNKNOWN"}


class SkipLearn(Exception):
    """raised inside the learning loops when the dashboard asks to skip learning"""


class LiveNode:
    def __init__(self, a, cfg):
        self.a, self.cfg, self.s = a, cfg, MAN["sources"][SRC]
        self.root = f"pccoe/arca/{cfg['site_id']}/{cfg['device_id']}"
        self.base_op = self.op = a.op or self.s["default_op"]
        self.epoch, self.seq, self.win = int(time.time()) % 100000, 0, 0   # a restarted node is always a new scenario
        self.motor = "running"
        self.test = None
        self.pend: queue.Queue = queue.Queue()
        self.ack = {"id": "", "ok": True, "msg": ""}
        self.t0 = time.time()
        self.fs = 3049
        self.fs_track: list = []
        self.skip_until = 0.0
        self.board_msg = ""
        self.skip_learn = False
        self.normal_from = None     # learned_at of the normal retained on the broker, if any

        print(f"[board] connecting on {a.port} ...")
        self.link = Link(a.port)
        self.stream = Stream()
        self.guard = VibGuard(a.max_vib)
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
        c.on_connect = lambda cl, u, f, r, p: (
            [cl.subscribe(f"{self.root}/{leaf}", 1) for leaf in ("cmd", "rca", "alert", "ctl", "baseline")], self.status(),
            print(f"[mqtt] connected to {b['host']} root={self.root}"))
        c.on_message = self.on_message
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

    # ------------------------------------------------------------------ board display: OLED status line and LEDs
    def show(self, big, detail=""):
        self.link.cmd(f"st {big[:10]}|{detail[:21]}")

    def on_message(self, cl, u, m):
        leaf = m.topic.rsplit("/", 1)[-1]
        if leaf == "cmd":
            return self.on_cmd(m.payload)
        try:
            d = json.loads(m.payload)
        except json.JSONDecodeError:
            return
        if leaf == "rca":
            dec = d.get("decision") or {}
            if dec.get("final") and dec.get("why") != "aborted" and d.get("diagnosis"):
                top = d["diagnosis"]["causes"][0]
                self.pend.put(("diagnosed", top["cause"], top["p"]))
        elif leaf == "alert" and not m.retain:      # a retained alert is left over from an earlier session
            self.pend.put(("alert", d.get("state")))
        elif leaf == "ctl" and d.get("cmd") == "reset":
            self.pend.put(("relearn",) if d.get("relearn") else ("restart",))
        elif leaf == "ctl" and d.get("cmd") == "skip_learn":
            if self.motor == "learning":
                self.skip_learn = True
        elif leaf == "baseline" and d.get("src") == SRC:
            self.normal_from = d.get("learned_at")
            self.status()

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
            op = d.get("op", self.s["default_op"])
            if op not in self.s["ops"]:
                return self.set_ack(cid, False, "unknown op")
            self.pend.put(("scenario", op))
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
            "op": self.op, "base_op": self.base_op, "scn": self.epoch, "motor": self.motor,
            "warm_left_s": max(0, int(self.skip_until - time.time())) if self.motor == "warming" else None,
            "normal_from": self.normal_from,
            "test": ({"id": self.test["id"], "op": self.test["op"], "hold": self.test["hold"], "done": self.test["done"]}
                     if self.test else None),
            "supply_v": round(a[5] / 1000, 2) if a else None, "board": self.board_msg or None,
            "ack": self.ack, "uptime_s": int(time.time() - self.t0)}), qos=1, retain=True)

    def end_test(self, why):
        print(f"[test] {self.test['id']} {why}")
        self.test = None
        self.link.cmd("led t 0")
        self.op = self.base_op
        self.drive(self.op)
        self.status()

    def apply_pending(self):
        while not self.pend.empty():
            p = self.pend.get()
            if p[0] == "scenario":
                if self.test:
                    self.test = None
                    self.link.cmd("led t 0")
                    print("[test] cancelled by scenario change")
                op = p[1]
                self.epoch += 1
                print(f"[scn] #{self.epoch} {SRC} {op}")
                if self.motor != "stopped" and (op != self.base_op or self.op != op):
                    self.drive(op)
                self.base_op = self.op = op
            elif p[0] == "diagnosed" and self.motor != "stopped":
                cause, prob = p[1], p[2]
                self.link.cmd("run 0")
                self.motor = "stopped"
                self.test = None
                self.link.cmd("led t 0")
                self.link.cmd(f"led a {0 if cause == 'healthy' else 1}")
                self.show("STOPPED", f"{SHORT.get(cause, cause)} {prob:.0%}")
                self.board_msg = (f"Motor stopped: diagnosis complete ({cause} {prob:.0%}). "
                                  "Press Reset / restart motor to run it again.")
                print(f"[motor] diagnosis complete: {cause} {prob:.0%} - motor stopped")
            elif p[0] == "restart" and self.motor == "stopped":
                self.epoch += 1
                self.board_msg = ""
                self.link.cmd("led a 0")
                self.op = self.base_op
                self.drive(self.op)
                self.motor = "warming"
                self.skip_until = time.time() + SETTLE_S + RESTART_WARM_S
                print(f"[motor] restarted at {self.op} (new scenario #{self.epoch})")
            elif p[0] == "relearn" and self.motor in ("stopped", "running", "warming"):
                was_running = self.motor != "stopped"
                self.epoch += 1
                self.board_msg = ""
                self.test = None
                self.link.cmd("led a 0"); self.link.cmd("led t 0")
                self.op = self.base_op
                self.drive(self.op)
                print(f"[learn] re-learning normal on request (new scenario #{self.epoch})")
                self.commission(warmup=RESTART_WARM_S if was_running else max(RESTART_WARM_S, self.a.warmup / 2))
            elif p[0] == "alert" and self.motor == "running":
                st = p[1]
                if st == "diagnosing":
                    self.show("DIAGNOSE", "AI reasoning")
                elif st == "testing":
                    self.show("AI TEST", f"drive {self.s['ops'][self.op]['duty']} %")
                elif st == "monitor":
                    self.show("MONITOR", "alarm quiet")
            elif p[0] == "abort" and self.test:
                self.end_test("aborted")
            elif p[0] == "test" and not self.test:
                self.test = {"id": p[1], "op": p[2], "hold": p[3], "done": 0, "settle": True}
                self.op = p[2]
                self.drive(self.op)
                self.link.cmd("led t 1")
                self.show("AI TEST", f"drive {self.s['ops'][self.op]['duty']} %")
                print(f"[test] {p[1]} -> {p[2]} for {p[3]} windows")
            self.status()

    # ------------------------------------------------------------------ loop
    def pump(self):
        c, a = self.link.take()
        self.stream.feed(c, a)
        self.shake = getattr(self, "shake", None) or self.guard.tripped(c)
        if a:
            self.fs_track.append((a[-1][0], a[-1][1]))
            if len(self.fs_track) > 400:
                del self.fs_track[:200]

    def board_fault(self):
        a = self.link.last_aux
        if getattr(self, "shake", None):
            return f"{self.shake}: motor stopped for safety"
        if not self.link.alive:
            return "USB link to the board lost"
        if a and a[8] & 2:
            return "over-current trip: the board stopped the motor (restart the node to clear)"
        if a and a[8] & 4:
            return "the board stopped the motor: keep-alive lost"
        return None

    # ------------------------------------------------------------------ self-commissioning
    def step(self):
        """one 0.1 s tick shared by the learning loops: read the board, stop on any fault."""
        time.sleep(0.1)
        self.pump()
        why = self.board_fault()
        if why:
            self.board_msg = why
            self.status(online=False)
            raise SystemExit(why)
        if self.skip_learn:
            raise SkipLearn
        if len(self.fs_track) > 20:
            (ta, ia), (tb, ib) = self.fs_track[-min(len(self.fs_track), 200)], self.fs_track[-1]
            if tb > ta:
                self.fs = int(round((ib - ia) / ((tb - ta) / 1000.0)))

    def collect(self, op, seconds):
        self.drive(op)
        t_end, feats = time.time() + SETTLE_S + seconds, []
        while time.time() < t_end:
            self.step()
            if time.time() < self.skip_until:
                self.stream.drop()
                continue
            w = self.stream.window(self.fs * WIN_S)
            if w is None:
                continue
            built = build_window(*w, self.fs * WIN_S, self.fs)
            if built is None:
                continue
            hdr, data, _ = built
            f = pf.features(physical(hdr, data), hdr, self.s["pole_pairs"])
            f["temp"] = hdr.temp_c if hdr.temp_valid else None
            f["rpm"] = hdr.rpm
            feats.append(f)
        return feats

    def commission(self, warmup=None):
        self.motor, self.skip_learn = "learning", False
        self.status()
        try:
            self.learn(self.a.warmup if warmup is None else warmup)
        except SkipLearn:
            used = f"the normal learned at {self.normal_from}" if self.normal_from else "the recorded normal"
            print(f"[learn] skipped from the dashboard: monitoring with {used}")
            self.skip_learn = False
            self.op = self.base_op
            self.drive(self.op)
            self.motor = "warming"      # just the settle time after the drive change, then monitoring

    def learn(self, warmup):
        t_end = time.time() + warmup
        print(f"[learn] warming up {warmup:.0f} s at {self.base_op}, then learning normal at every drive level")
        last = 0.0
        while time.time() < t_end:
            self.step()
            self.stream.drop()
            if time.time() - last > 5:
                last = time.time()
                self.show("WARM UP", f"{int(t_end - time.time())} s left")
        ops = {}
        for op in sorted(self.s["ops"], key=lambda o: self.s["ops"][o]["duty"]):
            self.show("LEARNING", f"normal at {self.s['ops'][op]['duty']} %")
            feats = self.collect(op, self.a.learn_s)
            ops[op] = {}
            for k in BASE_FEATS:
                stat = trimmed([f.get(k) for f in feats])
                if stat:
                    ops[op][k] = stat
            r, c = ops[op].get("rms", {}), ops[op].get("cur_rms", {})
            print(f"[learn] {op}: {len(feats)} windows  rms {r.get('mu', 0):.2f} m/s2  current {c.get('mu', 0):.3f} A  "
                  f"rpm {ops[op].get('rpm', {}).get('mu', 0):.0f}")
        empty = [op for op, v in ops.items() if len(v) < len(BASE_FEATS) // 2]
        if empty:      # never replace a good normal with a broken one
            print(f"[learn] too few good windows at {empty}: keeping the previous normal")
            self.op = self.base_op
            self.drive(self.op)
            self.motor = "warming"
            return
        doc = {"schema": "pdm.baseline.v1", "src": SRC, "device_id": self.cfg["device_id"],
               "learned_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
               "windows": {op: (v.get("rms") or {}).get("n", 0) for op, v in ops.items()}, "ops": ops}
        self.c.publish(f"{self.root}/baseline", json.dumps(doc), qos=1, retain=True)
        print(f"[learn] normal published for {sorted(ops)}; monitoring starts at {self.base_op}")
        self.op = self.base_op
        self.drive(self.op)
        self.motor = "warming"

    def run(self):
        self.drive(self.op)
        self.link.cmd("led a 0"); self.link.cmd("led t 0")
        if self.a.learn:
            self.commission()
        elif self.a.warmup > 0:   # the recorded baseline was taken on a warm motor; a cold one draws ~10 % more current
            print(f"[node] warming the motor up for {self.a.warmup:.0f} s before publishing")
            self.skip_until = time.time() + self.a.warmup
            self.motor = "warming"
        last_status = last_show = time.time()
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
            if self.motor == "stopped":
                self.stream.drop()
                continue
            if time.time() < self.skip_until:
                self.stream.drop()
                if self.motor == "warming" and time.time() - last_show > 5:
                    last_show = time.time()
                    self.show("WARM UP", f"{int(self.skip_until - time.time())} s left")
                continue
            if self.motor == "warming":
                self.motor = "running"
                self.show("MONITOR", "alarm quiet")
                self.status()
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
            "scn": self.epoch, "op": self.op,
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
        self.link.cmd("pub")
        print(f"[pub] #{self.seq} {self.op} {hdr.rpm:5.0f} rpm rms={f['rms']:.3g} 1x={f['a1x'] or 0:.3g} "
              f"I={f['cur_mean']:.3f} A T={hdr.temp_c:.1f} C {phase or ''}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(ROOT / "bridge" / "config.json"))
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--op", choices=list(MAN["sources"][SRC]["ops"]), help="drive level to start at (default D55)")
    ap.add_argument("--seconds", type=float, default=0, help="stop the motor and exit after this long (0 = run until Ctrl-C)")
    ap.add_argument("--warmup", type=float, default=60, help="warm-up before learning, or before publishing with --no-learn (s)")
    ap.add_argument("--learn-s", type=float, default=40, help="seconds of learning at each drive level (default 40)")
    ap.add_argument("--no-learn", dest="learn", action="store_false", help="use the recorded normal instead of learning it")
    ap.add_argument("--max-vib", type=float, default=30.0, help="stop the motor above this vibration, m/s2 rms over 1 s (default 30)")
    a = ap.parse_args()
    node = LiveNode(a, json.loads(Path(a.config).read_text()))
    try:
        node.run()
    except KeyboardInterrupt:
        print("\n[motor] stopping")
    finally:
        try:
            node.show("OFF", "node stopped"); node.link.cmd("led t 0")
        except Exception:
            pass
        node.link.close()
        try:
            node.status(online=False); time.sleep(0.5)
        except Exception:
            pass


if __name__ == "__main__":
    main()
