import json
import os
from datetime import datetime

base_dir = os.path.dirname(os.path.abspath(__file__))
full_path = os.path.join(base_dir, "scrip_master_full.json")
out_path = os.path.join(base_dir, "nfo_nifty_instruments.json")

def process():
    if not os.path.exists(full_path):
        print("scrip_master_full.json not found yet.")
        return False
    
    print("Reading full scrip master...")
    with open(full_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    nfo_nifty = []
    for d in data:
        if d.get("name") == "NIFTY" and d.get("exch_seg") == "NFO" and d.get("instrumenttype") == "OPTIDX":
            symbol = d.get("symbol", "")
            opt_type = "CE" if symbol.endswith("CE") else ("PE" if symbol.endswith("PE") else "")
            strike_val = float(d.get("strike", 0)) / 100.0
            exp_str = d.get("expiry", "")
            try:
                exp_date = datetime.strptime(exp_str, "%d%b%Y").strftime("%Y-%m-%d")
            except Exception:
                exp_date = ""

            nfo_nifty.append({
                "token": d.get("token"),
                "symbol": symbol,
                "trading_symbol": symbol,
                "name": "NIFTY",
                "expiry_raw": exp_str,
                "expiry_date": exp_date,
                "strike": strike_val,
                "lotsize": int(d.get("lotsize", 65)),
                "instrumenttype": "OPTIDX",
                "exch_seg": "NFO",
                "tick_size": float(d.get("tick_size", 5)) / 100.0 if float(d.get("tick_size", 5)) > 1 else float(d.get("tick_size", 0.05)),
                "option_type": opt_type
            })

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(nfo_nifty, f, indent=2)

    print(f"Extracted {len(nfo_nifty)} NFO NIFTY options instruments into {out_path}!")
    try:
        os.remove(full_path)
        print("Cleaned up scrip_master_full.json")
    except Exception:
        pass
    return True

if __name__ == "__main__":
    process()
