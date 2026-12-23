"""Job↔profile matching: fit scoring, top-K bullet retrieval, JD keyword extraction.

All pure functions (no network, no LLM). Keyword extraction is deterministic
noun-phrase-ish frequency scoring biased toward a known tech vocabulary plus the
candidate's own skills/tags — cheap and reproducible, as the assignment asks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..models import Job
from .embeddings import Embedder, cosine
from .models import BulletRef, MasterResume

# Keep intra-word punctuation so "c++", "c#", "ci-cd", "node.js" survive, but do NOT
# swallow trailing sentence punctuation ("kafka." -> "kafka", "internship." -> ...).
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[.+#-][a-z0-9]+)*[+#]*")

STOPWORDS: frozenset[str] = frozenset(
    """
    a an the and or of to in on for with at by from as is are be been being this that
    these those it its we you your our their they them he she his her i me my will would
    can could should may might must have has had do does did not no nvm than then so
    such into over under about above below up down out off again further once here there
    all any both each few more most other some own same too very just also who whom which
    what when where why how if but because until while during before after between within
    across per via etc eg ie us role team work working help support strong ability
    experience experiences requirement requirements responsibility responsibilities
    plus year years month months day days including include includes required preferred
    ideal candidate candidates looking join company opportunity opportunities position
    intern internship internships know nice
    """.split()
)

# Seed vocabulary of common tech keywords, grouped for readability. The candidate's
# real skills/tags are added on top (see extract_keywords), so extraction favors
# terms that are genuinely relevant to the profile — this list is what lets a
# JD-only term (nothing in the candidate's own résumé) still surface as a
# recognized, boosted keyword. Single tokens only; multi-word phrases live in
# TECH_PHRASES below since the tokenizer splits on whitespace.
TECH_VOCAB: frozenset[str] = frozenset(
    """
    python java javascript typescript c c++ c# go golang rust ruby php scala kotlin swift
    r matlab perl haskell elixir erlang clojure dart lua bash shell powershell assembly
    vhdl verilog objective-c groovy julia solidity fortran cobol html css sql nosql plsql

    react angular vue svelte node node.js express nestjs next.js nuxt django flask
    fastapi spring spring-boot rails laravel symfony dotnet .net gin backend frontend
    fullstack full-stack mobile ios android flutter react-native xamarin

    ml ai llm nlp data data-engineering etl pipelines pipeline machine-learning
    tensorflow pytorch keras scikit-learn pandas numpy scipy opencv spark hadoop
    airflow kafka flink dbt

    postgres postgresql mysql sqlite mongodb redis cassandra dynamodb elasticsearch
    snowflake bigquery redshift

    aws gcp azure docker kubernetes k8s terraform ansible jenkins helm prometheus
    grafana nginx linux unix git github gitlab bitbucket ci-cd devops testing automation

    graphql rest grpc api oauth websockets microservices distributed-systems

    algorithms oop functional-programming tdd agile scrum concurrency multithreading

    security cybersecurity cryptography networking compilers blockchain web3

    embedded firmware bare-metal rtos freertos zephyr bootloader microcontroller
    microcontrollers mcu soc arm cortex-m cortex-a risc-v stm32 esp32 arduino
    uart spi i2c can-bus canbus can-fd usb pcie ethernet ble jtag gpio dma interrupts
    kernel drivers real-time low-level robotics ros ros2 iot mechatronics autosar
    fpga asic rtl systemverilog uvm vivado quartus modelsim synthesis hdl
    pcb schematic schematics altium kicad oscilloscope analog mixed-signal dsp
    simulink labview hil electronics
    """.split()
)

# Legitimate multi-word tech phrases a JD is likely to use verbatim — checked against
# bigrams (see extract_keywords) since a plain unigram vocab check can't match these.
TECH_PHRASES: frozenset[str] = frozenset(
    {
        "machine learning", "deep learning", "computer vision",
        "natural language processing", "reinforcement learning",
        "data structures", "distributed systems", "system design",
        "object oriented", "unit testing", "data engineering",
        "full stack", "front end", "back end", "cloud computing",
        "version control", "continuous integration", "continuous deployment",
        "embedded systems", "embedded software", "embedded linux", "embedded c",
        "device drivers", "linux kernel", "operating systems", "real time",
        "bare metal", "computer architecture", "digital logic", "digital design",
        "logic design", "circuit design", "timing analysis", "signal processing",
        "control systems", "computer engineering", "electrical engineering",
    }
)


# The single most common embedded requirement is the one-letter language "C", which
# the len > 1 token filter drops. Matched on the RAW text (uppercase, not part of
# "C++"/"C#"/"C-suite"/"Series C") so list markers and initials don't trigger it.
_C_LANGUAGE_RE = re.compile(r"(?<!Series )(?<![\w.+#&'’-])C(?![\w+#&'’-]|\.\w)")
# "can" is a stopword, so "CAN bus" would vanish; join it before lowercasing.
_CAN_BUS_RE = re.compile(r"\bCAN[ -]?(?:bus|BUS|Bus)\b")


def tokenize(text: str) -> list[str]:
    """Lowercase word tokens, preserving tech punctuation (c++, c#, node.js)."""
    return _TOKEN_RE.findall(text.lower())


def content_tokens(text: str) -> set[str]:
    """Meaningful tokens (stopwords removed) — the grounding/keyword unit."""
    return {t for t in tokenize(text) if t not in STOPWORDS and len(t) > 1}


# Suffix -> what to leave behind, longest first. Deliberately crude: this is a
# CANONICALIZER, not a linguist's stemmer. It is only ever applied to both sides
# of a comparison, so "automation" and "automate" collapsing to the (nonsense)
# "automat" is a success — all that matters is that inflections of one word agree.
_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("ization", "ize"), ("ations", "ate"), ("ation", "ate"), ("ments", "ment"),
    ("ilities", "le"), ("ility", "le"), ("ness", ""), ("able", ""), ("ible", ""),
    ("ions", ""), ("ion", ""), ("ing", ""), ("ers", ""), ("ors", ""), ("ed", ""),
    ("ly", ""), ("er", ""),
)
_MIN_STEM = 4


def stem(token: str) -> str:
    """Collapse a token to a form its own inflections share.

    Grounding compares the words in an LLM draft against the words in the source
    material. Without this, a model that writes the perfectly faithful "their
    auto-drafting of reorder emails" is rejected because the hook said
    "auto-drafts" — and rejection throws away the whole draft. Matching on the
    stem admits a different SURFACE FORM of an already-allowed word; it never
    admits a new fact.
    """
    tok = token
    if tok.endswith("sses"):
        tok = tok[:-2]
    elif tok.endswith("ies") and len(tok) > _MIN_STEM:
        tok = tok[:-3] + "y"
    elif tok.endswith("s") and not tok.endswith(("ss", "us", "is")) and len(tok) > 2:
        tok = tok[:-1]
    for suffix, replacement in _SUFFIXES:
        if tok.endswith(suffix) and len(tok) - len(suffix) >= _MIN_STEM:
            tok = tok[: -len(suffix)] + replacement
            break
    if len(tok) > 3 and tok[-1] == tok[-2] and tok[-1].isalpha():
        tok = tok[:-1]  # "running" -> "runn" -> "run"
    if len(tok) > _MIN_STEM and tok.endswith("e"):
        tok = tok[:-1]  # "pipeline"/"pipelines" and "sequence"/"sequencing" agree
    return tok


def job_text(job: Job) -> str:
    """Embeddable text for a job: the real description if present, else title/company."""
    parts = [job.title, job.company_name, *job.locations]
    if job.description:
        parts.append(job.description)
    return " ".join(p for p in parts if p)


_CANADIAN_PROVINCES = frozenset(
    {"ab", "bc", "mb", "nb", "nl", "ns", "nt", "nu", "on", "pe", "qc", "sk", "yt"}
)
_CANADIAN_PROVINCE_NAMES = frozenset(
    {
        "alberta", "british columbia", "manitoba", "new brunswick", "nova scotia",
        "newfoundland and labrador", "ontario", "prince edward island", "quebec",
        "québec", "saskatchewan",
    }
)


def is_canadian_job(job: Job) -> bool:
    """Heuristic: does any listed location read as Canadian?

    Only decides whether the tailored CV's citizenship line mentions Canadian
    citizenship (see MasterResume.citizenship_canada) — a false negative just
    omits it (safe default), so a cheap string check is enough; no geocoding.
    """
    for loc in job.locations:
        low = loc.lower()
        if "canada" in low:
            return True
        parts = [p.strip() for p in low.split(",")]
        if any(p in _CANADIAN_PROVINCES for p in parts):
            return True
        # Full names only after a city: "Ontario, CA" is California.
        if any(p in _CANADIAN_PROVINCE_NAMES for p in parts[1:]):
            return True
    return False


_EMBEDDED_TITLE_RE = re.compile(
    r"\b(?:embedded|firmware|fpga|asic|rtl|vlsi|hdl|verilog|hardware|electronics?|"
    r"electrical|mechatronics?|robotics?|avionics|bootloader|kernel|pcb|"
    r"device drivers?|bare[- ]metal|computer engineer(?:ing)?|"
    r"(?:design|silicon|soc|digital) verification|verification engineer(?:ing)?|"
    r"digital design|physical design|analog|mixed[- ]signal|integrated circuits?|rfic|dft|"
    r"(?:ic|chip|soc) (?:design|architecture)|cpu architecture|"
    r"silicon(?! valley)|semiconductors?|microcontrollers?|signal processing|"
    r"controls? (?:engineer(?:ing)?|systems?|software))\b",
    re.IGNORECASE,
)
# Unambiguous low-level terms: several of them in a JD mean an embedded role even
# under a generic title ("Software Engineer Intern" on a firmware team).
_EMBEDDED_JD_TERMS: frozenset[str] = frozenset(
    """
    embedded firmware rtos freertos zephyr bootloader microcontroller microcontrollers
    bare-metal uart spi i2c jtag stm32 fpga verilog systemverilog vhdl rtl pcb oscilloscope
    """.split()
)
_EMBEDDED_JD_MIN_TERMS = 3


def is_embedded_job(job: Job) -> bool:
    """Is this an embedded/firmware/FPGA/hardware-side role?

    Title first (curated feeds carry nothing else), then the description. Decides
    the résumé's summary line and which jobs the per-run embedded share covers.
    """
    if _EMBEDDED_TITLE_RE.search(job.title):
        return True
    terms = _EMBEDDED_JD_TERMS & set(tokenize(job.description or ""))
    return len(terms) >= _EMBEDDED_JD_MIN_TERMS


def resume_for_job(resume: MasterResume, job: Job) -> MasterResume:
    """The master résumé with the summary line that suits this job's discipline."""
    if resume.summary_embedded and is_embedded_job(job):
        return resume.model_copy(update={"summary": resume.summary_embedded})
    return resume


def extract_keywords(jd_text: str, resume: MasterResume | None = None, top_n: int = 20) -> list[str]:
    """Extract hard requirement/keyword candidates from a job description.

    Deterministic: count unigrams + bigrams, drop stopwords, then rank — terms that
    match the known tech vocabulary (seed list + the candidate's real skills/tags)
    are boosted so the extracted keywords are the genuinely relevant ones.
    """
    vocab = {*TECH_VOCAB, "c"}
    phrases = set(TECH_PHRASES)
    if resume is not None:
        for skill in resume.skills.all():
            vocab.update(content_tokens(skill))
        for exp in resume.experiences:
            for b in exp.bullets:
                vocab.update(t.lower() for t in b.tags)
        for proj in resume.projects:
            for b in proj.bullets:
                vocab.update(t.lower() for t in b.tags)

        # JDs write "control systems" where a tag says "control-systems".
        phrases.update(t.replace("-", " ") for t in vocab if t.count("-") == 1)

    has_c = bool(_C_LANGUAGE_RE.search(jd_text))
    toks = [
        t
        for t in tokenize(_CAN_BUS_RE.sub("CAN-bus", jd_text))
        if t not in STOPWORDS and (len(t) > 1 or (t == "c" and has_c))
    ]
    scores: dict[str, float] = {}
    order: dict[str, int] = {}
    for i, tok in enumerate(toks):
        order.setdefault(tok, i)
        scores[tok] = scores.get(tok, 0.0) + (3.0 if tok in vocab else 1.0)
    # Bigrams like "distributed systems", "machine learning" — boosted the same way
    # as unigrams when they match a known multi-word tech phrase.
    for i in range(len(toks) - 1):
        bigram = f"{toks[i]} {toks[i + 1]}"
        order.setdefault(bigram, i)
        scores[bigram] = scores.get(bigram, 0.0) + (3.0 if bigram in phrases else 1.5)

    ranked = sorted(scores, key=lambda k: (-scores[k], order[k]))
    return ranked[:top_n]


@dataclass
class MatchResult:
    """Outcome of scoring one job against the profile."""

    fit_score: float  # job-to-profile fit in [0, 1] (mean of the top-K bullet sims)
    top_bullets: list[BulletRef]  # most relevant bullets, best first
    keywords: list[str]
    # The JD embedding computed for scoring, kept so Phase-5 CV grouping can cluster
    # similar jobs without re-embedding anything (zero extra cost).
    jd_vector: list[float] = field(default_factory=list)


def score_job(
    job: Job,
    bullets: list[BulletRef],
    bullet_vectors: list[list[float]],
    embedder: Embedder,
    *,
    resume: MasterResume | None = None,
    top_k: int = 8,
) -> MatchResult:
    """Score a job against the profile and retrieve its most relevant bullets.

    ``bullet_vectors`` are precomputed once per run (aligned with ``bullets``) so we
    only embed the JD here. ``fit_score`` is the mean cosine similarity of the top-K
    bullets, clamped to [0, 1]; ``top_bullets`` are those bullets, best first.
    """
    if not bullets:
        return MatchResult(fit_score=0.0, top_bullets=[], keywords=[], jd_vector=[])

    jd_vec = embedder.embed_one(job_text(job))
    sims = [(cosine(jd_vec, bv), ref) for bv, ref in zip(bullet_vectors, bullets)]
    sims.sort(key=lambda pair: pair[0], reverse=True)
    top = sims[: max(1, top_k)]

    top_bullets = [ref for _, ref in top]
    mean_sim = sum(s for s, _ in top) / len(top)
    fit = max(0.0, min(1.0, mean_sim))
    keywords = extract_keywords(job_text(job), resume=resume)
    return MatchResult(
        fit_score=round(fit, 4), top_bullets=top_bullets, keywords=keywords, jd_vector=jd_vec
    )
