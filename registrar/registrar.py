#!/usr/bin/env python3
"""Register each runner container as it starts, from the host, so no credential enters a container.

A container holds whatever is in it where a job can read it: a job may use sudo, and with it reads
the container's environment, its files and its processes' memory. So the GitHub App's private key
stays on the host, in the deployment's .env, and this loop does the registering:

  1. Docker starts a runner container (first start, or the restart after its one job).
  2. This loop sees the start, reads the runner's settings from the container's configuration
     (RUNNER_SCOPE, ORG_NAME or REPO_URL, APP_ID, APP_KEY_VAR, LABELS, RUNNER_NAME_PREFIX,
     RUNNER_GROUP), and asks GitHub for a just-in-time registration: one runner, one job, never
     self-updating.
  3. It writes the registration into the container's /run/werkbank (a tmpfs, empty at every start)
     through `docker exec` stdin; image/start-runner.sh reads it, deletes it and runs the runner.
  4. When the container exits, it removes the runner from GitHub if it is still there (a runner
     stopped before its job; after a job GitHub has already removed it).

At most one registration per container start, ever: a job can't restart its own container, so it
can't obtain a second registration to run a runner of its own elsewhere. What a job can read is
its own runner's settings, for the runner it is already on.

If this loop is down, starting containers wait (image/start-runner.sh), then exit and are
restarted by Docker; they register as soon as it is back. Running runners are unaffected.

Run:  registrar.py /path/to/deployment [--once]
      registrar.py /path/to/deployment --token   print an App installation token for the
        deployment's runners (good for an hour), for tools on a host with no gh login and no
        overflow controller: the watchdog's runner upgrades (bin/roll.sh) use it.
The deployment directory holds compose.yml and .env. Only the .env variables that containers name
in APP_KEY_VAR are read, and .env is re-read for each registration, so a rotated key takes effect
without a restart. State (what was issued to which container start) and a heartbeat live in
~/Library/Application Support/werkbank/registrar (macOS) or ~/.local/state/werkbank/registrar;
maintenance/host-maintenance.sh alerts when the heartbeat stops.
"""
import base64, calendar, json, os, secrets, select, string, subprocess, sys, time
import urllib.error, urllib.request
from pathlib import Path

LABEL = "io.handarbeit.werkbank.registrar=jit"
API = "https://api.github.com/"
RECONCILE_SECONDS = 30
ARCH = {"amd64": "X64", "arm64": "ARM64", "arm": "ARM"}

if len(sys.argv) < 2 or sys.argv[1].startswith("-"):
    sys.exit("usage: registrar.py /path/to/deployment [--once | --token]")
DEPLOY = Path(sys.argv[1]).resolve()
ONCE = "--once" in sys.argv
TOKEN = "--token" in sys.argv
STATE = Path(os.path.expanduser("~/Library/Application Support/werkbank/registrar" if sys.platform == "darwin"
                                else os.environ.get("XDG_STATE_HOME", "~/.local/state") + "/werkbank/registrar"))
STATE.mkdir(parents=True, exist_ok=True)
_SLUG = "".join(c if c.isascii() and c.isalnum() else "_" for c in str(DEPLOY))
ISSUED = STATE / f"issued-{_SLUG}.json"
HEARTBEAT = STATE / f"heartbeat-{_SLUG}"     # the host watchdog alerts when it goes stale
STUCK = STATE / f"stuck-{_SLUG}"             # the last reconcile error, while reconciling fails


def log(msg):
    print(f"{time.strftime('%F %T')} {msg}", flush=True)


# --- the deployment -------------------------------------------------------------------------------
def docker(*args, input=None, timeout=60):
    return subprocess.run(["docker", *args], cwd=DEPLOY, input=input, capture_output=True, timeout=timeout)


def project_name():
    out = docker("compose", "config", "--format", "json")
    if out.returncode:
        sys.exit(f"docker compose config failed in {DEPLOY}: {out.stderr.decode().strip()[:300]}")
    return json.loads(out.stdout)["name"]


def env_file_value(name):
    """A value from the deployment's .env, read without sourcing it (it is compose's file)."""
    for line in (DEPLOY / ".env").read_text().splitlines():
        k, _, v = line.partition("=")
        if k.strip() == name and v:
            return v.strip().strip('"').strip("'").replace("\\n", "\n")
    return None


INSPECT_SECONDS = 20


def described(out):
    """docker inspect's containers. A container gone since `docker ps` makes it exit 1 but still
    describe the others; reading that as "no containers" would remove every idle registration."""
    try:
        return json.loads(out.stdout or b"[]")
    except ValueError:
        raise RuntimeError(f"docker inspect: exit {out.returncode}: {out.stderr.decode().strip()[:200]}")


def containers(project, unknown=None):
    """The deployment's runner containers, inspected. One container Docker will not describe (seen
    with OrbStack while a container was being torn down: `docker inspect` hung for 25 minutes) must
    not stall the rest, so if inspecting them together times out, each is inspected on its own and
    the ones that still time out are added to `unknown`. Only if none answers does this raise."""
    ids = docker("ps", "-q", "--filter", f"label={LABEL}", "--filter",
                 f"label=com.docker.compose.project={project}").stdout.decode().split()
    if not ids:
        return []
    try:
        return described(docker("inspect", *ids, timeout=INSPECT_SECONDS))
    except subprocess.TimeoutExpired:
        pass
    found, stuck = [], []
    for i in ids:
        try:
            found += described(docker("inspect", i, timeout=INSPECT_SECONDS))
        except subprocess.TimeoutExpired:
            stuck.append(i)
    if not found:
        raise RuntimeError(f"docker is not answering: docker inspect timed out for all {len(ids)} runner containers")
    log(f"docker inspect timed out for {', '.join(stuck)}; carrying on with the other {len(found)}")
    if unknown is not None:
        unknown.update(stuck)
    return found


def settings(c):
    return dict(e.partition("=")[::2] for e in c["Config"]["Env"])


# --- GitHub -----------------------------------------------------------------------------------------
def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=")


def app_jwt(app_id, key):
    now = int(time.time())
    msg = _b64(b'{"alg":"RS256","typ":"JWT"}') + b"." + _b64(json.dumps(
        {"iat": now - 60, "exp": now + 540, "iss": str(app_id)}).encode())
    r, w = os.pipe()                    # the key reaches openssl through a pipe, never a file
    os.write(w, key.encode())
    os.close(w)
    try:
        sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", f"/dev/fd/{r}"], input=msg,
                             capture_output=True, pass_fds=(r,), timeout=30, check=True).stdout
    finally:
        os.close(r)
    return (msg + b"." + _b64(sig)).decode()


def call(path, token, method="GET", body=None):
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + token,
                                          "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
            return resp.status, json.loads(data) if data else None
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:300]


_tokens = {}   # (app id, key var, installation path) -> (token, expires)


def token(app_id, key_var, install_path):
    """An installation token for the App on that org or repo, kept until 10 minutes before expiry."""
    k = (app_id, key_var, install_path)
    if k in _tokens and time.time() < _tokens[k][1] - 600:
        return _tokens[k][0]
    key = env_file_value(key_var)
    if not key:
        raise RuntimeError(f"{key_var} is not set in {DEPLOY / '.env'}")
    jwt = app_jwt(app_id, key)
    st, inst = call(install_path, jwt)
    if st != 200:
        raise RuntimeError(f"App {app_id}: {install_path}: HTTP {st}: {inst}")
    st, t = call(f"app/installations/{inst['id']}/access_tokens", jwt, "POST")
    if st != 201:
        raise RuntimeError(f"App {app_id}: no installation token: HTTP {st}: {t}")
    _tokens[k] = (t["token"], calendar.timegm(time.strptime(t["expires_at"], "%Y-%m-%dT%H:%M:%SZ")))
    return t["token"]


def target(s):
    """(API scope, installation lookup) for a container's settings."""
    scope = (s.get("RUNNER_SCOPE") or "repo").lower()
    if scope.startswith("org"):
        if not s.get("ORG_NAME"):
            raise RuntimeError("ORG_NAME is required for org runners")
        return f"orgs/{s['ORG_NAME']}", f"orgs/{s['ORG_NAME']}/installation"
    if scope.startswith("repo"):
        slug = (s.get("REPO_URL") or "").removeprefix("https://github.com/").rstrip("/").removesuffix(".git")
        if slug.count("/") != 1:
            raise RuntimeError("REPO_URL must be https://github.com/<owner>/<repo>")
        return f"repos/{slug}", f"repos/{slug}/installation"
    raise RuntimeError(f"RUNNER_SCOPE must be org or repo, not {scope!r}")


_groups = {}


def group_id(api, name, tok):
    if not api.startswith("orgs/") or name in ("", "Default"):
        return 1
    if (api, name) not in _groups:
        st, res = call(f"{api}/actions/runner-groups?per_page=100", tok)
        if st != 200:
            raise RuntimeError(f"{api}: runner groups: HTTP {st}: {res}")
        found = [g["id"] for g in res["runner_groups"] if g["name"] == name]
        if not found:
            raise RuntimeError(f"{api}: no runner group {name!r}")
        _groups[(api, name)] = found[0]
    return _groups[(api, name)]


# --- issuing and cleaning up ------------------------------------------------------------------------
def load_issued():
    try:
        return json.loads(ISSUED.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_issued(issued):
    tmp = ISSUED.with_suffix(".tmp")
    tmp.write_text(json.dumps(issued, indent=1))
    tmp.replace(ISSUED)


# image/start-runner.sh creates /run/werkbank/waiting when it starts waiting and deletes it with
# the registration. Delivering only while it exists means a registration never lands in a
# container that already has one (say, if this loop lost its state and saw a running container
# as new), where its job could take it.
WAIT_FOR_WAITING = 90   # seconds: clean-start.sh runs first, and wiping a big job tree takes a while


def waiting(cid):
    out = docker("exec", "-u", "0", cid, "sh", "-c",
                 f"for i in $(seq {WAIT_FOR_WAITING * 2}); do [ -e /run/werkbank/waiting ] && exit 0; "
                 "sleep 0.5; done; exit 4",
                 timeout=WAIT_FOR_WAITING + 30)
    return out.returncode


def deliver(cid, encoded):
    """Write the registration into the container's tmpfs through docker exec stdin (never argv)."""
    out = docker("exec", "-i", "-u", "0", cid, "sh", "-c",
                 "[ -e /run/werkbank/waiting ] || exit 3; umask 077 && "
                 "cat > /run/werkbank/jit.tmp && mv /run/werkbank/jit.tmp /run/werkbank/jit",
                 input=encoded.encode(), timeout=30)
    if out.returncode:
        raise RuntimeError(f"docker exec: exit {out.returncode} {out.stderr.decode().strip()[:200]}")


def issue(c, issued):
    cid, started, name = c["Id"], c["State"]["StartedAt"], c["Name"].lstrip("/")
    s = settings(c)
    # Recorded before anything else: whatever happens next, this start gets no second attempt.
    issued[cid] = {"started": started, "container": name}
    save_issued(issued)
    for v in ("APP_PRIVATE_KEY", "APP_PRIVATE_KEY_FILE", "ACCESS_TOKEN", "RUNNER_TOKEN"):
        if s.get(v):
            log(f"{name}: {v} is in its environment, where every job can read it; not registering it. "
                "Remove it from compose (credentials stay in .env, named by APP_KEY_VAR).")
            return
    if not s.get("APP_ID") or not s.get("APP_KEY_VAR"):
        log(f"{name}: APP_ID and APP_KEY_VAR are required; not registering it")
        return
    w = waiting(cid)
    if w:
        log(f"{name}: not waiting for a registration ({'timed out' if w == 4 else f'exit {w}'}); skipped")
        return
    try:
        api, install = target(s)
        tok = token(s["APP_ID"], s["APP_KEY_VAR"], install)
        arch = docker("image", "inspect", "-f", "{{.Architecture}}", c["Image"]).stdout.decode().strip()
        labels = ["self-hosted", "Linux", ARCH.get(arch, arch.upper() or "X64")]
        labels += [l.strip() for l in (s.get("LABELS") or "").split(",") if l.strip() and l.strip() not in labels]
        runner = "{}-{}".format(s.get("RUNNER_NAME_PREFIX") or "github-runner",
                                "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(13)))
        st, res = call(f"{api}/actions/runners/generate-jitconfig", tok, "POST", {
            "name": runner, "runner_group_id": group_id(api, s.get("RUNNER_GROUP") or "Default", tok),
            "labels": labels, "work_folder": "/_work"})
        if st != 201:
            raise RuntimeError(f"{api}: generate-jitconfig: HTTP {st}: {res}")
        issued[cid].update(api=api, install=install, app=s["APP_ID"], key_var=s["APP_KEY_VAR"],
                           runner=runner, runner_id=res["runner"]["id"])
        save_issued(issued)
        try:
            deliver(cid, res["encoded_jit_config"])
        except Exception:
            remove_runner(issued[cid])
            raise
        log(f"{name}: registered {runner} ({', '.join(labels)})")
    except Exception as e:
        log(f"{name}: not registered: {e}; it retries when it restarts")


def remove_runner(entry):
    """Remove a runner from GitHub if it is still registered (it was stopped before its job)."""
    if "runner_id" not in entry:
        return True
    try:
        tok = token(entry["app"], entry["key_var"], entry["install"])
        st, res = call(f"{entry['api']}/actions/runners/{entry['runner_id']}", tok, "DELETE")
    except Exception as e:
        log(f"{entry['container']}: could not remove {entry['runner']}: {e}; retrying")
        return False
    if st == 204:
        log(f"{entry['container']}: removed {entry['runner']} from GitHub")
    elif st != 404:
        log(f"{entry['container']}: removing {entry['runner']}: HTTP {st}: {res}; retrying")
        return False
    return True


# A service labelled io.handarbeit.werkbank.fresh=true (with `restart: "no"`) gets a new container
# for every job instead of the same one restarted: once its job is done and it exits, it is removed
# here and compose creates a replacement from the image. Nothing a job did, as root or not, reaches
# the next job. For runners that hold production secrets (docs/runners.md, "Fresh runners").
FRESH = "io.handarbeit.werkbank.fresh=true"
_fresh_started = []
_fresh_services = set()   # remembered, so a service whose containers were all removed still comes back


def renew_fresh(project):
    exited = docker("ps", "-aq", "--filter", f"label={FRESH}", "--filter", f"label=com.docker.compose.project={project}",
                    "--filter", "status=exited", "--filter", "status=dead"
                    ).stdout.decode().split()
    _fresh_services.update(docker("ps", "-a", "--format", '{{.Label "com.docker.compose.service"}}', "--filter", f"label={FRESH}",
                          "--filter", f"label=com.docker.compose.project={project}").stdout.decode().split())
    services = _fresh_services
    if exited:
        docker("rm", "-f", *exited)
    if services and (exited or not _fresh_started):   # and once at startup, e.g. after a reboot
        _fresh_started.append(True)
        out = docker("compose", "up", "-d", "--no-recreate", "--no-build", "--pull", "never", *sorted(services), timeout=180)
        if out.returncode:
            log(f"fresh runners: compose up failed: {out.stderr.decode().strip()[-300:]}")
        elif exited:
            log(f"fresh runners: replaced {len(exited)} finished container(s) in {', '.join(sorted(services))}")


def reconcile(project, issued):
    """Register every running container whose current start has no registration yet, and clean up
    after containers that stopped or started again."""
    renew_fresh(project)
    stuck = set()
    running = containers(project, stuck)
    live = {c["Id"]: c for c in running if c["State"]["Running"]}
    for cid, entry in list(issued.items()):
        if any(cid.startswith(i) for i in stuck):
            continue                        # Docker would not say; keep its registration for now
        c = live.get(cid)
        if c and c["State"]["StartedAt"] == entry["started"]:
            continue
        if remove_runner(entry):
            del issued[cid]
    for cid, c in live.items():
        if cid not in issued:
            issue(c, issued)
    save_issued(issued)
    HEARTBEAT.write_text(time.strftime("%F %T") + "\n")
    STUCK.unlink(missing_ok=True)


def events(project):
    return subprocess.Popen(["docker", "events", "--format", "{{json .}}", "--filter", "type=container",
                             "--filter", f"label={LABEL}", "--filter", f"label=com.docker.compose.project={project}",
                             "--filter", "event=start", "--filter", "event=die"],
                            cwd=DEPLOY, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)


def print_token(project):
    """Print an installation token for the App the first running runner container names."""
    for c in containers(project):
        s = settings(c)
        if s.get("APP_ID") and s.get("APP_KEY_VAR"):
            print(token(s["APP_ID"], s["APP_KEY_VAR"], target(s)[1]))
            return
    sys.exit(f"no running runner container in {DEPLOY} names an App (APP_ID, APP_KEY_VAR)")


def main():
    project = project_name()
    if TOKEN:
        print_token(project)
        return
    issued = load_issued()
    log(f"registrar for {DEPLOY} (compose project {project}); {len(issued)} registrations on record")
    if ONCE:
        reconcile(project, issued)
        return
    stream = None
    while True:
        if stream is None or stream.poll() is not None:
            stream = events(project)        # (re)started: Docker itself may have restarted
        try:
            reconcile(project, issued)
        except Exception as e:
            log(f"reconcile failed: {e}")
            # The heartbeat stays stale (nothing is being registered); this says why, for the alert.
            STUCK.write_text(f"{time.strftime('%F %T')} {e}"[:300] + "\n")
            time.sleep(5)
            continue
        # Wake on the next start or exit, or after RECONCILE_SECONDS to catch anything missed.
        deadline = time.time() + RECONCILE_SECONDS
        while time.time() < deadline and stream.poll() is None:
            ready, _, _ = select.select([stream.stdout], [], [], max(0.0, deadline - time.time()))
            if ready:
                stream.stdout.readline()
                break


if __name__ == "__main__":
    main()
