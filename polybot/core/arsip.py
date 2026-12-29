"""Arsip berputar — jaga file data di bawah batas GitHub 100 MiB per file.

Kenapa (29 Des 2026): dampak_harga.csv nyampe 104,79 MB (99,93% dari 100 MiB)
dan riwayat.csv 100,58 MB. GitHub NOLAK push file > 100 MiB, dan dua file itu
ke-commit barengan -> seluruh snapshot gagal. Data tetap aman di Neon, tapi
snapshot di git basi dan dashboard (yang baca riwayat.csv dari GitHub) rusak.

Yang dipindah ke data/arsip/*.csv.gz (append, satu file per bulan):
  * riwayat.csv      : baris `discovery` / `skip*` yang umurnya > RIWAYAT_HARI.
                       Baris ikut/hasil/bayangan TETAP di file utama -> PnL,
                       evaluasi, eksposur, dashboard gak berubah.
  * dampak_harga.csv : baris yang ts0-nya > DAMPAK_HARI (pengukuran udah kelar
                       sejak jam ke-14, lihat dampak._MENYERAH).

Dedup tetap jalan: kunci dari arsip dibaca sekali per proses (di-hash biar
hemat memori) dan dicek bareng file utama oleh tracker.sudah_dievaluasi() dan
dampak.catat_baru() — jadi sinyal lama gak dicatat/dievaluasi ulang.

Putaran cuma jalan kalau ada baris yang udah lewat ambang + 1 hari, jadi
praktisnya sekali sehari; file arsip cuma di-APPEND (member gzip baru), jadi
delta git-nya kecil.
"""
import csv
import glob
import gzip
import io
import os
import time
from datetime import datetime, timedelta, timezone

from .. import config

RIWAYAT_HARI = 7
DAMPAK_HARI = 3
JEDA_HARI = 1                       # baru muter kalau ada yang lewat ambang + ini
BATAS_PUSH = 90 * 1024 * 1024       # file di atas ini gak di-push (GitHub: 100 MiB)


def _dir():
    return os.path.join(config.Common.DATA_DIR, "arsip")


def boleh_diarsip_riwayat(aksi):
    aksi = aksi or ""
    return aksi == "discovery" or aksi.startswith("skip")


def _waktu(teks):
    try:
        t = datetime.fromisoformat(teks)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ── kunci dedup dari arsip (cache per proses) ────────────────────────────────
_cache = {}     # jenis -> (stat_tuple, set_of_hash)


def _stat_arsip(jenis):
    out = []
    for p in sorted(glob.glob(os.path.join(_dir(), f"{jenis}-*.csv.gz"))):
        try:
            st = os.stat(p)
            out.append((p, st.st_size, st.st_mtime_ns))
        except OSError:
            pass
    return tuple(out)


_TTL = 30          # detik; arsip cuma diubah putar() kita sendiri (yang buang cache)
_dicek = {}        # jenis -> time.monotonic() terakhir stat


def _kunci(jenis, kolom):
    lama = _cache.get(jenis)
    if lama and time.monotonic() - _dicek.get(jenis, 0) < _TTL:
        return lama[1]          # dipanggil per kandidat -> jangan glob tiap kali
    _dicek[jenis] = time.monotonic()
    st = _stat_arsip(jenis)
    if lama and lama[0] == st:
        return lama[1]
    hasil = set()
    for p, _, _ in st:
        try:
            with gzip.open(p, "rt", newline="", encoding="utf-8") as f:
                baris = csv.reader(f)
                head = next(baris, None) or []
                if not all(k in head for k in kolom):
                    continue
                idx = [head.index(k) for k in kolom]
                lebar = max(idx)
                for b in baris:
                    if len(b) > lebar:
                        hasil.add(hash(tuple(b[i] for i in idx)))
        except (OSError, EOFError, gzip.BadGzipFile):
            continue        # arsip rusak gak boleh matiin bot; paling dedup bolong
    _cache[jenis] = (st, hasil)
    return hasil


def ada_riwayat(condition_id, outcome):
    return hash((condition_id, outcome)) in _kunci("riwayat", ("condition_id", "outcome"))


def kunci_dampak():
    """Set hash((wallet, condition_id, outcome)) yang udah diarsip."""
    return _kunci("dampak", ("wallet", "condition_id", "outcome"))


# ── nulis arsip ──────────────────────────────────────────────────────────────
def _tambah_ke_arsip(jenis, fields, rows, kolom_ts):
    """Append rows ke data/arsip/<jenis>-YYYY-MM.csv.gz sebagai member gzip baru."""
    os.makedirs(_dir(), exist_ok=True)
    per_bulan = {}
    for r in rows:
        bulan = (r.get(kolom_ts) or "")[:7] or "tanpa-tanggal"
        per_bulan.setdefault(bulan, []).append(r)
    for bulan, isi in sorted(per_bulan.items()):
        p = os.path.join(_dir(), f"{jenis}-{bulan}.csv.gz")
        baru = not os.path.exists(p)
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        if baru:
            w.writeheader()
        for r in isi:
            w.writerow({k: r.get(k, "") for k in fields})
        with open(p, "ab") as f:
            f.write(gzip.compress(buf.getvalue().encode("utf-8"), compresslevel=9))
            f.flush()
            os.fsync(f.fileno())
    _cache.pop(jenis, None)


def _putar_file(path, fields, jenis, kolom_ts, hari, boleh, sekarang):
    """Pindahin baris lama dari `path` ke arsip. Return jumlah baris dipindah."""
    if not os.path.exists(path):
        return 0
    batas = sekarang - timedelta(days=hari)
    batas_picu = batas - timedelta(days=JEDA_HARI)

    def lama(r, ambang):
        if not boleh(r):
            return False
        t = _waktu(r.get(kolom_ts))
        return t is not None and t < ambang

    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not any(lama(r, batas_picu) for r in rows):
        return 0                        # belum waktunya (hemat churn git)
    pindah = [r for r in rows if lama(r, batas)]
    sisa = [r for r in rows if not lama(r, batas)]
    # Urutan aman: tulis arsip DULU, baru ganti file utama. Kalau mati di tengah,
    # paling ada duplikat di arsip (gak masalah buat dedup), gak ada yang ilang.
    _tambah_ke_arsip(jenis, fields, pindah, kolom_ts)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in sisa:
            w.writerow({k: r.get(k, "") for k in fields})
    os.replace(tmp, path)
    return len(pindah)


def putar(sekarang=None):
    """Jalanin rotasi dua file. Return dict jumlah baris yang dipindah."""
    from . import tracker, dampak
    sekarang = sekarang or datetime.now(timezone.utc)
    hasil = {}
    hasil["riwayat"] = _putar_file(
        tracker._path(), tracker.FIELDS, "riwayat", "timestamp", RIWAYAT_HARI,
        lambda r: boleh_diarsip_riwayat(r.get("aksi")), sekarang)
    if hasil["riwayat"]:
        tracker._kunci_cache = None     # file diganti dari luar catat()
    hasil["dampak"] = _putar_file(
        dampak._path(), dampak.FIELDS, "dampak", "ts0", DAMPAK_HARI,
        lambda r: True, sekarang)
    return hasil


def file_kegedean(paths):
    """Daftar (path, ukuran) yang lewat BATAS_PUSH."""
    out = []
    for p in paths:
        try:
            n = os.path.getsize(p)
        except OSError:
            continue
        if n > BATAS_PUSH:
            out.append((p, n))
    return out
