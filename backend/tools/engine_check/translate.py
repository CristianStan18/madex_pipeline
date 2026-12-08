"""Cut the ENGINE section out of the EA and turn its MQL5 arrays into std::vector."""
import re, sys
src = open(sys.argv[1]).read()
eng = src.split("// ===== ENGINE BEGIN", 1)[1].split("// ===== ENGINE END", 1)[0]
eng = eng.split("\n", 1)[1]
T = {"double": "double", "int": "int", "string": "string"}
# dynamic array declarations: "double g_o[];"  "string items[];"
eng = re.sub(r"\b(double|int|string)(\s+)(\w+)\[\];", lambda m: f"std::vector<{m.group(1)}>{m.group(2)}{m.group(3)};", eng)
# array parameters: "const double &src[]", "double &dst[]"
eng = re.sub(r"\b(const\s+)?(double|int|string)\s*&(\w+)\[\]", lambda m: f"{m.group(1) or ''}std::vector<{m.group(2)}> &{m.group(3)}", eng)
left = re.findall(r"\w+\s*\[\]", eng)
if left: sys.exit(f"untranslated arrays: {left}")
open(sys.argv[2], "w").write('#include "shim.h"\n' + eng)
