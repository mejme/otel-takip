# -*- coding: utf-8 -*-
"""
OTEL TAKİP - BULUT TARAFI (v3)
==============================
v3: mesajda otelin yıldızı (OpenStreetMap'ten eşleştirilen) da yazar.
v2: mesajda il, merkeze araba süresi ve Google Haritalar linki; panelde isimle / kriterle seçilen oteller.

GitHub Actions üzerinde düzenli aralıklarla çalışır (PC kapalı olsa bile).
Yapay zeka KULLANMAZ, tamamen ücretsiz kaynaklarla çalışır.

Yaptığı iş:
  1) ayarlar.json'daki takipleri okur. İki tür takip var:
       - "otel":  senin seçtiğin oteller (TripAdvisor anahtarıyla)
       - "bolge": bir bölgedeki (örn. Antalya) oteller; TripAdvisor puanı ve yorum sayısıyla süzülür
  2) Xotelo'dan (ücretsiz) Booking, Expedia, Agoda, Hotels.com fiyatlarını çeker
  3) Euro fiyatı güncel kurla TL'ye çevirir
  4) Fiyat senin eşiğinin altındaysa e-posta ve/veya Telegram ile haber verir
  5) Tarih kombinasyonlarını turlar arasında sırayla tarar (her turda sınırlı istek),
     aynı fiyat için tekrar tekrar mesaj atmaz
"""

import json
import os
import re
import smtplib
import ssl
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import quote

import requests

SURUM = 3   # Panel bu sayıya bakarak buluttaki kodun güncel olup olmadığını anlar

# ---------------------------------------------------------------------------
# DOSYA YOLLARI
# ---------------------------------------------------------------------------
KOK = Path(__file__).resolve().parent.parent
AYAR_DOSYASI = KOK / "ayarlar.json"          # Panelden gönderilen ayarlar
DURUM_DOSYASI = KOK / "durum.json"           # Kaldığı yer, bildirim kayıtları, kur önbelleği
SONUC_DOSYASI = KOK / "son_sonuclar.json"    # Panelde gösterilecek son fiyatlar

# ---------------------------------------------------------------------------
# GİZLİ BİLGİLER (GitHub Secrets)
# ---------------------------------------------------------------------------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
MAIL_ADRES = os.getenv("MAIL_ADRES", "").strip()
MAIL_SIFRE = os.getenv("MAIL_SIFRE", "").strip()
MAIL_ALICILAR = os.getenv("MAIL_ALICILAR", "").strip()      # "Ben=a@x.com;Babam=b@y.com"
TEST_MODU = os.getenv("TEST_BILDIRIM", "").lower() == "true"

# ---------------------------------------------------------------------------
# SABİTLER
# ---------------------------------------------------------------------------
XOTELO = "https://data.xotelo.com/api"
GUN_ADLARI = ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"]
ISTEK_ARASI_SN = 1.5        # Xotelo'ya iki istek arası bekleme (nazik davranmak için)
LISTE_ONBELLEK_SAAT = 24    # Bölgedeki otel listesi günde bir yenilenir


# ---------------------------------------------------------------------------
# YARDIMCI FONKSİYONLAR
# ---------------------------------------------------------------------------
def json_oku(yol, varsayilan):
    try:
        return json.loads(yol.read_text(encoding="utf-8"))
    except Exception:
        return varsayilan


def json_yaz(yol, veri):
    yol.write_text(json.dumps(veri, ensure_ascii=False, indent=2), encoding="utf-8")


def tarih_coz(metin):
    return datetime.strptime(str(metin)[:10], "%Y-%m-%d").date()


def tl(tutar):
    """50000 -> '50.000 ₺'"""
    return f"{int(round(float(tutar))):,}".replace(",", ".") + " ₺"


def euro(tutar):
    return f"{float(tutar):,.0f}".replace(",", ".") + " €"


def otel_anahtari(metin):
    """TripAdvisor linkinden veya düz metinden otel anahtarı çıkarır: '...-g297962-d1234567-...' -> 'g297962-d1234567'"""
    bulunan = re.search(r"g(\d+)-d(\d+)", str(metin))
    return f"g{bulunan.group(1)}-d{bulunan.group(2)}" if bulunan else None


def bolge_anahtari(metin):
    """TripAdvisor bölge linkinden anahtar çıkarır: 'Hotels-g297962-Antalya...' -> 'g297962'"""
    bulunan = re.search(r"g(\d+)", str(metin))
    return f"g{bulunan.group(1)}" if bulunan else None


# ---------------------------------------------------------------------------
# 1) KUR (EUR -> TRY), günde bir kez çekilir
# ---------------------------------------------------------------------------
def euro_kuru(durum):
    """Güncel EUR/TRY kuru. Önce önbellek, sonra Frankfurter (ECB), sonra yedek kaynak."""
    onbellek = durum.get("_kur", {})
    bugun = date.today().isoformat()
    if onbellek.get("tarih") == bugun and onbellek.get("deger"):
        return onbellek["deger"]
    kaynaklar = [
        ("https://api.frankfurter.dev/v1/latest?base=EUR&symbols=TRY", lambda v: v["rates"]["TRY"]),
        ("https://open.er-api.com/v6/latest/EUR", lambda v: v["rates"]["TRY"]),
    ]
    for url, cek in kaynaklar:
        try:
            yanit = requests.get(url, timeout=20)
            yanit.raise_for_status()
            deger = float(cek(yanit.json()))
            durum["_kur"] = {"tarih": bugun, "deger": deger}
            return deger
        except Exception as hata:
            print(f"  Kur kaynağı hata verdi ({url}): {hata}", file=sys.stderr)
    # Hiçbiri çalışmazsa son bilinen kuru kullan
    if onbellek.get("deger"):
        return onbellek["deger"]
    raise RuntimeError("EUR/TRY kuru alınamadı")


# ---------------------------------------------------------------------------
# 2) XOTELO
# ---------------------------------------------------------------------------
class IstekSayaci:
    """Bir turda yapılacak en fazla istek sayısını takip eder."""

    def __init__(self, butce):
        self.kalan = butce

    def var_mi(self):
        return self.kalan > 0

    def harca(self):
        self.kalan -= 1


def xotelo(yol, parametreler, sayac):
    """Xotelo'ya istek atar. Hata olursa None döner (bot çalışmaya devam eder)."""
    if not sayac.var_mi():
        return None
    sayac.harca()
    for deneme in range(2):
        try:
            yanit = requests.get(f"{XOTELO}/{yol}", params=parametreler, timeout=30,
                                 headers={"User-Agent": "otel-takip/1.0"})
            if yanit.status_code == 429:                 # Çok sık istek: biraz bekle
                time.sleep(10)
                continue
            yanit.raise_for_status()
            veri = yanit.json()
            if veri.get("error"):
                print(f"  Xotelo hata: {veri['error']}", file=sys.stderr)
                return None
            return veri.get("result")
        except Exception as hata:
            print(f"  Xotelo {yol}: {hata}", file=sys.stderr)
            time.sleep(3)
        finally:
            time.sleep(ISTEK_ARASI_SN)
    return None


def fiyatlari_getir(anahtar, giris, cikis, takip, sayac):
    """Bir otelin belirli tarihlerdeki fiyatları: [(site adı, gecelik oda fiyatı €), ...] ucuzdan pahalıya."""
    parametre = {"hotel_key": anahtar, "chk_in": giris, "chk_out": cikis, "currency": "EUR",
                 "rooms": int(takip.get("oda", 1)), "adults": int(takip.get("yetiskin", 2))}
    cocuklar = str(takip.get("cocuk_yaslari", "")).replace(" ", "")
    if cocuklar:
        parametre["age_of_children"] = cocuklar
    sonuc = xotelo("rates", parametre, sayac)
    if not sonuc:
        return []
    oranlar = sonuc.get("rates") or []
    fiyatlar = [(o.get("name") or o.get("code") or "?", float(o["rate"]))
                for o in oranlar if isinstance(o, dict) and o.get("rate")]
    return sorted(fiyatlar, key=lambda x: x[1])


def bolge_otelleri(takip, durum, sayac):
    """
    Bölgedeki otelleri TripAdvisor puanı / yorum sayısı / isim filtresiyle süzer.
    Liste günde bir kez çekilir ve durum.json'da saklanır (istek bütçesini korumak için).
    """
    lkey = bolge_anahtari(takip.get("bolge_anahtari", ""))
    if not lkey:
        return []
    onbellek = durum.setdefault("_bolge_listesi", {}).get(lkey)
    simdi = datetime.now(timezone.utc)
    if onbellek and (simdi - datetime.fromisoformat(onbellek["zaman"])).total_seconds() < LISTE_ONBELLEK_SAAT * 3600:
        liste = onbellek["liste"]
    else:
        liste = []
        for offset in (0, 100):                          # En iyi 200 otele bak (2 istek)
            sonuc = xotelo("list", {"location_key": lkey, "offset": offset, "limit": 100,
                                    "sort": "best_value"}, sayac)
            if not sonuc:
                break
            for o in sonuc.get("list") or []:
                ozet = o.get("review_summary") or {}
                liste.append({"ad": o.get("name"), "anahtar": o.get("key"),
                              "tip": o.get("accommodation_type"), "puan": ozet.get("rating"),
                              "yorum": ozet.get("count"), "url": o.get("url")})
            if len(sonuc.get("list") or []) < 100:
                break
        if liste:
            durum["_bolge_listesi"][lkey] = {"zaman": simdi.isoformat(), "liste": liste}
        elif onbellek:
            liste = onbellek["liste"]                    # Çekilemezse eski listeyi kullan

    min_puan = float(takip.get("min_puan", 0) or 0)
    min_yorum = int(takip.get("min_yorum", 0) or 0)
    kelimeler = [k.strip().lower() for k in str(takip.get("isim_kelimeleri", "")).split(",") if k.strip()]
    tipler = set(takip.get("tipler") or [])
    secilen = []
    for o in liste:
        if not o.get("anahtar"):
            continue
        if (o.get("puan") or 0) < min_puan or (o.get("yorum") or 0) < min_yorum:
            continue
        if tipler and o.get("tip") not in tipler:
            continue
        if kelimeler and not any(k in (o.get("ad") or "").lower() for k in kelimeler):
            continue
        secilen.append(o)
    return secilen[: int(takip.get("max_otel", 30))]


# ---------------------------------------------------------------------------
# 3) TARİH KOMBİNASYONLARI
# ---------------------------------------------------------------------------
def tarih_kombinasyonlari(takip):
    """Takibin tüm (giriş, çıkış) tarih çiftleri. Geçmiş tarihler atlanır."""
    ilk = max(tarih_coz(takip["giris_ilk"]), date.today() + timedelta(days=1))
    son = tarih_coz(takip["giris_son"])
    gmin = int(takip.get("gece_min", 1))
    gmax = max(gmin, int(takip.get("gece_max", gmin)))   # En fazla gece, en azdan küçük olamaz
    gunler = takip.get("giris_gunleri") or []            # Boş = her gün
    ciftler = []
    g = ilk
    while g <= son:
        if not gunler or g.weekday() in gunler:
            for gece in range(gmin, gmax + 1):
                ciftler.append((g.isoformat(), (g + timedelta(days=gece)).isoformat()))
        g += timedelta(days=1)
    return ciftler


# ---------------------------------------------------------------------------
# 4) BİLDİRİM
# ---------------------------------------------------------------------------
def telegram_gonder(metin):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        print("  Telegram bilgileri eksik, atlandı.", file=sys.stderr)
        return False
    parcalar, parca = [], ""
    for blok in metin.split("\n\n"):                     # 4096 karakter sınırı için böl
        if len(parca) + len(blok) + 2 > 3800:
            parcalar.append(parca)
            parca = ""
        parca += blok + "\n\n"
    parcalar.append(parca)
    basarili = True
    for p in [p.strip() for p in parcalar if p.strip()]:
        yanit = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                              json={"chat_id": TELEGRAM_CHAT_ID, "text": p, "parse_mode": "HTML",
                                    "disable_web_page_preview": True}, timeout=20)
        if not yanit.ok:
            print(f"  Telegram hatası: {yanit.text}", file=sys.stderr)
            basarili = False
    return basarili


def eposta_rehberi():
    """'Ben=a@x.com;Babam=b@y.com' -> {'Ben': 'a@x.com', 'Babam': 'b@y.com'}"""
    rehber = {}
    for parca in MAIL_ALICILAR.replace("\n", ";").split(";"):
        if "=" in parca:
            etiket, adres = parca.split("=", 1)
            if adres.strip():
                rehber[etiket.strip()] = adres.strip()
        elif "@" in parca:
            rehber[parca.strip()] = parca.strip()
    if not rehber and MAIL_ADRES:
        rehber["Ben"] = MAIL_ADRES
    return rehber


def eposta_gonder(konu, metin_html, etiketler):
    """Seçili alıcılara Gmail ile e-posta (etiketler boşsa herkese)."""
    if not (MAIL_ADRES and MAIL_SIFRE):
        print("  E-posta bilgileri eksik, atlandı.", file=sys.stderr)
        return False
    rehber = eposta_rehberi()
    alicilar = [rehber[e] for e in etiketler if e in rehber] if etiketler else list(rehber.values())
    alicilar = list(dict.fromkeys(alicilar))
    if not alicilar:
        return False
    mesaj = MIMEText(metin_html.replace("\n", "<br>"), "html", "utf-8")
    mesaj["Subject"], mesaj["From"], mesaj["To"] = konu, MAIL_ADRES, ", ".join(alicilar)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as sunucu:
            sunucu.login(MAIL_ADRES, MAIL_SIFRE)
            sunucu.send_message(mesaj, to_addrs=alicilar)
        return True
    except Exception as hata:
        print(f"  E-posta hatası: {hata}", file=sys.stderr)
        return False


def bildir(ayarlar, konu, metin, etiketler=None):
    kanallar = ayarlar.get("bildirim", {})
    basarili = False
    if kanallar.get("eposta", True):
        basarili |= eposta_gonder(konu, metin, etiketler or [])
    if kanallar.get("telegram", False):
        basarili |= telegram_gonder(f"<b>{konu}</b>\n\n{metin}")
    return basarili


def linkler(otel, giris, cikis, takip):
    """Otel için Booking, Google ve TripAdvisor linkleri."""
    yetiskin = int(takip.get("yetiskin", 2))
    ad = quote(otel["ad"] or "")
    booking = (f"https://www.booking.com/searchresults.tr.html?ss={ad}&checkin={giris}&checkout={cikis}"
               f"&group_adults={yetiskin}&no_rooms={int(takip.get('oda', 1))}")
    # Çocuk varsa Booking linkine sayısını ve yaşlarını ekle (fiyat doğru görünsün)
    yaslar = [y for y in str(takip.get("cocuk_yaslari", "")).replace(" ", "").split(",") if y.isdigit()]
    if yaslar:
        booking += f"&group_children={len(yaslar)}" + "".join(f"&age={y}" for y in yaslar)
    google = f"https://www.google.com/travel/search?q={ad}"
    # Google Haritalar: otelin yerini gösterir (ad + il ile arama)
    harita = "https://www.google.com/maps/search/?api=1&query=" + quote(f"{otel['ad'] or ''} {otel.get('il') or ''}".strip())
    trip = otel.get("url") or f"https://www.tripadvisor.com.tr/Hotel_Review-{otel['anahtar']}-Reviews.html"
    return booking, google, trip, harita


def secenek_metni(sira, otel, kayit, takip):
    """Bir otel fırsatının bildirim metni."""
    g, c = tarih_coz(kayit["giris"]), tarih_coz(kayit["cikis"])
    booking, google, trip, harita = linkler(otel, kayit["giris"], kayit["cikis"], takip)
    kisi = f"{takip.get('yetiskin', 2)} yetişkin" + (f" + çocuk ({takip['cocuk_yaslari']})" if takip.get("cocuk_yaslari") else "")
    satirlar = [
        f"<b>{sira}) 🏨 {otel['ad']}</b>" + (f" – {otel['il']}" if otel.get("il") else "")
        + (f"  · {otel['yeme']}" if otel.get("yeme") else ""),
    ]
    if otel.get("sure_dk"):
        merkez = ((takip.get("kriter") or {}).get("merkez") or {}).get("ad", "merkez")
        satirlar.append(f"🚗 {merkez}'e araba ile ~{otel['sure_dk']} dk")
    if otel.get("yildiz"):
        satirlar.append(f"{'⭐' * int(otel['yildiz'])} {int(otel['yildiz'])} yıldızlı otel")
    if otel.get("puan"):
        satirlar.append(f"👍 TripAdvisor puanı: {otel['puan']}/5 ({otel.get('yorum') or 0} yorum)")
    satirlar += [
        f"📅 {g:%d.%m.%Y} {GUN_ADLARI[g.weekday()]} → {c:%d.%m.%Y} {GUN_ADLARI[c.weekday()]}  ({kayit['gece']} gece, {kisi})",
        f"💰 <b>Gecelik {tl(kayit['gece_tl'])}</b> · toplam {tl(kayit['toplam_tl'])}  ({euro(kayit['gece_eur'])}/gece)",
        f"🏷️ En ucuz: {kayit['site']}" + (f"  ·  diğerleri: {kayit['diger']}" if kayit.get("diger") else ""),
        f"🎯 Eşik: {tl(takip['esik'])} ({'gecelik' if takip.get('esik_turu', 'gece') == 'gece' else 'toplam'})",
        f'🔗 <a href="{booking}">Booking</a>  |  <a href="{google}">Google Otel</a>  |  '
        f'<a href="{harita}">Haritada gör</a>  |  <a href="{trip}">TripAdvisor</a>',
    ]
    return "\n".join(satirlar)


# ---------------------------------------------------------------------------
# 5) ANA AKIŞ
# ---------------------------------------------------------------------------
def main():
    baslangic = time.monotonic()
    ayarlar = json_oku(AYAR_DOSYASI, {})
    durum = json_oku(DURUM_DOSYASI, {})
    eski_sonuc = json_oku(SONUC_DOSYASI, {})
    simdi = datetime.now(timezone.utc)

    if TEST_MODU:
        ok = bildir(ayarlar, "Otel Takip test bildirimi ✅",
                    "Otel Takip botun çalışıyor. Uygun fiyat bulunca buraya mesaj gelecek. 🏨")
        print("Test bildirimi gönderildi." if ok else "Test bildirimi gönderilemedi!")
        return

    # Tur aralığı: workflow her 10 dakikada uyanır ama ayarlanan aralık dolmadıysa hiç istek atmaz
    aralik = float(ayarlar.get("tur_aralik_dk", 30))
    son_tur = durum.get("_son_tur")
    zorla = os.getenv("ZORLA", "").lower() == "true"     # Panelden "Şimdi kontrol et"
    if son_tur and not zorla and (simdi - datetime.fromisoformat(son_tur)).total_seconds() < aralik * 60 - 60:
        print("Tur aralığı dolmadı, bu sefer atlandı.")
        return
    durum["_son_tur"] = simdi.isoformat()

    sayac = IstekSayaci(int(ayarlar.get("tur_istek_butcesi", 40)))
    try:
        kur = euro_kuru(durum)
    except Exception as hata:
        print(f"HATA: {hata}", file=sys.stderr)
        json_yaz(DURUM_DOSYASI, durum)
        return
    print(f"EUR/TRY: {kur:.2f}")

    takipler = [t for t in ayarlar.get("takipler", []) if t.get("aktif", True)]
    en_iyiler = durum.setdefault("_en_iyi", {})          # takip -> otel -> son görülen en iyi fiyat
    isaretci = durum.setdefault("_isaret", {})           # takip -> kaldığı kombinasyon
    tekrar_saat = float(ayarlar.get("tekrar_bildirim_saat", 24))
    hatalar = []

    for sira_no, takip in enumerate(takipler):
        tid = takip["id"]
        print(f"▶ {takip.get('ad')} ...")
        # Otel listesi: seçilen oteller veya bölgeden süzülenler
        if takip.get("tur") == "bolge":
            oteller = bolge_otelleri(takip, durum, sayac)
            if not oteller:
                hatalar.append(f"{takip.get('ad')}: bölgede kriterlere uyan otel bulunamadı")
        else:
            oteller = [dict(o, anahtar=otel_anahtari(o.get("anahtar") or o.get("url"))) for o in takip.get("oteller", [])]
            oteller = [o for o in oteller if o["anahtar"]]
        tarihler = tarih_kombinasyonlari(takip)
        kombinasyonlar = [(o, g, c) for g, c in tarihler for o in oteller]
        if not kombinasyonlar:
            continue

        # Bütçeyi kalan takipler arasında paylaştır; kaldığı yerden devam et
        pay = max(1, sayac.kalan // (len(takipler) - sira_no))
        bas = isaretci.get(tid, 0) % len(kombinasyonlar)
        secilen = [kombinasyonlar[(bas + i) % len(kombinasyonlar)] for i in range(min(pay, len(kombinasyonlar)))]
        isaretci[tid] = (bas + len(secilen)) % len(kombinasyonlar)

        kayitlar = en_iyiler.setdefault(tid, {})
        for otel, giris, cikis in secilen:
            fiyatlar = fiyatlari_getir(otel["anahtar"], giris, cikis, takip, sayac)
            if not fiyatlar:
                continue
            gece = (tarih_coz(cikis) - tarih_coz(giris)).days
            oda = int(takip.get("oda", 1))
            site, gece_eur = fiyatlar[0]
            gece_tl = gece_eur * kur * oda                # Xotelo fiyatı oda başı gecelik; oda sayısıyla çarp
            kayit = {
                "giris": giris, "cikis": cikis, "gece": gece, "site": site,
                "gece_eur": gece_eur * oda, "gece_tl": gece_tl, "toplam_tl": gece_tl * gece,
                "diger": ", ".join(f"{s} {euro(f * oda)}" for s, f in fiyatlar[1:4]),
                "zaman": simdi.isoformat(), "ad": otel["ad"], "puan": otel.get("puan"),
                "yorum": otel.get("yorum"), "yeme": otel.get("yeme"), "url": otel.get("url"),
                "il": otel.get("il"), "sure_dk": otel.get("sure_dk"), "yildiz": otel.get("yildiz"),
            }
            esik_degeri = kayit["gece_tl"] if takip.get("esik_turu", "gece") == "gece" else kayit["toplam_tl"]
            kayit["esik_altinda"] = esik_degeri <= float(takip["esik"])
            kayit["_karsilastir"] = esik_degeri
            # Bu otelin en iyi (en ucuz) kaydını güncelle; 48 saatten eski kayıtlar geçersiz
            onceki = kayitlar.get(otel["anahtar"])
            eski_mi = onceki and (simdi - datetime.fromisoformat(onceki["zaman"])).total_seconds() > 48 * 3600
            if not onceki or eski_mi or kayit["_karsilastir"] <= onceki["_karsilastir"] or \
                    (onceki["giris"], onceki["cikis"]) == (giris, cikis):
                kayitlar[otel["anahtar"]] = kayit

        # --- Bildirim: eşik altındaki oteller (tekrarları engelleyerek) ---
        yeni = []
        for anahtar, kayit in sorted(kayitlar.items(), key=lambda x: x[1]["_karsilastir"]):
            if not kayit["esik_altinda"]:
                continue
            bildirim_anahtari = f"{tid}:{anahtar}"
            onceki = durum.get(bildirim_anahtari)
            if onceki:
                gecen = (simdi - datetime.fromisoformat(onceki["zaman"])).total_seconds() / 3600
                if not (kayit["_karsilastir"] < onceki["deger"] * 0.97 or gecen >= tekrar_saat):
                    continue                              # Yakın zamanda bildirildi
            yeni.append((bildirim_anahtari, anahtar, kayit))
        yeni = yeni[: int(takip.get("max_secenek", 10))]
        if yeni:
            bloklar = [secenek_metni(i, dict(anahtar=a, **{k: v for k, v in k_.items() if k in ("ad", "puan", "yorum", "yeme", "url", "il", "sure_dk", "yildiz")}),
                                     k_, takip) for i, (_, a, k_) in enumerate(yeni, 1)]
            konu = (f"🏨 {takip.get('ad')}: {len(yeni)} otel uygun fiyatta" if len(yeni) > 1
                    else f"🏨 Uygun otel: {yeni[0][2]['ad']} – gecelik {tl(yeni[0][2]['gece_tl'])}")
            if bildir(ayarlar, konu, "\n\n".join(bloklar), takip.get("eposta_alicilari")):
                for bildirim_anahtari, _, kayit in yeni:
                    durum[bildirim_anahtari] = {"deger": kayit["_karsilastir"], "zaman": simdi.isoformat()}
                print(f"  {len(yeni)} otel bildirildi.")

    if sayac.kalan <= 0:
        hatalar.append("Tur başına istek bütçesi doldu; kalan tarihler sonraki turlarda taranacak.")
    durum["_canli_tut"] = simdi.strftime("%Y-%m")          # GitHub 60 gün kuralı için
    json_yaz(DURUM_DOSYASI, durum)

    # Panel için özet: her takipte en ucuz ilk 15 otel
    sonuc = {"surum": SURUM, "kur": round(kur, 2), "hatalar": hatalar, "takipler": []}
    for takip in takipler:
        kayitlar = sorted(en_iyiler.get(takip["id"], {}).items(), key=lambda x: x[1]["_karsilastir"])
        sonuc["takipler"].append({"id": takip["id"], "ad": takip.get("ad"), "esik": takip["esik"],
                                  "esik_turu": takip.get("esik_turu", "gece"),
                                  "oteller": [dict({k: v for k, v in k_.items() if not k.startswith("_")}, anahtar=a)
                                              for a, k_ in kayitlar[:15]]})
    sonuc["guncelleme"] = simdi.isoformat()
    json_yaz(SONUC_DOSYASI, sonuc)
    print(f"Bitti ({time.monotonic() - baslangic:.0f} sn, kalan istek: {sayac.kalan}).")


if __name__ == "__main__":
    main()
