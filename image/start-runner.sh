#!/bin/bash
# Runs the runner with a registration the host hands in, then exits after its one job. Runs as
# root after clean-start.sh; the runner itself runs as `runner`.
#
# The container holds no GitHub credential. At each container start the host's registrar
# (registrar/registrar.py) asks GitHub for a just-in-time runner registration, good for this
# runner and one job only, and writes it into /run/werkbank/jit through `docker exec`.
# /run/werkbank is a tmpfs (compose/runner.yml), so it starts empty at every container start.
# This script waits for the registration, writes the runner's settings from it, deletes it, and
# starts the runner. A job can see at most this runner's own settings, which it is already
# running on (docs/github-app.md, "What a job can see").
#
# Settings (compose environment):
#   RUN_AS_ROOT           true: run jobs as root (default false, as on ubuntu-latest)
#   REGISTRATION_TIMEOUT  seconds to wait for the registrar (default 180); then exit, and
#                         Docker's restart asks again
# RUNNER_SCOPE, ORG_NAME, REPO_URL, APP_ID, APP_KEY_VAR, RUNNER_NAME_PREFIX, LABELS and
# RUNNER_GROUP are the registrar's: it reads them from the container's configuration.
set -euo pipefail

RUNNER_DIR=/actions-runner
JIT=/run/werkbank/jit
log() { echo "start-runner: $*"; }
die() { echo "start-runner: $*" >&2; exit 1; }

# A credential in the container's environment is readable by every job (with sudo, from
# /proc/1/environ), which is what this design exists to prevent. Refuse to start with one.
for v in APP_PRIVATE_KEY APP_PRIVATE_KEY_FILE ACCESS_TOKEN RUNNER_TOKEN; do
  [ -z "${!v:-}" ] || die "$v is set in the container's environment; credentials belong on the host (docs/github-app.md)"
done

timeout=${REGISTRATION_TIMEOUT:-180}
# The last start's settings (an ephemeral runner leaves them behind) go before anything else.
cd "$RUNNER_DIR"
rm -f .runner .runner_migrated .credentials .credentials_migrated .credentials_rsaparams
# The registrar delivers only while this marker exists (registrar/registrar.py, waiting()).
touch /run/werkbank/waiting
log "waiting for a registration from the host's registrar (up to ${timeout}s)"
for ((i = 0; i < timeout * 2; i++)); do [ -s "$JIT" ] && break; sleep 0.5; done
[ -s "$JIT" ] || die "no registration after ${timeout}s; is the registrar running on the host? (docs/runners.md)"

# The registration is base64 of a JSON object: settings file name -> base64 of its contents.
config=$(base64 -d "$JIT") || die "the registration is not base64"
rm -f "$JIT" /run/werkbank/waiting
for f in $(jq -r 'keys[]' <<<"$config"); do
  case "$f" in .runner | .credentials | .credentials_rsaparams) ;; *) die "unexpected file '$f' in the registration" ;; esac
  jq -r --arg f "$f" '.[$f]' <<<"$config" | base64 -d > "$f"
  chown runner:runner "$f"; chmod 600 "$f"
done
unset config
[ -s .runner ] && [ -s .credentials ] || die "the registration has no runner settings"
log "registered as $(jq -r '.AgentName // .agentName' .runner)"

# Jobs see none of the settings.
export -n RUNNER_SCOPE ORG_NAME REPO_URL APP_ID APP_KEY_VAR RUNNER_NAME_PREFIX LABELS RUNNER_GROUP \
  RUN_AS_ROOT REGISTRATION_TIMEOUT

# Stopped before or during its job: stop the runner. The registrar removes it from GitHub when the
# container exits.
child=
stop() { trap - TERM INT; [ -n "$child" ] && kill -TERM "$child" 2>/dev/null; wait "$child" 2>/dev/null; exit 0; }
trap stop TERM INT

# The listener itself, not run.sh: run.sh's loop exists to restart a runner after a self-update,
# and a just-in-time runner never updates itself (GitHub registers it with updates disabled).
# Started as plain background commands, so $! is the listener and not a subshell.
if [ "${RUN_AS_ROOT:-false}" = true ]; then
  RUNNER_ALLOW_RUNASROOT=1 ./bin/Runner.Listener run --startuptype service &
else
  setpriv --reuid=runner --regid=runner --init-groups env HOME=/home/runner USER=runner \
    ./bin/Runner.Listener run --startuptype service &
fi
child=$!
set +e
wait "$child"; status=$?
# wait returns early (>128) when a trapped signal arrives; the trap has exited by then.
exit "$status"
