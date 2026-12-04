"""
Record the live 775 rig (source S4) into replay slices, using the recorder firmware in firmware/s4rec.

    python tools/record_s4.py --cond healthy --plan "warm:35:300,rec:30:300,rec:50:300,rec:70:300"
    python tools/record_s4.py --cond probe --plan "rec:30:10" --out runs/s4_probe      # quick look, 10 s

A plan is a list of steps  kind:duty:seconds
    warm  run at that power without recording (lets the motor and its readings settle)
    rec   run at that power, wait --settle seconds, then record for that long
The motor is stopped between steps only when the next step says duty 0, at the end, on Ctrl-C and on any fault.

Each recorded step becomes  <out>/<cond>_D<duty>.bin  in the slice format of common/pdmfeat.py
(4 channels: ax, ay, az in m/s2 and supply current in A; 2 s windows), plus one row per window in <out>/windows.csv
with the features the edge node computes.
"""
from __future__ import annotations

import argparse
import csv
import json
import struct
import sys
import threading
import time
from pathlib import Path

import numpy as np
import serial

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "common"))
import pdmfeat as pf  # noqa: E402

WIN_S = 2
FS_NOMINAL = 3200
VIB_SCALE = 0.0039 * pf.G          # ADXL345 full-resolution: 3.9 mg per count -> m/s2
CUR_SCALE = 0.001                  # current channel stored in mA
AUX_FMT = "<IIIIhHhBBIII"     # ... fifo_overruns, ring_dropped, hall_rejected
AUX_SIZE = struct.calcsize(AUX_FMT)


class Link:
    """Serial link to the recorder: parses packets in a thread, keeps the motor's keep-alive going."""

    def __init__(self, port: str):
        self.ser = serial.Serial()
        self.ser.port, self.ser.baudrate, self.ser.timeout = port, 921600, 0.05
        self.ser.write_timeout = 1.0
        self.wlock = threading.Lock()
        self.ser.dtr = False
        self.ser.rts = False
        self.ser.open()
        try:
            self.ser.set_buffer_size(rx_size=1 << 20)          # Windows driver default is 4 kB
        except AttributeError:
            pass
        self.ser.rts = True; time.sleep(0.15); self.ser.rts = False      # reset the board: clean start, clears a trip
        time.sleep(1.2)
        self.ser.reset_input_buffer()
        self.lock = threading.Lock()
        self.chunks: list[tuple[int, np.ndarray]] = []     # (first sample index, int16 (n, 3))
        self.aux: list[tuple] = []
        self.text: list[str] = []
        self.bad = 0
        self.alive = True
        self.last_aux = None
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._keepalive, daemon=True).start()

    def _keepalive(self):
        while self.alive:
            try:
                with self.wlock:
                    self.ser.write(b"k\n")
            except serial.SerialException:
                pass                 # one missed keep-alive is harmless; the board waits 3 s
            time.sleep(0.8)

    def _read(self):
        buf = bytearray()
        while self.alive:
            try:
                buf += self.ser.read(8192)
            except serial.SerialException:
                self.alive = False
                return
            while True:
                i = buf.find(b"\xAA\x55")
                if i < 0:
                    del buf[:max(0, len(buf) - 1)]
                    break
                if i:
                    del buf[:i]
                if len(buf) < 5:
                    break
                typ, ln = buf[2], buf[3] | buf[4] << 8
                if ln > 400:
                    self.bad += 1; del buf[:2]; continue
                if len(buf) < 7 + ln:
                    break
                body = bytes(buf[5:5 + ln])
                want = buf[5 + ln] | buf[6 + ln] << 8
                if (typ + buf[3] + buf[4] + sum(body)) & 0xFFFF != want:
                    self.bad += 1; del buf[:2]; continue
                del buf[:7 + ln]
                if typ == ord("V"):
                    first, n = struct.unpack_from("<IB", body)
                    arr = np.frombuffer(body, dtype="<i2", count=n * 3, offset=5).reshape(n, 3).copy()
                    with self.lock:
                        self.chunks.append((first, arr))
                elif typ == ord("A") and ln == AUX_SIZE:
                    a = struct.unpack(AUX_FMT, body)
                    with self.lock:
                        self.aux.append(a); self.last_aux = a
                elif typ == ord("T"):
                    msg = body.decode("latin-1")
                    with self.lock:
                        self.text.append(msg)
                    print("   [board]", msg)

    def cmd(self, line: str):
        for _ in range(3):
            try:
                with self.wlock:
                    self.ser.write((line + "\n").encode())
                return
            except serial.SerialException:
                time.sleep(0.2)
        raise RuntimeError(f"could not send '{line}' to the board")

    def take(self):
        with self.lock:
            c, a = self.chunks, self.aux
            self.chunks, self.aux = [], []
        return c, a

    def close(self):
        try:
            self.cmd("stop"); time.sleep(0.3)
        except RuntimeError:
            print("   could not send stop: the board stops the motor by itself 3 s after the last keep-alive")
        finally:
            self.alive = False
            time.sleep(0.2)
            self.ser.close()


class Stream:
    """Continuous sample stream with the slow readings alongside; cuts gap-free 2 s windows."""

    def __init__(self):
        self.samples = np.empty((0, 3), dtype=np.int16)
        self.base = None            # sample index of samples[0]
        self.aux = []               # every aux record seen while the buffer has been continuous
        self.gaps = 0

    def feed(self, chunks, aux):
        for first, arr in chunks:
            if self.base is None:
                self.base, self.samples = first, arr
            elif first == self.base + len(self.samples):
                self.samples = np.vstack([self.samples, arr])
            else:                    # lost packet: restart the buffer so no window spans the hole
                self.gaps += 1
                self.base, self.samples, self.aux = first, arr, []
        self.aux.extend(aux)

    def drop(self):
        self.base, self.samples, self.aux = None, np.empty((0, 3), dtype=np.int16), []

    def window(self, n):
        """Pop the oldest n samples and the aux records that fall inside them, or None."""
        if self.base is None or len(self.samples) < n:
            return None
        i0, i1 = self.base, self.base + n
        if not self.aux or self.aux[-1][1] < i1:      # wait until the slow readings cover the window
            return None
        x = self.samples[:n]
        inside = [a for a in self.aux if i0 <= a[1] <= i1]
        self.samples, self.base = self.samples[n:], i1
        self.aux = [a for a in self.aux if a[1] >= i1 - 400]
        return i0, x, inside


class VibGuard:
    """Vibration over the last ~1 s of raw samples (AC rms, all three axes, m/s2). Used to stop the motor when the
    rig shakes far harder than anything recorded (healthy 80 % is ~6 m/s2, unbalance at 80 % ~11)."""

    def __init__(self, limit: float, keep: int = 3000):
        self.limit, self.keep = limit, keep
        self.buf = np.empty((0, 3), dtype=np.float64)

    def feed(self, chunks) -> float | None:
        if chunks:
            self.buf = np.vstack([self.buf] + [x.astype(np.float64) for _, x in chunks])[-self.keep:]
        if len(self.buf) < self.keep // 3:
            return None
        v = (self.buf - self.buf.mean(0)) * VIB_SCALE
        return float(np.sqrt((v ** 2).sum(1).mean()))

    def tripped(self, chunks) -> str | None:
        r = self.feed(chunks)
        return f"vibration {r:.1f} m/s2 is above the {self.limit:.0f} m/s2 safety limit" if r and r > self.limit else None


def build_window(i0, x, aux, n, fs):
    """-> (WinHeader, int16 data (n, 4), info dict) or None when the slow readings are unusable."""
    if len(aux) < 4:
        return None
    idx = np.array([a[1] for a in aux], dtype=np.float64) - i0
    cur = np.array([a[4] for a in aux], dtype=np.float64)                 # mA
    cur_s = np.interp(np.arange(n), idx, cur)
    c0, c1 = aux[0][2], aux[-1][2]
    dt_us = (aux[-1][3] - aux[0][3]) & 0xFFFFFFFF
    rpm = (c1 - c0) / (dt_us / 1e6) * 60.0 if c1 > c0 and dt_us > 0 else 0.0
    temps = [a[6] / 100.0 for a in aux if a[8] & 8]
    temp = float(np.mean(temps)) if temps else float("nan")
    bus = float(np.mean([a[5] for a in aux])) / 1000.0
    data = np.empty((n, 4), dtype=np.int16)
    data[:, :3] = x
    data[:, 3] = np.clip(np.round(cur_s), -32767, 32767).astype(np.int16)
    hdr = pf.WinHeader(nch=4, fs=fs, n=n, rpm=float(rpm), temp_c=temp, aux=bus,
                       scale=[VIB_SCALE, VIB_SCALE, VIB_SCALE, CUR_SCALE], vib_mask=0b0111, cur_ch=3,
                       flags=0b01 | (0b10 if temps else 0))
    return hdr, data, {"duty": aux[-1][7], "flags": aux[-1][8], "overruns": aux[-1][9], "dropped": aux[-1][10]}


def pack(hdr: pf.WinHeader, data: np.ndarray) -> bytes:
    """Slice bytes with the raw counts kept exactly (fixed scales, no re-quantising)."""
    raw = struct.pack(pf.HDR_FMT, pf.MAGIC, hdr.nch, hdr.flags, hdr.fs, hdr.n, hdr.rpm, hdr.temp_c, hdr.aux,
                      *hdr.scale, hdr.vib_mask, hdr.cur_ch)
    return raw + data.astype("<i2").tobytes()


def physical(hdr, data):
    return data.astype(np.float64) * np.array([np.float32(s) for s in hdr.scale], dtype=np.float64)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--cond", required=True, help="label of what is on the rig: healthy, unbalance, friction, ...")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--settle", type=float, default=20.0, help="seconds at speed before a rec step starts recording")
    ap.add_argument("--fs", type=int, default=FS_NOMINAL, help="sample rate used until the real rate has been measured")
    ap.add_argument("--out", default=None)
    ap.add_argument("--max-vib", type=float, default=30.0,
                    help="stop the motor if vibration over the last second exceeds this, m/s2 rms (default 30)")
    args = ap.parse_args()

    out = Path(args.out) if args.out else ROOT / "recordings" / "S4" / time.strftime("%Y%m%d-%H%M")
    out.mkdir(parents=True, exist_ok=True)
    steps = []
    for s in args.plan.split(","):
        kind, duty, secs = s.strip().split(":")
        assert kind in ("warm", "rec") and 0 <= int(duty) <= 100
        steps.append((kind, int(duty), float(secs)))
    n = args.fs * WIN_S

    link = Link(args.port)
    guard = VibGuard(args.max_vib)
    stream = Stream()
    rows, summary = [], []
    csv_path = out / "windows.csv"
    fs_track = []
    ok = True

    shake = [None]

    def pump():
        c, a = link.take()
        stream.feed(c, a)
        shake[0] = shake[0] or guard.tripped(c)
        if a:
            fs_track.append((a[-1][0], a[-1][1]))
        return a

    def fault():
        a = link.last_aux
        if shake[0]:
            return shake[0]
        if not link.alive:
            return "serial link lost"
        if a and a[8] & 2:
            return "over-current trip"
        if a and a[8] & 4:
            return "keep-alive timeout"
        return None

    try:
        t0 = time.time()
        while link.last_aux is None and time.time() - t0 < 5:
            time.sleep(0.1)
        if link.last_aux is None:
            raise SystemExit("no data from the board: is firmware/s4rec flashed, and the port free?")
        time.sleep(1.5); pump()
        a = link.last_aux
        print(f"board up: supply {a[5] / 1000:.2f} V, temperature {a[6] / 100:.1f} C, {link.bad} bad packets")
        if a[5] < 9000 and any(d > 0 for _, d, _ in steps):
            raise SystemExit("the 12 V supply is off")

        for kind, duty, secs in steps:
            link.cmd(f"run {duty}")
            print(f"== {kind} at {duty} % for {secs:.0f} s")
            t_ramp = time.time()
            while time.time() - t_ramp < 4.0 + (args.settle if kind == "rec" else 0):
                time.sleep(0.2); pump()
                if fault():
                    raise RuntimeError(fault())
            if kind == "warm":
                t1 = time.time()
                while time.time() - t1 < secs:
                    time.sleep(0.5); pump(); stream.drop()
                    if fault():
                        raise RuntimeError(fault())
                    a = link.last_aux
                    if int(time.time() - t1) % 30 == 0:
                        print(f"   warm {time.time() - t1:4.0f} s  {a[4] / 1000:.2f} A  {a[6] / 100:.1f} C", end="\r")
                print()
                continue

            fs = args.fs
            if len(fs_track) > 20:                              # the sensor's real rate, from the last ~10 s
                (ta, ia), (tb, ib) = fs_track[-min(len(fs_track), 200)], fs_track[-1]
                if tb > ta:
                    fs = int(round((ib - ia) / ((tb - ta) / 1000.0)))
            n = fs * WIN_S
            print(f"   sample rate {fs} Hz, {n} samples per 2 s window")
            stream.drop(); pump(); stream.drop()                # start from fresh samples
            over0 = link.last_aux[9] + link.last_aux[10]
            path = out / f"{args.cond}_D{duty}.bin"
            want, got, feats = int(secs // WIN_S), 0, []
            with open(path, "wb") as fb:
                t1 = time.time()
                while got < want and time.time() - t1 < secs + 30:
                    time.sleep(0.1); pump()
                    if fault():
                        raise RuntimeError(fault())
                    while True:
                        w = stream.window(n)
                        if w is None:
                            break
                        built = build_window(*w, n, fs)
                        if built is None:
                            continue
                        hdr, data, info = built
                        if info["overruns"] + info["dropped"] != over0:        # samples were lost: skip this window
                            over0 = info["overruns"] + info["dropped"]
                            print("   window skipped: the sensor buffer overran")
                            continue
                        f = pf.features(physical(hdr, data), hdr, pole_pairs=1)
                        fb.write(pack(hdr, data))
                        feats.append((hdr, f)); got += 1
                        rows.append({"cond": args.cond, "op": f"D{duty}", "w": got, "rpm": round(hdr.rpm, 1),
                                     "temp_c": round(hdr.temp_c, 2), "bus_v": round(hdr.aux, 3),
                                     **{k: f[k] for k in pf.FEATURES}})
                        if got % 5 == 0 or got == want:
                            print(f"   {got:3d}/{want}  {hdr.rpm:6.0f} rpm  rms {f['rms']:6.2f} m/s2  1x {f['a1x'] or 0:5.2f}  "
                                  f"{f['cur_mean']:.3f} A  {hdr.temp_c:.2f} C")
                        if got >= want:
                            break
            if feats:
                g = lambda k: np.array([f[k] if f[k] is not None else np.nan for _, f in feats])   # noqa: E731
                rpm = np.array([h.rpm for h, _ in feats])
                summary.append({"op": f"D{duty}", "windows": got, "rpm": [float(rpm.mean()), float(rpm.std())],
                                "rms": [float(g("rms").mean()), float(g("rms").std())],
                                "a1x": [float(np.nanmean(g("a1x"))), float(np.nanstd(g("a1x")))],
                                "cur_mean": [float(g("cur_mean").mean()), float(g("cur_mean").std())],
                                "temp_c": [feats[0][0].temp_c, feats[-1][0].temp_c], "file": path.name})
            if got < want:
                print(f"   only {got} of {want} windows recorded")
    except (RuntimeError, KeyboardInterrupt) as e:
        ok = False
        print("\nSTOPPED:", e if str(e) else "interrupted")
    finally:
        link.close()

    if len(fs_track) > 10:
        (t_a, i_a), (t_b, i_b) = fs_track[2], fs_track[-1]
        fs_meas = (i_b - i_a) / ((t_b - t_a) / 1000.0) if t_b > t_a else 0.0
    else:
        fs_meas = 0.0
    if rows:
        with open(csv_path, "w", newline="") as fc:
            wr = csv.DictWriter(fc, fieldnames=list(rows[0].keys()))
            wr.writeheader(); wr.writerows(rows)
    meta = {"cond": args.cond, "plan": args.plan, "fs_measured": round(fs_meas, 2),
            "gaps": stream.gaps, "bad_packets": link.bad, "completed": ok, "steps": summary,
            "hall_double_triggers_dropped": link.last_aux[11] if link.last_aux else None,
            "recorded_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    (out / f"session_{args.cond}.json").write_text(json.dumps(meta, indent=1))
    print(f"\nsample rate measured {fs_meas:.1f} Hz over the session; {stream.gaps} gaps, {link.bad} bad packets (a few at start-up are normal)")
    if link.last_aux:
        print(f"Hall double triggers dropped: {link.last_aux[11]}")
    for s in summary:
        print(f"  {s['op']}: {s['windows']} windows  {s['rpm'][0]:.0f} +/- {s['rpm'][1]:.0f} rpm  rms {s['rms'][0]:.2f} +/- {s['rms'][1]:.2f} m/s2  "
              f"1x {s['a1x'][0]:.2f} +/- {s['a1x'][1]:.2f}  {s['cur_mean'][0]:.3f} A  {s['temp_c'][0]:.1f} -> {s['temp_c'][1]:.1f} C")
    print("saved to", out)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
