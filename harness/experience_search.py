"""Offline signal and bilingual concept retrieval for Ascend C experience cards."""

from functools import lru_cache
from pathlib import Path
import re
import unicodedata

from harness.runtime import read_json


def folded(text):
    return unicodedata.normalize("NFKC", text).casefold()


def bounded(term):
    # CJK has no whitespace word boundary. Delimit ASCII identifiers so Exp
    # matches AscendC::Exp but not expected_signal or frexp.
    left = r"(?<![a-z0-9])" if re.match("[a-z0-9]", term[0]) else ""
    right = r"(?![a-z0-9])" if re.match("[a-z0-9]", term[-1]) else ""
    return left + re.escape(term) + right


@lru_cache(maxsize=4096)
def signal_pattern(term):
    return re.compile(bounded(term))


def words(text):
    return re.sub(r"[-_\s]+", " ", folded(text))


@lru_cache(maxsize=1)
def glossary():
    path = Path(__file__).resolve().parents[1] / "domains/ascendc/knowledge-concepts.json"
    aliases = {words(term): concept for concept, terms in read_json(path).items() for term in terms}
    pattern = re.compile("|".join(bounded(term) for term in sorted(aliases, key=len, reverse=True)))
    return aliases, pattern


def concepts(text):
    aliases, pattern = glossary()
    return frozenset(aliases[m[0]] for m in pattern.finditer(words(text)))


card_concepts = lru_cache(maxsize=2048)(concepts)


# A lone generic tag gives no reason to borrow a different operator's evidence.
GENERIC = frozenset("ascendc cann cannbench npu cpu fp16 fp32 fp64 bf16 bfloat16 float16 float32 "
                    "int32 int64 performance precision correctness baseline candidate tile tiling "
                    "error passed failed regression noise bandwidth protocol precision_mismatch "
                    "performance_score elapsed_us".split())
GENERAL_CONCEPTS = {"precision_loss", "small_values", "timing_noise"}


def contains(text, term):
    term = folded(term)
    return bool(term and term in text and signal_pattern(term).search(text))


class Query:
    def __init__(self, text):
        self.text = folded(text)
        self.concepts = concepts(text)
        self.related = {}

    def add_topic(self, card):
        # The upstream signals on one rule describe the same topic, not
        # necessarily equivalent diagnoses. Ignore shared profiling counters.
        anchors = [s for s in self.specific(card["signals"]) if not s.startswith("S.")]
        remaining = [s for s in anchors if not contains(self.text, s)]
        if 0 < len(remaining) < len(anchors):
            self.related[card["id"]] = (set(card["matched_stages"]), remaining)

    def match(self, card):
        signals = [s for s in card["signals"] if contains(self.text, s)]
        source = "\n".join([*card["signals"], card["observation"], card["action"]])
        shared = set(self.concepts & card_concepts(source)) if self.concepts else set()
        if self.related:
            normalized = folded(source)
            for topic, (phases, terms) in self.related.items():
                if not phases.isdisjoint(card["stages"]) and any(contains(normalized, s) for s in terms):
                    shared.add(topic)
        return signals, sorted(shared)

    @staticmethod
    def specific(signals):
        return [s for s in signals if folded(s) not in GENERIC and len(s) >= 3
                and not re.fullmatch(r"(?:case[ _-]*)?\d+(?:\.\d+)?", s, flags=re.IGNORECASE)]
