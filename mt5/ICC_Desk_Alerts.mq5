//+------------------------------------------------------------------+
//| ICC_Desk_Alerts.mq5                                              |
//| Nano gas desk: ICC trades on your own MT5 prices.                |
//|                                                                  |
//| Every few seconds it:                                            |
//|  1. reads each market's daily call (LONG ONLY / SHORT ONLY /     |
//|     STAND DOWN) from your desk on GitHub (every 30 minutes),     |
//|  2. checks the 5-minute charts of the markets you watch with the |
//|     same ICC rules as the desk's paper robots,                   |
//|  3. when a setup fires in the direction of the call:             |
//|     - ORDER EXECUTOR: places the trade with its stop loss, take  |
//|       profit and the lot size for your risk (demo accounts only  |
//|       unless you switch AllowRealAccount on),                    |
//|     - RISK MANAGER: first checks your limits (daily loss, open   |
//|       trades, trades per day, same-currency bets, spread, high-  |
//|       impact news, the weekend) and refuses anything over them,  |
//|     - PROP GUARD: never lets the worst case (every stop hit) go  |
//|       near the firm's daily or max loss limit, and closes its    |
//|       trades if equity gets close anyway,                        |
//|     - and tells your phone what it did and why.                  |
//|  4. tells you when a trade hits its TP or SL, and closes any     |
//|     trade still open after MaxHoldHours (like the paper robots). |
//|                                                                  |
//| One-time setup in MT5 (Tools > Options > Expert Advisors):       |
//|  - tick "Allow WebRequest for listed URL" and add                |
//|    https://raw.githubusercontent.com                             |
//| For phone alerts (Tools > Options > Notifications):              |
//|  - tick "Enable Push Notifications" and enter your MetaQuotes ID |
//|    (MT5 app on the phone > Settings > Messages).                 |
//| To let it trade: press the "Algo Trading" button in MT5's top    |
//| bar (green), and tick "Allow Algo Trading" when you attach it.   |
//+------------------------------------------------------------------+
#property copyright "Nano gas desk"
#property version   "2.21"
#property description "ICC trades filtered by your desk's daily calls, with a risk manager. Prop-firm guard built in."

#include <Trade\Trade.mqh>

input bool   AutoTrade        = true;   // ORDER EXECUTOR: place the trades (off = alerts only)
input bool   AllowRealAccount = true;   // Also trade a real / funded account (off = demo accounts only)
input double RiskMoney        = 10.0;   // Money to risk per trade (account currency)
input double MaxDailyLoss     = 30.0;   // RISK MANAGER: stop for the day once losses could reach this
input int    MaxOpenTrades    = 3;      // RISK MANAGER: most trades open at once
input int    MaxTradesPerDay  = 6;      // RISK MANAGER: most new trades per day (Lagos day)
input int    MaxSameCurrency  = 2;      // RISK MANAGER: most open trades betting the same way on one currency
input double MaxSpreadPct     = 20.0;   // RISK MANAGER: skip if the spread is more than this % of the risk
input int    MaxHoldHours     = 24;     // Close a trade still open after this many hours (0 = never)
input long   OnlyAccount      = 14159809; // Only trade this account number (0 = any account)
input double PropStartBalance = 6000.0; // PROP FIRM: the account's starting balance (0 = no prop-firm guard)
input double PropMaxLossPct   = 10.0;   // PROP FIRM: max loss, % of starting balance (FundedNext Stellar 2-Step: 10)
input double PropDailyLossPct = 5.0;    // PROP FIRM: daily loss, % of starting balance (FundedNext Stellar 2-Step: 5)
input double PropBuffer       = 30.0;   // PROP FIRM: always stay at least this far above either limit
input int    NewsBlockBefore  = 10;     // No new trades this many minutes before high-impact news on the pair's currencies
input int    NewsBlockAfter   = 5;      // ...or this many minutes after it
input bool   CloseBeforeWeekend = true; // Close this add-on's trades Friday evening (20:30 UTC) and open none after 19:00 UTC
input long   MagicNumber      = 26121001; // Tag on this add-on's trades (leave as is)
input string Watch            = "EURUSD,GBPUSD,USDJPY,AUDUSD,USDCAD,USDCHF,NZDUSD,EURGBP,EURJPY,GBPJPY,AUDJPY,EURCHF,EURAUD,GBPCHF,CADJPY,USDZAR,USDMXN,XAUUSD,XAGUSD,USOIL,UKOIL,XNGUSD,USTEC,US500,US30,BTCUSD"; // Markets to watch (add NAME=CODE to map others)
input string CallsURL         = "https://raw.githubusercontent.com/ukpodavid6-hue/nano-gas-desk/main/docs/calls.csv"; // Where the desk publishes its calls
input bool   OnlyWithCall     = true;   // Only alert on setups that match the desk's call (trades always need a match)
input int    LocalUTCOffset   = 1;      // Your time zone vs UTC (Lagos = 1)
input bool   PushToPhone      = true;   // Send to the MT5 app on your phone
input bool   PopupAlert       = true;   // Also show a pop-up and sound in MT5
input bool   TestAlertOnStart = true;   // Send one "I'm running" message when started
input int    MaxStaleHours    = 30;     // Ignore desk calls older than this
input int    SwingLen         = 10;     // ICC: swing length (same as the desk)
input int    MinorLen         = 3;      // ICC: small swing inside the pullback
input double RetestTol        = 0.5;    // ICC: pullback must come within this many ATRs of the level
input int    MaxBars          = 150;    // ICC: a setup expires after this many candles
input double StopBuffer       = 0.2;    // ICC: stop beyond the pullback extreme, in ATRs
input double RewardRisk       = 2.0;    // ICC: take profit = this many times the risk
input int    BarsToScan       = 600;    // 5-minute candles read for each check

struct Setup
  {
   int    state;      // 0 none, 1 waiting for the pullback, 2 pullback done: waiting for the entry
   double level;
   int    indBar;
   double inval;
   double leg;
   int    legBar;
   bool   hasCorr;
   double corr;
   bool   hasTrig;
   double trig;
  };

struct Signal
  {
   bool   found;
   int    side;       // +1 buy, -1 sell
   double price;
   double stop;
   double target;
  };

string   gSym[];      // broker symbol, e.g. EURUSDm
string   gBase[];     // what you typed, e.g. EURUSD
string   gCode[];     // desk code, e.g. EURUSD, GC, CL
datetime gLastBar[];
string   gCallCode[];
string   gCallBias[];
int      gCallScore[];
datetime gCallTime[];
datetime gLastFetch   = 0;
bool     gUrlWarned   = false;
bool     gPushWarned  = false;
datetime gStaleWarned = 0;
bool     gFetchOk     = false;   // did the last download of the desk calls work?
string   gFetchWhy    = "";      // why the last download failed
bool     gStaleSaid   = false;   // we told the user alerts are paused
int      gFailRun     = 0;       // failed downloads in a row
string   gQueue[];
CTrade   gTrade;
int      gHaltDay = -1;     // day-of-year the prop guard stopped trading (until the next server day)
string   gLastTradeWarn = "";

//+------------------------------------------------------------------+
string Trim(string s)
  {
   StringTrimLeft(s);
   StringTrimRight(s);
   return s;
  }

string Aliases(const string base)
  {
   if(base == "XAUUSD") return "XAUUSD,GOLD";
   if(base == "XAGUSD") return "XAGUSD,SILVER";
   if(base == "USOIL")  return "USOIL,XTIUSD,WTI,USOUSD,USCRUDE,CL-OIL";
   if(base == "UKOIL")  return "UKOIL,XBRUSD,BRENT,UKOUSD,UKBRENT";
   if(base == "XNGUSD") return "XNGUSD,NGAS,NATGAS,XNG";
   if(base == "USTEC")  return "USTEC,NAS100,US100,NDX100,NASDAQ100,USTECH";
   if(base == "US500")  return "US500,SPX500,SP500,US500CASH";
   if(base == "US30")   return "US30,DJ30,WS30,DOW30,US30CASH";
   return base;
  }

string DeskCode(const string base)
  {
   if(base == "XAUUSD") return "GC";
   if(base == "XAGUSD") return "SI";
   if(base == "USOIL")  return "CL";
   if(base == "UKOIL")  return "BZ";
   if(base == "XNGUSD") return "NG";
   if(base == "USTEC")  return "NQ";
   if(base == "US500")  return "ES";
   if(base == "US30")   return "YM";
   if(base == "BTCUSD") return "BTC";
   return base;          // forex pairs use the same name on the desk
  }

// Find the broker's name for a market (EURUSD, EURUSDm, EURUSD.pro, GOLD ...)
string FindBrokerSymbol(const string base)
  {
   string al[];
   int na = StringSplit(Aliases(base), ',', al);
   int total = SymbolsTotal(false);
   for(int a = 0; a < na; a++)
     {
      string want = al[a];
      string best = "";
      for(int i = 0; i < total; i++)
        {
         string nm = SymbolName(i, false);
         string up = nm;
         StringToUpper(up);
         if(StringFind(up, want) != 0)
            continue;
         int extra = StringLen(up) - StringLen(want);
         if(extra > 5)
            continue;
         if(extra > 2)
           {
            ushort ch = StringGetCharacter(up, StringLen(want));
            if(ch >= 'A' && ch <= 'Z')
               continue;      // a different market that only starts the same way
           }
         long mode;
         if(SymbolInfoInteger(nm, SYMBOL_TRADE_MODE, mode) && mode == SYMBOL_TRADE_MODE_DISABLED)
            continue;
         if(best == "" || StringLen(nm) < StringLen(best))
            best = nm;
        }
      if(best != "")
         return best;
     }
   return "";
  }

//+------------------------------------------------------------------+
//| Desk calls                                                       |
//+------------------------------------------------------------------+
datetime IsoToTime(string s)
  {
   s = Trim(s);
   if(s == "")
      return 0;
   StringReplace(s, "-", ".");
   StringReplace(s, "T", " ");
   StringReplace(s, "Z", "");
   return StringToTime(s);
  }

bool FetchCalls()
  {
   char post[], result[];
   string rh;
   ResetLastError();
   int code = WebRequest("GET", CallsURL, "", 10000, post, result, rh);
   gLastFetch = TimeLocal();
   if(code == -1)
     {
      int e = GetLastError();
      gFetchOk = false;
      gFailRun++;
      gFetchWhy = "MT5 error " + IntegerToString(e);
      if(!gUrlWarned)
        {
         gUrlWarned = true;
         if(e == 4014)
            Alert("ICC alerts: MT5 is blocking the desk calls. Tools > Options > Expert Advisors: tick 'Allow WebRequest for listed URL' and add https://raw.githubusercontent.com");
         else
            Print("ICC alerts: could not read the desk calls (error ", e, "). Will retry.");
        }
      return false;
     }
   if(code != 200)
     {
      gFetchOk = false;
      gFailRun++;
      gFetchWhy = "GitHub answered " + IntegerToString(code);
      Print("ICC alerts: desk calls answered HTTP ", code, ". Will retry.");
      return false;
     }
   string body = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
   string lines[];
   int nl = StringSplit(body, '\n', lines);
   ArrayResize(gCallCode, 0);
   ArrayResize(gCallBias, 0);
   ArrayResize(gCallScore, 0);
   ArrayResize(gCallTime, 0);
   for(int i = 0; i < nl; i++)
     {
      string ln = Trim(lines[i]);
      if(ln == "" || StringGetCharacter(ln, 0) == '#' || StringFind(ln, "code,") == 0)
         continue;
      string f[];
      if(StringSplit(ln, ',', f) < 4)
         continue;
      int k = ArraySize(gCallCode);
      ArrayResize(gCallCode, k + 1);
      ArrayResize(gCallBias, k + 1);
      ArrayResize(gCallScore, k + 1);
      ArrayResize(gCallTime, k + 1);
      gCallCode[k]  = Trim(f[0]);
      gCallBias[k]  = Trim(f[1]);
      gCallScore[k] = (int)StringToInteger(Trim(f[2]));
      gCallTime[k]  = IsoToTime(f[3]);
     }
   gUrlWarned = false;
   gFetchOk = ArraySize(gCallCode) > 0;
   gFailRun = gFetchOk ? 0 : gFailRun + 1;
   if(!gFetchOk)
      gFetchWhy = "the calls file was empty";
   return gFetchOk;
  }

// "long", "short", "none", or "" if the desk has no call for this market
string CallFor(const string code, int &score, datetime &updated)
  {
   score = 0;
   updated = 0;
   for(int i = 0; i < ArraySize(gCallCode); i++)
      if(gCallCode[i] == code)
        {
         score = gCallScore[i];
         updated = gCallTime[i];
         return gCallBias[i];
        }
   return "";
  }

string CallWords(const string bias)
  {
   if(bias == "long")  return "LONG ONLY";
   if(bias == "short") return "SHORT ONLY";
   if(bias == "none")  return "STAND DOWN";
   return "no call";
  }

//+------------------------------------------------------------------+
//| Time helpers                                                     |
//+------------------------------------------------------------------+
int ServerOffsetSeconds()
  {
   long d = (long)(TimeTradeServer() - TimeGMT());
   return (int)(MathRound(d / 1800.0) * 1800);
  }

bool UsDst(datetime utc)
  {
   MqlDateTime t;
   TimeToStruct(utc, t);
   MqlDateTime a;
   ZeroMemory(a);
   a.year = t.year;
   a.mon = 3;
   a.day = 1;
   MqlDateTime m1;
   TimeToStruct(StructToTime(a), m1);
   a.day = 1 + (7 - m1.day_of_week) % 7 + 7;     // second Sunday of March
   a.hour = 7;                                    // 2am New York = 7:00 UTC
   datetime start = StructToTime(a);
   a.mon = 11;
   a.day = 1;
   a.hour = 0;
   MqlDateTime n1;
   TimeToStruct(StructToTime(a), n1);
   a.day = 1 + (7 - n1.day_of_week) % 7;         // first Sunday of November
   a.hour = 6;                                    // 2am New York = 6:00 UTC
   datetime end = StructToTime(a);
   return utc >= start && utc < end;
  }

// No new trades 30 minutes either side of the weekly EIA reports (10:30 New York time)
bool NearReport(const string code, datetime utc)
  {
   int wd = -1;
   if(code == "NG")
      wd = 4;                                     // Thursday: gas storage
   else
      if(code == "CL" || code == "BZ" || code == "HO" || code == "RB")
         wd = 3;                                  // Wednesday: petroleum stocks
   if(wd < 0)
      return false;
   datetime et = utc - 5 * 3600 + (UsDst(utc) ? 3600 : 0);
   MqlDateTime e;
   TimeToStruct(et, e);
   if(e.day_of_week != wd)
      return false;
   int mins = e.hour * 60 + e.min;
   return MathAbs(mins - (10 * 60 + 30)) <= 30;
  }

//+------------------------------------------------------------------+
//| The ICC rules (a line-for-line copy of the desk's icc.py)        |
//+------------------------------------------------------------------+
void ResetSetup(Setup &s)
  {
   s.state = 0;
   s.level = 0;
   s.indBar = -1;
   s.inval = 0;
   s.leg = 0;
   s.legBar = -1;
   s.hasCorr = false;
   s.corr = 0;
   s.hasTrig = false;
   s.trig = 0;
  }

bool IsPH(const double &H[], int n, int j, int k)
  {
   if(j - k < 0 || j + k >= n)
      return false;
   for(int m = j - k; m < j; m++)
      if(H[m] >= H[j])
         return false;
   for(int m = j + 1; m <= j + k; m++)
      if(H[m] > H[j])
         return false;
   return true;
  }

bool IsPL(const double &L[], int n, int j, int k)
  {
   if(j - k < 0 || j + k >= n)
      return false;
   for(int m = j - k; m < j; m++)
      if(L[m] <= L[j])
         return false;
   for(int m = j + 1; m <= j + k; m++)
      if(L[m] < L[j])
         return false;
   return true;
  }

// Walks the candles oldest -> newest. sig.found is true only if a setup fired on the newest candle.
void RunICC(const MqlRates &r[], int n, Signal &sig)
  {
   sig.found = false;
   double H[], L[], C[], A[];
   ArrayResize(H, n);
   ArrayResize(L, n);
   ArrayResize(C, n);
   ArrayResize(A, n);
   for(int i = 0; i < n; i++)
     {
      H[i] = r[i].high;
      L[i] = r[i].low;
      C[i] = r[i].close;
     }
   // ATR(14), Wilder smoothing
   double rma = 0, sumtr = 0;
   int cnt = 0;
   bool have = false;
   for(int i = 0; i < n; i++)
     {
      double tr = (i == 0) ? H[i] - L[i] :
                  MathMax(H[i] - L[i], MathMax(MathAbs(H[i] - C[i - 1]), MathAbs(L[i] - C[i - 1])));
      if(!have)
        {
         sumtr += tr;
         cnt++;
         if(cnt == 14)
           {
            rma = sumtr / 14.0;
            have = true;
           }
        }
      else
         rma = (rma * 13.0 + tr) / 14.0;
      A[i] = have ? rma : 0.0;
     }

   bool haveSH = false, haveSL = false;
   double swingHi = 0, swingLo = 0;
   Setup bear, bull;
   ResetSetup(bear);
   ResetSetup(bull);
   for(int i = 0; i < n; i++)
     {
      double a = A[i];
      int j = i - SwingLen;
      if(j >= SwingLen)
        {
         if(IsPH(H, n, j, SwingLen))
           {
            swingHi = H[j];
            haveSH = true;
           }
         if(IsPL(L, n, j, SwingLen))
           {
            swingLo = L[j];
            haveSL = true;
           }
        }
      int jm = i - MinorLen;
      bool hasMPH = false, hasMPL = false;
      double mph = 0, mpl = 0;
      if(jm >= MinorLen)
        {
         if(IsPH(H, n, jm, MinorLen))
           {
            hasMPH = true;
            mph = H[jm];
           }
         if(IsPL(L, n, jm, MinorLen))
           {
            hasMPL = true;
            mpl = L[jm];
           }
        }
      int loI = MathMax(0, i - 2 * SwingLen + 1);
      double hiBack = H[loI], loBack = L[loI];
      for(int m = loI; m <= i; m++)
        {
         hiBack = MathMax(hiBack, H[m]);
         loBack = MathMin(loBack, L[m]);
        }

      // short side
      if(bear.state > 0)
        {
         if(C[i] > bear.inval || i - bear.indBar > MaxBars)
            bear.state = 0;
         else
            if(bear.state == 2 && bear.hasTrig && C[i] < bear.trig)
              {
               double sl = bear.corr + StopBuffer * a;
               double risk = sl - C[i];
               if(risk > 0 && i == n - 1)
                 {
                  sig.found = true;
                  sig.side = -1;
                  sig.price = C[i];
                  sig.stop = sl;
                  sig.target = C[i] - RewardRisk * risk;
                 }
               bear.state = 0;
              }
            else
              {
               if(L[i] < bear.leg)
                 {
                  bear.leg = L[i];
                  bear.legBar = i;
                  bear.hasCorr = false;
                  bear.hasTrig = false;
                  bear.state = 1;
                 }
               else
                 {
                  if(!bear.hasCorr)
                    {
                     bear.corr = H[i];
                     bear.hasCorr = true;
                    }
                  else
                     bear.corr = MathMax(bear.corr, H[i]);
                 }
               if(hasMPL && jm > bear.legBar)
                 {
                  bear.trig = mpl;
                  bear.hasTrig = true;
                 }
               if(bear.state == 1 && bear.hasCorr && bear.corr >= bear.level - RetestTol * a)
                  bear.state = 2;
              }
        }
      // long side
      if(bull.state > 0)
        {
         if(C[i] < bull.inval || i - bull.indBar > MaxBars)
            bull.state = 0;
         else
            if(bull.state == 2 && bull.hasTrig && C[i] > bull.trig)
              {
               double sl = bull.corr - StopBuffer * a;
               double risk = C[i] - sl;
               if(risk > 0 && i == n - 1)
                 {
                  sig.found = true;
                  sig.side = 1;
                  sig.price = C[i];
                  sig.stop = sl;
                  sig.target = C[i] + RewardRisk * risk;
                 }
               bull.state = 0;
              }
            else
              {
               if(H[i] > bull.leg)
                 {
                  bull.leg = H[i];
                  bull.legBar = i;
                  bull.hasCorr = false;
                  bull.hasTrig = false;
                  bull.state = 1;
                 }
               else
                 {
                  if(!bull.hasCorr)
                    {
                     bull.corr = L[i];
                     bull.hasCorr = true;
                    }
                  else
                     bull.corr = MathMin(bull.corr, L[i]);
                 }
               if(hasMPH && jm > bull.legBar)
                 {
                  bull.trig = mph;
                  bull.hasTrig = true;
                 }
               if(bull.state == 1 && bull.hasCorr && bull.corr <= bull.level + RetestTol * a)
                  bull.state = 2;
              }
        }
      // new indications
      if(haveSL && C[i] < swingLo)
        {
         ResetSetup(bear);
         bear.state = 1;
         bear.level = swingLo;
         bear.indBar = i;
         bear.inval = haveSH ? swingHi : hiBack;
         bear.leg = L[i];
         bear.legBar = i;
         haveSL = false;
        }
      if(haveSH && C[i] > swingHi)
        {
         ResetSetup(bull);
         bull.state = 1;
         bull.level = swingHi;
         bull.indBar = i;
         bull.inval = haveSL ? swingLo : loBack;
         bull.leg = H[i];
         bull.legBar = i;
         haveSH = false;
        }
     }
  }

//+------------------------------------------------------------------+
//| Sizing                                                           |
//+------------------------------------------------------------------+
int VolumeDigits(double step)
  {
   if(step <= 0)
      return 2;
   int d = (int)MathCeil(-MathLog10(step) - 1e-9);
   return d < 0 ? 0 : d;
  }

// Lots that lose about RiskMoney if the stop is hit. minRisk = loss at the smallest size.
double LotsFor(const string sym, int side, double entry, double sl, double &minRisk, double &lotRisk)
  {
   double loss1 = 0;
   ENUM_ORDER_TYPE t = side > 0 ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   if(!OrderCalcProfit(t, sym, 1.0, entry, sl, loss1) || loss1 == 0)
     {
      double ts = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE);
      double tv = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE);
      loss1 = ts > 0 ? MathAbs(entry - sl) / ts * tv : 0;
     }
   loss1 = MathAbs(loss1);
   double step = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   double vmin = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
   double vmax = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
   minRisk = loss1 * vmin;
   if(loss1 <= 0 || step <= 0)
     {
      lotRisk = 0;
      return 0;
     }
   double lots = NormalizeDouble(MathFloor(RiskMoney / loss1 / step + 1e-9) * step, VolumeDigits(step));
   if(lots > vmax)
      lots = vmax;
   if(lots < vmin)
      lots = 0;
   lotRisk = loss1 * lots;
   return lots;
  }

string Money(double v)
  {
   string cur = AccountInfoString(ACCOUNT_CURRENCY);
   if(cur == "USD")
      return "$" + DoubleToString(v, 2);
   return DoubleToString(v, 2) + " " + cur;
  }

//+------------------------------------------------------------------+
//| Alerts                                                           |
//+------------------------------------------------------------------+
void Queue(const string msg)
  {
   int k = ArraySize(gQueue);
   ArrayResize(gQueue, k + 1);
   gQueue[k] = msg;
  }

void SendQueued()
  {
   for(int i = 0; i < ArraySize(gQueue); i++)
     {
      string msg = gQueue[i];
      Print(msg);
      if(PopupAlert)
         Alert(msg);
      if(PushToPhone)
        {
         if(!TerminalInfoInteger(TERMINAL_NOTIFICATIONS_ENABLED))
           {
            if(!gPushWarned)
              {
               gPushWarned = true;
               Alert("ICC alerts: phone notifications are off. Tools > Options > Notifications: tick 'Enable Push Notifications' and enter your MetaQuotes ID (MT5 phone app > Settings > Messages).");
              }
           }
         else
           {
            if(!SendNotification(StringSubstr(msg, 0, 255)))
               Print("ICC alerts: phone notification failed, error ", GetLastError());
            Sleep(700);     // MT5 allows about 2 notifications a second
           }
        }
     }
   ArrayResize(gQueue, 0);
  }

//+------------------------------------------------------------------+
//| Risk Manager                                                     |
//+------------------------------------------------------------------+
// Start of today (Lagos day) in MT5 server time
datetime DayStartServer()
  {
   datetime lagosNow = TimeGMT() + LocalUTCOffset * 3600;
   MqlDateTime t;
   TimeToStruct(lagosNow, t);
   t.hour = 0;
   t.min = 0;
   t.sec = 0;
   return StructToTime(t) - LocalUTCOffset * 3600 + ServerOffsetSeconds();
  }

bool IsOurPositionId(long posId)
  {
   if(!HistorySelectByPosition(posId))
      return false;
   for(int i = 0; i < HistoryDealsTotal(); i++)
     {
      ulong d = HistoryDealGetTicket(i);
      if(d > 0 && HistoryDealGetInteger(d, DEAL_ENTRY) == DEAL_ENTRY_IN && HistoryDealGetInteger(d, DEAL_MAGIC) == MagicNumber)
         return true;
     }
   return false;
  }

// Today's result from this add-on's trades (closed ones), and how many it opened today
void TodayStats(double &net, int &opened)
  {
   net = 0;
   opened = 0;
   datetime day0 = DayStartServer();
   if(!HistorySelect(day0 - 4 * 86400, TimeCurrent() + 3600))
      return;
   long ours[];
   int n = HistoryDealsTotal();
   for(int i = 0; i < n; i++)
     {
      ulong d = HistoryDealGetTicket(i);
      if(d == 0 || HistoryDealGetInteger(d, DEAL_MAGIC) != MagicNumber || HistoryDealGetInteger(d, DEAL_ENTRY) != DEAL_ENTRY_IN)
         continue;
      int k = ArraySize(ours);
      ArrayResize(ours, k + 1);
      ours[k] = HistoryDealGetInteger(d, DEAL_POSITION_ID);
      if((datetime)HistoryDealGetInteger(d, DEAL_TIME) >= day0)
         opened++;
     }
   for(int i = 0; i < n; i++)
     {
      ulong d = HistoryDealGetTicket(i);
      if(d == 0 || (datetime)HistoryDealGetInteger(d, DEAL_TIME) < day0)
         continue;
      long entry = HistoryDealGetInteger(d, DEAL_ENTRY);
      if(entry != DEAL_ENTRY_OUT && entry != DEAL_ENTRY_OUT_BY)
         continue;
      long pid = HistoryDealGetInteger(d, DEAL_POSITION_ID);
      bool mine = false;
      for(int j = 0; j < ArraySize(ours); j++)
         if(ours[j] == pid)
           {
            mine = true;
            break;
           }
      if(mine)
         net += HistoryDealGetDouble(d, DEAL_PROFIT) + HistoryDealGetDouble(d, DEAL_SWAP) + HistoryDealGetDouble(d, DEAL_COMMISSION);
     }
  }

// This add-on's open trades: how many, what they'd lose if every stop is hit, whether `sym` is one of them,
// and how many already bet the same way as a new `side` trade on one of `sym`'s currencies
int OpenTrades(const string sym, int side, double &openRisk, bool &hasSym, int &sameBet)
  {
   openRisk = 0;
   hasSym = false;
   sameBet = 0;
   string nb = SymbolInfoString(sym, SYMBOL_CURRENCY_BASE);
   string nq = SymbolInfoString(sym, SYMBOL_CURRENCY_PROFIT);
   int cb = 0, cq = 0, cnt = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != MagicNumber)
         continue;
      cnt++;
      string ps = PositionGetString(POSITION_SYMBOL);
      if(ps == sym)
         hasSym = true;
      int dir = PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? 1 : -1;
      double sl = PositionGetDouble(POSITION_SL);
      double vol = PositionGetDouble(POSITION_VOLUME);
      double cur = PositionGetDouble(POSITION_PRICE_CURRENT);
      if(sl > 0)
        {
         double p = 0;
         if(OrderCalcProfit(dir > 0 ? ORDER_TYPE_BUY : ORDER_TYPE_SELL, ps, vol, cur, sl, p) && p < 0)
            openRisk += -p;
        }
      string pb = SymbolInfoString(ps, SYMBOL_CURRENCY_BASE);
      string pq = SymbolInfoString(ps, SYMBOL_CURRENCY_PROFIT);
      if(pb == pq || nb == nq)
         continue;
      // a buy is long its base currency and short its quote currency
      if((pb == nb && dir == side) || (pq == nb && dir == -side))
         cb++;
      if((pq == nq && dir == side) || (pb == nq && dir == -side))
         cq++;
     }
   sameBet = MathMax(cb, cq);
   return cnt;
  }

// True only when MT5 is connected and logged in, with real numbers for the account
bool AccountReady()
  {
   return TerminalInfoInteger(TERMINAL_CONNECTED) && AccountInfoInteger(ACCOUNT_LOGIN) > 0 &&
          AccountInfoDouble(ACCOUNT_BALANCE) > 0 && AccountInfoDouble(ACCOUNT_EQUITY) > 0;
  }

bool IsTheAccount()
  {
   return OnlyAccount == 0 || AccountInfoInteger(ACCOUNT_LOGIN) == OnlyAccount;
  }

//+------------------------------------------------------------------+
//| Prop-firm guard (FundedNext-style limits)                        |
//+------------------------------------------------------------------+
datetime ServerDayStart()
  {
   MqlDateTime t;
   TimeToStruct(TimeTradeServer(), t);
   t.hour = 0;
   t.min = 0;
   t.sec = 0;
   return StructToTime(t);
  }

int ServerDayOfYear()
  {
   MqlDateTime t;
   TimeToStruct(TimeTradeServer(), t);
   return t.day_of_year;
  }

// Closed results of ALL trades on the account today (server day), manual ones too
double TodayClosedAll()
  {
   double sum = 0;
   if(!HistorySelect(ServerDayStart(), TimeTradeServer() + 3600))
      return 0;
   for(int i = 0; i < HistoryDealsTotal(); i++)
     {
      ulong d = HistoryDealGetTicket(i);
      if(d == 0)
         continue;
      long type = HistoryDealGetInteger(d, DEAL_TYPE);
      if(type != DEAL_TYPE_BUY && type != DEAL_TYPE_SELL)
         continue;
      sum += HistoryDealGetDouble(d, DEAL_PROFIT) + HistoryDealGetDouble(d, DEAL_SWAP) + HistoryDealGetDouble(d, DEAL_COMMISSION);
     }
   return sum;
  }

// The lowest equity the firm allows right now (0 = no guard)
double PropFloor()
  {
   if(PropStartBalance <= 0)
      return 0;
   double staticFloor = PropStartBalance * (1.0 - PropMaxLossPct / 100.0);
   double dailyFloor = 0;
   if(PropDailyLossPct > 0)
      dailyFloor = (AccountInfoDouble(ACCOUNT_BALANCE) - TodayClosedAll()) - PropStartBalance * PropDailyLossPct / 100.0;
   return MathMax(staticFloor, dailyFloor);
  }

// What ALL open trades (manual ones too) would lose from here if every stop were hit
double AllOpenRisk()
  {
   double risk = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0)
         continue;
      double sl = PositionGetDouble(POSITION_SL);
      if(sl <= 0)
         continue;
      string ps = PositionGetString(POSITION_SYMBOL);
      int dir = PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? 1 : -1;
      double p = 0;
      if(OrderCalcProfit(dir > 0 ? ORDER_TYPE_BUY : ORDER_TYPE_SELL, ps, PositionGetDouble(POSITION_VOLUME),
                         PositionGetDouble(POSITION_PRICE_CURRENT), sl, p) && p < 0)
         risk += -p;
     }
   return risk;
  }

bool HasOpenWithoutStop()
  {
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t > 0 && PositionGetDouble(POSITION_SL) <= 0)
         return true;
     }
   return false;
  }

// Emergency brake: if equity gets within half the buffer of the firm's limit, close this add-on's trades
// and stop until the next server day
void PropEmergency()
  {
   if(!AccountReady() || !IsTheAccount())
      return;                 // disconnected (equity reads 0) or a different account: nothing to judge
   double limitEq = PropFloor();
   if(limitEq <= 0)
      return;
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   if(eq > limitEq + PropBuffer / 2.0)
      return;
   if(gHaltDay == ServerDayOfYear())
      return;
   gHaltDay = ServerDayOfYear();
   gTrade.SetExpertMagicNumber(MagicNumber);
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t > 0 && PositionGetInteger(POSITION_MAGIC) == MagicNumber)
         gTrade.PositionClose(t);
     }
   Queue("PROP GUARD: equity " + Money(eq) + " is close to the firm's limit " + Money(limitEq) +
         ". Closed this add-on's trades and stopped for today. Check any manual trades yourself.");
  }

// High-impact news on either currency of the market, from MT5's own economic calendar
bool NewsSoon(const string sym, string &what)
  {
   if(NewsBlockBefore <= 0 && NewsBlockAfter <= 0)
      return false;
   datetime now = TimeTradeServer();
   string cur[2];
   cur[0] = SymbolInfoString(sym, SYMBOL_CURRENCY_BASE);
   cur[1] = SymbolInfoString(sym, SYMBOL_CURRENCY_PROFIT);
   for(int c = 0; c < 2; c++)
     {
      if(cur[c] == "" || (c == 1 && cur[1] == cur[0]))
         continue;
      MqlCalendarValue v[];
      if(!CalendarValueHistory(v, now - NewsBlockAfter * 60, now + NewsBlockBefore * 60, NULL, cur[c]) || ArraySize(v) == 0)
         continue;
      for(int i = 0; i < ArraySize(v); i++)
        {
         MqlCalendarEvent e;
         if(!CalendarEventById(v[i].event_id, e) || e.importance != CALENDAR_IMPORTANCE_HIGH)
            continue;
         what = cur[c] + " news (" + e.name + ") at " + TimeToString(v[i].time, TIME_MINUTES) + " MT5 clock";
         return true;
        }
     }
   return false;
  }

// Friday evening (UTC) or the weekend
bool WeekendSoon(int hour, int minute)
  {
   MqlDateTime t;
   TimeToStruct(TimeGMT(), t);
   if(t.day_of_week == 6 || t.day_of_week == 0)
      return true;
   return t.day_of_week == 5 && (t.hour > hour || (t.hour == hour && t.min >= minute));
  }

// "" if the trade is allowed, otherwise the reason it isn't
string RiskBlock(const string sym, int side, double newRisk, double spreadPct)
  {
   double net;
   int opened;
   TodayStats(net, opened);
   double openRisk;
   bool hasSym;
   int same;
   int open = OpenTrades(sym, side, openRisk, hasSym, same);
   if(hasSym)
      return "already in a " + sym + " trade";
   if(open >= MaxOpenTrades)
      return IntegerToString(open) + " trades already open (limit " + IntegerToString(MaxOpenTrades) + ")";
   if(opened >= MaxTradesPerDay)
      return IntegerToString(opened) + " trades already today (limit " + IntegerToString(MaxTradesPerDay) + ")";
   if(net <= -MaxDailyLoss)
      return "daily loss limit reached (" + Money(net) + " today)";
   if(net - openRisk - newRisk < -MaxDailyLoss)
      return "if every open trade and this one hit their stops, today would pass the " + Money(MaxDailyLoss) + " loss limit";
   if(same >= MaxSameCurrency)
      return IntegerToString(same) + " open trades already bet the same way on one of its currencies";
   if(spreadPct > MaxSpreadPct)
      return "spread is " + IntegerToString((int)MathRound(spreadPct)) + "% of the risk (limit " + IntegerToString((int)MaxSpreadPct) + "%)";
   if(!AccountReady())
      return "MT5 isn't connected to your account right now";
   double limitEq = PropFloor();
   if(limitEq > 0 && IsTheAccount())
     {
      if(gHaltDay == ServerDayOfYear())
         return "the prop-firm guard stopped trading for today";
      if(HasOpenWithoutStop())
         return "a trade on the account has no stop loss, so the worst case can't be worked out";
      double worst = AccountInfoDouble(ACCOUNT_EQUITY) - AllOpenRisk() - newRisk;
      if(worst < limitEq + PropBuffer)
         return "if every stop were hit, equity could fall to " + Money(worst) + ", too close to the firm's limit of " + Money(limitEq);
     }
   string news;
   if(NewsSoon(sym, news))
      return news;
   if(CloseBeforeWeekend && WeekendSoon(19, 0))
      return "too close to the weekend";
   return "";
  }

// "" if this add-on may place trades right now, otherwise why not
string TradingOff(const string sym)
  {
   if(!AutoTrade)
      return "AutoTrade is off (alerts only)";
   if(!AccountReady())
      return "MT5 isn't connected to your account right now";
   if(!IsTheAccount())
      return "this is account " + IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN)) + ", not " + IntegerToString(OnlyAccount);
   if(AccountInfoInteger(ACCOUNT_TRADE_MODE) != ACCOUNT_TRADE_MODE_DEMO && !AllowRealAccount)
      return "this is a real-money account and AllowRealAccount is off";
   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED))
      return "the Algo Trading button in MT5 is off";
   if(!MQLInfoInteger(MQL_TRADE_ALLOWED))
      return "'Allow Algo Trading' is unticked in this add-on's settings";
   long mode;
   if(SymbolInfoInteger(sym, SYMBOL_TRADE_MODE, mode) && mode != SYMBOL_TRADE_MODE_FULL)
      return "your broker doesn't allow new trades on " + sym + " right now";
   return "";
  }

//+------------------------------------------------------------------+
//| Order Executor                                                   |
//+------------------------------------------------------------------+
bool Done(uint rc)
  {
   return rc == TRADE_RETCODE_DONE || rc == TRADE_RETCODE_DONE_PARTIAL || rc == TRADE_RETCODE_PLACED;
  }

// Places a market order with SL and TP. Returns "" on success (fill price in `filled`), else the broker's reason.
string PlaceTrade(const string sym, int side, double lots, double sl, double tp, double &filled)
  {
   filled = 0;
   gTrade.SetExpertMagicNumber(MagicNumber);
   gTrade.SetDeviationInPoints(30);
   gTrade.SetTypeFillingBySymbol(sym);
   bool ok = side > 0 ? gTrade.Buy(lots, sym, 0.0, sl, tp, "ICC desk") : gTrade.Sell(lots, sym, 0.0, sl, tp, "ICC desk");
   uint rc = gTrade.ResultRetcode();
   if(ok && Done(rc))
     {
      filled = gTrade.ResultPrice();
      return "";
     }
   if(rc != TRADE_RETCODE_INVALID_STOPS)
      return gTrade.ResultRetcodeDescription();
   // Some brokers refuse SL/TP on the opening order: open, then set them, and close at once if that fails
   ok = side > 0 ? gTrade.Buy(lots, sym, 0.0, 0.0, 0.0, "ICC desk") : gTrade.Sell(lots, sym, 0.0, 0.0, 0.0, "ICC desk");
   if(!ok || !Done(gTrade.ResultRetcode()))
      return gTrade.ResultRetcodeDescription();
   filled = gTrade.ResultPrice();
   ulong ticket = gTrade.ResultOrder();
   if(PositionSelectByTicket(ticket) && gTrade.PositionModify(ticket, sl, tp) && Done(gTrade.ResultRetcode()))
      return "";
   string why = gTrade.ResultRetcodeDescription();
   gTrade.PositionClose(ticket);
   filled = 0;
   return "could not set the stop loss (" + why + "), so it closed the trade straight away";
  }

// Close this add-on's trades that have been open too long (the paper robots do the same)
void CloseOldTrades()
  {
   static datetime lastTry = 0;
   if((MaxHoldHours <= 0 && !CloseBeforeWeekend) || TimeLocal() - lastTry < 60)
      return;
   lastTry = TimeLocal();
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != MagicNumber)
         continue;
      datetime opened = (datetime)PositionGetInteger(POSITION_TIME);
      bool weekend = CloseBeforeWeekend && WeekendSoon(20, 30);
      if(!weekend && (MaxHoldHours <= 0 || TimeCurrent() - opened < MaxHoldHours * 3600))
         continue;
      string ps = PositionGetString(POSITION_SYMBOL);
      gTrade.SetExpertMagicNumber(MagicNumber);
      if(!gTrade.PositionClose(t))
         Print("ICC desk: could not close old ", ps, " trade: ", gTrade.ResultRetcodeDescription());
     }
  }

void Evaluate(int k)
  {
   string sym = gSym[k];
   MqlRates r[];
   ArraySetAsSeries(r, false);
   int got = CopyRates(sym, PERIOD_M5, 1, BarsToScan, r);   // closed candles, oldest first
   if(got < 100)
      return;
   Signal s;
   RunICC(r, got, s);
   if(!s.found)
      return;

   int score;
   datetime upd;
   string call = CallFor(gCode[k], score, upd);
   datetime nowUtc = TimeGMT();
   bool stale = (upd == 0 || nowUtc - upd > MaxStaleHours * 3600);
   string want = s.side > 0 ? "long" : "short";
   bool agrees = (!stale && call == want);
   bool report = NearReport(gCode[k], nowUtc);
   if(OnlyWithCall && (!agrees || report))
     {
      Print("ICC alerts: ", sym, " ", (s.side > 0 ? "buy" : "sell"), " setup skipped (",
            report ? "EIA report window" : (stale ? "desk call missing or old" : "desk says " + CallWords(call)), ")");
      return;
     }

   int dg = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   double bid = SymbolInfoDouble(sym, SYMBOL_BID);
   double ask = SymbolInfoDouble(sym, SYMBOL_ASK);
   double entry = s.side > 0 ? ask : bid;
   if(entry <= 0)
      entry = s.price;
   if((s.side > 0 && (entry <= s.stop || entry >= s.target)) || (s.side < 0 && (entry >= s.stop || entry <= s.target)))
     {
      Print("ICC alerts: ", sym, " setup fired but price already moved past the stop or target. Skipped.");
      return;
     }
   double minRisk, lotRisk;
   double lots = LotsFor(sym, s.side, entry, s.stop, minRisk, lotRisk);
   double step = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   string size;
   if(lots > 0)
      size = DoubleToString(lots, VolumeDigits(step)) + " lot = " + Money(lotRisk) + " risk";
   else
      size = "smallest size risks " + Money(minRisk) + " (over your " + Money(RiskMoney) + ")";

   double dist = MathAbs(entry - s.stop);
   double spread = ask - bid;
   string spreadNote = (dist > 0 && spread / dist >= 0.10) ? " | spread " + IntegerToString((int)MathRound(100 * spread / dist)) + "% of risk" : "";

   datetime closeSrv = r[got - 1].time + PeriodSeconds(PERIOD_M5);
   int off = ServerOffsetSeconds();
   datetime lagos = closeSrv - off + LocalUTCOffset * 3600;
   string when = TimeToString(lagos, TIME_MINUTES) + " Lagos (MT5 clock " + TimeToString(closeSrv, TIME_MINUTES) + ")";

   string label = agrees ? "desk " + CallWords(call) : "desk " + CallWords(call) + ", AGAINST the call";
   double sl = NormalizeDouble(s.stop, dg), tp = NormalizeDouble(s.target, dg);
   string levels = " | SL " + DoubleToString(sl, dg) + " TP " + DoubleToString(tp, dg);
   string side = s.side > 0 ? "BUY " : "SELL ";

   // Should the add-on place it itself?
   string why = "";
   if(report)
      why = "EIA report window";
   else
      if(!agrees)
         why = "against the desk's call";
   if(why == "")
      why = TradingOff(sym);
   if(why == "" && lots <= 0)
      why = "even the smallest size would risk " + Money(minRisk);
   if(why == "")
     {
      long stopsLevel = SymbolInfoInteger(sym, SYMBOL_TRADE_STOPS_LEVEL);
      double pt = SymbolInfoDouble(sym, SYMBOL_POINT);
      if(stopsLevel > 0 && (MathAbs(entry - sl) < stopsLevel * pt || MathAbs(tp - entry) < stopsLevel * pt))
         why = "the stop is closer than your broker allows";
     }
   if(why == "")
      why = RiskBlock(sym, s.side, lotRisk, dist > 0 ? 100.0 * spread / dist : 0);

   if(why == "")
     {
      double filled;
      string err = PlaceTrade(sym, s.side, lots, sl, tp, filled);
      if(err == "")
        {
         double net;
         int opened;
         TodayStats(net, opened);
         Queue("OPENED " + side + DoubleToString(lots, VolumeDigits(step)) + " lot " + sym + " at " + DoubleToString(filled, dg) + levels +
               " | risk " + Money(lotRisk) + " | " + when + " | " + label + " | trade " + IntegerToString(opened) + " today");
         return;
        }
      Queue("COULD NOT OPEN " + side + sym + ": " + err + levels + " | entry ~" + DoubleToString(entry, dg) + " | " + size);
      return;
     }
   // Not traded: tell the user, with the levels, so they can decide themselves
   string head = (AutoTrade && why != "against the desk's call") ? "NOT TRADED (" + why + "): " : "";
   Queue(head + side + sym + " " + when + " | entry " + DoubleToString(entry, dg) + levels +
         " | " + size + " | " + label + spreadNote);
  }

// Tell the phone when one of this add-on's trades closes
void OnTradeTransaction(const MqlTradeTransaction &trans, const MqlTradeRequest &request, const MqlTradeResult &result)
  {
   if(trans.type != TRADE_TRANSACTION_DEAL_ADD || trans.deal == 0)
      return;
   if(!HistoryDealSelect(trans.deal))
      return;
   long entry = HistoryDealGetInteger(trans.deal, DEAL_ENTRY);
   if(entry != DEAL_ENTRY_OUT && entry != DEAL_ENTRY_OUT_BY)
      return;
   string sym = HistoryDealGetString(trans.deal, DEAL_SYMBOL);
   double p = HistoryDealGetDouble(trans.deal, DEAL_PROFIT) + HistoryDealGetDouble(trans.deal, DEAL_SWAP) +
              HistoryDealGetDouble(trans.deal, DEAL_COMMISSION);
   long reason = HistoryDealGetInteger(trans.deal, DEAL_REASON);
   long pid = HistoryDealGetInteger(trans.deal, DEAL_POSITION_ID);
   if(HistoryDealGetInteger(trans.deal, DEAL_MAGIC) != MagicNumber && !IsOurPositionId(pid))
      return;
   string how = reason == DEAL_REASON_TP ? "hit TP" : reason == DEAL_REASON_SL ? "hit SL" :
                reason == DEAL_REASON_EXPERT ? "closed by the add-on (held too long)" : "closed";
   double net;
   int opened;
   TodayStats(net, opened);
   Queue("CLOSED " + sym + " " + how + " " + (p >= 0 ? "+" : "") + Money(p) + " | today " + (net >= 0 ? "+" : "") + Money(net) +
         " from " + IntegerToString(opened) + " trade" + (opened == 1 ? "" : "s"));
   SendQueued();
  }

//+------------------------------------------------------------------+
int OnInit()
  {
   string items[];
   int n = StringSplit(Watch, ',', items);
   ArrayResize(gSym, 0);
   ArrayResize(gBase, 0);
   ArrayResize(gCode, 0);
   ArrayResize(gLastBar, 0);
   string missing = "";
   for(int i = 0; i < n; i++)
     {
      string it = Trim(items[i]);
      if(it == "")
         continue;
      string base = it, code = "";
      int eq = StringFind(it, "=");
      if(eq > 0)
        {
         base = Trim(StringSubstr(it, 0, eq));
         code = Trim(StringSubstr(it, eq + 1));
        }
      StringToUpper(base);
      if(code == "")
         code = DeskCode(base);
      StringToUpper(code);
      string sym = FindBrokerSymbol(base);
      if(sym == "")
        {
         missing += (missing == "" ? "" : ", ") + base;
         continue;
        }
      SymbolSelect(sym, true);
      int k = ArraySize(gSym);
      ArrayResize(gSym, k + 1);
      ArrayResize(gBase, k + 1);
      ArrayResize(gCode, k + 1);
      ArrayResize(gLastBar, k + 1);
      gSym[k] = sym;
      gBase[k] = base;
      gCode[k] = code;
      gLastBar[k] = 0;
     }
   if(missing != "")
      Print("ICC alerts: your broker has no market matching: ", missing);
   FetchCalls();
   int calls = 0;
   string list = "";
   for(int k = 0; k < ArraySize(gSym); k++)
     {
      int sc;
      datetime up;
      string b = CallFor(gCode[k], sc, up);
      if(b == "long" || b == "short")
        {
         calls++;
         list += (list == "" ? "" : ", ") + gSym[k] + (b == "long" ? " buy" : " sell");
        }
     }
   string off = TradingOff(ArraySize(gSym) > 0 ? gSym[0] : _Symbol);
   string mode = off == "" ? "TRADING " + (AccountInfoInteger(ACCOUNT_TRADE_MODE) == ACCOUNT_TRADE_MODE_DEMO ? "(demo)" : "(REAL MONEY)") :
                 "ALERTS ONLY (" + off + ")";
   string hello = "ICC desk " + mode + " on " + IntegerToString(ArraySize(gSym)) + " markets. Calls now: " +
                  (calls > 0 ? list : "none (all stand down)") + ". Risk " + Money(RiskMoney) + "/trade, max loss " +
                  Money(MaxDailyLoss) + "/day, max " + IntegerToString(MaxOpenTrades) + " open.";
   double pf = PropFloor();
   if(pf > 0 && !AccountReady())
      hello += " Not connected to your account yet: the prop guard starts once it is.";
   else
      if(pf > 0 && IsTheAccount())
         hello += " Prop guard: lowest equity allowed " + Money(pf) + ", it stops " + Money(PropBuffer) + " above that. Room now " +
               Money(AccountInfoDouble(ACCOUNT_EQUITY) - pf - PropBuffer) + ".";
   Print(hello);
   if(TestAlertOnStart)
     {
      Queue(hello);
      SendQueued();
     }
   gTrade.SetExpertMagicNumber(MagicNumber);
   EventSetTimer(5);
   return(INIT_SUCCEEDED);
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
  }

void OnTick()
  {
  }

void OnTimer()
  {
   // Every 30 minutes; after a failed download (say the computer just woke up), every 2 minutes
   if(TimeLocal() - gLastFetch >= (gFetchOk ? 30 * 60 : 120))
      FetchCalls();

   // Warn (at most every 6 hours) if the desk itself has stopped updating
   datetime newest = 0;
   for(int i = 0; i < ArraySize(gCallTime); i++)
      if(gCallTime[i] > newest)
         newest = gCallTime[i];
   bool old = newest > 0 && TimeGMT() - newest > MaxStaleHours * 3600;
   string age = IntegerToString((int)((TimeGMT() - newest) / 3600));
   // Give a fresh download a few tries (6 minutes) before saying anything
   if(old && !gFetchOk && gFailRun >= 3 && TimeLocal() - gStaleWarned > 6 * 3600)
     {
      gStaleWarned = TimeLocal();
      gStaleSaid = true;
      Queue("ICC alerts: this computer can't download the desk calls right now (" + gFetchWhy + "), so alerts are paused. " +
            "Check its internet; it retries every 2 minutes and will tell you when it's back.");
     }
   else if(old && gFetchOk && TimeLocal() - gStaleWarned > 6 * 3600)
     {
      gStaleWarned = TimeLocal();
      gStaleSaid = true;
      Queue("ICC alerts: your desk's calls are " + age +
            " hours old, so alerts are paused. Start a desk run on GitHub (Actions > gas desk > Run workflow).");
     }
   else if(!old && gStaleSaid)
     {
      gStaleSaid = false;
      gStaleWarned = 0;
      Queue("ICC alerts: desk calls are fresh again (" + age + "h old), alerts are back on.");
     }

   CloseOldTrades();
   PropEmergency();
   for(int k = 0; k < ArraySize(gSym); k++)
     {
      datetime t0 = iTime(gSym[k], PERIOD_M5, 0);
      if(t0 == 0)
         continue;
      if(gLastBar[k] == 0)
        {
         gLastBar[k] = t0;       // just started: wait for the next candle to close
         continue;
        }
      if(t0 == gLastBar[k])
         continue;
      gLastBar[k] = t0;          // a candle just closed
      Evaluate(k);
     }
   SendQueued();
  }
//+------------------------------------------------------------------+
