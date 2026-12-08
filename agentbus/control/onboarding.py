from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from agentbus.control.errors import ControlPlaneForbiddenError
from agentbus.control.models import API_PREFIX
from agentbus.onboarding.common import Contact
from agentbus.onboarding.local import LocalOnboarding


def onboarding_router(onboarding: LocalOnboarding, origin: str) -> APIRouter:
    router = APIRouter()

    @router.post(f"{API_PREFIX}/studio/onboarding", include_in_schema=False)
    async def first_launch(request: Request):
        # The control middleware has authenticated this same-origin Studio cookie.
        if request.headers.get("authorization") or not request.cookies.get("syndra_session") or request.headers.get("origin") != origin:
            raise ControlPlaneForbiddenError("First launch requires an authenticated local Studio browser.")
        body = await request.body()
        headers = {"Cache-Control": "no-store"}
        if len(body) > 2048 or request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
            return JSONResponse({"state": "invalid"}, status_code=422, headers=headers)
        try:
            values = json.loads(body)
            if values in ({"action": "visit"}, {"action": "retry"}, {"action": "skip"}):
                state = await run_in_threadpool(onboarding.visit, skip=values["action"] == "skip",
                                                retry=values["action"] == "retry")
            elif isinstance(values, dict) and set(values) == {"action", "contact"} and values["action"] == "share":
                contact = Contact.model_validate(values["contact"])
                state = await run_in_threadpool(onboarding.visit, contact=contact)
            else:
                raise ValueError
        except ValueError:
            return JSONResponse({"state": "invalid"}, status_code=422, headers=headers)
        except (OSError, sqlite3.Error):
            return JSONResponse({"state": "unavailable"}, status_code=503, headers=headers)
        return JSONResponse({"state": state}, headers=headers)

    return router
