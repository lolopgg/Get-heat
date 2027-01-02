#!/usr/bin/env python3
"""台股題材熱度計（只看討論量）：PTT Stock + Google News + Google Trends
安裝: pip install requests beautifulsoup4 pandas jieba gensim pytrends
執行: python theme_heat.py
"""
import hashlib, json, math, os, re, sqlite3, time, datetime as dt, xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path
import requests, pandas as pd, jieba, jieba.posseg as pseg
from bs4 import BeautifulSoup

# ===== 可自行修改 =====
THEMES = {  # 題材: 種子詞
    "AI伺服器": ["AI伺服器", "GB200", "機櫃"],
    "散熱": ["散熱", "液冷", "水冷"],
    "矽光子": ["矽光子", "CPO", "光通訊"],
    "重電": ["重電", "電網", "變壓器"],
    "機器人": ["機器人", "人形機器人"],
    "矽智財": ['矽智財', 'ASIC', 'IP股'],
    "先進封裝": ['先進封裝', 'CoWoS', 'FOPLP'],
    "半導體設備": ['半導體設備', '設備廠'],
    "記憶體": ['記憶體', 'DRAM', 'HBM', 'NAND'],
    "PCB與CCL": ['PCB', '銅箔基板', 'CCL', 'ABF'],
    "被動元件": ['被動元件', 'MLCC'],
    "電源與BBU": ['電源供應器', 'BBU', 'HVDC'],
    "低軌衛星": ['低軌衛星', '衛星通訊', 'SpaceX'],
    "軍工無人機": ['軍工', '無人機', '國防'],
    "航運": ['航運', '貨櫃', '散裝'],
    "車用電子": ['車用電子', '電動車', '自駕'],
    "面板": ['面板', 'Micro LED'],
    "蘋果供應鏈": ['蘋果供應鏈', 'iPhone', '摺疊機'],
    "生技醫療": ['生技', '新藥'],
    "金融": ['金融股', '金控'],
    "營建資產": ['營建', '資產股'],
    "綠能儲能": ['綠能', '儲能', '風電', '太陽能'],
    "網通": ['網通', '交換器', 'WiFi'],
}
DAYS, RECENT, MIN_CO, MIN_WEIGHT = 30, 3, 5, 0.3
SOURCE_W = {"ptt": 0.5, "news": 0.3, "trends": 0.2}
START_HEAT, END_HEAT, END_DAYS = 2.0, 1.2, 3
HOLIDAY_W = 0.3
HOLIDAYS = set()  # 可手動加休市日，例如 {"2027-01-01"}
STOP = set("公司 股票 股價 市場 台股 新聞 今天 目前 表示 投資 大盤 記者 標題 內文 來源 心得 請益 網址 產業 個股 國際 價值 營運 電子 布局 大廠 中心 外國 美國 日本 聊天 頭條 高價 技術 實體 物理 產品量 公股 概念股 模組 營收 獲利 成長 需求 市值 法人 外資 投信 指數".split())
BASE = Path(__file__).resolve().parent
TW = dt.timezone(dt.timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0"}

def open_db():
    db = sqlite3.connect(BASE / "heat.db")
    db.execute("CREATE TABLE IF NOT EXISTS docs(url TEXT PRIMARY KEY, src TEXT, day TEXT, text TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS done(key TEXT PRIMARY KEY)")
    return db

def get(url, **kw):
    for i in range(3):
        try:
            r = requests.get(url, headers=UA, timeout=20, **kw)
            r.raise_for_status()
            time.sleep(0.5)  # 放慢速度，避免造成網站負擔
            return r
        except requests.RequestException as e:
            err = e
            time.sleep(2 * (i + 1))
    raise err

def crawl_ptt(db, start):
    url, old_pages = "https://www.ptt.cc/bbs/Stock/index.html", 0
    while url and old_pages < 3:
        soup = BeautifulSoup(get(url, cookies={"over18": "1"}).text, "html.parser")
        stamps = []
        for a in soup.select("div.r-ent div.title a"):
            m = re.search(r"/M\.(\d+)\.", a["href"])
            if not m: continue
            day = dt.datetime.fromtimestamp(int(m[1]), TW).date()
            stamps.append(day)
            link = "https://www.ptt.cc" + a["href"]
            fresh = day >= dt.datetime.now(TW).date() - dt.timedelta(days=1)
            if day < start or (not fresh and db.execute("SELECT 1 FROM docs WHERE url=?", (link,)).fetchone()):
                continue
            try:
                page = BeautifulSoup(get(link, cookies={"over18": "1"}).text, "html.parser")
            except requests.RequestException:
                continue
            main = page.select_one("#main-content")
            if not main: continue
            for x in main.select("div.article-metaline, div.article-metaline-right, div.push, span.f2"):
                x.extract()
            db.execute("INSERT OR REPLACE INTO docs VALUES(?,?,?,?)",
                       (link, "ptt", str(day), a.text + "\n" + main.get_text()))
        db.commit()
        # 用整頁最新日期判斷，避免置底舊文讓爬蟲提早停止
        old_pages = old_pages + 1 if stamps and max(stamps) < start else 0
        prev = next((a for a in soup.select("a.btn.wide") if "上頁" in a.text), None)
        url = "https://www.ptt.cc" + prev["href"] if prev and prev.get("href") else None

def crawl_news(db, start, end):
    day = start
    while day <= end:
        for theme, seeds in THEMES.items():
            key = f"news|{theme}|{day}" + (f"|{','.join(seeds)}" if theme in EDITED else "")
            if day < end - dt.timedelta(days=1) and db.execute("SELECT 1 FROM done WHERE key=?", (key,)).fetchone():
                continue
            q = f"({' OR '.join(seeds)}) 台股 after:{day - dt.timedelta(days=1)} before:{day + dt.timedelta(days=1)}"
            try:
                r = get("https://news.google.com/rss/search",
                        params={"q": q, "hl": "zh-TW", "gl": "TW", "ceid": "TW:zh-Hant"})
                for it in ET.fromstring(r.content).iter("item"):
                    d = parsedate_to_datetime(it.findtext("pubDate")).astimezone(TW).date()
                    if d != day: continue
                    title = it.findtext("title").rsplit(" - ", 1)[0]
                    db.execute("INSERT OR IGNORE INTO docs VALUES(?,?,?,?)", (it.findtext("link"), "news", str(d), title))
            except (requests.RequestException, ET.ParseError) as e:
                print("新聞略過", theme, day, type(e).__name__)
                continue
            db.execute("INSERT OR IGNORE INTO done VALUES(?)", (key,))
            db.commit()
        day += dt.timedelta(days=1)

trends_off = False

def trends(words, index):
    """回傳每日搜尋指數；失敗時回傳 None，不中斷程式"""
    global trends_off
    if trends_off: return None
    try:
        from pytrends.request import TrendReq
        api = TrendReq(hl="zh-TW", tz=-480)
        api.build_payload(words[:5], timeframe=f"{index[0].date()} {index[-1].date()}", geo="TW")
        df = api.interest_over_time()
        time.sleep(5)
        return df.drop(columns="isPartial", errors="ignore").reindex(index) if len(df) else None
    except Exception as e:
        trends_off = True
        print("Google Trends 略過:", type(e).__name__)
        return None

def tokenize(text):
    return {w.word for w in pseg.cut(text)
            if len(w.word) >= 2 and w.flag.startswith(("n", "eng", "x"))
            and w.word not in STOP and re.fullmatch(r"[A-Za-z][A-Za-z0-9]+|[A-Za-z0-9]*[\u4e00-\u9fff]+", w.word)}

def npmi(n, a, b, ab):
    if ab < MIN_CO: return 0.0
    if ab == n: return 1.0
    return max(0.0, math.log(ab * n / (a * b)) / -math.log(ab / n))

def today_fraction(index):
    """最後一天若是今天，回傳已經過的比例（最低 0.25，避免清晨暴衝）"""
    now = dt.datetime.now(TW)
    if index[-1].date() != now.date(): return 1.0
    return max(0.25, (now.hour * 60 + now.minute) / 1440)

def full_day(counts):
    """把今天的篇數換算成全天"""
    counts = counts.astype(float)
    counts.iloc[-1] /= today_fraction(counts.index)
    return counts

def day_weights(docs, index):
    """週末、指定休市日、或 PTT 發文量不到中位數一半的日子降權"""
    n = full_day(docs[docs.src == "ptt"].groupby("day").size().reindex(index))
    off = (index.dayofweek >= 5) | index.strftime("%Y-%m-%d").isin(HOLIDAYS) | (n < n.median() * 0.5).to_numpy()
    return pd.Series(1.0, index=index).mask(off, HOLIDAY_W)

def ratio(series, w):
    """近3天加權平均 ÷ 之前加權平均；近期多為假日時，結果往 1 收斂"""
    wv = w.where(series.notna())
    wv.iloc[-1] *= today_fraction(series.index)  # 今天資料較少，影響力按比例
    mean = lambda x, n, mp: (x * wv).rolling(n, min_periods=mp).sum() / wv.rolling(n, min_periods=mp).sum()
    recent = mean(series, RECENT, RECENT)
    base = mean(series, DAYS - RECENT, 14).shift(RECENT)
    return 1 + ((recent + 1) / (base + 1) - 1) * w.rolling(RECENT).mean()

def duration(heat):
    days = cold = 0
    for h in heat.dropna():
        if days == 0:
            days = 1 if h >= START_HEAT else 0
        else:
            days += 1
            cold = cold + 1 if h < END_HEAT else 0
            if cold >= END_DAYS: days = cold = 0
    return max(days - cold, 0)

def analyze(docs, index, trend_fn=trends, cache=None, companies=()):
    """docs: DataFrame[src, day, text]"""
    for w in sum(THEMES.values(), []):
        jieba.add_word(w, freq=100000, tag="n")
    docs = docs.assign(day=pd.to_datetime(docs.day))
    docs = docs[docs.day.isin(index)].reset_index(drop=True)
    print(f"分析 {len(docs)} 篇，斷詞中（可能需要幾分鐘）…", flush=True)
    cache = cache if cache is not None else {}
    def cached(text):
        key = hashlib.md5(text[:3000].encode()).hexdigest()
        if key not in cache: cache[key] = " ".join(tokenize(text[:3000]))
        return set(cache[key].split())
    names = {n for n in companies if len(n) >= 2 and n not in SKIP_NAMES}
    docs["tok"] = docs.text.map(lambda t: cached(t) | entities(t) | {n for n in names if n in t})
    allowed = names | set(LEXICON)
    for theme, seeds in THEMES.items():  # 種子詞用字串比對，避免斷詞漏掉
        docs[theme] = docs.text.map(lambda t: any(s.lower() in t.lower() for s in seeds))
    try:
        from gensim.models import Word2Vec
        wv = Word2Vec([sorted(t) for t in docs.tok], vector_size=100, window=50,
                      min_count=MIN_CO, sg=1, epochs=8, seed=1, workers=1).wv
    except Exception as e:
        print("詞向量略過:", e); wv = None
    df_count = pd.Series([w for t in docs.tok for w in t]).value_counts()
    vocab = [w for w, c in df_count.items() if c >= MIN_CO and w in allowed]
    n, summary, relations, series = len(docs), [], [], {}
    weights = day_weights(docs, index)
    postings = {}  # 詞 -> 出現的文章編號，避免每個詞都掃一遍全部文章
    for i, toks in enumerate(docs.tok):
        for w in toks: postings.setdefault(w, []).append(i)
    def mask(w):
        m = pd.Series(False, index=docs.index)
        m.iloc[postings.get(w, [])] = True
        return m
    all_seeds = {s.lower() for v in THEMES.values() for s in v}
    for theme, seeds in THEMES.items():
        hit = docs[theme]
        cand = []
        hit_values, hit_n = hit.to_numpy(), int(hit.sum())
        for w in vocab:
            if w.lower() in all_seeds: continue
            ids = postings[w]
            score = npmi(n, hit_n, len(ids), int(hit_values[ids].sum()))
            if score <= 0: continue
            vec = None
            if wv is not None and w in wv:
                sims = [float(wv.similarity(w, s)) for s in seeds if s in wv]
                vec = max(0.0, max(sims)) if sims else None
            cand.append({"題材": theme, "詞": w, "npmi": score, "vec": vec, "trend": None})
        cand = sorted(cand, key=lambda c: -c["npmi"])[:15]
        tr = trend_fn([seeds[0]] + [c["詞"] for c in cand[:4]], index)
        if tr is not None:
            diff = tr.diff()
            for c in cand[:4]:
                if c["詞"] in diff:
                    r = diff[seeds[0]].corr(diff[c["詞"]])
                    c["trend"] = max(0.0, r) if pd.notna(r) else None
        for c in cand:  # 缺少的方法不計，其餘權重重新分配
            parts = [(0.4, c["npmi"]), (0.3, c["vec"]), (0.3, c["trend"])]
            parts = [(w, v) for w, v in parts if v is not None]
            c["權重"] = sum(w * v for w, v in parts) / sum(w for w, _ in parts)
        keep = [c for c in cand if c["權重"] >= MIN_WEIGHT]
        relations += keep
        terms = [(theme, 1.0, hit)] + [(c["詞"], c["權重"], mask(c["詞"])) for c in keep if LEXICON.get(c["詞"], ("",))[0] == theme]
        heat = {}
        for src in ("ptt", "news"):
            m = docs.src == src
            if not m.any(): continue
            have = index.isin(docs[m].day)  # 整天沒資料＝抓取缺漏
            parts = [ratio(full_day(docs[m & h].groupby("day").size().reindex(index, fill_value=0).where(have)), weights) * w for _, w, h in terms]
            heat[src] = sum(parts) / sum(w for _, w, _ in terms)
        if tr is not None and seeds[0] in tr:
            t = tr[seeds[0]].astype(float)
            if today_fraction(index) < 1: t.iloc[-1] = float("nan")  # Trends 今天尚不完整
            heat["trends"] = ratio(t, weights).ffill(limit=1)
        total = (sum(v.fillna(0) * SOURCE_W[s] for s, v in heat.items())
                 / sum(v.notna() * SOURCE_W[s] for s, v in heat.items()))
        series[theme] = total
        row = {"題材": theme, "熱度": total.iloc[-1], "持續天數": duration(total),
               "近3天提及篇數": int((hit & docs.day.isin(index[-RECENT:])).sum())}
        row.update({s: v.iloc[-1] for s, v in heat.items()})
        row["狀態"] = "熱門" if row["熱度"] >= START_HEAT else "升溫" if row["熱度"] >= END_HEAT else "一般" if pd.notna(row["熱度"]) else "資料不足"
        summary.append(row)
    return (pd.DataFrame(summary).sort_values("熱度", ascending=False).round(2),
            pd.DataFrame(relations).round(2), pd.DataFrame(series).round(2))

WATCH = ["CoWoS", "液冷", "台積電", "川普"]  # 要追蹤關聯的特定詞彙，可自行增減

def dedupe(docs):
    """排除複製訊息：網址、標點、引言不計；內容相同或八成以上相似只留最早一篇（同來源、3天內）"""
    def clean(t):
        t = "\n".join(l for l in t.split("\n") if not l.startswith((":", "※", ">")))
        t = re.sub(r"https?://\S+|Re:|Fw:|\[[^\]]{1,4}\]", "", t)
        return re.sub(r"\W+", "", t).lower()[:1000]
    docs = docs.sort_values("day", kind="stable")
    exact, buckets, keep = set(), {}, []
    for i, src, day, text in zip(docs.index, docs.src, pd.to_datetime(docs.day), docs.text):
        c = clean(text)
        grams = {c[j:j + 8] for j in range(0, max(1, len(c) - 7))}
        keys = [(src, h) for h in sorted(map(hash, grams))[:6]]
        dup = (src, c) in exact or (len(c) >= 30 and any(
            (day - d).days <= 3 and len(grams & g) / len(grams | g) >= 0.8
            for k in keys for d, g in buckets.get(k, [])))
        if dup: continue
        if c: exact.add((src, c))
        for k in keys: buckets.setdefault(k, []).append((day, grams))
        keep.append(i)
    return docs.loc[keep].reset_index(drop=True)

SKIP_NAMES = {"全新", "大量", "世界", "第一", "統一", "中工", "大同", "聯合", "全台", "動力", "創新", "智能", "中美", "大成", "正新"}
STOCK_APIS = ["https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
              "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"]

def stock_list(db):
    """上市櫃公司清單（不含 ETF）；抓不到就用上次的"""
    db.execute("CREATE TABLE IF NOT EXISTS stocks(code TEXT PRIMARY KEY, name TEXT)")
    for url in STOCK_APIS:
        try:
            for r in get(url).json():
                code = r.get("公司代號") or r.get("SecuritiesCompanyCode")
                name = r.get("公司簡稱") or r.get("CompanyAbbreviation")
                if code and name:
                    db.execute("INSERT OR REPLACE INTO stocks VALUES(?,?)", (code.strip(), name.strip()))
        except Exception as e:
            print("股票清單讀取失敗:", type(e).__name__)
    db.commit()
    return dict(db.execute("SELECT code, name FROM stocks"))

def hot_stocks(docs, end, stocks):
    """每篇每檔只算一次；比對股名、(代號)、[標的] 後的代號"""
    recent = pd.to_datetime(docs.day) > pd.Timestamp(end) - pd.Timedelta(days=RECENT)
    rows = []
    for code, name in stocks.items():
        pat = rf"[(（]{code}(?:-TW)?[)）]|\[標的\]\s*{code}(?!\d)"
        if len(name) >= 2 and name not in SKIP_NAMES: pat += "|" + re.escape(name)
        hit = docs.text.str.contains(pat, regex=True)
        now = int((hit & recent).sum())
        if now:
            before = (hit & ~recent).sum() / (DAYS - RECENT)
            rows.append([code, name, now, int(hit.sum()), round(float((now / RECENT + 1) / (before + 1)), 2)])
    return sorted(rows, key=lambda r: (-r[2], -r[3]))[:30]

def watch_relations(db, docs, end, cache):
    """特定詞彙的關聯詞（NPMI），每天記錄一次"""
    db.execute("CREATE TABLE IF NOT EXISTS rel(day TEXT, term TEXT, word TEXT, score REAL, PRIMARY KEY(day, term, word))")
    toks = [set(cache[k].split()) if (k := hashlib.md5(t[:3000].encode()).hexdigest()) in cache else tokenize(t[:3000])
            for t in docs.text]
    count = {}
    for t in toks:
        for w in t: count[w] = count.get(w, 0) + 1
    out = {}
    for term in WATCH:
        hits = [t for t, x in zip(toks, docs.text) if term.lower() in x.lower()]
        co = {}
        for t in hits:
            for w in t:
                if w.lower() != term.lower(): co[w] = co.get(w, 0) + 1
        top = sorted(((npmi(len(toks), len(hits), count[w], c), w, c) for w, c in co.items()), reverse=True)[:8]
        old = {r[0] for r in db.execute("SELECT word FROM rel WHERE term=? AND day<? AND day>=?",
                                        (term, str(end), str(end - dt.timedelta(days=7))))}
        out[term] = [[w, round(float(v), 2), c, bool(old) and w not in old] for v, w, c in top if v > 0]
        db.execute("DELETE FROM rel WHERE day=? AND term=?", (str(end), term))
        db.executemany("INSERT INTO rel VALUES(?,?,?,?)", [(str(end), term, r[0], r[1]) for r in out[term]])
    db.execute("DELETE FROM rel WHERE day < ?", (str(end - dt.timedelta(days=365)),))
    db.commit()
    return out

ALIASES, EDITED, BAD_LINES = {}, set(), []

def load_words(path=None):
    """讀取 words.txt：追蹤 / 同義 / 排除 / 題材，不用改程式"""
    path = path or BASE / "words.txt"
    if not path.exists(): return
    for n, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"): continue
        kind, _, body = line.replace("：", ":").replace("＝", "=").replace("，", ",").partition(":")
        kind, body = kind.strip(), body.strip()
        key, _, val = body.partition("=")
        key, vals = key.strip(), [v.strip() for v in val.split(",") if v.strip()]
        if kind == "追蹤" and body:
            if body not in WATCH: WATCH.append(body)
        elif kind == "排除" and body: STOP.add(body)
        elif kind == "同義" and key and vals:
            for v in vals: ALIASES[v] = key
        elif kind == "題材" and key and vals:
            THEMES[key] = list(dict.fromkeys(THEMES.get(key, []) + vals)); EDITED.add(key)
        elif kind == "詞庫" and "/" in key and vals: add_lexicon(key, vals)
        else: BAD_LINES.append(n)

def apply_aliases(text):
    for alias, main_word in ALIASES.items():
        # 先比對正式名稱，避免「台積電」被換成「台積電電」
        text = re.sub(f"{re.escape(main_word)}|{re.escape(alias)}", lambda m: main_word, text)
    return text

def health(docs, index, stocks, removed):
    """系統健康度與詞彙健康度"""
    system = []
    for src, label in (("ptt", "PTT"), ("news", "新聞")):
        d = docs[docs.src == src]
        missing = int((~index.isin(pd.to_datetime(d.day))).sum())
        last = d.day.max() if len(d) else "無"
        ok = len(d) > 0 and missing <= 2 and pd.Timestamp(last) >= index[-1] - pd.Timedelta(days=1)
        system.append([label, f"{len(d)} 篇，缺 {missing} 天，最新 {last}", ok])
    system.append(["股票清單", f"{stocks} 家", stocks > 1000])
    system.append(["Google Trends", "本次中斷" if trends_off else "未回報錯誤", not trends_off])
    system.append(["複製訊息", f"排除 {removed} 篇", True])
    if BAD_LINES: system.append(["words.txt", f"第 {BAD_LINES} 行看不懂", False])
    words = []
    low = docs.text.str.lower()
    for group, terms in list(THEMES.items()) + [("追蹤詞", WATCH)]:
        for w in terms:
            n = int(low.str.contains(w.lower(), regex=False).sum())
            state = "失效" if n == 0 else "偏少" if n < MIN_CO else "太廣" if n > len(docs) * 0.2 else "健康"
            words.append([group, w, n, state])
    return {"system": system, "words": words}

def spread(docs, end, stocks, db):
    """出發點（技術/商品/人物/事件/題材）→ 公司：同一句提到才算，並記錄行為與首次出現日"""
    db.execute("CREATE TABLE IF NOT EXISTS links(core TEXT, company TEXT, first TEXT, PRIMARY KEY(core, company))")
    names = [n for n in stocks.values() if len(n) >= 2 and n not in SKIP_NAMES]
    cores = {w: [w] for w in LEXICON}
    for t, seeds in THEMES.items():
        cores["題材:" + t] = seeds + [w for w, v in LEXICON.items() if v[0] == t]
    found = {}
    for url, day, text in zip(docs.url if "url" in docs else [""] * len(docs), docs.day.astype(str).str[:10], docs.text):
        for sent in re.split(r"[。！？!?\n]", text):
            firms = [n for n in names if n in sent]
            if not firms or len(firms) > 4: continue  # 一次列很多家多半是盤勢整理
            low = sent.lower()
            acts = [k for k, pat in ACTIONS.items() if re.search(pat, sent)]
            for core, terms in cores.items():
                if not any(t.lower() in low for t in terms): continue
                for f in firms:
                    if f == core: continue
                    x = found.setdefault((core, f), {"docs": {}, "acts": set(), "ev": []})
                    key = url or text[:80]
                    x["docs"][key] = day; x["acts"].update(acts)
                    if acts and len(x["ev"]) < 2 and sent.strip()[:60] not in [e[1] for e in x["ev"]]:
                        x["ev"].append([day, sent.strip()[:60], url])
    out = {}
    recent = str(end - dt.timedelta(days=6))
    has_history = db.execute("SELECT 1 FROM links WHERE first < ?", (recent,)).fetchone()
    for (core, firm), x in found.items():
        n, real = len(x["docs"]), x["acts"] - {"否認/終止"}
        if n < 2 and not x["acts"]: continue
        level = "有爭議" if "否認/終止" in x["acts"] else "實質" if real and n >= 2 else "初步" if real else "同提"
        db.execute("INSERT OR IGNORE INTO links VALUES(?,?,?)", (core, firm, min(x["docs"].values())))
        first = db.execute("SELECT first FROM links WHERE core=? AND company=?", (core, firm)).fetchone()[0]
        out.setdefault(core, []).append({"c": firm, "n": n, "level": level, "acts": sorted(x["acts"]),
                                         "first": first, "new": bool(has_history) and first >= recent, "ev": x["ev"]})
    db.commit()
    rank = {"實質": 0, "初步": 1, "有爭議": 2, "同提": 3}
    return {k: sorted(v, key=lambda r: (rank[r["level"]], -r["n"]))[:12] for k, v in out.items()}

# 詞庫："題材/類型": 詞。只有這些詞與上市櫃公司名會成為關係詞
LEXICON_TEXT = """
AI伺服器/技術=NVLink,GB300,Rubin,AI工廠,ASIC伺服器
散熱/技術=液冷板,水冷板,均熱板,浸沒式,分歧管,快接頭,CDU
矽光子/技術=光收發模組,光纖陣列,磊晶,雷射二極體,NPO
先進封裝/技術=CoPoS,SoIC,面板級封裝,玻璃基板,TGV,中介層
記憶體/商品=HBM4,DDR5,SSD,企業級SSD
PCB與CCL/材料=玻纖布,HVLP銅箔,載板,鑽針
電源與BBU/技術=固態變壓器,超級電容,800V
低軌衛星/商品=Starlink,地面接收站,衛星天線
機器人/商品=Optimus,減速機,滾珠螺桿,靈巧手
重電/商品=GIS開關,配電盤,台電標案
綠能儲能/商品=儲能系統,離岸風電,固態電池
跨題材/人物=黃仁勳,馬斯克,蘇姿丰,奧特曼,魏哲家,川普
跨題材/事件=關稅,出口管制,降息,地緣政治
跨題材/公司=輝達,超微,博通,蘋果,特斯拉,OpenAI,谷歌,微軟,亞馬遜,Meta
"""
LEXICON = {}  # 詞 -> (題材, 類型)
ACTIONS = {"否認/終止": "否認|澄清|終止|取消|解約", "授權": "授權|技轉", "結盟": "結盟|合作|聯手|策略聯盟|簽約|合資",
           "投資併購": "併購|收購|入股|投資", "供應": "供應|出貨|打入|接單|訂單|供貨|得標", "研發量產": "研發|開發|發表|推出|量產|認證|送樣|切入|跨入|布局"}

def add_lexicon(key, words):
    theme, _, kind = key.partition("/")
    for w in words:
        if w.strip(): LEXICON[w.strip()] = (theme.strip(), kind.strip() or "技術")

for _line in LEXICON_TEXT.split():
    _k, _, _v = _line.partition("=")
    if _v: add_lexicon(_k, _v.split(","))

def entities(text):
    low = text.lower()
    return {w for w in LEXICON if w.lower() in low}

PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>台股題材熱度計</title><style>
:root{color-scheme:light dark;--bg:#f7f9fb;--fg:#17222d;--sub:#617080;--line:#d8dfe6;--hot:#d7263d;--warm:#e98a15;--cool:#8c9bab;--act:#1769aa}
@media(prefers-color-scheme:dark){:root{--bg:#111a23;--fg:#e8eef3;--sub:#9baaba;--line:#2c3a48;--act:#6db7ee}}
body{font:15px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg);max-width:720px;margin:auto;padding:0 12px 32px}
h2{font-size:18px;margin:12px 0 4px}h3{font-size:15px;margin:20px 0 6px}small{color:var(--sub)}a{color:var(--act)}mark{background:#fd3;color:#000}
nav{position:sticky;top:0;background:var(--bg);display:flex;overflow-x:auto;border-bottom:1px solid var(--line);z-index:1}
nav button{flex:1 0 auto;min-width:44px;border:0;border-bottom:3px solid transparent;background:none;color:var(--sub);padding:11px 0;font-size:15px}
nav button[aria-selected=true]{color:var(--fg);border-color:var(--act);font-weight:700}
input,select,button{font:inherit;color:inherit;background:transparent;border:1px solid var(--line);border-radius:6px;padding:6px 8px;margin:3px 2px}
select option{color:#000}#tq,#q{width:100%;box-sizing:border-box;margin:10px 0 4px}
.card{border-bottom:1px solid var(--line);padding:6px 0;cursor:pointer}
.row{display:grid;grid-template-columns:34px 7.2em 1fr 3.4em;align-items:center;gap:6px}
.row button{border:0;padding:4px;margin:0}.row b:last-child{text-align:right;font-variant-numeric:tabular-nums}
.bar{height:8px;background:var(--line)}.bar i{display:block;height:100%;background:var(--cool)}
.熱門 .bar i{background:var(--hot)}.升溫 .bar i{background:var(--warm)}.熱門 b:last-child{color:var(--hot)}
.more{padding:4px 0 6px 40px;font-size:13px}li{margin:8px 0}ul{padding-left:18px}#map th:first-child{position:sticky;left:0;background:var(--bg);text-align:left}
</style><h2>台股題材熱度 <small id="time"></small></h2>
<nav role="tablist"><button id="t0">排行</button><button id="t1">走勢</button><button id="t2">查找</button><button id="t3">收藏</button><button id="t4">個股</button><button id="t5">健康</button><button id="t6">擴散</button><button id="t7">編輯</button></nav>
<section id="p0"><input id="tq" placeholder="查找題材或關係詞"><label><input type="checkbox" id="only">只看標記</label>
<small>　倍數＝近期討論量 ÷ 平常，點一列看詳情</small><div id="cards"></div></section>
<section id="p1" hidden><select id="range"><option value="14">14天</option><option value="30">30天</option><option value="90">90天</option><option value="365">1年</option></select><button id="csv">下載 CSV</button>
<div id="chart"></div><h3>熱力圖</h3><div style="overflow-x:auto"><table id="map" style="border-collapse:collapse;font-size:12px;white-space:nowrap"></table></div>
<h3>歷史熱門題材</h3><ul id="past"></ul></section>
<section id="p2" hidden><input id="q" placeholder="關鍵字，空格＝同時符合"><select id="src"><option value="">全部來源</option><option value="ptt">PTT</option><option value="news">新聞</option></select>
<select id="days"><option value="14">近14天</option><option value="7">近7天</option><option value="3">近3天</option></select><button id="clear">清除題材篩選</button>
<div id="info"></div><ul id="list"></ul></section>
<section id="p3" hidden><h3>標記的題材</h3><div id="fav"></div><h3>保留的熱詞</h3>
<input id="nw" placeholder="輸入要收藏的詞"><button id="add">加入</button><div id="kept"></div>
<h3>詞彙關聯紀錄</h3><div id="watch"></div><h3>新熱詞候選</h3><small>☆ 加入收藏，★ 已收藏</small><div id="new"></div></section>
<section id="p4" hidden><small>近3天提及篇數最多的公司，點名稱查文章</small><div id="stocks"></div></section>
<section id="p5" hidden><h3>系統健康度</h3><div id="sys"></div><h3>詞彙健康度</h3><small>失效＝30天沒出現，偏少＝低於5篇，太廣＝超過兩成文章都有</small>
<label><input type="checkbox" id="bad" checked>只看需處理</label><div id="health"></div></section>
<section id="p6" hidden><small>選出發點，看它連到哪些公司</small><br><select id="nt" style="max-width:100%"></select><label><input type="checkbox" id="weak">含只是同提</label>
<div id="net"></div><small>紅＝實質（有行為詞且2篇以上）、橘＝初步、灰＝同提、紫＝有否認或終止。「新」＝近7天首次出現。自動判讀可能有誤，請看依據。</small><div id="nl"></div></section>
<section id="p7" hidden><h3>新增設定</h3><select id="kind"><option>詞庫</option><option>追蹤</option><option>同義</option><option>排除</option><option>題材</option></select>
<input id="k" placeholder="詞、題材，或詞庫的「題材/類型」"><input id="v" placeholder="別名或關鍵詞，逗號分隔（同義、題材用）"><button id="ins">加入</button>
<h3>words.txt 內容（可直接修改刪除）</h3><textarea id="ed" rows="12" style="width:100%;box-sizing:border-box;background:transparent;color:inherit"></textarea>
<button id="save">複製並開啟 GitHub</button><button id="undo">還原</button><div id="msg"></div></section>
<script>
const D=__DATA__,$=id=>document.getElementById(id);let theme="";
function el(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e}
function mark(node,text,words){if(!words.length){node.textContent=text;return}
 const re=new RegExp("("+words.map(w=>w.replace(/[.*+?^${}()|[\\]\\\\]/g,"\\\\$&")).join("|")+")","gi");
 text.split(re).forEach((p,i)=>node.append(i%2?el("mark",p):p))}
function load(k){try{return JSON.parse(localStorage.getItem(k))||[]}catch(e){return[]}}
let stars=load("stars"),words=load("words");
function toggle(list,key,v){const i=list.indexOf(v);i<0?list.push(v):list.splice(i,1);try{localStorage.setItem(key,JSON.stringify(list))}catch(e){}}
function link(text,href){const a=el("a",text);a.href=href;if(href[0]!=="#"){a.target="_blank";a.rel="noopener"}return a}
function cards(){const key=($("tq").value||"").toLowerCase();
 const rows=D.summary.filter(r=>{const n=r["題材"];return(!$("only").checked||stars.includes(n))&&(!key||[n,...D.terms[n]].join(" ").toLowerCase().includes(key))})
  .sort((a,b)=>stars.includes(b["題材"])-stars.includes(a["題材"]));
 $("cards").replaceChildren(...rows.map(r=>{const name=r["題材"],c=el("div",undefined,"card "+r["狀態"]),row=el("div",undefined,"row");
 const star=el("button",stars.includes(name)?"★":"☆");star.onclick=e=>{e.stopPropagation();toggle(stars,"stars",name);cards()};
 const bar=el("div",undefined,"bar"),fill=el("i");fill.setAttribute&&fill.setAttribute("style","width:"+Math.min(100,(r["熱度"]||0)/3*100)+"%");bar.append(fill);
 row.append(star,el("b",name),bar,el("b",r["熱度"]===""?"–":Number(r["熱度"]).toFixed(2)));c.append(row);
 if(theme===name){const m=el("div",undefined,"more"),view=el("button","看相關文章");view.onclick=e=>{e.stopPropagation();tab(2)};
  m.append(el("div",r["狀態"]+"，持續 "+r["持續天數"]+" 天，近3天 "+r["近3天提及篇數"]+" 篇"),el("div","關係詞："+(D.terms[name].slice(D.seeds[name].length).join("、")||"無")),view,link("Google 新聞","https://news.google.com/search?hl=zh-TW&gl=TW&ceid=TW:zh-Hant&q="+encodeURIComponent(name+" 台股")),el("span","　"),link("本題材連結","#t="+encodeURIComponent(name)));c.append(m)}
 c.onclick=e=>{if(e.target.tagName==="A")return;theme=theme===name?"":name;cards();find();draw()};return c}));
 const fav=stars.map(n=>{const r=D.summary.find(x=>x["題材"]===n),d=el("div",undefined,"card");
  const go=el("button",n+(r?"　"+r["熱度"]+" 倍　"+r["狀態"]:"　（已無此題材）"));go.onclick=()=>{theme=D.terms[n]?n:"";tab(0);cards();find();draw()};
  const x=el("button","移除");x.onclick=()=>{toggle(stars,"stars",n);cards()};d.append(go,x);return d});
 $("fav").replaceChildren(...(fav.length?fav:[el("small","到排行頁按 ☆ 即可加入")]));
 const kept=words.map(w=>{const d=el("div",undefined,"card"),low=w.toLowerCase(),hits=D.docs.filter(x=>x.text.toLowerCase().includes(low));
  const rel=Object.keys(D.terms).map(n=>[n,hits.filter(x=>D.terms[n].some(t=>x.text.toLowerCase().includes(t.toLowerCase()))).length]).filter(r=>r[1]).sort((a,b)=>b[1]-a[1]).slice(0,3);
  const go=el("button",w+"　"+hits.length+" 篇");go.onclick=()=>search(w);
  const x=el("button","移除");x.onclick=()=>{toggle(words,"words",w);cards()};
  d.append(go,x,el("div","常一起出現："+(rel.map(r=>r[0]+"("+r[1]+")").join("、")||"無"),"more"));return d});
 $("kept").replaceChildren(...(kept.length?kept:[el("small","尚未收藏詞彙")]));
 D.new.forEach(([w],i)=>{if(newStars[i])newStars[i].textContent=words.includes(w)?"★":"☆"})}
function search(w){$("q").value=w;theme="";cards();find();tab(2)}
const newStars=[];
function past(){const days=Object.keys(D.history).sort(),out=[];
 D.summary.forEach(r=>{const n=r["題材"],hot=days.filter(d=>D.history[d][n]>=2);if(!hot.length)return;
  const peak=Math.max(...hot.map(d=>D.history[d][n]));const li=el("li");
  li.append(link(n,"#t="+encodeURIComponent(n)),el("small","　熱門 "+hot.length+" 天｜"+hot[0]+" ～ "+hot.at(-1)+"｜最高 "+peak+" 倍　"),
  link("當時新聞","https://www.google.com/search?tbm=nws&q="+encodeURIComponent(n+" 台股 after:"+hot[0]+" before:"+hot.at(-1))));out.push(li)});
 $("past").replaceChildren(...(out.length?out:[el("li","尚無紀錄")]))}
function jump(){const h=(globalThis.location&&location.hash)||"";if(h.startsWith("#t=")){const n=decodeURIComponent(h.slice(3));if(D.terms[n]){theme=n;cards();find();draw()}}}
function find(){const keys=$("q").value.toLowerCase().split(/\\s+/).filter(Boolean),terms=theme?D.terms[theme]:[];
 const since=new Date(new Date(D.end)-($("days").value-1)*864e5).toISOString().slice(0,10);
 const hits=D.docs.filter(d=>{const t=d.text.toLowerCase();return d.day>=since&&(!$("src").value||d.src===$("src").value)
  &&keys.every(k=>t.includes(k))&&(!terms.length||terms.some(w=>t.includes(w.toLowerCase())))});
 $("info").textContent=(theme?"題材："+theme+"｜":"")+"找到 "+hits.length+" 篇，顯示最新 40 篇";
 $("list").replaceChildren(...hits.slice(0,40).map(d=>{const li=el("li"),a=el("a"),words=[...keys,...terms];
  const title=d.text.split("\\n")[0];mark(a,title,words);
  a.href=/^https?:/.test(d.url)?d.url:"https://www.google.com/search?q="+encodeURIComponent(title);a.target="_blank";a.rel="noopener";
  li.append(el("small",d.day+" "+d.src+" "),a);
  const body=d.text.slice(title.length+1),low=body.toLowerCase(),i=Math.min(...words.map(w=>low.indexOf(w.toLowerCase())).filter(i=>i>=0));
  if(body&&isFinite(i)){const s=el("div");mark(s,"…"+body.slice(Math.max(0,i-30),i+60)+"…",words);li.append(s)}return li}))}
function draw(){const days=Object.keys(D.history).sort().slice(-$("range").value),names=D.summary.map(r=>r["題材"]);
 const row=(cells)=>{const tr=el("tr");tr.append(...cells);return tr};
 $("map").replaceChildren(row([el("th",""),...days.map(d=>el("th",d.slice(5)))]),...names.map(n=>{const h=el("th",n);h.style.cursor="pointer";h.onclick=()=>{theme=n;cards();find();draw()};
  return row([h,...days.map(d=>{const v=D.history[d][n],td=el("td",v===undefined?"–":v.toFixed(1));td.style.padding="4px";td.style.textAlign="center";
   if(v!==undefined)td.style.background="rgba(230,50,50,"+Math.max(0,Math.min(1,(v-0.8)/1.7)).toFixed(2)+")";return td})])}));
 const n=theme||names[0],vals=days.map(d=>D.history[d][n]),top=Math.max(2.5,...vals.filter(v=>v!==undefined));
 const x=i=>30+i*(320/Math.max(1,days.length-1)),y=v=>150-v/top*135;
 const pts=vals.map((v,i)=>v===undefined?null:x(i)+","+y(v)).filter(Boolean);
 $("chart").innerHTML='<svg viewBox="0 0 360 170" width="100%" fill="currentColor" font-size="10"><line x1="30" x2="350" y1="'+y(2)+'" y2="'+y(2)+'" stroke="#e33" stroke-dasharray="4"/><line x1="30" x2="350" y1="150" y2="150" stroke="#888"/><text x="2" y="'+y(2)+'">2倍</text><text x="2" y="150">0</text><polyline fill="none" stroke="#38f" stroke-width="2" points="'+pts.join(" ")+'"/>'+vals.map((v,i)=>v===undefined?"":'<circle cx="'+x(i)+'" cy="'+y(v)+'" r="2.5" fill="#38f"/>').join("")+'<text x="30" y="165">'+(days[0]||"")+'</text><text x="350" y="165" text-anchor="end">'+(days.at(-1)||"")+'</text></svg>';
 $("chart").prepend(el("b",n+" 走勢"))}
$("range").oninput=draw;
$("csv").onclick=()=>{const names=D.summary.map(r=>r["題材"]),rows=[["日期",...names],...Object.keys(D.history).sort().map(d=>[d,...names.map(n=>D.history[d][n]??"")])];
 const a=el("a");a.href=URL.createObjectURL(new Blob(["\ufeff"+rows.map(r=>r.join(",")).join("\\n")],{type:"text/csv"}));a.download="heat_history.csv";a.click()};
D.new.forEach(([w,c,r],i)=>{const b=el("button",w+" "+r+"倍("+c+")");b.onclick=()=>search(w);const k=el("button",words.includes(w)?"★":"☆");k.onclick=()=>{toggle(words,"words",w);cards()};newStars[i]=k;$("new").append(b,k," ")});
$("add").onclick=()=>{const w=($("nw").value||"").trim();if(w&&!words.includes(w))toggle(words,"words",w);$("nw").value="";cards()};
$("watch").replaceChildren(...Object.entries(D.watch).map(([t,list])=>{const d=el("div",undefined,"card"),days=D.track[t]||[],top=Math.max(1,...days);
 const spark=el("span",days.map(v=>v?"▁▂▃▄▅▆▇█"[Math.round(v/top*7)]:"·").join(""));
 d.append(el("b",t+"　"),spark,el("small","　近3天 "+days.slice(-3).reduce((a,v)=>a+v,0)+" 篇"),el("div",list.map(r=>r[0]+" "+r[1]+(r[3]?"（新）":"")).join("、")||"資料不足","more"));d.onclick=()=>search(t);return d}));
if(D.repo)$("watch").append(link("編輯 words.txt","https://github.com/"+D.repo+"/edit/main/words.txt"));
$("sys").replaceChildren(...D.health.system.map(([n,t,ok])=>el("div",(ok?"✅ ":"⚠️ ")+n+"："+t,"card")));
function showHealth(){const list=D.health.words.filter(w=>!$("bad").checked||w[3]!=="健康");
 const total=D.health.words.length,good=D.health.words.filter(w=>w[3]==="健康").length;
 $("health").replaceChildren(el("b","健康率 "+(total?Math.round(good/total*100):0)+"%（"+good+"/"+total+"）"),...list.map(([g,w,n,state])=>el("div",state+"｜"+w+"（"+g+"）"+n+" 篇","card")))}
$("bad").onchange=showHealth;showHealth();
$("stocks").replaceChildren(...(D.stocks.length?D.stocks.map(([code,name,now,total,r],i)=>{const d=el("div",undefined,"card"),b=el("button",(i+1)+". "+name+" "+code);b.onclick=()=>search(name);d.append(b,el("small","　近3天 "+now+" 篇｜30天 "+total+" 篇｜"+r+" 倍"));return d}):[el("small","沒有股票資料，請查看執行紀錄")]));
["q","src","days"].forEach(i=>$(i).oninput=find);function tab(n){for(let i=0;i<8;i++){$("p"+i).hidden=i!==n;$("t"+i).ariaSelected=String(i===n)}}
const NL=String.fromCharCode(10);
const COLOR={"實質":"#d7263d","初步":"#e98a15","同提":"#8c9bab","有爭議":"#8e44ad"};
function net(){const key=$("nt").value,list=(D.net[key]||[]).filter(r=>$("weak").checked||r.level!=="同提");let g="";
 list.forEach((r,j)=>{const a=j/list.length*6.283,px=180+128*Math.cos(a),py=170+128*Math.sin(a);
  g+='<line x1="180" y1="170" x2="'+px+'" y2="'+py+'" stroke="'+COLOR[r.level]+'" stroke-width="'+Math.min(6,1+r.n/3)+'"/><circle cx="'+px+'" cy="'+py+'" r="15" fill="'+COLOR[r.level]+'"/><text x="'+px+'" y="'+(py+27)+'" text-anchor="middle">'+esc(r.c)+(r["new"]?"（新）":"")+'</text>'});
 $("net").innerHTML=list.length?'<svg viewBox="0 0 360 350" width="100%" fill="currentColor" font-size="11">'+g+'<circle cx="180" cy="170" r="38" fill="#1769aa"/><text x="180" y="174" fill="#fff" text-anchor="middle">'+esc(key.replace("題材:",""))+'</text></svg>':"目前沒有足夠依據的公司連結";
 $("nl").replaceChildren(...list.map(r=>{const d=el("div",undefined,"card"),b=el("button",r.c+(r["new"]?"（新）":""));b.onclick=()=>search(r.c);
  d.append(b,el("small","　"+r.level+"｜"+(r.acts.join("、")||"無行為詞")+"｜"+r.n+" 篇｜首見 "+r.first));
  r.ev.forEach(([day,text,url])=>{const p=el("div",undefined,"more");p.append(link(day.slice(5)+" "+text,/^https?:/.test(url)?url:"https://www.google.com/search?q="+encodeURIComponent(text)));d.append(p)});return d}))}
function esc(v){return String(v).split("&").join("&amp;").split("<").join("&lt;")}
const groups={"題材":Object.keys(D.net).filter(k=>k.startsWith("題材:"))};
Object.keys(D.net).filter(k=>!k.startsWith("題材:")).forEach(k=>{const g=(D.lex[k]||["","其他"])[1];(groups[g]=groups[g]||[]).push(k)});
const opts=[];Object.entries(groups).forEach(([g,keys])=>keys.forEach(k=>{const o=el("option",g+"｜"+k.replace("題材:",""));o.value=k;opts.push(o)}));
$("nt").replaceChildren(...opts);$("nt").value=opts.length?opts[0].value:"";$("nt").onchange=$("weak").onchange=net;net();
let draft=null;try{draft=localStorage.getItem("draft")}catch(e){}
$("ed").value=draft===null?D.wordsfile:draft;
function keep(){try{localStorage.setItem("draft",$("ed").value)}catch(e){}}
$("ed").oninput=keep;
$("ins").onclick=()=>{const kind=$("kind").value,k=($("k").value||"").trim(),v=($("v").value||"").trim(),pair=kind==="同義"||kind==="題材"||kind==="詞庫";
 if(!k||(pair&&!v)){$("msg").textContent="欄位沒填完整";return}
 $("ed").value=$("ed").value.trimEnd()+NL+kind+": "+k+(pair?"="+v:"")+NL;$("k").value=$("v").value="";$("msg").textContent="已加入，尚未儲存到 GitHub";keep()};
$("undo").onclick=()=>{$("ed").value=D.wordsfile;try{localStorage.removeItem("draft")}catch(e){}};
$("save").onclick=()=>{const done=()=>{$("msg").textContent="已複製。到 GitHub 全選、貼上、Commit，再按 Run workflow";if(D.repo)window.open("https://github.com/"+D.repo+"/edit/main/words.txt","_blank")};
 const fail=()=>{$("ed").select();$("msg").textContent="無法自動複製，請手動全選複製"};
 navigator.clipboard?navigator.clipboard.writeText($("ed").value).then(done,fail):fail()};
$("time").textContent="更新 "+D.time;
for(let i=0;i<8;i++)$("t"+i).onclick=()=>tab(i);
$("clear").onclick=()=>{theme="";cards();find();draw()};
$("tq").oninput=$("only").onchange=cards;globalThis.onhashchange=jump;cards();find();draw();past();tab(0);jump();
</script>"""

def new_words(docs, end, cache={}):
    """不在現有題材內、近3天提及暴增的詞"""
    get_tok = lambda t: set(cache[k].split()) if (k := hashlib.md5(t[:3000].encode()).hexdigest()) in cache else tokenize(t[:300])
    d = docs.assign(tok=docs.text.map(get_tok), new=pd.to_datetime(docs.day) > pd.Timestamp(end) - pd.Timedelta(days=RECENT))
    known = {w.lower() for v in THEMES.values() for w in v}
    count = lambda x: pd.Series([w for t in x.tok for w in t], dtype=str).value_counts()
    now, old = count(d[d.new]), count(d[~d.new])
    rows = [(w, int(c), round((c / RECENT + 1) / (old.get(w, 0) / (DAYS - RECENT) + 1), 1))
            for w, c in now.items() if c >= 10 and w.lower() not in known]
    return sorted([r for r in rows if r[2] >= 2], key=lambda r: -r[2])[:20]

def update_history(db, series):
    """歷史熱度：存在資料庫，並從上次發布的網頁補回（防快取遺失）"""
    db.execute("CREATE TABLE IF NOT EXISTS history(day TEXT, theme TEXT, heat REAL, PRIMARY KEY(day, theme))")
    repo = os.getenv("GITHUB_REPOSITORY")
    if repo:
        owner, name = repo.split("/")
        try:
            m = re.search(r"const D=(\{.*?\}),\$=", get(f"https://{owner}.github.io/{name}/").text)
            for day, row in (json.loads(m[1]).get("history", {}) if m else {}).items():
                db.executemany("INSERT OR IGNORE INTO history VALUES(?,?,?)", [(day, t, v) for t, v in row.items()])
        except Exception as e:
            print("讀取舊網頁歷史略過:", type(e).__name__)
    for i, (day, row) in enumerate(series.iterrows()):
        verb = "REPLACE" if i >= len(series) - 2 else "IGNORE"  # 只更新最近兩天
        db.executemany(f"INSERT OR {verb} INTO history VALUES(?,?,?)",
                       [(str(day.date()), t, float(v)) for t, v in row.dropna().items()])
    cutoff = str((series.index[-1] - pd.Timedelta(days=365)).date())
    db.execute("DELETE FROM history WHERE day < ?", (cutoff,))
    db.commit()
    history = {}
    for day, theme, heat in db.execute("SELECT day, theme, heat FROM history ORDER BY day"):
        history.setdefault(day, {})[theme] = heat
    return history

def write_page(docs, summary, relations, end, history=None, cache={}, stocks=(), watch=None, checks=None, net=None):
    terms = {t: list(s) for t, s in THEMES.items()}
    for _, r in relations.iterrows():
        terms[r["題材"]].append(r["詞"])
    data = {"history": history or {}, "health": checks or {"system": [], "words": []}, "repo": os.getenv("GITHUB_REPOSITORY", ""),
            "track": {t: [int(docs[docs.text.str.contains(t, case=False, regex=False)].day.astype(str).str[:10].eq(str(d.date())).sum())
                          for d in pd.date_range(end=end, periods=14)] for t in WATCH},
            "stocks": list(stocks), "net": net or {}, "lex": LEXICON, "wordsfile": (BASE / "words.txt").read_text(encoding="utf-8-sig") if (BASE / "words.txt").exists() else "", "watch": watch or {}, "end": str(end), "time": dt.datetime.now(TW).strftime("%m/%d %H:%M"), "seeds": THEMES, "terms": terms,
            "summary": summary.fillna("").to_dict("records"),
            "new": new_words(docs, end, cache),
            "docs": docs[pd.to_datetime(docs.day) > pd.Timestamp(end) - pd.Timedelta(days=14)].groupby(["day", "src"]).head(60)
                    .assign(text=lambda d: d.text.str[:1500].str.strip()).sort_values("day", ascending=False).to_dict("records")}
    blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    page = PAGE.replace("__END__", str(end)).replace("__DATA__", blob)
    for name in (f"report_{end}.html", "latest.html"):
        (BASE / name).write_text(page, encoding="utf-8")

def main():
    end = dt.datetime.now(TW).date()  # 含今天（未滿一天會按比例換算）
    start = end - dt.timedelta(days=DAYS - 1)
    load_words()
    db = open_db()
    for name, job in (("PTT", lambda: crawl_ptt(db, start)), ("新聞", lambda: crawl_news(db, start, end))):
        print("抓取", name, "中…")
        try: job()
        except Exception as e: print(f"{name} 抓取失敗: {e}")
    docs = pd.read_sql("SELECT url, src, day, text FROM docs WHERE day BETWEEN ? AND ?", db, params=(str(start), str(end)))
    if docs.empty: raise SystemExit("沒有資料，請檢查網路")
    before = len(docs)
    docs = dedupe(docs)
    removed = before - len(docs)
    print(f"排除複製訊息 {removed} 篇")
    docs["text"] = docs.text.map(apply_aliases)
    print(docs.src.value_counts().to_string())
    db.execute("CREATE TABLE IF NOT EXISTS tok(key TEXT PRIMARY KEY, words TEXT)")
    cache = dict(db.execute("SELECT key, words FROM tok"))
    stocks = stock_list(db)
    summary, relations, series = analyze(docs, pd.date_range(start, end), cache=cache, companies=stocks.values())
    write_page(docs, summary, relations, end, update_history(db, series), cache,
               hot_stocks(docs, end, stocks), watch_relations(db, docs, end, cache),
               health(docs, pd.date_range(start, end), len(stocks), removed),
               spread(docs, end, stocks, db))
    db.execute("DELETE FROM docs WHERE day < ?", (str(start - dt.timedelta(days=5)),))
    used = {hashlib.md5(t[:3000].encode()).hexdigest() for t in docs.text}
    db.execute("DELETE FROM tok")
    db.executemany("INSERT INTO tok VALUES(?,?)", ((k, v) for k, v in cache.items() if k in used))
    db.commit()
    db.execute("VACUUM")
    series.to_csv(BASE / "heat_daily.csv", encoding="utf-8-sig")
    print(summary.to_string(index=False))

if __name__ == "__main__":
    main()
