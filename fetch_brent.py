"""每日抓取布蘭特原油價格，並用 Claude（含網路搜尋）補上漲跌原因。"""
import csv, datetime as dt, io, json, os, sys
from pathlib import Path

import requests

DATA = Path(__file__).resolve().parent.parent / "data" / "brent.json"
TAGS = ["供給", "需求", "庫存", "地緣", "美元", "其他"]
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
MAX_NEW = int(os.environ.get("MAX_NEW_REASONS", "10"))  # 每次最多補幾天原因（控制費用）
UA = {"User-Agent": "Mozilla/5.0 (brent-dashboard)"}


def prices_yahoo():
    """ICE 布蘭特近月期貨日收盤（Yahoo Finance，代碼 BZ=F）。"""
    r = requests.get(
        "https://query1.finance.yahoo.com/v8/finance/chart/BZ=F",
        params={"range": "1mo", "interval": "1d"}, headers=UA, timeout=30)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    off = res["meta"].get("gmtoffset", 0)
    out = {}
    for ts, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]):
        if c is None:
            continue
        d = dt.datetime.fromtimestamp(ts + off, dt.timezone.utc).strftime("%Y-%m-%d")
        out[d] = round(float(c), 2)
    return out


def prices_fred():
    """備援：FRED 的 Europe Brent 現貨價（DCOILBRENTEU），通常會晚幾天。"""
    r = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv",
                     params={"id": "DCOILBRENTEU"}, headers=UA, timeout=30)
    r.raise_for_status()
    rows = list(csv.reader(io.StringIO(r.text)))[1:]
    return {d: round(float(v), 2) for d, v in rows[-30:] if v not in (".", "")}


def get_prices():
    for fn in (prices_yahoo, prices_fred):
        try:
            p = fn()
            if p:
                print(f"價格來源：{fn.__name__}，{len(p)} 筆")
                return p
        except Exception as e:  # noqa: BLE001
            print(f"{fn.__name__} 失敗：{e}", file=sys.stderr)
    sys.exit("所有價格來源都失敗")


def explain(date, price, change):
    """請 Claude 上網搜尋當天漲跌原因，回傳 {tag, reason, sources}。"""
    import anthropic
    client = anthropic.Anthropic()
    direction = "未知" if change is None else ("上漲" if change > 0 else "下跌" if change < 0 else "持平")
    chg = "" if change is None else f"，較前一交易日{direction} {abs(change):.2f} 美元"
    prompt = (
        f"布蘭特原油期貨在 {date} 結算於 {price:.2f} 美元/桶{chg}。\n"
        "請搜尋當天路透、彭博、CNBC 等可信媒體的油價收盤報導，找出最主要的漲跌原因。\n"
        "只輸出一個 JSON 物件，不要其他文字：\n"
        '{"tag": "供給|需求|庫存|地緣|美元|其他 其中之一",'
        ' "reason": "繁體中文一句話，60 字內，只寫報導支持的原因",'
        ' "sources": ["你實際引用的 https 網址"]}\n'
        "找不到可靠報導時，reason 寫「未找到明確報導」，tag 用「其他」。")
    msgs = [{"role": "user", "content": prompt}]
    for _ in range(4):
        resp = client.messages.create(
            model=MODEL, max_tokens=1500, messages=msgs,
            tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}])
        if resp.stop_reason != "pause_turn":
            break
        msgs = [msgs[0], {"role": "assistant", "content": resp.content}]
    text = "".join(b.text for b in resp.content if b.type == "text")
    seen = set()
    for b in resp.content:
        if b.type == "web_search_tool_result" and isinstance(b.content, list):
            seen |= {x.url for x in b.content if getattr(x, "url", None)}
    j = json.loads(text[text.index("{"): text.rindex("}") + 1])
    tag = j.get("tag") if j.get("tag") in TAGS else "其他"
    srcs = [u for u in j.get("sources", []) if u in seen and u.startswith("https://")][:3]
    return {"tag": tag, "reason": str(j.get("reason", "")).strip(), "sources": srcs}


def main():
    old = json.loads(DATA.read_text("utf-8")) if DATA.exists() else []
    by_date = {r["date"]: r for r in old}
    for d, p in get_prices().items():
        by_date.setdefault(d, {"date": d})["price"] = p

    days = sorted(by_date)
    for i, d in enumerate(days):
        r = by_date[d]
        if i:
            prev = by_date[days[i - 1]]["price"]
            r["change"] = round(r["price"] - prev, 2)
            r["change_pct"] = round(r["change"] / prev * 100, 2)
        else:
            r.setdefault("change", None)
            r.setdefault("change_pct", None)

    todo = [d for d in reversed(days) if not by_date[d].get("reason")][:MAX_NEW]
    if todo and not os.environ.get("ANTHROPIC_API_KEY"):
        print("沒有 ANTHROPIC_API_KEY，略過原因產生", file=sys.stderr)
        todo = []
    for d in sorted(todo):
        r = by_date[d]
        try:
            r.update(explain(d, r["price"], r.get("change")))
            print(f"{d}：{r['tag']} {r['reason']}")
        except Exception as e:  # noqa: BLE001
            print(f"{d} 原因產生失敗：{e}", file=sys.stderr)

    DATA.parent.mkdir(exist_ok=True)
    DATA.write_text(json.dumps([by_date[d] for d in days], ensure_ascii=False, indent=1), "utf-8")


if __name__ == "__main__":
    main()
