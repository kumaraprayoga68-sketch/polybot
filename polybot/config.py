"""
Konfigurasi terpusat untuk polybot — hasil unifikasi 5 bot Polymarket
(multi-trader-bot, polymarket-bot, poly-ai, market-scanner-bot, 9router).

Semua tuning parameter dari bot-bot lama dikumpulkan di sini, dikelompokkan per
strategi. Kredensial dibaca dari environment (.env) — TIDAK pernah di-hardcode.

⚠️ Ini eksperimen pribadi, BUKAN financial advice. Trading prediction market ada
resiko rugi total. Default SEMUA strategi = paper trading (simulasi).
"""
import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass


def _env_bool(name, default=False):
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name, default):
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


# ── ENDPOINT PUBLIK (tanpa auth) ──────────────────────────────────────────────
GAMMA_URL       = "https://gamma-api.polymarket.com/markets"
CLOB_HOST       = "https://clob.polymarket.com"
DATA_API        = "https://data-api.polymarket.com"
# lb-api.polymarket.com DIRETIRE ~15 Okt 2026 (balikin {"error": "...has been
# retired. Use https://data-api.polymarket.com/v2/leaderboard instead."}).
# Matinya senyap: api._get nelen error jadi list kosong -> "gak ada trader lolos
# screening" -> bot berhenti bet 15-30 Okt tanpa error apa pun.
LEADERBOARD_URL = "https://data-api.polymarket.com/v2/leaderboard"

# ── KREDENSIAL (dari .env, cuma perlu buat LIVE trading) ───────────────────────
PRIVATE_KEY    = os.getenv("PRIVATE_KEY", "")
FUNDER_ADDRESS = os.getenv("FUNDER_ADDRESS", "")
CHAIN_ID       = 137            # Polygon mainnet
SIGNATURE_TYPE = 1              # proxy wallet

# Narasi opsional (AI) — kalau kosong, narasi di-skip, keputusan tetap deterministik.
GROQ_API_KEY   = os.getenv("GROQ_API_KEY", "")

# Alert Telegram (opsional) — dipakai semua strategi buat notif sinyal/peluang.
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID", "")

# Dashboard Vercel (opsional) — tiap event tercatat juga di-push ke sini buat
# dipantau live dari web. Kosongkan buat matiin (tetap ada CSV lokal + Telegram).
POLYBOT_DASHBOARD_URL = os.getenv("POLYBOT_DASHBOARD_URL", "")

# Sumber SCORECARD resmi = riwayat.csv yang di-commit CI ke GitHub (sama sumbernya
# dengan dashboard). Dipakai /evaluate biar angka konsisten lintas Telegram+dashboard,
# gak ketuker sama file lokal tiap mesin.
POLYBOT_HISTORY_URL = os.getenv(
    "POLYBOT_HISTORY_URL",
    "https://raw.githubusercontent.com/kumaraprayoga68-sketch/polybot/main/data/riwayat.csv")

# Auto-loop: kalau > 0, listener Telegram (`polybot telegram`) otomatis MULAI loop
# hunt tiap N menit saat boot — biar loop nyambung terus walau listener restart
# (state loop in-memory ilang tiap restart). 0 = mati (loop cuma via /loop manual).
AUTO_LOOP_MIN = int(_env_float("AUTO_LOOP_MIN", 0))


class Common:
    """Setting global lintas strategi."""
    SIMULASI_MODE = _env_bool("SIMULASI_MODE", True)   # True = paper trading (default aman)
    BUDGET        = _env_float("BUDGET", 100.0)         # modal (simulasi) total
    MAX_PER_TRADE = _env_float("MAX_PER_TRADE", 5.0)    # size maksimal per posisi
    DATA_DIR      = os.getenv("POLYBOT_DATA_DIR", "data")


class CopyTrade:
    """Copy-trading consensus (dari multi-trader-bot + polymarket-bot)."""
    ENABLED             = _env_bool("COPYTRADE_ENABLED", True)
    SINGLE_TRADER_MODE  = _env_bool("SINGLE_TRADER_MODE", False)  # True=copy 1 trader terbaik
    AUTO_PILIH_TRADER   = _env_bool("AUTO_PILIH_TRADER", True)    # scan leaderboard otomatis
    DAFTAR_TRADER_MANUAL = [w for w in os.getenv("TRADER_WALLETS", "").split(",") if w.strip()]
    CHECK_INTERVAL      = int(_env_float("COPYTRADE_INTERVAL", 60))    # detik antar cek posisi
    SKOR_THRESHOLD      = _env_float("SKOR_THRESHOLD", 5.0)            # skor >= ini -> IKUT
    MIN_WIN_RATE_PNL    = _env_float("MIN_WIN_RATE_PNL", 55.0)
    MIN_NET_PNL         = _env_float("MIN_NET_PNL", 0.0)
    MAX_HARI_KE_RESOLVE = int(_env_float("MAX_HARI_KE_RESOLVE", 90))
    TOP_N_TRADER        = int(_env_float("TOP_N_TRADER", 5))
    LEADERBOARD_WINDOW  = os.getenv("LEADERBOARD_WINDOW", "30d")  # 1d / 7d / 30d / all
    # --- MODE AGRESIF (khusus PAPER, buat ngumpulin data biar gak skip mulu) ---
    # Cuma aktif kalau SIMULASI_MODE=True. Di live, otomatis balik selektif (aman).
    AGGRESSIVE          = _env_bool("COPYTRADE_AGGRESSIVE", False)
    AGG_MIN_WIN_RATE    = _env_float("AGG_MIN_WIN_RATE", 40.0)   # screening dilonggarin
    AGG_MAX_BETS        = int(_env_float("AGG_MAX_BETS", 10))    # cap IKUT per siklus (anti-flood)
    # --- Kelly sizing on/off ---
    # True  = Kelly (size berbasis edge; ciut/skip kalau harga gak ngasih edge = "penakut")
    # False = flat sizing (bet rata FLAT_FRAC * MAX_PER_TRADE, gak diciutin Kelly)
    KELLY_ENABLED       = _env_bool("KELLY_ENABLED", True)
    FLAT_FRAC           = _env_float("FLAT_FRAC", 0.5)           # fraksi flat size (0-1) saat Kelly off / fallback
    # Skip bet FAVORIT: kalau harga outcome > ini, gak di-bet (untung recehan, rugi penuh).
    # 1.0 = filter mati (bet semua harga). 0.85 = cuma bet market "value".
    MAX_ENTRY_PRICE     = _env_float("MAX_ENTRY_PRICE", 0.85)
    # Skip bet UNDERDOG: kalau harga outcome < ini, gak di-bet. 0.0 = filter mati.
    # 0.15 = cuma buang longshot ekstrem (bola antah-berantah harga $0.0005).
    # Riwayat: sempat dinaikin ke 0.50 (2 Agu) karena zona <$0.50 keliatan bocor,
    # tapi uji BERSIH-nya gagal — zona 0.50-0.85 yang diprediksi untung malah
    # -$31 di 3.480 bet (t=-0.28). Dibalikin ke 0.15 pada 13 Agu.
    MIN_ENTRY_PRICE     = _env_float("MIN_ENTRY_PRICE", 0.15)
    # --- ZONA BAYANGAN: eksperimen yang aturannya DITULIS DULUAN (11 Nov 2026) ---
    # Sinyal yang harganya di [BLOK_ZONA_MIN, BLOK_ZONA_MAX) gak di-bet, tapi
    # dicatat sebagai aksi="bayangan" (lengkap dengan size seandainya ikut) lalu
    # dievaluasi kayak bet biasa -> baris "hasil_bayangan". Gak makan plafon
    # eksposur, gak masuk PnL/dashboard (resolved dikosongin), tapi zona-nya
    # tetep bisa diukur.
    #
    # Kenapa zona ini: 0.30-0.50 minus di SEMUA periode yang dicek -- Jul-Sep
    # n=11.761 z=-1.17 -$320, dan tiap minggu sejak Okt z negatif (5 dari 5),
    # minggu 4-11 Nov n=46 menang 7 vs tersirat 18.8 (z=-3.57). Total -$443.
    # Tapi INGET catatan MIN_ENTRY_PRICE di atas: zona yang keliatan bagus/jelek
    # pas dipilih sambil liat data pernah gagal pas diuji bersih. Makanya bukan
    # dibuang diam-diam -- tetep diukur.
    #
    # ATURAN PUTUS (jangan diubah setelah liat hasilnya):
    #   setelah >= 300 hasil_bayangan DAN eksperimen udah jalan >= 14 hari
    #   (mulai 2026-11-11, jadi paling cepet 2026-11-25), hitung
    #   z = (menang - jumlah harga) / sqrt(jumlah harga*(1-harga)).
    #   Kenapa syarat 14 hari (ditambah 12 Nov, waktu baru 41 hasil, z=+0.53 --
    #   belum nunjuk arah apa-apa, jadi ini BUKAN ngakalin hasil): bayangan masuk
    #   ~20/jam, 300 kekumpul dalam sehari-dua. Itu isinya cuma 1-2 malam
    #   pertandingan yang sama -> bet-nya gak independen -> z keliatan lebih
    #   yakin dari aslinya. 2 minggu = banyak hari pertandingan yang beda.
    #     z <= -1.0  -> blokir permanen (zona ini emang bocor).
    #     z >  -1.0  -> buka lagi (BLOK_ZONA="" ), kemarin cuma apes.
    #
    # PUTUSAN (4 Des 2026): BLOKIR PERMANEN. Dicatat jujur, termasuk cacatnya:
    #   aturan di atas gak nyebut KAPAN z dihitung, dan gak ada yang ngecek pas
    #   syaratnya pertama kepenuhi.
    #     25 Nov (hari ke-14) : n=12.827  z=-0.77 -> kalau dipake = BUKA LAGI
    #     4 Des  (hari ke-23) : n=21.331  z=-2.09 -> BLOKIR PERMANEN
    #   z per minggu: -1.18 / -0.13 / -1.62 / -1.60 (4 dari 4 minus), ROI
    #   bayangan -1.69% dari modal-seandainya $44.584. User milih pakai semua
    #   data sampai 4 Des (hari itu dipilih karena user minta cek, bukan karena
    #   angkanya). Bacaan ketat (25 Nov) bakal bilang sebaliknya -- jadi kalau
    #   nanti mau ditinjau ulang, itu alasan yang sah.
    #   Pelajaran buat eksperimen berikutnya: tulis TANGGAL putusan pasti.
    #
    # Format "0.30-0.50". String kosong = gak ada zona yang diblok.
    BLOK_ZONA           = os.getenv("BLOK_ZONA", "0.30-0.50")
    # True = mode EKSPERIMEN (sinyal zona dicatat "bayangan" + dievaluasi).
    # False = blokir BIASA kayak filter harga lain (dicatat skip_harga). Sejak
    # putusan 4 Des: False.
    BAYANGAN_AKTIF      = _env_bool("BAYANGAN_AKTIF", False)
    # --- UKURAN BET: berbasis SHARE, bukan dolar ---
    # Polymarket minimum 5 SHARE per order (bukan 5 dolar), jadi biaya minimum =
    # 5 x harga: $0.75 di harga $0.15, tapi $4.25 di harga $0.85. Bet flat $2.50
    # yang lama cuma dapet 2.5/harga share -> DITOLAK di 61% market (semua yang
    # harganya > $0.50). Baru ketahuan pas cek API, gak kelihatan di paper.
    #
    # Bonus: share tetap bikin bobot tiap bet ADIL. Dolar tetap kasih jauh lebih
    # banyak share ke bet murah (2.5/0.15 = 17 share vs 2.5/0.85 = 3), jadi hasil
    # keseluruhan didominasi taruhan longshot.
    SIZING_MODE         = os.getenv("SIZING_MODE", "share")      # "share" | "dolar"
    BET_SHARES          = _env_float("BET_SHARES", 5.0)          # share per bet
    MIN_SHARES          = _env_float("MIN_SHARES", 5.0)          # lantai dari Polymarket
    # --- REM EKSPOSUR KERAS ---
    # Batas TOTAL duit yang lagi nyangkut di posisi BELUM resolve. Bukan batas
    # per-bet (itu MAX_PER_TRADE) dan bukan batas harian — ini plafon kumulatif:
    # duit baru bisa dipakai lagi setelah posisi lama resolve.
    #
    # Kenapa perlu: bot gak nunggu bet selesai sebelum bet lagi. Modal nyangkut
    # rata-rata 29 jam (10% > 134 jam), jadi posisi numpuk. Tanpa rem ini,
    # eksposur pernah tembus $5.120. Hukum Little: posisi terbuka = laju x lama
    # nyangkut -- MEMBATASI LAJU TIDAK CUKUP, karena lama nyangkut di luar kendali.
    MAX_EKSPOSUR        = _env_float("MAX_EKSPOSUR", 100.0)      # 0 = rem mati


class Arbitrage:
    """YES+NO arbitrage scanner/executor (dari poly-ai + 9router)."""
    ENABLED           = _env_bool("ARB_ENABLED", True)
    MIN_EDGE_PCT      = _env_float("ARB_MIN_EDGE_PCT", 5.0)   # buffer fee (bukan presisi!)
    MIN_LIQUIDITY_USD = _env_float("ARB_MIN_LIQUIDITY", 500.0)
    SCAN_INTERVAL_MIN = _env_float("ARB_SCAN_INTERVAL_MIN", 5.0)
    MAX_MARKET        = int(_env_float("ARB_MAX_MARKET", 2000))
    PAGE_SIZE         = 500
    SCAN_WORKERS      = 6


class Scanner:
    """Market discovery by keyword category (dari market-scanner-bot)."""
    ENABLED           = _env_bool("SCANNER_ENABLED", True)
    MIN_VOLUME_USD    = _env_float("SCANNER_MIN_VOLUME", 10000.0)
    SCAN_INTERVAL_MIN = _env_float("SCANNER_INTERVAL_MIN", 15.0)
    CATEGORIES        = [c.strip() for c in os.getenv(
        "SCANNER_CATEGORIES", "sports,politics,crypto").split(",") if c.strip()]


# ── HARD SAFETY CAP (independen dari config manapun di atas) ───────────────────
# Cap absolut ukuran order live. Gak bisa dilewati parameter apapun.
MAX_ORDER_SIZE_ABSOLUTE = _env_float("MAX_ORDER_SIZE_ABSOLUTE", 5.0)

# Gate kedua buat live trading (selain SIMULASI_MODE=False). DUA-DUANYA harus aktif.
LIVE_TRADING_ENABLED = _env_bool("LIVE_TRADING_ENABLED", False)
