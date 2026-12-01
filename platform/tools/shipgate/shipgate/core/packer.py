import ast
import os
import re
from collections import deque
from pathlib import Path

from pathspec import GitIgnoreSpec

EXTENSIONS = (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".html", ".css")
REFERENCES = re.compile(
    r"""(?:\b(?:from|import|require|url)\s*\(?\s*|\b(?:href|src)\s*=\s*|@import\s+)"""
    r"""['"]([^'"]+)['"]|url\(\s*([^\s)'"]+)\s*\)"""
)
SIGNATURE = re.compile(
    r"^\s*(?:(?:export|default|async|declare)\s+)*"
    r"(?:class\s+\w+[^{]*|interface\s+\w+[^{]*|function\*?\s+\w+\s*\([^)]*\)[^{]*"
    r"|(?:const|let|var)\s+\w+\s*=\s*(?:async\s+)?(?:\([^)]*\)|\w+)\s*=>)", re.M
)


def project_files(root):
    scopes = {}
    for folder, directories, files in os.walk(root):
        directory = Path(folder)
        rules = scopes.get(directory.parent, ()) if directory != root else ()
        if ".gitignore" in files:
            lines = (directory / ".gitignore").read_text(encoding="utf-8").splitlines()
            rules += ((directory, GitIgnoreSpec.from_lines(lines)),)
        scopes[directory] = rules

        def ignored(path, suffix=""):
            matches = [spec.check_file(path.relative_to(base).as_posix() + suffix).include
                       for base, spec in rules]
            return next((match for match in reversed(matches) if match is not None), False)

        directories[:] = [name for name in directories
                          if name not in {".git", "__pycache__", "node_modules", ".venv"}
                          and not (directory / name).is_symlink()
                          and not ignored(directory / name, "/")]
        for name in files:
            path = directory / name
            if path.suffix.lower() in EXTENSIONS and not path.is_symlink() and not ignored(path):
                yield path


def python_refs(path, root, tree):
    def resolve(base, parts):
        for index in range(1, len(parts) + 1):
            yield base.joinpath(*parts[:index]) / "__init__.py"
        if parts:
            yield base.joinpath(*parts[:-1], parts[-1] + ".py")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for base in (root, root / "src"):
                    yield from resolve(base, alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            if node.level > len(path.relative_to(root).parts):
                continue
            bases = (path.parents[node.level - 1],) if node.level else (root, root / "src")
            parts = node.module.split(".") if node.module else []
            for base in bases:
                yield from resolve(base, parts)
                for alias in node.names:
                    yield from resolve(base, [*parts, alias.name])


def web_refs(path, source):
    for match in REFERENCES.finditer(source):
        ref = re.split(r"[?#]", match[1] or match[2], maxsplit=1)[0]
        if not ref or ref.startswith("/") or ":" in ref:
            continue
        if path.suffix.lower() not in {".html", ".css"} and not ref.startswith(("./", "../")):
            continue
        target = (path.parent / ref).resolve()
        yield target
        for suffix in EXTENSIONS:
            yield target.parent / (target.name + suffix)
            yield target / ("index" + suffix)


def signatures(body, indent=""):
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
            keyword = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            yield f"{indent}{keyword} {node.name}({ast.unparse(node.args)}){returns}: ..."
        elif isinstance(node, ast.ClassDef):
            bases = [ast.unparse(item) for item in (*node.bases, *node.keywords)]
            declaration = f"{node.name}({', '.join(bases)})" if bases else node.name
            members = list(signatures(node.body, indent + "    "))
            yield f"{indent}class {declaration}:" + ("" if members else " ...")
            yield from members


def section(item):
    if item["mode"] == "omitted":
        return ""
    body = item[item["mode"]]
    longest = max((len(run) for run in re.findall(r"\x60+", body)), default=0)
    fence = chr(96) * max(3, 1 + longest)
    return f"## {item['file']}\n\n{fence}\n{body}\n{fence}\n\n"


def pack(entry: Path, depth: int, max_tokens: int, output: Path):
    entry = entry.resolve()
    if not entry.is_file():
        raise ValueError("Entry file does not exist")
    root = next((p for p in entry.parents if (p / ".git").exists()), None)
    if root is None:
        root = next((p for p in entry.parents if (p / ".gitignore").is_file()), entry.parent)
    available = set(project_files(root))
    if entry not in available:
        raise ValueError("Entry file is ignored or has an unsupported extension")
    if output.resolve() in available:
        raise ValueError("Output cannot overwrite a project source file")
    distances = {entry: 0}
    queue = deque([entry])
    entries = []
    while queue:
        path = queue.popleft()
        source = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".py":
            tree = ast.parse(source, filename=str(path))
            refs = python_refs(path, root, tree)
            outline = "\n".join(signatures(tree.body))
        else:
            refs = web_refs(path, source)
            outline = "\n".join(match.group().strip() for match in SIGNATURE.finditer(source))
        for dependency in sorted(set(refs) & available):
            if dependency not in distances:
                distances[dependency] = distances[path] + 1
                queue.append(dependency)
        distance = distances[path]
        entries.append(dict(file=path.relative_to(root).as_posix(), distance=distance,
                            full=source, skeleton=outline, mode="full" if distance <= depth else "skeleton"))
    budget = max_tokens * 7 // 2
    total = sum(len(section(item)) for item in entries)
    for item in reversed(entries):
        if total <= budget:
            break
        if item["mode"] == "full" and len(item["skeleton"]) < len(item["full"]):
            previous = len(section(item))
            item["mode"] = "skeleton"
            total += len(section(item)) - previous
    for item in reversed(entries):
        if total <= budget:
            break
        previous = len(section(item))
        body = item[item["mode"]]
        item["trimmed"] = body[:max(0, len(body) - (total - budget))].rstrip()
        item["mode"] = "trimmed" if item["trimmed"] else "omitted"
        total += len(section(item)) - previous
    context = "".join(section(item) for item in entries)
    output.write_text(context, encoding="utf-8", newline="\n")
    return {"output": str(output), "estimated_tokens": len(context) / 3.5,
            "files": [{key: item[key] for key in ("file", "distance", "mode")} for item in entries]}
