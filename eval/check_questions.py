"""Check that every evidence string sits on the page named in expected_pages.
Usage (from the Documind folder):
  python eval/check_questions.py eval/questions.json "C:\\path\\lab_manual.pdf"
  python eval/check_questions.py eval/questions_yolo.json "C:\\path\\yolo.pdf"
No model, no keys. It only reads the PDF."""
import json, re, sys
from pypdf import PdfReader

def norm(s):
    return re.sub(r"\s+", "", s).lower()

qfile, pdf = sys.argv[1], sys.argv[2]
data = json.load(open(qfile, encoding="utf-8"))
pages = {i: norm(p.extract_text() or "") for i, p in enumerate(PdfReader(pdf).pages, 1)}
bad = 0
for q in data["questions"]:
    if not q["answerable"]:
        continue
    joined = "".join(pages.get(p, "") for p in q["expected_pages"])
    miss = [e for e in q["evidence"] if norm(e) not in joined]
    if miss:
        bad += 1
        where = [p for p, t in pages.items() if all(norm(e) in t for e in miss)]
        print(f'{q["id"]} pages {q["expected_pages"]}: NOT FOUND {miss}  (found whole on pages {where})')
print("pages in pdf:", len(pages))
print("questions with a problem:", bad)
