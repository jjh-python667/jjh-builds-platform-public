import sys
from pathlib import Path

import click
import typer
from typer.core import TyperGroup

from shipgate.config import load_deploy
from shipgate.core import deployer, operations, packer, scanner
from shipgate.utils.output import operation_result, render_result, report


class ShipGateGroup(TyperGroup):
    def main(self, args=None, **kwargs):
        args = list(sys.argv[1:] if args is None else args)
        try:
            result = super().main(args=args, standalone_mode=False, **kwargs)
        except click.ClickException as error:
            command = " ".join(args[:2]) if args[:2] == ["memory", "add"] else next(iter(args), "")
            if "--json" not in args:
                click.echo(error.format_message(), err=True)
            result = report(command, "--json" in args, "ERROR", "Invalid command or arguments", {})
        raise SystemExit(result or 0)


app = typer.Typer(cls=ShipGateGroup, no_args_is_help=True, add_completion=False)
memory_app = typer.Typer(no_args_is_help=True)
app.add_typer(memory_app, name="memory")

Json = typer.Option(False, "--json", help="Output one JSON result")
DEFAULT_DB = Path("state/memory.db")
DEFAULT_CONFIG = Path("shipgate.yaml")


def execute(command, json_output, operation):
    raise typer.Exit(render_result(operation_result(command, operation), json_output))


@app.command()
def scan(directory: Path, staged: bool = False, json_output: bool = Json):
    execute("scan", json_output, lambda: operations.scan(directory, staged))


@app.command("install-hook")
def install_hook(repo: Path, json_output: bool = Json):
    execute("install-hook", json_output, lambda: ("PASS", scanner.install_hook(repo)))


@app.command()
def deploy(dist_dir: Path, config: Path = DEFAULT_CONFIG, dry_run: bool = False,
           json_output: bool = Json):
    execute("deploy", json_output, lambda: operations.deploy(dist_dir, config, dry_run))


@app.command()
def rollback(to: str = None, config: Path = DEFAULT_CONFIG, json_output: bool = Json):
    def operation():
        deployer.require_deployment_allowed()
        return deployer.rollback(load_deploy(config), to)

    execute("rollback", json_output, operation)


@app.command()
def history(config: Path = DEFAULT_CONFIG, json_output: bool = Json):
    execute("history", json_output, lambda: ("PASS", deployer.history(load_deploy(config))))


@app.command()
def audit(url: str, viewports: str = "desktop,mobile",
          max_asset_kb: int = typer.Option(500, min=1), json_output: bool = Json):
    execute("audit", json_output, lambda: operations.audit(url, viewports, max_asset_kb))


@app.command()
def pack(entry_file: Path, depth: int = typer.Option(2, min=0),
         max_tokens: int = typer.Option(12000, min=1), output: Path = Path("context.md"),
         json_output: bool = Json):
    execute("pack", json_output, lambda: ("PASS", packer.pack(entry_file, depth, max_tokens, output)))


@memory_app.command("add")
def memory_add(path: Path, db: Path = DEFAULT_DB, json_output: bool = Json):
    execute("memory add", json_output, lambda: operations.add_memory(path, db))


@app.command()
def recall(query: str, top_k: int = typer.Option(3, min=1), db: Path = DEFAULT_DB,
           json_output: bool = Json):
    execute("recall", json_output, lambda: operations.recall(query, top_k, db))


def main():
    app()


if __name__ == "__main__":
    main()
