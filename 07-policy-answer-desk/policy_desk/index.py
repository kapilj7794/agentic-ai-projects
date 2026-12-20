"""Builds and searches the policy index: one passage per policy section, searchable two ways.

  keyword search   SQLite FTS5 with BM25 ranking: exact terms such as "premium economy" or "SGD 1,000"
  vector search    OpenAI embeddings and cosine similarity: meaning, when the words differ ("time off when my dad died")

The two rankings are merged with reciprocal rank fusion, so a passage that either method ranks highly is found.
Run:  python -m policy_desk.index
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from . import config

Embedder = Callable[[list[str]], np.ndarray]
STOPWORDS = {"a", "an", "the", "is", "are", "was", "were", "do", "does", "did", "i", "my", "me", "we", "our", "can",
             "could", "how", "what", "when", "which", "who", "for", "of", "to", "in", "on", "at", "and", "or", "if",
             "it", "be", "by", "with", "much", "many", "there", "this", "that", "you", "your", "need", "get", "any"}


@dataclass
class Passage:
    id: str
    title: str
    version: str
    effective_from: str
    effective_to: str | None
    section: str
    text: str
    score: float = 0.0
    keyword_rank: int | None = None
    vector_rank: int | None = None
    similarity: float = 0.0

    def in_force(self, on: str) -> bool:
        return self.effective_from <= on and (self.effective_to is None or on <= self.effective_to)


def openai_embedder(texts: list[str]) -> np.ndarray:
    from openai import OpenAI
    resp = OpenAI(timeout=config.MODEL_TIMEOUT_S).embeddings.create(model=config.EMBED_MODEL, input=texts)
    v = np.array([d.embedding for d in resp.data], dtype=np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def parse(path: Path) -> list[Passage]:
    raw = path.read_text(encoding="utf-8")
    head, body = re.match(r"(?s)^---\n(.*?)\n---\n(.*)$", raw).groups()
    meta = dict(line.split(": ", 1) for line in head.splitlines())
    out = []
    for section, text in re.findall(r"(?ms)^## (.+?)\n(.*?)(?=^## |\Z)", body):
        slug = re.sub(r"[^a-z0-9]+", "-", section.lower()).strip("-")
        out.append(Passage(f"{path.stem}#{slug}", meta["title"], meta["version"], meta["effective_from"],
                           meta.get("effective_to"), section.strip(), " ".join(text.split())))
    return out


def build(policy_dir: Path = config.POLICY_DIR, db: Path = config.INDEX_DB, embed: Embedder | None = None) -> int:
    passages = [p for path in sorted(Path(policy_dir).glob("*.md")) for p in parse(path)]
    vectors = (embed or openai_embedder)([f"{p.title}: {p.section}. {p.text}" for p in passages])
    db = Path(db)
    db.parent.mkdir(parents=True, exist_ok=True)
    db.unlink(missing_ok=True)
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE passages (id TEXT PRIMARY KEY, title TEXT, version TEXT, effective_from TEXT, effective_to TEXT,
                               section TEXT, text TEXT, embedding BLOB);
        CREATE VIRTUAL TABLE passages_fts USING fts5(id UNINDEXED, title, section, text);""")
    for p, v in zip(passages, vectors):
        conn.execute("INSERT INTO passages VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (p.id, p.title, p.version, p.effective_from,
                     p.effective_to, p.section, p.text, np.asarray(v, dtype=np.float32).tobytes()))
        conn.execute("INSERT INTO passages_fts VALUES (?, ?, ?, ?)", (p.id, p.title, p.section, p.text))
    conn.commit()
    conn.close()
    return len(passages)


class Index:
    def __init__(self, db: Path = config.INDEX_DB, embed: Embedder | None = None):
        self.conn = sqlite3.connect(db, check_same_thread=False)
        self.embed = embed or openai_embedder
        rows = self.conn.execute("SELECT id, title, version, effective_from, effective_to, section, text, embedding FROM passages").fetchall()
        self.passages = {r[0]: Passage(*r[:7]) for r in rows}
        self.ids = [r[0] for r in rows]
        self.matrix = np.vstack([np.frombuffer(r[7], dtype=np.float32) for r in rows])

    def keyword(self, question: str) -> list[str]:
        terms = [t for t in re.findall(r"[a-z0-9]+", question.lower()) if t not in STOPWORDS and len(t) > 1]
        if not terms:
            return []
        query = " OR ".join(f'"{t}"' for t in dict.fromkeys(terms))
        return [r[0] for r in self.conn.execute("SELECT id FROM passages_fts WHERE passages_fts MATCH ? "
                                                "ORDER BY bm25(passages_fts) LIMIT ?", (query, config.CANDIDATES))]

    def search(self, question: str, k: int = config.TOP_K) -> list[Passage]:
        q = self.embed([question])[0]
        sims = self.matrix @ q
        vector = [self.ids[i] for i in np.argsort(-sims)[:config.CANDIDATES]]
        keyword = self.keyword(question)
        fused: dict[str, float] = {}
        for ranking in (keyword, vector):
            for rank, pid in enumerate(ranking, 1):
                fused[pid] = fused.get(pid, 0.0) + 1 / (config.RRF_K + rank)
        out = []
        for pid in sorted(fused, key=lambda x: -fused[x])[:k]:
            p = Passage(**{**vars(self.passages[pid])})
            p.score, p.similarity = fused[pid], float(sims[self.ids.index(pid)])
            p.keyword_rank = keyword.index(pid) + 1 if pid in keyword else None
            p.vector_rank = vector.index(pid) + 1 if pid in vector else None
            out.append(p)
        return out


def main() -> None:
    if not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY is not set")
    print(f"indexed {build()} passages into {config.INDEX_DB}")


if __name__ == "__main__":
    main()
