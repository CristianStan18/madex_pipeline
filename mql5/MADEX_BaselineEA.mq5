//+------------------------------------------------------------------+
//|                                          MADEX_BaselineEA.mq5    |
//|                                                                  |
//|  The live baseline for the MADEX Portfolio.                      |
//|                                                                  |
//|  PURPOSE: validate execution, not make money. The November       |
//|  screen showed this rule (and every other indicator rule tested  |
//|  on US30 M1) loses about one spread per trade. It is run live    |
//|  because it produces what a backtest cannot: real fills, real    |
//|  slippage, real spreads, and a log of every decision.            |
//|                                                                  |
//|  RULE (evaluated once per closed M1 bar):                        |
//|    EMA(20) slope over 2 bars  >= InpSlopeATR x ATR               |
//|    and candle body            >= InpBodyATR  x ATR  -> BUY       |
//|    mirror image                                     -> SELL      |
//|  Thresholds are ATR multiples, so they mean the same thing in    |
//|  a quiet hour and at the New York open.                          |
//|                                                                  |
//|  GATES: session hours (server time), spread/ATR ceiling, one     |
//|  position at a time, a daily trade cap.                          |
//|                                                                  |
//|  EXITS: target and stop at ATR multiples, plus a time limit.     |
//|                                                                  |
//|  OUTPUT (Common\Files\<InpFolder>\):                             |
//|    <symbol>_decisions.csv  one row per SIGNAL, taken or skipped, |
//|                            with the reason and the fill          |
//|    <symbol>_trades.csv     one row per closed trade              |
//|    <symbol>_heartbeat.csv  one row per minute while the EA is    |
//|                            alive, so that "no signal" can be     |
//|                            told apart from "EA was not running"  |
//|  Both files append across restarts. Strategy Tester runs write   |
//|  to tester_<symbol>_*.csv so they never mix with live logs.      |
//|                                                                  |
//|  Attach to an M1 chart of the symbol. Algo Trading must be on.   |
//+------------------------------------------------------------------+
#property copyright "MADEX Portfolio"
#property version   "1.02"

#include <Trade\Trade.mqh>

input group  "Signal"
input int    InpEmaPeriod     = 20;     // EMA period
input double InpSlopeATR      = 0.20;   // EMA slope over 2 bars, in ATR
input double InpBodyATR       = 0.40;   // Candle body, in ATR
input int    InpAtrPeriod     = 14;     // ATR period

input group  "Session and cost"
input int    InpStartHour     = 15;     // First trading hour (server time)
input int    InpEndHour       = 19;     // Stop trading at this hour (server time)
input double InpMaxSpreadATR  = 0.15;   // Skip when spread/ATR is above this

input group  "Trade"
input double InpLots          = 0.0;    // Lot size (0 = symbol minimum)
input double InpTpATR         = 1.0;    // Target, in ATR
input double InpSlATR         = 1.0;    // Stop, in ATR
input int    InpMaxMinutes    = 30;     // Close after this many minutes
input int    InpMaxTradesDay  = 15;     // Daily trade cap
input long   InpMagic         = 20261118;
input int    InpDeviationPts  = 30;     // Max accepted slippage, points
input string InpFolder        = "MADEX_Live";

CTrade   trade;
int      hEma = INVALID_HANDLE;
int      hAtr = INVALID_HANDLE;
int      fDec = INVALID_HANDLE;
int      fTrd = INVALID_HANDLE;
int      fHb  = INVALID_HANDLE;
datetime gLastBar     = 0;
int      gDay         = -1;
int      gTradesToday = 0;
long     gSignals = 0, gTaken = 0, gClosed = 0;

//+------------------------------------------------------------------+
int OpenLog(const string name, const string header)
  {
   int h = FileOpen(InpFolder + "\\" + name,
                    FILE_READ|FILE_WRITE|FILE_TXT|FILE_ANSI|FILE_SHARE_READ|FILE_COMMON);
   if(h == INVALID_HANDLE)
     {
      Print("Cannot open ", name, ", error ", GetLastError());
      return(INVALID_HANDLE);
     }
   FileSeek(h, 0, SEEK_END);
   if(FileTell(h) == 0)
      FileWrite(h, header);
   FileFlush(h);
   return(h);
  }

//+------------------------------------------------------------------+
int OnInit()
  {
   hEma = iMA(_Symbol, PERIOD_M1, InpEmaPeriod, 0, MODE_EMA, PRICE_CLOSE);
   hAtr = iATR(_Symbol, PERIOD_M1, InpAtrPeriod);
   if(hEma == INVALID_HANDLE || hAtr == INVALID_HANDLE)
     {
      Print("Indicator handle failed, error ", GetLastError());
      return(INIT_FAILED);
     }

   trade.SetExpertMagicNumber((ulong)InpMagic);
   trade.SetDeviationInPoints((ulong)InpDeviationPts);
   trade.SetTypeFillingBySymbol(_Symbol);

   ResetLastError();
   if(!FolderCreate(InpFolder, FILE_COMMON))
     {
      int e = GetLastError();
      if(e != 0 && e != 5019)
         Print("FolderCreate warning ", e);
     }
   ResetLastError();

   // Tester runs share the Common folder with the live terminal. Give them
   // their own file names so a backtest can never be appended to live logs.
   string tag = (MQLInfoInteger(MQL_TESTER) != 0) ? "tester_" : "";
   fDec = OpenLog(tag + _Symbol + "_decisions.csv",
                  "time,dir,taken,reason,slope_atr,body_atr,atr_pts,spread_pts,spread_atr,"
                  "bid,ask,req_price,fill_price,slip_pts,sl_pts,tp_pts,lots,retcode,order");
   fTrd = OpenLog(tag + _Symbol + "_trades.csv",
                  "position_id,dir,entry_time,entry_price,exit_time,exit_price,exit_kind,"
                  "pnl_pts,profit,commission,swap,held_secs,lots");
   if(fDec == INVALID_HANDLE || fTrd == INVALID_HANDLE)
      return(INIT_FAILED);

   // Heartbeat is live-only: in the tester it would add one row per bar
   // for no benefit. A failure to open it does not stop the EA.
   if(MQLInfoInteger(MQL_TESTER) == 0)
      fHb = OpenLog(_Symbol + "_heartbeat.csv",
                    "time,connected,algo_on,in_session,in_position,spread_pts");

   // v1.02: start from the bar now forming. Without this, every (re)start
   // re-evaluated the last closed bar, so two starts inside one minute (MT5
   // re-initialises EAs on its own, e.g. when it finishes logging in after
   // launch) could judge the same bar twice and log two decisions for it.
   // The cost: the bar that closed just before a start is not evaluated.
   gLastBar = iTime(_Symbol, PERIOD_M1, 0);

   Print("MADEX_BaselineEA on ", _Symbol, " | logs in ",
         TerminalInfoString(TERMINAL_COMMONDATA_PATH), "\\Files\\", InpFolder);
   return(INIT_SUCCEEDED);
  }

//+------------------------------------------------------------------+
void OnDeinit(const int reason)
  {
   Print("=== BaselineEA: signals ", gSignals, " | taken ", gTaken,
         " | closed ", gClosed, " ===");
   if(fDec != INVALID_HANDLE) FileClose(fDec);
   if(fTrd != INVALID_HANDLE) FileClose(fTrd);
   if(fHb  != INVALID_HANDLE) FileClose(fHb);
   if(hEma != INVALID_HANDLE) IndicatorRelease(hEma);
   if(hAtr != INVALID_HANDLE) IndicatorRelease(hAtr);
   Comment("");
  }

//+------------------------------------------------------------------+
//| Our open position on this symbol, if any. Works on both hedging  |
//| and netting accounts.                                            |
//+------------------------------------------------------------------+
bool FindPosition(ulong &ticket)
  {
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) != _Symbol) continue;
      if(PositionGetInteger(POSITION_MAGIC) != InpMagic) continue;
      ticket = t;
      return(true);
     }
   return(false);
  }

//+------------------------------------------------------------------+
double RoundToTick(double price)
  {
   double ts = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   if(ts <= 0) ts = _Point;
   return(NormalizeDouble(MathRound(price / ts) * ts, _Digits));
  }

//+------------------------------------------------------------------+
double Lots()
  {
   double mn = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double st = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   double v  = (InpLots > 0.0) ? InpLots : mn;
   if(st > 0) v = MathFloor(v / st + 1e-9) * st;
   if(v < mn) v = mn;
   return(v);
  }

//+------------------------------------------------------------------+
void OnTick()
  {
   datetime bt = iTime(_Symbol, PERIOD_M1, 0);
   if(bt == 0 || bt == gLastBar)
      return;
   gLastBar = bt;

   Heartbeat();
   TimeExit();
   Evaluate();
  }

//+------------------------------------------------------------------+
//| One row per minute: proof the EA was running, and whether it was |
//| in a state where it could trade.                                 |
//+------------------------------------------------------------------+
void Heartbeat()
  {
   if(fHb == INVALID_HANDLE) return;

   MqlDateTime dt;
   TimeToStruct(TimeCurrent(), dt);
   int inSession = (dt.hour >= InpStartHour && dt.hour < InpEndHour) ? 1 : 0;
   int connected = (TerminalInfoInteger(TERMINAL_CONNECTED) != 0) ? 1 : 0;
   int algoOn    = (TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) != 0 &&
                    MQLInfoInteger(MQL_TRADE_ALLOWED) != 0) ? 1 : 0;
   ulong ticket;
   int inPos     = FindPosition(ticket) ? 1 : 0;
   double spread = (SymbolInfoDouble(_Symbol, SYMBOL_ASK) -
                    SymbolInfoDouble(_Symbol, SYMBOL_BID)) / _Point;

   FileWrite(fHb, StringFormat("%s,%d,%d,%d,%d,%.1f",
             TimeToString(TimeCurrent(), TIME_DATE|TIME_SECONDS),
             connected, algoOn, inSession, inPos, spread));
   FileFlush(fHb);
  }

//+------------------------------------------------------------------+
//| Close a position that has been open longer than the time limit.  |
//| Measured in clock time so it survives a restart.                 |
//+------------------------------------------------------------------+
void TimeExit()
  {
   ulong ticket;
   if(!FindPosition(ticket)) return;
   datetime opened = (datetime)PositionGetInteger(POSITION_TIME);
   if((long)(TimeCurrent() - opened) >= (long)InpMaxMinutes * 60)
      if(!trade.PositionClose(ticket))
         Print("Time exit failed: ", trade.ResultRetcodeDescription());
  }

//+------------------------------------------------------------------+
//| Evaluate the bar that just closed and log the decision.          |
//+------------------------------------------------------------------+
void Evaluate()
  {
   double ema[], atrBuf[];
   if(CopyBuffer(hEma, 0, 1, 3, ema) != 3) return;      // bars 3, 2, 1
   if(CopyBuffer(hAtr, 0, 1, 1, atrBuf) != 1) return;   // bar 1
   double atr = atrBuf[0];
   if(atr <= 0) return;

   double slope = ema[2] - ema[0];                      // bar 1 minus bar 3
   double body  = iClose(_Symbol, PERIOD_M1, 1) - iOpen(_Symbol, PERIOD_M1, 1);
   double slopeA = slope / atr, bodyA = body / atr;

   int dir = 0;
   if(slopeA >=  InpSlopeATR && bodyA >=  InpBodyATR) dir =  1;
   if(slopeA <= -InpSlopeATR && bodyA <= -InpBodyATR) dir = -1;
   if(dir == 0) return;
   gSignals++;

   MqlDateTime dt;
   TimeToStruct(TimeCurrent(), dt);
   if(dt.day_of_year != gDay) { gDay = dt.day_of_year; gTradesToday = 0; }

   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double spread = ask - bid;
   double spreadA = spread / atr;
   double slD = InpSlATR * atr, tpD = InpTpATR * atr;
   double stopsLvl = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;

   // --- gates, first failure wins
   string reason = "";
   ulong  ticket;
   if(dt.hour < InpStartHour || dt.hour >= InpEndHour)        reason = "out_of_session";
   else if(spreadA > InpMaxSpreadATR)                         reason = "spread_gate";
   else if(FindPosition(ticket))                              reason = "in_position";
   else if(gTradesToday >= InpMaxTradesDay)                   reason = "max_trades";
   else if(slD - spread <= stopsLvl)                          reason = "stops_too_close";
   else if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) ||
           !MQLInfoInteger(MQL_TRADE_ALLOWED))                reason = "trading_disabled";

   double lots = Lots();
   double req = 0, fill = 0, slip = 0;
   uint   rc = 0;
   ulong  order = 0;
   int    taken = 0;

   if(reason == "")
     {
      // Distances are measured from the entry side: ask for a buy, bid
      // for a sell. A buy is closed on the bid and a sell on the ask,
      // which is how the server triggers SL and TP as well.
      bool ok;
      if(dir > 0)
        {
         req = ask;
         ok  = trade.Buy(lots, _Symbol, 0.0, RoundToTick(ask - slD),
                         RoundToTick(ask + tpD), "MDX baseline");
        }
      else
        {
         req = bid;
         ok  = trade.Sell(lots, _Symbol, 0.0, RoundToTick(bid + slD),
                          RoundToTick(bid - tpD), "MDX baseline");
        }
      rc    = trade.ResultRetcode();
      order = trade.ResultOrder();
      fill  = trade.ResultPrice();
      if(ok && (rc == TRADE_RETCODE_DONE || rc == TRADE_RETCODE_PLACED))
        {
         taken = 1;
         gTaken++;
         gTradesToday++;
         // positive slip = filled worse than requested. Some servers do
         // not return the fill price here; it is then 0 and the true entry
         // price is in the trades file.
         if(fill > 0) slip = dir * (fill - req) / _Point;
        }
      else
         reason = "send_failed";
     }

   FileWrite(fDec, StringFormat(
      "%s,%d,%d,%s,%.4f,%.4f,%.1f,%.1f,%.4f,%s,%s,%s,%s,%.1f,%.1f,%.1f,%.2f,%u,%I64u",
      TimeToString(TimeCurrent(), TIME_DATE|TIME_SECONDS), dir, taken, reason,
      slopeA, bodyA, atr / _Point, spread / _Point, spreadA,
      DoubleToString(bid, _Digits), DoubleToString(ask, _Digits),
      DoubleToString(req, _Digits), DoubleToString(fill, _Digits),
      slip, slD / _Point, tpD / _Point, lots, rc, order));
   FileFlush(fDec);

   Comment(StringFormat("MADEX baseline | signals %I64d | taken %I64d | closed %I64d | today %d/%d",
                        gSignals, gTaken, gClosed, gTradesToday, InpMaxTradesDay));
  }

//+------------------------------------------------------------------+
//| Log every closed trade. The closing deal is matched to its       |
//| position, and the magic number is read from the ENTRY deal,      |
//| because deals created by a stop or target do not reliably carry  |
//| the EA's magic number.                                           |
//+------------------------------------------------------------------+
void OnTradeTransaction(const MqlTradeTransaction &trans,
                        const MqlTradeRequest &request,
                        const MqlTradeResult &result)
  {
   if(trans.type != TRADE_TRANSACTION_DEAL_ADD) return;
   ulong deal = trans.deal;
   if(deal == 0) return;

   if(!HistoryDealSelect(deal))
     {
      HistorySelect(TimeCurrent() - 7 * 86400, TimeCurrent() + 3600);
      if(!HistoryDealSelect(deal)) return;
     }
   if(HistoryDealGetString(deal, DEAL_SYMBOL) != _Symbol) return;

   long entryKind = HistoryDealGetInteger(deal, DEAL_ENTRY);
   if(entryKind != DEAL_ENTRY_OUT && entryKind != DEAL_ENTRY_OUT_BY) return;

   long     posId     = HistoryDealGetInteger(deal, DEAL_POSITION_ID);
   double   exitPrice = HistoryDealGetDouble(deal, DEAL_PRICE);
   datetime exitTime  = (datetime)HistoryDealGetInteger(deal, DEAL_TIME);
   long     why       = HistoryDealGetInteger(deal, DEAL_REASON);
   double   lots      = HistoryDealGetDouble(deal, DEAL_VOLUME);
   double   profit    = HistoryDealGetDouble(deal, DEAL_PROFIT);
   double   comm      = HistoryDealGetDouble(deal, DEAL_COMMISSION);
   double   swap      = HistoryDealGetDouble(deal, DEAL_SWAP);

   if(!HistorySelectByPosition(posId)) return;

   bool     found = false;
   int      dir = 0;
   double   entryPrice = 0;
   datetime entryTime = 0;
   for(int i = 0; i < HistoryDealsTotal(); i++)
     {
      ulong d = HistoryDealGetTicket(i);
      if(d == 0) continue;
      if(HistoryDealGetInteger(d, DEAL_ENTRY) != DEAL_ENTRY_IN) continue;
      if(HistoryDealGetInteger(d, DEAL_MAGIC) != InpMagic) return;   // not ours
      dir        = (HistoryDealGetInteger(d, DEAL_TYPE) == DEAL_TYPE_BUY) ? 1 : -1;
      entryPrice = HistoryDealGetDouble(d, DEAL_PRICE);
      entryTime  = (datetime)HistoryDealGetInteger(d, DEAL_TIME);
      comm      += HistoryDealGetDouble(d, DEAL_COMMISSION);
      found = true;
      break;
     }
   if(!found) return;

   string kind = "other";
   if(why == DEAL_REASON_SL)          kind = "sl";
   else if(why == DEAL_REASON_TP)     kind = "tp";
   else if(why == DEAL_REASON_EXPERT) kind = "time";

   double pnlPts = dir * (exitPrice - entryPrice) / _Point;

   FileWrite(fTrd, StringFormat("%I64d,%d,%s,%s,%s,%s,%s,%.1f,%.2f,%.2f,%.2f,%d,%.2f",
      posId, dir,
      TimeToString(entryTime, TIME_DATE|TIME_SECONDS), DoubleToString(entryPrice, _Digits),
      TimeToString(exitTime, TIME_DATE|TIME_SECONDS),  DoubleToString(exitPrice, _Digits),
      kind, pnlPts, profit + comm + swap, comm, swap,
      (int)(exitTime - entryTime), lots));
   FileFlush(fTrd);
   gClosed++;
  }
//+------------------------------------------------------------------+
