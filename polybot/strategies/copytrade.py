"""
Strategi COPY-TRADE consensus — inti dari multi-trader-bot + polymarket-bot.

Pipeline:
 1. Pilih trader: auto (screening leaderboard by net PnL gabungan) atau manual.
 2. Monitor posisi tiap trader (data-api). Deteksi posisi BARU.
 3. Sinyal = consensus 2+ trader di market+outcome yang sama, ATAU 1 trader di
    SINGLE_TRADER_MODE.
 4. Keputusan IKUT/SKIP = FORMULA deterministik (scoring.py), bukan AI.
 5. Kalau IKUT -> Kelly (kelly.py) tentukan size berbasis edge (harga live).
 6. Eksekusi paper/live (executor, triple-gated). Semua dicatat (tracker).
"""
import math
import time
from datetime import datetime, timezone

from ..core import dampak, api, executor, scoring, kelly, tracker, notify, trader_pnl, trader_prefs
from ..config import CopyTrade, Common


def _hari_ke_resolve(end_date):
    """Berapa hari lagi market resolve dari sekarang. None kalau tanggal gak kebaca."""
    if not end_date:
        return None
    try:
        d = datetime.strptime(str(end_date)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return (d - datetime.now(timezone.utc).date()).days


def _agresif():
    """Mode agresif CUMA aktif kalau paper. Di live, selalu False (balik selektif)."""
    return CopyTrade.AGGRESSIVE and Common.SIMULASI_MODE


def pilih_trader():
    """Balikin (daftar_wallet, performa_map). Auto screening atau manual list."""
    if not CopyTrade.AUTO_PILIH_TRADER and CopyTrade.DAFTAR_TRADER_MANUAL:
        wallets = CopyTrade.DAFTAR_TRADER_MANUAL
    else:
        print(f"🔍 [copytrade] scan leaderboard ({CopyTrade.LEADERBOARD_WINDOW}) + screening net PnL…")
        lb = api.leaderboard(window=CopyTrade.LEADERBOARD_WINDOW, limit=100)
        kandidat = []
        for row in lb:
            # user_id = nama field di data-api /v2/leaderboard (endpoint baru);
            # sisanya nama lama lb-api, disimpen biar kompatibel.
            addr = (row.get("user_id") or row.get("proxyWallet") or row.get("wallet")
                    or row.get("address") or row.get("user"))
            if addr:
                kandidat.append(addr)
        # Screening 50 (bukan 20): trader win-rate tinggi di puncak leaderboard banyak
        # yang jangka-panjang/nganggur — posisinya kebuang filter resolve. Yang lebih
        # dalam justru ada yang main market pendek (kepake). Pool lebar + TOP_N besar
        # = ada trader lain buat dibandingin, bukan cuma 1.
        wallets = kandidat[:100] or CopyTrade.DAFTAR_TRADER_MANUAL

    # preferensi user dari Telegram (/trader): mode manual + blocklist. Persisten,
    # jadi gak ilang tiap listener restart.
    sebelum = len(wallets)
    wallets = trader_prefs.terapkan(wallets)
    p = trader_prefs.baca()
    if p["mode"] == "manual" and p["manual"]:
        print(f"👤 mode MANUAL: cuma copy {len(p['manual'])} trader pilihan.")
    if p["block"]:
        print(f"🚫 blocklist: {sebelum - len(wallets)} trader dibuang ({len(p['block'])} di daftar blok).")

    # paper agresif: screening dilonggarin biar cukup trader lolos (ada bahan buat bet)
    if _agresif():
        min_wr, min_pnl = CopyTrade.AGG_MIN_WIN_RATE, -1e18
    else:
        min_wr, min_pnl = CopyTrade.MIN_WIN_RATE_PNL, CopyTrade.MIN_NET_PNL
    lolos, _ = trader_pnl.screening(
        wallets, min_closed=5, min_net_pnl=min_pnl, min_win_rate=min_wr)
    # Urutan: AKTIVITAS dulu (total_closed), bukan win-rate.
    # Alasannya terukur: urut by win-rate milih trader SELEKTIF — 10 dari 16 yang
    # lolos ternyata NOL posisi aktif, jadi gak ada yang bisa ditiru dan satu
    # trader mendominasi 62% sinyal. Ambang win-rate di screening() udah jaga
    # kualitas; urutan ini yang mastiin trader-nya beneran main.
    lolos.sort(key=lambda t: (t.get("total_closed", 0), t["win_rate"]), reverse=True)
    lolos = lolos[:CopyTrade.TOP_N_TRADER]

    performa = {t["wallet"]: t for t in lolos}
    if lolos:
        print(f"✅ {len(lolos)} trader lolos screening:")
        for t in lolos:
            print(f"   {t['wallet'][:10]}… wr {t['win_rate']:.0f}% "
                  f"net ${t['net_pnl']:,.0f} ({t['total_closed']} closed)")
    else:
        print("⚠️ Gak ada trader lolos screening saat ini.")
    return [t["wallet"] for t in lolos], performa


def _snapshot_posisi(wallet):
    """Map { (conditionId, outcome): posisi } dari posisi AKTIF trader."""
    snap = {}
    for p in api.trader_positions(wallet, limit=200):
        try:
            cur = float(p.get("curPrice", -1))
        except (TypeError, ValueError):
            continue
        if cur in (0.0, 1.0):
            continue  # sudah resolve, bukan sinyal aktif
        cid = p.get("conditionId", "")
        outcome = p.get("outcome", "")
        if cid and outcome:
            snap[(cid, outcome)] = {
                "market": p.get("title", p.get("question", "N/A")),
                "harga": cur if cur > 0 else None,
                "end_date": p.get("endDate", ""),
                # 'asset' = token_id CLOB. Dibawa biar pengukuran dampak harga
                # nanti cukup 1 panggilan (/midpoint), gak perlu lookup market.
                "token_id": p.get("asset", ""),
            }
    return snap


# Rem eksposur: duit yang lagi nyangkut di posisi BELUM resolve. Dihitung SEKALI
# per siklus (baca riwayat ~170rb baris), lalu ditambah tiap bet baru dalam siklus
# yang sama -- kalau dihitung ulang per bet, tiap siklus baca file puluhan kali.
_rem = {"eksposur": None, "ditolak": 0}


def _zona_blok():
    """(min, max) dari CopyTrade.BLOK_ZONA, atau None kalau eksperimen mati/format aneh.

    Format aneh SENGAJA = mati + teriak di log, bukan crash: salah ketik env var
    jangan sampai bikin listener 24/7 tumbang.
    """
    teks = (CopyTrade.BLOK_ZONA or "").strip()
    if not teks:
        return None
    try:
        lo, hi = (float(x) for x in teks.split("-"))
    except ValueError:
        print(f"  ⚠️  BLOK_ZONA={teks!r} gak kebaca (format: 0.30-0.50) — zona bayangan MATI")
        return None
    return (lo, hi) if lo < hi else None


def di_zona_blok(harga):
    """True kalau harga masuk [min, max) zona bayangan. Batas bawah ikut, atas enggak
    -- sama persis kayak pembagian zona di dashboard (0.50 masuk zona 0.50-0.70)."""
    z = _zona_blok()
    if z is None or harga is None:
        return False
    try:
        return z[0] <= float(harga) < z[1]
    except (TypeError, ValueError):
        return False

# Alert bet DIKUMPULIN dulu, dikirim SEKALI per siklus. Dulu 1 pesan per bet:
# pernah 25 bet di menit yang sama = 25 pesan beruntun -> Telegram 429 -> pesannya
# ilang DAN balasan command kamu ketahan selama jeda hukuman (bot kelihatan lemot).
# Satu ringkasan juga jauh lebih enak dibaca di HP.
_alert_bet = []


def _aman_md(s):
    """Buang karakter yang bikin Telegram Markdown gagal parse.

    Kalau satu judul market ada '*' / '_' / '`', Telegram nolak SELURUH pesan
    (400 can't parse entities). Dulu yang ilang paling 1 alert; sekarang satu
    pesan isi sampai 25 bet, jadi satu judul nakal bisa ngilangin semuanya.
    Jarang (12 dari 197rb baris riwayat, semuanya "Hapoel Be`er Sheva") tapi
    murah banget buat dijagain.
    """
    return "".join(c for c in s if c not in "*_[]`")


def _kirim_alert_bet():
    """Kirim satu ringkasan bet untuk siklus ini, lalu kosongin antrian."""
    if not _alert_bet:
        return
    n = len(_alert_bet)
    total = sum(s for _, s in _alert_bet)
    baris = [b for b, _ in _alert_bet[:15]]
    if n > 15:
        baris.append(f"… dan {n - 15} bet lagi")
    baris.append(f"Total: ${total:,.2f}")
    notify.alert_sinyal(f"✅ {n} copy-trade bet", baris)
    _alert_bet.clear()


def eksposur_terbuka():
    """Total $ di posisi yang masih HIDUP (belum resolve DAN masih mungkin resolve).

    Posisi ZOMBIE tidak dihitung. Zombie = end_date lewat > _ZOMBIE_HARI tapi
    market gak pernah settle; evaluate.py sengaja berhenti ngecek yang begini,
    jadi mereka TIDAK AKAN PERNAH dapat baris 'hasil'. Kalau ikut dihitung,
    eksposur gak pernah turun dan rem nyekek bot selamanya -- persis yang kejadian
    9-30 Okt 2026: 247 zombie senilai $629 bikin plafon $100 mentok permanen,
    nol bet selama 21 hari.
    """
    from datetime import date
    from ..core import tracker
    from ..core.evaluate import _ZOMBIE_HARI
    ikut, selesai = {}, set()
    try:
        for r in tracker.baca_semua():
            if r.get("strategi") != "copytrade":
                continue
            k = (r.get("condition_id"), r.get("outcome"))
            if r.get("aksi") == "ikut":
                try:
                    ikut[k] = (float(r.get("size_usd") or 0), r.get("end_date") or "")
                except (TypeError, ValueError):
                    pass
            elif r.get("aksi") == "hasil":
                selesai.add(k)
    except Exception as e:
        print(f"  ⚠️  gagal hitung eksposur ({e}) — rem dimatiin siklus ini")
        return None

    hari_ini, total, zombie = date.today(), 0.0, 0
    for k, (nilai, end) in ikut.items():
        if k in selesai:
            continue
        try:
            if (hari_ini - date.fromisoformat(end[:10])).days > _ZOMBIE_HARI:
                zombie += 1
                continue            # market mati -> bukan eksposur hidup
        except ValueError:
            pass                    # end_date kosong/aneh -> tetap dihitung (aman)
        total += nilai
    if zombie:
        print(f"  \U0001f9df {zombie} posisi zombie diabaikan dari hitungan eksposur.")
    return total


def _evaluasi_sinyal(cid, outcome, info, pendukung, performa):
    """
    Skor + keputusan + (kalau IKUT) sizing + eksekusi. Dicatat ke tracker.
    Balikin True kalau nge-bet (IKUT), False kalau skip — buat cap per siklus.
    """
    if tracker.sudah_dievaluasi(cid, outcome):
        return False

    # filter harga: bet cuma di BAND "value" [MIN, MAX].
    #  - di atas MAX = FAVORIT (untung recehan, rugi penuh).
    #  - di bawah MIN = LONGSHOT (tiket lotre, hampir pasti kalah).
    # MAX_ENTRY_PRICE >= 1 dan MIN_ENTRY_PRICE <= 0 = filter mati.
    harga = info.get("harga")
    if harga is not None:
        if CopyTrade.MAX_ENTRY_PRICE < 1 and harga > CopyTrade.MAX_ENTRY_PRICE:
            tracker.catat("copytrade", "skip_harga", market=info["market"][:60], condition_id=cid,
                          outcome=outcome, harga=harga, end_date=info.get("end_date", ""),
                          keterangan=f"harga {harga} > maxprice {CopyTrade.MAX_ENTRY_PRICE} (favorit)")
            print(f"  ⏭️  SKIP(harga) {info['market'][:42]} — ${harga} > {CopyTrade.MAX_ENTRY_PRICE} (favorit recehan)")
            return False
        if CopyTrade.MIN_ENTRY_PRICE > 0 and harga < CopyTrade.MIN_ENTRY_PRICE:
            tracker.catat("copytrade", "skip_harga", market=info["market"][:60], condition_id=cid,
                          outcome=outcome, harga=harga, end_date=info.get("end_date", ""),
                          keterangan=f"harga {harga} < minprice {CopyTrade.MIN_ENTRY_PRICE} (longshot)")
            print(f"  ⏭️  SKIP(harga) {info['market'][:42]} — ${harga} < {CopyTrade.MIN_ENTRY_PRICE} (longshot lotre)")
            return False
        # Zona yang diblok PERMANEN (putusan 4 Des 2026, lihat config BLOK_ZONA).
        # Kalau mode eksperimen nyala, zona dicek belakangan (setelah sizing) dan
        # dicatat "bayangan" -- lihat bawah.
        if not CopyTrade.BAYANGAN_AKTIF and di_zona_blok(harga):
            tracker.catat("copytrade", "skip_harga", market=info["market"][:60], condition_id=cid,
                          outcome=outcome, harga=harga, end_date=info.get("end_date", ""),
                          keterangan=f"harga {harga} di zona blok {CopyTrade.BLOK_ZONA}")
            print(f"  ⏭️  SKIP(harga) {info['market'][:42]} — ${harga} di zona blok {CopyTrade.BLOK_ZONA}")
            return False

    agresif = _agresif()

    if CopyTrade.SINGLE_TRADER_MODE or agresif:
        perf = performa.get(pendukung[0], {})
        skor = scoring.skor_single_trader(perf)
    else:
        perf_list = [performa[w] for w in pendukung if w in performa]
        skor = scoring.skor_consensus(perf_list, len(pendukung))

    # paper agresif: threshold 0 -> semua sinyal yang lolos screening = IKUT
    threshold = 0 if agresif else CopyTrade.SKOR_THRESHOLD
    keputusan = scoring.keputusan_dari_skor(skor, threshold)

    if keputusan == "SKIP":
        tracker.catat("copytrade", "skip", market=info["market"][:60], condition_id=cid,
                      outcome=outcome, harga=harga, skor=skor, end_date=info.get("end_date", ""),
                      keterangan=f"{len(pendukung)} trader")
        print(f"  ⏭️  SKIP {info['market'][:45]} — skor {skor} < {threshold}")
        return False

    # sizing: Kelly (berbasis edge) ATAU flat (kalau Kelly di-off)
    wr = sum(performa[w]["win_rate"] for w in pendukung if w in performa) / max(1, len(pendukung))
    if CopyTrade.KELLY_ENABLED:
        frac = kelly.kelly_fraction(wr, harga)
        if frac <= 0 and agresif:
            frac = CopyTrade.FLAT_FRAC   # paper agresif: flat fallback biar tetap ada bet
    else:
        frac = CopyTrade.FLAT_FRAC       # Kelly off -> flat sizing (gak diciutin)
    if CopyTrade.SIZING_MODE == "share":
        # Beli sejumlah SHARE, biayanya nyesuain harga (share x harga). Kelly cuma
        # nyekala jumlah share-nya. Lantai MIN_SHARES wajib: di bawah itu order
        # ditolak Polymarket.
        share = CopyTrade.BET_SHARES * (frac / CopyTrade.FLAT_FRAC if CopyTrade.FLAT_FRAC else 1)
        share = max(CopyTrade.MIN_SHARES, share)
        # Bulatkan ke ATAS ke sen terdekat. round() biasa bisa bikin share turun
        # sedikit di bawah minimum (5 x $0.605 = $3.025 -> $3.02 = 4.99 share) dan
        # order ditolak exchange.
        size = math.ceil(share * harga * 100) / 100
    else:
        size = round(Common.MAX_PER_TRADE * frac, 2)   # cara lama: dolar tetap
    if size <= 0:
        tracker.catat("copytrade", "skip_kelly", market=info["market"][:60], condition_id=cid,
                      outcome=outcome, harga=harga, skor=skor, end_date=info.get("end_date", ""),
                      keterangan="Kelly=0 (harga gak ngasih edge)")
        print(f"  ⏭️  SKIP(Kelly) {info['market'][:45]} — harga ${harga} gak ada edge")
        return False

    # ZONA BAYANGAN (lihat CopyTrade.BLOK_ZONA). Dicek SETELAH skor & sizing, bukan
    # bareng filter harga di atas: yang mau diukur itu "bet yang BENERAN bakal
    # kejadian" di zona ini. Kalau dicek duluan, sinyal yang toh bakal di-SKIP
    # skor/Kelly ikut kecatat dan ngotorin sampelnya.
    # Dicek SEBELUM rem eksposur: bayangan gak makan plafon, dan pengukurannya
    # gak boleh bolong cuma gara-gara plafon lagi penuh.
    if CopyTrade.BAYANGAN_AKTIF and di_zona_blok(harga):
        tracker.catat("copytrade", "bayangan", market=info["market"][:60], condition_id=cid,
                      outcome=outcome, harga=harga, size_usd=size, skor=skor,
                      end_date=info.get("end_date", ""),
                      trader="|".join(pendukung),
                      keterangan=f"zona blok {CopyTrade.BLOK_ZONA} · seandainya ikut "
                                 f"({len(pendukung)} trader)")
        print(f"  👻 BAYANGAN {info['market'][:42]} '{outcome}' @ ${harga} "
              f"— zona {CopyTrade.BLOK_ZONA} diblok, dicatat buat diukur")
        return False

    # REM EKSPOSUR: tolak kalau bikin total posisi terbuka lewat plafon. Dicek
    # di sini (bukan di satu_siklus) karena size baru ketahuan setelah sizing.
    if CopyTrade.MAX_EKSPOSUR > 0 and _rem["eksposur"] is not None:
        if _rem["eksposur"] + size > CopyTrade.MAX_EKSPOSUR:
            _rem["ditolak"] += 1
            return False

    hasil = executor.place_market_buy(cid, outcome, size)
    if CopyTrade.MAX_EKSPOSUR > 0 and _rem["eksposur"] is not None:
        _rem["eksposur"] += size
    tag = " [agresif]" if agresif else ""
    tracker.catat("copytrade", "ikut", market=info["market"][:60], condition_id=cid,
                  outcome=outcome, harga=harga, size_usd=size, skor=skor,
                  end_date=info.get("end_date", ""),
                  trader="|".join(pendukung),   # simpen wallet yg di-copy -> buat win-rate per trader
                  keterangan=f"{len(pendukung)} trader · {hasil['status']}{tag}")
    print(f"  ✅ IKUT {info['market'][:45]} '{outcome}' ${size} (skor {skor}, {hasil['status']}){tag}")
    # dikumpulin, dikirim sekali di akhir siklus (lihat _kirim_alert_bet)
    _alert_bet.append((f"• {_aman_md(info['market'][:45])} — {outcome} @ ${harga} "
                       f"· ${size} · {len(pendukung)} trader{tag}", size))
    return True


def satu_siklus(wallets, performa, state):
    """1 putaran: refresh posisi tiap trader, cari posisi baru, evaluasi consensus."""
    posisi_sekarang = {}
    for w in wallets:
        posisi_sekarang[w] = _snapshot_posisi(w)
        time.sleep(0.2)

    # kumpulkan siapa saja yang megang tiap (market, outcome)
    holders = {}
    for w, snap in posisi_sekarang.items():
        for key, info in snap.items():
            holders.setdefault(key, {"pendukung": [], "info": info})
            holders[key]["pendukung"].append(w)

    # paper agresif: 1 trader udah cukup jadi sinyal (bukan butuh consensus 2)
    butuh = 1 if (CopyTrade.SINGLE_TRADER_MODE or _agresif()) else 2
    bet_count = 0
    skip_jauh = skip_zombie = 0
    # --- UKUR DAMPAK HARGA (riset, gak ganggu keputusan bet) ---
    # Dicatat untuk SEMUA posisi baru yang kelihatan, bukan cuma yang kita bet:
    # yang diukur sinyal TRADER-nya, bukan hasil saringan kita.
    try:
        lama_snap = state.get("last") or {}
        posisi_baru = []
        for w, snap in posisi_sekarang.items():
            sebelum = lama_snap.get(w) or {}
            for (cid, outcome), inf in snap.items():
                if (cid, outcome) in sebelum:
                    continue            # bukan posisi baru
                posisi_baru.append({"wallet": w, "condition_id": cid,
                                    "outcome": outcome, "token_id": inf.get("token_id", ""),
                                    "market": inf.get("market", ""), "harga": inf.get("harga")})
        n_catat = dampak.catat_baru(posisi_baru)
        n_ukur = dampak.ukur_jatuh_tempo()
        if n_catat or n_ukur:
            r = dampak.ringkas()
            print(f"  \U0001f4c8 dampak harga: +{n_catat} dicatat, {n_ukur} diukur "
                  f"(total {r['total']}, terukur {r['terukur']})")
    except Exception as e:
        print(f"  \u26a0\ufe0f  pencatatan dampak harga gagal ({e}) \u2014 diabaikan, bot lanjut")

    # hitung eksposur sekali per siklus (dipakai rem di _evaluasi_sinyal)
    _rem["ditolak"] = 0
    _rem["eksposur"] = eksposur_terbuka() if CopyTrade.MAX_EKSPOSUR > 0 else None
    if _rem["eksposur"] is not None:
        sisa = CopyTrade.MAX_EKSPOSUR - _rem["eksposur"]
        print(f"  🛡️  eksposur terbuka ${_rem['eksposur']:,.2f} / "
              f"${CopyTrade.MAX_EKSPOSUR:,.0f} — sisa ruang ${max(0, sisa):,.2f}")

    for (cid, outcome), data in holders.items():
        pendukung = data["pendukung"]
        if len(pendukung) < butuh:
            continue
        # filter resolve = BAND [0, MAX_HARI_KE_RESOLVE]:
        #  - hari > MAX  -> resolve kejauhan (feedback lama), skip
        #  - hari < 0    -> tanggalnya UDAH LEWAT tapi belum settle = market "zombie".
        #    Ngikutin ini nambah backlog yang gak resolve-resolve. Skip.
        hari = _hari_ke_resolve(data["info"].get("end_date"))
        if hari is not None and hari > CopyTrade.MAX_HARI_KE_RESOLVE:
            skip_jauh += 1
            continue
        if hari is not None and hari < 0:
            skip_zombie += 1
            continue
        if _evaluasi_sinyal(cid, outcome, data["info"], pendukung, performa):
            bet_count += 1
            # cap IKUT per siklus biar gak flood Telegram/dashboard sekaligus
            if _agresif() and bet_count >= CopyTrade.AGG_MAX_BETS:
                print(f"  ⏸️  cap {CopyTrade.AGG_MAX_BETS} bet/siklus tercapai — sisanya siklus berikut.")
                break

    _kirim_alert_bet()

    if _rem["ditolak"]:
        print(f"  🛑 {_rem['ditolak']} bet DITOLAK rem eksposur "
              f"(plafon ${CopyTrade.MAX_EKSPOSUR:,.0f} kepake habis). "
              f"Nunggu posisi lama resolve dulu.")
    if skip_jauh:
        print(f"  ⏭️  {skip_jauh} market di-skip (resolve > {CopyTrade.MAX_HARI_KE_RESOLVE} hari).")
    if skip_zombie:
        print(f"  🧟 {skip_zombie} market di-skip (tanggal udah lewat, belum settle = zombie).")
    state["last"] = posisi_sekarang


def run(loop=False):
    """Jalankan copy-trade. loop=True -> monitor terus tiap CHECK_INTERVAL."""
    wallets, performa = pilih_trader()
    if not wallets:
        print("🛑 Tidak ada trader untuk diikuti. Set TRADER_WALLETS atau coba lagi nanti.")
        return
    mode = "SINGLE" if CopyTrade.SINGLE_TRADER_MODE else "CONSENSUS"
    tag = " · AGRESIF" if _agresif() else ""
    print(f"\n▶️  Monitoring {len(wallets)} trader (mode {mode}{tag}, "
          f"{'PAPER' if Common.SIMULASI_MODE else 'LIVE'})…\n")
    state = {}
    while True:
        try:
            satu_siklus(wallets, performa, state)
        except Exception as e:
            print(f"⚠️ siklus error: {e}")
        if not loop:
            break
        time.sleep(CopyTrade.CHECK_INTERVAL)
