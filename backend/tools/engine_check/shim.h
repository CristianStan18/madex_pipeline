#include <string>
#include <vector>
#include <cmath>
#include <cstdio>
#include <cstdlib>
using string = std::string;
template<class T> int ArrayResize(std::vector<T>& a, int n){ a.resize(n); return n; }
template<class T> int ArraySize(const std::vector<T>& a){ return (int)a.size(); }
inline int StringLen(const string& s){ return (int)s.size(); }
inline int StringFind(const string& s, const string& t){ auto p = s.find(t); return p == string::npos ? -1 : (int)p; }
inline string StringSubstr(const string& s, int st, int len = -1){ if(st >= (int)s.size()) return ""; return len < 0 ? s.substr(st) : s.substr(st, len); }
inline int StringSplit(const string& s, char sep, std::vector<string>& out){
  out.clear(); if(s.empty()) return 0; size_t st = 0;
  while(true){ size_t p = s.find(sep, st); out.push_back(s.substr(st, p == string::npos ? string::npos : p - st)); if(p == string::npos) break; st = p + 1; }
  return (int)out.size(); }
inline int StringTrimLeft(string& s){ size_t i = s.find_first_not_of(" \t\r\n"); s = (i == string::npos) ? "" : s.substr(i); return 0; }
inline int StringTrimRight(string& s){ size_t i = s.find_last_not_of(" \t\r\n"); s = (i == string::npos) ? "" : s.substr(0, i + 1); return 0; }
inline double StringToDouble(const string& s){ return strtod(s.c_str(), nullptr); }
inline long long StringToInteger(const string& s){ return atoll(s.c_str()); }
inline double MathAbs(double x){ return fabs(x); }
