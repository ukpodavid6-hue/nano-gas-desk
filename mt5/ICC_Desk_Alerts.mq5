//+------------------------------------------------------------------+
//| ICC_Desk_Alerts.mq5                                              |
//| Nano gas desk: ICC trade alerts on your own MT5 prices.          |
//|                                                                  |
//| ALERTS ONLY. This add-on never opens, changes or closes a trade. |
//|                                                                  |
//| Every few minutes it:                                            |
//|  1. reads each market's daily call (LONG ONLY / SHORT ONLY /     |
//|     STAND DOWN) from your desk on GitHub,                        |
//|  2. checks the 5-minute charts of the markets you watch with the |
//|     same ICC rules as the desk's paper robots,                   |
//|  3. when a setup fires in the direction of the call, sends a     |
//|     notification to the MT5 app on your phone: buy/sell, entry,  |
//|     stop loss, take profit, the lot size for your risk, and the  |
//|     time in Lagos and on the MT5 clock.                          |
//|                                                                  |
//| One-time setup in MT5 (Tools > Options > Expert Advisors):       |
//|  - tick "Allow WebRequest for listed URL" and add                |
//|    https://raw.githubusercontent.com                             |
//| For phone alerts (Tools > Options > Notifications):              |
//|  - tick "Enable Push Notifications" and enter your MetaQuotes ID |
//|    (MT5 app on the phone > Settings > Messages).                 |
//+------------------------------------------------------------------+
#property copyright "Nano gas desk"
#property version   "1.00"
#property description "ICC trade alerts filtered by your desk's daily calls. Alerts only: never places trades."

input double RiskMoney        = 10.0;   // Money to risk per trade (account currency)
input string Watch            = "EURUSD,GBPUSD,USDJPY,AUDUSD,USDCAD,USDCHF,NZDUSD,EURGBP,EURJPY,GBPJPY,AUDJPY,EURCHF,EURAUD,GBPCHF,CADJPY,USDZAR,USDMXN,XAUUSD,XAGUSD,USOIL,UKOIL,XNGUSD,USTEC,US500,US30,BTCUSD"; // Markets to watch (add NAME=CODE to map others)
input string CallsURL         = "https://raw.githubusercontent.com/ukpodavid6-hue/nano-gas-desk/main/docs/calls.csv"; // Where the desk publishes its calls
input bool   OnlyWithCall     = true;   // Only alert when the setup matches the desk's call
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
string   gQueue[];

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
   return ArraySize(gCallCode) > 0;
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
   double lots = MathFloor(RiskMoney / loss1 / step + 1e-9) * step;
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
   string msg = (s.side > 0 ? "BUY " : "SELL ") + sym + " " + when +
                " | entry " + DoubleToString(entry, dg) +
                " SL " + DoubleToString(s.stop, dg) +
                " TP " + DoubleToString(s.target, dg) +
                " | " + size + " | " + label + spreadNote;
   Queue(msg);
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
   string hello = "ICC alerts running on " + IntegerToString(ArraySize(gSym)) + " markets. Desk calls now: " +
                  (calls > 0 ? list : "none (all stand down)") + ". Risk per trade " + Money(RiskMoney) + ".";
   Print(hello);
   if(TestAlertOnStart)
     {
      Queue(hello);
      SendQueued();
     }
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
   if(TimeLocal() - gLastFetch >= 30 * 60 || (ArraySize(gCallCode) == 0 && TimeLocal() - gLastFetch >= 120))
      FetchCalls();

   // Warn (at most every 6 hours) if the desk itself has stopped updating
   datetime newest = 0;
   for(int i = 0; i < ArraySize(gCallTime); i++)
      if(gCallTime[i] > newest)
         newest = gCallTime[i];
   if(newest > 0 && TimeGMT() - newest > MaxStaleHours * 3600 && TimeLocal() - gStaleWarned > 6 * 3600)
     {
      gStaleWarned = TimeLocal();
      Queue("ICC alerts: your desk's calls are " + IntegerToString((int)((TimeGMT() - newest) / 3600)) +
            " hours old, so alerts are paused. Start a desk run on GitHub (Actions > gas desk > Run workflow).");
     }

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
