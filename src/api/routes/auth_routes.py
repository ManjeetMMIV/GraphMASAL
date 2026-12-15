from fastapi import APIRouter, Depends, Header
from typing import Optional
from src.api.controllers.auth_controller import (
    RegisterRequest,
    LoginRequest,
    register_logic,
    login_logic,
    logout_logic,
    me_logic,
)
from src.api.dependencies import get_current_user

router = APIRouter(prefix="/api/auth", tags=["Auth"])


@router.post("/register")
async def register(req: RegisterRequest):
    return register_logic(req)


@router.post("/login")
async def login(req: LoginRequest):
    return login_logic(req)


@router.get("/me")
async def me(current_user: dict = Depends(get_current_user)):
    # Lets the page restore a signed-in user after a refresh from the stored token alone.
    return me_logic(current_user)


@router.post("/logout")
async def logout(authorization: Optional[str] = Header(default=None)):
    return logout_logic(authorization)
