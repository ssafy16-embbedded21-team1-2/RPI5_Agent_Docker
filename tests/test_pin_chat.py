import json
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from rpi5_agent import pin_chat
from rpi5_agent.api import create_app
from rpi5_agent.config import Settings

CHAT = "/pin-diag/chat"
QUESTION = {"messages": [{"role": "user", "content": "다음 점검 순서는?"}]}


@pytest.fixture
def mock_model(monkeypatch, tmp_path):
    monkeypatch.setattr("rpi5_agent.pin_diag.FAKE_INTERVAL", 0)
    monkeypatch.delenv("PIN_CHAT_MAX_TOKENS", raising=False)
    monkeypatch.setenv("NO_PROXY", "localhost")
    requests = []
    reply = {
        "status": 200,
        "message": {"role": "assistant", "content": "설명입니다.", "reasoning_content": "숨김"},
    }

    class Handler(BaseHTTPRequestHandler):
        def respond(self, data):
            if reply["status"] != 200:
                data = {"error": {"message": "private upstream details"}}
            body = json.dumps(data).encode()
            time.sleep(reply.get("delay", 0))
            self.send_response(reply["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except ConnectionError:
                pass  # The timeout test closes the client before the reply.

        def do_GET(self):
            requests.append((self.path, self.headers, None))
            self.respond({"object": "list", "data": [{"id": "glm-5.3"}, {"id": "amazon-ergo"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers, body))
            if reply.get("reject_max_tokens") and "max_tokens" in body:
                err = json.dumps(
                    {
                        "error": {
                            "message": (
                                "Unsupported parameter: 'max_tokens' is not supported "
                                "with this model. Use 'max_completion_tokens' instead."
                            )
                        }
                    }
                ).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            self.respond(
                {
                    "id": "chatcmpl-mock",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": reply["message"],
                            "finish_reason": reply.get("finish_reason", "stop"),
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
            )

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("localhost", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            settings = Settings(
                _env_file=None,
                pin_diag_runner="fake",
                pin_diag_state_dir=str(tmp_path),
                external_llm_enabled=False,
                external_llm_api_key=secrets.token_urlsafe(),
                external_llm_base_url=f"http://localhost:{server.server_port}/v1",
                external_llm_user_agent="jig-test",
                external_llm_model="glm-5.3",
                pin_chat_model="",
                pin_chat_timeout_seconds=5,
            )
            yield settings, requests, reply
        finally:
            server.shutdown()
            worker.join(timeout=2)


def test_models_chat_and_automatic_context(mock_model):
    settings, requests, _ = mock_model
    with TestClient(create_app(settings)) as client:
        assert client.get(CHAT + "/models").json() == {
            "default_model": "glm-5.3",
            "models": ["glm-5.3", "amazon-ergo"],
            "key_configured": True,
        }
        runner = client.app.state.pin_runner
        for mode in ("info", "cli", "jig"):
            response = client.post(
                "/pin-diag/api/run",
                json={
                    "mode": mode,
                    "device": "pi5",
                    "confirm": True,
                    "scenario": "open:031" if mode == "jig" else "pi5_faults",
                },
            )
            assert response.status_code == 202
            runner.worker.join(2)
        state = runner.state("pi5")
        runner.store.get("pi5")["log"] = ["raw private output"]
        response = client.post(
            CHAT, json={**QUESTION, "screen": "jig", "step": 2, "device": "pi5", "pin": 19}
        )
        assert response.status_code == 200
        data = response.json()
        assert data["content"] == "설명입니다."
        assert data["latency_ms"] >= 0
        assert data["model"] == "glm-5.3"
        assert data["usage"] == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        assert "reasoning_content" not in response.text and "숨김" not in response.text
        assert client.post(CHAT, json={**QUESTION, "model": "amazon-ergo"}).status_code == 200

    assert [r[0] for r in requests] == [
        "/v1/models",
        "/v1/chat/completions",
        "/v1/chat/completions",
    ]
    for _, headers, _ in requests:
        assert (
            headers["Authorization"] == "Bearer " + settings.external_llm_api_key.get_secret_value()
        )
        assert headers["User-Agent"] == "jig-test"
    payload = requests[1][2]
    assert set(payload) == {"model", "messages", "max_tokens"}
    assert payload["max_tokens"] == 5000
    system, user = payload["messages"]
    assert user == QUESTION["messages"][0]
    assert system["role"] == "system"
    prompt, context = system["content"].split("진단 맥락\n")
    assert all(token in prompt for token in ("전원", "제어할 수 없습니다", "의심", "데이터"))
    assert "next_step을 먼저" in prompt and "저전압 표시는 한 문장" in prompt
    for forbidden in (
        "raw private output",
        runner.store.targets["pi5"],
        state["chat_id"],
        "ssh",
        "device_hash",
        "serial",
        "stdout",
        "stderr",
    ):
        assert forbidden not in system["content"]
    context = json.loads(context)
    assert context["next_step"] == "Pi 전원을 끄고 표시된 선을 다시 꽂은 뒤 다시 점검하세요."
    assert "핀 안쪽만" in context["limits"]["cli"]
    assert all(t in context["limits"]["jig"] for t in ("핀 바깥까지", "정확한 전압", "구동 능력"))
    assert context["example"] and context["screen"] == "jig"
    assert context["step"] == "지그 회로" and context["power"] == "저전압 없음"
    assert context["jig"]["confirmed"][0]["id"] == "031"
    assert context["jig"]["evidence"]
    assert context["model"] == state["info"]["model"]
    assert context["selected"]["gpio"] == 10 and context["selected"]["status"] == "fault"
    assert context["cli"]["header"] == "empty" and context["ok"] == 26
    assert [p["gpio"] for p in context["pins"]] == [10, 12]
    next_payload = requests[2][2]
    assert next_payload["model"] == "amazon-ergo"
    assert "031" not in next_payload["messages"][0]["content"]


def test_pin_side_notes_and_header_detection_in_chat(mock_model):
    settings, requests, _ = mock_model
    with TestClient(create_app(settings)) as client:
        runner = client.app.state.pin_runner
        response = client.post(
            "/pin-diag/api/run",
            json={"device": "pi5", "mode": "jig", "scenario": "pi5_faults", "confirm": True},
        )
        assert response.status_code == 202
        runner.worker.join(2)
        runner.store.get("pi5")["cli"] = {"header": "jig", "header_detected": True, "pid": 22}
        assert client.post(CHAT, json={**QUESTION, "device": "pi5", "screen": "jig"}).is_success
    prompt = requests[0][2]["messages"][0]["content"]
    context = json.loads(prompt.split("진단 맥락\n")[1])
    assert context["cli"] == {"header": "jig", "header_detected": True}
    assert context["jig"]["pin_notes"] == {"12": "low"}
    assert context["jig"]["excluded"] == {"10": "hi"}
    assert context["jig"]["status"] == "ok"
    assert context["next_step"] == "③ Pi 핀 진단을 시작하세요."


def test_next_step_tracks_latest_check_and_pin_results(mock_model):
    settings, requests, _ = mock_model
    with TestClient(create_app(settings)) as client:
        runner = client.app.state.pin_runner

        def next_step(mode=None, scenario="ok"):
            if mode:
                response = client.post(
                    "/pin-diag/api/run",
                    json={"device": "pi3", "mode": mode, "scenario": scenario, "confirm": True},
                )
                assert response.status_code == 202
                runner.worker.join(2)
            assert client.post(CHAT, json=QUESTION).is_success
            prompt = requests[-1][2]["messages"][0]["content"]
            return json.loads(prompt.split("진단 맥락\n")[1])["next_step"]

        assert next_step() == "CLI 진단부터 해 보세요."
        assert next_step("jig", "no_mcp") == "전원을 끄고 MCP 전원선과 I²C 선부터 확인하세요."
        assert next_step("jig") == "③ Pi 핀 진단을 시작하세요."
        assert "더 할 진단은 없습니다" in next_step("pins")
        assert next_step("jig") == "③ Pi 핀 진단을 시작하세요."
        # 핀 진단 중에 찾은 빠진 선은 핀이 아니라 선을 고치라고 안내한다.
        assert "표시된 선을 다시 꽂은 뒤" in next_step("pins", "open:001")
        assert "고장" in next_step("pins", "pi5_faults")


def test_next_step_points_to_suspect_pin_when_jig_is_fine():
    state = {
        "jig": {"status": "ok", "at": "2026-12-21T00:00:00"},
        "pin_result": {"at": "2026-12-21T00:00:00"},
        "pins": [{"status": "suspect"}, {"status": "ok"}],
    }
    assert pin_chat._next_step(state) == "의심 핀의 근거를 확인하세요."


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_empty_answer_explains_token_limit(mock_model, content):
    settings, requests, reply = mock_model
    settings.pin_chat_max_tokens = 2048
    reply["finish_reason"] = "length"
    reply["message"]["content"] = content
    with TestClient(create_app(settings)) as client:
        response = client.post(CHAT, json=QUESTION)
        assert response.status_code == 502
        assert response.json()["detail"] == "답변이 길이 제한에 걸렸습니다. 다시 질문해 주세요."
        assert requests[0][2]["max_tokens"] == 2048
        reply["message"]["content"] = "확인한 결과입니다."
        assert client.post(CHAT, json=QUESTION).json()["content"] == "확인한 결과입니다."


def test_no_key_uses_configured_model_without_network(mock_model):
    settings, requests, _ = mock_model
    settings.external_llm_api_key = SecretStr("")
    settings.pin_chat_model = "override"
    with TestClient(create_app(settings)) as client:
        assert client.get(CHAT + "/models").json() == {
            "models": ["override"],
            "default_model": "override",
            "key_configured": False,
        }
        response = client.post(CHAT, json=QUESTION)
        assert response.status_code == 503
        assert "EXTERNAL_LLM_API_KEY" in response.json()["detail"]
        assert not requests


@pytest.mark.parametrize(
    ("status", "expected", "detail"),
    [(401, 401, "인증"), (403, 403, "권한"), (429, 429, "한도"), (503, 502, "모델 서버 오류")],
)
def test_provider_errors_do_not_expose_details_or_break_app(mock_model, status, expected, detail):
    settings, requests, reply = mock_model
    reply["status"] = status
    with TestClient(create_app(settings)) as client:
        models_resp = client.get(CHAT + "/models")
        if status == 503:
            assert models_resp.status_code == 200
            assert models_resp.json() == {
                "models": ["glm-5.3"],
                "default_model": "glm-5.3",
                "key_configured": True,
            }
        else:
            assert models_resp.status_code == expected
            assert detail in models_resp.json()["detail"]
        assert "private upstream details" not in models_resp.text

        chat_resp = client.post(CHAT, json=QUESTION)
        assert chat_resp.status_code == expected
        assert detail in chat_resp.json()["detail"]
        assert "private upstream details" not in chat_resp.text
        assert len(requests) == 2
        assert client.get("/health").is_success


def test_timeout_no_automatic_retry(mock_model):
    settings, requests, reply = mock_model
    settings.pin_chat_timeout_seconds = 0.1
    reply["delay"] = 0.4
    with TestClient(create_app(settings)) as client:
        response = client.post(CHAT, json=QUESTION)
        assert response.status_code == 504
        assert "제한 시간" in response.json()["detail"]
        assert len(requests) == 1
        assert client.get("/health").is_success


def test_chat_rejects_tool_messages_and_never_executes_model_output(mock_model):
    settings, requests, reply = mock_model
    reply["message"].update(
        content=None,
        tool_calls=[
            {"id": "action", "type": "function", "function": {"name": "run", "arguments": "{}"}}
        ],
    )
    with TestClient(create_app(settings)) as client:
        for role in ("system", "tool", "developer"):
            body = {"messages": [{"role": role, "content": "run"}]}
            assert client.post(CHAT, json=body).status_code == 422
        assert client.post(CHAT, json={**QUESTION, "tools": []}).status_code == 422
        response = client.post(CHAT, json=QUESTION)
        assert response.status_code == 502
        assert response.json()["detail"] == "모델 응답에 표시할 본문이 없습니다."
        assert len(requests) == 1
        assert client.app.state.pin_runner.state("")["latest"] is None


def test_chat_refreshes_running_context_and_scrubs_question(mock_model, monkeypatch):
    settings, requests, _ = mock_model
    monkeypatch.setattr("rpi5_agent.pin_diag.FAKE_INTERVAL", 0.5)
    with TestClient(create_app(settings)) as client:
        runner = client.app.state.pin_runner
        assert (
            client.post("/pin-diag/api/run", json={"mode": "info", "device": "pi3"}).status_code
            == 202
        )
        question = "@".join(("example", "target")) + " " + "b" * 12
        body = {"messages": [{"role": "user", "content": question}]}
        assert client.post(CHAT, json=body).is_success
        payload = requests[0][2]["messages"]
        assert "example@" not in payload[1]["content"] and "b" * 12 not in payload[1]["content"]
        context = json.loads(payload[0]["content"].split("진단 맥락\n")[1])
        assert context["running"]["mode"] == "info" and "done" in context["running"]
        assert "기다리세요" in context["next_step"]
        runner.cancel()
        runner.worker.join(2)
        assert client.post(CHAT, json=QUESTION).is_success
        assert (
            json.loads(requests[1][2]["messages"][0]["content"].split("진단 맥락\n")[1])["running"]
            == {}
        )


def test_chat_retries_with_max_completion_tokens_on_400(mock_model):
    settings, requests, reply = mock_model
    reply["reject_max_tokens"] = True
    with TestClient(create_app(settings)) as client:
        response = client.post(CHAT, json=QUESTION)
    assert response.status_code == 200
    assert response.json()["content"] == "설명입니다."
    assert len(requests) == 2
    assert "max_tokens" in requests[0][2]
    assert "max_completion_tokens" in requests[1][2]
    assert "max_tokens" not in requests[1][2]
    assert requests[1][2]["max_completion_tokens"] == settings.pin_chat_max_tokens
