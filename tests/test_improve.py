"""End-user offline evaluation, SOP staging, and release replay boundaries."""

import json
from pathlib import Path

import pytest

from zero_agent.evaluation.improve import main
from zero_agent.release import CandidateStore, propose_candidate


@pytest.fixture
def home(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("memory_dir: ./memory\nextensions:\n  home: ./home\n", encoding="utf-8")
    monkeypatch.setenv("ZA_CONFIG_PATH", str(config))
    monkeypatch.delenv("ZA_RELEASE_ROOT", raising=False)
    monkeypatch.delenv("ZA_RELEASE_REPLAY_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_offline_exercises_correction_conflicts_and_forgetting_without_live_state(home, capsys):
    profile = home / "memory/user_profile.md"
    profile.parent.mkdir()
    profile.write_text("private profile", encoding="utf-8")
    assert main(["--offline", "--json"]) == 0
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["mode"] == "offline" and report["passed"] is True
    cases = {case["name"]: case for case in report["cases"]}
    assert cases["profile_correction"]["observed"]["stale_write_rejected"] is True
    assert cases["scope_correction"]["observed"]["stale_write_rejected"] is True
    assert cases["scope_correction"]["observed"]["other_task"] == "person"
    assert cases["forget"]["observed"]["retained_unrelated"] is True
    assert cases["forget"]["observed"]["in_prompt"] is False
    assert report["summary"]["failed"] == 0
    assert not (home / "home").exists()
    assert list(profile.parent.iterdir()) == [profile]
    assert profile.read_text(encoding="utf-8") == "private profile"
    assert "private profile" not in output


def test_weekly_drafts_follow_project_rules_then_revert_on_withdrawal(home, capsys):
    assert main(["--offline", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    cases = {case["name"]: case["observed"] for case in report["cases"]}
    a = cases["scope_a_risk"]
    b = cases["scope_b_unchanged"]
    after = cases["withdrawal_restores_global"]
    assert a["group_by"] == "risk" and b["group_by"] == "person"
    assert after["group_by"] == "person" and after["delivery"] == "draft"
    assert after["stored_override"] is False
    assert a["artifact_sha256"] != after["artifact_sha256"]
    assert a["source"] == "fixture" and not a["grouping_errors"]


def test_supplied_draft_is_graded_against_bundled_rules_without_echoing_text(home, capsys):
    draft = home / "bad.md"
    draft.write_text("## 张三\n- 登录改版\n- private material", encoding="utf-8")
    assert main(["--offline", "--draft", f"scope_a_risk={draft}", "--json"]) == 1
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["summary"]["failed"] == 1 and report["passed"] is False
    case, = [c for c in report["cases"] if not c["passed"]]
    assert case["name"] == "scope_a_risk" and case["observed"]["source"] == "supplied"
    assert "wrong_section:登录改版->进度风险" in case["observed"]["grouping_errors"]
    assert "private material" not in output
    assert not (home / "home").exists()


def test_improve_stages_only_for_observed_failures_and_never_updates_live_sops(home, capsys):
    live = home / "memory/sops/weekly.md"
    live.parent.mkdir(parents=True)
    live.write_text("existing SOP", encoding="utf-8")
    source = home / "weekly.md"
    source.write_text("# Group A by risk\nKeep drafts local.", encoding="utf-8")
    draft = home / "bad.md"
    draft.write_text("## 张三\n- private draft", encoding="utf-8")
    args = ["--offline", "--json", "--propose", f"scope_a_risk={source}"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["proposals"] == []
    assert not (home / "home").exists()

    assert main([*args, "--draft", f"scope_a_risk={draft}"]) == 1
    report = json.loads(capsys.readouterr().out)
    proposal, = report["proposals"]
    store = CandidateStore.from_config()
    record, = store.records()
    assert record.id == proposal["id"] and record.status == "staged"
    assert record.kind == "sop" and not record.verification
    assert Path(record.targets[0]["path"]) == live.resolve()
    staged = store.stage_path_for(record, record.targets[0]["stage"])
    assert staged.read_bytes() == source.read_bytes()
    assert "scope_a_risk" in record.notes and "grouping_errors" in record.notes
    assert "private draft" not in record.notes
    assert live.read_text(encoding="utf-8") == "existing SOP"


@pytest.mark.parametrize("bad", ["unknown=good.md", "scope_b_unchanged=empty.md",
                                 "scope_b_unchanged=missing.md", "scope_b_unchanged=config.yaml"])
def test_invalid_candidate_batch_does_not_leave_partial_proposals(home, capsys, bad):
    (home / "good.md").write_text("# Candidate", encoding="utf-8")
    (home / "empty.md").write_text("  ", encoding="utf-8")
    (home / "bad.md").write_text("# Stale", encoding="utf-8")
    assert main(["--offline", "--draft", "scope_a_risk=bad.md",
                 "--propose", "scope_a_risk=good.md", "--propose", bad]) == 2
    assert "--propose" in capsys.readouterr().err
    assert not (home / "home").exists()


def test_proposals_use_runtime_memory_path_without_yaml(home, capsys, monkeypatch):
    import zero_agent.evaluation.improve as improve

    monkeypatch.delenv("ZA_CONFIG_PATH")
    monkeypatch.setattr(improve, "default_config_path", lambda: home / "absent.yaml")
    monkeypatch.setenv("ZA_MEMORY_DIR", "runtime-memory")
    monkeypatch.setenv("ZA_RELEASE_ROOT", str(home / "candidates"))
    (home / "weekly.md").write_text("# Candidate")
    (home / "bad.md").write_text("# Incomplete")
    assert main(["--offline", "--draft", "scope_a_risk=bad.md",
                 "--propose", "scope_a_risk=weekly.md"]) == 1
    record, = CandidateStore(root=home / "candidates").records()
    assert record.target_paths() == [home / "runtime-memory/sops/weekly.md"]


def test_offline_staging_and_configured_replay_do_not_need_live_credentials(home, capsys, monkeypatch):
    monkeypatch.delenv("ZA_TEST_IMPROVE_LIVE_KEY", raising=False)
    live = home / "config.yaml"
    with live.open("a") as handle:
        handle.write(
            "llm_backends:\n  live:\n    provider: openai\n    model: live-model\n"
            "    api_key: ${ZA_TEST_IMPROVE_LIVE_KEY}\n",
        )
    (home / "weekly.md").write_text("# Candidate")
    (home / "bad.md").write_text("# Incomplete")
    assert main(["--offline", "--json", "--draft", "scope_a_risk=bad.md",
                 "--propose", "scope_a_risk=weekly.md"]) == 1
    proposal, = json.loads(capsys.readouterr().out)["proposals"]
    store = CandidateStore.from_config()
    record = store.get(proposal["id"])
    assert record.target_paths() == [home / "memory/sops/weekly.md"]

    replay_config = home / "replay.yaml"
    replay_config.write_text("llm_backends: {}\n")
    store.stage_path_for(record, record.targets[0]["stage"]).write_text("changed")
    assert main(["--replay", record.id, "--replay-config", str(replay_config), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["replay"]["status"] == "verification_failed"


def test_invalid_later_sop_target_is_rejected_before_staging(home, capsys):
    sops = home / "memory/sops"
    sops.mkdir(parents=True)
    (sops / "monthly.md").mkdir()
    for name in ("weekly", "monthly", "bad"):
        (home / f"{name}.md").write_text("# Incomplete")
    argv = ["--offline", "--draft", "scope_a_risk=bad.md",
            "--draft", "scope_b_unchanged=bad.md",
            "--propose", "scope_a_risk=weekly.md",
            "--propose", "scope_b_unchanged=monthly.md"]
    assert main(argv) == 2
    assert "--propose" in capsys.readouterr().err
    assert CandidateStore.from_config().records() == []


def test_real_verification_is_explicit_and_a_failed_gate_overrides_green_offline_cases(home, capsys):
    store = CandidateStore.from_config()
    source = home / "weekly.md"
    source.write_text("# New SOP", encoding="utf-8")
    record = propose_candidate(store, kind="sop", name="weekly", source=source)
    replay_config = home / "replay.yaml"
    replay_config.write_text("llm_backends: {}\n", encoding="utf-8")
    replay = ["--replay", record.id, "--replay-config", str(replay_config)]
    assert main(["--offline", *replay]) == 2
    assert "--offline" in capsys.readouterr().err
    assert store.get(record.id).status == "staged"
    store.stage_path_for(record, record.targets[0]["stage"]).write_text(
        "tampered private bytes", encoding="utf-8",
    )
    assert main([*replay, "--json"]) == 1
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["mode"] == "offline+replay"
    assert not report["passed"] and report["summary"]["failed"] == 0
    assert report["replay"]["status"] == "verification_failed"
    assert report["replay"]["passed"] is False
    assert "hash" in report["replay"]["error"]
    assert "tampered private bytes" not in output
    assert store.get(record.id).status == "verification_failed"
    assert not (home / "memory/sops/weekly.md").exists()


def test_replay_cannot_use_live_config_or_fall_back_to_it(home, capsys):
    args = ["--replay", "rel-unknown"]
    for extra in ([], ["--replay-config", "config.yaml"]):
        assert main([*args, *extra]) == 2
        assert "--replay-config" in capsys.readouterr().err
    assert not (home / "home").exists()


def test_invalid_config_does_not_disclose_contents_or_stage_in_default_home(home, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(home))
    (home / "config.yaml").write_text("api_key: [private-content", encoding="utf-8")
    (home / "weekly.md").write_text("# New SOP", encoding="utf-8")
    (home / "draft.md").write_text("# Incomplete", encoding="utf-8")
    assert main(["--offline", "--draft", "scope_a_risk=draft.md",
                 "--propose", "scope_a_risk=weekly.md"]) == 2
    err = capsys.readouterr().err
    assert "config" in err and "private-content" not in err
    assert not (home / ".zeroagent").exists()
