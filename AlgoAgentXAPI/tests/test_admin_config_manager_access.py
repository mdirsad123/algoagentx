"""Configuration managers (ADMIN_AI_CONFIG_ADMINS) hold every AI/support admin permission; other
admins hold only what AI Settings -> Permissions grants them."""
from types import SimpleNamespace

from app.services.ai.admin_copilot.settings import AdminAIConfig, is_config_manager, permissions_for

ALL = {"use_copilot", "configure", "view_usage", "manage_knowledge", "publish_knowledge",
       "view_analytics", "view_performance", "review_ai_quality"}
ENV = SimpleNamespace(admin_ai_config_admins=" AlgoAgentX@gmail.com ,  ")


def test_primary_admin_by_email_holds_every_permission():
    admin = {"user_id": "b2dfd365-396b-4d1a-aa8f-72876f052c1c", "email": "algoagentx@gmail.com"}
    assert is_config_manager(admin, ENV)
    perms = permissions_for(admin, AdminAIConfig(), ENV)
    assert set(perms) == ALL and all(perms.values())


def test_other_admins_are_not_granted_automatically():
    other = {"user_id": "11111111-1111-1111-1111-111111111111", "email": "ops@example.com"}
    perms = permissions_for(other, AdminAIConfig(), ENV)
    assert not is_config_manager(other, ENV)
    assert {k for k, v in perms.items() if v} == {"use_copilot"}  # the default "all admins" copilot access only


def test_empty_list_means_no_manager():
    admin = {"user_id": "x", "email": "algoagentx@gmail.com"}
    assert not is_config_manager(admin, SimpleNamespace(admin_ai_config_admins=""))
