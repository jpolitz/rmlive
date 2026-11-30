//! Pen-injection spike: inspect, record, replay, and draw on the marker
//! digitizer (/dev/input/event2). Writing input_events to an evdev node makes
//! the kernel deliver them to every reader, xochitl included, as if the pen
//! had produced them. No grab; the real pen keeps working. Ink comes out in
//! whatever pen/color is selected in xochitl.
//!
//!   pen info                    axis ranges
//!   pen record [secs]           print events as "t_ms type code value" (default 10 s)
//!   pen play                    stdin "dt_ms type code value" lines → device
//!   pen draw                    stdin strokes, one per line: "x,y x,y ..." in screen px
//!   pen text [opts] X Y TEXT    handwrite TEXT, cap top-left at screen px (X, Y)
//!   pen svg  [opts] X Y TEXT    same layout as an SVG of the screen, on stdout (no device)
//!   pen estimate                stdin strokes as for `draw`: seconds drawing would take (no device)
//!   pen layout [opts] X Y TEXT  same layout as `draw` input lines, on stdout (no device)
//!
//! text/svg options: --size PX (cap height, default 40), --rot 0|90|180|270
//! (direction the text runs, clockwise from left-to-right). `\n` in TEXT
//! starts a new line.
//!
//! Screen px are the portrait frame rmlive streams (1620×2160, origin top-left).
//! Drawing stops if the real pen comes near the screen: it reports tilt
//! constantly, which injected events never do. Exit status 3 then.
//! Every writing command ends with pen-up (touch off, tool off, SYN), also on
//! Ctrl-C and on bad input, so a broken script can't leave the pen "down".

mod font;

use std::fs::{File, OpenOptions};
use std::io::{self, BufRead, Read, Write};
use std::os::fd::AsRawFd;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

const DEV: &str = "/dev/input/event2";
const EV_SYN: u16 = 0;
const EV_KEY: u16 = 1;
const EV_ABS: u16 = 3;
const ABS_X: u16 = 0;
const ABS_Y: u16 = 1;
const ABS_PRESSURE: u16 = 0x18;
const ABS_DISTANCE: u16 = 0x19;
const ABS_TILT_X: u16 = 0x1a;
const ABS_TILT_Y: u16 = 0x1b;
const BTN_TOOL_PEN: u16 = 0x140;
const BTN_TOUCH: u16 = 0x14a;

const SCREEN_W: f32 = 1620.0;
const SCREEN_H: f32 = 2160.0;
/// Pen samples: one every 2 ms, at most this many digitizer units apart
/// (the real pen runs ~550 Hz and moves ~10 units/sample when writing).
/// Defaults tuned Nov 2026 by drawing the same line at several speeds:
/// these drew ~2.7x faster than step 18 / settle 5 / ease 120 at min 0.15,
/// with no visible loss.
const SAMPLE_MS: f64 = 2.0;
const MAX_STEP: f32 = 30.0; // default; see Tuning
const PRESSURE: i32 = 800;
/// In the air between strokes: faster, then hold still a few samples.
const HOVER_STEP: f32 = 200.0;
const SETTLE_SAMPLES: usize = 2;
/// Ink: slow down within this many units of either end; pressure ramps
/// over this many samples.
const EASE_LEN: f32 = 70.0;
const PRESSURE_RAMP: usize = 8;

/// Speed knobs, overridable by env for tuning on the tablet without a
/// rebuild: RMPEN_STEP, RMPEN_HOVER_STEP, RMPEN_SETTLE, RMPEN_EASE_LEN,
/// RMPEN_EASE_MIN (slowest speed near ends/corners, fraction of full).
#[derive(Clone, Copy)]
struct Tuning {
    step: f32,
    hover_step: f32,
    settle: usize,
    ease_len: f32,
    ease_min: f32,
}

fn tuning() -> Tuning {
    static T: std::sync::OnceLock<Tuning> = std::sync::OnceLock::new();
    *T.get_or_init(|| {
        let env = |k: &str, d: f32| std::env::var(k).ok().and_then(|v| v.parse().ok()).unwrap_or(d);
        Tuning {
            step: env("RMPEN_STEP", MAX_STEP),
            hover_step: env("RMPEN_HOVER_STEP", HOVER_STEP),
            settle: env("RMPEN_SETTLE", SETTLE_SAMPLES as f32) as usize,
            ease_len: env("RMPEN_EASE_LEN", EASE_LEN),
            ease_min: env("RMPEN_EASE_MIN", 0.4),
        }
    })
}

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn on_signal(_: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

type Stroke = Vec<(f32, f32)>;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let r = match args.first().map(String::as_str) {
        Some("info") => info(),
        Some("record") => record(args.get(1).and_then(|s| s.parse().ok()).unwrap_or(10.0)),
        Some("play") => with_pen(|pen| play_lines(pen)),
        Some("draw") => read_strokes().and_then(|s| with_pen(|pen| pen.strokes(&s))),
        Some("text") => text_strokes(&args[1..]).and_then(|s| with_pen(|pen| pen.strokes(&s))),
        Some("estimate") => read_strokes().map(|s| println!("{:.1} s", estimate(&s))),
        Some("svg") => text_strokes(&args[1..]).map(|s| print!("{}", svg(&s))),
        Some("layout") => text_strokes(&args[1..]).map(|s| {
            for st in s {
                let pts: Vec<String> = st.iter().map(|(x, y)| format!("{x:.1},{y:.1}")).collect();
                println!("{}", pts.join(" "));
            }
        }),
        _ => {
            eprintln!("usage: pen info | record [secs] | play | draw | text|svg [--size PX] [--rot DEG] X Y TEXT");
            std::process::exit(2);
        }
    };
    if let Err(e) = r {
        eprintln!("pen: {e}");
        std::process::exit(if e.kind() == io::ErrorKind::ResourceBusy { 3 } else { 1 });
    }
}

fn bad(msg: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, msg.into())
}

/// EVIOCGABS: (min, max) of an axis.
fn abs_range(f: &File, abs: u16) -> io::Result<(i32, i32)> {
    let mut ai = [0i32; 6]; // value min max fuzz flat res
    let req = 0x8018_4540u64 + abs as u64; // _IOR('E', 0x40 + abs, input_absinfo)
    if unsafe { libc::ioctl(f.as_raw_fd(), req as _, ai.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok((ai[1], ai[2]))
}

fn info() -> io::Result<()> {
    let f = File::open(DEV)?;
    for abs in 0..0x40u16 {
        if let Ok((min, max)) = abs_range(&f, abs) {
            if min != 0 || max != 0 {
                println!("abs 0x{abs:02x}: min {min} max {max}");
            }
        }
    }
    Ok(())
}

fn record(secs: f64) -> io::Result<()> {
    let mut f = File::open(DEV)?;
    let fd = f.as_raw_fd();
    let start = Instant::now();
    let end = start + Duration::from_secs_f64(secs);
    let mut ev = [0u8; 24];
    let out = io::stdout();
    let mut out = out.lock();
    loop {
        let left = end.saturating_duration_since(Instant::now());
        if left.is_zero() {
            break;
        }
        let mut pfd = libc::pollfd { fd, events: libc::POLLIN, revents: 0 };
        let ms = left.as_millis().min(i32::MAX as u128) as i32;
        if unsafe { libc::poll(&mut pfd, 1, ms) } <= 0 {
            continue;
        }
        f.read_exact(&mut ev)?;
        let ty = u16::from_le_bytes([ev[16], ev[17]]);
        let code = u16::from_le_bytes([ev[18], ev[19]]);
        let value = i32::from_le_bytes(ev[20..24].try_into().unwrap());
        writeln!(out, "{:.1} {ty} {code} {value}", start.elapsed().as_secs_f64() * 1000.0)?;
    }
    Ok(())
}

// ---------- writing ----------

struct Pen {
    f: File,
    max_x: f32,
    max_y: f32,
}

impl Pen {
    fn emit(&mut self, ty: u16, code: u16, value: i32) -> io::Result<()> {
        let mut ev = [0u8; 24]; // kernel stamps the time itself
        ev[16..18].copy_from_slice(&ty.to_le_bytes());
        ev[18..20].copy_from_slice(&code.to_le_bytes());
        ev[20..24].copy_from_slice(&value.to_le_bytes());
        self.f.write_all(&ev)
    }

    fn syn(&mut self) -> io::Result<()> {
        self.emit(EV_SYN, 0, 0)
    }

    fn check_stop(&mut self) -> io::Result<()> {
        if STOP.load(Ordering::SeqCst) {
            return Err(io::Error::new(io::ErrorKind::Interrupted, "stopped"));
        }
        // Drain what the device reported since; the fd is non-blocking.
        let mut ev = [0u8; 24 * 64];
        while let Ok(n) = self.f.read(&mut ev) {
            if n == 0 {
                break;
            }
            for e in ev[..n].chunks_exact(24) {
                let (ty, code) = (u16::from_le_bytes([e[16], e[17]]), u16::from_le_bytes([e[18], e[19]]));
                if ty == EV_ABS && (code == ABS_TILT_X || code == ABS_TILT_Y) {
                    return Err(io::Error::new(io::ErrorKind::ResourceBusy, "real pen near the screen"));
                }
            }
        }
        Ok(())
    }

    fn up(&mut self) -> io::Result<()> {
        self.emit(EV_ABS, ABS_PRESSURE, 0)?;
        self.emit(EV_KEY, BTN_TOUCH, 0)?;
        self.syn()?;
        self.emit(EV_KEY, BTN_TOOL_PEN, 0)?;
        self.syn()
    }

    /// Screen px → digitizer units (measured Nov 2026: linear, same origin).
    fn to_dig(&self, (x, y): (f32, f32)) -> (f32, f32) {
        (
            (x / SCREEN_W * self.max_x).clamp(0.0, self.max_x),
            (y / SCREEN_H * self.max_y).clamp(0.0, self.max_y),
        )
    }

    fn at(&mut self, (x, y): (f32, f32)) -> io::Result<()> {
        self.emit(EV_ABS, ABS_X, x.round() as i32)?;
        self.emit(EV_ABS, ABS_Y, y.round() as i32)?;
        self.syn()
    }

    /// Draw strokes, staying in proximity between them like a real hand.
    fn strokes(&mut self, strokes: &[Stroke]) -> io::Result<()> {
        let pause = |ms: f64| std::thread::sleep(Duration::from_secs_f64(ms / 1000.0));
        self.emit(EV_KEY, BTN_TOOL_PEN, 1)?;
        self.emit(EV_ABS, ABS_DISTANCE, 20000)?;
        self.syn()?;
        let mut hover: Option<(f32, f32)> = None;
        for s in strokes.iter().filter(|s| !s.is_empty()) {
            self.check_stop()?;
            let pts: Vec<(f32, f32)> = s.iter().map(|&p| self.to_dig(p)).collect();
            // Hover to the start like a hand would. Jumping there makes
            // xochitl begin the stroke with a tail from the old position.
            let from = hover.unwrap_or(pts[0]);
            let n = ((pts[0].0 - from.0).abs().max((pts[0].1 - from.1).abs()) / tuning().hover_step).ceil() as usize;
            for i in 1..=n {
                let t = i as f32 / n as f32;
                pause(SAMPLE_MS);
                self.at((from.0 + (pts[0].0 - from.0) * t, from.1 + (pts[0].1 - from.1) * t))?;
            }
            for _ in 0..tuning().settle {
                pause(SAMPLE_MS);
                self.at(pts[0])?;
            }
            self.emit(EV_ABS, ABS_DISTANCE, 23000)?;
            self.emit(EV_KEY, BTN_TOUCH, 1)?;
            let samples = ink_samples(&pts);
            let n = samples.len();
            for (i, &p) in samples.iter().enumerate() {
                // pressure ramps up after touch-down and off before lift
                let ramp = ((i.min(n - 1 - i) as f32 + 1.0) / PRESSURE_RAMP as f32).min(1.0);
                self.emit(EV_ABS, ABS_PRESSURE, (PRESSURE as f32 * (0.25 + 0.75 * ramp)) as i32)?;
                self.at(p)?;
                pause(SAMPLE_MS);
                self.check_stop()?;
            }
            let last = *samples.last().unwrap();
            self.emit(EV_ABS, ABS_PRESSURE, 0)?;
            self.emit(EV_KEY, BTN_TOUCH, 0)?;
            self.emit(EV_ABS, ABS_DISTANCE, 20000)?;
            self.syn()?;
            hover = Some(last);
            for _ in 0..tuning().settle {
                pause(SAMPLE_MS);
                self.at(last)?;
            }
        }
        Ok(())
    }
}

/// Resample a polyline (digitizer units) into pen samples, slow at both
/// ends like a hand: xochitl's ink smoothing overshoots on a stroke that
/// starts or stops at full speed (seen as tails on P, p).
fn ink_samples(pts: &[(f32, f32)]) -> Vec<(f32, f32)> {
    let seg = |a: (f32, f32), b: (f32, f32)| ((b.0 - a.0).powi(2) + (b.1 - a.1).powi(2)).sqrt();
    let total: f32 = pts.windows(2).map(|w| seg(w[0], w[1])).sum();
    // Sharp corners need slowing down too, or xochitl rounds and skews them
    // (a small rect came out as a parallelogram). Arc positions of vertices
    // where the direction turns by more than ~40°:
    let mut corners = Vec::new();
    let mut at = 0.0;
    for w in pts.windows(3) {
        at += seg(w[0], w[1]);
        let (a, b) = ((w[1].0 - w[0].0, w[1].1 - w[0].1), (w[2].0 - w[1].0, w[2].1 - w[1].1));
        let (la, lb) = ((a.0 * a.0 + a.1 * a.1).sqrt(), (b.0 * b.0 + b.1 * b.1).sqrt());
        if la > 0.0 && lb > 0.0 && (a.0 * b.0 + a.1 * b.1) / (la * lb) < 0.77 {
            corners.push(at);
        }
    }
    let tu = tuning();
    let mut out = vec![pts[0]; tu.settle];
    let (mut s, mut i, mut base) = (0.0f32, 0usize, 0.0f32); // arc length, segment, length before it
    while s < total {
        let edge = corners.iter().fold(s.min(total - s), |m, &c| m.min((s - c).abs()));
        s = (s + tu.step * (edge / tu.ease_len).clamp(tu.ease_min, 1.0)).min(total);
        while i + 1 < pts.len() - 1 && base + seg(pts[i], pts[i + 1]) < s {
            base += seg(pts[i], pts[i + 1]);
            i += 1;
        }
        let len = seg(pts[i], pts[i + 1]).max(1e-6);
        let t = ((s - base) / len).clamp(0.0, 1.0);
        out.push((pts[i].0 + (pts[i + 1].0 - pts[i].0) * t, pts[i].1 + (pts[i + 1].1 - pts[i].1) * t));
    }
    let end = *out.last().unwrap();
    out.extend(std::iter::repeat_n(end, tu.settle));
    out
}

/// Seconds `strokes` would take to draw (screen px; default digitizer ranges).
/// Counts samples only: sleeps on the tablet run a little long.
fn estimate(strokes: &[Stroke]) -> f64 {
    let tu = tuning();
    let k = (11180.0 / SCREEN_W, 15340.0 / SCREEN_H);
    let mut samples = 0usize;
    let mut hover: Option<(f32, f32)> = None;
    for s in strokes.iter().filter(|s| !s.is_empty()) {
        let pts: Vec<(f32, f32)> = s.iter().map(|&(x, y)| (x * k.0, y * k.1)).collect();
        if let Some(h) = hover {
            samples += ((pts[0].0 - h.0).abs().max((pts[0].1 - h.1).abs()) / tu.hover_step).ceil() as usize;
        }
        samples += 2 * tu.settle + ink_samples(&pts).len();
        hover = pts.last().copied();
    }
    samples as f64 * SAMPLE_MS / 1000.0
}

/// Open the device, run `f`, and lift the pen however `f` ends.
fn with_pen(f: impl FnOnce(&mut Pen) -> io::Result<()>) -> io::Result<()> {
    unsafe {
        let h = on_signal as extern "C" fn(libc::c_int) as libc::sighandler_t;
        libc::signal(libc::SIGINT, h);
        libc::signal(libc::SIGTERM, h);
        libc::signal(libc::SIGHUP, h);
    }
    use std::os::unix::fs::OpenOptionsExt;
    let file = OpenOptions::new().read(true).write(true).custom_flags(libc::O_NONBLOCK).open(DEV)?;
    let (_, max_x) = abs_range(&file, ABS_X)?;
    let (_, max_y) = abs_range(&file, ABS_Y)?;
    let mut pen = Pen { f: file, max_x: max_x as f32, max_y: max_y as f32 };
    let r = f(&mut pen);
    pen.up()?;
    r
}

fn play_lines(pen: &mut Pen) -> io::Result<()> {
    for (n, line) in io::stdin().lock().lines().enumerate() {
        // only Ctrl-C here: a replayed recording carries tilt of its own
        if STOP.load(Ordering::SeqCst) {
            return Err(io::Error::new(io::ErrorKind::Interrupted, "stopped"));
        }
        let line = line?;
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let p: Vec<&str> = line.split_whitespace().collect();
        let err = || bad(format!("line {}: {line:?}", n + 1));
        if p.len() != 4 {
            return Err(err());
        }
        let dt: f64 = p[0].parse().map_err(|_| err())?;
        let ty: u16 = p[1].parse().map_err(|_| err())?;
        let code: u16 = p[2].parse().map_err(|_| err())?;
        let value: i32 = p[3].parse().map_err(|_| err())?;
        if dt > 0.0 {
            std::thread::sleep(Duration::from_secs_f64(dt.min(1000.0) / 1000.0));
        }
        pen.emit(ty, code, value)?;
    }
    Ok(())
}

// ---------- stroke sources ----------

fn read_strokes() -> io::Result<Vec<Stroke>> {
    let mut out = Vec::new();
    for (n, line) in io::stdin().lock().lines().enumerate() {
        let line = line?;
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let mut s = Stroke::new();
        for tok in line.split_whitespace() {
            let pt = tok
                .split_once(',')
                .and_then(|(x, y)| Some((x.parse().ok()?, y.parse().ok()?)))
                .ok_or_else(|| bad(format!("line {}: bad point {tok:?}", n + 1)))?;
            s.push(pt);
        }
        out.push(s);
    }
    Ok(out)
}

/// Parse `[--size PX] [--rot DEG] X Y TEXT` and lay the text out in screen px.
fn text_strokes(args: &[String]) -> io::Result<Vec<Stroke>> {
    let (mut size, mut rot) = (40.0f32, 0u32);
    let mut pos = Vec::new();
    let mut it = args.iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--size" => size = it.next().and_then(|v| v.parse().ok()).ok_or_else(|| bad("--size PX"))?,
            "--rot" => rot = it.next().and_then(|v| v.parse().ok()).ok_or_else(|| bad("--rot DEG"))?,
            _ => pos.push(a.clone()),
        }
    }
    if pos.len() < 3 {
        return Err(bad("need X Y TEXT"));
    }
    let x0: f32 = pos[0].parse().map_err(|_| bad("X"))?;
    let y0: f32 = pos[1].parse().map_err(|_| bad("Y"))?;
    let text = pos[2..].join(" ").replace("\\n", "\n");
    let k = size / font::CAP;
    let place = |(u, v): (f32, f32)| -> (f32, f32) {
        let (u, v) = (u * k, v * k);
        match rot {
            90 => (x0 - v, y0 + u),
            180 => (x0 - u, y0 - v),
            270 => (x0 + v, y0 - u),
            _ => (x0 + u, y0 + v),
        }
    };
    Ok(font::layout(&text).into_iter().map(|s| s.into_iter().map(place).collect()).collect())
}

fn svg(strokes: &[Stroke]) -> String {
    let mut s = format!(
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {SCREEN_W} {SCREEN_H}' width='810' height='1080'>\
         <rect width='100%' height='100%' fill='white'/>\
         <g fill='none' stroke='black' stroke-width='3' stroke-linecap='round' stroke-linejoin='round'>\n"
    );
    for st in strokes {
        let pts: Vec<String> = st.iter().map(|(x, y)| format!("{x:.1},{y:.1}")).collect();
        s += &format!("<polyline points='{}'/>\n", pts.join(" "));
    }
    s + "</g></svg>\n"
}
