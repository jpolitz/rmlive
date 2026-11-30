//! Pen-injection spike: inspect, record, and replay events on the marker
//! digitizer (/dev/input/event2). Writing input_events to an evdev node makes
//! the kernel deliver them to every reader, xochitl included, as if the pen
//! had produced them. No grab; the real pen keeps working.
//!
//!   pen info               axis ranges and key bits
//!   pen record [secs]      print events as "t_ms type code value" (default 10 s)
//!   pen play               read "dt_ms type code value" lines on stdin, write them
//!
//! `play` always ends with pen-up (touch off, tool off, SYN), also on Ctrl-C
//! and on bad input, so a broken script can't leave the pen "down".

use std::fs::{File, OpenOptions};
use std::io::{self, BufRead, Read, Write};
use std::os::fd::AsRawFd;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

const DEV: &str = "/dev/input/event2";
const EV_SYN: u16 = 0;
const EV_KEY: u16 = 1;
const EV_ABS: u16 = 3;
const BTN_TOOL_PEN: u16 = 0x140;
const BTN_TOUCH: u16 = 0x14a;
const ABS_PRESSURE: u16 = 0x18;

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn on_signal(_: libc::c_int) {
    STOP.store(true, Ordering::SeqCst);
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let r = match args.first().map(String::as_str) {
        Some("info") => info(),
        Some("record") => record(args.get(1).and_then(|s| s.parse().ok()).unwrap_or(10.0)),
        Some("play") => play(),
        _ => {
            eprintln!("usage: pen info | record [secs] | play < events");
            std::process::exit(2);
        }
    };
    if let Err(e) = r {
        eprintln!("pen: {e}");
        std::process::exit(1);
    }
}

fn info() -> io::Result<()> {
    let f = File::open(DEV)?;
    // EVIOCGABS(abs) = _IOR('E', 0x40 + abs, struct input_absinfo) (6 × i32)
    for abs in 0..0x40u64 {
        let mut ai = [0i32; 6];
        let req = 0x8018_4540u64 + abs;
        let rc = unsafe { libc::ioctl(f.as_raw_fd(), req as _, ai.as_mut_ptr()) };
        if rc == 0 && (ai[1] != 0 || ai[2] != 0) {
            println!(
                "abs 0x{abs:02x}: value {} min {} max {} fuzz {} flat {} res {}",
                ai[0], ai[1], ai[2], ai[3], ai[4], ai[5]
            );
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

fn emit(f: &mut File, ty: u16, code: u16, value: i32) -> io::Result<()> {
    let mut ev = [0u8; 24]; // kernel stamps the time itself
    ev[16..18].copy_from_slice(&ty.to_le_bytes());
    ev[18..20].copy_from_slice(&code.to_le_bytes());
    ev[20..24].copy_from_slice(&value.to_le_bytes());
    f.write_all(&ev)
}

fn pen_up(f: &mut File) -> io::Result<()> {
    emit(f, EV_ABS, ABS_PRESSURE, 0)?;
    emit(f, EV_KEY, BTN_TOUCH, 0)?;
    emit(f, EV_SYN, 0, 0)?;
    emit(f, EV_KEY, BTN_TOOL_PEN, 0)?;
    emit(f, EV_SYN, 0, 0)
}

fn play() -> io::Result<()> {
    unsafe {
        libc::signal(libc::SIGINT, on_signal as extern "C" fn(libc::c_int) as libc::sighandler_t);
        libc::signal(libc::SIGTERM, on_signal as extern "C" fn(libc::c_int) as libc::sighandler_t);
        libc::signal(libc::SIGHUP, on_signal as extern "C" fn(libc::c_int) as libc::sighandler_t);
    }
    let mut f = OpenOptions::new().write(true).open(DEV)?;
    let r = play_lines(&mut f);
    pen_up(&mut f)?;
    r
}

fn play_lines(f: &mut File) -> io::Result<()> {
    let bad = |n: usize, l: &str| io::Error::new(io::ErrorKind::InvalidData, format!("line {n}: {l:?}"));
    for (n, line) in io::stdin().lock().lines().enumerate() {
        if STOP.load(Ordering::SeqCst) {
            return Err(io::Error::new(io::ErrorKind::Interrupted, "stopped"));
        }
        let line = line?;
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let p: Vec<&str> = line.split_whitespace().collect();
        if p.len() != 4 {
            return Err(bad(n + 1, line));
        }
        let dt: f64 = p[0].parse().map_err(|_| bad(n + 1, line))?;
        let ty: u16 = p[1].parse().map_err(|_| bad(n + 1, line))?;
        let code: u16 = p[2].parse().map_err(|_| bad(n + 1, line))?;
        let value: i32 = p[3].parse().map_err(|_| bad(n + 1, line))?;
        if dt > 0.0 {
            std::thread::sleep(Duration::from_secs_f64(dt.min(1000.0) / 1000.0));
        }
        emit(f, ty, code, value)?;
    }
    Ok(())
}
