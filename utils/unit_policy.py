"""What kind of unit this is, and what that switches on or off (3.30).

A Noktura-built unit carries a root-owned marker, written once by
tools/ce_hardening_setup.sh --factory. A self-built OWL has none and keeps the
behaviour its owner set up. Nothing here needs root: the marker is only read.
"""

import os

FACTORY_MARKER = '/etc/owl-release/factory'

AGENT_OFF_BUILDER = ('The assistant is off on this unit. To turn it on, set '
                     'enable = True under [Agent] in config/CONTROLLER.ini '
                     'and restart.')
AGENT_OFF_FACTORY = 'The assistant is not available on this unit.'


def is_factory_unit():
    """True on a unit built by Noktura (owl_setup.sh --factory)."""
    return os.path.exists(os.environ.get('OWL_FACTORY_MARKER', FACTORY_MARKER))


def agent_enabled(config):
    """The AI assistant runs only where the owner switched it on in
    CONTROLLER.ini ([Agent] enable = True), and never on a factory unit.

    config: a ConfigParser that has read CONTROLLER.ini.
    """
    if is_factory_unit():
        return False
    try:
        return config.getboolean('Agent', 'enable', fallback=False)
    except (ValueError, AttributeError):
        return False


def is_agent_route(path):
    """The assistant's routes and the routes of the widgets it makes."""
    return path == '/api/widgets' or path.startswith(('/api/agent/', '/api/widgets/'))


def agent_off_note():
    """One line for the Assistant panel when it is off."""
    return AGENT_OFF_FACTORY if is_factory_unit() else AGENT_OFF_BUILDER
