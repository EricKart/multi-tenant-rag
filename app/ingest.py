import csv
import hashlib
import io
import json
import re
from collections import Counter
from pathlib import PurePath

from .config import settings
from .db import audit
from .models import embed_documents

TOKEN = re.compile(r"[a-z0-9]+")
STOP = set("a an and are as at be by for from has have in is it its of on or that the this to was were will with what which who how when where why do does did".split())


def terms(text):
    return [t for t in TOKEN.findall(text.lower()) if t not in STOP]


def _pdf(b):
    from pypdf import PdfReader
    return "\n\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(b)).pages)


def _docx(b):
    from docx import Document
    d = Document(io.BytesIO(b))
    out = [("# " if p.style.name.startswith("Heading") else "") + p.text for p in d.paragraphs]
    out += [" | ".join(c.text for c in r.cells) for t in d.tables for r in t.rows]
    return "\n\n".join(out)


def _html(b):
    from bs4 import BeautifulSoup
    s = BeautifulSoup(b, "html.parser")
    for t in s(["script", "style", "noscript", "template"]):
        t.decompose()
    for h in s(["h1", "h2", "h3"]):
        h.insert_before("\n\n# ")
    return s.get_text(" ")


def _csv(b):
    rows = list(csv.DictReader(io.StringIO(_text(b))))
    return "\n\n".join("; ".join(f"{k}: {v}" for k, v in r.items()) for r in rows)


def _text(b):
    return b.decode("utf-8", errors="replace")


# Add a format by adding an entry here.
PARSERS = {".pdf": _pdf, ".docx": _docx, ".txt": _text, ".md": _text, ".html": _html, ".htm": _html, ".csv": _csv}


def parse(filename, data):
    ext = PurePath(filename).suffix.lower()
    if ext not in PARSERS:
        raise ValueError(f"unsupported file type {ext or '(none)'}")
    text = PARSERS[ext](data).replace("\x00", "").strip()
    if not text:
        raise ValueError("no extractable text (scanned files need OCR, which is not enabled)")
    return text


def _pack(units, size, overlap):
    out, cur = [], []
    for u in units:
        w = u.split()
        while len(w) > size:                      # a single oversized unit
            if cur:
                out.append(cur); cur = []
            out.append(w[:size]); w = w[size - overlap:]
        if cur and len(cur) + len(w) > size:
            out.append(cur); cur = cur[-overlap:] if overlap else []
            if len(cur) + len(w) > size:
                cur = []
        cur = cur + w
    if cur:
        out.append(cur)
    return [" ".join(c) for c in out]


def chunk(text, strategy=None, size=None, overlap=None):
    strategy, size = strategy or settings.chunker, size or settings.chunk_words
    overlap = settings.chunk_overlap if overlap is None else overlap
    if strategy == "fixed":
        return _pack([" ".join(text.split())], size, overlap)
    if strategy == "sentence":
        return _pack(re.split(r"(?<=[.!?])\s+|\n{2,}", text), size, overlap)
    if strategy == "heading":
        out = []
        for sec in re.split(r"\n(?=#{1,6} )", text):
            head = sec.split("\n", 1)[0].lstrip("# ").strip() if sec.startswith("#") else ""
            parts = _pack(re.split(r"(?<=[.!?])\s+|\n{2,}", sec), size, overlap)
            out += [p if i == 0 or not head else f"{head}: {p}" for i, p in enumerate(parts)]
        return out
    raise ValueError(f"unknown chunker {strategy}")


def store(c, ctx, *, title, filename, data, visibility="tenant", tags=(), document_id=None):
    """Create a document, or add a version to one the caller can already see."""
    text = parse(filename, data)
    pieces = [p for p in chunk(text) if p.strip()]
    vecs = embed_documents(pieces)
    if document_id:
        row = c.execute("UPDATE documents SET current_version=current_version+1 WHERE id=%s RETURNING current_version", (document_id,)).fetchone()
        if not row:
            raise LookupError("document not found")
        version = row["current_version"]
        c.execute("DELETE FROM chunks WHERE document_id=%s", (document_id,))
    else:
        version = 1
        document_id = c.execute(
            "INSERT INTO documents (tenant_id,owner_id,title,visibility,tags) VALUES (%s,%s,%s,%s,%s) RETURNING id",
            (ctx.tenant_id, ctx.user_id, title, visibility, list(tags))).fetchone()["id"]
    c.execute("INSERT INTO document_versions (tenant_id,document_id,version,filename,sha256,metadata) VALUES (%s,%s,%s,%s,%s,%s)",
              (ctx.tenant_id, document_id, version, filename, hashlib.sha256(data).hexdigest(),
               json.dumps({"characters": len(text), "chunks": len(pieces), "chunker": settings.chunker})))
    ids = []
    for i, (p, v) in enumerate(zip(pieces, vecs)):
        tf = Counter(terms(p))
        cid = c.execute("INSERT INTO chunks (tenant_id,document_id,version,ordinal,content,n_terms,embedding) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                        (ctx.tenant_id, document_id, version, i, p, sum(tf.values()), v)).fetchone()["id"]
        ids.append(cid)
        if tf:
            c.execute("INSERT INTO postings SELECT %s, t, %s, n FROM unnest(%s::text[], %s::int[]) AS x(t,n)",
                      (ctx.tenant_id, cid, list(tf), list(tf.values())))
    audit(c, ctx, "document.ingest", document_id=document_id, version=version, chunks=len(pieces))
    return document_id, version, ids, vecs
