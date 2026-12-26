"""config 시크릿 로드 경로 테스트 — Parameter Store 우선 + Secrets Manager 폴백.

boto3 클라이언트는 전부 가짜로 대체한다(네트워크 불필요).
"""

import json

import pytest
from botocore.exceptions import ClientError

import config


def _client_error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "테스트"}}, operation)


def test_SSM_파라미터_이름은_기본적으로_시크릿이름에_슬래시():
    assert config.SSM_PARAMETER_NAME.startswith("/")


def test_Parameter_Store_성공시_복호화요청과_JSON파싱(monkeypatch):
    payload = {"ANTHROPIC_API_KEY": "from-ssm"}
    calls = {}

    class _FakeSsm:
        def get_parameter(self, Name, WithDecryption):  # noqa: N803 (boto3 시그니처)
            calls["args"] = (Name, WithDecryption)
            return {"Parameter": {"Value": json.dumps(payload)}}

    monkeypatch.setattr("boto3.client", lambda *a, **k: _FakeSsm())

    assert config._load_secret_from_parameter_store("/naver-review/web") == payload
    assert calls["args"] == ("/naver-review/web", True)


def test_Parameter_Store_파라미터없으면_None(monkeypatch):
    class _FakeSsm:
        def get_parameter(self, Name, WithDecryption):  # noqa: N803
            raise _client_error("ParameterNotFound", "GetParameter")

    monkeypatch.setattr("boto3.client", lambda *a, **k: _FakeSsm())

    assert config._load_secret_from_parameter_store("/없음") is None


def test_Parameter_Store_권한오류는_폴백없이_RuntimeError(monkeypatch):
    class _FakeSsm:
        def get_parameter(self, Name, WithDecryption):  # noqa: N803
            raise _client_error("AccessDeniedException", "GetParameter")

    monkeypatch.setattr("boto3.client", lambda *a, **k: _FakeSsm())

    with pytest.raises(RuntimeError, match="Parameter Store 파라미터 로드 실패"):
        config._load_secret_from_parameter_store("/x")


def test_Parameter_Store_JSON이_아니면_RuntimeError(monkeypatch):
    class _FakeSsm:
        def get_parameter(self, Name, WithDecryption):  # noqa: N803
            return {"Parameter": {"Value": "not-json"}}

    monkeypatch.setattr("boto3.client", lambda *a, **k: _FakeSsm())

    with pytest.raises(RuntimeError, match="JSON 파싱 실패"):
        config._load_secret_from_parameter_store("/x")


def test_get_secret_SSM에_값이_있으면_Secrets_Manager_미호출(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_DEV", False)
    monkeypatch.setattr(config, "_load_secret_from_parameter_store", lambda name: {"src": "ssm"})

    def _secrets_manager_must_not_run(name):
        raise AssertionError("SSM 값이 있으면 Secrets Manager를 호출하지 않아야 한다")

    monkeypatch.setattr(config, "_load_secret_from_secrets_manager", _secrets_manager_must_not_run)

    assert config.get_secret("naver-review/web", "/naver-review/web") == {"src": "ssm"}


def test_get_secret_SSM에_없으면_Secrets_Manager로_폴백(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_DEV", False)
    monkeypatch.setattr(config, "_load_secret_from_parameter_store", lambda name: None)
    monkeypatch.setattr(config, "_load_secret_from_secrets_manager", lambda name: {"src": name})

    assert config.get_secret("naver-review/web", "/naver-review/web") == {"src": "naver-review/web"}


def test_Secrets_Manager_경로_JSON파싱(monkeypatch):
    payload = {"TELEGRAM_BOT_TOKEN": "from-sm"}

    class _FakeSm:
        def get_secret_value(self, SecretId):  # noqa: N803
            return {"SecretString": json.dumps(payload)}

    monkeypatch.setattr("boto3.client", lambda *a, **k: _FakeSm())

    assert config._load_secret_from_secrets_manager("naver-review/production") == payload
