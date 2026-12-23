"""Embedded/hardware support: detection, keywords, slot share, summary, grounding."""

from __future__ import annotations

from pathlib import Path

import pytest

from internship_pipeline.config import Settings
from internship_pipeline.models import Job, StageContext
from internship_pipeline.resume.grouping import profile_fingerprint
from internship_pipeline.resume.loader import load_master_resume
from internship_pipeline.resume.matching import (
    MatchResult,
    extract_keywords,
    is_canadian_job,
    is_embedded_job,
    resume_for_job,
)
from internship_pipeline.resume.models import BulletRef
from internship_pipeline.resume.tailoring import (
    TailoredBullet,
    bold_keywords,
    keep_experience,
    unsupported_numbers,
)
from internship_pipeline.stages import match_and_slice
from internship_pipeline.stages.match_and_slice import select_for_run

FIXTURE = str(Path(__file__).parent / "fixtures" / "master_resume_sample.yaml")


def _job(title: str, n: int = 0, **kw) -> Job:
    return Job(company_name="Acme", title=title, url=f"https://x/{title}/{n}", **kw)


@pytest.mark.parametrize("title", [
    "Embedded Software Intern", "Firmware Engineering Co-op", "FPGA Design Intern",
    "ASIC Design Verification Intern", "Hardware Engineer Intern", "Robotics Software Intern",
    "Computer Engineering Intern", "Controls Engineer Intern",
    "Analog Mixed-Signal IC Design Intern", "Physical Design Engineer Intern", "DFT Intern",
])
def test_embedded_titles_detected(title):
    assert is_embedded_job(_job(title))


@pytest.mark.parametrize("title", [
    "Software Engineer Intern", "Backend Intern", "Data Science Intern, Silicon Valley",
    "SOC Analyst Intern", "Financial Controls Intern",
])
def test_other_titles_not_embedded(title):
    assert not is_embedded_job(_job(title))


def test_generic_title_detected_from_description():
    assert is_embedded_job(_job("Software Intern", description="RTOS drivers over SPI and I2C."))
    assert not is_embedded_job(_job("Software Intern", description="Python services."))


def test_keywords_surface_c_and_can_bus():
    kws = extract_keywords("Write firmware in C and C++ for an RTOS. Debug CAN bus and SPI.")
    assert {"c", "c++", "rtos", "firmware", "spi", "can-bus"} <= set(kws)


@pytest.mark.parametrize("text", ["C++ and C# services", "Series C startup", "Vitamin-C lab"])
def test_c_is_not_a_false_keyword(text):
    assert "c" not in extract_keywords(text)


def test_single_letter_bolding_only_hits_the_language():
    assert bold_keywords("A tool in C, not C++ or C-MAPSS.", ["c"]) == (
        "A tool in **C**, not C++ or C-MAPSS."
    )


def test_canadian_province_names():
    assert is_canadian_job(_job("I", locations=["Montreal, Quebec"]))
    assert not is_canadian_job(_job("I", locations=["Ontario, CA"]))


def _scored(*pairs):
    return [(_job(t, i), MatchResult(fit_score=f, top_bullets=[], keywords=[]))
            for i, (t, f) in enumerate(pairs)]


def test_share_reserves_slots_then_returns_unused_ones():
    scored = _scored(*[("Software Intern", 0.9 - i / 100) for i in range(10)],
                     ("Firmware Intern", 0.2), ("FPGA Intern", 0.1))
    picked = [j.title for j, _ in select_for_run(scored, 4, 0.5)]
    assert picked == ["Software Intern"] * 2 + ["Firmware Intern", "FPGA Intern"]
    assert len(select_for_run(scored[:10], 4, 0.5)) == 4  # no embedded roles → all by fit
    assert [m.fit_score for _, m in select_for_run(scored, 2, 0.0)] == [0.9, 0.89]
    assert select_for_run(scored, 0, 0.5) == []


def test_embedded_summary_and_cache_identity():
    resume = load_master_resume(FIXTURE).model_copy(update={"summary_embedded": "Firmware."})
    emb = resume_for_job(resume, _job("Firmware Intern"))
    swe = resume_for_job(resume, _job("Backend Intern"))
    assert emb.summary == "Firmware." and swe.summary == resume.summary
    assert profile_fingerprint(emb) != profile_fingerprint(swe)


def test_rephrase_may_borrow_jd_tech_but_not_numbers():
    bullet = "Built tested device drivers in ARM assembly in 3 weeks."
    assert unsupported_numbers("Built RTOS drivers in C in 5 weeks.", bullet) == {"5"}
    assert unsupported_numbers("Built RTOS drivers in C in 3 weeks.", bullet) == set()


def test_total_llm_outage_is_reported_and_never_cached(tmp_path, monkeypatch):
    def broke(system_blocks, user_text):
        raise RuntimeError("credit balance is too low")

    monkeypatch.setattr(match_and_slice, "build_default_complete", lambda s: broke)
    ctx = StageContext(run_id="t", settings=Settings(
        _env_file=None, database_path=str(tmp_path / "p.db"), master_resume_file=FIXTURE,
        embedding_backend="hashing", resume_output_dir=str(tmp_path / "r"),
        fit_score_threshold=0.0,
    ))
    ctx.data["new_jobs"] = [_job("Backend Intern", description="Python and Kafka.")]
    result = match_and_slice.run(ctx)
    assert result.counts["applications_prepared"] == 1  # still degrades gracefully
    assert result.ok is False and "credits" in result.notes
    assert ctx.get_storage().list_cv_cache() == []


def test_only_embedded_internships_skip_the_fit_gate():
    assert match_and_slice._skips_fit_gate(_job("Firmware Intern"))
    assert not match_and_slice._skips_fit_gate(_job("Senior Firmware Engineer"))
    assert not match_and_slice._skips_fit_gate(_job("Marketing Intern"))


def test_work_experience_always_survives_the_page_trim():
    def bullet(source, i):
        ref = BulletRef(id=f"{source}{i}", text="t", source=source, parent=source, parent_index=0)
        return TailoredBullet(ref=ref, text="t")

    projects = [bullet("project", i) for i in range(12)]
    jobs = [bullet("experience", i) for i in range(5)]
    out = keep_experience([*projects, jobs[4]], jobs, 16)
    assert [b.ref.id for b in out[5:8]] == ["experience4", "experience0", "experience1"]
    assert len({b.ref.id for b in out}) == len(out) == 15
    mixed = jobs[:3] + projects
    assert keep_experience(mixed, jobs, 16) == mixed
