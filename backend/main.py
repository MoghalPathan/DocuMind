import json
import os
import shutil
import time
from collections import Counter
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from pydantic import BaseModel
from qdrant_client import QdrantClient, models
import auth
import shares
import reset
import account
import summary
import weblink
from answer import answer_full, page_key, style_note
from stream import answer_stream
from chitchat import small_talk
from sections import tag_chunks
from ingest import load_file, split_docs, is_supported
from scope import SHARED, visible_filter
from store import store_chunks, COLLECTION

from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse


app = FastAPI(title="DocuMind")
client = QdrantClient(url=os.getenv("QDRANT_URL", "http://localhost:6333"))
app.include_router(reset.router)
app.include_router(account.router)
app.include_router(summary.router)



class Question(BaseModel):
    question: str
    model: str | None = None
    doc: str | None = None
    history: list[dict] | None = None  # earlier messages: {"role", "text"}
    regen: str | None = None  # "detailed", "shorter" or "different"
    style: dict | None = None  # reader choices: length, tone, lists, custom


class ShareBody(BaseModel):
    id: str | None = None
    title: str = ""
    messages: list[dict]

class Feedback(BaseModel):
    question: str
    answer: str
    rating: str  # "up" or "down"
    doc: str | None = None
    model: str | None = None


def remove_old(source):
    #delete chunks of this file if it was uploaded before
    if client.collection_exists(COLLECTION):
        client.delete(
            collection_name=COLLECTION,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="metadata.source",
                            match=models.MatchValue(value=source),
                        )
                    ]
                )
            )
        )    


def has_chunks(owner):
    if not client.collection_exists(COLLECTION):
        return False
    return client.count(COLLECTION, count_filter=visible_filter(owner), exact=True).count > 0


def own_sources(uid):
    """Distinct file paths this user uploaded (shared sample documents are not included)."""
    seen, offset = set(), None
    if not client.collection_exists(COLLECTION):
        return seen
    flt = models.Filter(
        must=[models.FieldCondition(key="metadata.owner", match=models.MatchValue(value=uid))]
    )
    while True:
        points, offset = client.scroll(
            COLLECTION, limit=500, offset=offset, scroll_filter=flt, with_payload=True, with_vectors=False
        )
        for p in points:
            seen.add((p.payload or {}).get("metadata", {}).get("source"))
        if offset is None:
            break
    return seen


@app.post("/auth/signup")
def signup(body: auth.Credentials, request: Request):
    return auth.signup(body, request)


@app.post("/auth/login")
def login(body: auth.Credentials, request: Request):
    return auth.login(body, request)


@app.post("/auth/demo")
def demo(request: Request):
    return auth.demo(request)


@app.get("/auth/me")
def me(user=Depends(auth.current_user)):
    return {"id": user["id"], "email": user["email"], "guest": user["guest"], "limits": auth.user_limits(user)}


def _used(key, seconds):
    q = getattr(auth, "_hits", {}).get(key)
    if not q:
        return 0
    now = time.time()
    return sum(1 for t in q if t > now - seconds)


@app.get("/usage")
def usage(user=Depends(auth.current_user)):
    lim = auth.user_limits(user)
    return {
        "questions": {"used": min(_used(("q", user["id"]), 3600), lim["questions"]), "limit": lim["questions"]},
        "uploads": {"used": min(_used(("u", user["id"]), 86400), lim["uploads"]), "limit": lim["uploads"]},
    }


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/ingest")
def ingest(file: UploadFile = File(...), user=Depends(auth.current_user)):
    uid = user["id"]
    name = os.path.basename(file.filename or "")
    if not is_supported(name):
        raise HTTPException(
            status_code=400,
            detail="This file type is not supported. Try PDF, Word, PowerPoint, text, HTML, EPUB, email, JSON or XML.",
        )
    path = f"data/{uid}/{name}"
    mine = own_sources(uid)
    if path not in mine and len(mine) >= auth.user_limits(user)["docs"]:
        raise HTTPException(
            status_code=403,
            detail=f"Document limit reached ({auth.user_limits(user)['docs']}). Delete one first.",
        )
    auth.limit_upload(user)
    os.makedirs(f"data/{uid}", exist_ok=True)
    part = path + ".part"  # read from a temporary copy so a bad upload never replaces a good file
    with open(part, "wb") as f:
        shutil.copyfileobj(file.file, f)
    if os.path.getsize(part) > auth.MAX_PDF_MB * 1024 * 1024:
        os.remove(part)
        raise HTTPException(status_code=413, detail=f"File is too large (max {auth.MAX_PDF_MB} MB).")
    try:
        pages = load_file(part, name)
    except Exception:
        os.remove(part)
        raise HTTPException(status_code=400, detail="This file could not be read. Is it a valid file?")
    if len(pages) > auth.MAX_PAGES:
        os.remove(part)
        raise HTTPException(status_code=413, detail=f"File is too long (max {auth.MAX_PAGES} pages or parts).")
    if sum(len(p.page_content.strip()) for p in pages) < 50:
        os.remove(part)
        raise HTTPException(
            status_code=422,
            detail=(
                "No readable text found. This PDF looks like scanned images. Please upload a PDF with selectable text."
                if name.lower().endswith(".pdf")
                else "No readable text found in this file."
            ),
        )
    for p in pages:
        p.metadata["source"] = path
        p.metadata["owner"] = uid
    os.replace(part, path)
    chunks = tag_chunks(split_docs(pages))
    remove_old(path)
    store_chunks(chunks)
    return {"file": name, "chunks": len(chunks)}

class LinkBody(BaseModel):
    url: str


@app.post("/ingest-url")
def ingest_url(body: LinkBody, user=Depends(auth.current_user)):
    uid = user["id"]
    auth.hit(("link", uid), 10, 3600, "Too many links. Please wait a while and try again.")
    try:
        name, pages = weblink.read_link(body.url)
    except weblink.LinkError as e:
        raise HTTPException(status_code=400, detail=str(e))
    path = f"data/{uid}/{name}"
    mine = own_sources(uid)
    if path not in mine and len(mine) >= auth.user_limits(user)["docs"]:
        raise HTTPException(
            status_code=403,
            detail=f"Document limit reached ({auth.user_limits(user)['docs']}). Delete one first.",
        )
    auth.limit_upload(user)
    if len(pages) > auth.MAX_PAGES:
        raise HTTPException(status_code=413, detail=f"That page is too long (max {auth.MAX_PAGES} parts).")
    if sum(len(p.page_content.strip()) for p in pages) < 50:
        raise HTTPException(
            status_code=422,
            detail="No readable text found on that page. It may need JavaScript or a login.",
        )
    for p in pages:
        p.metadata["source"] = path
        p.metadata["owner"] = uid
    chunks = tag_chunks(split_docs(pages))
    remove_old(path)
    store_chunks(chunks)
    return {"file": name, "chunks": len(chunks)}


CACHE_FILE = "data/answer_cache.json"
_cache = None


def _load_cache():
    global _cache
    if _cache is None:
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                _cache = json.load(f)
        except Exception:
            _cache = {}
    return _cache


def _save_cache():
    try:
        os.makedirs("data", exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(_cache, f)
    except Exception:
        pass


def _cache_key(question, doc, model=None):
    q = " ".join(question.lower().split()).rstrip("?. ")
    return q + "|" + (os.path.basename(doc) if doc else "") + "|" + (model or "")



@app.post("/query")
def query(body: Question, user=Depends(auth.current_user)):
    uid = user["id"]
    auth.limit_question(user)
    if not small_talk(body.question) and not has_chunks(uid):
        return {
            "answer": "No documents yet. Use Attach file to upload one, then ask your question.",
            "sources": [],
            "pages": [],
            "kind": "chat",
        }
    # cache only plain questions from users who have no uploads (they only see the shared documents)
    plain = not body.history and not body.regen and not style_note(body.style) and not small_talk(body.question) and not own_sources(uid)
    key = _cache_key(body.question, body.doc, body.model)
    if plain:
        saved = _load_cache().get(key)
        if saved:
            return {**saved, "cached": True}
    auth.hit(
        ("global",),
        int(os.getenv("DAILY_CAP", "120")),
        86400,
        "DocuMind has reached its free daily limit. Please try again tomorrow. The example questions still work.",
    )
    text, cites, kind, asked, used = answer_full(
        body.question,
        model=body.model,
        doc=body.doc,
        history=(body.history or [])[-6:],
        regen=body.regen,
        owner=uid,
        style=body.style,
    )
    pages = sorted({c["page"] for c in cites}, key=page_key)
    result = {
        "answer": text,
        "sources": cites,
        "pages": pages,
        "kind": kind,
        "asked": asked,
        "model_used": used,
    }
    if plain and kind in ("answer", "no_answer") and len(_load_cache()) < 500:
        _cache[key] = result
        _save_cache()
    return result


@app.post("/query/stream")
def query_stream(body: Question, user=Depends(auth.current_user)):
    uid = user["id"]
    auth.limit_question(user)

    def one(result):
        return StreamingResponse(iter([json.dumps(result) + "\n"]), media_type="application/x-ndjson")

    if not small_talk(body.question) and not has_chunks(uid):
        return one({
            "t": "done",
            "answer": "No documents yet. Use Attach file to upload one, then ask your question.",
            "sources": [],
            "pages": [],
            "kind": "chat",
        })
    plain = not body.history and not body.regen and not style_note(body.style) and not small_talk(body.question) and not own_sources(uid)
    key = _cache_key(body.question, body.doc, body.model)
    if plain:
        saved = _load_cache().get(key)
        if saved:
            return one({"t": "done", **saved, "cached": True})
    auth.hit(
        ("global",),
        int(os.getenv("DAILY_CAP", "120")),
        86400,
        "DocuMind has reached its free daily limit. Please try again tomorrow. The example questions still work.",
    )

    def events():
        try:
            for ev in answer_stream(
                body.question,
                model=body.model,
                doc=body.doc,
                history=(body.history or [])[-6:],
                regen=body.regen,
                owner=uid,
                style=body.style,
            ):
                if ev["t"] == "done" and plain and ev["kind"] in ("answer", "no_answer") and len(_load_cache()) < 500:
                    _load_cache()[key] = {k: v for k, v in ev.items() if k != "t"}
                    _save_cache()
                yield json.dumps(ev) + "\n"
        except Exception:
            yield json.dumps({"t": "error", "text": "Something went wrong. Please try again."}) + "\n"

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/feedback")
def feedback(body: Feedback, user=Depends(auth.current_user)):
    os.makedirs("data", exist_ok=True)
    row = body.model_dump()
    row["user"] = user["id"]
    row["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(os.path.join("data", "feedback.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {"saved": True}


@app.post("/share")
def share_create(body: ShareBody, user=Depends(auth.current_user)):
    return shares.create(user, body.id, body.title, body.messages)


@app.get("/share/{sid}")
def share_get(sid: str, request: Request):
    auth.hit(("sv", auth.client_ip(request)), 60, 60, "Too many requests. Please wait a minute.")
    return shares.read(sid)


@app.delete("/share/{sid}")
def share_delete(sid: str, user=Depends(auth.current_user)):
    return shares.remove(user, sid)



@app.get("/files/{name}")
def get_file(name: str, user=Depends(auth.file_user)):
    safe = os.path.basename(name)
    if not safe.lower().endswith(".pdf"):
        raise HTTPException(status_code=404, detail="File not found")
    for path in (f"data/{user['id']}/{safe}", f"data/{safe}"):  # own file first, then shared samples
        if os.path.isfile(path):
            return FileResponse(path, media_type="application/pdf")
    raise HTTPException(status_code=404, detail="File not found")


@app.delete("/documents/{name}")
def delete_document(name: str, user=Depends(auth.current_user)):
    safe = os.path.basename(name)
    path = f"data/{user['id']}/{safe}"
    if path not in own_sources(user["id"]):
        raise HTTPException(status_code=403, detail="Sample documents cannot be deleted.")
    remove_old(path)
    if os.path.isfile(path):
        os.remove(path)
    return {"deleted": safe}


@app.get("/documents")
def documents(user=Depends(auth.current_user)):
    if not client.collection_exists(COLLECTION):
        return []
    counts, shared = Counter(), {}
    offset = None
    while True:
        points, offset = client.scroll(
            COLLECTION,
            limit=500,
            offset=offset,
            scroll_filter=visible_filter(user["id"]),
            with_payload=True,
            with_vectors=False,
        )
        for p in points:
            meta = (p.payload or {}).get("metadata", {})
            n = meta.get("source", "unknown").replace("\\", "/").split("/")[-1]
            counts[n] += 1
            shared[n] = meta.get("owner") == SHARED
        if offset is None:
            break
    return [
        {"name": n, "chunks": c, "status": "ready", "shared": shared[n]} for n, c in counts.items()
    ]


DIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web", "dist")

if os.path.isdir(DIST):
    app.mount("/assets", StaticFiles(directory=os.path.join(DIST, "assets")), name="assets")

    @app.get("/")
    def index():
        return FileResponse(os.path.join(DIST, "index.html"))

    
    @app.get("/s/{sid}")
    def shared_page(sid: str):
        return FileResponse(os.path.join(DIST, "index.html"))

    
    def _spa():
        return FileResponse(os.path.join(DIST, "index.html"))

    for _p in ("features", "how-it-works", "results", "pricing", "about", "contact", "login", "signup", "reset", "privacy", "terms", "changelog", "settings"):
        app.add_api_route("/" + _p, _spa, methods=["GET"], include_in_schema=False)

    for _f in ("favicon.svg", "og.png", "robots.txt", "sitemap.xml"):
        def _file(_f=_f):
            return FileResponse(os.path.join(DIST, _f))
        app.add_api_route("/" + _f, _file, methods=["GET"], include_in_schema=False)  

    def _not_found(full_path: str):
        return FileResponse(os.path.join(DIST, "index.html"), status_code=404)

    app.add_api_route("/{full_path:path}", _not_found, methods=["GET"], include_in_schema=False)      
