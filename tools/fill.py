#!/usr/bin/env python3
"""rmlive fill: when Joe sweeps a box with the eraser end, ask Claude what
goes there and draw it as real ink.

    fill.py            Claude Code runs in this terminal, one session for the
                       whole run; you can watch it and type to it between cues
    fill.py --oneshot  a fresh `claude -p` per cue instead (log on stdout)

Listens to the streamer's GET /events. On a cue it posts progress to
POST /status (the viewer shows it next to the box), saves the page as PNGs,
sends Claude a one-line cue message (system prompt: tools/fill-prompt.md),
waits for the answer JSON Claude writes to the cue's answer.json, lays it out
(text via the Mac build of rmpen), checks that the box area hasn't changed in
the meantime, and draws with `rmpen draw` on the tablet.

In session mode Claude Code runs on a pseudo-terminal that this script
relays to your terminal (no tmux on this Mac); cue messages are pasted into
it as if typed. The fill log goes to fill.log in the working directory.

Environment:
  RMLIVE_CLAUDE       claude command (default: claude)
  RMLIVE_FILL_MODEL   passed as --model if set
  RMLIVE_FILL_DIR     Claude's working directory (default ~/.rmlive/fill).
                      Claude Code reads a CLAUDE.md there: notes for the day,
                      lecture code, etc. Each cue's images and answer are
                      kept in its cues/ subdirectory.
  RMLIVE_FILL_TIMEOUT seconds to wait for Claude's answer (default 22)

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


LOG = None  # file in session mode, where stdout belongs to Claude's TUI


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()
    else:
        print(line, flush=True)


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


def region(rgb, x, y, w, h, iw=W):
    return b"".join(rgb[((y + r) * iw + x) * 3:((y + r) * iw + x + w) * 3] for r in range(h))


# ---------- Joe's view ----------
# The viewer can turn the page (clockwise, in degrees) to match how Joe holds
# the tablet; the cue says by how much. Claude sees and answers in that view,
# so its text comes out upright for Joe; we map back to the frame to draw.

def view_size(rot):
    return (H, W) if rot in (90, 270) else (W, H)


def to_view(x, y, rot):
    return {90: (H - y, x), 180: (W - x, H - y), 270: (y, W - x)}.get(rot, (x, y))


def from_view(u, v, rot):
    return {90: (v, H - u), 180: (W - u, H - v), 270: (W - v, u)}.get(rot, (u, v))


def view_box(box, rot):
    bx, by, bw, bh = box
    pts = [to_view(x, y, rot) for x in (bx, bx + bw) for y in (by, by + bh)]
    us, vs = [p[0] for p in pts], [p[1] for p in pts]
    return [min(us), min(vs), max(us) - min(us), max(vs) - min(vs)]


def rotate(rgb, rot):
    """The frame turned clockwise by rot, as Joe sees it."""
    if rot == 180:
        rev, out = rgb[::-1], bytearray(len(rgb))
        out[0::3], out[1::3], out[2::3] = rev[2::3], rev[1::3], rev[0::3]
        return out
    if rot not in (90, 270):
        return rgb
    out, row = bytearray(len(rgb)), bytearray(H * 3)
    for v in range(W):  # each view row is a frame column
        x = v if rot == 90 else W - 1 - v
        step = -1 if rot == 90 else 1
        for c in range(3):
            row[c::3] = rgb[x * 3 + c::W * 3][::step]
        out[v * H * 3:(v + 1) * H * 3] = row
    return out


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


def toast(rgb):
    """xochitl's black toast bar along an edge, e.g. "Copied to clipboard. Tap
    any page with Marker to paste." While that one is up, every injected
    pen-down pastes the clipboard, so we don't draw."""
    dark = lambda x, y: sum(rgb[(y * W + x) * 3:(y * W + x) * 3 + 3]) < 120
    def band(pts):
        pts = list(pts)
        return sum(dark(x, y) for x, y in pts) / len(pts) > 0.6
    for d in (20, 40):
        if (band((d, y) for y in range(0, H, 8)) or band((W - 1 - d, y) for y in range(0, H, 8))
                or band((x, d) for x in range(0, W, 8)) or band((x, H - 1 - d) for x in range(0, W, 8))):
            return True
    return False


def inset(box, k=0.12):
    """The box's interior: what Joe would write in. The edges are where the
    eraser went."""
    bx, by, bw, bh = box
    dx, dy = max(int(bw * k), 20), max(int(bh * k), 20)
    return bx + dx, by + dy, max(bw - 2 * dx, 1), max(bh - 2 * dy, 1)


def outline(rgb, x, y, w, h, iw, ih, t=4):
    """Purple rectangle just outside (x, y, w, h), in place."""
    x0, y0, x1, y1 = max(x - t, 0), max(y - t, 0), min(x + w + t, iw), min(y + h + t, ih)
    for r in range(y0, y1):
        if r < y or r >= y + h:
            rgb[(r * iw + x0) * 3:(r * iw + x1) * 3] = PURPLE * (x1 - x0)
        else:
            for c0, c1 in ((x0, max(x, x0)), (min(x + w, x1), x1)):
                rgb[(r * iw + c0) * 3:(r * iw + c1) * 3] = PURPLE * (c1 - c0)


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

def claude_args():
    a = ["--append-system-prompt-file", PROMPT, "--permission-mode", "acceptEdits",
         "--allowedTools", "Read", "Bash(python3:*)", "Bash(java:*)", "Bash(javac:*)", "Bash(jshell:*)"]
    return a + (["--model", MODEL] if MODEL else [])


def cue_message(cid, doc, box, size, page_png, zoom_png, zoom_origin, answer):
    bx, by, bw, bh = box
    return (f"Cue {cid} ({time.strftime('%H:%M')}): Joe swept a box. Document: {doc}. "
            f"Page {size[0]}x{size[1]} px as Joe sees it. "
            f"Box at page px x={bx}, y={by}, {bw}x{bh}. Page image: {page_png} . "
            f"Zoom image: {zoom_png} (its top-left is page px {zoom_origin}). "
            f"Write your answer JSON to {answer} .")


def read_answer(path):
    try:
        with open(path) as f:
            a = json.load(f)
    except (OSError, ValueError):  # not there yet, or mid-write
        return None
    return a if isinstance(a, dict) and isinstance(a.get("items"), list) else None


def ask_oneshot(msg, answer_path, cue_dir):
    cmd = [CLAUDE, "-p", msg, "--output-format", "json", *claude_args()]
    try:
        r = subprocess.run(cmd, cwd=WORKDIR, capture_output=True, text=True, timeout=TIMEOUT,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, "ran out of time"
    except FileNotFoundError:
        return None, f"no '{CLAUDE}' command"
    with open(os.path.join(cue_dir, "claude.json"), "w") as f:
        f.write(r.stdout + ("\n--- stderr\n" + r.stderr if r.stderr else ""))
    answer = read_answer(answer_path)
    if answer:
        return answer, None
    try:
        out = json.loads(r.stdout)
        if out.get("is_error"):
            return None, str(out.get("result", "claude error"))[:80]
    except ValueError:
        return None, (r.stderr.strip() or "claude failed")[:80]
    return None, "no answer written"


class Session:
    """Claude Code on a pseudo-terminal, relayed to ours; cues are pasted in."""

    def __init__(self):
        self.fd = None
        self.lock = threading.Lock()  # one writer at a time: Joe's keys or a paste
        self.started = time.time()

    def write(self, data):
        with self.lock:
            while data:
                data = data[os.write(self.fd, data):]

    def ask(self, msg, answer_path, cue_dir):
        time.sleep(max(0.0, self.started + 4 - time.time()))  # let it boot
        # bracketed paste, so the TUI takes it as one block; then Enter
        self.write(b"\x1b[200~" + msg.encode() + b"\x1b[201~")
        time.sleep(0.2)
        self.write(b"\r")
        deadline = time.time() + TIMEOUT
        while time.time() < deadline:
            answer = read_answer(answer_path)
            if answer:
                return answer, None
            time.sleep(0.15)
        self.write(b"\x1b")  # Esc: stop it working on a cue we've given up on
        return None, "ran out of time"


SESSION = Session()
ASK = SESSION.ask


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


def layout(answer, box, rot):
    """Strokes in frame px. box and the answer are in Joe's view (turned by rot)."""
    bx, by, bw, bh = box
    vw, vh = view_size(rot)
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
    clamp = lambda s: [from_view(min(max(x, 0), vw - 1), min(max(y, 0), vh - 1), rot) for x, y in s]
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
    rot = int(cue.get("rot", 0))
    img, (vw, vh), vbox = rotate(rgb, rot), view_size(rot), view_box(box, rot)
    vx, vy, vbw, vbh = vbox
    m = max(150, vbw // 2, vbh // 2)
    zx, zy = max(vx - m, 0), max(vy - m, 0)
    zw, zh = min(vx + vbw + m, vw) - zx, min(vy + vbh + m, vh) - zy
    outline(img, vx, vy, vbw, vbh, vw, vh)
    page_png, zoom_png = os.path.join(cue_dir, "page.png"), os.path.join(cue_dir, "zoom.png")
    png(page_png, img, vw, vh)
    png(zoom_png, region(img, zx, zy, zw, zh, vw), zw, zh)
    th.join()
    log(f"cue {cid}: box {box} (view {vbox}, turned {rot}) in {doc['path']}")

    answer_path = os.path.join(cue_dir, "answer.json")
    msg = cue_message(cid, doc["path"], vbox, (vw, vh), page_png, zoom_png, f"({zx}, {zy})", answer_path)
    answer, err = ASK(msg, answer_path, cue_dir)
    if answer is None:
        log(f"cue {cid}: {err}; IDK")
        answer = {"say": err, "items": [{"t": "text", "x": 10, "y": 10, "size": 32, "s": "IDK, Joe"}]}
    log(f"cue {cid}: answer after {time.time() - t0:.1f}s: {json.dumps(answer)[:300]}")

    strokes = layout(answer, vbox, rot)
    now = frame()
    if changed(before, region(now, *inner)) > CHANGED_FRACTION:
        log(f"cue {cid}: box area changed; not drawing")
        return status(cid, "error", "page changed, didn't draw")
    if toast(now):
        log(f"cue {cid}: toast bar up (clipboard armed?); not drawing")
        return status(cid, "error", "clear the clipboard first")

    status(cid, "drawing", answer.get("say", ""))
    data = "\n".join(" ".join(f"{x:.1f},{y:.1f}" for x, y in s) for s in strokes) + "\n"
    est = subprocess.run([PEN_HOST, "estimate"], input=data, capture_output=True, text=True).stdout.strip()
    log(f"cue {cid}: drawing {len(strokes)} strokes, estimated {est}")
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


def listen(once=False):
    while True:
        p = subprocess.Popen(["curl", "-sN", URL + "/events"], stdout=subprocess.PIPE, text=True,
                             stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
            if once:
                t.join()
                return
        p.wait()
        log("event stream ended (streamer restarted or cable out?); reconnecting")
        time.sleep(2)


def run_session():
    """Relay Claude Code's TUI between a pty and this terminal; listen for
    cues in the background. Returns when Claude exits."""
    import fcntl
    import pty
    import select
    import signal
    import termios
    import tty

    size = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8)
    pid, fd = pty.fork()
    if pid == 0:
        try:
            fcntl.ioctl(0, termios.TIOCSWINSZ, size)
            os.chdir(WORKDIR)
            os.execvp(CLAUDE, [CLAUDE, "-n", "rmlive fill", *claude_args()])
        finally:
            os._exit(127)
    SESSION.fd = fd

    def winch(*_):
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))
        except OSError:
            pass

    signal.signal(signal.SIGWINCH, winch)
    threading.Thread(target=listen, daemon=True).start()
    old = termios.tcgetattr(0)
    tty.setraw(0)
    try:
        while True:
            r, _, _ = select.select([0, fd], [], [])
            if fd in r:
                try:
                    data = os.read(fd, 65536)
                except OSError:  # child exited
                    break
                if not data:
                    break
                while data:
                    data = data[os.write(1, data):]
            if 0 in r:
                data = os.read(0, 4096)
                if not data:
                    break
                SESSION.write(data)
    finally:
        termios.tcsetattr(0, termios.TCSAFLUSH, old)
        os.waitpid(pid, 0)


def main(argv):
    global ASK, LOG
    if not os.path.exists(PEN_HOST):
        sys.exit("RMLIVE_PEN_HOST must point at a Mac build of rmpen; use ./run fill")
    os.makedirs(WORKDIR, exist_ok=True)
    if "--oneshot" in argv:
        ASK = ask_oneshot
        log(f"waiting for eraser boxes (claude -p each time; workdir {WORKDIR})")
        return listen(once="--once" in argv)
    log_path = os.path.join(WORKDIR, "fill.log")
    LOG = open(log_path, "a")
    log(f"session start (workdir {WORKDIR})")
    print(f"rmlive fill: Claude session for eraser boxes; fill log: {log_path}\r", flush=True)
    time.sleep(1)
    run_session()
    log("session ended")


if __name__ == "__main__":
    main(sys.argv[1:])
