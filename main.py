#!/usr/bin/env python3
"""等待间隙 · 校园微空间助手 —— 可部署后端入口

启动：
    uvicorn main:app --host 0.0.0.0 --port $PORT

需要的环境变量：
    ZHIHU_ACCESS_SECRET   知乎开放平台 Access Secret（仅服务端，绝不下发前端）

路由：
    GET  /                  交互原型页面
    POST /api/companion     陪聊一轮
    GET  /api/quota         额度自检（脱敏）
    GET  /api/health        健康检查，不泄漏任何凭据
"""

from __future__ import annotations

import os
import pathlib
from typing import List, Optional

from fastapi import APIRouter, FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from companion_http import call_quota, respond
import planner
import feed as feed_engine

BASE_DIR = pathlib.Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="等待间隙 · 校园微空间助手", version="1.0.0")
router = APIRouter(prefix="/api")


class CompanionIn(BaseModel):
    utterance: str = Field(..., min_length=1, max_length=300)
    minutes_left: int = Field(..., ge=0, le=240)
    occasion: str = Field("等活动开始", max_length=40)
    state: Optional[str] = None
    topic: Optional[str] = Field(None, max_length=60)


class ContentItem(BaseModel):
    title: str = ""
    author: str = ""
    url: str = ""
    excerpt: str = ""
    votes: int = 0


class CompanionOut(BaseModel):
    ok: bool
    mode: str
    state: str
    state_label: str
    tier: str
    tier_note: str
    reply: str
    reply_source: str
    content: List[ContentItem] = []
    degraded: List[str] = []
    exhaustion: float
    alpha_multiplier: float
    from_cache: bool = False


@router.post("/companion", response_model=CompanionOut)
def companion(payload: CompanionIn):
    """陪聊一轮。任何外部接口失败都降级为离线话术，绝不抛 5xx。"""
    try:
        result = respond(
            utterance=payload.utterance,
            minutes_left=payload.minutes_left,
            occasion=payload.occasion,
            state_key=payload.state,
            topic=payload.topic,
        )
    except Exception as exc:                      # 兜底：前端永远拿得到结构化结果
        return JSONResponse(status_code=200, content={
            "ok": True, "mode": "normal", "state": "无聊",
            "state_label": "纯等待", "tier": "hot",
            "tier_note": "服务端异常，已降级",
            "reply": "先坐一会儿，等会儿再说。",
            "reply_source": "fallback", "content": [],
            "degraded": [f"服务端异常（{type(exc).__name__}），已切换离线话术。"],
            "exhaustion": 0.1, "alpha_multiplier": 1.08, "from_cache": False,
        })
    result.setdefault("content", [])
    result.setdefault("degraded", [])
    result.setdefault("from_cache", False)
    return result


class FeedIn(BaseModel):
    minutes_left: int = Field(20, ge=0, le=240)
    state: Optional[str] = None
    seed: Optional[int] = None
    exclude: Optional[List[str]] = None


@router.post("/feed")
def feed_api(payload: FeedIn):
    """帖子推荐：按剩余时间给具体帖子，主键是时间、情绪只做偏移。

    任何异常都返回结构化降级结果，前端会退回选题入口，不白屏。
    """
    try:
        return feed_engine.feed(
            minutes_left=payload.minutes_left,
            state=payload.state,
            seed=payload.seed,
            exclude=payload.exclude,
        )
    except Exception as exc:
        return {"ok": False, "reason": f"engine_error:{type(exc).__name__}",
                "items": [], "preachy_dropped": 0}


class PlanIn(BaseModel):
    weekday: int = Field(5, ge=1, le=7)
    clock: str = Field("18:40", max_length=5)
    minutes: int = Field(20, ge=0, le=240)
    avoid: Optional[str] = Field(None, max_length=20)
    event_start: Optional[str] = Field(None, max_length=5)
    attendees: int = Field(40, ge=1, le=500)
    mu: Optional[int] = Field(None, ge=1, le=500)
    exhaustion: float = Field(0.0, ge=0.0, le=1.0)
    top: int = Field(3, ge=1, le=6)
    room: str = Field("C205", max_length=20)
    act: str = Field("安静待着", max_length=20)


@router.get("/points")
def points():
    """全部点位，含是否已有三机位照片"""
    items = planner.all_points()
    return {"ok": True, "total": len(items),
            "with_shots": sum(1 for i in items if i["shots"]),
            "items": items}


@router.get("/point/{pid}")
def point_detail(pid: str):
    """单点位详情，供左栏「走进去看」"""
    p = planner.find_point(pid)
    if not p:
        return JSONResponse(status_code=404,
                            content={"ok": False, "reason": "not_found"})
    return {"ok": True, "point": planner.point_brief(p)}


@router.post("/plan")
def plan(payload: PlanIn):
    """出点位方案。exhaustion 来自右栏对话，实现左右联动。"""
    try:
        return planner.recommend(
            weekday=payload.weekday, clock=payload.clock,
            minutes=payload.minutes, avoid=payload.avoid,
            event_start=payload.event_start, attendees=payload.attendees,
            exhaustion=payload.exhaustion, top=payload.top,
            room_id=payload.room, act=payload.act, mu=payload.mu)
    except Exception as exc:
        return {"ok": False, "reason": f"engine_error:{type(exc).__name__}",
                "items": []}


@router.get("/quota")
def quota():
    """额度自检。只回传额度数字，不含任何凭据。"""
    q = call_quota()
    if not q.get("ok"):
        return {"ok": False, "reason": q.get("reason", "unknown"), "items": []}
    keep = {"zhida_openai", "zhihu_search", "global_search", "hot_list"}
    return {"ok": True, "items": [
        {"id": i.get("APIID"), "name": i.get("APIName"),
         "total": i.get("TotalQuota"), "remaining": i.get("RemainingQuota")}
        for i in q.get("items", []) if i.get("APIID") in keep
    ]}


@router.get("/health")
def health():
    """健康检查：只报告 Secret 是否已配置，绝不回显其内容。"""
    return {"ok": True, "secret_configured": bool(os.getenv("ZHIHU_ACCESS_SECRET", "").strip())}


app.include_router(router)


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
