"""Owner-managed notebook bindings. Public account projections never include credentials."""

import asyncio

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from glm.api.deps import DB, Owner, ready, registry
from glm.channels.service import runtime
from glm.channels.settings import accounts
from glm.channels.types import (
    Binding,
    BindingPatch,
    BindRequest,
    Notification,
    PairCode,
    PairRequest,
)
from glm.db.sql import transaction
from glm.dto import Job, Page
from glm.store import audit, jobs
from glm.store import channels as store

router = APIRouter()


class AccountInfo(BaseModel):
    name: str
    channel: str
    mode: str
    healthy: bool | None = None
    bot_name: str = ""
    webhook: bool | None = None
    detail: str | None = None


async def account_health(request: Request, name: str, check: bool) -> AccountInfo:
    service = runtime(registry(request))
    account = service.account(name)
    if not check:
        return AccountInfo(name=name, channel=account.channel, mode=account.mode)
    return AccountInfo.model_validate(await service.check_account(name, limit=2.0))


@router.get("/channels/accounts", response_model=Page[AccountInfo])
async def list_accounts(request: Request, actor: Owner, check: bool = True) -> Page[AccountInfo]:
    names = accounts(runtime(registry(request)).settings)
    result = await asyncio.gather(*(account_health(request, name, check) for name in names))
    return Page(items=list(result))


@router.get("/notebooks/{nb}/channels", response_model=Page[Binding])
async def list_bindings(actor: Owner, conn: DB) -> Page[Binding]:
    return Page(items=await store.bindings(conn))


@router.post("/notebooks/{nb}/channels/pair", response_model=PairCode, status_code=201)
async def create_pair(request: Request, body: PairRequest, actor: Owner, conn: DB) -> PairCode:
    runtime(registry(request)).account(body.account)
    code = await store.pair_code(conn, body.account, body.role, body.ttl_seconds)
    await audit.append(
        conn,
        actor,
        "channel.pair_create",
        target_kind="channel_pairing",
        target_id=body.account,
        detail={"account": body.account, "role": body.role, "ttl_seconds": body.ttl_seconds},
    )
    return code


@router.post("/notebooks/{nb}/channels/bind", response_model=Binding, status_code=201)
async def bind_chat(nb: str, request: Request, body: BindRequest, actor: Owner) -> Binding:
    service = runtime(registry(request))
    account = service.account(body.account)
    await ready(request, nb)
    async with service.registry.connection(nb) as conn, transaction(conn):
        result = await store.bind(
            conn, body.account, account.channel, body.chat, body.title, body.role, body.language
        )
        await audit.append(
            conn,
            actor,
            "channel.bind",
            target_kind="channel_binding",
            target_id=result.id,
            detail={"account": body.account, "chat_id": body.chat, "role": body.role},
        )
    await service.propagate_selection(nb, result)
    return result


@router.patch("/notebooks/{nb}/channels/{binding_id}", response_model=Binding)
async def change_role(binding_id: str, body: BindingPatch, actor: Owner, conn: DB) -> Binding:
    result = await store.patch(conn, binding_id, role=body.role)
    await audit.append(
        conn,
        actor,
        "channel.role_change",
        target_kind="channel_binding",
        target_id=binding_id,
        detail={"account": result.account, "chat_id": result.chat_id, "role": body.role},
    )
    return result


@router.delete("/notebooks/{nb}/channels/{binding_id}", status_code=204)
async def unbind_chat(request: Request, binding_id: str, actor: Owner, conn: DB) -> Response:
    target = await store.binding(conn, binding_id)
    await store.unbind(conn, binding_id)
    await audit.append(
        conn,
        actor,
        "channel.unbind",
        target_kind="channel_binding",
        target_id=binding_id,
    )
    runtime(registry(request))._evict_chat_cache(target.account, target.chat_id)
    return Response(status_code=204)


@router.post("/notebooks/{nb}/channels/{binding_id}/test", response_model=Job, status_code=202)
async def test_delivery(binding_id: str, actor: Owner, conn: DB) -> Job:
    target = await store.binding(conn, binding_id)
    zh = target.language == "zh-Hant"
    return await jobs.enqueue(
        conn,
        "channel.notify",
        Notification(
            target=binding_id,
            title="測試通知" if zh else "Test notification",
            body_markdown="筆記本已連接到這個聊天室。"
            if zh
            else "Your notebook is connected to this chat.",
        ).model_dump(),
        created_by=actor,
    )
