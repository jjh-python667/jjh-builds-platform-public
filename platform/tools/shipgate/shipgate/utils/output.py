import json
import subprocess

import click
from rich.console import Console


def result_dict(command, status, summary, details):
    code = {"PASS": 0, "WARN": 0, "FAIL": 1, "ERROR": 2}[status]
    return dict(command=command, status=status, exit_code=code, summary=summary, details=details)


def operation_result(command, operation):
    try:
        status, details = operation()
        summary = {"PASS": "Completed", "WARN": "Completed with warnings",
                   "FAIL": "Delivery check failed"}[status]
    except Exception as error:
        status = "ERROR"
        summary = str(error) if type(error) is ValueError else f"{command} failed ({type(error).__name__})"
        details = {}
        if isinstance(error, subprocess.CalledProcessError):
            details["git_exit_code"] = error.returncode
    return result_dict(command, status, summary, details)


def report(command, json_output, status, summary, details):
    return render_result(result_dict(command, status, summary, details), json_output)


def render_result(result, json_output):
    if json_output:
        click.echo(json.dumps(result, ensure_ascii=True))
    else:
        console = Console()
        console.print(f"{result['status']} {result['summary']}", markup=False, highlight=False)
        console.print_json(data=result["details"])
    return result["exit_code"]
