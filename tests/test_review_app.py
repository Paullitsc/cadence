"""Review app: recommendation prechecking, selection assembly, and the submit
flow (storage update + review gating), all offline — no HTTP server, no Google,
no LaTeX engine (conftest hides any real one)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from internship_pipeline.config import Settings
from internship_pipeline.models import Application
from internship_pipeline.resume.loader import all_bullets, load_master_resume
from internship_pipeline.review.app import ReviewApp
from internship_pipeline.review.selection import entry_options, selection_to_bullets
from internship_pipeline.storage import get_storage

FIXTURE = str(Path(__file__).parent / "fixtures" / "master_resume_sample.yaml")

# Ids are content-derived (see resume/loader.py), not positional, so tests resolve
# the real ids from the fixture rather than hardcoding a stale "e0b0"-style format.
_REFS = all_bullets(load_master_resume(FIXTURE))
ID_KAFKA, ID_TESTS, ID_QUERY = (r.id for r in _REFS)


@pytest.fixture
def resume():
    return load_master_resume(FIXTURE)


def _app(**overrides) -> Application:
    base = dict(
        dedupe_key="k1",
        company_name="DataCorp",
        title="Backend Intern",
        url="https://x/job",
        fit_score=0.7,
        keywords=["python", "kafka"],
        recommended_bullets=[
            {"id": ID_KAFKA, "text": "Built a **Kafka** data pipeline (tailored)."},
            {"id": ID_QUERY, "text": "Implemented a SQL query planner in Java for a teaching database."},
        ],
    )
    base.update(overrides)
    return Application(**base)


# --- entry_options ---------------------------------------------------------------
def test_entry_options_precheck_recommended_bullets(resume):
    entries = entry_options(resume, _app())
    assert [e.source for e in entries] == ["experience", "project"]
    exp, proj = entries
    assert exp.title == "Software Engineer Intern — Acme Labs"

    by_id = {b.id: b for e in entries for b in e.bullets}
    assert by_id[ID_KAFKA].recommended and by_id[ID_QUERY].recommended
    assert not by_id[ID_TESTS].recommended
    # a recommended bullet shows its TAILORED text; others show the master text
    assert by_id[ID_KAFKA].text == "Built a **Kafka** data pipeline (tailored)."
    assert by_id[ID_TESTS].text.startswith("Added integration tests")


def test_entry_options_fallback_matches_yaml_for_legacy_apps(resume):
    # An application from before recommended_bullets existed: only the CV YAML.
    legacy_yaml = (
        "cv:\n  sections:\n    experience:\n"
        "      - company: Acme Labs\n        highlights:\n"
        "          - 'Added **integration tests** covering the ingestion service in Python.'\n"
    )
    app = _app(recommended_bullets=[], tailored_resume_yaml=legacy_yaml)
    entries = entry_options(resume, app)
    by_id = {b.id: b for e in entries for b in e.bullets}
    assert by_id[ID_TESTS].recommended  # matched by normalized text (bold stripped)
    assert not by_id[ID_KAFKA].recommended


# --- selection_to_bullets ----------------------------------------------------------
def test_selection_orders_recommended_first_then_added(resume):
    app = _app()
    # Human keeps both recommendations and adds ID_TESTS; checkbox order is arbitrary.
    bullets = selection_to_bullets(resume, app, [ID_TESTS, ID_QUERY, ID_KAFKA])
    assert [tb.ref.id for tb in bullets] == [ID_KAFKA, ID_QUERY, ID_TESTS]
    # recommended keep tailored text; the added one gets deterministic keyword bolding
    assert bullets[0].text == "Built a **Kafka** data pipeline (tailored)."
    assert "**Python**" in bullets[2].text


def test_selection_ignores_unknown_and_duplicate_ids(resume):
    bullets = selection_to_bullets(resume, _app(), [ID_KAFKA, ID_KAFKA, "ghost", ID_QUERY])
    assert [tb.ref.id for tb in bullets] == [ID_KAFKA, ID_QUERY]


# --- ReviewApp.submit ---------------------------------------------------------------
@pytest.fixture
def review_app(tmp_path, resume):
    settings = Settings(
        _env_file=None,
        storage_backend="sqlite",
        database_path=str(tmp_path / "pipeline.db"),
        master_resume_file=FIXTURE,
        resume_output_dir=str(tmp_path / "resumes"),
    )
    storage = get_storage(settings)
    yield ReviewApp(settings, storage, resume)
    storage.close()


def test_submit_finalizes_and_marks_reviewed(review_app):
    review_app.storage.save_application(_app(status="pending_review"))

    result = review_app.submit("k1", [ID_KAFKA, ID_TESTS])
    assert result.get("ok") is True
    assert result["sheet_synced"] is False  # tracker unconfigured → daily run syncs

    stored = review_app.storage.get_application("k1")
    assert stored.status == "reviewed"
    assert stored.reviewed_at
    assert [b["id"] for b in stored.final_bullets] == [ID_KAFKA, ID_TESTS]
    # the final artifact reflects the human's selection, not the recommendation
    assert "integration tests" in stored.tailored_resume_yaml
    assert "query planner" not in stored.tailored_resume_yaml.lower()
    assert Path(stored.tailored_resume_path).exists()


def test_submit_distinguishes_broken_tracker_from_unconfigured(tmp_path, resume):
    """Flags/secret/sheet-id all set (tracker_configured=True) but the client still
    fails to build (e.g. missing google libraries, bad service-account file) must
    NOT be reported as "tracker not configured" — that sends the human down the
    wrong troubleshooting path."""
    settings = Settings(
        _env_file=None,
        storage_backend="sqlite",
        database_path=str(tmp_path / "pipeline.db"),
        master_resume_file=FIXTURE,
        resume_output_dir=str(tmp_path / "resumes"),
        tracker_sheets_enabled=True,
        google_service_account_json=str(tmp_path / "does-not-exist.json"),
        sheets_spreadsheet_id="sheet123",
    )
    storage = get_storage(settings)
    try:
        review_app = ReviewApp(settings, storage, resume)
        review_app.storage.save_application(_app(status="pending_review"))
        result = review_app.submit("k1", [ID_KAFKA])
        assert result["sheet_synced"] is False
        assert result["sheet_error"] is not None
        assert "not configured" not in result["sheet_error"]
    finally:
        storage.close()


def test_submit_rejects_unknown_app_and_empty_selection(review_app):
    assert "error" in review_app.submit("nope", [ID_KAFKA])
    review_app.storage.save_application(_app(status="pending_review"))
    assert "error" in review_app.submit("k1", [])


def test_preview_renders_selection_and_reports_no_engine(review_app):
    review_app.storage.save_application(_app(status="pending_review"))
    data = review_app.preview("k1", [ID_KAFKA])
    assert data["bullets"] == 1
    assert data["pdf"] is False and data["engine"] is None  # no engine in tests


def test_pages_render_html(review_app):
    review_app.storage.save_application(_app(status="pending_review"))
    index = review_app.index_html()
    assert "DataCorp" in index and "1 pending" in index
    page = review_app.review_html("k1")
    assert "Backend Intern" in page and "AI pick" in page
    assert review_app.review_html("missing") is None


# --- ReviewApp.discard / restore (batched: the UI picks rows, then acts once) -----------
def test_discard_marks_a_batch_withdrawn_without_reviewing(review_app):
    for key in ("k1", "k2", "k3"):
        review_app.storage.save_application(_app(dedupe_key=key, status="pending_review"))

    result = review_app.discard(["k1", "k3", "k3"])  # duplicate key counted once
    assert result == {"ok": True, "discarded": 2, "errors": []}

    stored = review_app.storage.get_application("k1")
    assert stored.status == "withdrawn"
    assert not stored.reviewed_at and not stored.final_bullets  # never reviewed
    assert review_app.storage.get_application("k2").status == "pending_review"  # untouched
    # re-discarding is a no-op, not an error (double-click / stale page)
    assert review_app.discard(["k1"]) == {"ok": True, "discarded": 0, "errors": []}

    index = review_app.index_html()
    assert "1 pending" in index
    assert "Discarded (2)" in index and "Restore" in index


def test_discard_reports_per_key_failures_and_still_discards_the_rest(review_app):
    """One bad key must not sink the batch — the UI shows what didn't go."""
    review_app.storage.save_application(_app(dedupe_key="k1", status="pending_review"))
    review_app.storage.save_application(_app(dedupe_key="k2", status="reviewed"))

    result = review_app.discard(["k1", "k2", "ghost"])
    assert result["discarded"] == 1 and result["ok"] is False
    assert len(result["errors"]) == 2
    # a reviewed application owns a sheet row — only the Status dropdown removes that
    assert any("tracker sheet" in e for e in result["errors"])
    assert review_app.storage.get_application("k1").status == "withdrawn"
    assert review_app.storage.get_application("k2").status == "reviewed"


def test_restore_puts_discarded_applications_back(review_app):
    review_app.storage.save_application(_app(dedupe_key="k1", status="withdrawn"))
    review_app.storage.save_application(_app(dedupe_key="k2", status="withdrawn"))
    assert review_app.restore(["k1", "k2"]) == {"ok": True, "restored": 2, "errors": []}
    assert review_app.storage.get_application("k1").status == "pending_review"
    assert "2 pending" in review_app.index_html()


def test_restore_rejects_a_reviewed_application(review_app):
    review_app.storage.save_application(_app(status="reviewed"))
    assert review_app.restore(["k1"])["errors"]
    assert review_app.storage.get_application("k1").status == "reviewed"


def test_pending_rows_carry_pick_checkboxes_and_a_bulk_bar(review_app):
    review_app.storage.save_application(_app(status="pending_review"))
    index = review_app.index_html()
    assert 'class="rowpick" value="k1"' in index
    assert "toggleAll('pending', this)" in index  # select-all in the header
    assert "applyPick('pending')" in index
    # the row button arms the picker with that row ticked; it doesn't discard alone
    assert "startPick('pending','k1')" in index


# --- initial checkbox state + live résumé reload -----------------------------------------
def test_reopening_a_reviewed_app_restores_the_humans_selection(resume):
    app = _app(status="reviewed", final_bullets=[{"id": ID_TESTS, "text": "x"}])
    by_id = {b.id: b for e in entry_options(resume, app) for b in e.bullets}
    assert [i for i, b in by_id.items() if b.selected] == [ID_TESTS]
    assert by_id[ID_KAFKA].recommended  # the AI badge stays


def test_featured_project_is_prechecked_in_place_of_the_weakest_pick(resume):
    featured = resume.model_copy(deep=True)
    featured.projects[0].featured = True
    template = featured.projects[0].bullets[0]
    older = [template.model_copy(update={"text": f"Older {i}"}) for i in range(6)]
    featured.projects.append(
        featured.projects[0].model_copy(update={"name": "Old", "featured": False, "bullets": older})
    )
    old_ids = [r.id for r in all_bullets(featured) if r.parent == "Old"]
    app = _app(recommended_bullets=[{"id": i, "text": ""} for i in [*old_ids, ID_KAFKA]])
    selected = {b.id for e in entry_options(featured, app) for b in e.bullets if b.selected}
    # One bullet added → the weakest PROJECT pick goes, not the job.
    assert selected == {*old_ids[:5], ID_KAFKA, ID_QUERY}


def test_resume_edits_show_up_without_a_restart(tmp_path, resume):
    path = tmp_path / "resume.yaml"
    path.write_text(Path(FIXTURE).read_text())
    settings = Settings(
        _env_file=None, database_path=str(tmp_path / "p.db"), master_resume_file=str(path)
    )
    app = ReviewApp(settings, get_storage(settings), resume)
    path.write_text(Path(FIXTURE).read_text().replace("Test Candidate", "Renamed"))
    os.utime(path, (1, 1))
    assert app.resume.name == "Renamed"
    path.write_text("name: [broken")
    os.utime(path, (2, 2))
    assert app.resume.name == "Renamed"  # invalid edit keeps the last good copy
