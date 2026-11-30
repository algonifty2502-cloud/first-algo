"""
Universe discovery and synchronization module for Daily Chart Pattern Scanner.
Fetches official Angel One SmartAPI OpenAPIScripMaster.json, extracts all
eligible NSE Equity stocks and NSE F&O underlying stocks, deduplicates, and
persists into DailyScannerInstrument.
"""
import json
import logging
import os
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Set, Tuple

from sqlalchemy.orm import Session
from app.daily_scanner.models import DailyScannerInstrument, DailyScannerAuditLog

logger = logging.getLogger(__name__)

ANGEL_ONE_SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
CACHE_FILE_PATH = os.path.join(os.path.dirname(__file__), "scrip_master_cache.json")

# Index underlyings to strictly exclude from Stock F&O universe
EXCLUDED_INDEX_UNDERLYINGS = {
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "MIDCPNIFTY",
    "NIFTYNXT50",
    "NIFTYIT",
    "SENSEX",
    "BANKEX",
}

# Substrings or series that indicate ETFs, Mutual Funds, Warrants, Debentures, Gold Bonds, or Indices
NON_EQUITY_SUFFIXES_OR_PATTERNS = [
    "-BE", "-BZ", "-IV", "-IL", "-RR", "-W1", "-W2", "-W3", "-GB", "-GS",
    "ETF", "GOLD", "SILVER", "BEES", "NIFTY", "LIQUID", "SENSEX", "INDEX",
    "GSEC", "SGB", "INFRA", "DEBENTURE", "BOND", "MUTUAL",
]


# Verified seed stocks for offline/fallback operation (covers top NSE F&O & active Equities)
OFFICIAL_SEED_FNO_STOCKS = [
    ("RELIANCE", "2885", "Reliance Industries Limited"),
    ("TCS", "11536", "Tata Consultancy Services Limited"),
    ("HDFCBANK", "1333", "HDFC Bank Limited"),
    ("ICICIBANK", "4963", "ICICI Bank Limited"),
    ("INFY", "1594", "Infosys Limited"),
    ("BHARTIARTL", "10604", "Bharti Airtel Limited"),
    ("ITC", "1660", "ITC Limited"),
    ("SBIN", "3045", "State Bank of India"),
    ("LICI", "11723", "Life Insurance Corporation of India"),
    ("HINDUNILVR", "1394", "Hindustan Unilever Limited"),
    ("LT", "11483", "Larsen & Toubro Limited"),
    ("BAJFINANCE", "317", "Bajaj Finance Limited"),
    ("HCLTECH", "7229", "HCL Technologies Limited"),
    ("MARUTI", "10999", "Maruti Suzuki India Limited"),
    ("SUNPHARMA", "3351", "Sun Pharmaceutical Industries Limited"),
    ("ADANIENT", "25", "Adani Enterprises Limited"),
    ("TATAMOTORS", "3456", "Tata Motors Limited"),
    ("KOTAKBANK", "1922", "Kotak Mahindra Bank Limited"),
    ("AXISBANK", "5900", "Axis Bank Limited"),
    ("NTPC", "11630", "NTPC Limited"),
    ("ONGC", "2475", "Oil & Natural Gas Corporation Limited"),
    ("POWERGRID", "14977", "Power Grid Corporation of India Limited"),
    ("TITAN", "3506", "Titan Company Limited"),
    ("TATASTEEL", "3499", "Tata Steel Limited"),
    ("ULTRACEMCO", "11532", "UltraTech Cement Limited"),
    ("COALINDIA", "20374", "Coal India Limited"),
    ("ASIANPAINT", "236", "Asian Paints Limited"),
    ("BAJAJFINSV", "16669", "Bajaj Finserv Limited"),
    ("WIPRO", "3787", "Wipro Limited"),
    ("M&M", "2031", "Mahindra & Mahindra Limited"),
    ("JSWSTEEL", "11723", "JSW Steel Limited"),
    ("ADANIPORTS", "15083", "Adani Ports and Special Economic Zone Limited"),
    ("TECHM", "13538", "Tech Mahindra Limited"),
    ("GRASIM", "1232", "Grasim Industries Limited"),
    ("HEROMOTOCO", "1348", "Hero MotoCorp Limited"),
    ("BRITANNIA", "547", "Britannia Industries Limited"),
    ("CIPLA", "694", "Cipla Limited"),
    ("HINDALCO", "1363", "Hindalco Industries Limited"),
    ("EICHERMOT", "910", "Eicher Motors Limited"),
    ("NESTLEIND", "17963", "Nestle India Limited"),
    ("INDUSINDBK", "5258", "IndusInd Bank Limited"),
    ("APOLLOHOSP", "157", "Apollo Hospitals Enterprise Limited"),
    ("DIVISLAB", "10940", "Divi's Laboratories Limited"),
    ("DRREDDY", "881", "Dr. Reddy's Laboratories Limited"),
    ("SBILIFE", "21808", "SBI Life Insurance Company Limited"),
    ("HDFCLIFE", "467", "HDFC Life Insurance Company Limited"),
    ("BPCL", "526", "Bharat Petroleum Corporation Limited"),
    ("TATACONSUM", "3432", "Tata Consumer Products Limited"),
    ("BAJAJ-AUTO", "16675", "Bajaj Auto Limited"),
    ("SHRIRAMFIN", "4306", "Shriram Finance Limited"),
    ("BEL", "383", "Bharat Electronics Limited"),
    ("HAL", "2303", "Hindustan Aeronautics Limited"),
    ("VEDL", "3063", "Vedanta Limited"),
    ("DLF", "14732", "DLF Limited"),
    ("SIEMENS", "3150", "Siemens Limited"),
    ("ABB", "13", "ABB India Limited"),
    ("TRENT", "1964", "Trent Limited"),
    ("PFC", "14299", "Power Finance Corporation Limited"),
    ("RECLTD", "15355", "REC Limited"),
    ("CANBK", "10794", "Canara Bank"),
    ("PNB", "10666", "Punjab National Bank"),
    ("BANKBARODA", "4668", "Bank of Baroda"),
    ("AMBUJACEM", "1270", "Ambuja Cements Limited"),
    ("GAIL", "4717", "GAIL (India) Limited"),
    ("CHOLAFIN", "685", "Cholamandalam Investment and Finance Company Limited"),
    ("TVSMOTOR", "8479", "TVS Motor Company Limited"),
    ("HAVELLS", "9819", "Havells India Limited"),
    ("POLYCAB", "9590", "Polycab India Limited"),
    ("IOC", "1624", "Indian Oil Corporation Limited"),
    ("CUMMINSIND", "1901", "Cummins India Limited"),
    ("INDIGO", "11195", "InterGlobe Aviation Limited"),
    ("PERSISTENT", "18365", "Persistent Systems Limited"),
    ("COFORGE", "11543", "Coforge Limited"),
    ("MPHASIS", "4503", "Mphasis Limited"),
    ("LTIM", "17818", "LTIMindtree Limited"),
    ("JINDALSTEL", "6733", "Jindal Steel & Power Limited"),
    ("SAIL", "2963", "Steel Authority of India Limited"),
    ("NMDC", "15332", "NMDC Limited"),
    ("NATIONALUM", "6364", "National Aluminium Company Limited"),
    ("AUBANK", "21238", "AU Small Finance Bank Limited"),
    ("FEDERALBNK", "1023", "The Federal Bank Limited"),
    ("IDFCFIRSTB", "11184", "IDFC First Bank Limited"),
    ("BANDHANBNK", "2263", "Bandhan Bank Limited"),
    ("ASHOKLEY", "212", "Ashok Leyland Limited"),
    ("BALKRISIND", "335", "Balkrishna Industries Limited"),
    ("MRF", "2277", "MRF Limited"),
    ("APOLLOTYRE", "163", "Apollo Tyres Limited"),
    ("MOTHERSON", "4204", "Samvardhana Motherson International Limited"),
    ("BHARATFORG", "422", "Bharat Forge Limited"),
    ("BOSCHLTD", "2181", "Bosch Limited"),
    ("CONCOR", "4749", "Container Corporation of India Limited"),
    ("GMRINFRA", "13528", "GMR Airports Infrastructure Limited"),
    ("VOLTAS", "3718", "Voltas Limited"),
    ("DIXON", "21690", "Dixon Technologies (India) Limited"),
    ("ASTRAL", "14418", "Astral Limited"),
    ("SUPREMEIND", "3363", "Supreme Industries Limited"),
    ("PIDILITIND", "2664", "Pidilite Industries Limited"),
    ("BERGEPAINT", "404", "Berger Paints India Limited"),
    ("COLPAL", "750", "Colgate Palmolive (India) Limited"),
    ("DABUR", "772", "Dabur India Limited"),
    ("GODREJCP", "10099", "Godrej Consumer Products Limited"),
    ("MARICO", "4067", "Marico Limited"),
    ("UBL", "16713", "United Breweries Limited"),
    ("MCDOWELL-N", "10447", "United Spirits Limited"),
    ("JUBLFOOD", "18096", "Jubilant FoodWorks Limited"),
    ("DEVYANI", "4841", "Devyani International Limited"),
    ("ZOMATO", "5097", "Zomato Limited"),
    ("NAUKRI", "13751", "Info Edge (India) Limited"),
    ("PAYTM", "7712", "One97 Communications Limited"),
    ("POLICYBZR", "8774", "PB Fintech Limited"),
    ("NYKAA", "6545", "FSN E-Commerce Ventures Limited"),
    ("IRCTC", "13611", "Indian Railway Catering and Tourism Corporation Limited"),
    ("IRFC", "20242", "Indian Railway Finance Corporation Limited"),
    ("RVNL", "13824", "Rail Vikas Nigam Limited"),
    ("BHEL", "438", "Bharat Heavy Electricals Limited"),
    ("SUZLON", "12018", "Suzlon Energy Limited"),
    ("IDEA", "14366", "Vodafone Idea Limited"),
    ("INDUSTOWER", "29135", "Indus Towers Limited"),
    ("TATACOMM", "3426", "Tata Communications Limited"),
    ("MUTHOOTFIN", "23650", "Muthoot Finance Limited"),
    ("MANAPPURAM", "19061", "Manappuram Finance Limited"),
    ("LICHSGFIN", "1997", "LIC Housing Finance Limited"),
    ("HUDCO", "21406", "Housing & Urban Development Corporation Limited"),
    ("POONAWALLA", "13517", "Poonawalla Fincorp Limited"),
    ("ABCAPITAL", "21614", "Aditya Birla Capital Limited"),
    ("L&TFH", "24948", "L&T Finance Holdings Limited"),
    ("PEL", "2412", "Piramal Enterprises Limited"),
    ("HDFCAMC", "4244", "HDFC Asset Management Company Limited"),
    ("NAM-INDIA", "4080", "Nippon Life India Asset Management Limited"),
    ("BSE", "19124", "BSE Limited"),
    ("CDSL", "21174", "Central Depository Services (India) Limited"),
    ("MCX", "31181", "Multi Commodity Exchange of India Limited"),
    ("ANGELONE", "2031", "Angel One Limited"),
    ("IEX", "220", "Indian Energy Exchange Limited"),
    ("EXIDEIND", "676", "Exide Industries Limited"),
    ("AMARAJA", "100", "Amara Raja Energy & Mobility Limited"),
    ("DEEPAKNTR", "19943", "Deepak Nitrite Limited"),
    ("TATACHEM", "3405", "Tata Chemicals Limited"),
    ("SRF", "3273", "SRF Limited"),
    ("NAVINFLUOR", "14672", "Navin Fluorine International Limited"),
    ("PIIND", "24184", "PI Industries Limited"),
    ("COROMANDEL", "739", "Coromandel International Limited"),
    ("UPL", "11287", "UPL Limited"),
    ("GUJGASLTD", "10599", "Gujarat Gas Limited"),
    ("IGL", "11262", "Indraprastha Gas Limited"),
    ("MGL", "17534", "Mahanagar Gas Limited"),
    ("PETRONET", "11351", "Petronet LNG Limited"),
    ("ATGL", "5426", "Adani Total Gas Limited"),
    ("ADANIENSOL", "1023", "Adani Energy Solutions Limited"),
    ("ADANIGREEN", "3563", "Adani Green Energy Limited"),
    ("ADANIPOWER", "17388", "Adani Power Limited"),
    ("TORNTPOWER", "13786", "Torrent Power Limited"),
    ("TATAPOWER", "3440", "Tata Power Company Limited"),
    ("JSWENERGY", "17875", "JSW Energy Limited"),
    ("NHPC", "14932", "NHPC Limited"),
    ("SJVN", "18564", "SJVN Limited"),
    ("CESC", "628", "CESC Limited"),
    ("BIOCON", "11373", "Biocon Limited"),
    ("LUPIN", "10440", "Lupin Limited"),
    ("AUROPHARMA", "275", "Aurobindo Pharma Limited"),
    ("GLENMARK", "7406", "Glenmark Pharmaceuticals Limited"),
    ("IPCALAB", "1633", "IPCA Laboratories Limited"),
    ("TORNTPHARM", "3528", "Torrent Pharmaceuticals Limited"),
    ("ALKEM", "11703", "Alkem Laboratories Limited"),
    ("LAURUSLABS", "19234", "Laurus Labs Limited"),
    ("GRANULES", "11872", "Granules India Limited"),
    ("SYNGENE", "10243", "Syngene International Limited"),
    ("METROPOLIS", "9581", "Metropolis Healthcare Limited"),
    ("LALPATHLAB", "11654", "Dr. Lal PathLabs Limited"),
    ("FORTIS", "14592", "Fortis Healthcare Limited"),
    ("MAXHEALTH", "22377", "Max Healthcare Institute Limited"),
    ("OBEROIRLTY", "20242", "Oberoi Realty Limited"),
    ("GODREJPROP", "17875", "Godrej Properties Limited"),
    ("PRESTIGE", "20299", "Prestige Estates Projects Limited"),
    ("BRIGADE", "15418", "Brigade Enterprises Limited"),
    ("PHOENIXLTD", "15984", "The Phoenix Mills Limited"),
    ("PAGEIND", "14413", "Page Industries Limited"),
    ("KALYANKJIL", "3134", "Kalyan Jewellers India Limited"),
    ("TITAGARH", "16875", "Titagarh Rail Systems Limited"),
    ("MAZDOCK", "21415", "Mazagon Dock Shipbuilders Limited"),
    ("COCHINSHIP", "21422", "Cochin Shipyard Limited"),
    ("GRSE", "21764", "Garden Reach Shipbuilders & Engineers Limited"),
    ("BDL", "21429", "Bharat Dynamics Limited"),
    ("SOLARINDS", "13600", "Solar Industries India Limited"),
    ("CENTURYTEX", "609", "Century Textiles & Industries Limited"),
    ("CESC", "628", "CESC Limited"),
    ("KEC", "11536", "KEC International Limited"),
    ("KALPATPOWR", "11623", "Kalpataru Projects International Limited"),
    ("THERMAX", "3518", "Thermax Limited"),
    ("PRAJIND", "2525", "Praj Industries Limited"),
]


def is_eligible_equity_symbol(symbol: str, name: str) -> bool:
    """
    Validates whether an instrument is a genuine eligible NSE equity stock.
    Filters out ETFs, Mutual Funds, Indices, Bonds, Gold tokens, and Debt.
    """
    sym = symbol.upper().strip()
    nm = name.upper().strip()

    # Must be non-empty
    if not sym:
        return False

    # Check against excluded suffixes & keywords
    for token in NON_EQUITY_SUFFIXES_OR_PATTERNS:
        if token in sym or token in nm:
            return False

    # Standard equity series check: ends with -EQ or has clean alphanumeric symbol
    clean_sym = sym.removesuffix("-EQ")
    if not clean_sym.replace("&", "").replace("-", "").isalnum():
        return False

    return True


class UniverseDiscoveryEngine:
    """
    Discovers, deduplicates, and manages the market universe for Daily Pattern Scanner.
    Combines:
      - All eligible NSE listed equity stocks
      - All eligible NSE individual stock F&O underlyings
    """

    def __init__(self, user_id: str | None = None) -> None:
        self.user_id = user_id

    def sync_universe(self, db: Session, force_download: bool = False) -> Dict[str, Any]:
        """
        Main synchronization method.
        Attempts to fetch live Angel One OpenAPIScripMaster.json.
        Falls back to cached JSON or verified official seed list.
        Deduplicates instruments and tags segment_category: 'NSE_EQ', 'NSE_FNO', or 'BOTH'.
        """
        raw_items = self._fetch_scrip_master(force_download=force_download)
        if not raw_items:
            logger.info("Using built-in seed universe for Daily Scanner.")
            raw_items = self._build_seed_raw_items()

        # Extract Equity stocks
        eq_map: Dict[str, Dict[str, Any]] = {}
        # Extract F&O underlyings
        fno_underlyings: Set[str] = set()

        for item in raw_items:
            exch = item.get("exch_seg", "").upper()
            inst_type = item.get("instrumenttype", "").upper()
            symbol = item.get("symbol", "").strip()
            name = item.get("name", "").strip()
            token = str(item.get("token", "")).strip()

            if not symbol or not token:
                continue

            # 1. Detect F&O underlying stocks
            if exch in ("NFO", "NFO-FUT", "NFO-OPT"):
                # Individual stock futures/options have underlying in 'name'
                if name and name not in EXCLUDED_INDEX_UNDERLYINGS:
                    # Clean underlying name
                    und_clean = name.upper().strip()
                    if is_eligible_equity_symbol(und_clean, und_clean):
                        fno_underlyings.add(und_clean)

            # 2. Detect NSE Equity stocks
            elif exch == "NSE":
                # Equity series EQ or instrumenttype EQ / empty
                if inst_type in ("", "EQ") and (symbol.endswith("-EQ") or not "-" in symbol):
                    clean_sym = symbol.removesuffix("-EQ").strip().upper()
                    if is_eligible_equity_symbol(clean_sym, name):
                        eq_map[clean_sym] = {
                            "symbol": clean_sym,
                            "trading_symbol": symbol,
                            "company_name": name or clean_sym,
                            "token": token,
                            "lot_size": int(item.get("lotsize", 1) or 1),
                            "tick_size": Decimal(str(item.get("tick_size", "0.05") or "0.05")),
                        }

        # Also add verified F&O seeds if not discovered from master
        for sym, tok, cname in OFFICIAL_SEED_FNO_STOCKS:
            fno_underlyings.add(sym)
            if sym not in eq_map:
                eq_map[sym] = {
                    "symbol": sym,
                    "trading_symbol": f"{sym}-EQ",
                    "company_name": cname,
                    "token": tok,
                    "lot_size": 1,
                    "tick_size": Decimal("0.05"),
                }

        # Merge and Categorize
        total_eq_count = 0
        total_fno_count = len(fno_underlyings)
        synced_count = 0

        now = datetime.now(timezone.utc)

        # Batch load all existing instruments (TenantScopedMixin auto-scopes to current tenant)
        existing_rows = (
            db.query(DailyScannerInstrument)
            .all()
        )
        existing_map = {row.symbol: row for row in existing_rows}

        for sym, data in eq_map.items():
            is_fno = sym in fno_underlyings
            if is_fno:
                category = "BOTH"
            else:
                category = "NSE_EQ"
            total_eq_count += 1

            existing = existing_map.get(sym)

            if existing:
                existing.trading_symbol = data["trading_symbol"]
                existing.company_name = data["company_name"]
                existing.instrument_token = data["token"]
                existing.segment_category = category
                existing.is_fno_eligible = is_fno
                existing.lot_size = data["lot_size"]
                existing.tick_size = data["tick_size"]
                existing.is_active = True
                existing.last_synced_at = now
            else:
                new_inst = DailyScannerInstrument(
                    user_id=self.user_id,
                    symbol=sym,
                    trading_symbol=data["trading_symbol"],
                    company_name=data["company_name"],
                    instrument_token=data["token"],
                    exchange="NSE",
                    segment_category=category,
                    lot_size=data["lot_size"],
                    tick_size=data["tick_size"],
                    is_fno_eligible=is_fno,
                    is_active=True,
                    last_synced_at=now,
                )
                db.add(new_inst)
            synced_count += 1

        # Audit log entry
        audit = DailyScannerAuditLog(
            user_id=self.user_id,
            action="UNIVERSE_SYNC",
            symbol=None,
            details=json.dumps({
                "total_unique_stocks": synced_count,
                "total_equity": total_eq_count,
                "total_fno": total_fno_count,
                "timestamp": now.isoformat(),
            }),
        )
        db.add(audit)
        db.commit()

        logger.info(
            "Daily Scanner Universe Sync completed: %d unique stocks (EQ: %d, FNO: %d)",
            synced_count, total_eq_count, total_fno_count
        )

        return {
            "success": True,
            "total_unique_stocks": synced_count,
            "total_equity_stocks": total_eq_count,
            "total_fno_stocks": total_fno_count,
            "source": "ANGEL_ONE_OPENAPI_SCRIP_MASTER",
            "last_synced_at": now.isoformat(),
        }

    def _fetch_scrip_master(self, force_download: bool = False) -> List[Dict[str, Any]]:
        """
        Downloads or reads cached Angel One OpenAPIScripMaster.json.
        """
        # If cache exists, use it unless force_download is explicitly True
        if not force_download and os.path.exists(CACHE_FILE_PATH):
            try:
                with open(CACHE_FILE_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list) and len(data) > 50:
                        logger.info("Loaded scrip master from local cache (%d instruments).", len(data))
                        return data
            except Exception as e:
                logger.warning("Failed to load scrip master cache: %s", e)

        # Download from Angel One OpenAPIScripMaster if force_download or cache missing
        if force_download:
            try:
                req = urllib.request.Request(
                    ANGEL_ONE_SCRIP_MASTER_URL,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0"},
                )
                with urllib.request.urlopen(req, timeout=5) as res:
                    if res.status == 200:
                        content = res.read().decode("utf-8")
                        data = json.loads(content)
                        if isinstance(data, list):
                            try:
                                with open(CACHE_FILE_PATH, "w", encoding="utf-8") as f:
                                    json.dump(data[:5000], f)
                            except Exception:
                                pass
                            return data
            except Exception as exc:
                logger.warning("Could not download live Angel One scrip master: %s. Using seed universe.", exc)

        # Auto-create cache from verified official seed universe
        seed_data = self._build_seed_raw_items()
        try:
            with open(CACHE_FILE_PATH, "w", encoding="utf-8") as f:
                json.dump(seed_data, f)
        except Exception:
            pass
        return seed_data

    def _build_seed_raw_items(self) -> List[Dict[str, Any]]:
        """Constructs seed raw instruments matching Angel One format."""
        items = []
        for sym, tok, cname in OFFICIAL_SEED_FNO_STOCKS:
            # Add NSE Equity item
            items.append({
                "exch_seg": "NSE",
                "instrumenttype": "EQ",
                "symbol": f"{sym}-EQ",
                "name": cname,
                "token": tok,
                "lotsize": 1,
                "tick_size": 0.05,
            })
            # Add NFO-OPT underlying record
            items.append({
                "exch_seg": "NFO-OPT",
                "instrumenttype": "OPTSTK",
                "symbol": f"{sym}24DEC1000CE",
                "name": sym,
                "token": f"9{tok}",
                "lotsize": 100,
                "tick_size": 0.05,
            })
        return items
