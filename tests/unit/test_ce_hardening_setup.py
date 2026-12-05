"""tools/ce_hardening_setup.sh (3.30): the
root-side security settings. A unit that reached 3.30 by update runs it once
by hand, so it has to be safe to run twice and must never leave SSH or the
firewall in a state the owner cannot get back from.

The script runs whole against a scratch root (OWL_SYSTEM_ROOT): files land
under tmp_path and every system command is written to commands.log instead of
being run."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / 'tools' / 'ce_hardening_setup.sh'

pytestmark = pytest.mark.unit

SUMMARY = """OWL Dashboard Configuration
==========================
Mode: Standalone
SSID: OWL-1A2B
WiFi Password: correct-horse
IP Address: 10.42.0.1/24

MQTT Configuration:
- Broker: localhost:1883 (local broker)
- Network Access: 10.42.0.1:1883
"""

RELEASE_KEY = 'release@noktura.tech namespaces="git" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTests'
RELEASE_SIGNERS = '# The public key(s) OWL releases are signed with.\n\n' + RELEASE_KEY + '\n'
SSHD_CONFIG = 'Include /etc/ssh/sshd_config.d/*.conf\nKbdInteractiveAuthentication no\nUsePAM yes\n'
BOOT_CONFIG = 'dtparam=audio=on\n[cm5]\ndtoverlay=dwc2,dr_mode=host\n'


class Unit:
    """A scratch root that looks enough like an OWL for the script."""

    def __init__(self, root):
        self.root = root
        self.repo = root / 'home/owl/owl'
        (self.repo / 'config').mkdir(parents=True)
        (self.repo / 'tools').mkdir()
        (self.repo / 'tools' / 'release_signers').write_text(RELEASE_SIGNERS, newline='\n')
        self.write('etc/ssh/sshd_config', SSHD_CONFIG)
        self.write('boot/firmware/config.txt', BOOT_CONFIG)

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, newline='\n')
        return path

    def read(self, relative):
        return (self.root / relative).read_text()

    def exists(self, relative):
        return (self.root / relative).exists()

    def controller(self, gps):
        self.write('etc/systemd/system/owl-controller.service', '[Unit]\n')
        (self.repo / 'config/CONTROLLER.ini').write_text(
            '[MQTT]\nbroker_ip = localhost\n\n[GPS]\n' + gps, newline='\n')

    def run(self, *args):
        env = dict(os.environ, OWL_SYSTEM_ROOT=str(self.root), OWL_USER='owl',
                   OWL_REPO_DIR=str(self.repo))
        log = self.root / 'commands.log'
        if log.exists():
            log.unlink()
        # Well under a second on a Pi or in CI. Git Bash on Windows starts
        # each command slowly, and a parallel run multiplies that.
        return subprocess.run(['bash', str(SCRIPT), *args], env=env,
                              capture_output=True, text=True, timeout=300)

    def commands(self):
        log = self.root / 'commands.log'
        return log.read_text().splitlines() if log.exists() else []


@pytest.fixture
def unit(tmp_path):
    if shutil.which('bash') is None:
        pytest.skip('needs bash')
    return Unit(tmp_path)


def ok(result):
    assert result.returncode == 0, result.stdout + result.stderr
    return result


# ---- a self-built OWL: the invisible changes only ---------------------------

def test_a_self_built_owl_gets_no_ssh_lockout_and_keeps_bluetooth(unit):
    """A builder's install gets the summary file clean-up, the no-routing
    rule and the port 8500 rule, and nothing that changes how they log in or
    which radios work."""
    result = ok(unit.run())
    assert not unit.exists('etc/owl-release/factory')
    assert not unit.exists('etc/ssh/sshd_config.d/60-owl-lockout.conf')
    assert unit.read('boot/firmware/config.txt') == BOOT_CONFIG
    touched = [c for c in unit.commands() if 'owl-ssh-switch' not in c]      # the app's SSH switch is for every OWL
    assert not [c for c in touched if 'ssh' in c or 'bluetooth' in c]
    assert 'self-built unit' in result.stdout


def test_the_hotspot_password_leaves_the_summary_file(unit):
    unit.write('opt/owl-dash-config.txt', SUMMARY)
    ok(unit.run())
    cleaned = unit.read('opt/owl-dash-config.txt')
    assert 'password' not in cleaned.lower()
    assert 'correct-horse' not in cleaned
    assert '10.42.0.1:1883' not in cleaned, 'the broker has listened on loopback only since 3.19'
    assert '- Broker: localhost:1883 (local broker)' in cleaned
    assert 'SSID: OWL-1A2B' in cleaned, 'only the secret goes'


def test_no_summary_file_is_not_an_error(unit):
    ok(unit.run())
    assert not unit.exists('opt/owl-dash-config.txt')


def test_forwarding_is_dropped_at_every_start(unit):
    """A11: NetworkManager's shared mode forwards and NATs; its rules are in
    filter and nat, so the drop goes in mangle where it is not theirs to undo."""
    ok(unit.run())
    helper = unit.read('usr/local/sbin/owl-no-forward')
    assert 'iptables -w 5 -t mangle -I FORWARD 1 -j DROP' in helper
    assert 'iptables -w 5 -t mangle -C FORWARD -j DROP' in helper, 'checked first: no duplicate rule per boot'
    service = unit.read('etc/systemd/system/owl-no-forward.service')
    assert 'ExecStart=/usr/local/sbin/owl-no-forward' in service
    assert 'Before=network-pre.target' in service, 'in place before the hotspot comes up'
    assert 'WantedBy=multi-user.target' in service
    commands = unit.commands()
    assert 'systemctl enable owl-no-forward.service' in commands
    assert 'systemctl restart owl-no-forward.service' in commands


def test_an_owl_closes_port_8500(unit):
    """A12: no OWL listens on 8500; 3.29 opened it on every unit."""
    result = ok(unit.run())
    assert 'ufw delete allow 8500/tcp' in unit.commands()
    assert not [c for c in unit.commands() if c.startswith('ufw allow')]
    assert 'port 8500 closed' in result.stdout


# ---- the in-cab controller: port 8500 follows the GPS source -----------------

@pytest.mark.parametrize('gps, opened', [
    ('source = tcp\nnmea_port = 8500\n', '8500'),
    ('source = tcp\nnmea_port = 9100\n', '9100'),
    ('source = TCP\n', '8500'),
    ('enable = True\nnmea_port = 8500\n', '8500'),                  # the old spelling of source = tcp
    ('source = none\nenable = True\n', '8500'),
])
def test_a_controller_taking_gps_over_tcp_keeps_its_port(unit, gps, opened):
    """A rig whose router forwards NMEA must not lose GPS when this runs."""
    unit.controller(gps)
    result = ok(unit.run())
    assert f"ufw allow {opened}/tcp comment GPS NMEA over TCP" in unit.commands()
    assert not [c for c in unit.commands() if c.startswith('ufw delete')]
    assert f'port {opened} open' in result.stdout


@pytest.mark.parametrize('gps', [
    'source = none\nenable = False\nnmea_port = 8500\n',
    'source = serial\nport = /dev/ttyACM0\n',
    'source = gpsd\nenable = True\n',                               # an explicit source wins over the old key
    '',
])
def test_a_controller_not_using_tcp_gps_closes_the_port(unit, gps):
    unit.controller(gps)
    result = ok(unit.run())
    assert 'ufw delete allow 8500/tcp' in unit.commands()
    assert not [c for c in unit.commands() if c.startswith('ufw allow')]
    assert 'run this again to open it' in result.stdout, 'the way back is on the screen'


def test_a_controller_is_not_given_the_owl_only_steps(unit):
    """A controller gets the rig login and the port 8500 rule, nothing else."""
    unit.controller('source = none\n')
    ok(unit.run('--factory'))
    assert not unit.exists('usr/local/sbin/owl-no-forward')
    assert not unit.exists('etc/ssh/sshd_config.d/60-owl-lockout.conf')
    assert unit.read('boot/firmware/config.txt') == BOOT_CONFIG


def test_the_controller_flag_wins_before_its_service_exists(unit):
    (unit.repo / 'config/CONTROLLER.ini').write_text('[GPS]\nsource = tcp\n', newline='\n')
    ok(unit.run('--controller'))
    assert 'ufw allow 8500/tcp comment GPS NMEA over TCP' in unit.commands()


# ---- a factory unit: SSH lockout and Bluetooth off ---------------------------

def test_a_factory_unit_is_remembered(unit):
    ok(unit.run('--factory'))
    assert unit.exists('etc/owl-release/factory')
    again = ok(unit.run())                                          # no flag: a hand re-run after an update
    assert 'factory unit' in again.stdout
    assert unit.exists('etc/ssh/sshd_config.d/60-owl-lockout.conf')


def test_a_factory_unit_locks_out_an_address_not_the_owner(unit):
    """A3. Per source address and time-limited: nobody on the network can
    lock the owner out, and it clears by itself."""
    ok(unit.run('--factory'))
    dropin = unit.read('etc/ssh/sshd_config.d/60-owl-lockout.conf')
    settings = [line for line in dropin.splitlines() if line and not line.startswith('#')]
    assert settings == ['PerSourcePenalties authfail:151s min:300s max:301s']
    assert 'systemctl reload ssh.service' in unit.commands()
    # nothing that could lock every login: PAM and the account are not touched
    assert not unit.exists('etc/pam.d')
    assert not [c for c in unit.commands() if 'faillock' in c or 'passwd' in c]


def test_ssh_is_left_alone_when_sshd_would_not_read_the_setting(unit):
    """A drop-in sshd never reads is a lockout that looks set and is not."""
    unit.write('etc/ssh/sshd_config', 'UsePAM yes\n')
    result = unit.run('--factory')
    assert result.returncode == 1
    assert 'does not read sshd_config.d' in result.stderr
    assert not unit.exists('etc/ssh/sshd_config.d/60-owl-lockout.conf')


def test_a_factory_unit_has_bluetooth_off_under_its_own_all_header(unit):
    """A6. BOOT_CONFIG ends inside a [cm5] filter: without its own [all] the
    line would apply to that board only."""
    result = ok(unit.run('--factory'))
    config = unit.read('boot/firmware/config.txt')
    assert config.startswith(BOOT_CONFIG), 'nothing that was there is changed'
    assert config.endswith('[all]\ndtoverlay=disable-bt\n')
    assert 'systemctl disable --now bluetooth.service hciuart.service' in unit.commands()
    assert 'restart the OWL' in result.stdout


def test_running_it_again_changes_nothing(unit):
    unit.write('opt/owl-dash-config.txt', SUMMARY)
    ok(unit.run('--factory'))
    tracked = ['opt/owl-dash-config.txt', 'boot/firmware/config.txt',
               'etc/ssh/sshd_config.d/60-owl-lockout.conf', 'usr/local/sbin/owl-no-forward',
               'etc/systemd/system/owl-no-forward.service', 'etc/owl-release/factory']
    before = {name: unit.read(name) for name in tracked}
    again = ok(unit.run('--factory'))
    assert {name: unit.read(name) for name in tracked} == before
    assert unit.read('boot/firmware/config.txt').count('dtoverlay=disable-bt') == 1
    assert 'SSH lockout already set' in again.stdout
    assert 'Bluetooth already off' in again.stdout
    assert 'restart the OWL' not in again.stdout
    assert not [c for c in unit.commands() if 'reload ssh' in c], 'sshd is not disturbed for nothing'


def test_an_unknown_option_changes_nothing(unit):
    result = unit.run('--factroy')
    assert result.returncode == 1
    assert not unit.exists('etc/owl-release')


def test_it_refuses_to_run_as_root_without_an_owl_user(unit):
    env = dict(os.environ, OWL_SYSTEM_ROOT=str(unit.root), OWL_USER='root', OWL_REPO_DIR=str(unit.repo))
    result = subprocess.run(['bash', str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert "from the OWL user's account" in result.stderr


# ---- the setup scripts call it, after their firewall step --------------------

def source(relative):
    return (REPO / relative).read_text(encoding='utf-8')


def test_owl_setup_runs_it_after_the_firewall_is_rebuilt():
    """controller/shared/setup.sh resets ufw on every run: a rule set before
    that is gone. The summary file is rewritten on every run too, so the
    password line must be out of the script itself."""
    script = source('controller/shared/setup.sh')
    call = script.index('tools/ce_hardening_setup.sh" $HARDENING_ARGS')
    assert script.index('sudo ufw --force enable') < call
    assert script.index('sudo tee /opt/owl-dash-config.txt') < call
    assert 'WiFi Password' not in script
    assert 'Network Access: 10.42.0.1:1883' not in script
    assert 'ufw allow 8500' not in script
    assert '"$STATUS_CE_HARDENING" == "${TICK}"' in script, 'a failed run is not a finished setup'


def test_a_factory_install_says_so_all_the_way_down():
    owl_setup = source('owl_setup.sh')
    factory_call = owl_setup[owl_setup.index('--mode standalone'):]
    factory_call = factory_call[:factory_call.index('--arm-firstboot')]
    assert '--factory' in factory_call
    shared = source('controller/shared/setup.sh')
    assert '--factory) FACTORY=1; shift ;;' in shared
    assert 'HARDENING_ARGS="--factory"' in shared


def test_a_builder_who_declines_the_dashboard_still_gets_it():
    """Rule 4 as found on 2026-12-02: model_support_setup.sh never reached
    this install, because only the dashboard step called it."""
    owl_setup = source('owl_setup.sh')
    declined = owl_setup[owl_setup.index('Dashboard setup skipped'):]
    assert 'tools/ce_hardening_setup.sh' in declined[:600]


def test_the_controller_setup_opens_8500_only_for_tcp_gps():
    script = source('controller/networked/in-cab_controller_setup.sh')
    firewall = script[script.index('configure_firewall() {'):script.index('# Step 9: Create systemd service')]
    assert 'ufw allow 8500' not in firewall
    main = script[script.index('\nmain() {'):]
    assert main.index('create_controller_ini') < main.index('run_ce_hardening')
    assert main.index('start_services') < main.index('run_ce_hardening'), 'ufw is enabled in start_services'
    assert 'ce_hardening_setup.sh" --controller' in script


# ---- 3.30 helpers the dashboard runs through sudo -------------

def bash(script, *args):
    return subprocess.run(['bash', str(script), *args], capture_output=True, text=True, timeout=30)


def test_the_ssh_switch_takes_one_word_and_sudo_allows_only_those(unit):
    """A20: the owner turns SSH off, and on again, from the app. The sudo
    rule names a root-owned file and the two words it takes: nothing from
    the request ever reaches a root shell."""
    ok(unit.run())
    helper = unit.root / 'usr/local/sbin/owl-ssh-switch'
    rule = unit.read('etc/sudoers.d/96-owl-ssh-switch')
    assert ('owl ALL=(root) NOPASSWD: /usr/local/sbin/owl-ssh-switch on, '
            '/usr/local/sbin/owl-ssh-switch off\n') in rule
    assert '*' not in rule, 'no wildcard arguments'
    assert [c for c in unit.commands()
            if c.startswith('chown root:root ') and c.endswith('usr/local/sbin/owl-ssh-switch')]
    text = helper.read_text()
    assert 'systemctl enable --now ssh.service' in text
    assert 'systemctl disable --now ssh.service' in text
    assert bash(helper, 'maybe').returncode == 2
    assert bash(helper).returncode == 2
    assert bash(helper, 'on; reboot').returncode == 2


def test_erase_is_asked_for_through_one_fixed_command(unit):
    """A15: sudo lets the dashboard ask ("request"). The erase itself ("run")
    is only ever started by the unit's own start-up, as root."""
    ok(unit.run())
    rule = unit.read('etc/sudoers.d/96-owl-erase')
    assert 'owl ALL=(root) NOPASSWD: /usr/local/sbin/owl-erase request\n' in rule
    assert 'owl-erase run' not in rule
    helper = unit.root / 'usr/local/sbin/owl-erase'
    text = helper.read_text()
    assert 'OWL_USER="owl"' in text
    assert f'REPO="{unit.repo}"' in text
    assert '@OWL_USER@' not in text and '@REPO@' not in text, 'every placeholder was filled in'
    assert subprocess.run(['bash', '-n', str(helper)], capture_output=True).returncode == 0
    assert bash(helper, 'everything').returncode == 2
    assert bash(helper).returncode == 2


def test_erase_runs_before_the_owl_starts_and_only_when_asked(unit):
    ok(unit.run())
    service = unit.read('etc/systemd/system/owl-erase.service')
    assert 'ConditionPathExists=/var/lib/owl/erase-pending' in service
    assert 'Before=owl.service owl-dash.service owl-firstboot.service mosquitto.service' in service
    assert 'After=local-fs.target NetworkManager.service' in service, 'nmcli needs NetworkManager'
    assert 'ExecStart=/usr/local/sbin/owl-erase run' in service
    assert 'Requires' not in service, 'a failed erase must not stop the OWL from starting'
    assert 'systemctl enable owl-erase.service' in unit.commands()


def test_erase_cannot_leave_a_unit_nobody_can_reach(unit):
    """The lockout checks, read from the helper: no way back in means no
    erase; the hotspot comes back by itself; a unit with no stored setup
    password keeps the one its owner knows; SSH is switched back on."""
    ok(unit.run())
    text = unit.read('usr/local/sbin/owl-erase')
    request = text.split('request)')[1].split('run)')[0]
    assert request.index('no_way_back') < request.index('> "$MARKER"'), 'checked before anything changes'
    assert "grep -q '^ethernet:connected'" in request
    assert 'exit 3' in request
    run = text.split('run)')[1]
    assert 'connection.autoconnect yes' in run
    assert 'if [ -s "$SETUP_PSK_FILE" ]; then' in run
    assert '/usr/local/sbin/owl-ssh-switch on' in run
    assert 'case "$keep" in *" $uuid "*) continue ;; esac' in run, 'the hotspot profile is never deleted'


def test_an_erase_cut_off_runs_again_but_not_for_ever(unit):
    """The marker goes last, so a power cut repeats the erase. A step that
    keeps failing is given up on after three starts: otherwise every start
    would erase what the owner has recorded since."""
    ok(unit.run())
    run = unit.read('usr/local/sbin/owl-erase').split('run)')[1]
    assert 'MAX_ATTEMPTS=3' in unit.read('usr/local/sbin/owl-erase')
    assert run.index('security_log erase ok') < run.rindex('rm -f "$MARKER"')
    assert run.index('erase_user_data.py') < run.index('security_log erase ok'), \
        'the log is erased first; the erase is its one entry'
    gave_up = run.split('if [ "$attempts" -gt "$MAX_ATTEMPTS" ]; then')[1].split('fi')[0]
    assert 'rm -f "$MARKER"' in gave_up and 'erase failed reason=gave_up' in gave_up
    assert 'fstrim -a' in run and 'owl-firstboot.flag' in unit.read('usr/local/sbin/owl-erase')


def test_erase_is_refused_while_an_update_is_part_way(unit):
    """A roll-back after the erase would bring the old settings back."""
    ok(unit.run())
    request = unit.read('usr/local/sbin/owl-erase').split('request)')[1].split('run)')[0]
    assert 'if [ -e "$REPO/.update_journal.json" ]; then' in request
    assert request.index('update_in_progress') < request.index('no_way_back') < request.index('"$MARKER"')
    assert 'exit 4' in request


def test_erase_leaves_ssh_as_the_unit_was_shipped(unit):
    """On, the factory password back where the unit has one stored, and no
    keys left behind. Keys stay where SSH takes no passwords: removing them
    would leave no way in over SSH."""
    ok(unit.run())
    run = unit.read('usr/local/sbin/owl-erase').split('run)')[1]
    assert 'SSH_FACTORY_HASH=/etc/owl-identity/ssh_factory_hash' in unit.read('usr/local/sbin/owl-erase')
    assert 'usermod -p "$hash" "$OWL_USER"' in run
    assert "grep -Eq '^[$][0-9a-z]+[$][./A-Za-z0-9$=,]{20,250}$'" in run, 'only a password hash is ever applied'
    keys = run.index('rm -f "$owl_home/.ssh/authorized_keys"')
    guard = run.index('passwordauthentication')
    assert run.index('owl-ssh-switch on') < run.index('usermod -p') < guard < keys


def test_erase_runs_the_owners_files_as_the_owner_not_as_root(unit):
    """The repository belongs to the OWL user. Root must never run a file
    from it."""
    ok(unit.run())
    text = unit.read('usr/local/sbin/owl-erase')
    repo_lines = [line for line in text.splitlines() if '$REPO' in line and not line.startswith('REPO=')
                  # looking whether a file is there runs nothing
                  and not line.strip().startswith('if [ -e "$REPO/')]
    assert repo_lines
    for line in repo_lines:
        assert 'runuser -u "$OWL_USER" --' in line, line


def test_the_journal_is_kept_across_restarts_with_a_cap(unit):
    """A16: SSH logins are in the system journal, not the OWL's own log."""
    result = ok(unit.run())
    dropin = unit.read('etc/systemd/journald.conf.d/60-owl.conf')
    assert '[Journal]\nStorage=persistent\nSystemMaxUse=50M\n' in dropin
    assert 'systemctl restart systemd-journald' in unit.commands()
    assert 'journal kept on disk' in result.stdout
    again = ok(unit.run())
    assert 'journal already kept on disk' in again.stdout
    assert 'systemctl restart systemd-journald' not in unit.commands()


def test_a_self_built_owl_gets_the_helpers_too(unit):
    """Erase, the security log and the SSH switch are for every OWL, and none
    of them shows until the owner goes looking."""
    ok(unit.run())
    for path in ('usr/local/sbin/owl-ssh-switch', 'usr/local/sbin/owl-erase',
                 'etc/systemd/system/owl-erase.service', 'etc/systemd/journald.conf.d/60-owl.conf'):
        assert unit.exists(path), path


def test_the_controller_gets_none_of_the_owl_helpers(unit):
    """The in-cab controller has no SSH switch, erase or OS update helper."""
    unit.controller('source = none\n')
    ok(unit.run())
    for path in ('usr/local/sbin/owl-ssh-switch', 'usr/local/sbin/owl-erase',
                 'etc/sudoers.d/96-owl-erase', 'etc/sudoers.d/96-owl-ssh-switch',
                 'etc/systemd/system/owl-erase.service', 'etc/systemd/journald.conf.d/60-owl.conf'):
        assert not unit.exists(path), path


def test_the_helpers_are_the_same_after_a_second_run(unit):
    ok(unit.run())
    tracked = ['usr/local/sbin/owl-ssh-switch', 'usr/local/sbin/owl-erase', 'etc/sudoers.d/96-owl-erase',
               'etc/sudoers.d/96-owl-ssh-switch', 'etc/systemd/system/owl-erase.service']
    before = {name: unit.read(name) for name in tracked}
    ok(unit.run())
    assert {name: unit.read(name) for name in tracked} == before


# ---- 3.30: Debian security updates on a factory unit --------------------

TRIXIE = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nVERSION_CODENAME=trixie\nID=debian\n'


def factory_with_updates(unit, os_release=TRIXIE, keyring='debian-archive-keyring.pgp'):
    unit.write('etc/os-release', os_release)
    if keyring:
        unit.write(f'usr/share/keyrings/{keyring}', '')
    return ok(unit.run('--factory'))


def test_a_factory_unit_reads_the_debian_security_archive_and_nothing_else(unit):
    """The security archive only. The kernel, the Wi-Fi
    firmware, the bootloader and the Hailo driver come from other archives
    and move only with an OWL release."""
    result = factory_with_updates(unit)
    sources = unit.read('etc/owl-release/debian-security.list')
    lines = [line for line in sources.splitlines() if line and not line.startswith('#')]
    assert lines == ['deb [signed-by=/usr/share/keyrings/debian-archive-keyring.pgp] '
                     'http://deb.debian.org/debian-security trixie-security '
                     'main contrib non-free non-free-firmware']
    helper = unit.read('usr/local/sbin/owl-os-updates')
    assert '-o Dir::Etc::sourcelist="$SOURCES" -o Dir::Etc::sourceparts=-' in helper
    assert 'raspberrypi' not in sources and 'raspberrypi' not in helper
    assert 'full-upgrade' not in helper and 'dist-upgrade' not in helper, 'upgrade never removes a package'
    assert 'trixie-security only' in result.stdout


def test_the_owl_never_waits_for_the_install(unit):
    """The install runs alongside the OWL and the OWL never waits. A
    Ute switch that is on at power-up sprays as it always has, so the unit
    has no ordering against owl.service, and 5 minutes is its time limit."""
    factory_with_updates(unit)
    service = unit.read('etc/systemd/system/owl-os-updates.service')
    assert 'ExecStart=/usr/local/sbin/owl-os-updates install' in service
    assert 'TimeoutStartSec=300' in service
    settings = '\n'.join(line for line in service.splitlines() if not line.startswith('#'))
    assert 'owl.service' not in settings and 'owl-dash' not in settings
    assert 'Before=' not in settings
    assert 'Nice=15' in service and 'IOSchedulingClass=idle' in service
    owl_units = [(REPO / 'owl_setup.sh').read_text(encoding='utf-8'),
                 (REPO / 'controller/shared/setup.sh').read_text(encoding='utf-8')]
    assert not [text for text in owl_units if 'owl-os-updates' in text], \
        'neither OWL service is made to depend on it'


def test_the_install_uses_no_network_and_restarts_no_service(unit):
    factory_with_updates(unit)
    install = unit.read('usr/local/sbin/owl-os-updates').split('install)')[1]
    assert '--no-download --ignore-missing upgrade' in install
    assert "exit 101" in install, 'policy-rc.d: services a package wants restarted keep running'
    assert install.index('exit 101') < install.index('--no-download'), 'in place before anything installs'
    assert "trap 'grep -qF \"$POLICY_MARK\" \"$POLICY\" 2>/dev/null && rm -f \"$POLICY\"' EXIT" in install
    assert 'if [ ! -e "$POLICY" ]; then' in install, 'a policy file that is not ours is left alone'
    assert 'reboot' not in install and 'systemctl' not in install, 'it never restarts the unit or a service'
    assert '--force-confold' in unit.read('usr/local/sbin/owl-os-updates'), 'the OWL keeps its own config files'


def test_a_cut_off_install_is_picked_up_at_the_next_start(unit):
    """Power goes with the key: a half-installed package is finished first."""
    factory_with_updates(unit)
    install = unit.read('usr/local/sbin/owl-os-updates').split('install)')[1]
    assert install.index('dpkg --configure -a') < install.index('--no-download')
    assert 'grep -qF "$POLICY_MARK" "$POLICY"; then rm -f "$POLICY"; fi' in install, \
        'a policy file left by the power cut is removed'
    assert install.rstrip().endswith('exit 0\n    ;;') or 'exit 0\n    ;;\n*)' in install, \
        'a failed install is not a failed start'


def test_not_next_time_works_once(unit):
    factory_with_updates(unit)
    install = unit.read('usr/local/sbin/owl-os-updates').split('install)')[1]
    skipped = install.split('if [ -e "$SKIP" ]; then')[1].split('# Services a package')[0]
    assert skipped.index('rm -f "$SKIP"') < skipped.index('if [ ! -e "$POSTPONED" ]; then')
    assert ': > "$POSTPONED"' in skipped and 'action=postponed' in skipped
    assert 'rm -f "$POSTPONED"' in install.split('--no-download')[1], 'offered again after an install'
    helper = unit.read('usr/local/sbin/owl-os-updates')
    assert f'SKIP="$REPO/.os_update_skip"' in helper


def test_one_log_line_per_install_not_per_package(unit):
    factory_with_updates(unit)
    install = unit.read('usr/local/sbin/owl-os-updates').split('install)')[1]
    assert install.count('security_log os_update') == 3, 'postponed, installed, failed'
    assert 'installed=$(( before - ${after:-0} ))' in install


def test_updates_are_looked_for_in_the_background(unit):
    factory_with_updates(unit)
    timer = unit.read('etc/systemd/system/owl-os-updates-download.timer')
    assert 'OnBootSec=15min' in timer and 'OnUnitActiveSec=6h' in timer
    download = unit.read('usr/local/sbin/owl-os-updates').split('download)')[1].split('install)')[0]
    assert '--download-only upgrade' in download
    assert 'apt_security update >/dev/null 2>&1 || exit 0' in download, 'offline is normal, not an error'
    commands = unit.commands()
    assert 'systemctl enable owl-os-updates.service owl-os-updates-download.timer' in commands
    assert 'start owl-os-updates' not in commands and 'enable --now owl-os-updates' not in commands, (
        'the first download waits for the next start: setup still needs the package manager')


def test_nothing_is_downloaded_over_a_phones_internet(unit):
    """An "Internet via phone" session uses the owner's mobile data."""
    from utils.network_manager import PHONE_INTERNET_CON_NAME
    factory_with_updates(unit)
    download = unit.read('usr/local/sbin/owl-os-updates').split('download)')[1].split('install)')[0]
    skip = f"connection show --active 2>/dev/null | grep -qxF '{PHONE_INTERNET_CON_NAME}'; then exit 0; fi"
    assert skip in download
    assert download.index(skip) < download.index('apt_security update'), 'before anything is fetched'


def test_a_self_built_owl_gets_no_automatic_os_updates(unit):
    """OS updates are for factory units. A builder updates their own Pi."""
    unit.write('etc/os-release', TRIXIE)
    ok(unit.run())
    for path in ('etc/owl-release/debian-security.list', 'usr/local/sbin/owl-os-updates',
                 'etc/systemd/system/owl-os-updates.service',
                 'etc/systemd/system/owl-os-updates-download.timer'):
        assert not unit.exists(path), path


def test_a_32_bit_system_is_left_alone_with_a_warning(unit):
    result = factory_with_updates(unit, os_release='ID=raspbian\nVERSION_CODENAME=trixie\n')
    assert not unit.exists('etc/owl-release/debian-security.list')
    assert 'automatic security updates not set up' in result.stderr


def test_an_older_keyring_name_is_found(unit):
    factory_with_updates(unit, keyring='debian-archive-keyring.gpg')
    assert '[signed-by=/usr/share/keyrings/debian-archive-keyring.gpg]' in \
        unit.read('etc/owl-release/debian-security.list')


def test_no_keyring_is_said_out_loud(unit):
    result = factory_with_updates(unit, keyring=None)
    assert 'signed-by' not in unit.read('etc/owl-release/debian-security.list')
    assert 'no Debian archive keyring found' in result.stderr


# ---- 3.30: the key releases are signed with ------------------------------

def test_the_release_key_is_copied_out_of_the_repository(unit):
    """A software update runs as the OWL user and can rewrite the repository.
    What it is checked against is a root-owned copy outside it."""
    result = ok(unit.run('--factory'))
    installed = unit.read('etc/owl-release/allowed_signers')
    assert installed.splitlines()[1:] == [RELEASE_KEY], 'the key and nothing else from the file'
    assert installed.startswith('# Managed by OWL tools/ce_hardening_setup.sh')
    assert [c for c in unit.commands() if c.startswith('chown root:root ') and c.endswith('allowed_signers')]
    assert 'this unit installs signed releases only' in result.stdout
    again = ok(unit.run('--factory'))
    assert 'release key already installed' in again.stdout
    assert unit.read('etc/owl-release/allowed_signers') == installed


def test_a_self_built_owl_gets_the_key_and_only_a_warning_on_an_unsigned_update(unit):
    result = ok(unit.run())
    assert unit.exists('etc/owl-release/allowed_signers'), 'so it can check'
    assert not unit.exists('etc/owl-release/enforce-signed'), 'refusing is opt-in for a builder'
    assert not unit.exists('etc/owl-release/allow-unsigned'), 'the bench flag is never made by a script'
    assert 'installed with a warning' in result.stdout


def test_a_factory_unit_with_no_release_key_is_an_error(unit):
    """It could not check an update, so it must not ship."""
    (unit.repo / 'tools' / 'release_signers').write_text('# no key yet\n', newline='\n')
    result = unit.run('--factory')
    assert result.returncode == 1
    assert 'no release key in tools/release_signers' in result.stderr and 'Do not ship it' in result.stderr
    assert not unit.exists('etc/owl-release/allowed_signers')
    assert unit.exists('usr/local/sbin/owl-erase'), 'the rest of the script still ran'


def test_a_self_built_owl_with_no_release_key_is_a_warning(unit):
    (unit.repo / 'tools' / 'release_signers').unlink()
    result = ok(unit.run())
    assert 'updates are installed without a signature check' in result.stderr


def test_a_key_put_there_by_hand_is_never_replaced(unit):
    """A fork installs its own key."""
    unit.write('etc/owl-release/allowed_signers', 'me@my.fork namespaces="git" ssh-ed25519 AAAAMine\n')
    result = ok(unit.run('--factory'))
    assert unit.read('etc/owl-release/allowed_signers') == 'me@my.fork namespaces="git" ssh-ed25519 AAAAMine\n'
    assert 'put there by hand and is kept' in result.stdout


def test_the_tracked_key_file_has_no_private_key_in_it():
    text = (REPO / 'tools' / 'release_signers').read_text(encoding='utf-8')
    assert 'PRIVATE KEY' not in text
    for line in text.splitlines():
        if line.strip() and not line.startswith('#'):
            assert ' namespaces="git" ssh-' in line, 'one allowed-signers line per key'


def test_the_controller_is_not_given_a_release_key(unit):
    unit.controller('source = none\n')
    ok(unit.run())
    assert not unit.exists('etc/owl-release/allowed_signers')


# ---- 3.30: the rig broker login, on the in-cab controller ---------------
# The helper is the only root part. It is cut out of the script and RUN here,
# with its two paths pointed at a scratch folder and mosquitto_passwd,
# systemctl and chown replaced by stand-ins, because the two ways it could
# lock a rig out (the controller without a login of its own, a broker that
# does not come back) are the tests that matter.

BROKER_PASSWORD = 'ab' * 16


def broker_helper_text():
    text = source('tools/ce_hardening_setup.sh')
    start = text.index('install_helper owl-broker-login "add remove" <<\'EOF\' || return\n')
    body = text[text.index('\n', start) + 1:]
    return body[:body.index('\nEOF\n') + 1]


class Broker:
    """The helper against a scratch /etc/mosquitto."""

    def __init__(self, tmp_path):
        self.etc = tmp_path / 'mosquitto'
        (self.etc / 'conf.d').mkdir(parents=True)
        self.conf = self.etc / 'conf.d' / 'owl_controller.conf'
        self.conf.write_text('allow_anonymous true\nlistener 1883 0.0.0.0\n', newline='\n')
        self.passwd = self.etc / 'owl_passwd'
        self.log = tmp_path / 'calls.log'
        self.dead = tmp_path / 'broker-is-dead'
        self.bin = tmp_path / 'bin'
        self.bin.mkdir()
        log, dead = self.log.as_posix(), self.dead.as_posix()
        self.stub('systemctl', f'echo "systemctl $*" >> "{log}"\n'
                               f'if [ "$1" = is-active ]; then [ ! -e "{dead}" ]; exit $?; fi\n'
                               # a broker "killed" by the new settings comes back with the old ones
                               f'if [ "$1" = restart ] && [ -e "{dead}.once" ]; then rm -f "{dead}.once"; : > "{dead}"; '
                               f'elif [ "$1" = restart ]; then rm -f "{dead}"; fi\nexit 0\n')
        self.stub('chown', f'echo "chown $*" >> "{log}"\n')
        self.stub('sleep', 'exit 0\n')
        # -b FILE NAME PASSWORD adds or replaces; -D FILE NAME deletes
        self.stub('mosquitto_passwd',
                  'if [ "$1" = -b ]; then grep -v "^$3:" "$2" > "$2.t"; echo "$3:hash-of-$4" >> "$2.t"; mv "$2.t" "$2"; '
                  'elif [ "$1" = -D ]; then grep -v "^$3:" "$2" > "$2.t"; mv "$2.t" "$2"; else exit 9; fi\n')
        self.helper = tmp_path / 'owl-broker-login'
        self.helper.write_text(broker_helper_text().replace('/etc/mosquitto', self.etc.as_posix()), newline='\n')

    def stub(self, name, body):
        (self.bin / name).write_text('#!/bin/bash\n' + body, newline='\n')
        (self.bin / name).chmod(0o755)

    def run(self, word, stdin=''):
        bash = shutil.which('bash')
        path = os.pathsep.join([str(self.bin), os.path.dirname(bash)])
        # Bytes in: text mode on Windows would send CR LF, which the helper refuses
        done = subprocess.run([bash, self.helper.as_posix(), word], input=stdin.encode(), capture_output=True,
                              timeout=120, env={'PATH': path})
        done.stdout, done.stderr = done.stdout.decode(), done.stderr.decode()
        return done

    def add(self, name, password=BROKER_PASSWORD):
        return self.run('add', f'{name}\n{password}\n')

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def broker(tmp_path):
    if shutil.which('bash') is None:
        pytest.skip('needs bash')
    return Broker(tmp_path)


def test_broker_add_makes_a_login_and_reloads(broker):
    assert broker.add('owl-3').returncode == 0
    assert broker.passwd.read_text() == f'owl-3:hash-of-{BROKER_PASSWORD}\n'
    assert 'chown mosquitto:mosquitto ' + broker.passwd.as_posix() in broker.calls()
    assert 'systemctl reload mosquitto' in broker.calls()


def test_broker_add_again_replaces_the_login(broker):
    """An OWL joined a second time gets a new password; the old one stops working."""
    broker.add('owl-3')
    broker.add('owl-3', 'cd' * 16)
    assert broker.passwd.read_text() == f"owl-3:hash-of-{'cd' * 16}\n"


@pytest.mark.parametrize('stdin', ['', 'owl-3\n', 'owl-3\nshort\n', 'OWL 3\n' + BROKER_PASSWORD + '\n',
                                   '../etc\n' + BROKER_PASSWORD + '\n', '-D\n' + BROKER_PASSWORD + '\n',
                                   'owl-3\n' + BROKER_PASSWORD + '; reboot\n',
                                   'owl-3\n-b ' + BROKER_PASSWORD + '\n'])
def test_broker_add_refuses_anything_but_a_name_and_a_password(broker, stdin):
    """It runs as root on what the dashboard hands it."""
    assert broker.run('add', stdin).returncode == 2
    assert not broker.passwd.exists() or broker.passwd.read_text() == ''
    assert broker.calls() == []


def test_broker_remove_takes_one_login_out(broker):
    broker.add('owl-3')
    broker.add('owl-4')
    assert broker.run('remove', 'owl-3\n').returncode == 0
    assert broker.passwd.read_text() == f'owl-4:hash-of-{BROKER_PASSWORD}\n'


def test_broker_remove_never_removes_the_controller(broker):
    """The controller is a client of its own broker: without its login the
    whole rig drops off the screen."""
    broker.add('controller')
    assert broker.run('remove', 'controller\n').returncode == 2
    assert 'controller:' in broker.passwd.read_text()


def test_broker_remove_with_nothing_there_is_fine(broker):
    assert broker.run('remove', 'owl-9\n').returncode == 0


def test_broker_on_is_refused_while_the_controller_has_no_login(broker):
    broker.add('owl-3')
    result = broker.run('on')
    assert result.returncode == 3 and 'no_controller_login' in result.stderr
    assert 'allow_anonymous true' in broker.conf.read_text()
    assert 'systemctl restart mosquitto' not in broker.calls()


def test_broker_on_asks_every_client_to_log_in(broker):
    broker.add('controller')
    assert broker.run('on').returncode == 0
    conf = broker.conf.read_text()
    assert 'allow_anonymous false\n' in conf
    assert f'password_file {broker.passwd.as_posix()}\n' in conf
    assert 'listener 1883 0.0.0.0\n' in conf
    assert 'systemctl restart mosquitto' in broker.calls()
    assert not list(broker.conf.parent.glob('*.before')) and not list(broker.conf.parent.glob('*.new'))


def test_broker_off_opens_it_again(broker):
    """The way back for a rig where login was turned on too early."""
    broker.add('controller')
    broker.run('on')
    assert broker.run('off').returncode == 0
    conf = broker.conf.read_text()
    assert 'allow_anonymous true\n' in conf and 'password_file' not in conf
    assert 'listener 1883 0.0.0.0\n' in conf


def test_broker_on_and_off_do_nothing_when_already_there(broker):
    """The dashboard asks at every start: no broker restart unless it changes."""
    before = broker.conf.read_text()
    assert broker.run('off').returncode == 0
    assert broker.conf.read_text() == before
    broker.add('controller')
    broker.run('on')
    restarts = broker.calls().count('systemctl restart mosquitto')
    assert broker.run('on').returncode == 0
    assert broker.calls().count('systemctl restart mosquitto') == restarts


def test_a_broker_that_does_not_come_back_gets_its_old_settings(broker):
    broker.add('controller')
    before = broker.conf.read_text()
    (broker.dead.parent / (broker.dead.name + '.once')).write_text('')
    result = broker.run('on')
    assert result.returncode == 1 and 'broker_did_not_start' in result.stderr
    assert broker.conf.read_text() == before
    assert broker.calls().count('systemctl restart mosquitto') == 2, 'restarted again with the old settings'
    assert broker.run('off').returncode == 0, 'and it is running'


def test_broker_helper_takes_one_known_word(broker):
    for word in ('', 'status', 'add; reboot', '--help'):
        assert broker.run(word).returncode == 2


# ---- the script: installs the helper on the controller only -------------------

def test_the_controller_gets_the_broker_helper_and_its_own_login(unit):
    unit.controller('source = none\n')
    result = ok(unit.run('--controller'))
    assert unit.read('usr/local/sbin/owl-broker-login') == broker_helper_text()
    rule = unit.read('etc/sudoers.d/96-owl-broker-login')
    assert 'owl ALL=(root) NOPASSWD: /usr/local/sbin/owl-broker-login add, /usr/local/sbin/owl-broker-login remove\n' in rule
    assert 'owl-broker-login on' not in rule and 'owl-broker-login off' not in rule, \
        'the switch is this script, run as root: the controller service cannot flip it'
    assert '*' not in rule, 'no wildcard: names and passwords go on standard input'
    ini = (unit.repo / 'config/CONTROLLER.ini').read_text()
    password = [line for line in ini.splitlines() if line.startswith('broker_password = ')]
    assert len(password) == 1 and len(password[0].split(' = ')[1]) == 32
    assert ini.index('[MQTT]') < ini.index('broker_password') < ini.index('[GPS]')
    assert 'broker_ip = localhost' in ini and 'source = none' in ini, 'the rest of the file is as it was'
    commands = unit.commands()
    assert '/usr/local/sbin/owl-broker-login add' in commands
    assert commands[-1] == '/usr/local/sbin/owl-broker-login off' or '/usr/local/sbin/owl-broker-login off' in commands
    assert not [c for c in commands if password[0].split(' = ')[1] in c], 'the password is not on a command line'
    assert 'open to the rig network' in result.stdout


def test_a_second_run_keeps_the_controllers_login_and_a_rig_that_asks_stays_asking(unit):
    unit.controller('source = none\n')
    ini = unit.repo / 'config/CONTROLLER.ini'
    ini.write_text(ini.read_text().replace('[MQTT]\n', f'[MQTT]\nrequire_login = True\nbroker_password = {BROKER_PASSWORD}\n'),
                   newline='\n')
    before = ini.read_text()
    result = ok(unit.run('--controller'))
    assert ini.read_text() == before
    assert '/usr/local/sbin/owl-broker-login on' in unit.commands()
    assert '/usr/local/sbin/owl-broker-login off' not in unit.commands()
    assert 'every OWL must log in' in result.stdout


def test_an_owl_gets_no_broker_helper(unit):
    ok(unit.run())
    assert not unit.exists('usr/local/sbin/owl-broker-login')
    assert not unit.exists('etc/sudoers.d/96-owl-broker-login')
    assert not [c for c in unit.commands() if 'owl-broker-login' in c]


# ---- owl.service on a unit first installed before 3.27 ----------------------------

OLD_SERVICE = ('[Unit]\nDescription=OpenWeedLocator (OWL) Main Application\n\n[Service]\nType=simple\nUser=owl\n'
               'WorkingDirectory=/home/owl/owl\nExecStart=/home/owl/.virtualenvs/owl/bin/python -u /home/owl/owl/owl.py\n'
               'Restart=always\n\n[Install]\nWantedBy=multi-user.target\n')


def test_an_old_service_file_gets_the_lines_a_full_install_writes(unit):
    """Relay pins low after any exit, and the roll-back check before a start.
    The file is edited in place and the OWL is not restarted: it may be
    spraying."""
    unit.write('etc/systemd/system/owl.service', OLD_SERVICE)
    result = ok(unit.run())
    lines = unit.read('etc/systemd/system/owl.service').splitlines()
    start = lines.index('ExecStart=/home/owl/.virtualenvs/owl/bin/python -u /home/owl/owl/owl.py')
    assert lines[start - 1].startswith('ExecStartPre=-/usr/bin/python3 -I ') and lines[start - 1].endswith('/tools/update_guard.py')
    assert lines[start + 1].startswith('ExecStopPost=-/usr/bin/python3 -I ') and lines[start + 1].endswith('/tools/relays_off.py')
    assert 'User=owl' in lines and 'Restart=always' in lines, 'the rest of the file is the unit\'s own'
    assert 'owl.service brought up to date' in result.stdout
    commands = unit.commands()
    assert 'systemctl daemon-reload' in commands
    assert 'restart owl' not in commands and 'stop owl' not in commands


def test_a_current_service_file_is_left_alone(unit):
    unit.write('etc/systemd/system/owl.service', OLD_SERVICE)
    ok(unit.run())
    once = unit.read('etc/systemd/system/owl.service')
    result = ok(unit.run())
    assert unit.read('etc/systemd/system/owl.service') == once
    assert once.count('update_guard.py') == 1 and once.count('relays_off.py') == 1
    assert 'owl.service is up to date' in result.stdout


def test_a_controller_has_no_owl_service_to_touch(unit):
    unit.controller('source = none\n')
    unit.write('etc/systemd/system/owl.service', OLD_SERVICE)
    ok(unit.run())
    assert unit.read('etc/systemd/system/owl.service') == OLD_SERVICE
