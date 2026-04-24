from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException, status

from app.models.app_user import AppUser
from app.schemas.app_user_schema import UserCreateRequest, UserLoginRequest


def fake_hash_password(password: str) -> str:
    return f"hashed::{password}"


async def create_user(db: AsyncSession, payload: UserCreateRequest) -> AppUser:
    existing = await db.execute(select(AppUser).where(AppUser.email == payload.email))
    if existing.scalars().first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already exists")

    user = AppUser(
        full_name=payload.full_name.strip(),
        email=payload.email.lower().strip(),
        password_hash=fake_hash_password(payload.password),
        is_active=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def login_user(db: AsyncSession, payload: UserLoginRequest) -> dict:
    result = await db.execute(select(AppUser).where(AppUser.email == payload.email.lower().strip()))
    user = result.scalars().first()

    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")

    if user.password_hash != fake_hash_password(payload.password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")

    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User is inactive")

    return {
        "user_id": str(user.user_id),
        "full_name": user.full_name,
        "email": user.email,
    }