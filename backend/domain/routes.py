"""Register the roastery's business modules with the API service."""
from fastapi import APIRouter

from domain import batches, dispatch, panel, reference, scoring, shifts, traces

router = APIRouter()
for module in (batches, traces, reference, scoring, panel, dispatch, shifts):
    router.include_router(module.router)
