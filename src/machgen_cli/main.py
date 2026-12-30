"""Command line entry point. Only results go to stdout."""

import argparse
import json
import mimetypes
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from keyring.errors import KeyringError
from pydantic import ValidationError

from machgen.client import MachGenClient, TaskInput
from machgen_cli import auth

_SEARCH_LIMITS = ("max_num_text_results", "max_num_images", "max_num_videos")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="machgen")
    root.add_argument("--json", action="store_true", help="Compact JSON output")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("auth").add_argument(
        "action", choices=["login", "status", "logout"]
    )
    commands.add_parser("balance")
    models = commands.add_parser("models")
    models.add_argument("action", choices=["list", "get"])
    models.add_argument("model", nargs="?")
    send = commands.add_parser("upload")
    send.add_argument("file", type=Path)
    send.add_argument("--model", default="", help="Target model, if known")
    task = commands.add_parser("task")
    task.add_argument("action", choices=["get", "wait"])
    task.add_argument("id")
    task.add_argument("--timeout", type=int, default=900)
    download = commands.add_parser("download")
    download.add_argument("id")
    download.add_argument("-o", "--output", type=Path, required=True)
    search = commands.add_parser("search")
    search.add_argument("query")
    search.add_argument(
        "--web",
        action=argparse.BooleanOptionalAction,
        help="Include web text and references unless the limit is zero.",
    )
    search.add_argument(
        "--image",
        action=argparse.BooleanOptionalAction,
        help="Include images unless the limit is zero.",
    )
    for name in _SEARCH_LIMITS:
        search.add_argument(
            "--" + name.replace("_", "-"),
            type=int,
            help="Default 10. Use 0 to disable.",
        )
    search.add_argument("--wait", action="store_true")
    search.add_argument("--timeout", type=int, default=900)
    gen = commands.add_parser("generate")
    gen.add_argument("kind", choices=["image", "video"])
    gen.add_argument("--model", required=True)
    gen.add_argument("--prompt", required=True)
    gen.add_argument("--height", type=int, required=True)
    gen.add_argument("--aspect-ratio")
    gen.add_argument("--duration", type=int, help="Video duration in seconds")
    for name in ("image", "video", "audio"):
        gen.add_argument(
            "--" + name,
            action="append",
            default=[],
            help="Repeat for each local file, HTTPS URL or @input/ handle",
        )
    gen.add_argument(
        "--task-type", choices=["T2I", "I2I", "I2V", "T2V", "F2F", "R2V", "V2V"]
    )
    gen.add_argument("--wait", action="store_true")
    gen.add_argument("--timeout", type=int, default=900)
    gen.add_argument("-o", "--output", type=Path, help="Wait and save the result")
    gen.add_argument(
        "--dry-run",
        action="store_true",
        help="Quote media-priced video modes without generating. Local references will be uploaded.",
    )
    for command in commands.choices.values():
        command.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Compact JSON output",
        )
    return root


def request(client: httpx.Client, method: str, path: str, **kwargs: Any) -> dict:
    response = client.request(
        method,
        "/api/v0/" + path,
        headers={"Authorization": "Bearer " + auth.token(client)},
        **kwargs,
    )
    response.raise_for_status()
    return response.json()


def upload(
    client: httpx.Client, path: Path, *, model: str, expected: str | None = None
) -> dict[str, str]:
    if not path.is_file() or not path.stat().st_size:
        raise ValueError(f"Expected a nonempty file: {path}")
    kind = (mimetypes.guess_type(path.name)[0] or "").partition("/")[0]
    if kind not in ("image", "video", "audio") or (expected and kind != expected):
        raise ValueError(
            f"Expected {expected or 'image, video or audio'} input: {path}"
        )
    # SDK 0.3.0 has no public standalone upload method. Keep the pinned
    # adapter here so explicit uploads and automatic references behave alike.
    with MachGenClient(
        base_url=auth.SITE, api_key=auth.token(client), timeout=120
    ) as sdk:
        handle = sdk._upload_local_file(
            path,
            direct_kind=kind if kind in ("video", "audio") else None,
            model=model,
        )
    return {"handle": handle, "kind": kind}


def task_body(client: httpx.Client, args: argparse.Namespace) -> dict:
    image = args.kind == "image"
    if image and (args.video or args.audio or args.duration is not None):
        raise ValueError("Image generation takes only image references.")
    if not image and args.duration is None:
        raise ValueError("Video generation requires --duration.")
    if image:
        mode = "I2I" if args.image else "T2I"
    elif args.video or args.audio or len(args.image) > 1:
        mode = "R2V"
    else:
        mode = "I2V" if args.image else "T2V"
    mode = args.task_type or mode
    if image != (mode in ("I2I", "T2I")):
        raise ValueError("--task-type does not match the requested media.")
    config = {"height": args.height, "aspect_ratio": args.aspect_ratio}
    if not image:
        config["duration_secs"] = args.duration
    payload = {
        "prompt": args.prompt,
        "model": args.model,
        "task_type": mode,
        args.kind + "_config": config,
    }
    for kind in ("image", "video", "audio"):
        refs = getattr(args, kind)
        if refs:
            payload[f"src_{kind}_urls"] = [
                ref
                if ref.startswith(("https://", "@input/", "/api/v0/assets/"))
                else upload(client, Path(ref), model=args.model, expected=kind)[
                    "handle"
                ]
                for ref in refs
            ]
    return TaskInput.model_validate(payload).model_dump(
        mode="json", exclude_none=True, exclude_unset=True
    )


def checked_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
        raise ValueError("Invalid task ID.")
    return value


def task(client: httpx.Client, task_id: str, timeout: int | None = None) -> dict:
    path = "tasks/" + checked_id(task_id)
    deadline = time.monotonic() + (timeout or 0)
    while True:
        result = request(client, "GET", path)
        if timeout is None or result["status"] in ("COMPLETED", "FAILED"):
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Still pending. Resume with machgen task wait {task_id}"
            )
        time.sleep(min(remaining, 5))


def download(client: httpx.Client, task_id: str, output: Path) -> dict[str, str]:
    path = "/api/v0/assets/" + checked_id(task_id) + "/download"
    with client.stream(
        "GET",
        path,
        headers={"Authorization": "Bearer " + auth.token(client)},
        follow_redirects=True,
    ) as response:
        if response.is_error:
            response.read()
        response.raise_for_status()
        with output.open("xb") as f:
            try:
                for chunk in response.iter_bytes():
                    f.write(chunk)
            except BaseException:
                f.close()
                output.unlink(missing_ok=True)
                raise
    return {"task_id": task_id, "path": str(output)}


def run(client: httpx.Client, args: argparse.Namespace) -> dict:
    if args.command == "auth":
        if args.action == "login":
            auth.login(client)
            return {"logged_in": True}
        if args.action == "logout":
            auth.logout()
            return {"local_session_removed": True}
        request(client, "GET", "models")
        return {"authenticated": True}
    if args.command == "search":
        if args.timeout <= 0:
            raise ValueError("--timeout must be positive.")
        limits = {
            name: value
            for name in _SEARCH_LIMITS
            if (value := getattr(args, name)) is not None
        }
        if any(value < 0 for value in limits.values()):
            raise ValueError("Search limits must be non-negative.")
        options = {**limits}
        for flag in ("web", "image"):
            if (enabled := getattr(args, flag)) is not None:
                options[flag] = enabled
        payload = {"task_type": "WEB_SEARCH", "prompt": args.query}
        if options:
            payload["search"] = options
        result = request(client, "POST", "generate", json=payload)
        if not args.wait:
            return result
        task_id = result["task_id"]
        print(f"Submitted {task_id}", file=sys.stderr)
        result = task(client, task_id, args.timeout)
        if result["status"] == "FAILED":
            return result
        return result["task_output"]["json"]
    if args.command == "balance":
        return request(client, "GET", "billing/account")
    if args.command == "models":
        if (args.action == "get") != bool(args.model):
            raise ValueError("Use models list or models get MODEL.")
        catalog = request(client, "GET", "models")
        if args.action == "list":
            return catalog
        for model in catalog["models"]:
            if args.model == model["model"] or args.model in model.get("aliases", []):
                return model
        raise ValueError("Unknown model. Run machgen models list.")
    if args.command == "upload":
        return upload(client, args.file, model=args.model)
    if args.command == "download":
        return download(client, args.id, args.output)
    if args.timeout <= 0:
        raise ValueError("--timeout must be positive.")
    if args.command == "task":
        return task(client, args.id, args.timeout if args.action == "wait" else None)
    if args.output and not args.output.parent.is_dir():
        raise ValueError("Output directory does not exist.")
    if args.output and args.output.exists():
        raise FileExistsError(f"Output exists: {args.output}")
    body = task_body(client, args)
    if args.dry_run:
        return request(client, "POST", "quote", json={**body, "quote_type": "price"})
    result = request(client, "POST", "generate", json=body)
    if args.wait or args.output:
        task_id = result["task_id"]
        print(f"Submitted {task_id}", file=sys.stderr)
        result = task(client, task_id, args.timeout)
        if args.output and result["status"] == "COMPLETED":
            result.update(download(client, task_id, args.output))
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        with httpx.Client(base_url=auth.SITE, timeout=60) as client:
            result = run(client, args)
        print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
        return 1 if result.get("status") == "FAILED" else 0
    except httpx.HTTPStatusError as exc:
        error = f"HTTP {exc.response.status_code}"
        if (
            exc.request.url.host == httpx.URL(auth.SITE).host
            and exc.response.is_stream_consumed
        ):
            try:
                data = exc.response.json()
                if isinstance(data, dict):
                    error += " " + str(
                        data.get("detail")
                        or data.get("error_description")
                        or data.get("error")
                        or ""
                    )
            except ValueError:
                pass
    except httpx.HTTPError:
        error = "Network request failed. Check task status before resubmitting."
    except KeyringError:
        error = "System keyring unavailable. Unlock it or use MACHGEN_API_KEY."
    except ValidationError as exc:
        error = str(exc.errors(include_input=False, include_url=False))
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        error = str(exc)
    print(json.dumps({"error": error}) if args.json else error, file=sys.stderr)
    return 1
