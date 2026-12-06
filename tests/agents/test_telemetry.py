"""Failed model calls are recorded with what failed, not dropped."""
import uuid

import botocore.exceptions

from agents import telemetry


def _capture(monkeypatch) -> list[dict]:
    rows = []
    monkeypatch.setattr(telemetry, "log_call", lambda **kw: rows.append(kw))
    return rows


def test_a_failed_call_is_recorded_with_its_service_code(monkeypatch):
    rows = _capture(monkeypatch)
    rec = telemetry.ModelCallRecorder("plan", "grounder", "zai.glm-5", None)
    run = uuid.uuid4()
    rec.on_chat_model_start({}, [], run_id=run)
    rec.on_llm_error(botocore.exceptions.ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Converse"),
        run_id=run)

    assert len(rows) == 1
    assert rows[0]["error"] == "ClientError:ThrottlingException"
    assert rows[0]["role"] == "grounder" and rows[0]["latency_ms"] is not None


def test_an_error_without_a_service_code_is_named_by_its_class():
    assert telemetry.error_kind(TimeoutError("t")) == "TimeoutError"


def test_evals_do_not_write_production_telemetry(monkeypatch):
    import importlib

    import evals.grounder_eval

    monkeypatch.setattr(telemetry, "ENABLED", True)
    importlib.reload(evals.grounder_eval)
    assert telemetry.ENABLED is False

    monkeypatch.setattr(telemetry.db, "execute",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("wrote")))
    telemetry.log_call(workflow="plan", role="grounder", model_id="m")
