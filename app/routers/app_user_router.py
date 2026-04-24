from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.app_user_schema import UserCreateRequest, UserLoginRequest, UserResponse
from app.services.app_user_service import create_user, login_user

router = APIRouter(prefix="/users", tags=["users"])


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_user_api(
    payload: UserCreateRequest,
    db: AsyncSession = Depends(get_db),
):
    user = await create_user(db, payload)
    return {
        "success": True,
        "message": "User created successfully",
        "data": UserResponse.model_validate(user).model_dump(),
    }


@router.post("/login")
async def login_user_api(
    payload: UserLoginRequest,
    db: AsyncSession = Depends(get_db),
):
    data = await login_user(db, payload)
    return {
        "success": True,
        "message": "Login successful",
        "data": data,
    }