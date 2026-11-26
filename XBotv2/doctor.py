"""Read-only startup diagnostics for the local Agent profile."""

import json
import os
import shutil
import sys
from importlib.metadata import entry_points
from pathlib import Path

from XBotv2.core.api.paths import RuntimePaths
from XBotv2.llm.impl.config import MountLlmConfig
from XBotv2.llm.impl.plugin import build_llm_service
from XBotv2.loader.api.contracts import LoadError
from XBotv2.loader.api.tree import DEFAULT_TREE, OverlayYamlError, resolve_agent_tree
from XBotv2.persistence.api.shared_store import read_manifest


def run_doctor(args, data_dir: Path, workspace: Path, version: str) -> int:
    paths = RuntimePaths(data_dir)
    issues = []
    provider = {"name": args.provider or "", "model": "", "protocol": "", "credential": "unchecked"}
    plugins = []
    files = [
        ("base", DEFAULT_TREE),
        ("global", paths.config_dir / "plugins.yaml"),
        ("workspace", workspace / ".xbot" / "plugins.yaml"),
    ]

    def issue(code, message, *, severity="error", subject=""):
        issues.append(
            {"code": code, "severity": severity, "subject": str(subject), "message": message}
        )

    session = args.session
    if session:
        try:
            files.append(("session", paths.session(session).config_file))
        except ValueError:
            issue("invalid_session", "Specify a valid session ID with --session.")
            session = None

    if not workspace.is_dir():
        issue(
            "workspace_unavailable",
            "Specify an existing workspace with --workspace.",
            subject=workspace,
        )
    parent = next(path for path in (data_dir, *data_dir.parents) if path.exists())
    writable = parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)
    if not writable:
        issue(
            "data_dir_unavailable", "Choose a writable directory with --data-dir.", subject=data_dir
        )
    store = "uninitialized" if parent != data_dir else "native"
    manifest = data_dir / "store.json"
    if manifest.exists():
        store = "shared"
        try:
            read_manifest(data_dir)
        except (OSError, ValueError, LoadError):
            issue(
                "invalid_store_manifest",
                "Check the shared store manifest or select another data directory.",
                subject=manifest,
            )

    try:
        tree = resolve_agent_tree(
            paths=paths,
            workspace_root=workspace,
            no_plugins=args.no_plugins,
            plugin_dirs=None,
            extra_plugins=None,
            session_id=session,
        )
    except OverlayYamlError as error:
        mark = getattr(error.__cause__, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        issue(
            "invalid_yaml",
            f"Repair the {error.scope} YAML{location}; xbot tui can open the repair editor.",
            subject=error.path,
        )
    except (LoadError, TypeError, ValueError, OSError):
        issue(
            "invalid_configuration",
            "Review the listed configuration files and environment references with xbot tui.",
        )
    else:
        for entry in tree.entries:
            package = entry.name.removeprefix("pip:")
            name = Path(__file__).parent / entry.name / "impl" / "plugin.py"
            status = "disabled" if entry.disabled else "unchecked"
            if not entry.disabled and entry.name.startswith("pip:"):
                matches = entry_points(group="xbot.plugins.v1", name=package)
                status = (
                    "located" if len(matches) == 1 else ("missing" if not matches else "ambiguous")
                )
            elif not entry.disabled and name.is_file():
                status = "located"
            if status in {"missing", "ambiguous"}:
                issue(
                    f"plugin_{status}",
                    "Check the installed plugin wheel and its entry point.",
                    severity="warning" if entry.optional else "error",
                    subject=entry.id,
                )
            plugins.append({"id": entry.id, "status": status})

        llm = next(
            (entry for entry in tree.entries if entry.name == "llm" and not entry.disabled), None
        )
        if llm is None:
            issue("llm_unavailable", "Enable the llm plugin in the selected configuration.")
        else:
            try:
                config, invalid, catalog_error = MountLlmConfig.model_validate(
                    llm.config
                ).validated_catalog
                service = build_llm_service(
                    config, invalid_providers=invalid, catalog_error=catalog_error
                )
                selected = args.provider or service.default_name()
                provider["name"] = service.default_name() if selected == "default" else selected
                for name in sorted(invalid.keys() - {provider["name"]}):
                    issue(
                        "provider_config_invalid",
                        "Review this provider and its model entries.",
                        severity="warning",
                        subject=name,
                    )
                entry = service.provider_config(selected)
                model = entry.resolve()
                provider.update(protocol=entry.protocol, model=model.model)
                if model.max_output_tokens is None:
                    issue(
                        "missing_output_limit",
                        "Set max_output_tokens on the selected model.",
                        subject=model.model,
                    )
                if not service.has(entry.protocol):
                    issue(
                        "protocol_unavailable",
                        "Select a built-in adapter protocol for this provider.",
                        subject=provider["name"],
                    )
                elif entry.protocol == "mock":
                    provider["credential"] = "not_required"
                elif entry.api_key or (entry.api_key_env and os.getenv(entry.api_key_env)):
                    provider["credential"] = "available"
                else:
                    provider["credential"] = "missing"
                    message = (
                        f"Set {entry.api_key_env} to use this provider."
                        if entry.api_key_env
                        else "Configure api_key_env for this provider."
                    )
                    issue("provider_credential_missing", message, subject=provider["name"])
            except ImportError:
                issue(
                    "adapter_unavailable",
                    "Check the Python runtime dependencies for the built-in adapters.",
                )
            except (ValueError, TypeError) as error:
                issue(
                    getattr(error, "code", "provider_config_invalid"),
                    "Select an available provider or review its model settings in xbot tui.",
                    subject=provider["name"],
                )
        sandbox = next(
            (entry for entry in tree.entries if entry.id == "sandbox" and not entry.disabled), None
        )
        if (
            sys.platform == "linux"
            and sandbox
            and sandbox.config.get("enabled", True)
            and not shutil.which("bwrap")
        ):
            issue(
                "sandbox_backend_missing",
                "Install Bubblewrap to enable sandboxed shell execution.",
                severity="warning",
            )

    result = {
        "runtime": "python",
        "version": version,
        "profile": "agent",
        "workspace": str(workspace),
        "data_dir": str(data_dir),
        "store": store,
        "data_writable": writable,
        "configuration": [
            {"scope": scope, "path": str(path), "present": path.is_file()} for scope, path in files
        ],
        "provider": provider,
        "plugins": plugins,
        "issues": issues,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"XBot {version} (Python) · agent startup check")
        print(f"Workspace  {workspace}\nData       {data_dir} ({store})")
        for source in result["configuration"]:
            state = "present" if source["present"] else "absent"
            print(f"Config     {source['scope']} · {source['path']} ({state})")
        print(
            f"Provider   {provider['name'] or 'unresolved'} {provider['model']} · credential {provider['credential']}"
        )
        print(f"Plugins    {len(plugins)} declarations checked")
        for item in issues:
            subject = f" [{item['subject']}]" if item["subject"] else ""
            print(f"{item['severity']}{subject} · {item['message']}")
    return 2 if any(item["severity"] == "error" for item in issues) else 0
