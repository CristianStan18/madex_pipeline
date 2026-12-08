//+------------------------------------------------------------------+
//|                                             MADEX_RuleEA.mq5     |
//|                                                                  |
//|  The generic MADEX EA: it trades whatever rule file it is given. |
//|  Rules come from the Research tab (download "rule file"), so a   |
//|  research idea can be forward-tested live without writing a new  |
//|  EA for it.                                                      |
//|                                                                  |
//|  HOW IT DECIDES                                                  |
//|  The backend compiles each rule into a short stack program, and  |
//|  this EA only runs it: no second parser to keep in step with     |
//|  Python. Every series (EMA, RSI, ADX, MACD, ...) is computed     |
//|  here from bars, exactly as the Python backtest computes it, not |
//|  with MT5's built-in indicators, which differ (MT5's ADX is not  |
//|  Wilder's; iRSI seeds differently). Tick series (spread, ticks,  |
//|  efficiency) are accumulated tick by tick with the same code as  |
//|  MADEX_FeatureExport, and the level and structure series come    |
//|  from the same engine, read at the same moment.                  |
//|                                                                  |
//|  Evaluated once per closed M1 bar; entry at market on the first  |
//|  tick of the next bar. Gates, exits and logs are those of        |
//|  MADEX_BaselineEA, with the values from the rule file.           |
//|                                                                  |
//|  FILES                                                           |
//|  Rule file:  Common\Files\MADEX_Rules\<InpRuleFile>              |
//|  Logs:       Common\Files\MADEX_Live\fwd-<tag>_<symbol>_*.csv    |
//|              (tester runs: tester_fwd-<tag>_<symbol>_*.csv)      |
//|  The tag comes from the rule file (E5 for experiment 5), so each |
//|  rule shows up in the dashboard as its own run, apart from the   |
//|  baseline's logs.                                                |
//|                                                                  |
//|  PARITY CHECK: run it with baseline.rule in the Strategy Tester  |
//|  over the same dates and settings as MADEX_BaselineEA; the two   |
//|  should take the same trades.                                    |
//|                                                                  |
//|  Needs MADEX_Structure.mqh in MQL5\Include (the feature exporter |
//|  uses the same file). Without it, comment out the #define below; |
//|  rules that read level_high, level_low or trend then refuse to   |
//|  load, and every other rule works.                               |
//+------------------------------------------------------------------+
#property copyright "MADEX Portfolio"
#property version   "1.00"

#define MADEX_USE_STRUCTURE

#include <Trade\Trade.mqh>
#ifdef MADEX_USE_STRUCTURE
#include <MADEX_Structure.mqh>
#endif

input group  "Rule"
input string InpRuleFile      = "baseline.rule";   // File in Common\Files\<rule folder>
input string InpRuleFolder    = "MADEX_Rules";     // Rule folder
input int    InpMaxTradesDay  = -1;                // Daily cap (-1 = rule file, 0 = none)

input group  "Trade"
input double InpLots          = 0.0;               // Lot size (0 = symbol minimum)
input long   InpMagic         = 20261121;          // Magic (keep different from the baseline's)
input int    InpDeviationPts  = 30;                // Max accepted slippage, points
input string InpFolder        = "MADEX_Live";      // Log folder

input group  "Level and structure engines (as in MADEX_FeatureExport)"
input int    InpFractalW      = 2;
input bool   InpCloseBreach   = false;
input int    InpMaxAlive      = 200;
input int    InpPivotWindow   = 5;
input int    InpConfirmWindow = 12;
input bool   InpUseConfirm    = true;
input int    InpBosCloses     = 1;
input int    InpChochCloses   = 2;
input bool   InpInternalOnChoch = true;
input int    InpPrimeBars     = 20000;             // History bars used to prime the engines

// ===== ENGINE BEGIN =================================================
// Portable part: plain functions and arrays only. It is also compiled as
// C++ by the backend's check, which replays the feature export through it
// and compares every signal with the Python backtest.

#define MX_OP_SER   1
#define MX_OP_NUM   2
#define MX_OP_ADD   3
#define MX_OP_SUB   4
#define MX_OP_MUL   5
#define MX_OP_DIV   6
#define MX_OP_NEG   7
#define MX_OP_LT    8
#define MX_OP_LE    9
#define MX_OP_GT   10
#define MX_OP_GE   11
#define MX_OP_AND  12
#define MX_OP_OR   13
#define MX_OP_NOT  14

#define MX_S_OPEN     1
#define MX_S_HIGH     2
#define MX_S_LOW      3
#define MX_S_CLOSE    4
#define MX_S_BODY     5
#define MX_S_RANGE    6
#define MX_S_EMA      7
#define MX_S_SMA      8
#define MX_S_RSI      9
#define MX_S_ADX     10
#define MX_S_ATR0    11
#define MX_S_ATRN    12
#define MX_S_MACD    13
#define MX_S_MACDS   14
#define MX_S_MACDH   15
#define MX_S_HIGHEST 16
#define MX_S_LOWEST  17
#define MX_S_SPREAD  18
#define MX_S_HOUR    19
#define MX_S_MINUTE  20
#define MX_S_DOW     21
#define MX_S_EFF     22
#define MX_S_TICKS   23
#define MX_S_LVH     24
#define MX_S_LVL     25
#define MX_S_TREND   26

#define MX_STACK    512
#define MX_MAXSHIFT 1000

int    g_nSer = 0;
int    g_serCode[];
int    g_serA1[];
int    g_serA2[];
int    g_serA3[];
string g_serName[];

int    g_nOp = 0;
int    g_opCode[];
double g_opNum[];
int    g_opSer[];
int    g_opShift[];
int    g_progStart[2];
int    g_progLen[2];
int    g_maxShift = 0;

int    g_W = 0;
double g_o[];
double g_h[];
double g_l[];
double g_c[];
// Filled by the host for the last g_maxShift+1 bars of the window only;
// a flag of 0 means the value is missing.
double g_xAtr[];
double g_xSpr[];
double g_xTck[];
double g_xEff[];
double g_xLvh[];
double g_xLvl[];
double g_xTrd[];
double g_xHr[];
double g_xMi[];
double g_xDw[];
int    g_kAtr[];
int    g_kTick[];
int    g_kLvh[];
int    g_kLvl[];
int    g_kTrd[];
int    g_kTime[];

double g_val[];
int    g_ok[];
double g_t1[];
double g_t2[];
double g_t3[];
double g_t4[];

int MxMax(int a, int b) { return (a > b) ? a : b; }
int MxMin(int a, int b) { return (a < b) ? a : b; }

string MxTrim(string s)
  {
   string t = s;
   StringTrimLeft(t);
   StringTrimRight(t);
   return t;
  }

//--- name and argument count -> series code, or 0
int MxSeriesCode(string name, int nargs)
  {
   if(name == "open"   && nargs == 0) return MX_S_OPEN;
   if(name == "high"   && nargs == 0) return MX_S_HIGH;
   if(name == "low"    && nargs == 0) return MX_S_LOW;
   if(name == "close"  && nargs == 0) return MX_S_CLOSE;
   if(name == "body"   && nargs == 0) return MX_S_BODY;
   if(name == "range"  && nargs == 0) return MX_S_RANGE;
   if(name == "ema"    && nargs == 1) return MX_S_EMA;
   if(name == "sma"    && nargs == 1) return MX_S_SMA;
   if(name == "rsi"    && nargs == 1) return MX_S_RSI;
   if(name == "adx"    && nargs == 1) return MX_S_ADX;
   if(name == "atr"    && nargs == 0) return MX_S_ATR0;
   if(name == "atr"    && nargs == 1) return MX_S_ATRN;
   if(name == "macd"   && nargs == 2) return MX_S_MACD;
   if(name == "macd_signal" && nargs == 3) return MX_S_MACDS;
   if(name == "macd_hist"   && nargs == 3) return MX_S_MACDH;
   if(name == "highest" && nargs == 1) return MX_S_HIGHEST;
   if(name == "lowest"  && nargs == 1) return MX_S_LOWEST;
   if(name == "spread" && nargs == 0) return MX_S_SPREAD;
   if(name == "hour"   && nargs == 0) return MX_S_HOUR;
   if(name == "minute" && nargs == 0) return MX_S_MINUTE;
   if(name == "dow"    && nargs == 0) return MX_S_DOW;
   if(name == "efficiency" && nargs == 0) return MX_S_EFF;
   if(name == "ticks"  && nargs == 0) return MX_S_TICKS;
   if(name == "level_high" && nargs == 0) return MX_S_LVH;
   if(name == "level_low"  && nargs == 0) return MX_S_LVL;
   if(name == "trend"  && nargs == 0) return MX_S_TREND;
   return 0;
  }

//--- "ema:20;close;macd_hist:12,26,9" -> series table. false + err on error.
bool MxLoadSeries(string spec, string &err)
  {
   g_nSer = 0;
   string items[];
   int n = StringSplit(spec, ';', items);
   for(int i = 0; i < n; i++)
     {
      string it = MxTrim(items[i]);
      if(StringLen(it) == 0) continue;
      string name = it;
      int a[3];
      a[0] = 0; a[1] = 0; a[2] = 0;
      int nargs = 0;
      int colon = StringFind(it, ":");
      if(colon >= 0)
        {
         name = StringSubstr(it, 0, colon);
         string args[];
         int na = StringSplit(StringSubstr(it, colon + 1), ',', args);
         if(na < 1 || na > 3) { err = "bad series arguments: " + it; return false; }
         for(int k = 0; k < na; k++)
           {
            a[k] = (int)StringToInteger(MxTrim(args[k]));
            if(a[k] < 1 || a[k] > 1000) { err = "series period out of range: " + it; return false; }
           }
         nargs = na;
        }
      int code = MxSeriesCode(name, nargs);
      if(code == 0) { err = "unknown series: " + it; return false; }
      ArrayResize(g_serCode, g_nSer + 1);
      ArrayResize(g_serA1, g_nSer + 1);
      ArrayResize(g_serA2, g_nSer + 1);
      ArrayResize(g_serA3, g_nSer + 1);
      ArrayResize(g_serName, g_nSer + 1);
      g_serCode[g_nSer] = code;
      g_serA1[g_nSer] = a[0];
      g_serA2[g_nSer] = a[1];
      g_serA3[g_nSer] = a[2];
      g_serName[g_nSer] = it;
      g_nSer++;
     }
   return true;
  }

bool MxUsesSeries(int code)
  {
   for(int k = 0; k < g_nSer; k++)
      if(g_serCode[k] == code) return true;
   return false;
  }

//--- one program ("s0@0 s0@2 - #0.2 ...") into slot 0 (long) or 1 (short)
bool MxLoadProgram(string text, int which, string &err)
  {
   g_progStart[which] = g_nOp;
   g_progLen[which] = 0;
   string toks[];
   int n = StringSplit(text, ' ', toks);
   int depth = 0;
   for(int i = 0; i < n; i++)
     {
      string t = MxTrim(toks[i]);
      if(StringLen(t) == 0) continue;
      int code = 0, ser = 0, shift = 0, need = 2;
      double num = 0;
      if(t == "+") code = MX_OP_ADD;
      else if(t == "-") code = MX_OP_SUB;
      else if(t == "*") code = MX_OP_MUL;
      else if(t == "/") code = MX_OP_DIV;
      else if(t == "lt") code = MX_OP_LT;
      else if(t == "le") code = MX_OP_LE;
      else if(t == "gt") code = MX_OP_GT;
      else if(t == "ge") code = MX_OP_GE;
      else if(t == "and") code = MX_OP_AND;
      else if(t == "or") code = MX_OP_OR;
      else if(t == "neg") { code = MX_OP_NEG; need = 1; }
      else if(t == "not") { code = MX_OP_NOT; need = 1; }
      else if(StringSubstr(t, 0, 1) == "#")
        {
         code = MX_OP_NUM; need = 0;
         num = StringToDouble(StringSubstr(t, 1));
        }
      else if(StringSubstr(t, 0, 1) == "s" && StringFind(t, "@") > 1)
        {
         code = MX_OP_SER; need = 0;
         int at = StringFind(t, "@");
         ser = (int)StringToInteger(StringSubstr(t, 1, at - 1));
         shift = (int)StringToInteger(StringSubstr(t, at + 1));
         if(ser < 0 || ser >= g_nSer) { err = "program uses an unknown series: " + t; return false; }
         if(shift < 0 || shift > MX_MAXSHIFT) { err = "shift out of range: " + t; return false; }
         if(shift > g_maxShift) g_maxShift = shift;
        }
      else { err = "unknown token: " + t; return false; }

      if(depth < need) { err = "program is malformed near: " + t; return false; }
      depth = depth - need + 1;
      if(depth > MX_STACK) { err = "program is too deep"; return false; }

      ArrayResize(g_opCode, g_nOp + 1);
      ArrayResize(g_opNum, g_nOp + 1);
      ArrayResize(g_opSer, g_nOp + 1);
      ArrayResize(g_opShift, g_nOp + 1);
      g_opCode[g_nOp] = code;
      g_opNum[g_nOp] = num;
      g_opSer[g_nOp] = ser;
      g_opShift[g_nOp] = shift;
      g_nOp++;
      g_progLen[which]++;
     }
   if(g_progLen[which] > 0 && depth != 1) { err = "program does not end with one value"; return false; }
   return true;
  }

//--- size every window array; the host then fills g_o.. and the tail inputs
void MxSetWindow(int W)
  {
   g_W = W;
   ArrayResize(g_o, W);    ArrayResize(g_h, W);    ArrayResize(g_l, W);    ArrayResize(g_c, W);
   ArrayResize(g_xAtr, W); ArrayResize(g_xSpr, W); ArrayResize(g_xTck, W); ArrayResize(g_xEff, W);
   ArrayResize(g_xLvh, W); ArrayResize(g_xLvl, W); ArrayResize(g_xTrd, W);
   ArrayResize(g_xHr, W);  ArrayResize(g_xMi, W);  ArrayResize(g_xDw, W);
   ArrayResize(g_kAtr, W); ArrayResize(g_kTick, W); ArrayResize(g_kLvh, W);
   ArrayResize(g_kLvl, W); ArrayResize(g_kTrd, W); ArrayResize(g_kTime, W);
   ArrayResize(g_t1, W);   ArrayResize(g_t2, W);   ArrayResize(g_t3, W);   ArrayResize(g_t4, W);
   ArrayResize(g_val, g_nSer * W);
   ArrayResize(g_ok, g_nSer * W);
   for(int j = 0; j < W; j++)
     {
      g_kAtr[j] = 0; g_kTick[j] = 0; g_kLvh[j] = 0; g_kLvl[j] = 0; g_kTrd[j] = 0; g_kTime[j] = 0;
     }
  }

//--- pandas ewm(adjust=False): y0 = x0, y = (1 - a) * y + a * x, from index `from`
void MxEwm(const double &src[], int from, double alpha, double &dst[])
  {
   for(int j = 0; j < g_W; j++) dst[j] = 0;
   if(from >= g_W) return;
   dst[from] = src[from];
   for(int j = from + 1; j < g_W; j++)
      dst[j] = (1.0 - alpha) * dst[j - 1] + alpha * src[j];
  }

double MxTR(int j)
  {
   double r = g_h[j] - g_l[j];
   if(j > 0)
     {
      double a = MathAbs(g_h[j] - g_c[j - 1]);
      double b = MathAbs(g_l[j] - g_c[j - 1]);
      if(a > r) r = a;
      if(b > r) r = b;
     }
   return r;
  }

void MxPut(int k, int j, double v, int ok)
  {
   g_val[k * g_W + j] = v;
   g_ok[k * g_W + j] = ok;
  }

//--- every series over the window; values are read at W-1-shift
void MxCompute()
  {
   int W = g_W;
   int tail = MxMax(0, W - 1 - g_maxShift);
   for(int i = 0; i < g_nSer * W; i++) { g_val[i] = 0; g_ok[i] = 0; }
   for(int k = 0; k < g_nSer; k++)
     {
      int code = g_serCode[k], n = g_serA1[k];
      if(code == MX_S_OPEN || code == MX_S_HIGH || code == MX_S_LOW || code == MX_S_CLOSE ||
         code == MX_S_BODY || code == MX_S_RANGE)
        {
         for(int j = tail; j < W; j++)
           {
            double v = g_c[j];
            if(code == MX_S_OPEN) v = g_o[j];
            if(code == MX_S_HIGH) v = g_h[j];
            if(code == MX_S_LOW) v = g_l[j];
            if(code == MX_S_BODY) v = g_c[j] - g_o[j];
            if(code == MX_S_RANGE) v = g_h[j] - g_l[j];
            MxPut(k, j, v, 1);
           }
        }
      else if(code == MX_S_EMA)
        {
         MxEwm(g_c, 0, 2.0 / (n + 1.0), g_t1);
         for(int j = tail; j < W; j++) MxPut(k, j, g_t1[j], 1);
        }
      else if(code == MX_S_SMA || code == MX_S_HIGHEST || code == MX_S_LOWEST || code == MX_S_ATRN)
        {
         for(int j = tail; j < W; j++)
           {
            if(j < n - 1) continue;
            double acc = 0;
            if(code == MX_S_HIGHEST) acc = g_h[j];
            if(code == MX_S_LOWEST) acc = g_l[j];
            for(int i = j - n + 1; i <= j; i++)
              {
               if(code == MX_S_SMA) acc += g_c[i];
               if(code == MX_S_ATRN) acc += MxTR(i);
               if(code == MX_S_HIGHEST && g_h[i] > acc) acc = g_h[i];
               if(code == MX_S_LOWEST && g_l[i] < acc) acc = g_l[i];
              }
            if(code == MX_S_SMA || code == MX_S_ATRN) acc = acc / n;
            MxPut(k, j, acc, 1);
           }
        }
      else if(code == MX_S_RSI)
        {
         // gains and losses start at bar 1 (the first difference)
         for(int j = 0; j < W; j++)
           {
            double d = (j > 0) ? g_c[j] - g_c[j - 1] : 0;
            g_t3[j] = (d > 0) ? d : 0;
            g_t4[j] = (d < 0) ? -d : 0;
           }
         MxEwm(g_t3, 1, 1.0 / n, g_t1);
         MxEwm(g_t4, 1, 1.0 / n, g_t2);
         for(int j = MxMax(tail, 1); j < W; j++)
           {
            double dn = g_t2[j];
            if(dn < 1e-12) dn = 1e-12;
            double rs = g_t1[j] / dn;
            MxPut(k, j, 100.0 - 100.0 / (1.0 + rs), 1);
           }
        }
      else if(code == MX_S_ADX)
        {
         // Wilder: smoothed TR and directional moves, then DX smoothed again
         for(int j = 0; j < W; j++)
           {
            double pdm = 0, mdm = 0;
            if(j > 0)
              {
               double up = g_h[j] - g_h[j - 1], dn = g_l[j - 1] - g_l[j];
               if(up > dn && up > 0) pdm = up;
               if(dn > up && dn > 0) mdm = dn;
              }
            g_t2[j] = MxTR(j);
            g_t3[j] = pdm;
            g_t4[j] = mdm;
           }
         double al = 1.0 / n;
         MxEwm(g_t2, 0, al, g_t1);                 // smoothed TR
         MxEwm(g_t3, 0, al, g_t2);                 // smoothed +DM (g_t2 reused)
         MxEwm(g_t4, 0, al, g_t3);                 // smoothed -DM
         for(int j = 0; j < W; j++)
           {
            double a = g_t1[j];
            if(a < 1e-12) a = 1e-12;
            double pdi = 100.0 * g_t2[j] / a, mdi = 100.0 * g_t3[j] / a;
            double s = pdi + mdi;
            if(s < 1e-9) s = 1e-9;
            g_t4[j] = 100.0 * MathAbs(pdi - mdi) / s;
           }
         MxEwm(g_t4, 0, al, g_t1);
         for(int j = tail; j < W; j++) MxPut(k, j, g_t1[j], 1);
        }
      else if(code == MX_S_MACD || code == MX_S_MACDS || code == MX_S_MACDH)
        {
         MxEwm(g_c, 0, 2.0 / (g_serA1[k] + 1.0), g_t1);
         MxEwm(g_c, 0, 2.0 / (g_serA2[k] + 1.0), g_t2);
         for(int j = 0; j < W; j++) g_t3[j] = g_t1[j] - g_t2[j];
         if(code != MX_S_MACD) MxEwm(g_t3, 0, 2.0 / (g_serA3[k] + 1.0), g_t4);
         for(int j = tail; j < W; j++)
           {
            double v = g_t3[j];
            if(code == MX_S_MACDS) v = g_t4[j];
            if(code == MX_S_MACDH) v = g_t3[j] - g_t4[j];
            MxPut(k, j, v, 1);
           }
        }
      else
        {
         for(int j = tail; j < W; j++)
           {
            if(code == MX_S_ATR0)   MxPut(k, j, g_xAtr[j], g_kAtr[j]);
            if(code == MX_S_SPREAD) MxPut(k, j, g_xSpr[j], g_kTick[j]);
            if(code == MX_S_TICKS)  MxPut(k, j, g_xTck[j], g_kTick[j]);
            if(code == MX_S_EFF)    MxPut(k, j, g_xEff[j], g_kTick[j]);
            if(code == MX_S_LVH)    MxPut(k, j, g_xLvh[j], g_kLvh[j]);
            if(code == MX_S_LVL)    MxPut(k, j, g_xLvl[j], g_kLvl[j]);
            if(code == MX_S_TREND)  MxPut(k, j, g_xTrd[j], g_kTrd[j]);
            if(code == MX_S_HOUR)   MxPut(k, j, g_xHr[j], g_kTime[j]);
            if(code == MX_S_MINUTE) MxPut(k, j, g_xMi[j], g_kTime[j]);
            if(code == MX_S_DOW)    MxPut(k, j, g_xDw[j], g_kTime[j]);
           }
        }
     }
  }

//--- run program 0 (long) or 1 (short) on the signal bar: 1 true, 0 false, -1 broken
int MxEval(int which)
  {
   double sv[MX_STACK];
   int    so[MX_STACK];
   int sp = 0;
   int a = g_progStart[which], n = g_progLen[which];
   if(n == 0) return 0;
   for(int i = a; i < a + n; i++)
     {
      int code = g_opCode[i];
      if(code == MX_OP_SER || code == MX_OP_NUM)
        {
         if(sp >= MX_STACK) return -1;
         if(code == MX_OP_NUM) { sv[sp] = g_opNum[i]; so[sp] = 1; }
         else
           {
            int j = g_W - 1 - g_opShift[i];
            if(j < 0) { sv[sp] = 0; so[sp] = 0; }
            else { sv[sp] = g_val[g_opSer[i] * g_W + j]; so[sp] = g_ok[g_opSer[i] * g_W + j]; }
           }
         sp++;
         continue;
        }
      if(code == MX_OP_NEG || code == MX_OP_NOT)
        {
         if(sp < 1) return -1;
         if(code == MX_OP_NEG) sv[sp - 1] = -sv[sp - 1];
         else { sv[sp - 1] = (sv[sp - 1] > 0) ? 0.0 : 1.0; so[sp - 1] = 1; }
         continue;
        }
      if(sp < 2) return -1;
      double x = sv[sp - 2], y = sv[sp - 1];
      int both = (so[sp - 2] != 0 && so[sp - 1] != 0) ? 1 : 0;
      double r = 0;
      int ro = 1;
      if(code == MX_OP_ADD)      { r = x + y; ro = both; }
      else if(code == MX_OP_SUB) { r = x - y; ro = both; }
      else if(code == MX_OP_MUL) { r = x * y; ro = both; }
      else if(code == MX_OP_DIV) { if(y != 0) r = x / y; ro = (both != 0 && y != 0) ? 1 : 0; }
      else if(code == MX_OP_LT)  r = (both != 0 && x <  y) ? 1.0 : 0.0;
      else if(code == MX_OP_LE)  r = (both != 0 && x <= y) ? 1.0 : 0.0;
      else if(code == MX_OP_GT)  r = (both != 0 && x >  y) ? 1.0 : 0.0;
      else if(code == MX_OP_GE)  r = (both != 0 && x >= y) ? 1.0 : 0.0;
      else if(code == MX_OP_AND) r = (x > 0 && y > 0) ? 1.0 : 0.0;
      else if(code == MX_OP_OR)  r = (x > 0 || y > 0) ? 1.0 : 0.0;
      else return -1;
      sp--;
      sv[sp - 1] = r;
      so[sp - 1] = ro;
     }
   if(sp != 1) return -1;
   return (sv[0] > 0) ? 1 : 0;
  }
// ===== ENGINE END ===================================================

//--- the rule file
string g_tag = "", g_name = "", g_longText = "", g_shortText = "";
double g_tpAtr = 1.0, g_slAtr = 1.0, g_maxSpreadAtr = 0.15;
int    g_maxBars = 30, g_sesStart = 15, g_sesEnd = 19, g_capFile = 0, g_window = 300, g_cap = 0;
bool   g_needStruct = false;

CTrade   trade;
int      hAtr = INVALID_HANDLE;
int      hEma = INVALID_HANDLE;
int      fDec = INVALID_HANDLE;
int      fTrd = INVALID_HANDLE;
int      fHb  = INVALID_HANDLE;
int      gDay = -1;
int      gTradesToday = 0;
long     gSignals = 0, gTaken = 0, gClosed = 0, gBoth = 0, gBroken = 0;

#ifdef MADEX_USE_STRUCTURE
CStructureEngine g_lev;
CStructureEngine g_str;
#endif
datetime gLastFed = 0;
datetime gCurBar  = 0;
bool     gPrimed  = false;

//--- tick accumulators for the bar now forming (as in MADEX_FeatureExport)
long     aTicks   = 0;
double   aPath    = 0.0;
double   aPrevMid = 0.0;
double   aSprSum  = 0.0;
double   aMidOpen = 0.0, aMidClose = 0.0;

//--- per-bar record of tick and engine values, for shifted reads
datetime r_time[];
double   r_spr[], r_tck[], r_eff[], r_lvh[], r_lvl[], r_trd[];
int      r_n = 0;

//+------------------------------------------------------------------+
bool ReadRuleFile(string &err)
  {
   string path = InpRuleFolder + "\\" + InpRuleFile;
   int h = FileOpen(path, FILE_READ|FILE_TXT|FILE_ANSI|FILE_SHARE_READ|FILE_COMMON);
   if(h == INVALID_HANDLE)
     {
      err = "cannot open Common\\Files\\" + path + " (error " + IntegerToString(GetLastError()) + ")";
      return false;
     }
   string keys[], vals[];
   int n = 0;
   while(!FileIsEnding(h))
     {
      string line = MxTrim(FileReadString(h));
      if(StringLen(line) == 0 || StringSubstr(line, 0, 1) == "#") continue;
      int eq = StringFind(line, "=");
      if(eq <= 0) continue;
      ArrayResize(keys, n + 1);
      ArrayResize(vals, n + 1);
      keys[n] = MxTrim(StringSubstr(line, 0, eq));
      vals[n] = MxTrim(StringSubstr(line, eq + 1));
      n++;
     }
   FileClose(h);

   string need[] = {"MADEX_RULE", "tag", "tp_atr", "sl_atr", "max_bars", "session_start", "session_end",
                    "max_spread_atr", "max_trades_day", "window", "series", "program_long", "program_short"};
   for(int i = 0; i < ArraySize(need); i++)
     {
      bool found = false;
      for(int k = 0; k < n; k++) if(keys[k] == need[i]) found = true;
      if(!found) { err = "the rule file has no '" + need[i] + "' line"; return false; }
     }
   string series = "", pl = "", ps = "";
   for(int k = 0; k < n; k++)
     {
      string key = keys[k], v = vals[k];
      if(key == "MADEX_RULE" && v != "1") { err = "rule file version " + v + " is not supported"; return false; }
      if(key == "tag") g_tag = v;
      if(key == "name") g_name = v;
      if(key == "long") g_longText = v;
      if(key == "short") g_shortText = v;
      if(key == "tp_atr") g_tpAtr = StringToDouble(v);
      if(key == "sl_atr") g_slAtr = StringToDouble(v);
      if(key == "max_bars") g_maxBars = (int)StringToInteger(v);
      if(key == "session_start") g_sesStart = (int)StringToInteger(v);
      if(key == "session_end") g_sesEnd = (int)StringToInteger(v);
      if(key == "max_spread_atr") g_maxSpreadAtr = StringToDouble(v);
      if(key == "max_trades_day") g_capFile = (int)StringToInteger(v);
      if(key == "window") g_window = (int)StringToInteger(v);
      if(key == "series") series = v;
      if(key == "program_long") pl = v;
      if(key == "program_short") ps = v;
     }
   if(StringLen(g_tag) == 0) { err = "the rule file has an empty tag"; return false; }
   if(g_tpAtr <= 0 || g_slAtr <= 0 || g_maxBars < 1) { err = "bad exit in the rule file"; return false; }
   if(g_window < 10) g_window = 10;
   if(!MxLoadSeries(series, err)) return false;
   g_maxShift = 0;
   g_nOp = 0;
   if(!MxLoadProgram(pl, 0, err)) { err = "long program: " + err; return false; }
   if(!MxLoadProgram(ps, 1, err)) { err = "short program: " + err; return false; }
   if(g_progLen[0] == 0 && g_progLen[1] == 0) { err = "the rule file has no program"; return false; }
   g_needStruct = MxUsesSeries(MX_S_LVH) || MxUsesSeries(MX_S_LVL) || MxUsesSeries(MX_S_TREND);
   return true;
  }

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
   string err = "";
   if(!ReadRuleFile(err))
     {
      Print("MADEX_RuleEA: ", err);
      Alert("MADEX_RuleEA: ", err);
      return(INIT_PARAMETERS_INCORRECT);
     }
#ifndef MADEX_USE_STRUCTURE
   if(g_needStruct)
     {
      Print("MADEX_RuleEA: this rule reads level_high, level_low or trend, which need MADEX_Structure.mqh; "
            "enable #define MADEX_USE_STRUCTURE");
      return(INIT_PARAMETERS_INCORRECT);
     }
#endif
   g_cap = (InpMaxTradesDay >= 0) ? InpMaxTradesDay : g_capFile;

   hAtr = iATR(_Symbol, PERIOD_M1, 14);                                   // the plain "atr"
   hEma = iMA(_Symbol, PERIOD_M1, 20, 0, MODE_EMA, PRICE_CLOSE);          // only for the log columns
   if(hAtr == INVALID_HANDLE || hEma == INVALID_HANDLE)
     {
      Print("Indicator handle failed, error ", GetLastError());
      return(INIT_FAILED);
     }

#ifdef MADEX_USE_STRUCTURE
   if(g_needStruct)
     {
      g_lev.Init();
      g_lev.EnableLevels(InpFractalW, InpCloseBreach, InpMaxAlive, 14);
      g_str.Init(InpPivotWindow, InpConfirmWindow, InpUseConfirm,
                 InpBosCloses, InpChochCloses, InpInternalOnChoch, _Point);
     }
#endif
   gPrimed = !g_needStruct;

   trade.SetExpertMagicNumber((ulong)InpMagic);
   trade.SetDeviationInPoints((ulong)InpDeviationPts);
   trade.SetTypeFillingBySymbol(_Symbol);

   ResetLastError();
   if(!FolderCreate(InpFolder, FILE_COMMON))
     {
      int e = GetLastError();
      if(e != 0 && e != 5019) Print("FolderCreate warning ", e);
     }
   ResetLastError();

   string pre = ((MQLInfoInteger(MQL_TESTER) != 0) ? "tester_" : "") + "fwd-" + g_tag + "_" + _Symbol;
   fDec = OpenLog(pre + "_decisions.csv",
                  "time,dir,taken,reason,slope_atr,body_atr,atr_pts,spread_pts,spread_atr,"
                  "bid,ask,req_price,fill_price,slip_pts,sl_pts,tp_pts,lots,retcode,order");
   fTrd = OpenLog(pre + "_trades.csv",
                  "position_id,dir,entry_time,entry_price,exit_time,exit_price,exit_kind,"
                  "pnl_pts,profit,commission,swap,held_secs,lots");
   if(fDec == INVALID_HANDLE || fTrd == INVALID_HANDLE)
      return(INIT_FAILED);
   if(MQLInfoInteger(MQL_TESTER) == 0)
      fHb = OpenLog(pre + "_heartbeat.csv", "time,connected,algo_on,in_session,in_position,spread_pts");

   Print("MADEX_RuleEA ", g_tag, " on ", _Symbol, ": ", g_name);
   Print("  long:  ", (StringLen(g_longText) > 0) ? g_longText : "(none)");
   Print("  short: ", (StringLen(g_shortText) > 0) ? g_shortText : "(none)");
   Print("  exit ", g_tpAtr, "/", g_slAtr, " ATR, ", g_maxBars, " bars | session ", g_sesStart, "-", g_sesEnd,
         " | spread/ATR <= ", g_maxSpreadAtr, " | cap ", (g_cap > 0) ? IntegerToString(g_cap) : "none",
         " | window ", g_window, " bars | ", g_nSer, " series, ", g_nOp, " steps");
   return(INIT_SUCCEEDED);
  }

//+------------------------------------------------------------------+
void OnDeinit(const int reason)
  {
   Print("=== RuleEA ", g_tag, ": signals ", gSignals, " | taken ", gTaken, " | closed ", gClosed,
         " | both sides at once ", gBoth, " | evaluation errors ", gBroken, " ===");
   if(fDec != INVALID_HANDLE) FileClose(fDec);
   if(fTrd != INVALID_HANDLE) FileClose(fTrd);
   if(fHb  != INVALID_HANDLE) FileClose(fHb);
   if(hAtr != INVALID_HANDLE) IndicatorRelease(hAtr);
   if(hEma != INVALID_HANDLE) IndicatorRelease(hEma);
   Comment("");
  }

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

double RoundToTick(double price)
  {
   double ts = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   if(ts <= 0) ts = _Point;
   return(NormalizeDouble(MathRound(price / ts) * ts, _Digits));
  }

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
void PrimeEngines()
  {
#ifdef MADEX_USE_STRUCTURE
   int total = Bars(_Symbol, PERIOD_M1);
   if(total < 50) return;
   int start = MathMin(total - 1, InpPrimeBars);
   for(int i = start; i >= 1; i--)
     {
      datetime t = iTime(_Symbol, PERIOD_M1, i);
      double o = iOpen(_Symbol, PERIOD_M1, i), h = iHigh(_Symbol, PERIOD_M1, i);
      double l = iLow(_Symbol, PERIOD_M1, i),  c = iClose(_Symbol, PERIOD_M1, i);
      g_lev.AddBar(t, o, h, l, c);
      g_str.AddBar(t, o, h, l, c);
     }
   gLastFed = iTime(_Symbol, PERIOD_M1, 1);
   Print("Primed ", start, " bars | levels=", g_lev.LevelCount());
#endif
   gPrimed = true;
  }

//+------------------------------------------------------------------+
//| Same order as MADEX_FeatureExport: on the first tick of a new    |
//| bar, the closed bar is recorded (with the engines' state BEFORE  |
//| that bar is fed to them, as in the export), the rule is run and  |
//| traded, and only then is the closed bar fed to the engines.      |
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
      if(gCurBar != 0)
        {
         RecordBar();
         Heartbeat();
         TimeExit();
         Evaluate(bt);
        }
      StartBar(bt, t);
     }
   Accumulate(t);
  }

void StartBar(datetime bt, const MqlTick &t)
  {
#ifdef MADEX_USE_STRUCTURE
   if(g_needStruct)
     {
      datetime t1 = iTime(_Symbol, PERIOD_M1, 1);
      if(t1 > gLastFed)
        {
         double o = iOpen(_Symbol, PERIOD_M1, 1), h = iHigh(_Symbol, PERIOD_M1, 1);
         double l = iLow(_Symbol, PERIOD_M1, 1),  c = iClose(_Symbol, PERIOD_M1, 1);
         g_lev.AddBar(t1, o, h, l, c);
         g_str.AddBar(t1, o, h, l, c);
         gLastFed = t1;
        }
     }
#endif
   gCurBar  = bt;
   aTicks   = 0;
   aPath    = 0;
   aSprSum  = 0;
   double mid = (t.bid + t.ask) / 2.0;
   aMidOpen = mid;
   aMidClose = mid;
  }

void Accumulate(const MqlTick &t)
  {
   double mid = (t.bid + t.ask) / 2.0;
   aTicks++;
   aMidClose = mid;
   if(aPrevMid > 0) aPath += MathAbs((mid - aPrevMid) / _Point);
   aPrevMid = mid;
   aSprSum += (t.ask - t.bid) / _Point;
  }

//--- store the closed bar's tick and engine values, rounded as the export writes them
void RecordBar()
  {
   if(aTicks == 0) return;
   if(r_n >= 2000)
     {
      int keep = 1000, drop = r_n - keep;
      ArrayCopy(r_time, r_time, 0, drop, keep); ArrayCopy(r_spr, r_spr, 0, drop, keep);
      ArrayCopy(r_tck, r_tck, 0, drop, keep);   ArrayCopy(r_eff, r_eff, 0, drop, keep);
      ArrayCopy(r_lvh, r_lvh, 0, drop, keep);   ArrayCopy(r_lvl, r_lvl, 0, drop, keep);
      ArrayCopy(r_trd, r_trd, 0, drop, keep);
      r_n = keep;
     }
   int i = r_n;
   ArrayResize(r_time, i + 1); ArrayResize(r_spr, i + 1); ArrayResize(r_tck, i + 1);
   ArrayResize(r_eff, i + 1);  ArrayResize(r_lvh, i + 1); ArrayResize(r_lvl, i + 1);
   ArrayResize(r_trd, i + 1);
   double net = (aMidClose - aMidOpen) / _Point;
   double eff = (aPath > 0) ? MathAbs(net) / aPath : 0.0;
   r_time[i] = iTime(_Symbol, PERIOD_M1, 1);
   r_spr[i]  = NormalizeDouble(aSprSum / aTicks, 2) * _Point;     // spread_avg, price units
   r_tck[i]  = (double)aTicks;
   r_eff[i]  = NormalizeDouble(eff, 4);
   r_lvh[i] = 0; r_lvl[i] = 0; r_trd[i] = 0;
#ifdef MADEX_USE_STRUCTURE
   if(g_needStruct)
     {
      r_lvh[i] = g_lev.ArmedHigh();
      r_lvl[i] = g_lev.ArmedLow();
      r_trd[i] = (double)g_str.Trend();
     }
#endif
   r_n = i + 1;
  }

int FindRecord(datetime t)
  {
   for(int i = r_n - 1; i >= 0; i--)
     {
      if(r_time[i] == t) return i;
      if(r_time[i] < t) return -1;
     }
   return -1;
  }

//+------------------------------------------------------------------+
void Heartbeat()
  {
   if(fHb == INVALID_HANDLE) return;
   MqlDateTime dt;
   TimeToStruct(TimeCurrent(), dt);
   int inSession = (dt.hour >= g_sesStart && dt.hour < g_sesEnd) ? 1 : 0;
   int connected = (TerminalInfoInteger(TERMINAL_CONNECTED) != 0) ? 1 : 0;
   int algoOn    = (TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) != 0 &&
                    MQLInfoInteger(MQL_TRADE_ALLOWED) != 0) ? 1 : 0;
   ulong ticket;
   int inPos     = FindPosition(ticket) ? 1 : 0;
   double spread = (SymbolInfoDouble(_Symbol, SYMBOL_ASK) - SymbolInfoDouble(_Symbol, SYMBOL_BID)) / _Point;
   FileWrite(fHb, StringFormat("%s,%d,%d,%d,%d,%.1f", TimeToString(TimeCurrent(), TIME_DATE|TIME_SECONDS),
             connected, algoOn, inSession, inPos, spread));
   FileFlush(fHb);
  }

void TimeExit()
  {
   ulong ticket;
   if(!FindPosition(ticket)) return;
   datetime opened = (datetime)PositionGetInteger(POSITION_TIME);
   if((long)(TimeCurrent() - opened) >= (long)g_maxBars * 60)
      if(!trade.PositionClose(ticket))
         Print("Time exit failed: ", trade.ResultRetcodeDescription());
  }

//+------------------------------------------------------------------+
//| Fill the engine's window, run the rule on the bar that just      |
//| closed, and trade it through the same gates as the baseline.     |
//+------------------------------------------------------------------+
void Evaluate(datetime entryBar)
  {
   int avail = Bars(_Symbol, PERIOD_M1) - 1;
   int W = MxMin(g_window, avail);
   if(W < 2) return;
   MqlRates rt[];
   ArraySetAsSeries(rt, false);
   int got = CopyRates(_Symbol, PERIOD_M1, 1, W, rt);          // oldest first; last = signal bar
   if(got < 2) return;
   W = got;
   MxSetWindow(W);
   for(int j = 0; j < W; j++)
     {
      g_o[j] = rt[j].open; g_h[j] = rt[j].high; g_l[j] = rt[j].low; g_c[j] = rt[j].close;
     }
   int nt = MxMin(g_maxShift + 1, W);
   double ab[];
   ArraySetAsSeries(ab, false);
   int na = CopyBuffer(hAtr, 0, 1, nt, ab);                     // oldest first; last = signal bar
   for(int s = 0; s < nt; s++)
     {
      int j = W - 1 - s;
      if(s < na)
        {
         double pts = NormalizeDouble(ab[na - 1 - s] / _Point, 1);  // as written in the export
         if(pts < 1.0) pts = 1.0;
         g_xAtr[j] = pts * _Point;
         g_kAtr[j] = (ab[na - 1 - s] > 0) ? 1 : 0;
        }
      int r = FindRecord(rt[j].time);
      if(r >= 0)
        {
         g_xSpr[j] = r_spr[r]; g_xTck[j] = r_tck[r]; g_xEff[j] = r_eff[r]; g_kTick[j] = 1;
         g_xLvh[j] = r_lvh[r]; g_kLvh[j] = (r_lvh[r] > 0) ? 1 : 0;
         g_xLvl[j] = r_lvl[r]; g_kLvl[j] = (r_lvl[r] > 0) ? 1 : 0;
         g_xTrd[j] = r_trd[r]; g_kTrd[j] = g_needStruct ? 1 : 0;
        }
      datetime et = (j < W - 1) ? rt[j + 1].time : entryBar;    // hour/minute/dow are the entry bar's
      MqlDateTime d;
      TimeToStruct(et, d);
      g_xHr[j] = d.hour; g_xMi[j] = d.min; g_xDw[j] = (d.day_of_week == 0) ? 7 : d.day_of_week;
      g_kTime[j] = 1;
     }
   MxCompute();
   int lg = MxEval(0), sh = MxEval(1);
   if(lg < 0 || sh < 0) { gBroken++; if(gBroken == 1) Print("Evaluation error: the program is broken"); return; }
   if(lg == 1 && sh == 1) { gBoth++; return; }              // contradictory bar: skipped, as in the backtest
   int dir = (lg == 1) ? 1 : ((sh == 1) ? -1 : 0);
   if(dir == 0) return;
   gSignals++;

   // log columns kept from the baseline, for comparison
   double ema[];
   double slopeA = 0, bodyA = 0;
   double atr = g_kAtr[W - 1] ? g_xAtr[W - 1] : 0;
   if(atr <= 0) return;
   if(CopyBuffer(hEma, 0, 1, 3, ema) == 3) slopeA = (ema[2] - ema[0]) / atr;
   bodyA = (rt[W - 1].close - rt[W - 1].open) / atr;

   MqlDateTime dt;
   TimeToStruct(TimeCurrent(), dt);
   if(dt.day_of_year != gDay) { gDay = dt.day_of_year; gTradesToday = 0; }

   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double spread = ask - bid;
   double spreadA = spread / atr;
   double slD = g_slAtr * atr, tpD = g_tpAtr * atr;
   double stopsLvl = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * _Point;

   string reason = "";
   ulong  ticket;
   if(dt.hour < g_sesStart || dt.hour >= g_sesEnd)            reason = "out_of_session";
   else if(spreadA > g_maxSpreadAtr)                          reason = "spread_gate";
   else if(FindPosition(ticket))                              reason = "in_position";
   else if(g_cap > 0 && gTradesToday >= g_cap)                reason = "max_trades";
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
      bool ok;
      string cmt = "MDX " + g_tag;
      if(dir > 0)
        {
         req = ask;
         ok  = trade.Buy(lots, _Symbol, 0.0, RoundToTick(ask - slD), RoundToTick(ask + tpD), cmt);
        }
      else
        {
         req = bid;
         ok  = trade.Sell(lots, _Symbol, 0.0, RoundToTick(bid + slD), RoundToTick(bid - tpD), cmt);
        }
      rc    = trade.ResultRetcode();
      order = trade.ResultOrder();
      fill  = trade.ResultPrice();
      if(ok && (rc == TRADE_RETCODE_DONE || rc == TRADE_RETCODE_PLACED))
        {
         taken = 1;
         gTaken++;
         gTradesToday++;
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

   Comment(StringFormat("MADEX rule %s | signals %I64d | taken %I64d | closed %I64d | today %d/%s",
                        g_tag, gSignals, gTaken, gClosed, gTradesToday,
                        (g_cap > 0) ? IntegerToString(g_cap) : "no cap"));
  }

//+------------------------------------------------------------------+
//| Every closed trade, as in MADEX_BaselineEA.                      |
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
      if(HistoryDealGetInteger(d, DEAL_MAGIC) != InpMagic) return;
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
      kind, pnlPts, profit + comm + swap, comm, swap, (int)(exitTime - entryTime), lots));
   FileFlush(fTrd);
   gClosed++;
  }
//+------------------------------------------------------------------+
