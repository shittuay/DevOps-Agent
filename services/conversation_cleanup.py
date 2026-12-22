"""Delete a conversation's rows in foreign-key order (web chat and /api/v1).

The callers check that the conversation belongs to the user, and commit.
"""


def delete_conversation_messages(user_id: int, conversation_id: str) -> None:
    """Delete the conversation's messages and whatever points at them.

    Feedback goes with its message; saved artifacts are kept, without the link.
    Not filtered by the feedback's or artifact's owner: a row someone else attached
    to this user's message must not stop them deleting it.
    """
    from models import ChatArtifact, ChatMessage, ResponseFeedback, db

    messages = ChatMessage.query.filter_by(conversation_id=conversation_id, user_id=user_id)
    message_ids = db.select(ChatMessage.id).where(
        ChatMessage.conversation_id == conversation_id, ChatMessage.user_id == user_id)
    ResponseFeedback.query.filter(
        ResponseFeedback.message_id.in_(message_ids)).delete(synchronize_session=False)
    ChatArtifact.query.filter(ChatArtifact.message_id.in_(message_ids)).update(
        {'message_id': None}, synchronize_session=False)
    messages.delete()


def delete_conversation_rows(user_id: int, conversation) -> None:
    """Delete the conversation and every row of the user's that references it."""
    from models import (ApprovalRequest, ChatArtifact, LearningSession, UsageLog,
                        WorkflowExecution, db)

    for model in (ChatArtifact, UsageLog, LearningSession, WorkflowExecution):
        model.query.filter_by(conversation_id=conversation.id, user_id=user_id).delete()
    ApprovalRequest.query.filter_by(
        conversation_id=conversation.id, requester_id=user_id).delete()
    delete_conversation_messages(user_id, conversation.id)
    db.session.delete(conversation)
