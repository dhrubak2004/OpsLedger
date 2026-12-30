"""Policy search: splits the documents into sections and ranks them with BM25.

BM25 scores a section higher when it contains the question's words, gives rare words more
weight, and stops long sections winning just because they contain more words.
"""
import math
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

from app.models import Match, PolicySection, SearchHit, SearchResult

KB_DIR = Path(__file__).resolve().parent.parent / "knowledge_base"
K1, B = 1.5, 0.75       # standard BM25 settings
STRONG_COVERAGE = 0.5   # see PolicyIndex.coverage, measured by tests/retrieval_report.py

STOPWORDS = set("""a an and any are as at be been being but by can could did do does for from get
had has have how i if in into is it its just me my no not of on or our out please shall she he
should so some tell than that the their them then there these they this those to too us was we were
what when where which who why will with would you your am im much long many there's about
order ordered item customer happen need want offer something live""".split())

# Words customers use, mapped to the word the policies use.
SYNONYMS = {"broken": "defective", "faulty": "defective", "damaged": "defective",
            "defect": "defective", "europe": "eu", "european": "eu", "germany": "eu",
            "france": "eu", "clearance": "final", "package": "parcel", "deadline": "window",
            "headphone": "electronic", "laptop": "electronic", "phone": "electronic",
            "tablet": "electronic", "camera": "electronic", "missing": "lost", "money": "refund"}


def _stem(word: str) -> str:
    """Very light stemming so 'refunds', 'refunded' and 'refund' match."""
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4 and not word.endswith("ss"):
            word = word[: -len(suffix)]
            break
    return word.rstrip("e")


def tokenize(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower().replace("'", ""))
    result = []
    for word in words:
        if word in STOPWORDS:
            continue
        singular = word[:-1] if word.endswith("s") else word
        word = SYNONYMS.get(word) or SYNONYMS.get(singular) or word
        result.append(_stem(word))
    return result


def load_sections(folder: Path = KB_DIR) -> list[PolicySection]:
    """Each '## <number> <heading>' block becomes one searchable, citable section."""
    sections = []
    for path in sorted(folder.glob("*.md")):
        head, *blocks = re.split(r"^## ", path.read_text(encoding="utf-8"), flags=re.M)
        title = re.search(r"^# (.+)$", head, flags=re.M).group(1).strip()
        effective = re.search(r"^Effective: (\S+)$", head, flags=re.M).group(1)
        for block in blocks:
            first_line, _, body = block.partition("\n")
            number, _, heading = first_line.partition(" ")
            sections.append(PolicySection(
                citation=f"{title} §{number}", document=title, heading=heading.strip(),
                effective=effective, text=body.strip()))
    return sections


class PolicyIndex:
    def __init__(self, sections: list[PolicySection]):
        self.sections = sections
        self.counts = [Counter(tokenize(f"{s.document} {s.heading} {s.text}")) for s in sections]
        self.lengths = [sum(c.values()) for c in self.counts]
        self.average = sum(self.lengths) / len(self.lengths)
        self.document_frequency = Counter(term for c in self.counts for term in c)

    def idf(self, term: str) -> float:
        """Rare words weigh more. A word found in no section weighs the most."""
        n = self.document_frequency[term]
        return math.log(1 + (len(self.sections) - n + 0.5) / (n + 0.5))

    def score(self, terms: list[str], i: int) -> float:
        total = 0.0
        for term in terms:
            tf = self.counts[i][term]
            norm = K1 * (1 - B + B * self.lengths[i] / self.average)
            total += self.idf(term) * tf * (K1 + 1) / (tf + norm)
        return total

    def coverage(self, terms: list[str], hits: list[int]) -> float:
        """Share of the question's weight that the retrieved sections actually mention."""
        weight = sum(self.idf(t) for t in terms)
        found = sum(self.idf(t) for t in terms if any(self.counts[i][t] for i in hits))
        return found / weight if weight else 0.0

    def search(self, query: str, top_k: int = 5) -> SearchResult:
        terms = sorted(set(tokenize(query)))
        ranked = sorted(((self.score(terms, i), i) for i in range(len(self.sections))),
                        key=lambda pair: (-pair[0], pair[1]))
        best = [(score, i) for score, i in ranked[:top_k] if score > 0]
        coverage = self.coverage(terms, [i for _, i in best])
        match = (Match.NONE if not best else
                 Match.STRONG if coverage >= STRONG_COVERAGE else Match.WEAK)
        return SearchResult(
            query=query, match=match, coverage=round(coverage, 3),
            hits=[SearchHit(section=self.sections[i], score=round(s, 3)) for s, i in best])


@lru_cache(maxsize=1)
def get_index() -> PolicyIndex:
    return PolicyIndex(load_sections())


def search_policy(query: str, top_k: int = 5) -> SearchResult:
    """Finds relevant sections. If match is none, the agent must say it does not know."""
    return get_index().search(query, top_k)
