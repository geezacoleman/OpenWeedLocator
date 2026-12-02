"""tools/model_support_setup.sh (owl-app review 2026-11-21): the one-time
root step a unit that reached 3.29 by update needs for model uploads (nginx
1 MB default) and Set up Hailo (the root helper an update can't install).
Plus the checks that make the OWL say so at once."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / 'tools' / 'model_support_setup.sh'

pytestmark = pytest.mark.unit

STANDALONE_SITE = """server {
    listen 80;
    return 301 https://$server_name$request_uri;
}

server {
    listen 443 ssl;
    ssl_certificate /etc/ssl/certs/owl.crt;

    location / {
        proxy_pass http://127.0.0.1:8000;
    }
}
"""


def run(root, site=STANDALONE_SITE):
    if shutil.which('bash') is None:
        pytest.skip('needs bash')
    (root / 'etc/nginx/sites-available').mkdir(parents=True)
    (root / 'etc/nginx/sites-available/owl-dash').write_text(site, newline='\n')
    env = dict(os.environ, OWL_SYSTEM_ROOT=str(root), OWL_USER='owl', OWL_REPO_DIR=str(REPO))
    return subprocess.run(['bash', str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)


def test_installs_the_helper_sudo_rule_and_upload_limit(tmp_path):
    result = run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / 'usr/local/lib/owl/hailo_setup.sh').is_file()
    assert (tmp_path / 'usr/local/lib/owl/patch_hailo_dkms.sh').is_file()
    rule = (tmp_path / 'etc/sudoers.d/94-owl-hailo').read_text()
    assert 'owl ALL=(ALL) NOPASSWD: /usr/local/lib/owl/hailo_setup.sh ""' in rule
    site = (tmp_path / 'etc/nginx/sites-available/owl-dash').read_text()
    assert site.count('client_max_body_size 250m;') == 1
    https = site.split('listen 443 ssl;', 1)[1]
    assert 'client_max_body_size 250m;' in https, 'the limit goes in the HTTPS server'


def test_running_it_again_changes_nothing(tmp_path):
    run(tmp_path)
    site = tmp_path / 'etc/nginx/sites-available/owl-dash'
    before = site.read_text()
    env = dict(os.environ, OWL_SYSTEM_ROOT=str(tmp_path), OWL_USER='owl', OWL_REPO_DIR=str(REPO))
    again = subprocess.run(['bash', str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    assert again.returncode == 0
    assert site.read_text() == before
    assert 'already set' in again.stdout


# ---- the OWL says so at once ------------------------------------------------

def test_hailo_helper_ready_needs_the_file_and_the_sudo_rule(tmp_path):
    from types import SimpleNamespace
    from utils import software_update
    helper = tmp_path / 'hailo_setup.sh'
    allowed = lambda argv, **kw: SimpleNamespace(returncode=0)   # noqa: E731
    refused = lambda argv, **kw: SimpleNamespace(returncode=1)   # noqa: E731
    assert not software_update.hailo_helper_ready(allowed, str(helper)), 'no helper file'
    helper.write_text('#!/bin/bash\n')
    helper.chmod(0o755)
    if os.access(helper, os.X_OK):
        assert software_update.hailo_helper_ready(allowed, str(helper))
    assert not software_update.hailo_helper_ready(refused, str(helper)), 'no sudo rule'


@pytest.mark.parametrize('site, limit', [
    (STANDALONE_SITE, 1.0),                                           # nginx's default
    (STANDALONE_SITE.replace('listen 443 ssl;', 'listen 443 ssl;\n    client_max_body_size 250m;'), 250.0),
    (STANDALONE_SITE.replace('listen 443 ssl;', 'listen 443 ssl;\n    client_max_body_size 2g;'), 2048.0),
    (STANDALONE_SITE.replace('listen 443 ssl;', 'listen 443 ssl;\n    client_max_body_size 0;'), 0.0),
])
def test_upload_limit_read_from_nginx(tmp_path, site, limit):
    from controller.standalone.standalone import nginx_upload_limit_mb, _upload_limit_cache
    _upload_limit_cache.clear()
    path = tmp_path / 'owl-dash'
    path.write_text(site)
    assert nginx_upload_limit_mb(str(path)) == limit


def test_no_nginx_site_is_unknown(tmp_path):
    from controller.standalone.standalone import nginx_upload_limit_mb
    assert nginx_upload_limit_mb(str(tmp_path / 'missing')) is None
