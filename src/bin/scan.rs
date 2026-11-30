//! Investigation helper: find frame-sized glibc chunks anywhere in xochitl's
//! writable memory (16-byte aligned, not just page-aligned). Read-only.
//!   scan            list candidates: chunk addr, size, alpha stats
use std::fs::{self, File};
use std::os::unix::fs::FileExt;

const FRAME_BYTES: u64 = 1632 * 2160 * 4;

fn main() {
    let pid = fs::read_dir("/proc").unwrap().flatten().find_map(|e| {
        let pid: u32 = e.file_name().to_str()?.parse().ok()?;
        let c = fs::read_to_string(format!("/proc/{pid}/comm")).ok()?;
        (c.trim() == "xochitl").then_some(pid)
    }).expect("xochitl");
    let mem = File::open(format!("/proc/{pid}/mem")).unwrap();
    let maps = fs::read_to_string(format!("/proc/{pid}/maps")).unwrap();
    let mut buf = vec![0u8; 1 << 20];
    for line in maps.lines() {
        let p: Vec<&str> = line.split_whitespace().collect();
        if !p[1].starts_with("rw") { continue; }
        let (a, b) = p[0].split_once('-').unwrap();
        let (start, end) = (u64::from_str_radix(a, 16).unwrap(), u64::from_str_radix(b, 16).unwrap());
        if end - start < FRAME_BYTES { continue; }
        let mut off = start;
        while off < end {
            let n = ((end - off) as usize).min(buf.len());
            if mem.read_exact_at(&mut buf[..n], off).is_err() { off += n as u64; continue; }
            for i in (0..n.saturating_sub(16)).step_by(16) {
                let size = u64::from_le_bytes(buf[i + 8..i + 16].try_into().unwrap()) & !7;
                if size >= FRAME_BYTES + 16 && size <= FRAME_BYTES + 8192 {
                    let chunk = off + i as u64;
                    let mut px = vec![0u8; 4096];
                    let _ = mem.read_exact_at(&mut px, chunk + 16);
                    let a255 = px.chunks_exact(4).filter(|q| q[3] == 255).count();
                    let a0 = px.chunks_exact(4).filter(|q| q[3] == 0).count();
                    println!("chunk {chunk:x} size {size:x} flags {} in {} alpha255 {a255}/1024 alpha0 {a0} first {:02x?}",
                        u64::from_le_bytes(buf[i + 8..i + 16].try_into().unwrap()) & 7, p[0], &px[..16]);
                }
            }
            off += n as u64;
        }
    }
}
