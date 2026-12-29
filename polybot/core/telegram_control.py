"""
Kontrol polybot dari Telegram — ketik command di chat, bot jalanin & balas hasil.

Pakai long-polling (getUpdates) — TIDAK butuh URL publik / webhook. Cukup jalan:
    python -m polybot telegram

Command:
    /status      status config + gate keamanan
    /scan        discovery market by kategori
    /arb         scan peluang arbitrage
    /copy        copy-trade 1 pass
    /evaluate    cek win/loss market resolve
    /hunt        siklus penuh (scan + arb + copy + evaluate)
    /loop [menit] mulai loop otomatis (default 30 menit) — nyari peluang terus
    /stop        hentikan loop
    /ping        cek bot hidup
    /help        daftar command

KEAMANAN: cuma merespons pesan dari TELEGRAM_CHAT_ID yang dikonfigurasi. Chat lain
diabaikan total. Live trading tetap TIDAK bisa dari sini (butuh gate lokal + wallet).
"""
import io
import glob
import os
import html
import time
import queue
import threading
from contextlib import redirect_stdout

import requests

from .. import config
from . import notify

_API = None
_CHAT = None
_job_q = queue.Queue()
_loop_stop = None
_loop_thread = None
_live_pilihan = []  # trader pilihan buat live (dipakai antara /live only dan confirm)
_live_pending = 0  # timestamp saat /live diminta (butuh /live confirm dalam 60 detik)


def _api(method):
    return f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/{method}"


def send(text, chat_id=None):
    """Kirim pesan (HTML). Trim ke batas Telegram (~4096).

    Lewat notify.kirim biar ikut REM LAJU yang sama dengan alert strategi —
    kalau engga, alert bet dan balasan command saling nabrak di 429 dan
    dua-duanya ilang (lihat catatan di notify.py).
    """
    chat = chat_id or _CHAT
    if not chat:
        return
    if len(text) > 4000:
        text = text[:4000] + "\n… (dipotong)"
    notify.kirim(text, parse_mode="HTML", chat_id=chat)


def _pre(s):
    s = (s or "").strip() or "selesai."
    if len(s) > 3400:
        s = s[-3400:]
    return "<pre>" + html.escape(s) + "</pre>"


_alert_gede = False


def _persist_riwayat():
    """Commit riwayat.csv balik ke repo.

    Tanpa ini, semua data yang ditulis listener ILANG tiap workflow restart
    (~5j40m) karena runner selalu checkout ulang dari git. Listener hunting tiap
    30 menit, jadi ini yang bikin datanya kesimpen — bukan nunggu hunt.yml.

    Sengaja DIEM: kegagalan git gak boleh matiin loop, dan gak usah spam Telegram.

    Sejak ada DB (core/db.py, 16 Nov 2026): tiap siklus cuma flush ekor ke DB;
    commit ke git jadi SNAPSHOT tiap db.SNAPSHOT_JAM. Kalau DB mati / gak
    dikonfigurasi, balik ke perilaku lama (commit tiap siklus).
    """
    from . import db
    db.flush()                      # no-op kalau DB gak dipakai
    if not os.getenv("GITHUB_ACTIONS"):
        return                      # cuma relevan di CI, gak ganggu run lokal
    if not db.waktunya_snapshot():
        return
    import subprocess

    def git(*args, t=120):
        return subprocess.run(("git",) + args, capture_output=True, text=True, timeout=t)

    from . import arsip
    try:
        # Jaga file di bawah batas GitHub 100 MiB (lihat core/arsip.py).
        try:
            n = arsip.putar()
            if n["riwayat"] or n["dampak"]:
                print(f"  \U0001f5c4\ufe0f arsip: riwayat -{n['riwayat']}, dampak -{n['dampak']} baris")
        except Exception as e:
            print(f"  \u26a0\ufe0f arsip gagal: {e}")
        git("config", "user.name", "polybot-listener")
        git("config", "user.email", "polybot-listener@users.noreply.github.com")
        # riwayat + prefs trader (/trader). Prefs WAJIB ikut ke-commit, kalau engga
        # pilihan/blokir trader ilang tiap listener restart (~5j40m).
        calon = ["data/riwayat.csv", "data/trader_prefs.json", "data/dampak_harga.csv"]
        calon += sorted(glob.glob("data/arsip/*.csv.gz"))
        gede = dict(arsip.file_kegedean(calon))
        for p in calon:
            if os.path.exists(p) and p not in gede:
                git("add", "-f", p)
        if gede:
            # Satu file > 100 MiB bikin SELURUH push ditolak GitHub -> mending
            # file itu ketinggalan daripada semuanya basi. Kabarin sekali aja.
            global _alert_gede
            if not _alert_gede:
                _alert_gede = True
                db._kabari("\u26a0\ufe0f <b>Snapshot git</b>: file kegedean, gak di-push:\n"
                           + "\n".join(f"{p} = {n / 1048576:.1f} MiB" for p, n in gede.items()))
        if git("diff", "--cached", "--quiet").returncode == 0:
            return                  # gak ada perubahan, gak perlu commit
        git("commit", "-m", "chore: update riwayat (listener) [skip ci]")
        # rebase dulu biar nyambung kalau ada commit lain; kalau bentrok -> batalin,
        # commit lokal tetep ada dan bakal dicoba lagi siklus berikutnya.
        if git("pull", "--rebase", "--autostash", "origin", "main").returncode != 0:
            git("rebase", "--abort")
            return
        if git("push", "origin", "HEAD:main").returncode == 0:
            db.tandai_snapshot()
        else:
            # Push ditolak -> jangan numpuk commit lokal (yang bisa bawa blob
            # kegedean dan bikin push berikutnya ikut ditolak). Working tree
            # tetap; data aman di DB; siklus berikutnya bikin commit baru.
            git("reset", "--soft", "origin/main")
    except Exception:
        pass                        # apa pun yang salah, loop harus tetap jalan


# ── job runner: semua command jalan sekuensial di 1 worker (hindari tabrakan API) ──
def _job_worker():
    while True:
        name, fn = _job_q.get()
        try:
            send(f"▶️ menjalankan <b>/{name}</b>…")
            buf = io.StringIO()
            with redirect_stdout(buf):
                fn()
            send(f"✅ <b>/{name}</b> selesai:\n{_pre(buf.getvalue())}")
        except Exception as e:
            send(f"❌ <b>/{name}</b> error: {html.escape(str(e))}")
        finally:
            # simpan hasil apa pun yang barusan ditulis (no-op kalau gak ada perubahan)
            _persist_riwayat()
            _job_q.task_done()


def _enqueue(name, fn):
    qsize = _job_q.qsize()
    _job_q.put((name, fn))
    if qsize:
        send(f"⏳ <b>/{name}</b> masuk antrian (posisi {qsize + 1}).")


# ── strategi (lazy import biar startup cepat) ──
def _run_scan():
    from ..strategies import scanner
    scanner.run()


def _run_arb():
    from ..strategies import arbitrage
    arbitrage.run(execute=False)


def _run_copy():
    from ..strategies import copytrade
    copytrade.run(loop=False)


def _run_evaluate():
    from . import evaluate
    # WAJIB run() dulu: INI yang beneran nge-resolve bet (cek_status + tulis "hasil").
    # BUG lama: cuma manggil scorecard() (yg cuma LAPOR, gak resolve) -> resolusi
    # mandek total sejak listener ambil alih 20 Juli. run() = resolusi, scorecard = report.
    evaluate.run()
    # scorecard resmi (baca sumber yang sama dengan dashboard) buat report Telegram
    evaluate.scorecard()


def _run_hunt():
    _run_arb()
    _run_scan()
    _run_copy()
    _run_evaluate()


def _run_kapan():
    """Daftar tanggal resolve tiap taruhan IKUT yang belum resolve, urut paling dekat.
    Pakai end_date dari riwayat; kalau kosong (taruhan lama) fetch dari CLOB."""
    from datetime import datetime, timezone
    from . import tracker
    rows = tracker.baca_semua()
    seen, items = set(), []
    for r in rows:
        if r.get("aksi") != "ikut" or r.get("resolved"):
            continue
        cid, outcome = r.get("condition_id", ""), r.get("outcome", "")
        if (cid, outcome) in seen:
            continue
        seen.add((cid, outcome))
        end = (r.get("end_date") or "").strip()
        if not end and cid:
            m = api.clob_market(cid)
            if m:
                end = m.get("end_date_iso") or ""
        items.append((end, r.get("market", ""), outcome))

    if not items:
        print("Belum ada taruhan IKUT aktif yang perlu dicek.")
        return

    items.sort(key=lambda it: it[0] or "9999-12-31")
    today = datetime.now(timezone.utc).date()
    print(f"📅 Resolve {len(items)} taruhan aktif (urut paling dekat):\n")
    for end, market, outcome in items:
        if not end:
            print(f"• (tanggal ?) — {market[:42]} '{outcome}'")
            continue
        tgl = str(end)[:10]
        try:
            sisa = (datetime.strptime(tgl, "%Y-%m-%d").date() - today).days
            sisa_txt = ("hari ini" if sisa == 0 else
                        f"{sisa} hari lagi" if sisa > 0 else f"lewat {abs(sisa)} hari")
        except ValueError:
            sisa_txt = "?"
        print(f"• {tgl} ({sisa_txt}) — {market[:42]} '{outcome}'")


def _status_text():
    from ..config import CopyTrade, Arbitrage, Scanner
    live = (not config.Common.SIMULASI_MODE) and config.LIVE_TRADING_ENABLED
    loop_on = _loop_thread is not None and _loop_thread.is_alive()
    agresif = CopyTrade.AGGRESSIVE and config.Common.SIMULASI_MODE
    flat = round(config.Common.MAX_PER_TRADE * CopyTrade.FLAT_FRAC, 2)
    kelly_txt = "ON (berbasis edge)" if CopyTrade.KELLY_ENABLED else f"OFF · flat ${flat}"
    return (
        f"<b>📟 polybot — status</b>\n"
        f"Mode: {'🔴 LIVE' if live else '🟢 PAPER (aman)'}\n"
        f"Loop otomatis: {'🔁 ON' if loop_on else '⏹️ OFF'}\n"
        f"Antrian job: {_job_q.qsize()}\n"
        f"\n"
        f"<b>⚙️ Tuning copy-trade</b>\n"
        f"• Agresif: {'🔥 ON' if agresif else 'OFF'}   <i>/agresif</i>\n"
        f"• Kelly: {kelly_txt}   <i>/kelly</i>\n"
        f"• Resolve: ≤ {CopyTrade.MAX_HARI_KE_RESOLVE} hari   <i>/resolve</i>\n"
        f"• Max harga: {'OFF' if CopyTrade.MAX_ENTRY_PRICE>=1 else '≤ $'+str(CopyTrade.MAX_ENTRY_PRICE)}   <i>/maxprice</i>\n"
        f"• Min harga: {'OFF' if CopyTrade.MIN_ENTRY_PRICE<=0 else '≥ $'+str(CopyTrade.MIN_ENTRY_PRICE)}   <i>/minprice</i>\n"
        f"• Leaderboard: {CopyTrade.LEADERBOARD_WINDOW}   <i>/window</i>\n"
        f"• Skor minimal: {CopyTrade.SKOR_THRESHOLD}\n"
        f"• Size/bet: maks ${config.Common.MAX_PER_TRADE}\n"
        f"\n"
        f"<b>🧩 Strategi</b>: copy={CopyTrade.ENABLED} · arb={Arbitrage.ENABLED} · scan={Scanner.ENABLED}\n"
        f"<b>🔒 Hard cap/order</b>: {'OFF' if config.MAX_ORDER_SIZE_ABSOLUTE>=1e11 else '$'+str(config.MAX_ORDER_SIZE_ABSOLUTE)} · budget ${config.Common.BUDGET}   <i>/cap</i>\n"
        f"<b>📊 Dashboard</b>: {'ON' if config.POLYBOT_DASHBOARD_URL else 'OFF'}"
    )


HELP = (
    "<b>polybot — kontrol Telegram</b>\n"
    "/status — status bot\n"
    "/scan — discovery market\n"
    "/arb — scan arbitrage\n"
    "/copy — copy-trade 1 pass\n"
    "/evaluate — cek win/loss\n"
    "/kapan — tanggal resolve tiap taruhan aktif\n"
    "/hunt — siklus penuh sekali\n"
    "/loop [menit] — nyari peluang terus (default 30m)\n"
    "/stop — hentikan loop\n"
    "/mode — cek paper/live\n"
    "/live — lihat trader aktif + hasil bet kita niru mereka, lalu pilih\n"
    "        /live all | /live only 0xABC — lalu /live confirm\n"
    "/paper — balik ke simulasi (aman)\n"
    "/window [1d|7d|30d|all] — window leaderboard copy-trade\n"
    "/agresif [on|off] — paper: ikut bet banyak (anti skip mulu)\n"
    "/kelly [on|off] — sizing Kelly (off = flat, gak penakut)\n"
    "/resolve [hari] — cuma copy market resolve ≤ N hari (feedback cepet)\n"
    "/maxprice [n|off] — skip favorit (harga > n) biar gak untung recehan\n"
    "/minprice [n|off] — skip longshot (harga < n) biar gak beli tiket lotre\n"
    "/trader [block|unblock|only|auto] — pilih/buang trader yang di-copy\n"
    "/cap [n|off] — hard cap ukuran order (rem live)\n"
    "/ping — cek bot hidup"
)


def _start_loop(minutes):
    global _loop_stop, _loop_thread
    if _loop_thread is not None and _loop_thread.is_alive():
        send("🔁 Loop sudah jalan. Kirim /stop dulu kalau mau restart.")
        return
    _loop_stop = threading.Event()

    def worker():
        send(f"🔁 <b>Loop ON</b> — nyari peluang tiap {minutes} menit. /stop buat berhenti.")
        n = 0
        while not _loop_stop.is_set():
            n += 1
            send(f"🔎 cycle #{n}…")
            _enqueue(f"hunt#{n}", _run_hunt)
            _loop_stop.wait(minutes * 60)
        send("🛑 <b>Loop OFF</b>.")

    _loop_thread = threading.Thread(target=worker, daemon=True)
    _loop_thread.start()


def _stop_loop():
    global _loop_stop
    if _loop_stop is not None and not _loop_stop.is_set():
        _loop_stop.set()
        send("🛑 Menghentikan loop… (job yang lagi jalan akan diselesaikan dulu)")
    else:
        send("Loop memang tidak sedang jalan.")


def _mode_text():
    live = (not config.Common.SIMULASI_MODE) and config.LIVE_TRADING_ENABLED
    return ("🔴 <b>LIVE</b> — order beneran AKTIF" if live
            else "🟢 <b>PAPER</b> — simulasi (aman)")


# ── Setelan AMAN yang otomatis kepasang pas live nyala ────────────────────────
# Paper boleh ngebut (ngumpulin data). Live TIDAK — modal nyata kejepit di posisi
# terbuka sampai market resolve (rata2 29 jam, 10% bisa >134 jam). Tanpa rem, bot
# naruh ~578 bet/hari = butuh modal ribuan dolar, bukan puluhan.
LIVE_AMAN = {"AUTO_LOOP_MIN": 180, "AGG_MAX_BETS": 1}   # 1 hunt/3 jam, 1 bet/siklus
_paper_backup = {}


def _statistik_trader():
    """Hasil bet KITA per trader (dari riwayat) — bukan klaim leaderboard mereka."""
    from . import tracker
    st = {}
    try:
        for r in tracker.baca_semua():
            if r.get("strategi") != "copytrade" or r.get("resolved") != "true":
                continue
            try:
                pnl = float(r.get("pnl") or 0)
            except ValueError:
                continue
            for w in (r.get("trader") or "").split("|"):
                w = w.strip().lower()
                if not w:
                    continue
                a = st.setdefault(w, {"n": 0, "menang": 0, "pnl": 0.0})
                a["n"] += 1
                a["pnl"] += pnl
                if r.get("menang") == "true":
                    a["menang"] += 1
    except Exception:
        pass
    return st


def _daftar_trader_live():
    """Kirim daftar trader aktif + hasil kita niru mereka.

    Dipanggil lewat antrian job karena butuh panggilan API (screening leaderboard
    + fetch posisi tiap trader) — jangan sampai nge-block polling Telegram.
    """
    from ..strategies import copytrade
    from . import trader_prefs
    wallets, performa = copytrade.pilih_trader()
    if not wallets:
        send("Gak ada trader yang lolos screening sekarang. Coba lagi nanti.")
        return
    punya = _statistik_trader()
    blok = set(trader_prefs.baca()["block"])

    baris = []
    for w in wallets:
        aktif = len(copytrade._snapshot_posisi(w))
        p = performa.get(w, {})
        k = punya.get(w.lower())
        if k and k["n"] >= 10:
            wr = k["menang"] / k["n"] * 100
            hasil = "kita: {} bet - wr {:.0f}% - ${:+.2f}".format(k["n"], wr, k["pnl"])
        elif k:
            hasil = "kita: baru {} bet (kekecilan)".format(k["n"])
        else:
            hasil = "kita: belum pernah niru"
        tag = " [DIBLOKIR]" if w.lower() in blok else ""
        teks = ("<code>{}</code>{}\n"
                "   leaderboard wr {:.0f}% - {} posisi aktif\n"
                "   <i>{}</i>").format(_pendek(w), tag, p.get("win_rate", 0), aktif, hasil)
        baris.append((aktif, teks))
    baris.sort(key=lambda x: -x[0])

    send("<b>Trader aktif sekarang</b>\n\n" + "\n".join(b for _, b in baris)
         + "\n\n<b>Pilih mau copy siapa:</b>\n"
           "<code>/live all</code> - copy semua di atas\n"
           "<code>/live only 0xABC</code> - cuma trader tertentu (boleh beberapa)\n\n"
           "<i>\"kita:\" = hasil bet KITA pas niru dia (paper), bukan klaim leaderboard.</i>")


def _pendek(w):
    return "{}...{}".format(html.escape(w[:8]), html.escape(w[-4:]))


def _pasang_setelan_live(nyala):
    """Pasang/lepas rem laju pas pindah live<->paper. Simpan nilai paper biar bisa balik."""
    from ..config import CopyTrade
    global _paper_backup
    if nyala:
        if not _paper_backup:
            _paper_backup = {"AUTO_LOOP_MIN": config.AUTO_LOOP_MIN,
                             "AGG_MAX_BETS": CopyTrade.AGG_MAX_BETS}
        config.AUTO_LOOP_MIN = LIVE_AMAN["AUTO_LOOP_MIN"]
        CopyTrade.AGG_MAX_BETS = LIVE_AMAN["AGG_MAX_BETS"]
        _stop_loop()
        _start_loop(config.AUTO_LOOP_MIN)
    elif _paper_backup:
        config.AUTO_LOOP_MIN = _paper_backup["AUTO_LOOP_MIN"]
        CopyTrade.AGG_MAX_BETS = _paper_backup["AGG_MAX_BETS"]
        _paper_backup = {}
        _stop_loop()
        if config.AUTO_LOOP_MIN > 0:
            _start_loop(config.AUTO_LOOP_MIN)


def _cmd_live(arg):
    """Aktifin live trading. Alur: /live (lihat trader) -> /live all|only -> /live confirm."""
    global _live_pending, _live_pilihan
    from . import trader_prefs
    # wallet wajib ada, kalau nggak live gak mungkin jalan
    if not (config.PRIVATE_KEY and config.FUNDER_ADDRESS):
        send("Wallet belum diset. Isi <code>PRIVATE_KEY</code> &amp; "
             "<code>FUNDER_ADDRESS</code> di <code>.env</code> dulu - live gak bisa diaktifin.")
        return

    parts = (arg or "").split()
    sub = parts[0].lower() if parts else ""

    # ── langkah 1: tanpa argumen -> tampilkan trader aktif buat dipilih ──
    if not sub:
        send("Ngecek trader yang lagi aktif... (butuh ~30 detik)")
        _enqueue("live-cek-trader", _daftar_trader_live)
        return

    # ── langkah 3: konfirmasi terakhir ──
    if sub == "confirm":
        if time.time() - _live_pending > 60:
            send("Konfirmasi kadaluarsa. Kirim /live lagi.")
            return
        p = trader_prefs.baca()
        if _live_pilihan:                      # simpan pilihan trader (persisten)
            p["mode"] = "manual"; p["manual"] = _live_pilihan
        else:
            p["mode"] = "auto"; p["manual"] = []
        trader_prefs.tulis(p)

        config.Common.SIMULASI_MODE = False
        config.LIVE_TRADING_ENABLED = True
        _pasang_setelan_live(True)             # rem laju otomatis
        _live_pending = 0
        siapa = ("{} trader pilihan".format(len(_live_pilihan)) if _live_pilihan
                 else "semua trader lolos screening")
        _live_pilihan = []
        send("<b>LIVE MODE ON</b>. Order BENERAN akan dikirim.\n\n"
             "Copy: <b>{}</b>\n"
             "Hard cap: <b>${}/order</b>\n"
             "Rem otomatis: 1 hunt tiap <b>{} menit</b>, maks <b>{} bet</b>/siklus\n\n"
             "/paper buat balik simulasi. Restart bot = otomatis balik PAPER."
             .format(siapa, config.MAX_ORDER_SIZE_ABSOLUTE,
                     LIVE_AMAN["AUTO_LOOP_MIN"], LIVE_AMAN["AGG_MAX_BETS"]))
        return

    # ── langkah 2: pilih trader, lalu minta konfirmasi ──
    if sub == "all":
        _live_pilihan = []
        pilih_txt = "SEMUA trader yang lolos screening"
    elif sub == "only":
        if len(parts) < 2:
            send("Butuh alamat wallet. Contoh: <code>/live only 0x204f</code>")
            return
        kandidat = _wallet_dikenal()
        ok, gagal = [], []
        for a in parts[1:]:
            w, err = trader_prefs.cocokkan(a, kandidat)
            (ok.append(w) if w else gagal.append("{} - {}".format(html.escape(a), html.escape(err))))
        if gagal:
            send("Gagal:\n" + "\n".join("  - " + g for g in gagal))
            if not ok:
                return
        _live_pilihan = ok
        pilih_txt = "cuma:\n" + "\n".join("  - <code>{}</code>".format(_pendek(w)) for w in ok)
    else:
        send("Pakai: <code>/live</code> (lihat trader) - <code>/live all</code> - "
             "<code>/live only 0xABC</code>")
        return

    _live_pending = time.time()
    send("<b>Aktifin LIVE trading?</b> Duit BENERAN bakal kepake.\n\n"
         "Copy: <b>{}</b>\n"
         "Hard cap: ${}/order - budget ${}\n"
         "Rem otomatis: 1 hunt/{} mnt, {} bet/siklus\n\n"
         "Balas <b>/live confirm</b> dalam 60 detik, atau abaikan buat batal."
         .format(pilih_txt, config.MAX_ORDER_SIZE_ABSOLUTE, config.Common.BUDGET,
                 LIVE_AMAN["AUTO_LOOP_MIN"], LIVE_AMAN["AGG_MAX_BETS"]))


def _cmd_paper():
    global _live_pending, _live_pilihan
    _live_pending = 0
    _live_pilihan = []
    config.Common.SIMULASI_MODE = True
    config.LIVE_TRADING_ENABLED = False
    _pasang_setelan_live(False)        # balikin laju cepat buat paper
    send("<b>PAPER MODE</b> (simulasi). Aman - gak ada order beneran yang dikirim.\n"
         "Laju balik normal: 1 hunt/{} mnt.".format(config.AUTO_LOOP_MIN))


_WINDOW_VALID = ("1d", "7d", "30d", "all")


def _cmd_window(arg):
    """Ganti window leaderboard buat auto-pilih trader copy-trade."""
    from ..config import CopyTrade
    if not arg:
        send(f"Window leaderboard sekarang: <b>{CopyTrade.LEADERBOARD_WINDOW}</b>\n"
             f"Ganti: /window &lt;{' | '.join(_WINDOW_VALID)}&gt;")
        return
    w = arg.lower().strip()
    if w not in _WINDOW_VALID:
        send(f"❌ Window gak valid: <code>{html.escape(w)}</code>. "
             f"Pilih: {', '.join(_WINDOW_VALID)}")
        return
    CopyTrade.LEADERBOARD_WINDOW = w
    send(f"✅ Window leaderboard di-set ke <b>{w}</b>. "
         f"Berlaku di /copy &amp; /hunt berikutnya.\n"
         f"⚠️ restart bot balik ke default (.env LEADERBOARD_WINDOW).")


def _cmd_agresif(arg):
    """Toggle mode agresif copy-trade (paper only) — biar bot ikut bet, bukan skip mulu."""
    from ..config import CopyTrade
    if arg not in ("on", "off"):
        status = "ON 🔥" if CopyTrade.AGGRESSIVE else "OFF"
        aktif = "aktif" if (CopyTrade.AGGRESSIVE and config.Common.SIMULASI_MODE) else "gak aktif (butuh PAPER)"
        send(f"Mode agresif copy-trade: <b>{status}</b> ({aktif})\n"
             f"Aktifin: /agresif on · Matiin: /agresif off\n"
             f"<i>Cuma jalan di paper. Di live otomatis balik selektif.</i>")
        return
    CopyTrade.AGGRESSIVE = (arg == "on")
    if arg == "on":
        send("🔥 <b>Mode agresif ON</b> (paper) — bot bakal IKUT bet lebih banyak "
             "biar ngumpulin data, bukan skip mulu.\n"
             "<i>Otomatis nonaktif kalau mode live.</i>")
    else:
        send("✅ <b>Mode agresif OFF</b> — balik ke logika selektif (skor + Kelly + consensus).")


def _cmd_resolve(arg):
    """Set max hari ke resolve — bot cuma copy market yang resolve <= N hari (feedback cepet)."""
    from ..config import CopyTrade
    if not arg:
        send(f"Max hari ke resolve: <b>{CopyTrade.MAX_HARI_KE_RESOLVE} hari</b>\n"
             f"Bot cuma ikut market yang resolve ≤ segini (biar hasil W/L cepet keliatan).\n"
             f"Ganti: /resolve 14")
        return
    try:
        n = max(1, int(arg))
    except ValueError:
        send("❌ Isi angka hari, mis. /resolve 14")
        return
    CopyTrade.MAX_HARI_KE_RESOLVE = n
    send(f"✅ Max resolve di-set ke <b>{n} hari</b>. Bot bakal skip market yang "
         f"resolve-nya lebih jauh dari itu (fokus jangka pendek).")


def _cmd_maxprice(arg):
    """Set batas harga entry — skip bet favorit (harga kemahalan = untung recehan)."""
    from ..config import CopyTrade
    if not arg:
        cur = CopyTrade.MAX_ENTRY_PRICE
        txt = "OFF (bet semua harga)" if cur >= 1 else f"≤ ${cur} (skip favorit di atas ini)"
        send(f"Max harga entry: <b>{txt}</b>\n"
             f"Set: /maxprice 0.8 · Matiin: /maxprice off\n"
             f"<i>Makin rendah = makin cuma bet market 'value', skip favorit recehan.</i>")
        return
    if arg == "off":
        CopyTrade.MAX_ENTRY_PRICE = 1.0
        send("⚠️ Filter harga OFF — bot bet semua harga (termasuk favorit recehan).")
        return
    try:
        v = float(arg)
    except ValueError:
        send("Isi angka 0-1, mis. /maxprice 0.8  atau  /maxprice off")
        return
    CopyTrade.MAX_ENTRY_PRICE = max(0.05, min(1.0, v))
    send(f"✅ Max harga entry di-set <b>≤ ${CopyTrade.MAX_ENTRY_PRICE}</b>.\n"
         f"Bot bakal skip bet dengan harga di atas itu (favorit) — fokus market value.")


def _wallet_dikenal():
    """Wallet yang pernah muncul di riwayat — buat cocokin alamat pendek."""
    from . import tracker
    out = set()
    try:
        for r in tracker.baca_semua():
            for w in (r.get("trader") or "").split("|"):
                if w.strip():
                    out.add(w.strip().lower())
    except Exception:
        pass
    return out


def _cmd_trader(arg):
    """Pilih/buang trader yang di-copy. Persisten (gak ilang pas listener restart)."""
    from . import trader_prefs
    p = trader_prefs.baca()
    parts = (arg or "").split()
    sub = parts[0].lower() if parts else ""
    args = parts[1:]

    def ringkas(w):
        return f"<code>{html.escape(w[:6])}…{html.escape(w[-4:])}</code>"

    # ── tanpa argumen: tampilkan status
    if not sub:
        mode = "MANUAL (cuma trader pilihan)" if p["mode"] == "manual" and p["manual"] else "AUTO (ikut leaderboard)"
        txt = f"👥 <b>Pemilihan trader</b>\nMode: <b>{mode}</b>\n"
        if p["manual"]:
            txt += "\nDipilih manual:\n" + "\n".join("  • " + ringkas(w) for w in p["manual"]) + "\n"
        if p["block"]:
            txt += "\n🚫 Diblokir:\n" + "\n".join("  • " + ringkas(w) for w in p["block"]) + "\n"
        if not p["manual"] and not p["block"]:
            txt += "\n<i>Belum ada pilihan/blokir — bot ikut leaderboard apa adanya.</i>\n"
        txt += ("\n<b>Perintah:</b>\n"
                "/trader block 0xABC… — buang trader (tetap mode auto)\n"
                "/trader unblock 0xABC… — batalin blokir\n"
                "/trader only 0xA 0xB — cuma copy trader ini\n"
                "/trader auto — balik ikut leaderboard\n"
                "<i>Alamat boleh disingkat (min 6 char) kalau udah pernah kecatat.</i>")
        send(txt)
        return

    if sub == "auto":
        p["mode"] = "auto"
        p["manual"] = []
        trader_prefs.tulis(p)
        sisa = f" Blokir ({len(p['block'])}) tetap jalan." if p["block"] else ""
        send(f"✅ Mode <b>AUTO</b> — bot balik ikut hasil leaderboard.{sisa}")
        return

    if sub in ("block", "unblock", "only"):
        if not args:
            send(f"Butuh alamat wallet. Contoh: <code>/trader {sub} 0x204f…</code>")
            return
        kandidat = _wallet_dikenal()
        resolved, gagal = [], []
        for a in args:
            w, err = trader_prefs.cocokkan(a, kandidat)
            (resolved.append(w) if w else gagal.append(f"{html.escape(a)} — {html.escape(err)}"))
        if gagal:
            send("⚠️ Gagal:\n" + "\n".join("  • " + g for g in gagal))
            if not resolved:
                return

        if sub == "block":
            for w in resolved:
                if w not in p["block"]:
                    p["block"].append(w)
            trader_prefs.tulis(p)
            send(f"🚫 Diblokir: {', '.join(ringkas(w) for w in resolved)}\n"
                 f"Total blokir: {len(p['block'])}. Berlaku mulai siklus hunt berikutnya.")
        elif sub == "unblock":
            p["block"] = [w for w in p["block"] if w not in resolved]
            trader_prefs.tulis(p)
            send(f"✅ Blokir dibatalin: {', '.join(ringkas(w) for w in resolved)}\n"
                 f"Sisa blokir: {len(p['block'])}.")
        else:  # only
            p["mode"] = "manual"
            p["manual"] = resolved
            trader_prefs.tulis(p)
            send(f"👤 Mode <b>MANUAL</b> — cuma copy:\n"
                 + "\n".join("  • " + ringkas(w) for w in resolved)
                 + "\n\n<i>Balik normal: /trader auto</i>")
        return

    send("Sub-perintah gak dikenal. Pakai: /trader · block · unblock · only · auto")


def _cmd_minprice(arg):
    """Set lantai harga entry — skip bet LONGSHOT (harga receh = tiket lotre, hampir pasti kalah)."""
    from ..config import CopyTrade
    if not arg:
        cur = CopyTrade.MIN_ENTRY_PRICE
        txt = "OFF (bet semua harga)" if cur <= 0 else f"≥ ${cur} (skip longshot di bawah ini)"
        send(f"Min harga entry: <b>{txt}</b>\n"
             f"Set: /minprice 0.15 · Matiin: /minprice off\n"
             f"<i>Makin tinggi = makin skip longshot receh (peluang menang kecil).</i>")
        return
    if arg == "off":
        CopyTrade.MIN_ENTRY_PRICE = 0.0
        send("⚠️ Filter longshot OFF — bot bet semua harga (termasuk longshot recehan $0.0005).")
        return
    try:
        v = float(arg)
    except ValueError:
        send("Isi angka 0-1, mis. /minprice 0.15  atau  /minprice off")
        return
    CopyTrade.MIN_ENTRY_PRICE = max(0.0, min(0.9, v))
    send(f"✅ Min harga entry di-set <b>≥ ${CopyTrade.MIN_ENTRY_PRICE}</b>.\n"
         f"Bot bakal skip bet dengan harga di bawah itu (longshot lotre) — fokus market value.")


def _cmd_cap(arg):
    """Set / matiin hard cap ukuran order (rem terakhir di live)."""
    cur = config.MAX_ORDER_SIZE_ABSOLUTE
    if not arg:
        txt = "❌ OFF (gak ada batas)" if cur >= 1e11 else f"${round(cur,2)}/order"
        send(f"Hard cap: <b>{txt}</b>\n"
             f"Set: /cap 5 · Matiin: /cap off · Nyalain: /cap 1\n"
             f"<i>(order juga selalu dibatasi sizing, maks ${config.Common.MAX_PER_TRADE}/bet)</i>")
        return
    if arg == "off":
        config.MAX_ORDER_SIZE_ABSOLUTE = 1e12
        send("⚠️ <b>Hard cap OFF</b> — order gak dibatasi cap lagi.\n"
             f"<i>Masih dibatasi sizing (maks ${config.Common.MAX_PER_TRADE}/bet), tapi di LIVE "
             f"ini ngilangin rem terakhir. Restart bot = balik ke default.</i>")
        return
    try:
        v = float(arg)
    except ValueError:
        send("Isi angka, mis. /cap 5  atau  /cap off")
        return
    config.MAX_ORDER_SIZE_ABSOLUTE = max(0.01, v)
    send(f"✅ Hard cap di-set <b>${v}/order</b>.")


def _cmd_kelly(arg):
    """Toggle Kelly sizing. Off = flat sizing (gak diciutin — Kelly kadang 'terlalu takut')."""
    from ..config import CopyTrade
    if arg not in ("on", "off"):
        status = "ON (berbasis edge)" if CopyTrade.KELLY_ENABLED else f"OFF (flat {CopyTrade.FLAT_FRAC}×)"
        send(f"Kelly sizing: <b>{status}</b>\n"
             f"On: /kelly on · Off (flat): /kelly off\n"
             f"<i>Off = bet rata {CopyTrade.FLAT_FRAC}× MAX_PER_TRADE (${config.Common.MAX_PER_TRADE}), "
             f"gak diciutin walau harga mahal.</i>")
        return
    CopyTrade.KELLY_ENABLED = (arg == "on")
    if arg == "on":
        send("✅ <b>Kelly ON</b> — size berbasis edge (ciut/skip kalau harga gak ngasih edge).")
    else:
        flat = round(config.Common.MAX_PER_TRADE * CopyTrade.FLAT_FRAC, 2)
        send(f"🎯 <b>Kelly OFF</b> — flat sizing <b>${flat}</b>/bet (gak diciutin).\n"
             f"<i>Catatan: tanpa Kelly, proteksi 'jangan bet kalau gak ada edge' hilang. "
             f"Buat paper aman; di live lebih beresiko.</i>")


def _handle(text):
    parts = text.strip().split()
    cmd = parts[0].lower().lstrip("/").split("@")[0]  # /cmd@botname -> cmd
    arg = parts[1] if len(parts) > 1 else None

    if cmd in ("start", "help"):
        send(HELP)
    elif cmd == "status":
        send(_status_text())
    elif cmd == "ping":
        send("🏓 pong — bot hidup.")
    elif cmd == "scan":
        _enqueue("scan", _run_scan)
    elif cmd in ("arb", "arbitrage"):
        _enqueue("arb", _run_arb)
    elif cmd in ("copy", "copytrade"):
        _enqueue("copy", _run_copy)
    elif cmd == "evaluate":
        _enqueue("evaluate", _run_evaluate)
    elif cmd == "kapan":
        _enqueue("kapan", _run_kapan)
    elif cmd == "hunt":
        _enqueue("hunt", _run_hunt)
    elif cmd == "loop":
        try:
            minutes = max(5, int(arg)) if arg else 30
        except ValueError:
            minutes = 30
        _start_loop(minutes)
    elif cmd == "stop":
        _stop_loop()
    elif cmd == "mode":
        send("Mode sekarang: " + _mode_text())
    elif cmd == "live":
        _cmd_live(arg)
    elif cmd == "paper":
        _cmd_paper()
    elif cmd == "window":
        _cmd_window(arg)
    elif cmd in ("agresif", "aggressive"):
        _cmd_agresif(arg)
    elif cmd == "kelly":
        _cmd_kelly(arg)
    elif cmd == "cap":
        _cmd_cap(arg)
    elif cmd in ("maxprice", "harga"):
        _cmd_maxprice(arg)
    elif cmd in ("trader", "traders"):
        _cmd_trader(arg)
    elif cmd in ("minprice", "longshot"):
        _cmd_minprice(arg)
    elif cmd == "resolve":
        _cmd_resolve(arg)
    else:
        send(f"❓ Command tidak dikenal: /{html.escape(cmd)}\n{HELP}")


def _register_commands():
    cmds = [
        {"command": "status", "description": "status bot"},
        {"command": "scan", "description": "discovery market"},
        {"command": "arb", "description": "scan arbitrage"},
        {"command": "copy", "description": "copy-trade 1 pass"},
        {"command": "evaluate", "description": "cek win/loss"},
        {"command": "kapan", "description": "tanggal resolve taruhan aktif"},
        {"command": "hunt", "description": "siklus penuh sekali"},
        {"command": "loop", "description": "nyari peluang terus (menit)"},
        {"command": "stop", "description": "hentikan loop"},
        {"command": "mode", "description": "cek paper/live"},
        {"command": "live", "description": "pilih trader + aktifin trading beneran"},
        {"command": "paper", "description": "balik ke simulasi (aman)"},
        {"command": "window", "description": "window leaderboard (1d/7d/30d/all)"},
        {"command": "agresif", "description": "paper: ikut bet banyak (on/off)"},
        {"command": "kelly", "description": "sizing Kelly on/off (off=flat)"},
        {"command": "resolve", "description": "copy market resolve <= N hari"},
        {"command": "maxprice", "description": "skip favorit (harga > n)"},
        {"command": "minprice", "description": "skip longshot (harga < n)"},
        {"command": "trader", "description": "pilih/buang trader yg di-copy"},
        {"command": "cap", "description": "hard cap order (n / off)"},
        {"command": "ping", "description": "cek bot hidup"},
        {"command": "help", "description": "daftar command"},
    ]
    try:
        requests.post(_api("setMyCommands"), json={"commands": cmds}, timeout=10)
    except Exception:
        pass


def _start_health_server():
    """
    Kalau env PORT diset (mis. Render Web Service), nyalain HTTP health endpoint
    di thread terpisah. Buat Render Background Worker, PORT gak ada -> di-skip.
    """
    import os
    port = os.environ.get("PORT")
    if not port:
        return
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"polybot telegram control OK")

        def log_message(self, *a):
            pass  # jangan spam log

    def serve():
        try:
            HTTPServer(("0.0.0.0", int(port)), H).serve_forever()
        except Exception as e:
            print(f"health server error: {e}")

    threading.Thread(target=serve, daemon=True).start()
    print(f"🩺 health server di port {port}")


def run():
    """Mulai listener long-polling. Blocking; Ctrl+C buat stop."""
    global _CHAT
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        print("❌ TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID belum diset di .env.")
        return
    _CHAT = str(config.TELEGRAM_CHAT_ID)
    _start_health_server()

    # verifikasi token
    try:
        me = requests.get(_api("getMe"), timeout=10).json()
        bot_name = me.get("result", {}).get("username", "?")
    except Exception as e:
        print(f"❌ Gagal konek Telegram: {e}")
        return

    # DB dulu, SEBELUM worker jalan: gabungin baris yang ketinggalan di snapshot
    # git (ditulis listener sebelumnya setelah commit terakhirnya) biar dedup
    # gak nge-bet ulang posisi yang udah di-bet. Penangkap sinyal cuma bisa
    # dipasang dari main thread, makanya di sini.
    from . import db
    db.pasang_penangkap_sinyal()
    pulih = db.pulihkan()
    print(f"💾 penyimpanan: {pulih}")

    threading.Thread(target=_job_worker, daemon=True).start()
    _register_commands()

    # Buang command BASI biar gak ke-eksekusi ulang tiap restart — TAPI jangan
    # buang yang baru. Listener restart tiap ~5-6 jam dan butuh ~40 detik buat
    # naik lagi; command yang kamu kirim pas jeda itu dulu dibuang diam-diam
    # (offset=-1 = lompatin semua) sehingga bot kelihatan "gak nyahut" dan kamu
    # ngetik ulang. Sekarang yang umurnya <= 5 menit tetep dijalanin.
    offset, tertunda = None, []
    try:
        old = requests.get(_api("getUpdates"), params={"timeout": 0}, timeout=15).json()
        res = old.get("result", [])
        if res:
            offset = res[-1]["update_id"] + 1
            batas = time.time() - 300
            for u in res:
                msg = u.get("message") or {}
                if (msg.get("date") or 0) < batas:
                    continue
                if str(msg.get("chat", {}).get("id", "")) != _CHAT:
                    continue      # chat lain: diabaikan, sama kaya loop utama
                if msg.get("text"):
                    tertunda.append(msg["text"])
    except Exception:
        pass

    print(f"🤖 Telegram control aktif sebagai @{bot_name}. Kirim /help di chat kamu.")
    if pulih.get("mode") == "db":
        info_db = (f"💾 DB: +{pulih.get('riwayat_ditambah', 0)} baris riwayat"
                   f", {pulih.get('dampak_berubah', 0)} dampak dari ekor DB")
    else:
        info_db = f"💾 mode git ({html.escape(str(pulih.get('alasan', ''))[:80])})"
    send(f"🤖 <b>polybot control ONLINE</b>\n{info_db}\nKirim /help buat lihat command.")

    # AUTO-LOOP: kalau di-set, mulai loop otomatis pas boot biar nyambung terus
    # walau listener restart (mis. di GitHub Actions ~tiap 5,5 jam). Tanpa ini,
    # loop selalu balik OFF tiap restart karena state-nya cuma di memori proses.
    if config.AUTO_LOOP_MIN and config.AUTO_LOOP_MIN > 0:
        _start_loop(max(5, config.AUTO_LOOP_MIN))

    # command yang masuk pas listener lagi restart (lihat catatan di atas)
    if tertunda:
        send(f"📨 {len(tertunda)} command ketinggalan pas restart — gw jalanin sekarang.")
        for t in tertunda:
            _handle(t)

    while True:
        try:
            r = requests.get(_api("getUpdates"),
                             params={"timeout": 25, "offset": offset}, timeout=35).json()
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                msg = u.get("message") or u.get("edited_message") or {}
                chat_id = str(msg.get("chat", {}).get("id", ""))
                text = msg.get("text", "")
                if not text:
                    continue
                if chat_id != _CHAT:
                    continue  # abaikan chat lain (keamanan)
                _handle(text)
        except KeyboardInterrupt:
            print("\n👋 stop.")
            send("👋 polybot control OFFLINE.")
            return
        except Exception:
            time.sleep(3)  # network hiccup — coba lagi
