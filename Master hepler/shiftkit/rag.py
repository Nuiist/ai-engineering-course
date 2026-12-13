from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path

from .textutil import norm_code, norm_text

_TOKEN = re.compile(r"[a-zа-я0-9]+(?:[-.][a-zа-я0-9]+)*")
_STOP = {"и", "в", "на", "по", "с", "со", "для", "что", "как", "это", "не", "из", "к", "от", "до", "за",
         "у", "о", "об", "а", "но", "или", "при", "же", "ли", "бы", "его", "ее", "их", "все", "уже"}


class CorpusError(Exception):
    pass


def _stem(w: str) -> str:
    return w[:5] if w.isalpha() and len(w) > 5 else w


def tokens(text: str) -> list[str]:
    out: list[str] = []
    for m in _TOKEN.findall(norm_text(text)):
        parts = re.split(r"[-.]", m)
        if len(parts) > 1:
            out.append(m)  # целиком: «нм-205», «кт-500.2»
        for p in parts:
            if p and p not in _STOP and (len(p) >= 2 or p.isdigit()):
                out.append(_stem(p))
    return out


def _split(text: str, limit: int = 1000) -> list[str]:
    text = text.strip()
    if len(text) <= limit + 200:
        return [text] if text else []
    parts, cur = [], ""
    for para in re.split(r"\n\s*\n", text):
        if cur and len(cur) + len(para) > limit:
            parts.append(cur.strip())
            cur = para
        else:
            cur = f"{cur}\n\n{para}" if cur else para
    if cur.strip():
        parts.append(cur.strip())
    return parts


class CorpusIndex:
    def __init__(self, chunks: list[dict], fingerprint: str, files: int) -> None:
        self.chunks, self.fingerprint, self.files = chunks, fingerprint, files
        self._tf = [Counter(tokens(f"{c['title']} {c['section']} {' '.join(c['equipment'])} {c['text']}")) for c in chunks]
        self._len = [sum(tf.values()) for tf in self._tf]
        self._avg = (sum(self._len) / len(self._len)) if self._len else 1.0
        df: Counter = Counter()
        for tf in self._tf:
            df.update(tf.keys())
        n = len(chunks)
        self._idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    @classmethod
    def build(cls, corpus_dir: Path, root: Path | None = None) -> "CorpusIndex":
        corpus_dir = Path(corpus_dir)
        if not corpus_dir.exists():
            raise CorpusError(f"Папка корпуса не найдена: {corpus_dir}")
        chunks: list[dict] = []
        sha = hashlib.sha256()
        files = sorted(p for p in corpus_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".json", ".md", ".txt"))
        for path in files:
            raw = path.read_bytes()
            sha.update(path.name.encode("utf-8") + hashlib.sha256(raw).digest())
            rel = str(path.relative_to(root)) if root and root in path.parents else str(path)
            rel = rel.replace("\\", "/")
            try:
                if path.suffix.lower() == ".json":
                    doc = json.loads(raw.decode("utf-8"))
                    records = doc.get("records") or ([{"text": doc["text"], "section": doc.get("title")}] if doc.get("text") else [])
                else:
                    doc = {"title": path.stem, "type": "документ", "equipment": []}
                    records = [{"text": raw.decode("utf-8"), "section": path.stem}]
            except (ValueError, UnicodeDecodeError, AttributeError):
                continue
            for rec in records:
                for i, piece in enumerate(_split(str(rec.get("text", "")))):
                    chunks.append({
                        "doc_id": doc.get("doc_id", path.stem), "title": str(doc.get("title", path.stem)),
                        "type": str(doc.get("type", "")), "equipment": list(doc.get("equipment") or []),
                        "section": str(rec.get("section") or ""), "page": rec.get("page"),
                        "path": rel, "source_file": doc.get("source_file", ""),
                        "chunk": i, "text": piece})
        if not chunks:
            raise CorpusError(f"В корпусе нет читаемых документов: {corpus_dir}. Скопируйте data/corpus из комплекта курса.")
        return cls(chunks, sha.hexdigest()[:16], len(files))

    def search(self, query: str, equipment_id: str | None = None, doc_type: str | None = None,
               top_k: int = 4, rel_min: float = 0.4) -> dict:
        q = [t for t in tokens(query)]
        k1, b = 1.5, 0.75
        scored: list[tuple[float, int]] = []
        for i, tf in enumerate(self._tf):
            c = self.chunks[i]
            if doc_type and norm_text(doc_type) not in norm_text(c["type"]):
                continue
            s = 0.0
            for t in set(q):
                f = tf.get(t, 0)
                if f:
                    s += self._idf.get(t, 0.0) * f * (k1 + 1) / (f + k1 * (1 - b + b * self._len[i] / self._avg))
            if s <= 0:
                continue
            if equipment_id and any(norm_code(equipment_id) == norm_code(e) for e in c["equipment"]):
                s *= 1.3  # мягкое повышение: регламенты без привязки к единице не отбрасываются
            scored.append((s, i))
        scored.sort(reverse=True)
        top = scored[0][0] if scored else 0.0
        picked = [(s, i) for s, i in scored[:top_k] if s >= rel_min * top]
        docs = [{**{k: v for k, v in self.chunks[i].items() if k != "chunk"},
                 "score": round(s, 2), "text": self.chunks[i]["text"][:1500]} for s, i in picked]
        res: dict = {"query": query, "retrieval": "bm25", "indexed_chunks": len(self.chunks),
                     "scanned_files": self.files, "count": len(docs), "documents": docs}
        if not docs:
            res["note"] = "По запросу ничего не найдено. Не придумывайте содержание документов."
        return res

    def cards(self, equipment_id: str) -> list[dict]:                       # фрагменты карточек оборудования для данной единицы (по метаданным, не по поиску)
        return [c for c in self.chunks
                if "карточ" in norm_text(c["type"]) and any(norm_code(equipment_id) == norm_code(e) for e in c["equipment"])]
