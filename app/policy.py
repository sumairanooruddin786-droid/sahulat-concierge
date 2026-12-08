"""Policy retrieval (RAG-lite): TF-IDF over sahulat_policies_faq.md bullets, with section citations."""
from __future__ import annotations

import re
from pathlib import Path

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

MIN_SCORE = 0.08


class PolicyIndex:
    def __init__(self, md_path: Path):
        self.chunks: list[dict] = []
        section = "General"
        for line in Path(md_path).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("## "):
                section = line[3:].strip()
            elif line.startswith("- "):
                self.chunks.append({"section": section, "text": line[2:].strip()})
        corpus = [f"{c['section']} {c['text']}" for c in self.chunks]
        self.vec = TfidfVectorizer(ngram_range=(1, 2), stop_words="english", sublinear_tf=True)
        self.matrix = self.vec.fit_transform(corpus)

    def search(self, query: str, k: int = 3) -> list[dict]:
        query = re.sub(r"\s+", " ", (query or "")).strip()
        if not query:
            return []
        scores = cosine_similarity(self.vec.transform([query]), self.matrix)[0]
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[:k]
        return [
            {"section": self.chunks[i]["section"], "text": self.chunks[i]["text"], "score": round(float(scores[i]), 3)}
            for i in ranked
            if scores[i] >= MIN_SCORE
        ]
