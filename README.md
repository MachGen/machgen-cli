# MachGen CLI

Install or update on macOS or Linux from the latest GitHub main branch.

```sh
curl -fsSL https://raw.githubusercontent.com/MachGen/machgen-cli/main/install.sh | sh
```

The installer uses [uv](https://docs.astral.sh/uv/) to manage a separate
Python environment. It installs uv if needed. If your shell cannot find
`machgen`, add the printed bin directory to PATH and restart your terminal
or coding agent. To install from a local checkout, use `uv tool install .`.

Run `machgen auth login` on a computer with a browser and an OS keyring.
Browser login requires a server offering the regular OAuth scope. For CI
or remote shells, supply `MACHGEN_API_KEY` through your secret manager.
This takes precedence over saved credentials. `auth logout` removes local
credentials only.

```sh
machgen auth status
machgen models list --json
machgen balance
machgen search "Official launch photos of the Xiaomi SU7 Ultra" --json
machgen search "Xiaomi SU7 Ultra" --no-web --max-num-images 5 --max-num-videos 0 --wait --json
machgen task get TASK_ID
machgen upload ./motion.mp4 --json
machgen generate video --model Magi-2 --video ./motion.mp4 \
  --prompt "Follow the camera movement" --height 720 --duration 5 --wait
machgen generate image --model MODEL --prompt "A red kite" --height 1024 --json
machgen task wait TASK_ID
machgen download TASK_ID -o result.png
```

Search returns a task ID. Add `--wait` to print the search result directly.

Use a supported model and settings from `models get MODEL`. Pass local
files, HTTPS URLs, or reusable `@input/` handles. For media-priced video modes, `--dry-run` uploads local
references but does not submit a generation. Use `--output FILE` to wait
and download without overwriting an existing file. On a timeout, resume
with the task ID printed to stderr. Compact JSON goes to stdout with
`--json`. Failed commands return nonzero.

The CLI uses machgen-client 0.3.0 for local uploads, including resumable
video and audio transfers. Generation passes the selected model automatically.
For standalone uploads you can specify it with `upload FILE --model MODEL`.
Large direct uploads are unavailable under Zero Data Retention. For such
accounts use a permitted HTTPS reference. Model limits still apply.
