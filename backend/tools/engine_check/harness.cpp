// Replays bars through the EA engine exactly as MADEX_RuleEA's Evaluate() fills it.
#include "engine.h"
#include <fstream>
#include <sstream>
#include <iostream>
int main(int argc, char** argv){
  // rule file
  std::ifstream rf(argv[1]); std::string line, series, pl, ps; int window = 300;
  while(std::getline(rf, line)){
    if(line.empty() || line[0] == '#') continue;
    auto eq = line.find('='); if(eq == string::npos) continue;
    string k = line.substr(0, eq), v = line.substr(eq + 1);
    if(k == "series") series = v;
    if(k == "program_long") pl = v;
    if(k == "program_short") ps = v;
    if(k == "window") window = atoi(v.c_str());
  }
  string err;
  if(!MxLoadSeries(series, err)) { std::cerr << err << "\n"; return 1; }
  g_maxShift = 0; g_nOp = 0;
  if(!MxLoadProgram(pl, 0, err) || !MxLoadProgram(ps, 1, err)) { std::cerr << err << "\n"; return 1; }
  // bars: o h l c atr spr ticks eff lvh lvl trend hour minute dow  (entry-bar fields; nan on the last row)
  std::ifstream bf(argv[2]); std::vector<std::vector<double>> B;
  while(std::getline(bf, line)){ std::stringstream ss(line); std::vector<double> r; string x;
    while(std::getline(ss, x, ',')) r.push_back(strtod(x.c_str(), nullptr));
    B.push_back(r); }
  int N = (int)B.size();
  for(int i = 0; i < N - 1; i++){
    int W = MxMin(window, i + 1);
    MxSetWindow(W);
    int base = i - W + 1;
    for(int j = 0; j < W; j++){ auto& r = B[base + j]; g_o[j] = r[0]; g_h[j] = r[1]; g_l[j] = r[2]; g_c[j] = r[3]; }
    int nt = MxMin(g_maxShift + 1, W);
    for(int s = 0; s < nt; s++){
      int j = W - 1 - s; auto& r = B[base + j];
      g_xAtr[j] = r[4]; g_kAtr[j] = 1;
      g_xSpr[j] = r[5]; g_xTck[j] = r[6]; g_xEff[j] = r[7]; g_kTick[j] = 1;
      g_xLvh[j] = r[8]; g_kLvh[j] = r[8] > 0; g_xLvl[j] = r[9]; g_kLvl[j] = r[9] > 0;
      g_xTrd[j] = r[10]; g_kTrd[j] = 1;
      g_xHr[j] = r[11]; g_xMi[j] = r[12]; g_xDw[j] = r[13]; g_kTime[j] = 1;
    }
    MxCompute();
    int lg = MxEval(0), sh = MxEval(1);
    printf("%d%d\n", lg < 0 ? 9 : lg, sh < 0 ? 9 : sh);
  }
}
