# b
import hmac

from fastapi import HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import settings


MIN_TOKEN_LENGTH = 32
_bearer_scheme = HTTPBearer(auto_error=False)


def require_api_token(
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
) -> None:
    configured_token = settings.LICENSEIQ_API_TOKEN
    if len(configured_token) < MIN_TOKEN_LENGTH or not configured_token.isascii():
        raise HTTPException(
            status_code=503,
            detail="API authentication is not configured.",
        )

    if credentials is None or not credentials.credentials.isascii():
        raise HTTPException(
            status_code=401,
            detail="A valid bearer token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not hmac.compare_digest(credentials.credentials, configured_token):
        raise HTTPException(
            status_code=401,
            detail="A valid bearer token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
