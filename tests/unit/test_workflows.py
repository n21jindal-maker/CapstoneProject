"""The two scheduled workflows (tasks 1.12 and 2.13): their shared contract cannot drift apart."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from src.weekly_loop.schedule_gate import CATCH_UP_WINDOW, SCHEDULED_CRON

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8"))


def triggers(wf: dict) -> dict:
    return wf.get("on") or wf[True]  # PyYAML reads the key `on` as the boolean True


def steps(wf: dict) -> list[dict]:
    (job,) = wf["jobs"].values()
    return job["steps"]


def step(wf: dict, name_part: str) -> dict:
    (found,) = [s for s in steps(wf) if name_part in s.get("name", "")]
    return found


def utc_minutes(cron: str) -> int:
    minute, hour, *_ = cron.split()
    return int(hour) * 60 + int(minute)


@pytest.fixture(scope="module")
def weekly() -> dict:
    return load("weekly-pulse")


@pytest.fixture(scope="module")
def ingestion() -> dict:
    return load("weekly-ingestion")


class TestSchedule:
    def test_the_scheduled_cron_is_monday_0900_ist(self, weekly):
        crons = [c["cron"] for c in triggers(weekly)["schedule"]]
        assert crons[0] == SCHEDULED_CRON
        assert SCHEDULED_CRON.split()[2:] == ["*", "*", "1"]  # every Monday
        assert utc_minutes(SCHEDULED_CRON) + 330 == 9 * 60  # UTC + 5:30 = 09:00 IST

    def test_the_catch_up_hits_come_three_and_six_hours_later(self, weekly):
        crons = [c["cron"] for c in triggers(weekly)["schedule"]]
        assert len(crons) == 3 and all(c.split()[2:] == ["*", "*", "1"] for c in crons)
        gaps = [utc_minutes(c) - utc_minutes(SCHEDULED_CRON) for c in crons]
        assert gaps == [0, 180, 360]
        assert timedelta(minutes=gaps[-1]) == CATCH_UP_WINDOW  # the last hit is the missed check

    def test_ingestion_runs_one_hour_before_the_pulse(self, weekly, ingestion):
        ing = triggers(ingestion)["schedule"][0]["cron"]
        assert ing.split()[2:] == ["*", "*", "1"]
        assert utc_minutes(ing) + 330 == 8 * 60  # 08:00 IST
        assert utc_minutes(SCHEDULED_CRON) - utc_minutes(ing) == 60

    def test_both_can_be_started_by_hand(self, weekly, ingestion):
        assert "workflow_dispatch" in triggers(weekly) and "workflow_dispatch" in triggers(
            ingestion
        )

    def test_nothing_runs_on_pushes_or_pull_requests(self, weekly, ingestion):
        for wf in (weekly, ingestion):
            assert not {"push", "pull_request", "pull_request_target"} & set(triggers(wf))


class TestSharedLock:
    def test_all_use_one_concurrency_group_that_never_cancels(self, weekly, ingestion):
        for wf in (weekly, ingestion, load("republish-pulse")):
            assert wf["concurrency"] == {"group": "groww-state", "cancel-in-progress": False}

    def test_the_pulse_job_outlasts_a_labelling_run(self, weekly):
        (job,) = weekly["jobs"].values()
        assert job["timeout-minutes"] >= 45


class TestSharedState:
    @pytest.mark.parametrize("name", ["weekly-pulse", "weekly-ingestion", "republish-pulse"])
    def test_both_restore_and_save_the_same_cache_family(self, name):
        wf = load(name)
        restore = next(s for s in steps(wf) if "cache/restore" in s.get("uses", ""))
        save = next(s for s in steps(wf) if "cache/save" in s.get("uses", ""))
        assert restore["with"]["key"].startswith("app-state-") and save["with"]["key"].startswith(
            "app-state-"
        )
        assert "app-state-" in restore["with"]["restore-keys"]
        assert restore["with"]["path"] == save["with"]["path"]
        assert "data/groww_loop.db" in save["with"]["path"] and "chroma_db" in save["with"]["path"]

    @pytest.mark.parametrize("name", ["weekly-pulse", "weekly-ingestion", "republish-pulse"])
    def test_both_back_the_state_up_as_a_90_day_artifact(self, name):
        upload = next(s for s in steps(load(name)) if "upload-artifact" in s.get("uses", ""))
        assert upload["with"]["name"] == "app-state" and upload["with"]["retention-days"] == 90
        assert upload["if"].startswith("always()")

    @pytest.mark.parametrize("name", ["weekly-pulse", "weekly-ingestion", "republish-pulse"])
    def test_both_fall_back_to_the_artifact_before_starting_empty(self, name):
        wf = load(name)
        fallback = step(wf, "artifact fallback")
        assert fallback["run"].strip() == "bash scripts/ci/restore_state_artifact.sh"
        assert (ROOT / "scripts" / "ci" / "restore_state_artifact.sh").exists()
        names = [s.get("name", "") for s in steps(wf)]
        assert names.index(fallback["name"]) > next(
            i for i, n in enumerate(names) if "cache" in n.lower() or "app state" in n.lower()
        )

    def test_the_artifact_script_looks_for_the_name_the_workflows_upload(self):
        script = (ROOT / "scripts" / "ci" / "restore_state_artifact.sh").read_text(encoding="utf-8")
        assert "name=app-state" in script and "expired == false" in script
        assert "\r\n" not in script  # bash must not see CRLF

    def test_the_weekly_job_never_starts_empty_by_accident(self, weekly):
        names = [s.get("name", "") for s in steps(weekly)]
        require = step(weekly, "Require saved state")
        assert (
            "state_missing" in require["run"]
            and "allow_fresh_state" in require["env"]["ALLOW_FRESH"]
        )
        assert names.index(require["name"]) < names.index(step(weekly, "Migrate database")["name"])

    def test_an_empty_state_is_never_saved(self, weekly):
        for s in (step(weekly, "Save state"), step(weekly, "Upload state backup")):
            assert "hashFiles('data/groww_loop.db') != ''" in s["if"]


class TestWeeklyJob:
    def test_the_loop_runs_only_when_the_gate_says_so(self, weekly):
        gate = step(weekly, "Gate")
        assert gate["id"] == "gate" and "should_run_weekly.py" in gate["run"]
        run = step(weekly, "Run the weekly loop")
        assert run["if"] == "steps.gate.outputs.action == 'run'"
        assert "run_weekly.py" in run["run"] and "--confirm" in run["run"]
        assert "$GITHUB_STEP_SUMMARY" in run["run"]

    def test_state_is_saved_even_when_the_run_fails_and_a_missed_week_fails_after_that(
        self, weekly
    ):
        names = [s.get("name", "") for s in steps(weekly)]
        missed = step(weekly, "Fail a missed week")
        assert missed["if"] == "always() && steps.gate.outputs.action == 'missed'"
        assert names.index(missed["name"]) > names.index(
            step(weekly, "Upload state backup")["name"]
        )
        assert names.index(step(weekly, "Save state")["name"]) > names.index(
            step(weekly, "Run the weekly loop")["name"]
        )

    def test_scripts_use_flags_that_exist(self, weekly):
        run_weekly = (ROOT / "scripts" / "run_weekly.py").read_text(encoding="utf-8")
        gate = (ROOT / "scripts" / "should_run_weekly.py").read_text(encoding="utf-8")
        for flag in ("--trigger", "--confirm", "--summary-file"):
            assert flag in run_weekly
        for flag in ("--event", "--cron", "--output"):
            assert flag in gate

    def test_production_settings(self, weekly):
        (job,) = weekly["jobs"].values()
        # Production, not development: development turns on SQL echo, which would print review text
        # (statements with their parameters) into a public Actions log.
        assert job["env"]["APP_ENV"] == "production"
        assert job["env"]["MCP_SERVER_URL"] == "${{ secrets.MCP_SERVER_URL }}"

    def test_secrets_are_checked_but_never_printed(self, weekly):
        for s in steps(weekly):
            run = s.get("run", "")
            if "HASH_SECRET" in run or "API_KEY" in run:
                assert 'echo "$' not in run and "echo $" not in run
        assert "no LLM key is set" in step(weekly, "Check required secrets")["run"]

    def test_a_manual_dispatch_can_allow_a_fresh_state_once(self, weekly):
        inputs = triggers(weekly)["workflow_dispatch"]["inputs"]
        assert (
            inputs["allow_fresh_state"]["type"] == "boolean"
            and inputs["allow_fresh_state"]["default"] is False
        )

    def test_it_can_read_artifacts_but_not_write_the_repo(self, weekly):
        assert weekly["permissions"] == {"contents": "read", "actions": "read"}


class TestManualDispatchInput:
    def test_a_dispatch_defaults_to_the_safe_preview(self, weekly):
        trigger = triggers(weekly)["workflow_dispatch"]["inputs"]["trigger"]
        assert trigger["type"] == "choice" and trigger["options"] == ["manual", "catch_up"]
        assert trigger["default"] == "manual"  # publishing a missed week must be chosen on purpose

    def test_the_gate_receives_the_choice(self, weekly):
        gate = step(weekly, "Gate")
        assert gate["env"]["DISPATCH_TRIGGER"] == "${{ inputs.trigger }}"
        assert '--dispatch-trigger "$DISPATCH_TRIGGER"' in gate["run"]

    def test_the_runner_accepts_every_trigger_the_gate_can_return(self):
        run_weekly = (ROOT / "scripts" / "run_weekly.py").read_text(encoding="utf-8")
        assert '"scheduled", "catch_up", "manual"' in run_weekly


class TestRepublishWorkflow:
    """The operator action behind POST /api/pulses/{id}/republish, run as a dispatched workflow (task 2.18)."""

    @pytest.fixture(scope="class")
    def wf(self) -> dict:
        return load("republish-pulse")

    def test_it_only_runs_when_dispatched(self, wf):
        assert set(triggers(wf)) == {
            "workflow_dispatch"
        }  # never on a schedule, a push or a pull request

    def test_the_inputs(self, wf):
        inputs = triggers(wf)["workflow_dispatch"]["inputs"]
        assert inputs["pulse_id"]["required"] is True and inputs["pulse_id"]["type"] == "string"
        assert inputs["docs_confirmed_absent"]["type"] == "boolean"
        assert (
            inputs["docs_confirmed_absent"]["default"] is False
        )  # the unsafe answer must be chosen

    def test_inputs_reach_the_shell_through_env_not_inline(self, wf):
        for s in steps(wf):
            assert "${{ inputs" not in s.get(
                "run", ""
            )  # no expression injection from a typed input

    def test_the_pulse_id_is_checked_before_anything_else(self, wf):
        first = steps(wf)[0]
        assert "UUID" in first["run"] and first["env"]["PULSE_ID"] == "${{ inputs.pulse_id }}"

    def test_it_never_starts_from_an_empty_state(self, wf):
        names = [s.get("name", "") for s in steps(wf)]
        require = step(wf, "Require saved state")
        assert "state_missing" in require["run"] and "allow_fresh_state" not in require["run"]
        assert names.index(require["name"]) < names.index(step(wf, "Migrate database")["name"])

    def test_it_runs_the_republish_script_against_the_app_database_on_purpose(self, wf):
        run = step(wf, "Republish")
        assert "republish_pulse.py" in run["run"] and "--confirm" in run["run"]
        assert run["env"]["DOCS_CONFIRMED_ABSENT"] == "${{ inputs.docs_confirmed_absent }}"
        script = (ROOT / "scripts" / "republish_pulse.py").read_text(encoding="utf-8")
        for flag in ("--pulse-id", "--confirm", "--docs-confirmed-absent", "--summary-file"):
            assert flag in script

    def test_it_fetches_and_regenerates_nothing(self, wf):
        text = (WORKFLOWS / "republish-pulse.yml").read_text(encoding="utf-8")
        assert "run_weekly" not in text and "run_ingestion" not in text
        assert "OPENAI_API_KEY" not in text and "GEMINI_API_KEY" not in text  # no model is needed

    def test_the_state_is_saved_even_when_the_republish_fails(self, wf):
        for name in ("Save state", "Upload state backup"):
            assert step(wf, name)["if"] == "always() && hashFiles('data/groww_loop.db') != ''"


class TestHashSecretIsOptional:
    """HASH_SECRET is used when set, and a fixed public value otherwise (never random, never required)."""

    FALLBACK = "${{ secrets.HASH_SECRET || 'ci-only-not-a-real-secret' }}"

    @pytest.mark.parametrize("name", ["weekly-pulse", "republish-pulse"])
    def test_the_secret_is_optional_with_a_fixed_fallback(self, name):
        (job,) = load(name)["jobs"].values()
        assert job["env"]["HASH_SECRET"] == self.FALLBACK

    def test_both_workflows_use_the_same_fallback_so_their_hashes_agree(self):
        values = {
            next(iter(load(n)["jobs"].values()))["env"]["HASH_SECRET"]
            for n in ("weekly-pulse", "republish-pulse")
        }
        assert len(values) == 1

    @pytest.mark.parametrize("name", ["weekly-pulse", "republish-pulse"])
    def test_nothing_checks_that_it_is_set(self, name):
        for s in steps(load(name)):
            assert "HASH_SECRET is not set" not in s.get("run", "")

    @pytest.mark.parametrize("name", ["weekly-pulse", "republish-pulse"])
    def test_the_fallback_is_a_constant_never_per_run(self, name):
        text = (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8")
        line = next(ln for ln in text.splitlines() if ln.strip().startswith("HASH_SECRET:"))
        assert "run_id" not in line and "run_number" not in line and "uuid" not in line.lower()

    def test_the_fallback_is_accepted_by_a_production_app(self):
        """Production refuses only the development default, so the CI fallback must be a different value."""
        from src.core.config import DEV_HASH_SECRET, Settings

        assert DEV_HASH_SECRET != "ci-only-not-a-real-secret"
        settings = Settings(app_env="production", hash_secret="ci-only-not-a-real-secret")
        assert settings.is_production and settings.hash_secret == "ci-only-not-a-real-secret"
