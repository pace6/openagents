"""The person Yumi's tools act for, read on its own session (services/yumi.py WorkspaceApi)."""

from sqlalchemy import select

from app.business.workspace_clients import ActingPerson


class PostgresActingPeople:
    def person(self, email: str) -> ActingPerson | None:
        from app.database import SessionLocal
        from app.models import User

        db = SessionLocal()
        try:
            user = db.execute(select(User).where(User.email == email)).scalars().first()
            if user is None:
                return None
            return ActingPerson(email=user.email, firebase_uid=user.firebase_uid,
                                display_name=user.display_name, email_verified_at=user.email_verified_at)
        finally:
            db.close()
