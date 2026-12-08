//+------------------------------------------------------------------+
//|                                       MADEX_FeatureExport.mq5    |
//|                                                                  |
//|  Layer 1 of the MADEX pipeline: the data contract producer.      |
//|                                                                  |
//|  Emits ONE ROW PER CLOSED M1 BAR, always - not only when an      |
//|  event fires. The break logger was event-triggered, which can    |
//|  neither drive a state-based strategy nor feed a replay          |
//|  backtester; both need to know what the world looked like on     |
//|  every bar, including the quiet ones.                            |
//|                                                                  |
//|  The column set here IS the feature contract. The MQL5 strategy  |
//|  and the Python strategy core must both consume exactly these    |
//|  fields, in this order, so that porting one to the other is a    |
//|  translation of a single decision function.                      |
//|                                                                  |
//|  Tick-derived columns (path, efficiency, realized vol, spread    |
//|  stats) are accumulated from the live tick stream, so they are   |
//|  only meaningful on real ticks - run with "Every tick based on   |
//|  real ticks" or live.                                            |
//|                                                                  |
//|  PLACES NO TRADES.                                               |
//+------------------------------------------------------------------+
#property copyright "MADEX Portfolio"
#property version   "1.00"
#property strict

#include <MADEX_Structure.mqh>

//--- level engine (mirrors MADEX_Levels.mq5 defaults)
input int    InpFractalW      = 2;       // Fractal width
input bool   InpCloseBreach   = false;   // Breach on close (false = wick)
input int    InpMaxAlive      = 200;     // Max alive levels per side
input int    InpAtrPeriod     = 14;      // ATR period

//--- structure engine (mirrors MADEX_Structure.mq5 defaults)
input bool   InpStructOn      = true;    // Export BOS/CHoCH structure state
input int    InpPivotWindow   = 5;
input int    InpConfirmWindow = 12;
input bool   InpUseConfirm    = true;
input int    InpBosCloses     = 1;
input int    InpChochCloses   = 2;
input bool   InpInternalOnChoch = true;

//--- export
input int    InpPrimeBars     = 20000;   // History bars used to prime engines
input int    InpVolBars       = 20;      // Bars for realized-vol estimate
input string InpFolder        = "MADEX_Pipeline";

CStructureEngine g_lev;    // level-stack mode
CStructureEngine g_str;    // BOS / CHoCH mode

int      gFile    = INVALID_HANDLE;
int      gATR     = INVALID_HANDLE;
datetime gLastFed = 0;
datetime gCurBar  = 0;
bool     gPrimed  = false;

//--- tick accumulators for the bar currently forming
long     aTicks   = 0;
double   aPath    = 0.0;     // sum |mid move|, points
double   aVar     = 0.0;     // sum (mid move)^2, points^2
double   aPrevMid = 0.0;
double   aSprSum  = 0.0, aSprMin = 0.0, aSprMax = 0.0;
double   aMidOpen = 0.0, aMidClose = 0.0;
int      aBreakUp = 0, aBreakDn = 0;   // armed level breached intrabar
double   aSigHigh = 0.0, aSigLow = 0.0;

long gBarsOut = 0;

//+------------------------------------------------------------------+
int OnInit()
  {
   g_lev.Init();
   g_lev.EnableLevels(InpFractalW, InpCloseBreach, InpMaxAlive, InpAtrPeriod);

   if(InpStructOn)
      g_str.Init(InpPivotWindow, InpConfirmWindow, InpUseConfirm,
                 InpBosCloses, InpChochCloses, InpInternalOnChoch, _Point);

   gATR = iATR(_Symbol, PERIOD_M1, InpAtrPeriod);
   if(gATR == INVALID_HANDLE)
     { Print("ATR handle failed ", GetLastError()); return(INIT_FAILED); }

   if(!FolderCreate(InpFolder, FILE_COMMON))
     {
      int e = GetLastError();
      if(e != 0 && e != 5019) Print("FolderCreate warning ", e);
     }
   ResetLastError();

   string stamp = TimeToString(TimeLocal(), TIME_DATE|TIME_MINUTES);
   StringReplace(stamp, ".", ""); StringReplace(stamp, ":", "");
   StringReplace(stamp, " ", "_");
   string fname = StringFormat("%s\\%s_M1_features_%s.csv", InpFolder, _Symbol, stamp);

   gFile = FileOpen(fname, FILE_WRITE|FILE_CSV|FILE_ANSI|FILE_SHARE_READ|FILE_COMMON, ',');
   if(gFile == INVALID_HANDLE)
     { Print("Cannot open ", fname, " err ", GetLastError()); return(INIT_FAILED); }

   // ---- THE FEATURE CONTRACT ----------------------------------------
   // Any change here must be mirrored in python/madex/schema.py.
   FileWrite(gFile,
      "time","open","high","low","close",
      "ticks","spread_avg","spread_min","spread_max",
      "atr_pts","rvol_pts","path_pts","range_pts","net_pts","efficiency",
      "hour","dow",
      "armed_high","armed_low","dist_high_pts","dist_low_pts",
      "alive_high","alive_low","break_up","break_dn",
      "struct_trend","struct_event","bars_since_event");

   Print("MADEX_FeatureExport -> ", TerminalInfoString(TERMINAL_COMMONDATA_PATH),
         "\\Files\\", fname);
   return(INIT_SUCCEEDED);
  }

//+------------------------------------------------------------------+
void OnDeinit(const int reason)
  {
   Print("=== FeatureExport: ", gBarsOut, " bars written | levels=",
         g_lev.LevelCount(), " ===");
   if(gFile != INVALID_HANDLE) FileClose(gFile);
   if(gATR  != INVALID_HANDLE) IndicatorRelease(gATR);
  }

//+------------------------------------------------------------------+
double EventCode(ENUM_MS_EVENT e)
  {
   switch(e)
     {
      case MS_BOS_BULL:   return  1;
      case MS_BOS_BEAR:   return -1;
      case MS_CHOCH_BULL: return  2;
      case MS_CHOCH_BEAR: return -2;
      case MS_INIT_BULL:  return  3;
      case MS_INIT_BEAR:  return -3;
     }
   return 0;
  }

//+------------------------------------------------------------------+
void PrimeEngines()
  {
   int total = Bars(_Symbol, PERIOD_M1);
   if(total < 50) return;
   int start = MathMin(total - 1, InpPrimeBars);
   for(int i = start; i >= 1; i--)
     {
      datetime t = iTime(_Symbol, PERIOD_M1, i);
      double o = iOpen(_Symbol, PERIOD_M1, i), h = iHigh(_Symbol, PERIOD_M1, i);
      double l = iLow(_Symbol, PERIOD_M1, i),  c = iClose(_Symbol, PERIOD_M1, i);
      g_lev.AddBar(t, o, h, l, c);
      if(InpStructOn) g_str.AddBar(t, o, h, l, c);
     }
   gLastFed = iTime(_Symbol, PERIOD_M1, 1);
   gPrimed  = true;
   Print("Primed ", start, " bars | levels=", g_lev.LevelCount());
  }

//+------------------------------------------------------------------+
void OnTick()
  {
   MqlTick t;
   if(!SymbolInfoTick(_Symbol, t)) return;
   if(t.bid <= 0 || t.ask <= 0) return;

   if(!gPrimed) { PrimeEngines(); if(!gPrimed) return; }

   datetime bt = iTime(_Symbol, PERIOD_M1, 0);
   if(bt != gCurBar)
     {
      if(gCurBar != 0) FlushBar();        // the bar that just closed
      StartBar(bt, t);
     }
   Accumulate(t);
  }

//+------------------------------------------------------------------+
void StartBar(datetime bt, const MqlTick &t)
  {
   // feed the engines the bar that just closed, then reset accumulators
   datetime t1 = iTime(_Symbol, PERIOD_M1, 1);
   if(t1 > gLastFed)
     {
      double o = iOpen(_Symbol, PERIOD_M1, 1), h = iHigh(_Symbol, PERIOD_M1, 1);
      double l = iLow(_Symbol, PERIOD_M1, 1),  c = iClose(_Symbol, PERIOD_M1, 1);
      g_lev.AddBar(t1, o, h, l, c);
      if(InpStructOn) g_str.AddBar(t1, o, h, l, c);
      gLastFed = t1;
     }

   gCurBar  = bt;
   aTicks   = 0;
   aPath    = 0; aVar = 0;
   aSprSum  = 0;
   double sp = (t.ask - t.bid) / _Point;
   aSprMin  = sp; aSprMax = sp;
   double mid = (t.bid + t.ask) / 2.0;
   aMidOpen = mid; aMidClose = mid;
   aBreakUp = 0; aBreakDn = 0;
   aSigHigh = 0; aSigLow = 0;
  }

//+------------------------------------------------------------------+
void Accumulate(const MqlTick &t)
  {
   double mid = (t.bid + t.ask) / 2.0;
   double sp  = (t.ask - t.bid) / _Point;

   aTicks++;
   aMidClose = mid;
   if(aPrevMid > 0)
     {
      double d = (mid - aPrevMid) / _Point;
      aPath += MathAbs(d);
      aVar  += d * d;
     }
   aPrevMid = mid;

   aSprSum += sp;
   if(sp < aSprMin) aSprMin = sp;
   if(sp > aSprMax) aSprMax = sp;

   // Intrabar breach of the armed level, flagged on the bar it happened.
   // Levels are chart (bid) prices, so compare bid on both sides.
   double aH = g_lev.ArmedHigh(), aL = g_lev.ArmedLow();
   if(aH > 0 && t.bid > aH && aH != aSigHigh) { aBreakUp = 1; aSigHigh = aH; }
   if(aL > 0 && t.bid < aL && aL != aSigLow)  { aBreakDn = 1; aSigLow  = aL; }
  }

//+------------------------------------------------------------------+
void FlushBar()
  {
   if(aTicks == 0) return;

   // bar 1 is the one that just closed
   double o = iOpen(_Symbol, PERIOD_M1, 1), h = iHigh(_Symbol, PERIOD_M1, 1);
   double l = iLow(_Symbol, PERIOD_M1, 1),  c = iClose(_Symbol, PERIOD_M1, 1);

   double atrBuf[]; double atr = 0;
   if(CopyBuffer(gATR, 0, 1, 1, atrBuf) == 1) atr = atrBuf[0] / _Point;

   // realized vol: stdev of the last InpVolBars close-to-close moves
   double s1 = 0, s2 = 0; int cnt = 0;
   for(int i = 1; i <= InpVolBars; i++)
     {
      double c1 = iClose(_Symbol, PERIOD_M1, i), c2 = iClose(_Symbol, PERIOD_M1, i+1);
      if(c1 <= 0 || c2 <= 0) continue;
      double d = (c1 - c2) / _Point;
      s1 += d; s2 += d*d; cnt++;
     }
   double rvol = 0;
   if(cnt > 1)
     {
      double m = s1/cnt, v = s2/cnt - m*m;
      rvol = (v > 0) ? MathSqrt(v) : 0;
     }

   double netPts   = (aMidClose - aMidOpen) / _Point;
   double rangePts = (h - l) / _Point;
   double eff      = (aPath > 0) ? MathAbs(netPts)/aPath : 0.0;

   double armH = g_lev.ArmedHigh(), armL = g_lev.ArmedLow();
   double dH = (armH > 0) ? (armH - c)/_Point : 0.0;
   double dL = (armL > 0) ? (c - armL)/_Point : 0.0;

   double trend = 0, evc = 0; int sinceEv = -1;
   if(InpStructOn)
     {
      trend = (double)g_str.Trend();
      SMSEvent ev;
      if(g_str.LastEvent(ev))
        {
         evc = EventCode(ev.type);
         sinceEv = (int)((iTime(_Symbol,PERIOD_M1,1) - ev.timeBreak) / 60);
        }
     }

   MqlDateTime dt; TimeToStruct(iTime(_Symbol, PERIOD_M1, 1), dt);

   FileWrite(gFile,
      TimeToString(iTime(_Symbol,PERIOD_M1,1), TIME_DATE|TIME_SECONDS),
      DoubleToString(o,_Digits), DoubleToString(h,_Digits),
      DoubleToString(l,_Digits), DoubleToString(c,_Digits),
      IntegerToString(aTicks),
      DoubleToString(aSprSum/aTicks,2), DoubleToString(aSprMin,2),
      DoubleToString(aSprMax,2),
      DoubleToString(atr,1), DoubleToString(rvol,2),
      DoubleToString(aPath,1), DoubleToString(rangePts,1),
      DoubleToString(netPts,1), DoubleToString(eff,4),
      IntegerToString(dt.hour), IntegerToString(dt.day_of_week),
      DoubleToString(armH,_Digits), DoubleToString(armL,_Digits),
      DoubleToString(dH,1), DoubleToString(dL,1),
      IntegerToString(g_lev.AliveHighCount()), IntegerToString(g_lev.AliveLowCount()),
      IntegerToString(aBreakUp), IntegerToString(aBreakDn),
      DoubleToString(trend,0), DoubleToString(evc,0), IntegerToString(sinceEv));

   gBarsOut++;
   if((gBarsOut % 5000) == 0) { FileFlush(gFile); Print("bars written: ", gBarsOut); }
  }
//+------------------------------------------------------------------+
