import hashlib

from passlib.context import CryptContext
from datetime import datetime, timedelta
from jose import jwt
from app.core.config import settings

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    return pwd_context.verify(password, hashed)


def hash_link_token(token: str) -> str:
    """One-way hash of a link token (applicant onboarding). Only this is
    stored, so a database copy can't be used to open the link. The token
    is long and random, so a plain SHA-256 is enough (no bcrypt needed),
    and the hash can be looked up directly."""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def create_access_token(data: dict):
    to_encode = data.copy()

    # ONLY set exp if not already provided
    if "exp" not in to_encode:
        expire = datetime.utcnow() + timedelta(
            minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES
        )
        to_encode.update({"exp": expire})

    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
