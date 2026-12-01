import sys, time, hashlib
sys.path.insert(0, '.')
from device_search.store import Store
from device_search.vectors import VectorStore, SHARD_DOCS
from device_search.semantic import Semantic
from device_search.config import DB_PATH, INDEX_DIR
from device_search.crawl import FileDoc

s = Store(DB_PATH)
rows = s.conn.execute(
    "SELECT id, path, lang, n_lines, text, mtime FROM documents "
    "WHERE is_dir=0 AND ext='.pdf' AND text IS NOT NULL AND length(text) > 0").fetchall()
print(f"  PDFs with text: {len(rows):,}", flush=True)
vs = VectorStore(INDEX_DIR, dim=384)
done = set(vs.man.done_doc_ids)
rows = [r for r in rows if r[0] not in done]
print(f"  not yet embedded: {len(rows):,}", flush=True)
if not rows:
    raise SystemExit(0)
sem = Semantic()
t0 = time.time()
docs, ids = [], []
for r in rows:
    docs.append(FileDoc(r[1], r[5] or 0.0, len(r[4] or ""), r[2] or "", r[4] or "", r[3] or 0))
    ids.append(r[0])
sem.build(iter(docs))
vecs = sem.vectors
print(f"  embedded {vecs.shape[0]:,} chunks in {time.time()-t0:.0f}s", flush=True)
per_chunk = []
for doc_id, d in zip(ids, docs):
    per_chunk.extend([doc_id] * len(sem.chunk(d.text)))
per_chunk = per_chunk[:vecs.shape[0]]
fps = [hashlib.sha1((r[4] or "").encode("utf-8", "replace")).hexdigest()[:16] for r in rows]
vs.add_shard(ids, per_chunk, vecs, seconds=time.time()-t0, fingerprints=fps)
print(f"  shard written; total embedded now {len(vs.man.done_doc_ids):,}", flush=True)
