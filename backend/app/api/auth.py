"""API token verification endpoint."""

from fastapi import APIRouter, Depends

from app.security import require_api_token


router = APIRouter(prefix="/api/auth", tags=["authentication"])


@router.get("/me", dependencies=[Depends(require_api_token)])
def get_auth_profile() -> dict[str, bool]:
    return {"authenticated": True}
