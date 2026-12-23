"""Catalogue completeness, request-driven AUTO and revocation contracts."""

import json

import httpx
import pytest
from test_inference import configured

from octop.infra.agents.providers.model_flags import is_chat_eligible_model, is_vision_model
from octop.infra.enterprise_resources.inference import VIDEO_ENDPOINT, InferenceConfig
from octop.infra.enterprise_resources.model_catalog import (
    auto_model_entry,
    capability_defaults,
    normalize_catalog,
    select_auto_model,
)
from octop.infra.errors import OctopError


def catalogue():
    return normalize_catalog(
        [
            {"id": name}
            for name in [
                "deepseek-flash",
                "deepseek-v4-pro",
                "aliyun/qwen3.8-max",
                "aliyun/text-embedding-v4",
                "aliyun/wan2.6-t2i",
                "aliyun/wan2.6-t2v",
                "aliyun/qwen3-asr-flash",
                "aliyun/qwen3-tts-flash",
            ]
        ],
        [],
    )


def test_catalogue_keeps_ids_and_disables_retired_models_without_resetting_choices():
    old = [{"id": "deepseek-flash", "enabled": False}, {"id": "removed", "context_window": 8192}]
    models = normalize_catalog([{"id": "deepseek-flash"}, {"id": "aliyun/wan2.6-t2v"}], old)
    by_id = {m["id"]: m for m in models}
    assert set(by_id) == {"deepseek-flash", "aliyun/wan2.6-t2v", "removed"}
    assert by_id["deepseek-flash"]["enabled"] is False
    assert by_id["aliyun/wan2.6-t2v"]["task"] == "video" and not is_chat_eligible_model(
        by_id["aliyun/wan2.6-t2v"]
    )
    assert by_id["removed"]["retired"] and not by_id["removed"]["enabled"]
    with pytest.raises(ValueError, match="duplicate"):
        normalize_catalog([{"id": "same"}, {"id": "same"}], old)
    with pytest.raises(ValueError):
        normalize_catalog([], [])


@pytest.mark.parametrize(
    "text,expected",
    [
        ("你好", "deepseek-flash"),
        ("请翻译这句话", "deepseek-flash"),
        ("排查项目里复杂的并发问题，给出根因和架构权衡", "deepseek-v4-pro"),
        ("Implement and debug the authentication architecture", "deepseek-v4-pro"),
    ],
)
def test_auto_uses_current_task_and_excludes_generation_models(text, expected):
    assert (
        select_auto_model(catalogue(), [{"role": "user", "content": text}], "deepseek-flash")
        == expected
    )


def test_auto_keeps_followup_task_and_uses_vision_only_for_image_inputs():
    models = catalogue()
    assert (
        select_auto_model(
            models,
            [
                {"role": "user", "content": "深入排查复杂问题"},
                {"role": "assistant", "content": "stage one"},
                {"role": "user", "content": "继续"},
            ],
            "deepseek-flash",
        )
        == "deepseek-v4-pro"
    )
    chosen = select_auto_model(
        models,
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "图片有什么"},
                    {"type": "image_url", "image_url": {"url": "fixture"}},
                ],
            }
        ],
        "deepseek-flash",
    )
    assert chosen == "aliyun/qwen3.8-max"
    automatic = auto_model_entry(models, "deepseek-flash")
    assert automatic["context_window"] == 1_000_000 and is_vision_model(automatic)
    assert all(not is_chat_eligible_model(m) for m in models if m["task"] != "chat")


def test_capability_sync_respects_explicit_withdrawal_after_initial_setup():
    initial = capability_defaults(catalogue(), {})
    assert initial["image"] == "aliyun/wan2.6-t2i"
    assert initial["video"] == "aliyun/wan2.6-t2v"
    assert (
        capability_defaults(catalogue(), {**initial, "image": ""}, initialize=False)["image"] == ""
    )


@pytest.mark.asyncio
async def test_auto_proxy_sends_real_upstream_ids_and_keeps_explicit_model(company):
    service = configured(company)
    config = service.config()[1].model_copy(
        update={"models": catalogue(), "default_model": "deepseek-flash"}
    )
    service.configure(company.admin, config, service.admin(company.admin)["etag"])
    requests = []

    def upstream(request):
        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
        )

    service.transport = httpx.MockTransport(upstream)
    for model, text in [
        ("auto", "你好"),
        ("auto", "深入分析复杂架构"),
        ("deepseek-flash", "深入分析复杂架构"),
    ]:
        reply = await service.open(
            company.alice,
            "chat/completions",
            {"model": model, "messages": [{"role": "user", "content": text}]},
        )
        await reply.json()
    assert [r["model"] for r in requests] == ["deepseek-flash", "deepseek-v4-pro", "deepseek-flash"]
    assert [m["id"] for m in service.profile(company.alice)["models"]].count("auto") == 1


@pytest.mark.asyncio
async def test_sync_is_cas_protected_and_retains_credentials_and_disabled_models(company):
    service = configured(company)
    before = service.config()[1]
    service.transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, json={"data": [{"id": "test-model"}, *[{"id": m["id"]} for m in catalogue()]]}
        )
    )
    etag = service.admin(company.admin)["etag"]
    with pytest.raises(OctopError):
        await service.sync_catalog(company.alice, etag)
    await service.sync_catalog(company.admin, etag)
    after = service.config()[1]
    assert after.api_key == before.api_key and after.default_model == before.default_model
    assert len(after.models) == 9 and after.capabilities.video == "aliyun/wan2.6-t2v"
    with pytest.raises(OctopError):
        await service.sync_catalog(company.admin, etag)
    # A manually withdrawn capability must not return on the five-minute sync.
    after.capabilities.image = ""
    service.configure(company.admin, after, service.admin(company.admin)["etag"])
    await service.sync_catalog(company.admin)
    assert service.config()[1].capabilities.image == ""


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8000/v1", "http://localhost:8000/v1", "https://models.example/v1"]
)
def test_capabilities_accept_trusted_loopback_or_https_origin(url):
    InferenceConfig(
        enabled=True,
        base_url=url,
        api_key="fixture",
        default_model="chat",
        models=[{"id": "chat"}],
        capabilities={"image": "image"},
    )


def test_capabilities_do_not_send_upstream_credentials_to_external_plain_http():
    with pytest.raises(ValueError):
        InferenceConfig(
            enabled=True,
            base_url="http://models.example/v1",
            api_key="fixture",
            default_model="chat",
            models=[{"id": "chat"}],
            capabilities={"image": "image"},
        )


@pytest.mark.asyncio
async def test_ambiguous_task_classifier_is_cached_per_member_and_cannot_invent_model_ids(company):
    service = configured(company)
    cfg = service.config()[1].model_copy(
        update={"models": catalogue(), "default_model": "deepseek-flash"}
    )
    service.configure(company.admin, cfg, service.admin(company.admin)["etag"])
    classifiers, answers = [], []

    def upstream(request):
        body = json.loads(request.content)
        if body.get("max_tokens") == 128:
            classifiers.append(body)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": '{"complexity":"complex","model":"not-published"}'}}
                    ]
                },
            )
        answers.append(body["model"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    service.transport = httpx.MockTransport(upstream)
    body = {"model": "auto", "messages": [{"role": "user", "content": "这两个应该怎么选"}]}
    for user in [company.alice, company.alice, company.bob]:
        await (await service.open(user, "chat/completions", body)).json()
    assert len(classifiers) == 2 and answers == ["deepseek-v4-pro"] * 3
    assert service._active[company.alice.id] == service._active[company.bob.id] == 0


@pytest.mark.asyncio
async def test_invalid_auto_payload_never_calls_classifier_or_upstream(company):
    service = configured(company)
    called = []
    service.transport = httpx.MockTransport(lambda request: called.append(request))
    for changes in [{"messages": 3}, {"max_tokens": -1}, {"headers": {"unsafe": "one"}}]:
        with pytest.raises(OctopError):
            await service.open(
                company.alice,
                "chat/completions",
                {
                    "model": "auto",
                    "messages": [{"role": "user", "content": "这两个应该怎么选"}],
                    **changes,
                },
            )
    assert called == []


@pytest.mark.asyncio
async def test_video_task_survives_catalog_updates_but_rejects_other_members_and_withdrawal(
    company,
):
    service = configured(company, capabilities={"video": "vid"})
    service.transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={"output": {"task_id": "private-job"}}
            if request.method == "POST"
            else {"output": {"task_status": "SUCCEEDED"}},
        )
    )
    result = await service.capability(company.alice, VIDEO_ENDPOINT, {"model": "vid"})
    token = result["output"]["task_id"]
    cfg = service.config()[1]
    cfg.models.append({"id": "new-model"})
    service.configure(company.admin, cfg, service.admin(company.admin)["etag"])
    assert (await service.video_task(company.alice, token))["output"]["task_status"] == "SUCCEEDED"
    with pytest.raises(OctopError):
        await service.video_task(company.bob, token)
    cfg.capabilities.video = ""
    service.configure(company.admin, cfg, service.admin(company.admin)["etag"])
    with pytest.raises(OctopError):
        await service.video_task(company.alice, token)


def test_admin_auto_cannot_borrow_another_members_personal_device_grant(company):
    from octop.infra.agents.providers.resolved import list_resolved_models
    from octop.infra.enterprise_resources.inference_node import BuiltinModels
    from octop.infra.users.groups import model_ref_allowed

    service = configured(company)
    node = company.nodes[0]
    local = BuiltinModels(node.server)
    local._apply(
        node.user,
        {"token": "private-owner-grant"},
        service.profile(company.alice),
        "https://company.example",
    )
    providers = node.server.services.provider_repo
    name = providers.list_all()[0].name
    assert model_ref_allowed(
        node.server.services.repos, user_id=node.user.id, is_admin=False, model_ref=name + "/auto"
    )
    assert not model_ref_allowed(
        node.server.services.repos,
        user_id=node.user.id + 100,
        is_admin=True,
        model_ref=name + "/auto",
    )
    assert list_resolved_models(providers.list_all(), user_id=node.user.id + 100) == []


@pytest.mark.asyncio
async def test_disabled_generation_model_is_immediately_withdrawn_from_profile_and_proxy(company):
    service = configured(company)
    cfg = service.config()[1]
    cfg.models = catalogue()
    cfg.default_model = "deepseek-flash"
    cfg.capabilities.image = "aliyun/wan2.6-t2i"
    for model in cfg.models:
        if model["id"] == cfg.capabilities.image:
            model["enabled"] = False
    service.configure(company.admin, cfg, service.admin(company.admin)["etag"])
    assert service.profile(company.alice)["capabilities"]["image"] == ""
    with pytest.raises(OctopError):
        await service.capability(
            company.alice, "images/generations", {"model": "aliyun/wan2.6-t2i", "prompt": "fixture"}
        )


def test_auto_counts_image_tokens_instead_of_base64_transport_bytes():
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "图片是什么"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64," + "A" * 4_000_000},
                },
            ],
        }
    ]
    assert select_auto_model(catalogue(), messages, "deepseek-flash") == "aliyun/qwen3.8-max"


@pytest.mark.asyncio
async def test_background_catalogue_sync_waits_for_active_expert_then_retries(company, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from octop.infra.enterprise_resources import inference_node

    service = configured(company)
    node = company.nodes[0]
    local = inference_node.BuiltinModels(node.server)
    profile = service.profile(company.alice)
    local._apply(node.user, {"token": "fixture-member-grant"}, profile, "https://company.example")
    node.server.services.agent_repo.create(
        agent_id="busy-expert", user_id=node.user.id, name="Busy"
    )
    before = node.server.services.provider_repo.list_all()[0].models_json
    next_profile = {
        **profile,
        "revision": "next",
        "models": [*profile["models"], {"id": "additional-model"}],
    }
    client = SimpleNamespace(
        authority="https://company.example",
        _state=lambda _: {"token": "fixture-member-grant"},
        _remote_with_origin=AsyncMock(return_value=("https://company.example", next_profile)),
    )
    monkeypatch.setattr(inference_node, "client_for", lambda _: client)
    node.registry.is_agent_active = lambda _: True
    node.registry.on_provider_changed = AsyncMock()
    await local.ensure(node.user)
    assert node.server.services.provider_repo.list_all()[0].models_json == before
    node.registry.on_provider_changed.assert_not_awaited()
    node.registry.is_agent_active = lambda _: False
    await local.ensure(node.user)
    assert node.server.services.provider_repo.list_all()[0].models_json != before
    node.registry.on_provider_changed.assert_awaited_once()


def test_repeated_followups_retain_task_but_a_new_simple_task_does_not():
    from octop.infra.enterprise_resources.model_catalog import complexity_hint, routing_context

    messages = [{"role": "user", "content": "深入分析复杂项目的架构权衡"}] + [
        {"role": "user", "content": "继续"} for _ in range(8)
    ]
    assert complexity_hint(messages) == "complex"
    assert select_auto_model(catalogue(), messages, "deepseek-flash") == "deepseek-v4-pro"
    assert json.loads(routing_context(messages))["previous_requests"] == [
        "深入分析复杂项目的架构权衡"
    ]
    messages.append({"role": "user", "content": "你好"})
    assert complexity_hint(messages) == "simple"
    assert json.loads(routing_context(messages))["current_request"] == "你好"
    assert complexity_hint([{"role": "user", "content": "谢谢，请看看这份合同"}]) is None


@pytest.mark.parametrize("ref,automatic", [("member/auto", True), ("member/deepseek-flash", False)])
def test_scoped_auto_keeps_health_failover_but_manual_model_does_not(ref, automatic):
    from types import SimpleNamespace

    from octop.infra.gateway.process.processor import GlobalProcessor

    processor = object.__new__(GlobalProcessor)
    processor._agent_manager = SimpleNamespace(
        providers=SimpleNamespace(
            is_model_ref_usable=lambda _: True,
            resolve_model_for_multimodal_turn=lambda value, **_: value,
        ),
        get_thread_model=lambda *args: None,
        model_ref_allowed_for_user=lambda *args: True,
    )
    processor._thread_registry = SimpleNamespace(get_thread=lambda _: None)
    route = processor._resolve_harness_model_route(
        "expert", "thread", {"model": ref}, needs_multimodal=False, user_id=2
    )
    assert route.model_ref == ref and route.automatic is automatic
