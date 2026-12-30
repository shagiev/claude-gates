"""Стоимость ревью: остановка ДО траты (docs/2026-12-23-review-cost-design.md, S1–S10, E1–E7)."""
import hashlib
import json
import shlex
from types import SimpleNamespace

import pytest

import codex_review_gate as g

_REAL_RUN_CERTIFIED = g.run_certified_reviewer
_CLEAN = "Verdict: approve\n\nNo material findings.\n"
_HIGH = "Verdict: needs-attention\n\n- [high] дыра (a.py:1)\n"
_MEDIUM = "Verdict: needs-attention\n\n- [medium] мелочь (a.py:1)\n"
_WEIRD = "Verdict: needs-attention\n\n- [catastrophic] непонятно (a.py:1)\n"


def _cert(provider):
    return next(c for c in g.load_reviewer_certifications()[1]
                if c.provider == provider and c.status == "certified" and "blocking" in c.roles)


@pytest.fixture()
def panel(tmp_path, monkeypatch):
    """Панель из двух подставных ревьюеров: answers[provider] = текст либо (статус, причина)."""
    for name, value in (("working_tree_clean", lambda: True),
                        ("_resolve_baseline_gate", lambda head: ("HEAD~1", 0)),
                        ("_ladder_check", lambda baseline: 0),
                        ("_empirical_gate", lambda baseline, head: 0),
                        ("_empirical_config", lambda root, ref: ("absent", None, 600))):
        monkeypatch.setattr(g, name, value)
    certs = (_cert("codex"), _cert("cursor"))
    monkeypatch.setattr(g, "resolve_portable_review_plan", lambda profile: (certs, ""))
    state = SimpleNamespace(answers={"codex": _CLEAN, "cursor": _CLEAN}, calls=[])

    def run(cert, _base, _head):
        state.calls.append(cert.provider)
        ans = state.answers[cert.provider]
        ok = isinstance(ans, str)
        return g.ReviewerRun("blocking", cert.provider, cert.requested_model, cert.actual_models,
                             cert.family, cert.certification_id, "ok" if ok else ans[0],
                             verdict=g.parse_review_output(ans) if ok else None,
                             detail="" if ok else ans[1])

    monkeypatch.setattr(g, "run_certified_reviewer", run)
    return state


def _series(**kw):
    led = {"baseline": g._resolve_commit("HEAD~1"), "rounds": 0, "findings": {}, **kw}
    g.save_findings_ledger(led)
    return led


def _led():
    return g.load_findings_ledger(None)


def _no_approval():
    assert not g.PANEL_EVIDENCE.exists(), "evidence без обоих ревьюеров"
    assert not list(g.LEDGER_DIR.glob("*.json")), "кэш без обоих ревьюеров"
    assert not g.GATE_BASELINE.exists()


_FIXED = {"severity": "high", "title": "старое", "status": "fixed", "reason": "починено",
          "dup_of": None, "disputes": 0, "round": 1, "provider": "codex"}


# ═══ Р1 ═══

@pytest.mark.parametrize("answer", [_HIGH, _WEIRD])
def test_s1_e2_e3_blocking_first_reviewer_stops_the_panel(panel, answer):
    panel.answers["codex"] = answer
    assert g.check_reviewed_cli() == 2
    assert panel.calls == ["codex"]
    assert _led()["rounds"] == 1
    assert [f["status"] for f in _led()["findings"].values()] == ["open"]
    _no_approval()


@pytest.mark.parametrize("first", [_CLEAN, _MEDIUM])
def test_s2_non_blocking_first_reviewer_runs_the_second(panel, first):
    panel.answers["codex"] = first
    assert g.check_reviewed_cli() == 0
    assert panel.calls == ["codex", "cursor"]
    assert g.PANEL_EVIDENCE.exists()


def test_s2_second_reviewer_still_blocks(panel):
    panel.answers["cursor"] = _HIGH
    assert g.check_reviewed_cli() == 2
    assert panel.calls == ["codex", "cursor"]
    _no_approval()


@pytest.mark.parametrize("status", ["unavailable", "timeout", "invalid"])
def test_s3_failed_first_reviewer_stops_the_panel(panel, status):
    panel.answers["codex"] = (status, "квота")
    assert g.check_reviewed_cli() == 2
    assert panel.calls == ["codex"]
    assert _led()["rounds"] == 0 and _led().get("late_failures", 0) == 0
    _no_approval()


def test_e1_early_stop_keeps_adjudications_unconfirmed(panel):
    _series(rounds=1, findings={"F1": dict(_FIXED)}, needs_review_round=True, last_adj_ts=1.0)
    panel.answers["codex"] = _HIGH
    assert g.check_reviewed_cli() == 2
    assert _led()["needs_review_round"] is True


def test_early_stop_never_allows_whatever_the_ledger_decides(panel, monkeypatch):
    """Запрет не зависит от решения по находкам: `allow` при одном ревьюере невозможен."""
    monkeypatch.setattr(g, "convergence_decision", lambda led: ("allow", ""))
    panel.answers["codex"] = _HIGH
    assert g.check_reviewed_cli() == 2
    assert panel.calls == ["codex"]
    _no_approval()


@pytest.mark.parametrize("who", ["codex", "cursor"])
@pytest.mark.parametrize("tag", ["DUP", "DISPUTE"])
@pytest.mark.parametrize("status", ["fixed", "refuted", "residual-failsafe", "resolved-by-user",
                                    "resolved-by-arbiter"])
def test_blocking_finding_on_a_closed_root_always_blocks(panel, status, tag, who):
    """DUP от ВТОРОГО ревьюера на закрытую арбитром находку сворачивался тихо: `allow` + evidence."""
    closed = dict(_FIXED, status=status)
    if status == "resolved-by-arbiter":
        closed.update(arbiter_verdict="proposal-confirmed", confirmed_by="operator",
                      arbiter_proposal="refuted", arbiter_model="m")
    _series(rounds=1, findings={"F1": closed})
    panel.answers[who] = f"Verdict: needs-attention\n\n- [high] [{tag}:F1] старое (a.py:1)\n"
    assert g.check_reviewed_cli() == 2
    assert "open" in [f["status"] for f in _led()["findings"].values()]
    _no_approval()


# ═══ Р2 ═══

@pytest.mark.parametrize("status", ["unavailable", "timeout", "invalid"])
def test_s9_failed_second_reviewer_blocks_and_is_counted(panel, status):
    panel.answers["cursor"] = (status, "обрыв связи")
    assert g.check_reviewed_cli() == 2
    assert _led()["rounds"] == 0 and _led()["late_failures"] == 1
    _no_approval()
    assert g.check_reviewed_cli() == 2
    assert panel.calls == ["codex", "cursor"] * 2
    assert _led()["late_failures"] == 2


def test_s4_cap_is_checked_before_paying(panel, capsys):
    _series(rounds=g.HARD_CAP_ROUNDS, findings={"F1": dict(_FIXED)})
    assert g.check_reviewed_cli() == 2
    assert panel.calls == []
    assert "rounds-extend" in capsys.readouterr().err
    _no_approval()


def test_s10_repeated_second_reviewer_failures_hit_the_cap(panel, monkeypatch):
    monkeypatch.setattr(g, "HARD_CAP_ROUNDS", 2)
    panel.answers["cursor"] = ("unavailable", "обрыв")
    for _ in range(3):
        assert g.check_reviewed_cli() == 2
    assert panel.calls == ["codex", "cursor"] * 2
    assert _led()["rounds"] == 0


def test_s5_extension_buys_exactly_one_round(panel):
    _series(rounds=g.HARD_CAP_ROUNDS + 10)            # серия, начатая до введения предела
    assert g.main(["rounds-extend", "--operator-confirmed", "нужен", "ещё", "раунд"]) == 0
    panel.answers["cursor"] = _HIGH
    assert g.check_reviewed_cli() == 2
    assert panel.calls == ["codex", "cursor"]
    assert g.check_reviewed_cli() == 2
    assert panel.calls == ["codex", "cursor"], "второй раунд прошёл по одному продлению"
    assert "rounds-extend" in g.AUDIT_LOG.read_text()


@pytest.mark.parametrize("argv", [["причина"], ["--operator-confirmed"],
                                  ["--operator-confirmed", "  "]])
def test_s5_extension_needs_flag_and_reason(panel, argv):
    _series(rounds=g.HARD_CAP_ROUNDS)
    assert g.main(["rounds-extend", *argv]) != 0
    assert g.check_reviewed_cli() == 2 and panel.calls == []


def test_extension_without_audit_does_not_take_effect(panel, monkeypatch):
    _series(rounds=g.HARD_CAP_ROUNDS)

    def broken(_msg):
        raise OSError("диск полон")
    monkeypatch.setattr(g, "audit", broken)
    with pytest.raises(OSError):
        g.main(["rounds-extend", "--operator-confirmed", "причина"])
    assert not _led().get("extra_rounds")


def test_extension_of_a_corrupt_series_is_refused(panel, capsys):
    _series(rounds=-1)
    assert g.rounds_extend_cli(["--operator-confirmed", "причина"]) == 2
    assert "повреждён" in capsys.readouterr().err
    assert not g.AUDIT_LOG.exists() or "rounds-extend" not in g.AUDIT_LOG.read_text()


def test_series_corrupted_during_the_run_blocks(panel, monkeypatch):
    """Журнал испортили, пока шла панель: отказ второго ревьюера записать некуда → блок."""
    real = g.run_certified_reviewer

    def run(cert, *a):
        if cert.provider == "cursor":
            _series(rounds=-1)
        return real(cert, *a)

    monkeypatch.setattr(g, "run_certified_reviewer", run)
    panel.answers["cursor"] = ("timeout", "обрыв")
    assert g.check_reviewed_cli() == 2
    assert _led() is None
    _no_approval()


def test_s5_extension_is_refused_before_the_cap(panel):
    """Иначе продления копились бы впрок, и предел перестал бы что-либо значить."""
    _series(rounds=1)
    assert g.main(["rounds-extend", "--operator-confirmed", "впрок"]) == 2
    assert _led().get("extra_rounds", 0) == 0


def test_e4_new_series_starts_without_extensions(panel):
    _series(baseline="old", rounds=8, late_failures=3, extra_rounds=5)
    led = g.load_findings_ledger("HEAD~1")
    assert not led.get("extra_rounds") and not led.get("late_failures") and led["rounds"] == 0


@pytest.mark.parametrize("field", ["rounds", "late_failures", "extra_rounds"])
@pytest.mark.parametrize("bad", [-1, True, "3", None, 1.5])
def test_corrupt_counters_fail_closed(panel, field, bad):
    _series(**{field: bad})
    assert _led() is None
    assert g.check_reviewed_cli() == 2 and panel.calls == []


def test_valid_cache_is_free_and_ignores_the_cap(panel):
    assert g.check_reviewed_cli() == 0
    led = _led()
    led["rounds"] = g.HARD_CAP_ROUNDS
    g.save_findings_ledger(led)
    panel.calls.clear()
    assert g.check_reviewed_cli() == 0 and panel.calls == []


# ═══ Р4 ═══

_D1 = "# Дизайн\n## Альтернативы\n- как есть\n## Сценарии\n- S1\n"
_D2 = _D1 + "## Миграция\nDROP TABLE orders\n"


@pytest.fixture()
def design(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    monkeypatch.setattr(g, "REPO_ROOT", root)
    monkeypatch.setattr(g, "review_input_empty", lambda *a, **k: None)

    def review(text, *extra, answer=_HIGH):
        (root / "docs/d.md").write_text(text)
        script = 'printf "%s\\n" "$@" > ' + shlex.quote(str(tmp_path / "seen")) \
            + "; printf %s " + shlex.quote(answer)
        monkeypatch.setenv("CODEX_COMPANION_CMD", shlex.join(["bash", "-c", script, "--"]))
        (tmp_path / "seen").write_text("")
        rc = g.main(["companion-review", "--design-file", "docs/d.md", *extra, "фокус"])
        return rc, (tmp_path / "seen").read_text()

    return review


def test_s6_e7_second_round_verifies_the_changes(design):
    rc, seen = design(_D1)
    assert rc == 0 and "VERIFICATION ROUND" not in seen
    rc, seen = design(_D2)
    assert rc == 0 and "VERIFICATION ROUND" in seen
    assert "+DROP TABLE orders" in seen                    # дифф с прошлым текстом
    assert _D2.strip() in seen                             # и полный новый текст
    assert "дыра (a.py:1)" in seen                         # и прошлые замечания
    sha = hashlib.sha256(_D2.encode()).hexdigest()
    assert g._design_receipts()["docs/d.md"]["sha256"] == sha


def test_s6_third_round_needs_a_reason(design, capsys):
    design(_D1)
    design(_D2)
    rc, seen = design(_D2 + "x\n")
    assert rc == 2 and seen == "" and "--extra-round" in capsys.readouterr().err
    rc, seen = design(_D2 + "x\n", "--extra-round", " ")
    assert rc == 2 and seen == ""
    rc, seen = design(_D2 + "x\n", "--extra-round", "новая миграция")
    assert rc == 0 and "--extra-round" not in seen and "новая миграция" not in seen
    assert "design-extra-round" in g.AUDIT_LOG.read_text()


def test_design_path_spellings_share_one_cycle(design):
    assert g._review_artifact_key(["--design-file", "./docs/d.md"]) == \
        g._review_artifact_key(["--design-file", "docs/d.md"])


@pytest.mark.parametrize("answer", ["", "You have hit your usage limit"])
def test_e5_outage_spends_nothing_and_keeps_the_text(design, answer):
    design(_D1)
    design(_D2, answer=answer)
    rc, seen = design(_D2)
    assert rc == 0 and "VERIFICATION ROUND" in seen and "+DROP TABLE orders" in seen


@pytest.mark.parametrize("broken", [None, "{", "[]", '{"text": 5}'])
def test_e6_lost_text_means_a_full_round(design, broken):
    design(_D1)
    p = g._design_last_path("docs/d.md")
    p.unlink() if broken is None else p.write_text(broken)
    rc, seen = design(_D2)
    assert rc == 0 and "VERIFICATION ROUND" not in seen and _D2.strip() in seen


def test_text_of_another_cycle_means_a_full_round(design):
    design(_D1)
    p = g._design_last_path("docs/d.md")
    p.write_text(json.dumps({**json.loads(p.read_text()), "artifact": "design:docs/d.md:другой"}))
    rc, seen = design(_D2)
    assert rc == 0 and "VERIFICATION ROUND" not in seen


def test_stored_review_is_redacted(design):
    design(_D1, answer=_HIGH + "api_key=sk-ant-abcdefghijklmnopqrstuvwx\n")
    p = g._design_last_path("docs/d.md")
    assert "sk-ant-abc" not in p.read_text() and "дыра (a.py:1)" in json.loads(p.read_text())["review"]
    assert p.stat().st_mode & 0o077 == 0


def test_late_previous_finding_is_not_lost(design):
    """Обрезанный список замечаний выглядел бы полным, а промпт запрещает новые возражения."""
    filler = "".join(f"- [low] мелочь {i} (a.py:{i})\n" for i in range(900))
    design(_D1, answer="Verdict: needs-attention\n\n" + filler + "- [high] последняя (z.py:9)\n")
    _rc, seen = design(_D2)
    assert "последняя (z.py:9)" in seen


def test_too_long_previous_review_means_a_full_round(design):
    design(_D1)
    p = g._design_last_path("docs/d.md")
    rec = json.loads(p.read_text())
    p.write_text(json.dumps({**rec, "review": "x " * g._DESIGN_SNAPSHOT_MAX}))
    rc, seen = design(_D2)
    assert rc == 0 and "VERIFICATION ROUND" not in seen


def test_blank_extra_round_reason_is_refused_from_the_first_round(design):
    rc, seen = design(_D1, "--extra-round", " ")
    assert rc == 2 and seen == ""


def test_extra_round_is_design_only(design):
    assert g.main(["companion-review", "--extra-round", "хочу", "фокус"]) != 0


# ═══ Р6 ═══

def test_s7_failure_reason_reaches_the_audit_redacted(panel):
    panel.answers["codex"] = ("unavailable", "обрыв api_key=sk-ant-abcdefghijklmnopqrstuvwx " + "я" * 900)
    g.check_reviewed_cli()
    line = next(ln for ln in g.AUDIT_LOG.read_text().splitlines() if "review-run" in ln)
    assert "обрыв" in line and "sk-ant-abc" not in line and len(line) < 600


def test_s7_failed_review_is_an_error_in_telemetry(monkeypatch):
    seen = []
    monkeypatch.setattr(g, "_telemetry_write", seen.append)
    monkeypatch.setattr(g, "_run_text_reviewer", lambda cert, role, *a: g.ReviewerRun(
        role, cert.provider, cert.requested_model, (), cert.family, cert.certification_id,
        "unavailable", detail="x"))
    _REAL_RUN_CERTIFIED(_cert("codex"), "HEAD~1", "HEAD")
    assert [(e["phase"], e["outcome"]) for e in seen] == [("reviewer_call", "error")]


_CLAUDE_ERROR = json.dumps({"usage": {"filler": "x y " * 200}, "is_error": True,
                            "result": "Failed to authenticate: OAuth session expired"})


@pytest.mark.parametrize("code,stdout,reason", [
    (1, _CLAUDE_ERROR, "OAuth session expired"), (0, _CLAUDE_ERROR, "OAuth session expired"),
    (1, "обрыв", "обрыв"), (0, "Verdict: approve", "не JSON"), (0, "[]", "не JSON"),
])
def test_s7_failed_claude_reports_the_reason(monkeypatch, code, stdout, reason):
    cert = _cert("claude")
    monkeypatch.setattr(g, "_resolve_claude_bin", lambda: "/bin/echo")
    monkeypatch.setattr(g, "_managed_policy_present", lambda: None)
    monkeypatch.setattr(g.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=code, stdout=stdout, stderr=""))
    text, _m, detail, _u, status = g.run_claude_review_text(
        "diff", requested_model=cert.requested_model, prompt="p")
    assert text is None and status == "invalid" and reason in detail


@pytest.mark.parametrize("cmd,expected", [
    ("sed -n 1p skills/design-review/x.py", False),
    ("sed -n 1p a/multi-item/x.py", False),
    ("sed -i s/a/b/ app/x.py", True), ("sed -Ei s/a/b/ app/x.py", True),
    ("sed -E -i s/a/b/ app/x.py", True), ("sed --in-place s/a/b/ app/x.py", True),
    ("sed s/a/b/ -i app/x.py", True), ("sed -i.bak s/a/b/ app/x.py", True),
    ("sed -i'' s/a/b/ app/x.py", True), ('sed "-i" s/a/b/ app/x.py', True),
    # GNU принимает любое однозначное сокращение длинной опции
    ("sed --i s/a/b/ app/x.py", True), ("sed --in-pl s/a/b/ app/x.py", True),
    ("sed --in-plac=.bak s/a/b/ app/x.py", True), ("sed --silent 1p app/x.py", False),
])
def test_s8_only_a_real_in_place_flag_is_a_mutation(cmd, expected):
    assert bool(g._SED_I_RE.search(cmd)) is expected
