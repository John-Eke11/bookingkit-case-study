"""Opens of the coming-soon previews, and messages to Luke."""
import pytest
from fastapi.testclient import TestClient

from main import app

client = TestClient(app)


@pytest.mark.db
def test_opens_are_counted_and_messages_to_luke_are_kept(rollback_db):
    before = {o["feature"]: o["opens"] for o in client.get("/api/interest").json()["opens"]}
    assert client.post("/api/interest", json={"feature": "analyze"}).status_code == 201
    assert client.post("/api/interest", json={"feature": "luke"}).json()["kind"] == "opened"
    sent = client.post("/api/interest", json={
        "feature": "luke", "message": "  Tell me each Monday which tours sell slowly  "})
    assert sent.status_code == 201 and sent.json()["kind"] == "message"

    body = client.get("/api/interest").json()
    opens = {o["feature"]: o["opens"] for o in body["opens"]}
    assert opens["analyze"] == before.get("analyze", 0) + 1
    assert opens["luke"] == before.get("luke", 0) + 1
    assert body["messages"][0]["message"] == "Tell me each Monday which tours sell slowly"


@pytest.mark.db
def test_only_luke_takes_a_message_and_a_blank_one_is_an_open(rollback_db):
    refused = client.post("/api/interest", json={"feature": "analyze", "message": "hi"})
    assert refused.status_code == 400
    assert refused.json()["detail"]["error"] == "message_not_accepted"
    assert client.post("/api/interest", json={"feature": "luke", "message": "   "}).json()[
        "kind"] == "opened"
    assert client.post("/api/interest", json={"feature": "luke",
                                              "message": "x" * 1001}).status_code == 422
    assert client.post("/api/interest", json={"feature": "copilot"}).status_code == 422
