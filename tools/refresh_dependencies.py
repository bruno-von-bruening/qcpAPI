"""Refresh a custom package's dependency pins before committing."""

import argparse
from contextlib import redirect_stdout
from importlib.util import find_spec
import os
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory

from ruamel.yaml import YAML


def run_command(args, *, cwd=None, capture=False):
    # Capture both streams as lines for the shared runner's failure diagnostics.
    from qcp_global_utils.shell_processes.execution import run_shell_command

    command = shlex.join(list(map(str, args)))
    if cwd is not None:
        command = f"cd {shlex.quote(str(cwd))} && {command}"
    with TemporaryDirectory() as logs:
        try:
            # The runner prints its PID separately from the captured command output.
            with redirect_stdout(None):
                result = run_shell_command(command, stdout_file=f"{logs}/stdout", stderr_file=f"{logs}/stderr")
        except Exception as error:
            raise SystemExit(str(error)) from None

    # Display successful diagnostics and return stdout for callers that parse it.
    for line in result["stderr"]:
        print(line, file=sys.stderr)
    if not capture:
        for line in result["stdout"]:
            print(line)
    return "\n".join(result["stdout"])


def refresh_pins(recipe, command):
    # Updated exporters preserve the canonical recipe directly.
    help_text = run_command([*command, "--help"], capture=True)
    if "--in-place" in help_text:
        run_command([*command, "--in-place", "-f", recipe])
        return

    # The published exporter writes a test environment and package_versions.yaml in its cwd.
    yaml = YAML()
    yaml.preserve_quotes = True
    document = yaml.load(recipe)
    with TemporaryDirectory() as work:
        run_command([*command, "-f", recipe], cwd=work)
        candidate = yaml.load(Path(work) / f"test_{recipe.name}")

    # Transfer only the exported Git pins to preserve the canonical name and comments.
    def pip_entries(environment):
        return next(dep["pip"] for dep in environment["dependencies"] if isinstance(dep, dict) and "pip" in dep)

    packages = pip_entries(document)
    positions = {item.rsplit("@", 1)[0]: i for i, item in enumerate(packages) if item.startswith("git+")}
    changed = False
    for pin in pip_entries(candidate):
        if not pin.startswith("git+"):
            continue
        index = positions.get(pin.rsplit("@", 1)[0])
        if index is None:
            packages.append(pin)
            changed = True
        elif packages[index] != pin:
            packages[index] = pin
            changed = True

    if changed:
        # Preserve indentation and publish the edited recipe atomically.
        yaml.indent(mapping=2, sequence=2, offset=2)
        yaml.width = 4096
        with TemporaryDirectory(dir=recipe.parent) as staging:
            staged = Path(staging) / recipe.name
            yaml.dump(document, staged)
            staged.chmod(recipe.stat().st_mode)
            staged.replace(recipe)


def main():
    # Use a project's own exporter and the environment declared by its recipe.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipe", type=Path)
    parser.add_argument("--exporter", type=Path)
    args = parser.parse_args()
    recipe = args.recipe
    if recipe is None:
        recipes = [p for p in Path("install").glob("*_env.y*ml") if not p.name.startswith("test_")]
        if len(recipes) != 1:
            parser.error("Supply --recipe to select the project's Conda YAML")
        recipe = recipes[0]
    name = YAML(typ="safe").load(recipe)["name"]

    # Require explicit activation before probing versions or writing any files.
    active = os.environ.get("CONDA_DEFAULT_ENV")
    prefix = os.environ.get("CONDA_PREFIX")
    if active != name or not prefix:
        raise SystemExit(f"Active Conda environment: {active or 'none'}. "
                         f"Run 'conda activate {name}' before committing.")

    # The hook reads the recipe with base Python, then uses the active interpreter.
    if Path(sys.prefix).resolve() != Path(prefix).resolve():
        python = Path(prefix) / "bin" / "python"
        os.execv(python, [str(python), *sys.argv])

    # Share the import and activation checks when the installed utilities provide them.
    if find_spec("qcp_global_utils.git_hooks") is not None:
        from qcp_global_utils.pre_commit import check_conda_imports

        run_command(["git", "diff", "--cached", "--check"])
        if not check_conda_imports(recipe=recipe):
            return 1

    print(f"\n== [LOC] Refresh dependency pins in {recipe} ({name}) ==", flush=True)
    if args.exporter is None:
        # Resolve this checkout even when the exporter runs in a temporary directory.
        source = str(Path("src").resolve())
        os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, (source, os.getenv("PYTHONPATH"))))
        command = [sys.executable, "-m", "qcpAPI", "export"]
    elif args.exporter.is_file():
        command = [sys.executable, args.exporter.resolve()]
    else:
        # Some packages expose the exporter as a console script.
        try:
            import tomllib
        except ModuleNotFoundError:  # Worker environments may still use Python 3.10.
            import tomli as tomllib
        with Path("pyproject.toml").open("rb") as stream:
            scripts = tomllib.load(stream)["project"].get("scripts", {})
        if args.exporter.name not in scripts:
            parser.error(f"No project exporter found at {args.exporter} or in project.scripts")
        command = [args.exporter.name]
    refresh_pins(recipe.resolve(), command)

    # qcpAPI also records the executable versions and generates its worker environments.
    paths = [str(recipe)]
    updater = Path("install/env_setup.py")
    if updater.is_file() and Path("install/env_setup.yml").is_file():
        print("\n== Read installed versions [LOC], resolve recipes [LOC]/[NET], write environments [LOC] ==", flush=True)
        output = run_command([sys.executable, updater, "generate"])
        paths.append("install/env_setup.yml")
        directory = Path("install/run_envos").resolve()
        for line in output.splitlines():
            if line.startswith("[LOC] Wrote "):
                generated = Path(line.removeprefix("[LOC] Wrote ")).resolve()
                if generated.parent == directory and generated.suffix == ".yaml":
                    paths.append(str(generated))

    # Stage the refreshed inputs and outputs together after every step succeeds.
    print("\n== [LOC] Stage refreshed dependency files ==", flush=True)
    run_command(["git", "add", "--verbose", "--", *paths])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
