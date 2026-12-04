"""
Add the live rig (source S4: the 775 motor on the bench) to the model, from recordings made with
tools/record_s4.py. S1-S3 entries are left untouched.

    python training/build_s4.py            # healthy + fault recordings named below
    python training/build_s4.py --slices runs/s4_slices    # also write replay slices for tools/virtual_node.py

Writes S4 into bridge/model/{baselines,signatures,manifest}.json and site/data/manifest.json, and
reports how the gate does on every recording. The recordings themselves stay local (recordings/ is not
committed).
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "common"))
sys.path.insert(0, str(ROOT / "training"))
from gate import Gate, GATE_FEATS  # noqa: E402
from build_dataset import trimmed_stats  # noqa: E402

REC = ROOT / "recordings" / "S4"
MODEL = ROOT / "bridge" / "model"
SITE = ROOT / "site" / "data"

# recording folder -> (condition code, which ops to take from it, session); folders that do not exist are skipped.
# A session is one state of the rig: its faults are scored against the healthy baseline recorded in the same
# session (signatures are ratios to healthy, and those carry over between rig states), while the gate uses the
# healthy baseline of the newest session, i.e. the rig as it is now.
RECORDINGS = {
    "table_baseline2": ("OK", None, "s2"),
    "table_unbalance1": ("UB", None, "s2"),
    "table_friction_D30": ("FR", None, "s2"),
    "table_friction_D55": ("FR", None, "s2"),
    "table_baseline3": ("OK", None, "s3"),
    "table_loose1": ("LS", None, "s3"),
    "table_unbalance2": ("UB", None, "s3"),
    "table_friction2_D30": ("FR", None, "s3"),
    "table_friction2_D55": ("FR", None, "s3"),
}
COND_OF = {"healthy": "OK", "unbalance": "UB", "friction": "FR", "looseness": "LS"}

S4 = {
    "name": "MOTOR-01 live rig (775 brushed DC motor)",
    "motor": "775 brushed DC motor, 12 V, five-segment commutator, driven by a BTS7960; a small magnet on the shaft for the speed sensor",
    "sensors": "ADXL345 three-axis accelerometer on the motor can (3 kHz), INA219 supply current, DS18B20 can temperature, Hall speed sensor",
    "fs": 3049, "pole_pairs": 1, "channels": ["ax", "ay", "az", "cur"], "vib_unit": "m/s2",
    "conds": {"OK": "healthy",
              "UB": "unbalance: extra magnet stacked on the shaft magnet",
              "FR": "friction: wooden stick pressed lightly on the shaft",
              "LS": "loose mount: base board resting on two sponges, free to rock"},
    "truth": {"OK": "healthy", "UB": "unbalance", "FR": "mechanical_rub", "LS": "looseness"},
    "ops": {"D30": {"rpm": 1607, "duty": 30, "desc": "30 % drive (~1600 rpm)"},
            "D55": {"rpm": 3164, "duty": 55, "desc": "55 % drive (~3160 rpm)"},
            "D80": {"rpm": 4766, "duty": 80, "desc": "80 % drive (~4770 rpm)"}},
    "default_op": "D55",
    "healthy": "OK",
    "causes": ["healthy", "unbalance", "mechanical_rub", "looseness", "bearing_or_brush_wear", "misalignment",
               "electrical_overload", "sensor_mounting", "unknown"],
    "live": True,
    "files": {},
}
# temperature depends on the room and on how long the motor has run, so it is evidence, not a model feature
SIG_FEATS = ["rms", "crest", "kurt", "b0", "b1", "b2", "b3", "a1x", "a2x", "cur_rms"]


def load() -> pd.DataFrame:
    frames = []
    for folder, (code, ops, session) in RECORDINGS.items():
        p = REC / folder / "windows.csv"
        if not p.exists():
            print(f"  (missing {p.relative_to(ROOT)}, skipped)")
            continue
        d = pd.read_csv(p).rename(columns={"temp_c": "temp"})
        d["cond"] = d["cond"].map(lambda c: COND_OF.get(c, c))
        assert set(d["cond"]) == {code}, (folder, set(d["cond"]))
        d["folder"] = folder
        d["session"] = session
        frames.append(d if ops is None else d[d.op.isin(ops)])
    return pd.concat(frames, ignore_index=True)


def model(win: pd.DataFrame):
    feats = list(GATE_FEATS) + ["peak", "x_rms", "y_rms", "z_rms", "a1x", "a2x", "app", "fdom", "cur_mean", "rpm"]
    h = win[win.cond == "OK"]
    by_session = {sess: {op: {f: trimmed_stats(g[f]) for f in feats if f in g and g[f].notna().sum() >= 3}
                         for op, g in hs.groupby("op")} for sess, hs in h.groupby("session")}
    gate_session = sorted(by_session)[-1]
    base = by_session[gate_session]
    print(f"gate baseline: session {gate_session} ({', '.join(sorted(h[h.session == gate_session].folder.unique()))})")
    per = {}                       # cond -> op -> feature -> [ratio in each session]
    for (cond, op, sess), g in win.groupby(["cond", "op", "session"]):
        if cond == "OK" and sess != gate_session:
            continue
        b = by_session.get(sess, {}).get(op, {})
        if not b:
            print(f"  ({cond} {op} in session {sess} has no healthy baseline at that op - skipped)")
            continue
        for f in SIG_FEATS:
            if f in b and g[f].notna().any() and b[f]["mu"] not in (0, None):
                per.setdefault(cond, {}).setdefault(op, {}).setdefault(f, []).append(float(g[f].median() / b[f]["mu"]))
    # the library keeps the median over sessions; the range shows how much a fingerprint moved between rig states
    sig = {c: {op: {f: round(float(pd.Series(v).median()), 3) for f, v in fs.items()} for op, fs in ops.items()}
           for c, ops in per.items()}
    rng = {c: {op: {f: [round(min(v), 3), round(max(v), 3), len(v)] for f, v in fs.items()} for op, fs in ops.items()}
           for c, ops in per.items()}
    return base, sig, rng


def gate_eval(win, base):
    print("\n| cond | op | windows | first fire (window) | top flagged |")
    print("|---|---|---|---|---|")
    for (cond, op, folder), g in win.groupby(["cond", "op", "folder"]):
        gate = Gate({"S4": base}); fire, flags = None, {}
        for i, (_, r) in enumerate(g.iterrows()):
            o = gate.update("S4", op, {f: r[f] for f in GATE_FEATS if f in r})
            for f in o["flagged"]:
                flags[f] = flags.get(f, 0) + 1
            if o["fire"] and fire is None:
                fire = i
        top = ", ".join(f"{k}({v})" for k, v in sorted(flags.items(), key=lambda kv: -kv[1])[:4])
        print(f"| {cond} | {op} | {len(g)} | {'-' if fire is None else fire} | {top} |")


def merge(path: Path, key: str, value):
    d = json.loads(path.read_text())
    if key == "sources":
        d["sources"]["S4"] = value
    else:
        d[key] = value
    path.write_text(json.dumps(d, indent=1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slices", help="also copy the recordings as replay slices into <dir>/S4/<cond>_<op>.bin")
    a = ap.parse_args()
    win = load()
    base, sig, rng = model(win)
    merge(MODEL / "baselines.json", "S4", base)
    merge(MODEL / "signatures.json", "S4", sig)
    merge(MODEL / "signatures.json", "S4:range", rng)
    merge(MODEL / "manifest.json", "sources", S4)
    merge(SITE / "manifest.json", "sources", S4)
    print("S4 written: ops", sorted(base), "| signatures", {c: sorted(o) for c, o in sig.items()})
    gate_eval(win, base)
    if a.slices:
        out = Path(a.slices) / "S4"
        out.mkdir(parents=True, exist_ok=True)
        for folder, (code, _, _) in RECORDINGS.items():
            for f in (REC / folder).glob("*_D*.bin"):
                op = f.stem.split("_")[-1]
                shutil.copy(f, out / f"{code}_{op}.bin")
        print("replay slices in", out)


if __name__ == "__main__":
    main()
