# Script manifest (`script.yaml`)

Every folder in the scripts folder (`SCRIPTS_DIR`, `/scripts` in the container) that contains a `script.yaml` is a script. The manifest says what the script is called, where and how it runs, which parameters the run form asks for, when it runs on its own and how its runs are handled.

This guide describes every field. The authoritative definition is the model in [`src/marten/manifest/model.py`](../src/marten/manifest/model.py) and the rules in [spec §4](spec.md#4-script-manifest-scriptyaml); a JSON Schema generated from the model is in [`script-manifest.schema.json`](script-manifest.schema.json) (regenerate it with `make schema`). Editors with a YAML language server can validate `script.yaml` against it.

## Folder and script id

```
/scripts
  recipes/            # script id: recipes
    script.yaml
    main.py
  backup/             # script id: backup
    script.yaml
```

- The script id is the folder name. It may contain only lowercase letters, digits, `-` and `_`; a folder with any other name is listed with an error and cannot be run.
- Folders without a `script.yaml` are ignored.
- `script.yaml` must be UTF-8 and at most 256 KiB. YAML anchors and aliases work, but with every alias expanded the file may hold at most 400,000 YAML nodes (values, keys and collections). A file without aliases holds at most 1.5 nodes per byte, so only aliases can reach this limit; it stops "alias bombs".
- Only the first 50 validation errors of a manifest are listed, followed by how many more there are.
- Changes are picked up without a restart: the scripts folder is checked every few seconds, and a new, changed or removed manifest (or a changed local command file) reloads the script list.
- An invalid manifest never stops the app. The script is listed with its validation errors (each naming the field, e.g. `params.0.name`) and cannot be run or scheduled until it is fixed.

## Two complete examples

A local script (runs inside the Marten container):

```yaml
name: Recipes from links
description: Fetches recipes and converts them to my format
run:
  target: local
  command: main.py
params:
  - name: links
    label: Links (one per line)
    type: textarea
    required: true
  - name: first_number
    label: Number of the first recipe
    type: number
    default: 1
    help: Recipe headings are numbered from this number up
  - name: model
    label: Ollama model
    type: text
    default: qwen3:4b-instruct
    help: Normalises every recipe and reads pages without schema.org recipe data
schedule:
  cron: null
timeout: 2h
keep_runs: 3
concurrency: skip
secrets: [OLLAMA_URL]
```

A host script (runs on the Docker host over SSH, see [host-ssh-setup.md](host-ssh-setup.md)):

```yaml
name: Backup offsite
run:
  target: host
  command: /opt/scripts/backup.sh --offsite
params:
  - name: disks_connected
    label: Offsite disks connected
    type: checkbox
    required: true
timeout: 6h
keep_runs: 5
```

Both are in [`examples/scripts/`](../examples/scripts/).

## Fields

| Field | Required | Default | Summary |
| --- | --- | --- | --- |
| [`name`](#name) | yes | | display name |
| [`description`](#description) | no | none | short description |
| [`run.target`](#runtarget) | yes | | `local` or a configured host name (`host`) |
| [`run.command`](#runcommand) | yes | | local: `.py`/`.sh` file in the folder; host: command line |
| [`params`](#params) | no | `[]` | parameters asked for in the run form |
| [`schedule.cron`](#schedulecron) | no | `null` | 5-field cron expression |
| [`timeout`](#timeout) | no | `1h` | maximum run time |
| [`keep_runs`](#keep_runs) | no | `KEEP_RUNS_DEFAULT` (3) | runs whose logs are kept, 1–100 |
| [`concurrency`](#concurrency) | no | `skip` | `skip` or `queue` |
| [`secrets`](#secrets) | no | `[]` | keys of `secrets.env` passed to the script |
| [`notify`](#notify) | no | `true` | notify on failure (M2) |

General rules:

- **Unknown fields are rejected**, also inside `run`, `schedule` and each parameter. A typo such as `timout:` is an error, not silently ignored.
- **Values are not converted.** YAML types count: `name: 123` is an error (a number, not text), `keep_runs: "5"` is an error (text, not a number) and `timeout: 30` is an error (write `30s`).

### `name`

Text shown in the script list and on every page of the script. Must not be empty.

```yaml
name: Backup offsite
```

### `description`

Optional text shown under the name.

```yaml
description: Copies the NAS shares to the offsite disks
```

### `run.target`

Where the script runs:

- `local`: inside the Marten container, as the app's user.
- the name of a configured host: on that host over SSH. In v0.1 there is one host, named `host`; it exists when `SSH_HOST` is set (see [host-ssh-setup.md](host-ssh-setup.md)). A target that is not configured is a validation error that lists the available names.

Host names follow `[a-z][a-z0-9_-]*`; `local` is reserved.

### `run.command`

What to run. Its meaning depends on the target.

**Local scripts**: the path of a file inside the script folder, relative to it.

- It must end in `.py` or `.sh` and the file must exist.
- Absolute paths, `..` and symlinks that lead outside the script folder are rejected.
- `.py` files run with `uv run --no-project <file>`. Dependencies are declared in the script with [PEP 723](https://peps.python.org/pep-0723/) inline metadata and cached in `DATA_DIR/uv-cache`; a `pyproject.toml` in the scripts folder is ignored. Scripts use the Python in the image (3.12); uv never downloads another one.
- `.sh` files run with `bash <file>`.
- The working directory is the script folder. There are no command-line arguments: parameters arrive as environment variables.

```yaml
run:
  target: local
  command: main.py          # or e.g. tools/convert.sh
```

```python
# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx"]
# ///
import os

print(os.environ["PARAM_LINKS"])
```

**Host scripts**: the full command line, exactly as you would type it after `ssh runner@host`. It is interpreted once by the SSH user's login shell on the host, so quoting, pipes and `&&` work as usual. It must not be blank.

```yaml
run:
  target: host
  command: /opt/scripts/backup.sh --offsite
```

Nothing is copied to the host: the command must already exist there. See [host-ssh-setup.md](host-ssh-setup.md) for running commands as root through `sudo`: use a root-owned wrapper, as such commands may not be stopped by Marten and can die without their cleanup when the SSH session is lost.

### `params`

A list of parameters. The run form shows one field per parameter, in this order; the script receives each value as the environment variable `PARAM_<NAME>` (the name in uppercase).

Fields of every parameter:

| Field | Required | Default | Notes |
| --- | --- | --- | --- |
| `name` | yes | | `[a-z][a-z0-9_]*`, unique in the manifest; `links` → `PARAM_LINKS` |
| `label` | yes | | field label in the run form; not empty |
| `type` | yes | | `text`, `textarea`, `number`, `checkbox` or `select` |
| `required` | no | `false` | a required value must not be blank; a required checkbox must be checked |
| `default` | no | none | type depends on `type`, see below |
| `help` | no | none | hint shown below the field |
| `options` | `select` only | | list of choices |

Types:

| `type` | Form field | `default` | Value in `PARAM_<NAME>` |
| --- | --- | --- | --- |
| `text` | single-line text | text | the text |
| `textarea` | multi-line text | text | the text; line breaks are `\n` |
| `number` | number | a number (`3`, `2.5`) | integer (`-2`); decimals in Python notation (`1e3` → `1000.0`, `2.50` → `2.5`) |
| `checkbox` | checkbox | `true` or `false` | `true` or `false` |
| `select` | drop-down list | one of `options` | the chosen option |

```yaml
params:
  - name: target_dir
    label: Target folder
    type: text
    default: /backups
    help: Absolute path on the host
  - name: links
    label: Links (one per line)
    type: textarea
    required: true
  - name: retries
    label: Retries
    type: number
    default: 3
  - name: dry_run
    label: Dry run
    type: checkbox
    default: false
  - name: mode
    label: Mode
    type: select
    options: [full, incremental]
    default: incremental
```

How values are checked (the same for every trigger: run form, "Run again", cron and one-time runs):

- A parameter that is not given takes its `default`. An optional parameter with neither a value nor a default, or given blank text, gets an empty value; a checkbox gets `false`.
- In the run form an unchecked checkbox is `false` whatever its default, and an empty field gives an empty value (not the default).
- A `number` is an integer or a decimal written with `.` (`3`, `-2`, `2.5`, `1e3`); infinite values are rejected, also as a `default`. In the form a number is at most 64 characters.
- A `select` value, and its `default`, must be one of its `options`; options must be unique and the list must not be empty.
- Text must not contain NUL characters or lone surrogates (U+D800 to U+DFFF, e.g. from the YAML escape `"\ud800"`; also in a `default` or an option) and is at most 32 KiB in UTF-8; all values of one run are at most 64 KiB together. To write a character outside the Basic Multilingual Plane (e.g. an emoji) as an escape, use `"\U0001F600"`, not a surrogate pair such as `"\ud83d\ude00"`: YAML reads the pair as two lone surrogates, which are rejected. Writing the character itself (UTF-8) works too.
- Every problem is reported at once, next to its field. A request with invalid values starts nothing.

Scheduled runs (cron and one-time) use the defaults, so a script with `schedule.cron` may have a required checkbox only with `default: true`. A required text parameter without a default makes every cron run fail its check; such refusals are written to the app log.

**Host scripts**: parameter values travel in the remote command line, so other users on the host can see them (`ps`, `/proc`) while the run lasts. Do not put sensitive data in parameters of host scripts. The whole remote command may be at most 120 KiB.

### `schedule.cron`

A five-field cron expression (`minute hour day-of-month month day-of-week`), evaluated in the time zone set by `TZ`. `null` or no `schedule` means the script runs only when triggered.

```yaml
schedule:
  cron: "30 2 * * *"     # every day at 02:30
```

```yaml
schedule:
  cron: "*/15 * * * 1-5" # every 15 minutes on weekdays
```

- Quote the expression: a value starting with `*` is not valid plain YAML.
- Expressions with six fields (seconds) and expressions that never match a date (`0 0 31 2 *`) are rejected.
- A cron run has trigger `cron` and uses the parameters' defaults; the concurrency policy applies as for any run.
- Daylight saving time: a time in the hour skipped in spring fires later by the gap (`30 2 * * *` runs at 03:30 that day in Europe/Warsaw); a time in the repeated autumn hour fires once, at its first occurrence, unless the hour field is `*` (`*/15 * * * *` keeps firing every 15 minutes).
- Missed runs are not caught up: nothing fires for times when Marten was not running, and a time the scheduler reaches more than a minute late (e.g. after the server was suspended) is skipped with a warning in the app log.
- A changed expression applies from the moment the manifest is reloaded, without a restart.

**One-time runs** are not part of the manifest. They are created on the script's page in the panel with a date, a time (read in `TZ`) and parameter values, and can be cancelled while pending. Their trigger is `once`.

### `timeout`

Maximum run time: a positive whole number followed by `s`, `m`, `h` or `d`. Default `1h`. Combined units (`1h30m`) and decimals are not accepted; write `90m`.

```yaml
timeout: 6h
```

When the time is up, the run's whole process group gets SIGTERM, and SIGKILL 10 seconds later; the run ends with status timed out. Host runs are stopped the same way on the host, by the SSH user: a command run as root through `sudo` that does not end on SIGTERM cannot be killed this way and keeps running there (the run log says so); see [host-ssh-setup.md](host-ssh-setup.md#stopping-a-host-run-and-losing-the-session).

### `keep_runs`

How many runs of this script are kept (database entry, log file and outputs), 1–100. When omitted, the `KEEP_RUNS_DEFAULT` setting applies (3 by default). Older runs are deleted after each run ends; runs still running or queued are never deleted.

```yaml
keep_runs: 10
```

### `concurrency`

What happens when the script is triggered while a run of it is still running or queued:

- `skip` (default): the new run is recorded as skipped and never starts.
- `queue`: the new run waits and starts when every earlier run of the script has ended, in the order the requests arrived. Its secrets are read again when it starts.

Runs of different scripts always run in parallel.

```yaml
concurrency: queue
```

### `secrets`

Names of keys in `CONFIG_DIR/secrets.env` (`/config/secrets.env`) passed to the script as environment variables of the same name. Names follow `[A-Z_][A-Z0-9_]*`. Only listed secrets are passed; their values are masked in logs and events.

```yaml
secrets: [OLLAMA_URL, NAS_PASSWORD]
```

`secrets.env` holds one `KEY=VALUE` per line:

```sh
# /config/secrets.env
OLLAMA_URL=http://ollama:11434
NAS_PASSWORD='example-only'
```

- Blank lines and lines starting with `#` are ignored; one pair of surrounding single or double quotes is removed; there is no interpolation or escaping.
- The file is read at every run start, so edits apply without a restart.
- A listed key that is missing makes the run fail to start with an error naming the key.
- Names that Marten sets itself are refused: `TZ`, `UV_CACHE_DIR`, `UV_PYTHON_DOWNLOADS` and anything starting with `RUN_` or `PARAM_`.
- Values shorter than 4 characters cannot be masked, so a run with such a secret is refused.

**Secrets are for local scripts only.** In v1 host runs receive no secrets: only `RUN_ID`, `RUN_TRIGGER` and the `PARAM_*` variables are sent to the host. A host script with a non-empty `secrets` list is invalid ([ADR 0010](adr/0010-no-secrets-for-host-scripts-in-v1.md)); keep the credentials a host script needs on the host itself.

### `notify`

`true` (default) or `false`. Planned for M2: send a notification through Apprise when a run fails or times out. In v0.1 the field is accepted but has no effect.

```yaml
notify: false
```

## Environment of a run

| Variable | Local runs | Host runs | Value |
| --- | --- | --- | --- |
| `PARAM_<NAME>` | yes | yes | parameter value |
| `RUN_ID` | yes | yes | run id |
| `RUN_TRIGGER` | yes | yes | `manual`, `cron` or `once` (`webhook` from M2) |
| `RUN_OUTPUT_DIR` | yes | no | an empty folder for files the run produces: the run page lists them, previews text files and offers every file for download; deleted with the run by retention |
| listed `secrets` | yes | no | values from `secrets.env` |
| `TZ` | yes | no | the configured time zone |
| `UV_CACHE_DIR`, `UV_PYTHON_DOWNLOADS` | yes | no | `DATA_DIR/uv-cache`, `never` |
| `PATH`, `HOME`, `LANG`, `LC_ALL` | yes | no | inherited from the app (`PATH` without the app's own virtualenv) |

Nothing else from the app's environment reaches a script. A host run gets the remaining environment from the SSH user's login on the host.

Local scripts run as the app's user, so treat them as trusted code: they can read `/config` (including every script's secrets in `secrets.env`) and `/data`.

## Output and exit code

- stdout and stderr are captured line by line, masked, written to the run's log and shown live in the panel. Lines from Marten itself (for example why a run could not start) appear on stderr starting with `marten:`.
- Exit code 0 means the run finished; any other code means it failed. A run that cannot start records 127, and so does a run that ends on an unexpected error in Marten itself (its log then has the line `marten: internal error`); a host run whose SSH connection is lost records 255; a process killed by signal n records -n.
- Processes a script leaves running in its process group are killed when it exits.
