#!/bin/bash
# =============================================================================
# verify_release.sh - is this ref a release this unit may install? (3.30)
# =============================================================================
#
# owl_update.sh runs this after the fetch and before it changes anything. It
# changes nothing itself: it reads the fetched tag and the unit's release
# settings, prints what it found, and answers with its exit code.
#
#   bash tools/verify_release.sh --ref v3.31.0 --type tag --installed 3.30.0
#
#   0   install it
#   10  not a tag signed by a key this unit trusts (and this unit insists)
#   11  older than what is installed (factory units; --allow-downgrade lifts it)
#   2   bad arguments
#
# THE UNIT'S RELEASE SETTINGS (root-owned, /etc/owl-release, outside the
# repository so an update cannot rewrite them; tools/ce_hardening_setup.sh
# installs them)
#   allowed_signers   the public key(s) releases are signed with (ssh-keygen
#                     "allowed signers" format). No file: nothing is checked.
#   factory           a unit built by the factory tool. It insists on a signed
#                     tag and does not install older releases.
#   enforce-signed    a self-built unit whose owner wants the same insistence.
#                     Without it a self-built unit checks and only warns.
#   allow-unsigned    bench work: lifts the insistence. Created by hand as
#                     root, never by the factory tool.
#
# A release tag may sit on any branch: the signature is what is checked.
# SSH signatures (git tag -s with gpg.format=ssh), so no GnuPG on the unit.
# =============================================================================
set -u

RELEASE_DIR="${OWL_RELEASE_DIR:-/etc/owl-release}"
SIGNERS="$RELEASE_DIR/allowed_signers"

REF="" TYPE="" INSTALLED="" ALLOW_DOWNGRADE=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --ref)             REF="${2:-}"; shift 2 ;;
        --type)            TYPE="${2:-}"; shift 2 ;;
        --installed)       INSTALLED="${2:-}"; shift 2 ;;
        --allow-downgrade) ALLOW_DOWNGRADE=1; shift ;;
        *) echo "verify_release: unknown option: $1" >&2; exit 2 ;;
    esac
done
if [[ -z "$REF" || ( "$TYPE" != "tag" && "$TYPE" != "branch" ) ]]; then
    echo "usage: verify_release.sh --ref REF --type tag|branch [--installed X.Y.Z] [--allow-downgrade]" >&2
    exit 2
fi

FACTORY=0
[[ -f "$RELEASE_DIR/factory" ]] && FACTORY=1
INSIST=0
if [[ -s "$SIGNERS" && ! -f "$RELEASE_DIR/allow-unsigned" ]] \
   && [[ "$FACTORY" == "1" || -f "$RELEASE_DIR/enforce-signed" ]]; then
    INSIST=1
fi

# --- No older release on a factory unit -----------------------------------------
# The automatic rollback after a failed update never comes through here.
if [[ "$FACTORY" == "1" && "$ALLOW_DOWNGRADE" != "1" && "$TYPE" == "tag" \
      && "$REF" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ && "$INSTALLED" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ \
      && "${REF#v}" != "$INSTALLED" ]]; then
    lowest="$(printf '%s\n%s\n' "${REF#v}" "$INSTALLED" | sort -V | head -n 1)"
    if [[ "$lowest" == "${REF#v}" ]]; then
        echo "Release check: $REF is older than the installed $INSTALLED. Refused."
        exit 11
    fi
fi

# --- Signature --------------------------------------------------------------------
if [[ ! -s "$SIGNERS" ]]; then
    echo "Release check: no release key on this unit ($SIGNERS), so the signature was not checked."
    exit 0
fi

signed=0
detail="it is a branch, not a release tag"
if [[ "$TYPE" == "tag" ]]; then
    if [[ "$(git cat-file -t "refs/tags/$REF" 2>/dev/null)" != "tag" ]]; then
        detail="the tag carries no signature"
    elif detail="$(git -c gpg.format=ssh -c gpg.ssh.program=ssh-keygen \
                       -c gpg.ssh.allowedSignersFile="$SIGNERS" \
                       verify-tag "refs/tags/$REF" 2>&1)"; then
        # The signature covers the name written inside the tag, not the name
        # it was fetched under. An old signed release offered under a newer
        # name would pass the signature and the "no older release" check.
        named="$(git cat-file tag "refs/tags/$REF" 2>/dev/null | sed -n 's/^tag //p' | head -n 1)"
        if [[ "$named" == "$REF" ]]; then
            signed=1
        else
            detail="the signed tag inside is ${named:-unnamed}, not $REF"
        fi
    else
        detail="$(echo "$detail" | tr '\n' ' ' | cut -c 1-200)"
    fi
fi

if [[ "$signed" == "1" ]]; then
    echo "Release check: $REF is signed by a key this unit trusts."
    exit 0
fi
if [[ "$INSIST" == "1" ]]; then
    echo "Release check: $REF is not signed by a key this unit trusts ($detail). Refused."
    exit 10
fi
echo "WARNING: $REF is not signed by a key this unit trusts ($detail). Installing anyway: this unit only warns."
exit 0
