# Credentials: a GitHub App

Runners need a credential to register with GitHub, and the overflow controller needs one to read
the queue and change runner labels. Use a **GitHub App** for both, not a personal access token
(PAT).

## Why not a personal token

- **Quota.** A person's tokens share one budget of 5,000 REST calls an hour, across every tool
  they use. An ephemeral runner asks for a registration token after *every job*, and the
  controller reads the queue every few seconds. On a busy org that's enough to exhaust the
  budget, and then the controller goes blind, runners can't re-register, and the person's own
  `gh` calls fail. An App installed on an org has its own budget (5,000 an hour, rising with the
  number of repos and users), which nobody else spends.
- **Ownership.** An App belongs to the org, not to whoever happened to set up CI. It survives
  that person leaving, and its permissions are exactly the two it needs.
- **Lifetime.** The App's private key never leaves your host; what reaches GitHub is a token
  that expires within an hour.

## 1. Create the App

In the org: **Settings → Developer settings → GitHub Apps → New GitHub App**, or go to
`https://github.com/organizations/<org>/settings/apps/new`.

| Setting | Value |
|---|---|
| GitHub App name | anything unique, e.g. `<org>-werkbank` |
| Homepage URL | your deployment repo, or `https://github.com/handarbeit/werkbank` |
| Callback URL, Setup URL | leave empty |
| Webhook | untick **Active** |
| Organization permissions → **Self-hosted runners** | **Read and write** (register runners, change labels) |
| Repository permissions → **Actions** | **Read-only** (the controller reads queued jobs; skip it if you don't run the controller) |
| Everything else | No access (Metadata: Read-only is added automatically) |
| Where can this GitHub App be installed? | **Only on this account** |

Then, on the App's page:

1. Note the **App ID** at the top of the General tab. It isn't secret.
2. **Install App** (left-hand menu) → **Install** on the org. Choose **All repositories**, or
   at least the repos the controller watches.
3. **Private keys** (near the bottom of the General tab) → **Generate a private key**. A
   `.pem` file downloads. On a phone the section can be hidden; switch the browser to its
   desktop site.

## 2. Put the key in `.env`

The key goes into your deployment's `.env` (mode 600, never committed) on one line, with its
newlines written as `\n`, in double quotes:

```bash
printf 'MY_APP_KEY="%s"\n' "$(awk '{printf "%s\\n", $0}' ~/Downloads/<app>.*.private-key.pem)" >> .env
chmod 600 .env
openssl rsa -in ~/Downloads/<app>.*.private-key.pem -check -noout   # "RSA key ok"
```

Then delete the downloaded `.pem`. If it lost the race with a cloud sync (an iCloud Drive file
that is still a placeholder reads as empty), check the line before you delete the file:
`grep -c 'BEGIN RSA PRIVATE KEY' .env` should print 1.

## 3. Runners

The key stays on the host. Each runner names its App and the `.env` variable that holds the key,
not the key itself:

```yaml
x-org: &org
  RUNNER_SCOPE: org
  ORG_NAME: my-org
  APP_ID: "123456"            # not secret
  APP_KEY_VAR: MY_APP_KEY     # the .env variable with the key; the container never sees the key
```

The **registrar** (`registrar/registrar.py`), a small service on the host, does the registering.
Each time a runner container starts, it reads these settings from the container's configuration,
signs in as the App with the key from `.env`, asks GitHub for a *just-in-time* registration (one
runner, one job, no self-updates) and writes it into the container's `/run/werkbank`, a tmpfs
that is empty at every container start. `image/start-runner.sh` reads it, deletes it and starts
the runner. When a container stops before its job, the registrar removes its runner from GitHub.
Install it once per deployment, before the first `docker compose up`:

```bash
werkbank/registrar/install-launchd.sh .   # macOS
werkbank/registrar/install-systemd.sh .   # Linux (a system service when run as root, as in WSL)
```

**Don't give the services `env_file: .env`**: that puts every variable in `.env` into every
container, where jobs can read it. A container whose environment holds a credential
(`APP_PRIVATE_KEY`, `ACCESS_TOKEN`, `RUNNER_TOKEN`) refuses to start, and the registrar refuses
to register it.

### What a job can see

Jobs have passwordless sudo (as on `ubuntu-latest`), so a job can read anything in its container:
the environment of every process, every file, every process's memory. What is there:

- No App key and no GitHub token. The key is read only by the registrar, on the host.
- Its own runner's settings (`/actions-runner/.runner`, `.credentials`), for the runner it is
  already running on, which GitHub removes after this one job.
- Nothing for any other runner. The registrar makes at most one registration per container start,
  and only for a container that is waiting for one, so a job can't obtain a second one to run a
  runner of its own elsewhere: it can't restart its own container.

Before this design the key was in each container's environment, readable with
`sudo cat /proc/1/environ`. If your runners ever ran that way, rotate the key (below).

Check a runner after recreating it with `werkbank/bin/roll.sh`:

```bash
docker compose logs <service> | grep start-runner   # "registered as <name>"
tail ~/Library/Logs/io.handarbeit.werkbank.registrar.log   # or: journalctl [--user] -u werkbank-registrar
```

## 4. The overflow controller

In `overflow.json`, replace `token_var` with:

```json
"app_id": 123456,
"app_key_var": "MY_APP_KEY",
```

The controller signs a JWT with the key (through `openssl`, the key passed on a pipe), finds the
App's installation on `org`, and renews its installation token every hour. Check it once:

```bash
python3 werkbank/controller/overflow.py --config overflow.json --once --dry-run
```

## 5. Native macOS runners

`macos/setup.sh` registers each runner once, and accepts an App per owner in the conf file:

```bash
APPS=(my-org=123456:MY_APP_KEY)   # owner=app_id:variable holding the key in .env
```

A target whose owner has no `APPS` entry still uses `TOKEN_VARS`/`ACCESS_TOKEN`. For a
repo-level target the App needs **Repository → Administration: Read and write** on that repo,
because that's what repo-level registration requires.

## Repos outside the org

An App that can be installed "only on this account" can't be installed on a personal account or
another org. A runner for a repo there needs its own App, created under that account with the
same permissions (on that repo, **Repository → Administration: Read and write**, which repo-level
registration requires). Give that service its own `APP_ID` and `APP_KEY_VAR`; the registrar finds
the installation from `REPO_URL`. Runner containers take no personal access tokens.

## Rotate the key

A key that was ever readable by a job should be replaced. In the App's settings, **Generate a
private key** (the old one keeps working meanwhile), put the new one in each host's `.env` as in
step 2, and check that runners still register: the registrar reads `.env` for every registration,
so it needs no restart, though the overflow controller does. Then **Delete** the old key in the
App's settings. Nothing needs recreating: no container holds the key.

## Retire the old token

Once runners and controller run on the App, revoke the PAT they used (GitHub → Settings →
Developer settings → Personal access tokens), and remove it from `.env`.

## What jobs should use

Nothing here is for jobs. A workflow step that calls the API uses the job's own `GITHUB_TOKEN`
(`env: GH_TOKEN: ${{ github.token }}` for `gh`), limited by the workflow's `permissions:`, scoped
to its repo and expiring with the job. A job that needs another repo should use a separate,
narrowly scoped App through `actions/create-github-app-token`, never the runners' App: whoever
holds that key can register runners in your org and pick up its jobs.
