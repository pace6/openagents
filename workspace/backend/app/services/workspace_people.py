"""Maintain the Workspace roster for people who post."""

from sqlalchemy import select


def upsert_human_collaborator(workspace, payload: dict, db, metadata: dict | None = None) -> None:
    """First-write registration of a signed-in human into the workspace
    roster, used downstream by the push fan-out to resolve `@bary` →
    bary's device tokens. The sender email may be in the event payload or
    metadata, depending on the client. Anonymous posts add no collaborator.
    """
    from app.services.message_identity import human_sender_email

    email = human_sender_email(payload, metadata)
    if not email:
        return
    display_name = (payload.get("sender_display_name") or "").strip() or None
    from app.models import WorkspaceCollaborator
    existing = db.execute(
        select(WorkspaceCollaborator).where(
            WorkspaceCollaborator.workspace_id == str(workspace.id),
            WorkspaceCollaborator.email == email,
        )
    ).scalar_one_or_none()
    if existing:
        # Keep display_name fresh in case the user renamed their Google
        # profile since last post.
        if display_name and existing.display_name != display_name:
            existing.display_name = display_name
        return
    db.add(WorkspaceCollaborator(
        workspace_id=str(workspace.id),
        email=email,
        display_name=display_name,
        role="editor",
        added_by=email,
    ))
    db.flush()
