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
            fresh = day >= dt.datetime.now(TW).date() - dt.timedelta(days=2)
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
            key = f"news|{theme}|{day}"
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

def ratio(series):
    """近3天平均 ÷ 之前平均（+1 平滑，避免小基數暴衝）"""
    recent = series.rolling(RECENT).mean()
    base = series.shift(RECENT).rolling(DAYS - RECENT, min_periods=14).mean()
    return (recent + 1) / (base + 1)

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

def analyze(docs, index, trend_fn=trends, cache=None):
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
    docs["tok"] = docs.text.map(cached)
    for theme, seeds in THEMES.items():  # 種子詞用字串比對，避免斷詞漏掉
        docs[theme] = docs.text.map(lambda t: any(s.lower() in t.lower() for s in seeds))
    try:
        from gensim.models import Word2Vec
        wv = Word2Vec([sorted(t) for t in docs.tok], vector_size=100, window=50,
                      min_count=MIN_CO, sg=1, epochs=20, seed=1, workers=1).wv
    except Exception as e:
        print("詞向量略過:", e); wv = None
    df_count = pd.Series([w for t in docs.tok for w in t]).value_counts()
    vocab = [w for w, c in df_count.items() if c >= MIN_CO]
    n, summary, relations, series = len(docs), [], [], {}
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
        terms = [(theme, 1.0, hit)] + [(c["詞"], c["權重"], mask(c["詞"])) for c in keep]
        heat = {}
        for src in ("ptt", "news"):
            m = docs.src == src
            if not m.any(): continue
            have = index.isin(docs[m].day)  # 整天沒資料＝抓取缺漏
            parts = [ratio(docs[m & h].groupby("day").size().reindex(index, fill_value=0).where(have)) * w for _, w, h in terms]
            heat[src] = sum(parts) / sum(w for _, w, _ in terms)
        if tr is not None and seeds[0] in tr:
            heat["trends"] = ratio(tr[seeds[0]])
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

PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>台股題材熱度計</title><style>
:root{color-scheme:light dark}body{font-family:sans-serif;max-width:760px;margin:auto;padding:12px}
input,select{font-size:16px;padding:8px;margin:0 4px 8px 0;max-width:100%}
.card{border:1px solid #8886;border-left:6px solid #999;border-radius:8px;padding:10px;margin:8px 0;cursor:pointer}
.熱門{border-left-color:#e33;background:#e3333318}.升溫{border-left-color:#f90;background:#ff990018}
.on{outline:2px solid #38f}mark{background:#fd3;color:#000}small{opacity:.7}li{margin:8px 0}a{color:#38f}
</style><h2>台股題材熱度 __END__</h2><div id="cards"></div>
<h3>熱力圖與走勢</h3><select id="range"><option value="14">14天</option><option value="30">30天</option><option value="90">90天</option><option value="365">1年</option></select><button id="csv">下載 CSV</button>
<div style="overflow-x:auto"><table id="map" style="border-collapse:collapse;font-size:12px;white-space:nowrap"></table></div>
<small>顏色越紅越熱，點題材名看走勢。虛線＝熱門門檻 2 倍。</small><div id="chart"></div><h3>新熱詞候選（點一下查找）</h3><div id="new"></div><h3>資料查找</h3><input id="q" placeholder="關鍵字，空格＝同時符合"><select id="src"><option value="">全部來源</option><option value="ptt">PTT</option><option value="news">新聞</option></select>
<select id="days"><option value="14">近14天</option><option value="7">近7天</option><option value="3">近3天</option></select>
<div id="info"></div><ul id="list"></ul>
<script>
const D=__DATA__,$=id=>document.getElementById(id);let theme="";
function el(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e}
function mark(node,text,words){if(!words.length){node.textContent=text;return}
 const re=new RegExp("("+words.map(w=>w.replace(/[.*+?^${}()|[\\]\\\\]/g,"\\\\$&")).join("|")+")","gi");
 text.split(re).forEach((p,i)=>node.append(i%2?el("mark",p):p))}
function cards(){$("cards").replaceChildren(...D.summary.map(r=>{const name=r["題材"];
 const c=el("div",undefined,"card "+r["狀態"]+(theme===name?" on":""));
 c.append(el("b",name+"　"+r["熱度"]+" 倍　"+r["狀態"]),el("br"),
 el("small","持續 "+r["持續天數"]+" 天｜近3天 "+r["近3天提及篇數"]+" 篇｜關係詞："+(D.terms[name].slice(D.seeds[name].length).join("、")||"無")));
 c.onclick=()=>{theme=theme===name?"":name;cards();find();draw()};return c}))}
function find(){const keys=$("q").value.toLowerCase().split(/\\s+/).filter(Boolean),terms=theme?D.terms[theme]:[];
 const since=new Date(new Date(D.end)-($("days").value-1)*864e5).toISOString().slice(0,10);
 const hits=D.docs.filter(d=>{const t=d.text.toLowerCase();return d.day>=since&&(!$("src").value||d.src===$("src").value)
  &&keys.every(k=>t.includes(k))&&(!terms.length||terms.some(w=>t.includes(w.toLowerCase())))});
 $("info").textContent=(theme?"題材："+theme+"｜":"")+"找到 "+hits.length+" 篇，顯示最新 100 篇";
 $("list").replaceChildren(...hits.slice(0,100).map(d=>{const li=el("li"),a=el("a"),words=[...keys,...terms];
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
D.new.forEach(([w,c,r])=>{const b=el("button",w+" "+r+"倍("+c+")");b.onclick=()=>{theme="";$("q").value=w;cards();find()};$("new").append(b," ")});
["q","src","days"].forEach(i=>$(i).oninput=find);cards();find();draw();
</script>"""

def new_words(docs, end):
    """不在現有題材內、近3天提及暴增的詞"""
    d = docs.assign(tok=docs.text.str[:300].map(tokenize), new=pd.to_datetime(docs.day) > pd.Timestamp(end) - pd.Timedelta(days=RECENT))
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

def write_page(docs, summary, relations, end, history=None):
    terms = {t: list(s) for t, s in THEMES.items()}
    for _, r in relations.iterrows():
        terms[r["題材"]].append(r["詞"])
    data = {"history": history or {}, "end": str(end), "seeds": THEMES, "terms": terms,
            "summary": summary.fillna("").to_dict("records"),
            "new": new_words(docs, end),
            "docs": docs[pd.to_datetime(docs.day) > pd.Timestamp(end) - pd.Timedelta(days=14)].groupby(["day", "src"]).head(150)
                    .assign(text=lambda d: d.text.str[:1500]).sort_values("day", ascending=False).to_dict("records")}
    blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    page = PAGE.replace("__END__", str(end)).replace("__DATA__", blob)
    for name in (f"report_{end}.html", "latest.html"):
        (BASE / name).write_text(page, encoding="utf-8")

def main():
    end = dt.datetime.now(TW).date() - dt.timedelta(days=1)  # 只算完整的一天
    start = end - dt.timedelta(days=DAYS - 1)
    db = open_db()
    for name, job in (("PTT", lambda: crawl_ptt(db, start)), ("新聞", lambda: crawl_news(db, start, end))):
        print("抓取", name, "中…")
        try: job()
        except Exception as e: print(f"{name} 抓取失敗: {e}")
    docs = pd.read_sql("SELECT url, src, day, text FROM docs WHERE day BETWEEN ? AND ?", db, params=(str(start), str(end)))
    if docs.empty: raise SystemExit("沒有資料，請檢查網路")
    print(docs.src.value_counts().to_string())
    db.execute("CREATE TABLE IF NOT EXISTS tok(key TEXT PRIMARY KEY, words TEXT)")
    cache = dict(db.execute("SELECT key, words FROM tok"))
    summary, relations, series = analyze(docs, pd.date_range(start, end), cache=cache)
    write_page(docs, summary, relations, end, update_history(db, series))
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
