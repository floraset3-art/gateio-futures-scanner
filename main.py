#!/usr/bin/env python3
"""Gate.io USDT perpetual market scanner; informational only, never places orders."""
import os, time, json, csv, math, logging
from pathlib import Path
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import pandas as pd
import numpy as np

BASE="https://api.gateio.ws/api/v4/futures/usdt"
TF=os.getenv("INTERVAL","4h")
LIMIT=int(os.getenv("CANDLE_LIMIT","180"))
TOP=int(os.getenv("TOP_N_VOLUME","80"))
WORKERS=int(os.getenv("MAX_WORKERS","6"))
OUT=Path(os.getenv("OUTPUT_DIR","output"))
SECONDS={"1h":3600,"4h":14400,"8h":28800,"1d":86400}
if TF not in SECONDS: raise ValueError("INTERVAL harus 1h, 4h, 8h, atau 1d")
if LIMIT<112 or TOP<1 or WORKERS<1: raise ValueError("CANDLE_LIMIT minimal 112; TOP_N_VOLUME/MAX_WORKERS minimal 1")
logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),format="%(asctime)s %(levelname)s %(message)s")
log=logging.getLogger("gateio")

_local=__import__("threading").local()
def sess():
    if not hasattr(_local,"s"):
        _local.s=requests.Session()
        _local.s.headers.update({"Accept":"application/json","User-Agent":"Gateio-Futures-Scanner/1.0"})
    return _local.s

def api(path,params=None):
    err=None
    for n in range(3):
        try:
            r=sess().get(BASE+"/"+path,params=params,timeout=(5,20))
            if r.status_code==429 or 500<=r.status_code<600:
                if n<2: time.sleep(2**n); continue
            r.raise_for_status()
            return r.json()
        except (requests.RequestException,ValueError) as e:
            err=e
            if n<2: time.sleep(2**n)
    raise RuntimeError(f"API {path} gagal: {err}")

def fnum(x,default=np.nan):
    try:
        y=float(x)
        return y if math.isfinite(y) else default
    except (TypeError,ValueError): return default

def universe():
    data=api("tickers")
    if not isinstance(data,list): raise RuntimeError("Ticker API bukan list")
    rows=[]
    for x in data:
        if not isinstance(x,dict): continue
        sym=str(x.get("contract",""))
        q=fnum(x.get("volume_24h_quote"),0)
        if sym.endswith("_USDT") and q>0:
            rows.append({"symbol":sym,"turnover_24h_usdt":q,"funding_pct":fnum(x.get("funding_rate"),0)*100})
    return sorted(rows,key=lambda x:x["turnover_24h_usdt"],reverse=True)[:TOP]

def get_candles(sym):
    raw=api("candlesticks",{"contract":sym,"interval":TF,"limit":LIMIT})
    if not isinstance(raw,list) or not raw: raise RuntimeError("Candle kosong")
    d=pd.DataFrame(raw).rename(columns={"t":"time","o":"open","h":"high","l":"low","c":"close","v":"contract_volume","sum":"quote_volume"})
    cols=["time","open","high","low","close","quote_volume"]
    if any(c not in d for c in cols): raise RuntimeError("Kolom candle tidak lengkap")
    for c in cols: d[c]=pd.to_numeric(d[c],errors="coerce")
    d=d.dropna(subset=cols).sort_values("time").drop_duplicates("time",keep="last")
    d=d[d.time+SECONDS[TF]<=int(time.time())].copy()
    valid=(d.open>0)&(d.close>0)&(d.low>0)&(d.high>=d[["open","close"]].max(axis=1))&(d.low<=d[["open","close"]].min(axis=1))&(d.quote_volume>=0)
    d=d.loc[valid].reset_index(drop=True)
    if len(d)<110: raise RuntimeError(f"Candle tertutup kurang: {len(d)}")
    return d

def calc(d):
    d=d.copy(); c=d.close
    d["ema20"]=c.ewm(span=20,adjust=False).mean()
    d["ema50"]=c.ewm(span=50,adjust=False).mean()
    d["ema100"]=c.ewm(span=100,adjust=False).mean()
    d["vol_ma20_prev"]=d.quote_volume.rolling(20).mean().shift(1)
    d["vol_ratio"]=d.quote_volume/d.vol_ma20_prev.replace(0,np.nan)
    mid=c.rolling(20).mean(); sd=c.rolling(20).std(ddof=0)
    d["bb_width"]=4*sd/mid.replace(0,np.nan)
    tr=pd.concat([d.high-d.low,(d.high-c.shift()).abs(),(d.low-c.shift()).abs()],axis=1).max(axis=1)
    atr=tr.ewm(alpha=1/20,adjust=False,min_periods=20).mean()
    d["sqz_on"]=(mid-2*sd>mid-1.5*atr)&(mid+2*sd<mid+1.5*atr)
    # CLV x quote turnover is a candle-based CVD proxy, not true taker delta.
    rng=(d.high-d.low).replace(0,np.nan)
    clv=((2*c-d.high-d.low)/rng).clip(-1,1).fillna(0)
    d["cvd_proxy"]=(clv*d.quote_volume).cumsum()
    delta=c.diff(); gain=delta.clip(lower=0).ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    loss=(-delta.clip(upper=0)).ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    d["rsi14"]=100-100/(1+gain/loss.replace(0,np.nan))
    return d

def oi_change(sym):
    try:
        x=api("contract_stats",{"contract":sym,"limit":6})
        if not isinstance(x,list) or len(x)<2: return None,"UNAVAILABLE"
        x=sorted([z for z in x if isinstance(z,dict)],key=lambda z:fnum(z.get("time"),-1))
        if len(x)<2: return None,"INVALID"
        old,new=fnum(x[0].get("open_interest_usd")),fnum(x[-1].get("open_interest_usd"))
        t0,t1=fnum(x[0].get("time"),-1),fnum(x[-1].get("time"),-1)
        if not(old>0 and new>=0 and t1>t0): return None,"INVALID"
        if t1-t0>43200: return None,"STALE"
        return (new/old-1)*100,"OK"
    except Exception as e:
        log.warning("%s OI unavailable: %s",sym,e); return None,"UNAVAILABLE"

def analyse(item):
    sym=item["symbol"]; d=calc(get_candles(sym)); a,b=d.iloc[-1],d.iloc[-2]
    if pd.isna(a.vol_ratio) or pd.isna(a.ema100): raise RuntimeError("Indikator belum cukup")
    ref=d.iloc[-6:-1]; vr=float(a.vol_ratio); pct=(float(a.close)/float(b.close)-1)*100
    cvd_up=bool(a.cvd_proxy>ref.cvd_proxy.max()); cvd_dn=bool(a.cvd_proxy<ref.cvd_proxy.min())
    high_break=bool(a.close>ref.high.max()); low_break=bool(a.close<ref.low.min())
    squeeze=bool(d.sqz_on.iloc[-6:-1].sum()>=3 and not a.sqz_on)
    bbwp=float((d.bb_width.iloc[-101:-1]<a.bb_width).mean()*100)
    trend_up=bool(a.ema20>a.ema50>a.ema100); trend_dn=bool(a.ema20<a.ema50<a.ema100)
    breakout=(2 if high_break and vr>=1.5 else 0)+(1 if squeeze and pct>0 and vr>=1.2 else 0)+(1 if trend_up else 0)
    accum=(2 if cvd_up and vr>=1.2 else 0)+(1 if abs(pct)<=3 and vr>=1.2 else 0)+(1 if trend_up else 0)
    prepump=(1 if bbwp<=20 else 0)+(1 if a.close>a.ema20 else 0)+(1 if a.low>ref.low.min() else 0)
    risk=(2 if low_break and vr>=1.3 else 0)+(1 if cvd_dn and pct<0 else 0)+(1 if trend_dn else 0)
    oi,oi_status=oi_change(sym) if max(breakout,accum,prepump,risk)>=2 else (None,"NOT_CHECKED")
    reasons=[]
    if high_break and vr>=1.5: reasons.append("break high 5 candle + volume")
    if cvd_up and vr>=1.2: reasons.append("CVD proxy naik + turnover")
    if squeeze and pct>0: reasons.append("squeeze release positif")
    if trend_up: reasons.append("EMA20>EMA50>EMA100")
    if oi is not None and oi>=5: reasons.append(f"OI naik {oi:+.1f}%")
    if item["funding_pct"]>0.03: reasons.append("funding relatif tinggi (konteks saja)")
    if item["funding_pct"]<-0.01: reasons.append("funding negatif (konteks)")
    if breakout>=3: signal="BREAKOUT"
    elif accum>=3: signal="POSSIBLE_ACCUMULATION"
    elif prepump>=2: signal="PREPUMP_WATCH"
    elif risk>=2: signal="RISK_ALERT"
    else: signal="NO_SIGNAL"
    return {"symbol":sym,"signal":signal,"close":float(a.close),"change_pct":pct,
      "turnover_24h_usdt":item["turnover_24h_usdt"],"candle_turnover_usdt":float(a.quote_volume),
      "volume_ratio":vr,"breakout_score":breakout,"accumulation_score":accum,
      "prepump_score":prepump,"risk_score":risk,"oi_change_pct":oi,"oi_status":oi_status,
      "funding_pct":item["funding_pct"],"rsi14":fnum(a.rsi14),
      "candle_time_utc":datetime.fromtimestamp(float(a.time),timezone.utc).isoformat(),
      "reasons":"; ".join(reasons)}

def main():
    OUT.mkdir(parents=True,exist_ok=True); start=datetime.now(timezone.utc)
    coins=universe()
    if not coins: raise RuntimeError("Tidak ada kontrak USDT valid")
    results=[]; errors=[]
    log.info("Scan %d kontrak | TF=%s",len(coins),TF)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        jobs={pool.submit(analyse,x):x["symbol"] for x in coins}
        for future in as_completed(jobs):
            try: results.append(future.result())
            except Exception as e:
                errors.append({"symbol":jobs[future],"error":str(e)})
                log.warning("%s gagal: %s",jobs[future],e)
    rank={"BREAKOUT":0,"POSSIBLE_ACCUMULATION":1,"PREPUMP_WATCH":2,"RISK_ALERT":3,"NO_SIGNAL":4}
    results.sort(key=lambda x:(rank[x["signal"]],-max(x["breakout_score"],x["accumulation_score"],x["prepump_score"],x["risk_score"]),-x["volume_ratio"]))
    stamp=start.strftime("%Y%m%d_%H%M%S"); OUT.mkdir(exist_ok=True)
    csvfile=OUT/f"gateio_scan_{stamp}.csv"; jsonfile=OUT/f"gateio_scan_{stamp}.json"
    fields=list(results[0]) if results else ["symbol","signal"]
    with csvfile.open("w",newline="",encoding="utf-8-sig") as h:
        w=csv.DictWriter(h,fieldnames=fields); w.writeheader(); w.writerows(results)
    payload={"exchange":"Gate.io","market":"USDT perpetual futures","timeframe":TF,
      "scan_started_utc":start.isoformat(),"selected":len(coins),"analysed":len(results),
      "errors":errors,"results":results}
    jsonfile.write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding="utf-8")
    log.info("Selesai: dianalisis=%d error=%d; file=%s, %s",len(results),len(errors),csvfile,jsonfile)
    if not results: raise RuntimeError("Tidak ada kontrak berhasil dianalisis")

if __name__=="__main__": main()
