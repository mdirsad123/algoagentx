from pydantic import BaseModel, EmailStr, Field
from datetime import datetime
from uuid import UUID

class UserBase(BaseModel):
    email: EmailStr
    role: str = "user"

class UserCreate(UserBase):
    password: str = Field(..., max_length=256)
    fullname: str | None = Field(default=None, max_length=200)
    mobile: str | None = Field(default=None, max_length=32)

class UserLogin(BaseModel):
    email: EmailStr
    password: str = Field(..., max_length=256)
    remember_me: bool = False

class GoogleLoginRequest(BaseModel):
    credential: str = Field(..., max_length=8192)
    remember_me: bool = False


class AdminOtpVerifyRequest(BaseModel):
    otp_session_id: str = Field(..., max_length=64)
    otp: str = Field(..., max_length=12)
    remember_me: bool = False  # ignored: admin sessions are never remembered

class AdminOtpResendRequest(BaseModel):
    otp_session_id: str = Field(..., max_length=64)

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    token: str = Field(..., max_length=512)
    new_password: str = Field(..., max_length=256)

class VerifyEmailRequest(BaseModel):
    token: str = Field(..., max_length=512)

class ResendVerificationRequest(BaseModel):
    email: EmailStr

class User(UserBase):
    id: UUID
    created_at: datetime
    fullname: str | None = None
    mobile: str | None = None

    class Config:
        from_attributes = True

class UserUpdate(BaseModel):
    full_name: str | None = None

    class Config:
        from_attributes = True

class UserResponse(BaseModel):
    id: UUID
    email: EmailStr
    role: str
    full_name: str | None = None
    created_at: datetime

    class Config:
        from_attributes = True
