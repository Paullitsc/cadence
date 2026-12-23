"""Typed models for the tagged master résumé (Phase 2 owns this shape).

Mirrors the blueprint's Step-1 schema: every bullet is an object with ``text``,
``tags``, and ``metrics``. This YAML is the single source of truth — tailoring only
ever selects/reorders/rephrases these real bullets.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class Bullet(BaseModel):
    """One résumé bullet — a real, factual accomplishment."""

    text: str
    tags: list[str] = Field(default_factory=list)
    metrics: bool = False


class Education(BaseModel):
    institution: str
    area: Optional[str] = None
    degree: Optional[str] = None
    location: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    highlights: list[str] = Field(default_factory=list)


class Experience(BaseModel):
    company: str
    url: Optional[str] = None  # live site / company page → blue clickable title
    role: str
    location: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    bullets: list[Bullet] = Field(default_factory=list)


class Project(BaseModel):
    name: str
    url: Optional[str] = None
    # Precheck this project in the review app on every not-yet-reviewed application,
    # including ones tailored before the project was added (review/selection.py).
    featured: bool = False
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    bullets: list[Bullet] = Field(default_factory=list)


class Skills(BaseModel):
    languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)

    def all(self) -> list[str]:
        return [*self.languages, *self.frameworks, *self.tools]


class Links(BaseModel):
    linkedin: Optional[str] = None
    github: Optional[str] = None
    website: Optional[str] = None


class MasterResume(BaseModel):
    """The full tagged master résumé."""

    placeholder: bool = False
    name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    location: Optional[str] = None
    links: Links = Field(default_factory=Links)
    summary: Optional[str] = None
    # Replaces ``summary`` on embedded/firmware/FPGA/hardware roles — see
    # resume/matching.py:resume_for_job. Unset -> ``summary`` is used everywhere.
    summary_embedded: Optional[str] = None
    # Citizenship is tailored per-job (see resume/matching.py:is_canadian_job) rather
    # than baked into `summary` — most roles only need the default line, Canadian
    # roles get the fuller one. `citizenship_canada` falls back to `citizenship` when unset.
    citizenship: Optional[str] = None
    citizenship_canada: Optional[str] = None
    education: list[Education] = Field(default_factory=list)
    experiences: list[Experience] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    skills: Skills = Field(default_factory=Skills)


class BulletRef(BaseModel):
    """A bullet plus a stable id and a pointer to its parent entry.

    ``id`` is what the tailoring LLM references (so it can select/reorder without
    ever emitting free-form bullet text of its own). ``source`` is "experience" or
    "project"; ``parent`` is the company/project name it belongs to.
    """

    id: str
    text: str
    tags: list[str] = Field(default_factory=list)
    metrics: bool = False
    source: str  # "experience" | "project"
    parent: str  # company or project name (display only — see parent_index)
    # Index into resume.experiences / resume.projects (scoped by `source`). The
    # grouping key for regrouping tailored bullets under their entry in
    # render.py: two experiences at the same company share `parent` (the
    # company name) but not `parent_index`, so highlights don't merge across them.
    parent_index: int = 0

    def searchable_text(self) -> str:
        """Text used for embedding + grounding (bullet text plus its tags).

        Markdown ``**bold**`` markers are stripped so hand-bolded keywords in
        ``master_resume.yaml`` don't perturb embeddings or token matching.
        """
        return f"{self.text.replace('**', '')} {' '.join(self.tags)}".strip()
