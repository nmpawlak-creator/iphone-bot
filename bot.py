"""iPhone flip bot: OLX + Vinted -> filtr -> AI (Gemini) -> Telegram."""
import base64, json, os, re, sqlite3, time, traceback
import yaml
from curl_cffi import requests

BASE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE, ".env")
if os.path.exists(ENV_PATH):
    for line in open(ENV_PATH, encoding="utf-8"):
        if "=" in line:
            k, v = line.strip().split("=", 1)
            if v and not os.getenv(k):
                os.environ[k] = v
CFG = yaml.safe_load(open(os.path.join(BASE, "config.yaml"), encoding="utf-8"))
TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT = os.getenv("TG_CHAT")
GEMINI_KEY = os.getenv("GEMINI_KEY")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}

db = sqlite3.connect(os.getenv("BOT_DB") or os.path.join(BASE, "seen.db"))
db.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, ts INTEGER)")
# historia cen każdej oferty: do wykrywania obniżek i do liczenia mediany rynku
db.execute("""CREATE TABLE IF NOT EXISTS prices (id TEXT PRIMARY KEY, src TEXT, model TEXT, gb INTEGER,
              price REAL, first_price REAL, notified_price REAL, ts_first INTEGER, ts_last INTEGER)""")

QUERIES = ["iphone 15", "iphone 15 pro", "iphone 15 pro max", "iphone 16", "iphone 16 pro", "iphone 16 pro max"]
# literówki = ogłoszenia, których prawie nikt nie widzi -> najczęstsze perełki
TYPO_QUERIES = ["ipone 15", "ipone 16", "iphon 15", "iphon 16", "ajfon 15", "ajfon 16", "aiphone 15",
                "aiphone 16", "iphone15", "iphone16", "iphne 15", "iphne 16", "apple 15 pro", "apple 16 pro"]
TYPO_SOURCES = {"olx", "vinted", "allegro_lokalnie", "sprzedajemy"}  # FB pomijamy (limit zapytań)
IMP = "chrome"


def tg_chat():
    """Jeśli brak TG_CHAT - weź z ostatniej wiadomości do bota i zapisz w .env."""
    global TG_CHAT
    if TG_CHAT or not TG_TOKEN:
        return TG_CHAT
    res = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates", timeout=20).json().get("result", [])
    for u in reversed(res):
        chat = (u.get("message") or {}).get("chat")
        if chat:
            TG_CHAT = str(chat["id"])
            txt = open(ENV_PATH, encoding="utf-8").read().replace("TG_CHAT=\n", f"TG_CHAT={TG_CHAT}\n")
            open(ENV_PATH, "w", encoding="utf-8").write(txt)
            requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", timeout=20,
                          data={"chat_id": TG_CHAT, "text": "✅ Bot iPhone podłączony! Będę tu wysyłał okazje."})
            print("Telegram chat_id:", TG_CHAT)
            break
    return TG_CHAT


# ---------- rozpoznawanie modelu ----------
def detect_model(title: str):
    t = title.lower().replace("promax", "pro max")
    if re.search(r"\b1[56]\s*e\b|plus|mini|\b1[0-4]\b|\b1[789]\b", t):
        return None
    m = re.search(r"\b(15|16)\s*(pro\s*max|pro)?\b", t)
    if not m:
        return None
    key = m.group(1) + (" " + re.sub(r"\s+", " ", m.group(2)) if m.group(2) else "")
    return key if key in CFG["ceny"] else None


def text_filter(title, desc, price):
    model = detect_model(title)
    if not model:
        return None, "model"
    limit = CFG["ceny"][model] * (1 + CFG["tolerancja"])
    if price is None or price > limit or price < CFG["ceny"][model] * 0.4:
        return None, "cena"
    full = f"{title} {desc}".lower()
    # opis wspomina starszy model (np. tytuł "16 Pro", opis "iphone 13 pro") -> podejrzane
    if re.search(r"(?:iphone|ajfon)\s*(?:1[0-4]|x[rs]?|se)\b", desc.lower()) or \
       re.search(r"\b1[0-4]\s*pro\b", desc.lower()):
        return None, "inny model w opisie"
    for w in CFG["slowa_zakazane"]:
        if w in full:
            return None, f"slowo:{w}"
    bats = re.findall(r"(?:bater|kondycj|\bbh\b|battery|zdrowi)\D{0,25}(\d{2,3})\s*%", full)
    bats += re.findall(r"(\d{2,3})\s*%\s*(?:bater|kondycj|bh|battery)", full)
    bats += re.findall(r"\b(\d{2})\s*%", title)  # sam procent w tytule = bateria
    for b in bats:
        if 50 <= int(b) < CFG["min_bateria"]:
            return None, f"bateria {b}%"
    return model, "ok"


# ---------- źródła ----------
def fetch_olx(q):
    r = requests.get("https://www.olx.pl/api/v1/offers/", impersonate=IMP, timeout=20, params={
        "query": q, "category_id": 2298, "limit": 40, "sort_by": "created_at:desc"})
    if r.status_code in (429, 403):
        raise RateLimited(f"HTTP {r.status_code}")
    r.raise_for_status()
    out = []
    for o in r.json().get("data", []):
        price = next((p["value"].get("value") for p in o.get("params", []) if p["key"] == "price"), None)
        photos = [p["link"].replace("{width}", "800").replace("{height}", "800") for p in o.get("photos", [])[:6]]
        user = o.get("user") or {}
        out.append(dict(id=f"olx-{o['id']}", src="OLX", title=o["title"], url=o["url"], price=price,
                        desc=re.sub(r"<[^>]+>", " ", o.get("description", "")), photos=photos,
                        city=(o.get("location", {}).get("city") or {}).get("name", ""),
                        seller=f"{user.get('name','?')}, konto od {str(user.get('created',''))[:10]}",
                        seller_id=f"olx-{user.get('id')}", seller_created=str(user.get("created", ""))[:10],
                        business=bool(o.get("business")),
                        olx_delivery=bool(((o.get("delivery") or {}).get("rock") or {}).get("active"))))
    return out


_vs = None
VIN_RE = re.compile(r'"productItem":\{"id":(\d+),"title":"((?:[^"\\]|\\.)*)","url":"([^"]+)".*?'
                    r'"price":\{"amount":"([\d.]+)".*?"photos":\[\{"url":"([^"]+)"')


def _vsess():
    global _vs
    if _vs is None:
        _vs = requests.Session(impersonate=IMP)
        _vs.get("https://www.vinted.pl/", timeout=20)
    return _vs


def fetch_vinted(q):
    global _vs
    r = _vsess().get("https://www.vinted.pl/catalog", timeout=25,
                     params={"search_text": q, "order": "newest_first"})
    if r.status_code != 200:
        _vs = None
        raise (RateLimited if r.status_code in (429, 403) else RuntimeError)(f"HTTP {r.status_code}")
    h = r.text.replace('\\"', '"').replace("\\\\", "\\")
    out, ids = [], set()
    for vid, title, url, price, photo in VIN_RE.findall(h):
        if vid in ids:
            continue
        ids.add(vid)
        title = json.loads(f'"{title}"') if "\\" in title else title
        out.append(dict(id=f"vin-{vid}", src="Vinted", title=title, url="https://www.vinted.pl" + url,
                        price=float(price), desc="", photos=[photo], city="", seller="Vinted"))
    return out


class RateLimited(RuntimeError):
    pass


def _get(url, **kw):
    r = requests.get(url, impersonate=IMP, timeout=25, **kw)
    if r.status_code in (429, 403):
        raise RateLimited(f"HTTP {r.status_code}")
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    return r.text


COOLDOWN = {}  # źródło -> czas (ts), do kiedy go nie odpytujemy


def fetch_allegro_lokalnie(q):
    h = _get(f"https://allegrolokalnie.pl/oferty/q/{q.replace(' ', '%20')}?sort=startingTime-desc")
    out = []
    for block in re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', h, re.S):
        try:
            data = json.loads(block)
        except Exception:
            continue
        for el in data.get("itemListElement", []) if isinstance(data, dict) else []:
            it = el.get("item", {})
            if "Damaged" in it.get("itemCondition", ""):
                continue
            url = it.get("url", "")
            img = (it.get("image") or {}).get("url")
            out.append(dict(id="al-" + url.rsplit("/", 1)[-1], src="Allegro Lokalnie", title=it.get("name", ""),
                            url=url, price=float((it.get("offers") or {}).get("price") or 0), desc="",
                            photos=[img] if img else [], city="", seller="Allegro Lokalnie"))
    return out


def _ldjson_items(h):
    """Wyciąga produkty ze schema.org ItemList (ld+json) - działa w wielu sklepach."""
    out = []
    for b in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', h, re.S):
        try:
            d = json.loads(b)
        except Exception:
            continue
        for x in d if isinstance(d, list) else [d]:
            for el in x.get("itemListElement", []) if isinstance(x, dict) else []:
                it = el.get("item", el) if isinstance(el, dict) else None
                if not isinstance(it, dict):
                    continue
                off = it.get("offers") or {}
                off = off[0] if isinstance(off, list) and off else off
                img = it.get("image")
                img = img.get("url") if isinstance(img, dict) else img[0] if isinstance(img, list) and img else img
                out.append(dict(name=it.get("name", ""), price=float(off.get("price") or off.get("lowPrice") or 0),
                                url=(it.get("url") or "").split("?")[0], img=img, cond=it.get("itemCondition", "")))
    return out


def fetch_outlety(_q=None):
    """Outlety / zwroty / powystawowe z dużych sieci (raz na rundę, nie dla każdego zapytania)."""
    shops = [("MediaMarkt outlet", "https://mediamarkt.pl/pl/search.html?query=iphone%20outlet"),
             ("MediaMarkt odnowione", "https://mediamarkt.pl/pl/search.html?query=iphone%20odnowiony"),
             ("Media Expert outlet", "https://www.mediaexpert.pl/outlet/outlet-smatrfony-i-telefony/outlet-smartfony/apple")]
    out = []
    for src, url in shops:
        try:
            for it in _ldjson_items(_get(url)):
                out.append(dict(id="shop-" + re.sub(r"\W", "", it["url"])[-60:] + f"-{int(it['price'])}", src=src,
                                title=it["name"], url=it["url"], price=it["price"],
                                desc="Sklep sieciowy: outlet / zwrot / odnowiony", photos=[it["img"]] if it["img"] else [],
                                city="", seller=src))
        except Exception as e:
            print(f"[{src}] {e}")
    return out


def fetch_sprzedajemy(q):
    h = _get("https://sprzedajemy.pl/szukaj", params={"inp_text[v]": q, "sort": "inp_srt_date_d"})
    out = []
    for blk in re.findall(r'<li id="offer-(\d+)"(.*?)</article>', h, re.S):
        oid, b = blk
        href = re.search(r'href="(/[^"]+)"', b)
        title = re.search(r'<img [^>]*alt="([^"]*)"', b)
        price = re.search(r'class="price[^"]*">\s*([\d\s]+)', b)
        img = re.search(r'<img src="([^"]+)"', b)
        if not (href and title and price):
            continue
        city = re.search(r'-([a-z\-]+)-[0-9a-f]+-nr\d+$', href.group(1))
        out.append(dict(id=f"sp-{oid}", src="Sprzedajemy", title=title.group(1),
                        url="https://sprzedajemy.pl" + href.group(1),
                        price=float(price.group(1).replace(" ", "").replace("\xa0", "") or 0), desc="",
                        photos=[img.group(1).replace("350x250c", "1000x1000")] if img else [],
                        city=city.group(1) if city else "", seller="Sprzedajemy"))
    return out


def fetch_amazon_zwroty(q):
    """Amazon Drugi Obieg (zwroty / outlet)."""
    h = _get("https://www.amazon.pl/s", params={"k": q, "i": "warehouse-deals"})
    out = []
    for asin, b in re.findall(r'data-asin="(B0[A-Z0-9]{8})"(.*?)(?=data-asin="B0|$)', h, re.S)[:30]:
        t = re.search(r'<h2[^>]*aria-label="([^"]+)"', b) or re.search(r'<h2[^>]*>.*?<span>([^<]+)</span>', b, re.S)
        p = re.search(r'class="a-offscreen">([\d\s\xa0.,]+)', b)
        img = re.search(r'class="s-image"[^>]*src="([^"]+)"', b)
        if not (t and p):
            continue
        price = float(re.sub(r"[^\d,]", "", p.group(1)).replace(",", ".") or 0)
        out.append(dict(id=f"amz-{asin}-{int(price)}", src="Amazon Drugi Obieg (zwrot)", title=t.group(1),
                        url=f"https://www.amazon.pl/dp/{asin}", price=price, desc="Zwrot / Amazon Drugi Obieg",
                        photos=[img.group(1)] if img else [], city="", seller="Amazon"))
    return out


FB_CITIES = ["warsaw", "krakow", "wroclaw", "poznan", "gdansk", "lodz", "katowice", "szczecin",
             "lublin", "bialystok", "bydgoszcz", "rzeszow"]
_fb_city_i = 0


def fetch_facebook(q):
    """FB Marketplace bez logowania; co cykl rotuje 3 miasta (żeby nie zalać FB zapytaniami)."""
    global _fb_city_i
    out = []
    for _ in range(3):
        city = FB_CITIES[_fb_city_i % len(FB_CITIES)]
        _fb_city_i += 1
        h = _get(f"https://www.facebook.com/marketplace/{city}/search",
                 params={"query": q, "sortBy": "creation_time_descend", "exact": "false"})
        for m in re.finditer(r'"marketplace_listing_title":"((?:[^"\\]|\\.)*)"', h):
            w = h[max(0, m.start() - 3000):m.start()]
            ids = re.findall(r'"listing":\{"__typename":"GroupCommerceProductItem","id":"(\d+)"', w)
            prices = re.findall(r'"listing_price":\{[^}]*"amount":"([\d.]+)"', w)
            if not ids or not prices:
                continue
            photos = re.findall(r'"uri":"(https:[^"]+)"', w)
            cities = re.findall(r'"reverse_geocode":\{"city":"((?:[^"\\]|\\.)*)"', w)
            seller = re.search(r'"marketplace_listing_seller":\{"__typename":"\w+","name":"((?:[^"\\]|\\.)*)"',
                               h[m.end():m.end() + 800])
            dec = lambda s: json.loads(f'"{s}"')
            out.append(dict(id=f"fb-{ids[-1]}", src="Facebook Marketplace", title=dec(m.group(1)),
                            url=f"https://www.facebook.com/marketplace/item/{ids[-1]}/", price=float(prices[-1]),
                            desc="", photos=[dec(photos[-1])] if photos else [],
                            city=dec(cities[-1]) if cities else city,
                            seller=dec(seller.group(1)) if seller else "?"))
        time.sleep(2)
    return out


def fb_details(o):
    """Opis z podstrony FB (działa bez logowania dla większości ofert)."""
    try:
        h = _get(o["url"])
        m = re.search(r'"redacted_description":\{"text":"((?:[^"\\]|\\.)*)"', h)
        if m:
            o["desc"] = json.loads(f'"{m.group(1)}"')
        ph = re.findall(r'"image":\{"height":\d+,"width":\d+,"uri":"(https:[^"]+)"', h)
        if ph:
            o["photos"] = [json.loads(f'"{p}"') for p in dict.fromkeys(ph)][:6]
    except Exception as e:
        print("[fb details]", e)


def vinted_details(o):
    """Dociąga opis i więcej zdjęć z podstrony ogłoszenia Vinted."""
    try:
        h = _vsess().get(o["url"], timeout=25).text.replace('\\"', '"')
        m = re.search(r'"description":"((?:[^"\\]|\\.)*)"', h)
        if m:
            o["desc"] = json.loads(f'"{m.group(1)}"').replace("\\n", "\n").replace("\\/", "/")
        fc = re.search(r'"feedback_count":(\d+)', h)
        fr = re.search(r'"feedback_reputation":([\d.]+)', h)
        if fc:
            o["feedback_count"] = int(fc.group(1))
        if fr:
            o["feedback_reputation"] = float(fr.group(1))
        o["seller"] = f"Vinted, ocen: {o.get('feedback_count', '?')}" + \
                      (f" (średnia {o['feedback_reputation'] * 5:.1f}/5)" if fr else "")
        # galeria tego ogłoszenia = tablica "photos" zawierająca miniaturę z wyszukiwarki
        key = o["photos"][0].split("/t/")[1].split("/")[0] if o["photos"] else None
        seg = h
        if key and key in h:
            start = h.rfind('"photos":[', 0, h.find(key))
            nxt = h.find('"photos":[', start + 10)
            seg = h[start: nxt if nxt > 0 else start + 30000]
        ph = re.findall(r'https://images\d\.vinted\.net/t/[^"\s\\]+/f800/[^"\s\\]+', seg)
        if ph:
            o["photos"] = list(dict.fromkeys(ph))[:6]
    except Exception as e:
        print("[vinted details]", e)


# ---------- AI ----------
AI_PROMPT = """Jesteś ekspertem od skupu używanych iPhone'ów. Oceniasz ogłoszenie.
Kupujemy TYLKO telefony w świetnym stanie: zero rys/pęknięć/odprysków na ekranie, tyle i ramce,
bateria >= {minb}%, brak wymienianych części ("Nieznana część"), brak blokad.
Sprawdź DOKŁADNIE opis (nawet drobne wzmianki typu "niewielka rysa") i każde zdjęcie
(rysy, pęknięcia, screen z kondycją baterii, komunikaty o częściach).
NAJWAŻNIEJSZE - WERYFIKACJA MODELU ZE ZDJĘĆ. Sprzedawcy często wpisują nowszy model niż mają.
Nie ufaj tytułowi - sprawdź zdjęcia według cech:
- iPhone 13 Pro/Pro Max: NOTCH (wcięcie) u góry ekranu, rama BŁYSZCZĄCA stal, kolory: grafitowy, srebrny,
  złoty, górski błękit (Sierra Blue), zieleń alpejska; port Lightning.
- iPhone 14 Pro/Pro Max: Dynamic Island, błyszcząca stalowa rama, głęboka purpura/gwiezdna czerń/złoty/srebrny; Lightning.
- iPhone 15 Pro/Pro Max: Dynamic Island, MATOWA tytanowa rama, przycisk Action zamiast przełącznika wyciszenia,
  USB-C, kolory: tytan naturalny/niebieski/biały/czarny.
- iPhone 16 Pro/Pro Max: jak 15 Pro + przycisk Camera Control (wgłębiony przycisk na prawym boku, nisko),
  kolory: tytan pustynny (Desert), naturalny, biały, czarny; cieńsze ramki ekranu.
- iPhone 15 / 16 (zwykłe): 2 aparaty (15 - po przekątnej, 16 - PIONOWO jeden nad drugim), Dynamic Island, USB-C.
- iPhone 13/14 zwykłe: 2 aparaty po przekątnej, notch.
ZASADA DOWODU: odrzucaj tylko na podstawie cechy, którą WIDAĆ (notch, błyszcząca rama, Lightning, kolor
niedostępny dla danego modelu, układ aparatów). BRAK widocznej cechy (np. nie widać przycisku Camera Control,
bo nie ma zdjęcia prawego boku) NIE jest dowodem - wtedy model_zgodny=true, ewentualnie ocena max 4.
15 Pro vs 16 Pro rozróżniaj tylko gdy prawy bok jest wyraźnie widoczny lub kolor jest jednoznaczny
(Desert Titanium = tylko 16 Pro; Blue Titanium = tylko 15 Pro).
Jeśli na zdjęciach widać cechy INNEGO modelu niż w tytule (np. notch, błyszcząca rama, kolor Sierra Blue przy
"16 Pro") -> ok=false, ocena 1, wada "model niezgodny ze zdjęciami: wygląda na iPhone X".
Jeśli zdjęcia NIE pozwalają potwierdzić modelu (tylko tył w etui, zdjęcie z daleka, brak ekranu/boku)
-> ocena max 3 i dopisz w "wady": "nie da się potwierdzić modelu - poproś o screen Ustawienia > Ogólne > To urządzenie".
Również opis: jeśli wspomina inny model (np. "13 Pro", "jak 16 Pro"), to jest to ten inny model.
W polu "model" wpisz model, który WIDZISZ na zdjęciach, a w "model_zgodny" true/false.

Oceń też sprzedawcę i oszustwa: kontakt poza platformą (WhatsApp, telefon, linki), zaliczka/przedpłata,
zdjęcia stockowe/z internetu, brak realnych zdjęć telefonu, sprzedawca-firma udający prywatnego.
Jeśli wygląda na oszustwo -> ocena max 2.
Skala "ocena":
1 = odrzuć (wada, zła bateria, nie telefon, oszustwo)
2 = podejrzane / bardzo mało informacji
3 = słabe (braki w opisie, niejasny stan)
4 = dobre (spełnia kryteria, jasny opis)
5 = świetna okazja (idealny stan potwierdzony zdjęciami/opisem, bateria >= {minb}%)
Zwróć TYLKO JSON:
{{"ok": true/false, "ocena": 1-5, "model": "...", "model_zgodny": true/false, "pamiec": "...", "bateria": liczba lub null,
"wady": ["..."], "ryzyko": "niskie|srednie|wysokie", "uzasadnienie": "max 30 słów",
"dlaczego_perelka": "co konkretnie czyni tę ofertę wyjątkową (pamięć 256GB+, bateria 95%+, pudełko, gwarancja, niska cena) - max 25 słów",
"negocjacja": ["2-3 konkretne, uprzejme argumenty do zbicia ceny o {gap} zł, oparte na TYM ogłoszeniu (np. brak pudełka, bateria nie 100%, brak screena, szybki odbiór/wysyłka od ręki, ceny podobnych ofert)"],
"wiadomosc": "gotowa krótka wiadomość do sprzedawcy po polsku (neutralnie, bez Pan/Pani i bez form rodzajowych typu 'mógłby/mogłaby' - użyj np. 'czy można prosić o...', zaczynając od 'Dzień dobry') z propozycją {target} zł i prośbą o screen kondycji baterii"}}
ok=false TYLKO jeśli jest fizyczna/techniczna wada telefonu, bateria < {minb}%, blokada, wymieniane części,
albo to nie jest telefon (etui, części, "kupię"). Niska cena jest OCZEKIWANA (szukamy okazji) - NIE jest powodem
do ok=false; podejrzenie oszustwa wpisz tylko w "ryzyko". Brak info o baterii/pamięci -> ok=true, pole null.

Kontekst: kupujący celuje w ok. {target} zł za ten model (używany). Ceny od ok. {low} zł wzwyż są realne
na rynku wtórnym w Polsce i NIE są same w sobie podejrzane - podejrzana jest dopiero cena poniżej {low} zł.

Sygnały ryzyka wykryte automatycznie (weź je pod uwagę, ale oceń sam): {flags}
Typowe oszustwa na iPhone'ach w Polsce: przynęta cenowa 30-50% poniżej rynku, świeże konto, prośba o przelew/BLIK
lub kontakt na WhatsApp poza platformą, fałszywy link do "przesyłki OLX/InPost", "jestem za granicą - tylko wysyłka",
zdjęcia ze sklepu/internetu, kilka identycznych ogłoszeń, telefon "z blokadą iCloud/na abonament" przemilczany,
podróbka (kopia z Chin) - zła czcionka, krzywe ramki, brak logo na tyle, nienaturalny aparat.
Jeśli widzisz 2+ takie sygnały -> ryzyko "wysokie" i ocena max 2.

Tytuł: {title}
Cena: {price} zł {hist}
Sprzedawca: {seller}
Opis: {desc}"""


def ai_check(o):
    if not GEMINI_KEY:
        return {"ok": True, "uzasadnienie": "(AI wyłączone - brak GEMINI_KEY)", "bateria": None, "wady": []}
    target = CFG["ceny"].get(detect_model(o["title"]) or "", 0)
    gap = max(0, int(o["price"] - target))
    hist = (f"(sprzedawca OBNIŻYŁ cenę z {o['drop_from']:.0f} zł - oferta wisi i się nie sprzedaje, "
            f"to dobry argument do dalszej negocjacji)") if o.get("drop_from") else ""
    fields = {k: v for k, v in o.items() if k not in ("hist",)}
    parts = [{"text": AI_PROMPT.format(minb=CFG["min_bateria"], target=target, low=int(target * 0.7), gap=gap,
                                       hist=hist, flags="; ".join(o.get("scam_why") or []) or "brak", **fields)}]
    for url in o["photos"]:
        try:
            ir = requests.get(url, impersonate=IMP, timeout=15)
            mime = ir.headers.get("content-type", "image/jpeg").split(";")[0]
            img = ir.content
            parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(img).decode()}})
        except Exception:
            pass
    last = None
    for model in GEMINI_MODELS:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            params={"key": GEMINI_KEY}, timeout=90,
            json={"contents": [{"parts": parts}], "generationConfig": {"responseMimeType": "application/json"}})
        if r.status_code == 200:
            txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            res = json.loads(txt)
            return res[0] if isinstance(res, list) else res
        last = f"{model}: {r.status_code} {r.text[:150]}"
    # AI niedostępne -> nie wysyłamy niesprawdzonej oferty, spróbujemy w następnej rundzie
    print("[AI błąd, ponowię]", (last or "")[:120])
    return {"retry": True}


GEMINI_MODELS = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-flash-latest"]


# ---------- powiadomienia ----------
def notify(o, model, ai):
    target = CFG["ceny"][model]
    bat = f"{ai.get('bateria')}%" if ai.get("bateria") else "brak info - zapytaj o screena"
    stars = "⭐" * int(ai.get("ocena") or 0)
    profit = market = drop = ""
    gb = detect_gb(o["title"] + " " + (o.get("desc") or ""))
    med, n, exact = market_value(model, gb)
    if med:
        diff = (med - o["price"]) / med * 100
        label = f"{model} {gb if gb != 1024 else '1TB'}{'GB' if gb and gb != 1024 else ''}".strip() if exact else model
        market = (f"📊 rynek: mediana {med:.0f} zł ({label}, {n} ofert z 14 dni) → "
                  f"{'<b>' + f'{diff:.0f}% PONIŻEJ' + '</b>' if diff > 0 else f'{-diff:.0f}% powyżej'}\n")
    if o.get("drop_from"):
        drop = f"📉 <b>OBNIŻKA</b> z {o['drop_from']:.0f} na {o['price']:.0f} zł (-{o['drop_from'] - o['price']:.0f} zł)\n"
    # cena odsprzedaży: Twoja z configu, a jak brak - szacunek z mediany rynku (ceny ofertowe ~5% wyższe od transakcyjnych)
    resale = (CFG.get("cena_sprzedazy") or {}).get(model) or (med * 0.95 if med else None)
    if resale:
        k = CFG.get("koszty") or {}
        buy = o["price"] * (1 + k.get("oplata_kupujacego_proc", 0) / 100) + k.get("wysylka", 0)
        net = resale * (1 - k.get("oplata_sprzedazy_proc", 0) / 100)
        src_note = "" if (CFG.get("cena_sprzedazy") or {}).get(model) else " (szac. z rynku)"
        profit = (f"📈 zysk{src_note}: ~{net - buy:.0f} zł przy tej cenie | "
                  f"~{net - target * (1 + k.get('oplata_kupujacego_proc', 0) / 100) - k.get('wysylka', 0):.0f} zł przy Twojej\n")
    import html as _h
    ai = {k: (_h.escape(v, quote=False) if isinstance(v, str) else [_h.escape(str(x), quote=False) for x in v] if isinstance(v, list) else v)
          for k, v in ai.items()}
    o = {**o, "title": _h.escape(o["title"]), "seller": _h.escape(o["seller"]), "city": _h.escape(o["city"])}
    msg = (f"{stars} 📱 <b>{o['title']}</b>\n{drop}💰 {o['price']:.0f} zł (Twój cel: {target} zł, "
           f"do zbicia: {max(0, o['price'] - target):.0f} zł)\n{market}{profit}🔋 {bat}\n🛡 ryzyko: {ai.get('ryzyko','?')}\n"
           f"💎 {ai.get('dlaczego_perelka') or ai.get('uzasadnienie','')}\n")
    if o["price"] > target and ai.get("negocjacja"):
        msg += "🤝 <b>Jak zbić cenę:</b>\n" + "".join(f"• {a}\n" for a in ai["negocjacja"][:3])
    if ai.get("wiadomosc"):
        msg += f"✉️ <i>{ai['wiadomosc']}</i>\n"
    if o.get("scam_why"):
        msg += "⚠️ " + _h.escape("; ".join(o["scam_why"]), quote=False) + "\n"
    if o["src"] == "OLX":
        msg += ("✅ Kup z Przesyłką OLX dostępne - płać TYLKO przez OLX\n" if o.get("olx_delivery")
                else "❗ Brak Przesyłki OLX - nie płać przelewem z góry, najlepiej odbiór osobisty\n")
    msg += f"👤 {o['seller']} {o['city']}\n🛒 {o['src']}"
    print("\n=== OKAZJA ===\n" + msg)
    if TG_TOKEN and tg_chat():
        kb = json.dumps({"inline_keyboard": [[{"text": f"🛒 Otwórz na {o['src']}", "url": o["url"]}]]})
        base = {"chat_id": TG_CHAT, "parse_mode": "HTML", "reply_markup": kb}
        r = None
        if o["photos"] and len(msg) <= 1024:
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto", timeout=20,
                              data={**base, "photo": o["photos"][0], "caption": msg[:1024]})
        if r is None or r.status_code != 200:  # zdjęcie nie przeszło -> sam tekst
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", timeout=20,
                              data={**base, "text": msg})
        if r.status_code != 200:
            print("[telegram błąd]", r.status_code, r.text[:200])


# ---------- historia cen i wycena rynku ----------
SHOP_SRC = ("MediaMarkt", "Media Expert", "Amazon")


def detect_gb(text):
    m = re.search(r"\b(1)\s*tb\b|\b(128|256|512)\s*(?:gb|g\b)?", text.lower())
    return 1024 if m and m.group(1) else int(m.group(2)) if m else 0


def track(o):
    """Zapisuje cenę oferty. Zwraca (poprzednia_cena, cena_przy_ostatnim_powiadomieniu)."""
    model = detect_model(o["title"])
    if not model or not o.get("price"):
        return None, None
    now = int(time.time())
    row = db.execute("SELECT price, notified_price FROM prices WHERE id=?", (o["id"],)).fetchone()
    gb = detect_gb(o["title"] + " " + (o.get("desc") or ""))
    if row:
        db.execute("UPDATE prices SET price=?, ts_last=?, gb=CASE WHEN ?>0 THEN ? ELSE gb END WHERE id=?",
                   (o["price"], now, gb, gb, o["id"]))
        return row[0], row[1]
    db.execute("INSERT INTO prices VALUES (?,?,?,?,?,?,?,?,?)",
               (o["id"], o["src"], model, gb, o["price"], o["price"], None, now, now))
    return None, None


def market_value(model, gb=0, days=14):
    """Mediana cen ofertowych (osoby prywatne + ogłoszenia, bez sklepów sieciowych) z ostatnich dni.
    Najpierw dla modelu + pamięci, a jak za mało danych - dla samego modelu."""
    since = int(time.time()) - days * 86400
    low = CFG["ceny"].get(model, 0) * 0.5  # odcina części / uszkodzone / akcesoria
    q = ("SELECT price FROM prices WHERE model=? AND ts_last>=? AND price>=? AND src NOT LIKE 'MediaMarkt%' "
         "AND src NOT LIKE 'Media Expert%' AND src NOT LIKE 'Amazon%'")
    for extra, args in (((" AND gb=?", (gb,)) if gb else (None, None)), ("", ())):
        if extra is None:
            continue
        ps = sorted(r[0] for r in db.execute(q + extra, (model, since, low, *args)))
        if len(ps) >= 6:
            return ps[len(ps) // 2], len(ps), bool(extra)
    return None, 0, False


# ---------- wykrywanie oszustw (reguły, przed AI) ----------
SELLER_OFFERS = {}  # seller_id -> zbiór ofert iPhone tego sprzedawcy (w tym bloku pracy)
CONTACT_RE = re.compile(
    r"whats\s*app|wats\s*ap|telegram|t\.me/|wa\.me/|signal\b|viber|@gmail|@wp\.pl|@o2\.pl|@interia|@onet|"
    r"kontakt\s+(?:tylko\s+)?(?:pod|na)\s+(?:numer|nr|tel)|napisz\s+(?:sms|na\s+numer)|"
    r"(?<![\d.,])(?:\+?48[\s-]?)?[4-8]\d{2}[\s-]?\d{3}[\s-]?\d{3}(?![\d.,]|\s*(?:gb|tb|zł|zl|mah))", re.I)
NEW_SEALED_RE = re.compile(r"\bnowy\b|nieu[żz]ywan|zafoliowan|nieotwierany|nierozpakowan|sealed|brand new", re.I)
ABROAD_RE = re.compile(r"z\s+niemiec|z\s+anglii|z\s+uk\b|z\s+holandii|wysy[łl]ka\s+z\s+zagranicy|jestem\s+za\s+granic|"
                       r"przebywam\s+za\s+granic|\bshipping\b|\bdelivery only\b", re.I)


def scam_check(o, model, med):
    """Zwraca (punkty, powody). >=5 pkt = odrzuć bez AI, 3-4 = podejrzane (wymagana ocena 5 i niskie ryzyko)."""
    pts, why = 0, []
    desc = o.get("desc") or ""
    ratio = o["price"] / med if med else None
    # progi luźne, bo Twoje ceny docelowe same są 20-40% poniżej rynku
    cheap = ratio is not None and ratio < 0.7
    if ratio is not None and ratio < 0.55:
        pts += 3; why.append(f"cena {100 - ratio * 100:.0f}% poniżej rynku (typowa przynęta)")
    elif cheap:
        pts += 1; why.append(f"cena {100 - ratio * 100:.0f}% poniżej rynku")
    sc = o.get("seller_created")
    if sc:
        try:
            age = (time.time() - time.mktime(time.strptime(sc, "%Y-%m-%d"))) / 86400
            if age < 30:
                pts += 3; why.append(f"konto założone {age:.0f} dni temu")
            elif age < 90:
                pts += 2; why.append(f"młode konto ({age:.0f} dni)")
        except ValueError:
            pass
    if o["src"] == "OLX" and not o.get("olx_delivery") and cheap:
        pts += 2; why.append("brak 'Kup z Przesyłką OLX' przy niskiej cenie (oszuści chcą przelewu)")
    if CONTACT_RE.search(desc):
        pts += 3; why.append("kontakt poza platformą (numer / WhatsApp / mail w opisie)")
    if NEW_SEALED_RE.search(o["title"] + " " + desc) and cheap:
        pts += 2; why.append("'nowy/zafoliowany' za ułamek ceny")
    if ABROAD_RE.search(desc):
        pts += 2; why.append("sprzedawca za granicą / tylko wysyłka")
    fc = o.get("feedback_count")
    if fc is not None:
        if fc == 0:
            pts += 2; why.append("Vinted: 0 ocen sprzedawcy")
        elif fc < 3:
            pts += 1; why.append(f"Vinted: tylko {fc} oceny")
    if (o.get("feedback_reputation") or 1) < 0.8:
        pts += 2; why.append("Vinted: słabe oceny sprzedawcy")
    sid = o.get("seller_id")
    if sid:
        SELLER_OFFERS.setdefault(sid, set()).add(o["id"])
        if len(SELLER_OFFERS[sid]) >= 4 and not o.get("business"):
            pts += 2; why.append(f"'osoba prywatna' z {len(SELLER_OFFERS[sid])} iPhone'ami naraz")
    return pts, why


# ---------- pętla ----------
def process(o):
    old_price, notified_price = track(o)
    drop_from = None
    if db.execute("SELECT 1 FROM seen WHERE id=?", (o["id"],)).fetchone():
        # znana oferta: interesuje nas tylko wyraźna obniżka ceny (min. 5%)
        if not old_price or o["price"] > old_price * 0.95:
            return
        if notified_price and o["price"] >= notified_price * 0.97:
            return  # o tej cenie już powiadamialiśmy
        drop_from = old_price
        STATS["obniżka"] = STATS.get("obniżka", 0) + 1
    else:
        db.execute("INSERT INTO seen VALUES (?,?)", (o["id"], int(time.time()))); db.commit()
    model, why = text_filter(o["title"], o["desc"], o["price"])
    if not model:
        STATS[why.split(":")[0]] = STATS.get(why.split(":")[0], 0) + 1
        return
    details = {"Vinted": vinted_details, "Facebook Marketplace": fb_details}.get(o["src"])
    if details:
        details(o)
        model, why = text_filter(o["title"], o["desc"], o["price"])
        if not model:
            STATS[why.split(":")[0]] = STATS.get(why.split(":")[0], 0) + 1
            return
    # ta sama oferta wystawiona w kilku serwisach / odświeżona -> pomijamy
    fp = "fp-" + re.sub(r"\W", "", f"{model}{int(o['price'])}{o['seller'] if o['seller'] not in o['src'] else ''}"
                        f"{o['city']}{(o['desc'] or '')[:60]}".lower())
    if not drop_from:
        if db.execute("SELECT 1 FROM seen WHERE id=?", (fp,)).fetchone():
            STATS["duplikat"] = STATS.get("duplikat", 0) + 1
            return
        db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (fp, int(time.time()))); db.commit()
    o["drop_from"] = drop_from
    med, _, _ = market_value(model, detect_gb(o["title"] + " " + (o.get("desc") or "")))
    pts, why_scam = scam_check(o, model, med)
    o["scam_pts"], o["scam_why"] = pts, why_scam
    if pts >= 5:
        STATS["scam"] = STATS.get("scam", 0) + 1
        print(f"[SCAM {pts} pkt] {o['title']} {o['price']} zł: {why_scam}")
        return
    ai = ai_check(o)
    if ai.get("retry"):
        if drop_from:  # przywróć starą cenę, żeby obniżka została wykryta w następnej rundzie
            db.execute("UPDATE prices SET price=? WHERE id=?", (drop_from, o["id"]))
        else:
            db.execute("DELETE FROM seen WHERE id IN (?,?)", (o["id"], fp))
        db.commit()
        return
    ocena = int(ai.get("ocena") or 0)
    target = CFG["ceny"][model]
    # perełka: w cenie docelowej wystarczy ocena 4, powyżej celu musi być 5/5
    need = CFG.get("min_ocena_ai", 4) if o["price"] <= target else CFG.get("min_ocena_powyzej_celu", 5)
    if ai.get("model_zgodny") is False:
        ai["ok"] = False
    ryzyko = str(ai.get("ryzyko", "")).lower()
    if ryzyko.startswith("wysok"):
        ai["ok"] = False  # AI samo uznało ryzyko za wysokie -> nigdy nie wysyłamy
    if (pts >= 3 or ryzyko.startswith("sred") or ryzyko.startswith("śred")) and not (ocena >= 5 and ryzyko.startswith("nisk")):
        ai["ok"] = False  # podejrzane: przepuszczamy tylko ofertę bez zastrzeżeń
    if ai.get("ok") and ocena >= need:
        notify(o, model, ai)
        db.execute("UPDATE prices SET notified_price=? WHERE id=?", (o["price"], o["id"])); db.commit()
    else:
        STATS["AI"] = STATS.get("AI", 0) + 1
        print(f"[AI odrzucił, ocena {ai.get('ocena')}] {o['title']} {o['price']} zł: {ai.get('wady')}")


STATS = {}
SOURCES = {"olx": fetch_olx, "vinted": fetch_vinted, "allegro_lokalnie": fetch_allegro_lokalnie,
           "sprzedajemy": fetch_sprzedajemy, "facebook": fetch_facebook, "amazon_zwroty": fetch_amazon_zwroty}
GLOBAL_SOURCES = {"outlety": fetch_outlety}


_typo_i = 0


def run_once(first=False):
    global _typo_i
    jobs = [(q, n) for q in QUERIES for n in SOURCES]
    # co rundę 4 kolejne literówki (rotacja), żeby runda nie trwała za długo
    typos = [TYPO_QUERIES[(_typo_i + k) % len(TYPO_QUERIES)] for k in range(4)]
    _typo_i += 4
    jobs += [(q, n) for q in typos for n in SOURCES if n in TYPO_SOURCES]
    jobs += [("outlety", "outlety")]
    for q, name in jobs:
        fn = SOURCES.get(name) or GLOBAL_SOURCES.get(name)
        if not CFG["zrodla"].get(name):
            continue
        if COOLDOWN.get(name, 0) > time.time():
            continue  # źródło na przerwie po blokadzie
        if True:
            try:
                items = fn(q)
                # nowe źródło (brak jego ofert w bazie) -> najpierw tylko zapamiętaj, bez spamu
                marker = f"seed-{name}-{q}"
                seed = first or not db.execute("SELECT 1 FROM seen WHERE id=?", (marker,)).fetchone()
                db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (marker, int(time.time())))
                for o in items:
                    if seed:  # pierwsze uruchomienie: tylko zapamiętaj (cenę też - do wykrywania obniżek)
                        db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (o["id"], int(time.time())))
                        track(o)
                    else:
                        process(o)
                db.commit()
            except RateLimited as e:
                # za dużo zapytań -> przerwa 15 min, a przy kolejnej blokadzie coraz dłuższa (max 2 h)
                prev = COOLDOWN.get(name + "_n", 0) + 1
                COOLDOWN[name + "_n"] = prev
                pause = min(900 * prev, 7200)
                COOLDOWN[name] = time.time() + pause
                print(f"[{name}] blokada ({e}) - przerwa {pause // 60} min")
            except Exception as e:
                print(f"[{name}] błąd '{q}': {e}")
            else:
                COOLDOWN[name + "_n"] = 0
            time.sleep(3)
    if STATS and not first:
        print(time.strftime("%H:%M"), "odrzucone wg powodu:", STATS)


if __name__ == "__main__":
    import sys
    if "--test" in sys.argv:  # test wszystkich źródeł (bez zapisu i bez AI)
        q = sys.argv[sys.argv.index("--test") + 1] if len(sys.argv) > sys.argv.index("--test") + 1 else "iphone 15 pro"
        for name, fn in SOURCES.items():
            try:
                items = fn(q)
                ok = [o for o in items if text_filter(o["title"], o["desc"], o["price"])[0]]
                print(f"\n== {name}: {len(items)} ofert, {len(ok)} przechodzi filtr")
                for o in ok[:4]:
                    print(f"   {o['price']:.0f} zł | {o['title'][:70]} | {o['url']}")
            except Exception as e:
                print(f"\n== {name}: BŁĄD {e}")
        sys.exit()
    if not tg_chat():
        print("UWAGA: napisz cokolwiek do swojego bota na Telegramie - wtedy go podłączę.")
    fresh = db.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 0
    run_once(first=fresh)
    print("Bot działa...")
    # GitHub Actions: zadanie może trwać max 6 h -> kończymy przed limitem, zapisujemy bazę, workflow wstaje ponownie
    deadline = time.time() + int(os.getenv("MAX_RUNTIME", "0")) if os.getenv("MAX_RUNTIME") else None
    while not deadline or time.time() < deadline:
        time.sleep(CFG["co_ile_sekund"])
        try:
            run_once()
        except Exception:
            traceback.print_exc()

