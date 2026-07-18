import requests
import json
import os

TRADING_API = "https://paper-api.alpaca.markets/v2"
DATA_API = "https://data.alpaca.markets/v2"

API_KEY = os.environ["ALPACA_API_KEY"]
API_SECRET = os.environ["ALPACA_API_SECRET"]

HEADERS = {
    "APCA-API-KEY-ID": API_KEY,
    "APCA-API-SECRET-KEY": API_SECRET,
    "Content-Type": "application/json",
}


def get_request(url):
    resp = requests.get(url, headers=HEADERS)
    resp.raise_for_status()
    return resp.json()


def post_request(url, data):
    resp = requests.post(url, headers=HEADERS, json=data)
    resp.raise_for_status()
    return resp.json()


def show_account():
    print("\n" + "=" * 50)
    print("  帳戶資訊 (模擬帳戶)")
    print("=" * 50)
    data = get_request(f"{TRADING_API}/account")
    print(f"  帳戶 ID       : {data.get('id')}")
    print(f"  帳戶狀態      : {data.get('status')}")
    print(f"  現金餘額      : ${float(data.get('cash', 0)):,.2f}")
    print(f"  投資組合市值  : ${float(data.get('portfolio_value', 0)):,.2f}")
    print(f"  購買力        : ${float(data.get('buying_power', 0)):,.2f}")
    print(f"  當日損益      : ${float(data.get('equity', 0)) - float(data.get('last_equity', 0)):,.2f}")
    print(f"  是否為模擬帳戶: {data.get('account_number')}")
    print("=" * 50 + "\n")


def get_stock_price(symbol):
    print(f"\n  查詢 {symbol.upper()} 最新股價...")
    try:
        url = f"{DATA_API}/stocks/{symbol.upper()}/trades/latest?feed=iex"
        data = get_request(url)
        trade = data.get("trade", {})
        if trade:
            price = float(trade.get("p", 0))
            print(f"  {symbol.upper()} 最新成交價: ${price:,.2f}")
            print(f"  成交量     : {trade.get('s', 'N/A')}")
            print(f"  交易所     : {trade.get('x', 'N/A')}")
            return price
        else:
            print("  無法取得股價資料")
            return None
    except Exception as e:
        print(f"  查詢失敗: {e}")
        return None


def place_buy_order(symbol, qty=None, notional=None):
    url = f"{TRADING_API}/orders"
    order = {
        "symbol": symbol.upper(),
        "side": "buy",
        "type": "market",
        "time_in_force": "day",
    }
    if qty:
        order["qty"] = str(qty)
    elif notional:
        order["notional"] = str(notional)
    else:
        print("  請指定股數 (qty) 或金額 (notional)")
        return None

    print(f"\n  下單中: 買入 {symbol.upper()}...")
    print(f"  {'股數' if qty else '金額'}: {qty or f'${notional}'}")
    try:
        result = post_request(url, order)
        print(f"  訂單已送出!")
        print(f"  訂單 ID   : {result.get('id')}")
        print(f"  狀態      : {result.get('status')}")
        print(f"  方向      : {result.get('side')}")
        print(f"  數量      : {result.get('qty') or result.get('notional')}")
        print(f"  成交均價  : ${float(result.get('filled_avg_price') or 0):,.2f}")
        print(f"  已成交數量: {result.get('filled_qty', '0')}")
        return result
    except Exception as e:
        print(f"  下單失敗: {e}")
        if hasattr(e, 'response') and e.response is not None:
            print(f"  API 回應: {e.response.text}")
        return None


def show_orders(status="all", limit=10):
    print("\n" + "=" * 55)
    print(f"  最近訂單 (status={status})")
    print("=" * 55)
    try:
        url = f"{TRADING_API}/orders?status={status}&limit={limit}&direction=desc"
        data = get_request(url)
        if not data:
            print("  目前沒有訂單")
            return
        for o in data:
            print(f"  ID      : {o.get('id')}")
            print(f"  Symbol  : {o.get('symbol')}")
            print(f"  方向    : {o.get('side')}")
            print(f"  數量    : {o.get('qty') or o.get('notional')}")
            print(f"  類型    : {o.get('type')}")
            print(f"  狀態    : {o.get('status')}")
            print(f"  成交均價: ${float(o.get('filled_avg_price') or 0):,.2f}")
            print(f"  成交數量: {o.get('filled_qty', '0')}")
            print(f"  時間    : {o.get('created_at')}")
            print("  " + "-" * 50)
        print("=" * 55 + "\n")
    except Exception as e:
        print(f"  查詢失敗: {e}")


def check_order(order_id):
    print(f"\n  查詢訂單: {order_id}")
    try:
        url = f"{TRADING_API}/orders/{order_id}"
        data = get_request(url)
        print(f"  ID        : {data.get('id')}")
        print(f"  Symbol    : {data.get('symbol')}")
        print(f"  方向      : {data.get('side')}")
        print(f"  數量      : {data.get('qty') or data.get('notional')}")
        print(f"  類型      : {data.get('type')}")
        print(f"  狀態      : {data.get('status')}")
        print(f"  成交均價  : ${float(data.get('filled_avg_price') or 0):,.2f}")
        print(f"  成交數量  : {data.get('filled_qty', '0')}")
        print(f"  建立時間  : {data.get('created_at')}")
        print(f"  更新時間  : {data.get('updated_at')}")
        return data
    except Exception as e:
        print(f"  查詢失敗: {e}")
        return None


def show_positions():
    print("\n" + "=" * 55)
    print("  目前持倉")
    print("=" * 55)
    try:
        url = f"{TRADING_API}/positions"
        data = get_request(url)
        if not data:
            print("  目前沒有持倉")
            return
        for p in data:
            pl = float(p.get('unrealized_pl', 0))
            pl_sign = "+" if pl >= 0 else ""
            print(f"  Symbol     : {p.get('symbol')}")
            print(f"  數量       : {p.get('qty')}")
            print(f"  均價       : ${float(p.get('avg_entry_price', 0)):,.2f}")
            print(f"  現價       : ${float(p.get('current_price', 0)):,.2f}")
            print(f"  市值       : ${float(p.get('market_value', 0)):,.2f}")
            print(f"  未實現損益 : {pl_sign}${pl:,.2f}")
            print("  " + "-" * 50)
        print("=" * 55 + "\n")
    except Exception as e:
        print(f"  查詢失敗: {e}")


def main():
    print("\n" + "=" * 50)
    print("  Alpaca 模擬交易工具 (Paper Trading)")
    print("=" * 50)

    while True:
        print("\n  請選擇操作:")
        print("  1. 查看帳戶資訊")
        print("  2. 查詢股價")
        print("  3. 買入股票 (下單)")
        print("  4. 查詢最近訂單")
        print("  5. 查詢特定訂單")
        print("  6. 查看目前持倉")
        print("  0. 離開")
        print()

        choice = input("  請輸入選項 (0-6): ").strip()

        if choice == "0":
            print("\n  再見!")
            break
        elif choice == "1":
            show_account()
        elif choice == "2":
            symbol = input("  請輸入股票代碼 (例如 AAPL): ").strip()
            if symbol:
                get_stock_price(symbol)
        elif choice == "3":
            symbol = input("  請輸入股票代碼 (例如 AAPL): ").strip()
            if not symbol:
                continue
            print("  買入方式:")
            print("    1. 指定股數 (例如買 10 股)")
            print("    2. 指定金額 (例如用 $1000 買)")
            mode = input("  請選擇 (1/2): ").strip()
            if mode == "1":
                qty = input("  請輸入股數: ").strip()
                if qty:
                    place_buy_order(symbol, qty=int(qty))
            elif mode == "2":
                notional = input("  請輸入金額 (USD): ").strip()
                if notional:
                    place_buy_order(symbol, notional=int(notional))
            else:
                print("  無效選項")
        elif choice == "4":
            show_orders()
        elif choice == "5":
            order_id = input("  請輸入訂單 ID: ").strip()
            if order_id:
                check_order(order_id)
        elif choice == "6":
            show_positions()
        else:
            print("  無效選項，請重新輸入")


if __name__ == "__main__":
    main()