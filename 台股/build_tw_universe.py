"""建立台股股票池（tw_universe.json），給 tw_stock_advisor.py 使用。

資料來源：台灣證券交易所官方 OpenAPI（openapi.twse.com.tw）的上市公司基本資料
（代號、名稱、產業別、實收資本額）。選股邏輯：依「產業別」分組，組內用實收
資本額（規模的粗略代理指標，不是真正市值）排序，每個產業別取前 N 大，確保
股票池橫跨所有產業、不會被單一產業（例如半導體）洗版。

這個腳本不常需要跑——證交所的上市公司清單不會天天變，抓一次存成
tw_universe.json 之後，tw_stock_advisor.py 平常都是讀本地檔案，不會每次
分析都重新呼叫證交所 API。

用法：
    python build_tw_universe.py                          # 全部33個產業別，每組前5大
    python build_tw_universe.py --top 8                  # 每個產業別取前8大（預設5）
    python build_tw_universe.py --industries 24,25,28 --top 15
                                                          # 只選指定產業別，每組前15大
"""
import argparse
import json
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

TWSE_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
OUTPUT_PATH = "tw_universe.json"

# TWSE 標準產業別代碼對照表（用於輸出可讀性，不影響選股邏輯）
INDUSTRY_NAMES = {
    "01": "水泥工業", "02": "食品工業", "03": "塑膠工業", "04": "紡織纖維",
    "05": "電機機械", "06": "電器電纜", "08": "玻璃陶瓷", "09": "造紙工業",
    "10": "鋼鐵工業", "11": "橡膠工業", "12": "汽車工業", "14": "建材營造",
    "15": "航運業", "16": "觀光事業", "17": "金融保險", "18": "貿易百貨",
    "20": "其他業", "21": "化學工業", "22": "生技醫療業", "23": "油電燃氣業",
    "24": "半導體業", "25": "電腦及週邊設備業", "26": "光電業",
    "27": "通信網路業", "28": "電子零組件業", "29": "電子通路業",
    "30": "資訊服務業", "31": "其他電子業", "35": "文化創意業",
    "36": "農業科技業", "37": "電子商務", "38": "綠能環保", "91": "存託憑證",
}


def fetch_twse_companies():
    # This machine's Anaconda Python/OpenSSL fails the TLS handshake against
    # this server (connection reset), while curl's native TLS stack works
    # fine. Shell out to curl rather than fighting the local SSL install.
    result = subprocess.run(
        ["curl", "-s", "--fail", TWSE_URL],
        capture_output=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"curl failed (exit {result.returncode}): {result.stderr.decode(errors='replace')}")
    return json.loads(result.stdout.decode("utf-8"))


def build_universe(records, top_per_industry=5, industries=None):
    """`industries`: optional set of industry codes to include (e.g. {"24","25"}).
    None means include all industries."""
    by_industry = {}
    for r in records:
        code = r.get("公司代號", "").strip()
        name = r.get("公司簡稱", "").strip()
        industry = r.get("產業別", "").strip()
        cap_str = (r.get("實收資本額") or "0").strip()
        try:
            capital = int(cap_str)
        except ValueError:
            capital = 0
        if not code or not name:
            continue
        if industries is not None and industry not in industries:
            continue
        by_industry.setdefault(industry, []).append({
            "code": code, "name": name, "industry": industry, "capital": capital,
        })

    universe = []
    for industry, companies in sorted(by_industry.items()):
        companies.sort(key=lambda c: c["capital"], reverse=True)
        picked = companies[:top_per_industry]
        for c in picked:
            c["industry_name"] = INDUSTRY_NAMES.get(industry, industry)
            c["symbol"] = f"{c['code']}.TW"
            universe.append(c)

    return universe


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=5, help="每個產業別取前幾大（依實收資本額）")
    ap.add_argument("--industries", type=str, default=None,
                    help="只選指定產業別代碼，逗號分隔，例如 24,25,28（預設全部33個）")
    args = ap.parse_args()

    industries = None
    if args.industries:
        industries = {code.strip() for code in args.industries.split(",") if code.strip()}

    print("正在抓取台灣證券交易所官方上市公司資料...")
    records = fetch_twse_companies()
    print(f"共取得 {len(records)} 家上市公司資料")

    universe = build_universe(records, top_per_industry=args.top, industries=industries)
    scope = f"指定的{len(industries)}個產業別" if industries else "全部產業別"
    print(f"依{scope}分組、每組取前{args.top}大，共選出 {len(universe)} 檔股票")

    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(universe, f, ensure_ascii=False, indent=2)
    print(f"已寫入 {OUTPUT_PATH}")

    by_ind = {}
    for c in universe:
        by_ind.setdefault(c["industry_name"], []).append(c["name"])
    print("\n產業別分佈：")
    for ind, names in by_ind.items():
        print(f"  {ind}（{len(names)}檔）: {', '.join(names)}")


if __name__ == "__main__":
    main()
