"""部署与数据库备份脚本的 SSH 主机指纹校验回归测试。"""
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SSH_SCRIPTS = [
    ('scripts/deploy_mcp.sh', 1),
    ('scripts/sync_db_from_lighthouse.sh', 3),
]


@pytest.mark.parametrize(('relative_path', 'accept_new_count'), SSH_SCRIPTS)
def test_ssh_host_key_checking_uses_accept_new(relative_path, accept_new_count):
    """首次连接可自动登记指纹，但所有 SSH 入口都必须启用后续校验。"""
    script = (REPO_ROOT / relative_path).read_text(encoding='utf-8')

    assert 'StrictHostKeyChecking=no' not in script
    assert script.count('StrictHostKeyChecking=accept-new') == accept_new_count
