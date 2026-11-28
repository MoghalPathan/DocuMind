"""Makes the public copies of the result files: the same rows, without the retrieved passages ("contexts").

The two research papers are licensed CC BY-NC-ND 4.0, so their text is not republished here.
Usage (from the project folder):  python eval/make_public_results.py
Reads  eval/results_<doc>_groq.json  and writes  eval/public/results_<doc>_groq.json
"""
import json
from pathlib import Path

EVAL = Path(__file__).resolve().parent
OUT = EVAL / "public"
OUT.mkdir(exist_ok=True)

for name in ("lab", "yolo", "uav"):
    src = EVAL / f"results_{name}_groq.json"
    if not src.exists():
        print("skipped (not found):", src.name)
        continue
    rows = json.loads(src.read_text(encoding="utf-8"))
    for r in rows:
        r.pop("contexts", None)
    (OUT / src.name).write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
    print("written:", OUT / src.name, "|", len(rows), "rows")
