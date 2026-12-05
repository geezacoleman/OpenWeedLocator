"""Setup and update scripts.

Two kinds of test, kept apart:

1. TestNetworkQuestionHelpers RUNS the IP helpers of the setup scripts under
   bash (the functions are cut out of the scripts and sourced; they are pure
   and touch nothing). The larger script flows (first-boot arm/disarm, factory
   GPS, ship gate) are run for real in tests/controllers/setup/test_setup_scripts.py.

2. Everything below "Structure checks" reads script text. Those prove no
   behaviour. Each one guards a specific field failure named next to it (a
   package installed outside the requirements files, a sudoers alias defined
   twice, exec bits on every tracked file) that cannot be exercised without
   a Pi, sudo and a network.

Deleted from this file (they ran no production code): a Python "port" of
_validate_ip defined in the test and tested against itself, CONTROLLER.ini
text written by the test and read back, MQTT topic f-strings compared with
literals, nginx "tests" that were `pass` or `x = '250m'; assert x == '250m'`,
and a class defined twice so three of its tests never ran.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BASH = shutil.which('bash')

# Both scripts carry their own copy of the helpers.
IP_SCRIPTS = ['controller/shared/setup.sh', 'controller/networked/in-cab_controller_setup.sh']


def _functions(script, *names):
    """The named top-level shell functions, cut out of a script."""
    text = (REPO / script).read_text(encoding='utf-8')
    out = []
    for name in names:
        match = re.search(rf'^{re.escape(name)}\(\) \{{.*?^\}}$', text, re.MULTILINE | re.DOTALL)
        assert match, f'{name}() not found in {script}'
        out.append(match.group(0))
    return '\n'.join(out) + '\n'


def _bash(script_text, *args):
    """Run a snippet under bash with an empty environment. Nothing run here
    writes a file or calls a system command."""
    return subprocess.run([BASH, '-c', script_text, 'bash', *args], capture_output=True,
                          text=True, timeout=20, env={'PATH': os.path.dirname(BASH)})


@pytest.mark.unit
@pytest.mark.skipif(not BASH, reason='bash not available')
@pytest.mark.parametrize('script', IP_SCRIPTS)
class TestNetworkQuestionHelpers:
    """The network questions loop until _validate_ip accepts the answer, so
    whatever it accepts becomes the unit's static IP and the broker address
    in CONTROLLER.ini."""

    VALID = ['192.168.1.11', '10.42.0.1', '0.0.0.0', '255.255.255.255', '1.2.3.4']
    INVALID = ['', '192.168.1', '192.168.1.1.1', '256.1.1.1', '192.168.1.999', '1234.1.1.1',
               'abc.def.ghi.jkl', '-1.2.3.4', '192.168.1.1/24', ' 192.168.1.1', '192.168.1.1 ',
               '192.168.1.x', '192.168..1', '192,168,1,1', '192.168.1.1;reboot', 'localhost']

    LOOP = ('for ip in "$@"; do\n'
            '  if _validate_ip "$ip"; then echo "ok|$ip"; else echo "no|$ip"; fi\n'
            'done\n')

    def _verdicts(self, script, addresses):
        run = _bash(_functions(script, '_validate_ip') + self.LOOP, *addresses)
        assert run.returncode == 0, run.stderr
        return run, {line[3:]: line[:2] == 'ok' for line in run.stdout.splitlines()}

    def test_accepts_dotted_quads_in_range(self, script):
        run, verdicts = self._verdicts(script, self.VALID)
        assert verdicts == {ip: True for ip in self.VALID}
        assert run.stderr == ''

    def test_refuses_everything_else(self, script):
        run, verdicts = self._verdicts(script, self.INVALID)
        assert verdicts == {ip: False for ip in self.INVALID}
        assert run.stderr == ''

    def test_a_leading_zero_octet_is_checked_without_a_shell_error(self, script):
        run, verdicts = self._verdicts(script, ['192.168.1.08', '192.168.1.099'])
        assert verdicts == {'192.168.1.08': True, '192.168.1.099': True}
        assert run.stderr == ''

    def test_subnet_base_and_host_octet(self, script):
        """The questions compare the /24 base of the OWL, gateway and
        controller addresses and refuse a host octet of 0 or 255."""
        run = _bash(_functions(script, '_ip_base', '_last_octet')
                    + 'for ip in "$@"; do echo "$(_ip_base "$ip")|$(_last_octet "$ip")"; done\n',
                    '192.168.1.11', '10.42.0.1', '192.168.2.255', '172.16.0.0')
        assert run.returncode == 0, run.stderr
        assert run.stdout.splitlines() == ['192.168.1|11', '10.42.0|1', '192.168.2|255', '172.16.0|0']


# ===========================================================================
# Structure checks: script and requirements TEXT. No behaviour is proven.
# ===========================================================================

# ---------------------------------------------------------------------------
# Dependency single-source-of-truth — setup scripts must install from
# requirements files, never inline package lists (a package baked into a
# setup script is invisible to owl_update.sh and breaks remote updates)
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestRequirementsSingleSource:

    PROJECT_ROOT = os.path.join(os.path.dirname(__file__), '..', '..')

    def _pip_install_lines(self, script_relpath):
        path = os.path.join(self.PROJECT_ROOT, script_relpath)
        with open(path, encoding='utf-8') as f:
            return [line for line in f
                    if 'pip install' in line and not line.strip().startswith('#')]

    @pytest.mark.parametrize('script', [
        'owl_setup.sh',
        'controller/networked/in-cab_controller_setup.sh',
    ])
    def test_setup_scripts_install_from_requirements_files(self, script):
        offenders = []
        for line in self._pip_install_lines(script):
            # Allowed: pip install -r <file>, pip install --upgrade pip,
            # version-pinned numpy workaround, opencv (installed separately
            # by design — see requirements.txt header), and the two lines of
            # pip_install_locked, which pass on what its callers ask for
            if re.search(r'pip install\s+(--no-input\s+)?(--upgrade pip|-r\s|"numpy|opencv|(-c "\$lock" )?"\$@")', line):
                continue
            offenders.append(line.strip())
        assert not offenders, (
            f"{script} installs packages outside requirements files "
            f"(invisible to owl_update.sh): {offenders}"
        )

    def test_controller_requirements_file_exists(self):
        path = os.path.join(self.PROJECT_ROOT, 'requirements-controller.txt')
        assert os.path.exists(path), "requirements-controller.txt missing"
        with open(path, encoding='utf-8') as f:
            content = f.read()
        # The controller stack and the agent dep must be pinned here
        for pkg in ('flask', 'gunicorn', 'paho-mqtt', 'httpx'):
            assert pkg in content, f"requirements-controller.txt missing {pkg}"

    def test_owl_requirements_include_runtime_deps(self):
        """paho-mqtt etc. were previously only in owl_setup.sh — they must
        stay in requirements.txt so remote updates can install them."""
        path = os.path.join(self.PROJECT_ROOT, 'requirements.txt')
        with open(path, encoding='utf-8') as f:
            content = f.read()
        for pkg in ('flask', 'gunicorn', 'paho-mqtt', 'psutil', 'boto3', 'pyserial'):
            assert pkg in content, f"requirements.txt missing {pkg}"


# ---------------------------------------------------------------------------
# Software-update sudoers rule: the dashboard's /api/settings/update/start
# launches owl_update.sh via systemd-run; the argv is built by
# utils/software_update.update_argv and must match the rule literally.
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestUpdateSudoersRule:

    PROJECT_ROOT = os.path.join(os.path.dirname(__file__), '..', '..')

    def _read(self, relpath):
        with open(os.path.join(self.PROJECT_ROOT, relpath), encoding='utf-8') as f:
            return f.read()

    def test_shared_setup_installs_the_update_rule(self):
        content = self._read('controller/shared/setup.sh')
        assert 'setup_update_permissions()' in content
        assert '/etc/sudoers.d/96-owl-update' in content
        assert re.search(r'setup_device_settings_permissions\s*\nsetup_update_permissions',
                         content), 'setup_update_permissions is not called'
        # Validated before install (a bad sudoers file locks sudo out)
        assert 'visudo -cf' in content

    def test_rule_matches_the_shared_argv(self):
        """Literal up to the script, then a single glob for its own args,
        the same shape owl_cloud_provision.sh installs."""
        from utils import software_update as swu
        content = self._read('controller/shared/setup.sh')
        match = re.search(r'Cmnd_Alias OWL_UPDATE_RUN = (.+)', content)
        assert match, 'OWL_UPDATE_RUN alias missing'
        rule = match.group(1)
        expected_tail = ('--unit=%s --collect --property=RuntimeMaxSec=%d '
                         '--uid=${CURRENT_USER} --gid=${CURRENT_USER} '
                         '/bin/bash ${REPO_DIR}/owl_update.sh *'
                         % (swu.UNIT_NAME, swu.RUNTIME_MAX_S))
        assert rule.endswith(expected_tail), rule
        cloud = self._read('owl_cloud_provision.sh')
        assert expected_tail in cloud, 'cloud provisioning rule drifted'

    def test_dashboard_restart_is_permitted(self):
        content = self._read('controller/shared/setup.sh')
        assert 'restart owl-dash.service' in content


@pytest.mark.unit
def test_sudoers_alias_names_are_unique_across_scripts():
    """sudo reads every /etc/sudoers.d file into one policy, so an alias
    defined by two scripts is a duplicate (owl-1, 2026-10-11: 98-owl-cloud
    redefined 96-owl-update's OWL_UPDATE_RUN, logged on every sudo call and
    failed `visudo -c`). Each script checks only its own file with visudo -cf."""
    root = os.path.join(os.path.dirname(__file__), '..', '..')
    seen = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ('.git', 'readthedocs', 'node_modules', '.venv')]
        for name in filenames:
            if not name.endswith('.sh'):
                continue
            path = os.path.join(dirpath, name)
            with open(path, encoding='utf-8', errors='replace') as f:
                for alias in re.findall(r'^\s*Cmnd_Alias\s+(\w+)\s*=', f.read(), re.MULTILINE):
                    rel = os.path.relpath(path, root)
                    assert alias not in seen, f'{alias} defined in {seen[alias]} and {rel}'
                    seen[alias] = rel
    assert 'OWL_UPDATE_RUN' in seen and 'OWL_CLOUD_UPDATE_RUN' in seen

# ---------------------------------------------------------------------------
# Reused Pis: a leftover first-boot flag locks detection off and restarts the
# setup hotspot on every boot. Hand setups offer to disarm it; factory runs,
# which arm it on purpose, must never touch it.
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestLeftoverFirstbootFlag:

    PROJECT_ROOT = os.path.join(os.path.dirname(__file__), '..', '..')
    FLAG = '/boot/firmware/owl-firstboot.flag'

    def _read(self, relpath):
        with open(os.path.join(self.PROJECT_ROOT, relpath), encoding='utf-8') as f:
            return f.read().replace('\r\n', '\n')

    def _check_block(self, content):
        start = content.index('FIRSTBOOT_FLAG="')
        return content[start:content.index('\nfi\n', start)]

    def test_owl_setup_offers_disarm_outside_factory(self):
        content = self._read('owl_setup.sh')
        assert f'FIRSTBOOT_FLAG="{self.FLAG}"' in content
        block = self._check_block(content)
        assert '"$FACTORY_MODE" != "1"' in block
        assert 'install_firstboot.sh" --disarm' in block
        # Default is disarm: only an explicit n keeps it armed
        assert '[Y/n]' in block and '^[Nn]$' in block

    def test_owl_setup_checks_before_the_install(self):
        content = self._read('owl_setup.sh')
        assert content.index('FIRSTBOOT_FLAG="') < content.index('controller/shared/setup.sh')
        # After the detached factory re-exec, so the background copy never asks
        assert content.index('OWL_SETUP_DETACHED=1 setsid') < content.index('FIRSTBOOT_FLAG="')

    def test_shared_setup_offers_disarm_for_hand_setups_only(self):
        content = self._read('controller/shared/setup.sh')
        assert f'FIRSTBOOT_FLAG="{self.FLAG}"' in content
        block = self._check_block(content)
        assert '"$NONINTERACTIVE" != "1"' in block
        assert '"$ARM_FIRSTBOOT" != "1"' in block
        assert '../setup/install_firstboot.sh" --disarm' in block
        assert '[Y/n]' in block and '^[Nn]$' in block
        # Asked before the network questions, so the answer can't be lost
        assert content.index('FIRSTBOOT_FLAG="') < content.index('\ncollect_user_input\n')

    def test_flag_path_matches_install_firstboot(self):
        content = self._read('controller/setup/install_firstboot.sh')
        assert f'FLAG_PATH="{self.FLAG}"' in content


# ---------------------------------------------------------------------------
# Install AI on a 2 GB / 16 GB CM5: the PyPI aarch64 torch wheel drags in the
# NVIDIA CUDA stack (~6 GB) and pip unpacks into the 1 GB tmpfs /tmp
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestAiInstallCpuTorch:

    PROJECT_ROOT = os.path.join(os.path.dirname(__file__), '..', '..')

    def _read(self, relpath):
        with open(os.path.join(self.PROJECT_ROOT, relpath), encoding='utf-8') as f:
            return f.read()

    def test_gog_requirements_pin_cpu_torch(self):
        """The extra index is only safe because every torch pin carries +cpu:
        `==2.14.1+cpu` cannot match the PyPI (CUDA) 2.14.1 build."""
        lines = [l.strip() for l in self._read('requirements-gog.txt').splitlines()
                 if l.strip() and not l.strip().startswith('#')]
        assert '--extra-index-url https://download.pytorch.org/whl/cpu' in lines
        torch_pins = [l for l in lines if l.startswith(('torch', 'torchvision'))]
        assert len(torch_pins) == 2
        assert all(re.fullmatch(r'torch(vision)?==[\d.]+\+cpu', p) for p in torch_pins), torch_pins
        assert lines.index(torch_pins[0]) < lines.index('ultralytics>=8.4,<8.5')

    def test_every_updater_pip_install_goes_through_pip_install(self):
        """pip_install sets TMPDIR on disk and --no-cache-dir; a bare
        `$VENV/bin/pip install` would unpack into the tmpfs /tmp again."""
        script = self._read('owl_update.sh')
        bare = [l.strip() for l in script.splitlines()
                if '/bin/pip" install' in l and 'pip_install()' not in l
                and not l.strip().startswith('#')]
        assert bare == ['TMPDIR="$PIP_TMP" "$VENV/bin/pip" install --no-input --no-cache-dir "$@"']

    def test_ai_install_checks_for_cpu_torch(self):
        script = self._read('owl_update.sh')
        body = script[script.index('install_ai_deps() {'):]
        body = body[:body.index('\n}\n')]
        assert '-c "$constraints" -r "$REPO_DIR/requirements-gog.txt"' in body
        assert 'torch.version.cuda is None' in body

    def test_both_ai_branches_use_install_ai_deps(self):
        script = self._read('owl_update.sh')
        deps = script[script.index('# --- Dependencies'):script.index('# --- Restart')]
        assert deps.count('install_ai_deps') == 2


@pytest.mark.unit
class TestCleanKeepsGitModes:
    """dev/clean.sh runs at the end of every factory install. A blanket
    `chmod -R 755` on the repo set the exec bit on every tracked file, so
    git showed ~400 files modified on a fresh unit and owl_update.sh stashed
    them all on every update (owl-1, 2026-10-18)."""

    def test_repo_chmod_does_not_add_exec_bits(self):
        path = os.path.join(os.path.dirname(__file__), '..', '..', 'dev', 'clean.sh')
        with open(path, encoding='utf-8') as f:
            lines = [l.strip() for l in f if l.strip().startswith('chmod -R')]
        repo = [l for l in lines if '/home/owl/owl' in l]
        assert repo, 'clean.sh no longer resets repo permissions'
        for line in repo:
            mode = line.split()[2]
            assert not re.fullmatch(r'[0-7]{3,4}', mode), f'numeric mode sets exec on files: {line}'
            assert 'X' in mode and 'x' not in mode, line


# ---------------------------------------------------------------------------
# 3.30: a re-run of setup keeps the unit's key and certificate. The
# phone app remembers each OWL's certificate and stops with a warning when it
# changes, so a new one on every run would cry wolf. certificate_usable() is
# cut out of the script and run against real openssl files.
# ---------------------------------------------------------------------------

OPENSSL = shutil.which('openssl')


@pytest.mark.unit
@pytest.mark.skipif(not (BASH and OPENSSL), reason='needs bash and openssl')
class TestSetupKeepsTheCertificate:

    SCRIPT = 'controller/shared/setup.sh'

    @pytest.fixture(scope='class')
    def pairs(self, tmp_path_factory):
        """Two real key and certificate pairs, and one that ends tomorrow."""
        folder = tmp_path_factory.mktemp('tls')
        for name, days in (('a', '3650'), ('b', '3650'), ('short', '1')):
            done = subprocess.run([OPENSSL, 'req', '-x509', '-nodes', '-days', days, '-newkey', 'rsa:2048',
                                   '-keyout', str(folder / f'{name}.key'), '-out', str(folder / f'{name}.crt'),
                                   '-subj', '/CN=owl-1.local'], capture_output=True, text=True, timeout=120)
            assert done.returncode == 0, done.stderr
        return folder

    def usable(self, key, cert):
        snippet = ('sudo() { "$@"; }\n' + _functions(self.SCRIPT, 'certificate_usable')
                   + 'certificate_usable "$1" "$2"\n')
        path = os.pathsep.join([os.path.dirname(BASH), os.path.dirname(OPENSSL)])
        done = subprocess.run([BASH, '-c', snippet, 'bash', Path(key).as_posix(), Path(cert).as_posix()],
                              capture_output=True, text=True, timeout=120, env={'PATH': path})
        assert done.stderr == '', done.stderr
        return done.returncode == 0

    def test_a_good_pair_is_kept(self, pairs):
        assert self.usable(pairs / 'a.key', pairs / 'a.crt')

    def test_a_key_from_another_certificate_is_not(self, pairs):
        """A pair that does not belong together would stop nginx: no dashboard."""
        assert not self.usable(pairs / 'b.key', pairs / 'a.crt')

    def test_a_certificate_about_to_end_is_not(self, pairs):
        assert not self.usable(pairs / 'short.key', pairs / 'short.crt')

    @pytest.mark.parametrize('missing', ['key', 'crt'])
    def test_half_a_pair_is_not(self, pairs, missing):
        key = pairs / ('gone.key' if missing == 'key' else 'a.key')
        cert = pairs / ('gone.crt' if missing == 'crt' else 'a.crt')
        assert not self.usable(key, cert)

    def test_an_empty_or_torn_file_is_not(self, pairs):
        """A power cut during the first install."""
        (pairs / 'empty.crt').write_text('')
        (pairs / 'torn.crt').write_text((pairs / 'a.crt').read_text()[:200])
        assert not self.usable(pairs / 'a.key', pairs / 'empty.crt')
        assert not self.usable(pairs / 'a.key', pairs / 'torn.crt')

    def test_the_step_makes_one_only_when_needed_or_asked(self):
        text = (REPO / self.SCRIPT).read_text(encoding='utf-8').replace('\r\n', '\n')
        step = text[text.index('# Step 7: SSL certificate'):text.index('# Step 8:')]
        keep = step.index('certificate_usable /etc/ssl/private/owl.key /etc/ssl/certs/owl.crt')
        make = step.index('openssl req -x509')
        assert step.index('"$NEW_CERTIFICATE" != "1"') < keep < step.index('else') < make
        assert step.count('openssl req') == 1
        # The modes are set either way, and the step still reports a result
        assert step.index('fi\n') < step.index('chmod 600 /etc/ssl/private/owl.key')
        assert 'check_status "SSL certificate generation" "SSL_CERT"' in step
        assert '--new-certificate) NEW_CERTIFICATE=1; shift ;;' in text
        assert '--new-certificate' in text[text.index('usage() {'):text.index('check_status() {')]

    @pytest.mark.parametrize('script', ['controller/shared/setup.sh',
                                        'controller/networked/in-cab_controller_setup.sh'])
    def test_a_new_certificate_has_a_4096_bit_rsa_key(self, script):
        """One key standard for what OWL makes: the same as the release key."""
        text = (REPO / script).read_text(encoding='utf-8')
        assert text.count('-newkey rsa:4096') == 1
        assert text.count('-newkey') == 1, 'no other key type is made here'


# ---------------------------------------------------------------------------
# 3.30: the in-cab controller setup on a rig that asks OWLs for a login.
# A re-run must not quietly open the broker again, must not fail its own
# broker tests because they did not log in, and must keep the two settings.
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestControllerSetupKeepsTheBrokerLogin:

    SCRIPT = 'controller/networked/in-cab_controller_setup.sh'

    def text(self):
        return (REPO / self.SCRIPT).read_text(encoding='utf-8').replace('\r\n', '\n')

    @pytest.mark.skipif(not BASH, reason='bash not available')
    @pytest.mark.parametrize('ini, expected', [
        ('[MQTT]\nbroker_ip = localhost\nbroker_password = ' + 'ab' * 16 + '\n', '-u controller -P ' + 'ab' * 16),
        ('[MQTT]\nbroker_ip = localhost\n', ''),
        ('[Other]\nbroker_password = ' + 'ab' * 16 + '\n[MQTT]\nbroker_ip = localhost\n', ''),
        (None, ''),
    ])
    def test_the_broker_tests_log_in_when_there_is_a_login(self, tmp_path, ini, expected):
        script_dir = tmp_path / 'controller' / 'networked'
        script_dir.mkdir(parents=True)
        (tmp_path / 'config').mkdir()
        if ini is not None:
            (tmp_path / 'config' / 'CONTROLLER.ini').write_text(ini, newline='\n')
        snippet = (f'SCRIPT_DIR="{script_dir.as_posix()}"\nMQTT_LOGIN=()\n'
                   + _functions(self.SCRIPT, 'broker_login_args')
                   + 'broker_login_args\necho "${MQTT_LOGIN[*]}"\n')
        done = _bash(snippet)
        assert done.returncode == 0, done.stderr
        assert done.stdout.strip() == expected

    def test_every_broker_test_passes_the_login(self):
        text = self.text()
        probes = [line for line in text.splitlines() if 'mosquitto_pub -h localhost' in line and 'timeout' in line]
        assert len(probes) == 2
        assert all('"${MQTT_LOGIN[@]}"' in line for line in probes)
        assert 'grep -qE "^allow_anonymous (true|false)"' in text

    def test_a_rig_that_asks_for_a_login_keeps_its_broker_settings(self):
        step = self.text().split('configure_mqtt_broker() {')[1].split('\n}\n')[0]
        keep = step.index("grep -q '^allow_anonymous false' /etc/mosquitto/conf.d/owl_controller.conf")
        assert keep < step.index('else') < step.index('allow_anonymous true')

    def test_the_settings_file_keeps_both_keys_and_is_not_world_readable(self):
        text = self.text()
        step = text.split('create_controller_ini() {')[1].split('\n}\n')[0]
        assert 'require_login = ${REQUIRE_LOGIN}' in step and '${BROKER_PASSWORD_LINE}' in step
        assert step.index('REQUIRE_LOGIN="False"') < step.index('cat > "$CTRL_INI" <<EOF')
        assert 'chmod 640 "$CTRL_INI"' in step
        # No new option for it: the settings file decides
        assert '--require-login' not in text


# ---------------------------------------------------------------------------
# 3.30: a re-run of the OWL setup rewrites [MQTT] in CONTROLLER.ini. On
# a rig that asks every OWL for a login, losing the OWL's login there would
# take it off the rig until it was joined again. kept_broker_password_line()
# is cut out of the script and run.
# ---------------------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.skipif(not BASH, reason='bash not available')
class TestOwlSetupKeepsItsRigLogin:

    SCRIPT = 'controller/shared/setup.sh'
    LOGIN = 'broker_password = ' + 'ab' * 16
    INI = ('[MQTT]\nenable = True\nbroker_ip = 192.168.1.2\nbroker_port = 1883\ndevice_id = owl-3\n'
           + LOGIN + '\n\n[Network]\nmode = networked\n')

    def kept(self, tmp_path, ini, broker_ip='192.168.1.2', device_id='owl-3', newline='\n'):
        path = tmp_path / 'CONTROLLER.ini'
        if ini is not None:
            path.write_text(ini, newline=newline)
        snippet = _functions(self.SCRIPT, 'kept_broker_password_line') + 'kept_broker_password_line "$1" "$2" "$3"\n'
        done = _bash(snippet, path.as_posix(), broker_ip, device_id)
        assert done.returncode == 0 and done.stderr == '', done.stderr
        return done.stdout.strip()

    def test_the_same_owl_on_the_same_controller_keeps_it(self, tmp_path):
        assert self.kept(tmp_path, self.INI) == self.LOGIN

    def test_a_file_with_windows_line_endings_is_read_too(self, tmp_path):
        assert self.kept(tmp_path, self.INI, newline='\r\n') == self.LOGIN

    @pytest.mark.parametrize('broker_ip, device_id', [('192.168.1.9', 'owl-3'), ('192.168.1.2', 'owl-4'),
                                                      ('localhost', 'owl-1')])
    def test_a_new_name_or_controller_drops_it(self, tmp_path, broker_ip, device_id):
        """It was the login of another identity, or of another rig."""
        assert self.kept(tmp_path, self.INI, broker_ip, device_id) == ''

    @pytest.mark.parametrize('ini', [
        None,                                                              # first install
        '[MQTT]\nbroker_ip = 192.168.1.2\ndevice_id = owl-3\n',            # never joined with a login
        '[MQTT]\nbroker_ip = 192.168.1.2\ndevice_id = owl-3\nbroker_password =\n',
        '[MQTT]\nbroker_ip = 192.168.1.2\ndevice_id = owl-3\nbroker_password = two words\n',
        '[Other]\nbroker_ip = 192.168.1.2\ndevice_id = owl-3\nbroker_password = ' + 'ab' * 16 + '\n',
    ])
    def test_nothing_to_keep_writes_nothing(self, tmp_path, ini):
        assert self.kept(tmp_path, ini) == ''

    def test_the_setup_writes_the_kept_line_into_the_new_file(self):
        text = (REPO / self.SCRIPT).read_text(encoding='utf-8').replace('\r\n', '\n')
        step = text.split('\nupdate_owl_configs() {')[1].split('\n}\n')[0]
        ask = step.index('kept_broker_password_line "$CTRL_INI" "$BROKER_IP" "$DEVICE_ID"')
        write = step.index('cat > "$CTRL_INI" <<EOF')
        assert ask < write < step.index('${BROKER_PASSWORD_LINE}') < step.index('[WebDashboard]')
        assert 'chmod 0640 "$CTRL_INI"' in step


# ---------------------------------------------------------------------------
# A unit sold by Noktura is named after its own serial; a self-built OWL that
# is armed for the phone app shows its setup card; a failed security step
# stops a factory unit and only warns on a self-built one.
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestFactoryUnitName:

    def test_a_factory_unit_is_named_like_its_hotspot(self):
        text = (REPO / 'controller/shared/setup.sh').read_text(encoding='utf-8')
        branch = text.split('if [[ "$FACTORY" == "1" ]]; then', 2)[1].split('\n        fi\n')[0]
        assert 'HOSTNAME="$(default_ssid | tr \'[:upper:]\' \'[:lower:]\')"' in branch
        assert text.index('HOSTNAME="$(default_ssid') < text.index('-subj "/CN=${HOSTNAME}.local'), \
            'named before the certificate is made'

    @pytest.mark.skipif(not BASH, reason='bash not available')
    def test_the_name_is_the_hotspot_name_in_lower_case(self):
        snippet = (_functions('controller/shared/setup.sh', 'default_ssid')
                   + 'awk() { echo 10000000abcd7F3A; }\nOWL_ID=1\n'
                   + 'default_ssid | tr \'[:upper:]\' \'[:lower:]\'\n')
        done = _bash(snippet)
        assert done.stdout.strip() == 'owl-7f3a', done.stderr

    def test_a_self_built_unit_keeps_the_number_its_builder_gave_it(self):
        text = (REPO / 'controller/shared/setup.sh').read_text(encoding='utf-8')
        assert text.count('HOSTNAME="owl-${OWL_ID}"') == 2


@pytest.mark.unit
class TestSetupCardForASelfBuiltOwl:
    """The hotspot name, the setup password and the Wi-Fi QR code the OWL app
    scans, shown when a builder arms a unit. A unit sold by Noktura never
    shows its password: it is on the card in the box."""

    SCRIPT = 'controller/setup/install_firstboot.sh'
    STUBS = ('nmcli() { echo "$SSID"; }\n'
             'qrencode() { echo "qrencode $*"; }\n'
             'chown() { :; }\n'
             'readlink() { echo /home/owl/owl/controller/setup/install_firstboot.sh; }\n'
             'ORANGE= NC= CURRENT_USER=owl\n')

    def card(self, tmp_path, ssid='OWL-7F3A', password='abcd-efgh-2345', before=''):
        """Run from a file: backslashes in a `bash -c` argument do not survive
        every platform's argument passing."""
        script = tmp_path / 'card.sh'
        script.write_text(self.STUBS + before + _functions(self.SCRIPT, 'show_setup_card')
                          + f"SSID='{ssid}' SETUP_PSK='{password}'\nshow_setup_card hotspot\n",
                          encoding='utf-8', newline='\n')
        done = subprocess.run([BASH, script.as_posix()], capture_output=True, text=True, timeout=120,
                              env={'PATH': os.path.dirname(BASH)})
        assert done.returncode == 0, done.stderr
        return done.stdout

    @pytest.mark.skipif(not BASH, reason='bash not available')
    def test_it_shows_the_name_the_password_and_the_qr_code(self, tmp_path):
        out = self.card(tmp_path)
        assert 'Setup hotspot:  OWL-7F3A' in out and 'Setup password: abcd-efgh-2345' in out
        assert 'qrencode -t ANSIUTF8 -m 2 WIFI:T:WPA;S:OWL-7F3A;P:abcd-efgh-2345;;' in out
        assert 'qrencode -o /home/owl/owl-setup-card.png -s 8 -m 4 WIFI:T:WPA;S:OWL-7F3A;P:abcd-efgh-2345;;' in out
        assert 'QR code saved: /home/owl/owl-setup-card.png' in out
        assert '--setup-password' in out, 'how to see it again'

    @pytest.mark.skipif(not BASH, reason='bash not available')
    def test_a_name_with_punctuation_is_escaped_the_way_the_app_reads_it(self, tmp_path):
        out = self.card(tmp_path, ssid='My;OWL:1,x')
        assert 'qrencode -t ANSIUTF8 -m 2 WIFI:T:WPA;S:My\\;OWL\\:1\\,x;P:abcd-efgh-2345;;' in out

    @pytest.mark.skipif(not BASH, reason='bash not available')
    def test_a_unit_sold_by_noktura_shows_nothing(self, tmp_path):
        assert self.card(tmp_path, before='OWL_FACTORY=1\n') == ''

    @pytest.mark.skipif(not BASH, reason='bash not available')
    def test_without_the_qr_tool_the_text_is_still_shown(self):
        snippet = ('nmcli() { echo OWL-7F3A; }\nORANGE= NC= CURRENT_USER=owl\n'
                   + _functions(self.SCRIPT, 'show_setup_card')
                   + "SETUP_PSK='abcd-efgh-2345'\nshow_setup_card hotspot\n")
        done = _bash(snippet)
        assert done.returncode == 0, done.stderr
        assert 'Setup password: abcd-efgh-2345' in done.stdout
        assert 'No QR code: sudo apt install qrencode' in done.stdout

    def test_the_factory_never_asks_for_the_card(self):
        setup = (REPO / 'controller/shared/setup.sh').read_text(encoding='utf-8')
        assert 'OWL_FACTORY=1 bash "${SCRIPT_DIR}/../setup/install_firstboot.sh" --setup-password' in setup
        firstboot = (REPO / self.SCRIPT).read_text(encoding='utf-8')
        mode = firstboot.split('--setup-password)')[1].split(';;')[0]
        assert 'if [[ -t 1 ]]; then' in mode, 'only for a person at a terminal, never into a log'
        guard = firstboot.split('show_setup_card() {')[1].split('\n}\n')[0]
        assert '[[ "${OWL_FACTORY:-0}" != "1" && ! -f /etc/owl-release/factory ]] || return 0' in guard

    def test_setup_installs_the_qr_tool(self):
        setup = (REPO / 'controller/shared/setup.sh').read_text(encoding='utf-8')
        lines = [line for line in setup.splitlines() if 'apt-get install -y' in line and 'nginx' in line]
        assert len(lines) == 2 and all(line.rstrip().endswith(' qrencode') for line in lines)


@pytest.mark.unit
class TestSecurityStepOnASelfBuiltOwl:

    def test_a_failure_only_warns_unless_the_unit_is_sold_by_noktura(self):
        setup = (REPO / 'controller/shared/setup.sh').read_text(encoding='utf-8')
        assert '&& ( "$FACTORY" != "1" || "$STATUS_CE_HARDENING" == "${TICK}" ) ]]; then' in setup
        done = setup.split('[COMPLETE] OWL setup completed successfully!')[1][:700]
        assert 'if [[ "$STATUS_CE_HARDENING" != "${TICK}" ]]; then' in done
        assert '[WARN] Security settings not applied. Retry: sudo bash ~/owl/tools/ce_hardening_setup.sh' in done
