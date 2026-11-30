#!/usr/bin/env python3
"""rmlive fill: when Joe sweeps a box with the eraser end, ask Claude what
goes there and draw it as real ink.

    fill.py [--once]

Listens to the streamer's GET /events. On a cue it posts progress to
POST /status (the viewer shows it next to the box), saves the page as PNGs,
runs `claude -p` with tools/fill-prompt.md, lays the answer out (text via
the Mac build of rmpen), checks that the box area hasn't changed in the
meantime, and draws with `rmpen draw` on the tablet.

Environment:
  RMLIVE_CLAUDE       claude command (default: claude)
  RMLIVE_FILL_MODEL   passed as --model if set
  RMLIVE_FILL_DIR     working directory for claude -p (default ~/.rmlive/fill).
                      Claude Code reads a CLAUDE.md there: notes for the day,
                      lecture code, etc. Each cue's images and answer are
                      kept in its cues/ subdirectory.
  RMLIVE_FILL_TIMEOUT seconds to wait for Claude (default 22)

HTTP goes through curl (see rmdocs.py for why).
"""
import json
import math
import os
import struct
import subprocess
import sys
import threading
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import rmdocs  # noqa: E402

URL = "http://10.11.99.1:8099"
W, H = 1620, 2160
PURPLE = bytes([124, 92, 255])
CLAUDE = os.environ.get("RMLIVE_CLAUDE", "claude")
MODEL = os.environ.get("RMLIVE_FILL_MODEL")
WORKDIR = os.path.expanduser(os.environ.get("RMLIVE_FILL_DIR", "~/.rmlive/fill"))
TIMEOUT = float(os.environ.get("RMLIVE_FILL_TIMEOUT", "22"))
PEN_HOST = os.environ.get("RMLIVE_PEN_HOST", "")  # Mac build of rmpen, for text layout
PEN_TABLET = "/home/root/rmpen"
PROMPT = os.path.join(HERE, "fill-prompt.md")
CHANGED_FRACTION = 0.004  # of box pixels; more than this and we don't draw


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def status(cue, state, text=""):
    body = json.dumps({"cue": cue, "state": state, "text": text})
    subprocess.run(["curl", "-s", "-m", "3", "-o", "/dev/null", "-d", body, URL + "/status"],
                   stdin=subprocess.DEVNULL)


# ---------- frames and images ----------

def frame():
    r = subprocess.run(["curl", "-sS", "-f", "-m", "10", URL + "/frame"], capture_output=True)
    if r.returncode != 0 or len(r.stdout) != W * H * 3:
        raise RuntimeError(f"couldn't fetch the frame: {r.stderr.decode().strip() or len(r.stdout)}")
    return bytearray(r.stdout)


def region(rgb, x, y, w, h):
    return b"".join(rgb[((y + r) * W + x) * 3:((y + r) * W + x + w) * 3] for r in range(h))


def changed(a, b):
    """Fraction of pixels that differ noticeably."""
    diff, step = 0, 3 * 1024
    for o in range(0, len(a), step):  # most blocks are identical: skip those fast
        ca, cb = a[o:o + step], b[o:o + step]
        if ca == cb:
            continue
        for i in range(0, len(ca) - 2, 3):
            if abs(ca[i] - cb[i]) + abs(ca[i + 1] - cb[i + 1]) + abs(ca[i + 2] - cb[i + 2]) > 60:
                diff += 1
    return diff / max(len(a) // 3, 1)


def settled_frame(box, limit=4.0):
    """The frame once the box area stops changing. Right after a sweep,
    xochitl shows the eraser's path as a wide translucent band that fades
    over a second or so; snapshotting before then shows Claude the band and
    makes the later change check fail."""
    bx, by, bw, bh = box
    m = 60  # the band is wider than the stroke and spills outside the box
    area = (max(bx - m, 0), max(by - m, 0))
    area += (min(bx + bw + m, W) - area[0], min(by + bh + m, H) - area[1])
    t0, prev = time.time(), None
    while True:
        rgb = frame()
        cur = region(rgb, *area)
        if prev is not None and (cur == prev or changed(prev, cur) < 0.0005):
            return rgb
        if time.time() - t0 > limit:
            log("box area still changing; going ahead")
            return rgb
        prev = cur
        time.sleep(0.25)


def inset(box, k=0.12):
    """The box's interior: what Joe would write in. The edges are where the
    eraser went."""
    bx, by, bw, bh = box
    dx, dy = max(int(bw * k), 20), max(int(bh * k), 20)
    return bx + dx, by + dy, max(bw - 2 * dx, 1), max(bh - 2 * dy, 1)


def outline(rgb, x, y, w, h, t=4):
    """Purple rectangle just outside (x, y, w, h), in place."""
    x0, y0, x1, y1 = max(x - t, 0), max(y - t, 0), min(x + w + t, W), min(y + h + t, H)
    for r in range(y0, y1):
        if r < y or r >= y + h:
            rgb[(r * W + x0) * 3:(r * W + x1) * 3] = PURPLE * (x1 - x0)
        else:
            for c0, c1 in ((x0, max(x, x0)), (min(x + w, x1), x1)):
                rgb[(r * W + c0) * 3:(r * W + c1) * 3] = PURPLE * (c1 - c0)


def png(path, rgb, w, h):
    raw = b"".join(b"\0" + bytes(rgb[r * w * 3:(r + 1) * w * 3]) for r in range(h))
    chunk = lambda kind, data: (struct.pack(">I", len(data)) + kind + data
                                + struct.pack(">I", zlib.crc32(kind + data)))
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 3)) + chunk(b"IEND", b""))


def current_doc():
    """Path of the most recently modified document: very likely the open one."""
    try:
        newest = rmdocs.ssh(f"cd {rmdocs.DATA} && ls -t */*.rm 2>/dev/null | head -n 1", timeout=8).strip()
        metas, _ = rmdocs.snapshot(opts=())
        return rmdocs.tablet_paths(metas).get(newest.split("/")[0]) or "unknown"
    except Exception as e:  # context only; never worth failing a cue over
        log(f"current doc: {e}")
        return "unknown"


# ---------- Claude ----------

def ask_claude(cue_dir, ctx):
    prompt = open(PROMPT).read()
    for k, v in ctx.items():
        prompt = prompt.replace("{" + k + "}", str(v))
    cmd = [CLAUDE, "-p", prompt, "--output-format", "json",
           "--allowedTools", "Read", "Bash(python3:*)", "Bash(java:*)", "Bash(javac:*)", "Bash(jshell:*)"]
    if MODEL:
        cmd += ["--model", MODEL]
    try:
        r = subprocess.run(cmd, cwd=WORKDIR, capture_output=True, text=True, timeout=TIMEOUT,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, "ran out of time"
    except FileNotFoundError:
        return None, f"no '{CLAUDE}' command"
    with open(os.path.join(cue_dir, "claude.json"), "w") as f:
        f.write(r.stdout + ("\n--- stderr\n" + r.stderr if r.stderr else ""))
    try:
        out = json.loads(r.stdout)
    except ValueError:
        return None, (r.stderr.strip() or "claude failed")[:80]
    if out.get("is_error"):
        return None, str(out.get("result", "claude error"))[:80]
    try:
        text = out["result"]
        answer = json.loads(text[text.index("{"):text.rindex("}") + 1])
        if not isinstance(answer.get("items"), list):
            raise ValueError("no items")
        return answer, None
    except Exception as e:
        return None, f"unreadable answer ({e})"


# ---------- layout ----------

def text_strokes(x, y, size, s):
    r = subprocess.run([PEN_HOST, "layout", "--size", str(size), str(x), str(y), s],
                       capture_output=True, text=True, check=True)
    return [[tuple(map(float, p.split(","))) for p in line.split()] for line in r.stdout.splitlines() if line]


def ellipse(x, y, w, h):
    cx, cy, rx, ry = x + w / 2, y + h / 2, w / 2, h / 2
    return [[(cx + rx * math.cos(a * math.pi / 18), cy + ry * math.sin(a * math.pi / 18)) for a in range(37)]]


def arrow(pts):
    (x0, y0), (x1, y1) = pts[-2], pts[-1]
    a, L = math.atan2(y1 - y0, x1 - x0), min(18.0, max(8.0, math.dist((x0, y0), (x1, y1)) / 3))
    head = [(x1 - L * math.cos(a - s), y1 - L * math.sin(a - s)) for s in (0.45, -0.45)]
    return [pts, [head[0], (x1, y1), head[1]]]


def item_strokes(it):
    t = it.get("t")
    num = lambda k, d=0: float(it.get(k, d))
    if t == "text":
        return text_strokes(num("x"), num("y"), max(num("size", 28), 12), str(it.get("s", "")))
    if t == "rect":
        x, y, w, h = num("x"), num("y"), num("w"), num("h")
        return [[(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)]]
    if t == "ellipse":
        return ellipse(num("x"), num("y"), num("w"), num("h"))
    pts = [tuple(map(float, p)) for p in it.get("pts") or [it.get("from"), it.get("to")] if p]
    if len(pts) < 2:
        return []
    return arrow(pts) if t == "arrow" else [pts]


def layout(answer, box):
    bx, by, bw, bh = box
    local, page = [], []
    for it in answer["items"]:
        try:
            (page if it.get("page") else local).extend(item_strokes(it))
        except Exception as e:
            log(f"skipping item {it}: {e}")
    if local:
        xs = [p[0] for s in local for p in s]
        ys = [p[1] for s in local for p in s]
        ox, oy = min(0.0, min(xs)), min(0.0, min(ys))
        ext_w, ext_h = max(xs) - ox, max(ys) - oy
        k = min(1.0, bw / max(ext_w, 1), bh / max(ext_h, 1))
        local = [[(bx + (x - ox) * k, by + (y - oy) * k) for x, y in s] for s in local]
    clamp = lambda s: [(min(max(x, 0), W - 1), min(max(y, 0), H - 1)) for x, y in s]
    return [clamp(s) for s in local + page if len(s) >= 2]


# ---------- one cue ----------

busy = threading.Lock()


def handle(cue):
    cid, box = cue["id"], [int(v) for v in cue["box"]]
    bx, by, bw, bh = box
    t0 = time.time()
    status(cid, "thinking")
    cue_dir = os.path.join(WORKDIR, "cues", time.strftime("%Y%m%d-%H%M%S") + f"-{cid}")
    os.makedirs(cue_dir, exist_ok=True)
    doc = {}
    th = threading.Thread(target=lambda: doc.setdefault("path", current_doc()))
    th.start()

    rgb = settled_frame(box)
    log(f"cue {cid}: page settled after {time.time() - t0:.1f}s")
    inner = inset(box)
    before = region(rgb, *inner)
    m = max(150, bw // 2, bh // 2)
    zx, zy = max(bx - m, 0), max(by - m, 0)
    zw, zh = min(bx + bw + m, W) - zx, min(by + bh + m, H) - zy
    outline(rgb, bx, by, bw, bh)
    page_png, zoom_png = os.path.join(cue_dir, "page.png"), os.path.join(cue_dir, "zoom.png")
    png(page_png, rgb, W, H)
    png(zoom_png, region(rgb, zx, zy, zw, zh), zw, zh)
    th.join()
    log(f"cue {cid}: box {box} in {doc['path']}")

    answer, err = ask_claude(cue_dir, {"doc": doc["path"], "page_png": page_png, "zoom_png": zoom_png,
                                       "zoom_origin": f"({zx}, {zy})", "bx": bx, "by": by, "bw": bw, "bh": bh})
    if answer is None:
        log(f"cue {cid}: {err}; IDK")
        answer = {"say": err, "items": [{"t": "text", "x": 10, "y": 10, "size": 32, "s": "IDK, Joe"}]}
    log(f"cue {cid}: answer after {time.time() - t0:.1f}s: {json.dumps(answer)[:300]}")

    strokes = layout(answer, box)
    if changed(before, region(frame(), *inner)) > CHANGED_FRACTION:
        log(f"cue {cid}: box area changed; not drawing")
        return status(cid, "error", "page changed, didn't draw")

    status(cid, "drawing", answer.get("say", ""))
    data = "\n".join(" ".join(f"{x:.1f},{y:.1f}" for x, y in s) for s in strokes) + "\n"
    r = subprocess.run(["ssh", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR", rmdocs.HOST,
                        f"{PEN_TABLET} draw"], input=data, text=True, capture_output=True)
    if r.returncode == 3:
        log(f"cue {cid}: stopped, pen near the screen")
        return status(cid, "error", "stopped: your pen came near")
    if r.returncode != 0:
        raise RuntimeError(f"rmpen: {r.stderr.strip()}")
    log(f"cue {cid}: drew {len(strokes)} strokes, {time.time() - t0:.1f}s total")
    status(cid, "done", answer.get("say", ""))


def run_cue(cue):
    try:
        handle(cue)
    except Exception as e:
        log(f"cue {cue.get('id')}: {e}")
        status(cue.get("id"), "error", str(e)[:80])
    finally:
        busy.release()


def main(argv):
    if not os.path.exists(PEN_HOST):
        sys.exit("RMLIVE_PEN_HOST must point at a Mac build of rmpen; use ./run fill")
    os.makedirs(WORKDIR, exist_ok=True)
    log(f"waiting for eraser boxes (claude: {CLAUDE}, workdir {WORKDIR})")
    while True:
        p = subprocess.Popen(["curl", "-sN", URL + "/events"], stdout=subprocess.PIPE, text=True,
                             stdin=subprocess.DEVNULL)
        for line in p.stdout:
            if not line.startswith("data: "):
                continue
            ev = json.loads(line[6:])
            if ev.get("k") != "cue":
                continue
            if not busy.acquire(blocking=False):
                status(ev["id"], "error", "still busy with the last box")
                continue
            t = threading.Thread(target=run_cue, args=(ev,))
            t.start()
            if "--once" in argv:
                t.join()
                return
        p.wait()
        log("event stream ended (streamer restarted or cable out?); reconnecting")
        time.sleep(2)


if __name__ == "__main__":
    main(sys.argv[1:])
