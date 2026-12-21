"""把私有仓库某一提交的 `plugins/` 子树，原样做成公开插件市场仓库本地克隆里的一个中性提交。从不 push。

用法（私有仓库根目录）：
    uv run python scripts/publish_world_marketplace.py --public ~/ysy/world-marketplace --deployed 9252217

公开仓库的根目录就是私有 `plugins/`，两份市场清单、公开 README 和 LICENSE 都在里面，随普通 PR 评审。
发布后公开克隆的 `HEAD^{tree}` 与私有 `<提交>:plugins` 是同一个 tree 对象（同一个 sha），所以公开了什么
只由私有仓库的那一个提交决定，可以重跑，可以核对。私有提交、历史和提交说明不进公开仓库。

市场里的插件登记在 PLUGINS。每个插件的子树和公开 origin/main 比：新增或有改动的插件随这次发布下发，版本必须
变大；没有改动的插件版本不变，不下发。Codex 在插件任何文件变动后都要本人重新信任它的 hook，所以 world-capture
可以一直不动，world 照常发版。发布提交上给每个下发的插件打轻量 tag `<插件>-v<版本>`，打印的 push 命令把 main
和这些 tag 一起推。

`--deployed` 必填：线上跑的是哪个提交，只有发布记录知道，健康检查不报版本。

退出码：0 已准备好、此前已准备（pending）或已发布（published）；1 拒绝，列出全部原因，公开克隆不动。
"""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from typing import Callable, Iterable, Iterator, Literal, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
BRANCH = "main"
MARKETPLACE = "world"
CLAUDE_MARKETPLACE = ".claude-plugin/marketplace.json"
CODEX_MARKETPLACE = ".agents/plugins/marketplace.json"
PLUGINS = ("world", "world-capture")
SERVICE_PLUGIN = "world"
SERVER_PATHS = ("src", "pyproject.toml", "uv.lock")
PUBLIC_IDENTITY = ("yusiyi0429", "yusiyi0429@users.noreply.github.com")
PUBLIC_ROOT_FIXED = frozenset({"README.md", "LICENSE", ".claude-plugin", ".agents"})
PLUGIN_MANIFESTS = ("plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json")
SERVICE_REQUIREMENT = re.compile(r"需要 world 服务 v([0-9]+\.[0-9]+\.[0-9]+) 及以上")
PRIVATE_MARKERS = (
    re.compile(r"world-ontology"),
    re.compile(r"于斯一"),
    re.compile(r"ADR-\d{4}"),
    re.compile(r"(?<![\w&])#\d{2,}\b"),
)
# 合并时还填不上、发版时才填的占位（例如还不知道是哪个 world 服务版本）。main 上可以带着，CI 跑的 check_public_tree 不查；
# 发布时公开树里一处都不能留。
PLACEHOLDER = "待填"


class PublishRefused(Exception):
    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("\n".join(reasons))
        self.reasons = tuple(reasons)


@dataclass(frozen=True, order=True)
class Version:
    major: int
    minor: int
    patch: int

    @classmethod
    def parse(cls, text: object) -> "Version":
        match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)", text) if isinstance(text, str) else None
        if match is None:
            raise ValueError(f"版本不是 X.Y.Z：{text!r}")
        return cls(*map(int, match.groups()))

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


@dataclass(frozen=True)
class Release:
    """公开树里每个登记插件的版本（按 PLUGINS 的顺序），和 world 插件 README 写的最低服务版本。"""

    versions: dict[str, Version]
    service: Version


@dataclass(frozen=True)
class Outcome:
    """
    prepared：本次新做了一个本地提交。pending：此前已做好，尚未 push。published：公开 origin/main 已是这棵树。
    三种都是成功，调用方不必区分第一次和又一次。previous 的键是这次下发的插件，按 PLUGINS 的顺序，值是这次发布
    之前的公开版本，首发为 None；没有改动的插件不下发，不在里面。
    """

    state: Literal["prepared", "pending", "published"]
    release: Release
    previous: dict[str, Version | None]
    source_commit: str
    public_head: str
    push_command: str


Validator = Callable[[Path], str | None]


def check_public_tree(root: Path) -> Release:
    """`root` 是公开仓库的根目录。通过时返回 Release，否则抛 PublishRefused。"""
    reasons: list[str] = []
    _check_marketplaces(root, reasons)
    versions = {plugin: _check_plugin(root, plugin, reasons) for plugin in PLUGINS}
    service = _check_service_requirement(root, SERVICE_PLUGIN, reasons)
    _check_root_entries(root, reasons)
    _check_private_markers(root, reasons)
    if reasons:
        raise PublishRefused(reasons)
    return Release(versions, service)


def _read_json(root: Path, relative: str, reasons: list[str]) -> dict | None:
    try:
        data = json.loads((root / relative).read_text(encoding="utf-8"))
    except FileNotFoundError:
        reasons.append(f"缺少 {relative}")
        return None
    except (OSError, ValueError) as error:
        reasons.append(f"{relative} 读不出 JSON：{error}")
        return None
    if not isinstance(data, dict):
        reasons.append(f"{relative} 顶层不是 JSON 对象")
        return None
    return data


def _codex_directory(source: object) -> object:
    return source.get("path") if isinstance(source, dict) and source.get("source") == "local" else None


def _listed_plugins(root: Path, relative: str, directory_of: Callable[[object], object],
                    reasons: list[str]) -> dict[str, str] | None:
    data = _read_json(root, relative, reasons)
    if data is None:
        return None
    if data.get("name") != MARKETPLACE:
        reasons.append(f"{relative} 的 name 必须是 {MARKETPLACE}，已装的客户端按这个名字找市场")
    entries = data.get("plugins")
    if not isinstance(entries, list) or not all(isinstance(e, dict) and isinstance(e.get("name"), str) for e in entries):
        reasons.append(f"{relative} 的 plugins 必须是带 name 的条目列表")
        return None
    names = [entry["name"] for entry in entries]
    unregistered = [name for name in names if name not in PLUGINS]
    if unregistered:
        reasons.append(f"{relative} 列了未登记的插件 {'、'.join(unregistered)}：只发 {'、'.join(PLUGINS)}，"
                       "新插件先登记进发布脚本的 PLUGINS")
    missing = [plugin for plugin in PLUGINS if plugin not in names]
    if missing:
        reasons.append(f"{relative} 缺少插件 {'、'.join(missing)}")
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        reasons.append(f"{relative} 把 {'、'.join(repeated)} 列了不止一次")
    listed: dict[str, str] = {}
    for entry in entries:
        if "version" in entry:
            reasons.append(f"{relative} 里 {entry['name']} 的条目不能带 version，版本只写在 plugin.json")
        directory = directory_of(entry.get("source"))
        match = re.fullmatch(r"\./([^/.][^/]*)", directory) if isinstance(directory, str) else None
        if match is None:
            reasons.append(f"{relative} 里 {entry['name']} 的 source 必须指向 ./<目录>")
        else:
            listed[entry["name"]] = match.group(1)
    return listed


def _check_marketplaces(root: Path, reasons: list[str]) -> None:
    claude = _listed_plugins(root, CLAUDE_MARKETPLACE, lambda source: source, reasons)
    codex = _listed_plugins(root, CODEX_MARKETPLACE, _codex_directory, reasons)
    if claude is not None and codex is not None and claude != codex:
        reasons.append(f"两份市场清单列出的插件不一致：Claude Code {claude}，Codex {codex}")
    for name, directory in (claude or {}).items():
        if name != directory:
            reasons.append(f"插件名 {name} 必须等于它的目录名 {directory}")


def _check_plugin(root: Path, plugin: str, reasons: list[str]) -> Version | None:
    versions: dict[str, Version] = {}
    for relative in PLUGIN_MANIFESTS:
        data = _read_json(root, f"{plugin}/{relative}", reasons)
        if data is None:
            continue
        if data.get("name") != plugin:
            reasons.append(f"{plugin}/{relative} 的 name 是 {data.get('name')!r}，应为 {plugin!r}")
        try:
            versions[relative] = Version.parse(data.get("version"))
        except ValueError as error:
            reasons.append(f"{plugin}/{relative}：{error}")
    if len(set(versions.values())) > 1:
        shown = "，".join(f"{plugin}/{relative} {version}" for relative, version in versions.items())
        reasons.append(f"三份 plugin.json 版本不一致：{shown}")
    if len(versions) != len(PLUGIN_MANIFESTS) or len(set(versions.values())) != 1:
        return None
    version = next(iter(versions.values()))
    if f"工程包版本：{version}。" not in _readme(root, plugin):
        reasons.append(f"{plugin}/README.md 缺少「工程包版本：{version}。」这一句")
    return version


def _readme(root: Path, plugin: str) -> str:
    try:
        return (root / plugin / "README.md").read_text(encoding="utf-8")
    except OSError:
        return ""


def _check_service_requirement(root: Path, plugin: str, reasons: list[str]) -> Version | None:
    found = sorted({Version.parse(text) for text in SERVICE_REQUIREMENT.findall(_readme(root, plugin))})
    if len(found) == 1:
        return found[0]
    seen = "没有这一句" if not found else f"写了 {len(found)} 个版本：{'、'.join(f'v{v}' for v in found)}"
    reasons.append(f"{plugin}/README.md 要写且只写一个「需要 world 服务 vX.Y.Z 及以上」，"
                   f"X.Y.Z 是已部署提交 pyproject.toml 的版本；现在{seen}")
    return None


def _check_root_entries(root: Path, reasons: list[str]) -> None:
    expected = PUBLIC_ROOT_FIXED | set(PLUGINS)
    actual = {path.name for path in root.iterdir()}
    if actual - expected:
        reasons.append(f"根目录多出未登记的条目，发布会把它们一起公开：{', '.join(sorted(actual - expected))}")
    if expected - actual:
        reasons.append(f"根目录缺少：{', '.join(sorted(expected - actual))}")


def _texts(root: Path) -> Iterator[tuple[str, str]]:
    """`root` 下每个按 UTF-8 读得出的文件：(相对路径, 内容)。读不出的（二进制）跳过。"""
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        yield path.relative_to(root).as_posix(), text


def _check_private_markers(root: Path, reasons: list[str]) -> None:
    for relative, text in _texts(root):
        for marker in PRIVATE_MARKERS:
            found = marker.search(text)
            if found:
                reasons.append(f"{relative} 含私有标记 {found.group(0)!r}")


def _placeholders(root: Path) -> list[str]:
    return [f"{relative} 还有占位「{PLACEHOLDER}」：发版时填好再发" for relative, text in _texts(root) if PLACEHOLDER in text]


def claude_validate(root: Path) -> str | None:
    """`claude plugin validate <root>`。通过返回 None，否则返回原因。"""
    claude = shutil.which("claude")
    if claude is None:
        return "找不到 claude：发布前必须用 `claude plugin validate` 校验导出的树"
    try:
        done = subprocess.run([claude, "plugin", "validate", str(root)], capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return "`claude plugin validate` 超过 120 秒没有结束"
    return None if done.returncode == 0 else (done.stdout + done.stderr).strip()


def _run(repo: Path, *args: str, input: bytes | None = None,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(repo), *args], input=input, capture_output=True, env=env)


def git_bytes(repo: Path, *args: str, input: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
    done = _run(repo, *args, input=input, env=env)
    if done.returncode:
        raise RuntimeError(f"git {' '.join(args)} 失败（{repo}）：{done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def git(repo: Path, *args: str, input: bytes | None = None, env: dict[str, str] | None = None) -> str:
    return git_bytes(repo, *args, input=input, env=env).decode().strip()


def rev_parse(repo: Path, rev: str) -> str | None:
    done = _run(repo, "rev-parse", "--verify", "-q", rev)
    return done.stdout.decode().strip() if done.returncode == 0 else None


def _short(sha: str | None) -> str:
    return sha[:7] if sha else "无"


def _export_tree(repo: Path, tree: str, dest: Path) -> None:
    """把 tree 里的原始 blob 写进 dest。不走 git archive：export-ignore 等属性会让导出的字节与提交不同。"""
    files = []
    for entry in filter(None, git_bytes(repo, "ls-tree", "-r", "-z", "--full-tree", tree).decode().split("\0")):
        meta, path = entry.split("\t", 1)
        mode, kind, sha = meta.split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise PublishRefused([f"plugins/{path} 是 {mode} {kind}：公开树只收普通文件"])
        files.append((path, mode, sha))
    stream = git_bytes(repo, "cat-file", "--batch", input="".join(f"{sha}\n" for _, _, sha in files).encode())
    offset = 0
    for path, mode, _ in files:
        header_end = stream.index(b"\n", offset)
        start, size = header_end + 1, int(stream[offset:header_end].split()[2])
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(stream[start:start + size])
        if mode == "100755":
            target.chmod(0o755)
        offset = start + size + 1


def _common_dir(repo: Path) -> Path | None:
    done = _run(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(done.stdout.decode().strip()).resolve() if done.returncode == 0 else None


def _public_clone_problems(private: Path, public: Path) -> list[str]:
    top = _run(public, "rev-parse", "--show-toplevel")
    if top.returncode:
        return [f"--public {public} 不是 git 克隆"]
    if Path(top.stdout.decode().strip()).resolve() != public.resolve():
        return [f"--public {public} 要指向克隆的根目录"]
    if _common_dir(public) == _common_dir(private):
        return ["--public 指向了私有仓库自己"]
    return []


def _deployed_service(private: Path, deployed: str, reasons: list[str]) -> Version | None:
    where = f"已部署的 {_short(deployed)} 的 pyproject.toml"
    shown = _run(private, "show", f"{deployed}:pyproject.toml")
    if shown.returncode:
        reasons.append(f"{where} 读不出来：{shown.stderr.decode(errors='replace').strip()}")
        return None
    try:
        return Version.parse(tomllib.loads(shown.stdout.decode())["project"]["version"])
    except (KeyError, TypeError, ValueError) as error:
        reasons.append(f"{where} 读不出 [project].version：{error!r}")
        return None


def _vet_source(private: Path, public: Path, source: str, deployed: str, validate: Validator) -> tuple[Release, str]:
    reasons = _public_clone_problems(private, public)
    service = _deployed_service(private, deployed, reasons)
    dirty = git(private, "status", "--porcelain", "--", "plugins")
    if dirty:
        reasons.append(f"plugins/ 有未提交的改动，发布只取提交里的内容：{'；'.join(dirty.splitlines())}")
    if rev_parse(private, "origin/main") is None:
        reasons.append("私有仓库没有 origin/main：先 git fetch")
    elif _run(private, "merge-base", "--is-ancestor", source, "origin/main").returncode:
        reasons.append(f"源提交 {_short(source)} 不在 origin/main 上：只发已合并的内容")
    changed = git(private, "diff", "--name-only", deployed, source, "--", *SERVER_PATHS).splitlines()
    if changed:
        more = " 等" if len(changed) > 3 else ""
        reasons.append(f"服务端代码与已部署的 {_short(deployed)} 不同（{', '.join(changed[:3])}{more}）："
                       "先部署，或用 --commit 指向已部署的提交")
    tree = rev_parse(private, f"{source}:plugins")
    if tree is None:
        raise PublishRefused([*reasons, f"提交 {_short(source)} 里没有 plugins/"])
    release = None
    with tempfile.TemporaryDirectory() as exported:
        try:
            _export_tree(private, tree, Path(exported))
            release = check_public_tree(Path(exported))
        except PublishRefused as refused:
            reasons.extend(refused.reasons)
        else:
            if service is not None and release.service != service:
                reasons.append(f"{SERVICE_PLUGIN}/README.md 写的是需要 world 服务 v{release.service} 及以上，已部署的 "
                               f"{_short(deployed)} 的 pyproject.toml 是 {service}：把那一句改成 v{service}")
            problem = validate(Path(exported))
            if problem:
                reasons.append(f"校验器没有通过导出的树：{problem}")
        reasons.extend(_placeholders(Path(exported)))
    if reasons:
        raise PublishRefused(reasons)
    return release, tree


def _require_ready_clone(public: Path) -> None:
    reasons = []
    if git(public, "status", "--porcelain"):
        reasons.append("公开克隆的工作区不干净：先处理掉未提交的改动")
    branch = _run(public, "symbolic-ref", "--short", "-q", "HEAD").stdout.decode().strip()
    if branch != BRANCH:
        reasons.append(f"公开克隆当前在 {branch or '游离 HEAD'}，需要在 {BRANCH} 上")
    fetched = _run(public, "fetch", "-q", "--no-tags", "origin")
    if fetched.returncode:
        reasons.append(f"git fetch origin 失败：{fetched.stderr.decode(errors='replace').strip()}")
    if reasons:
        raise PublishRefused(reasons)


def _version_at(public: Path, rev: str | None, plugin: str) -> Version | None:
    if rev is None:
        return None
    done = _run(public, "show", f"{rev}:{plugin}/plugin.json")
    if done.returncode:
        return None
    try:
        return Version.parse(json.loads(done.stdout)["version"])
    except (ValueError, KeyError, TypeError):
        raise PublishRefused([f"公开仓库 {_short(rev)} 上的 {plugin}/plugin.json 读不出版本，请人工看一眼"])


def _check_tags(public: Path, tags: Sequence[str], commit: str | None) -> None:
    """本地或公开 origin 上已有 `tags` 里的某个 tag 且不指向 `commit`（None 表示还没有提交）时拒发。"""
    if not tags:
        return
    listed = _run(public, "ls-remote", "origin", *(f"refs/tags/{tag}" for tag in tags))
    if listed.returncode:
        raise PublishRefused([f"git ls-remote origin 失败：{listed.stderr.decode(errors='replace').strip()}"])
    on_origin = {name: sha for sha, _, name in (line.partition("\t") for line in listed.stdout.decode().splitlines())}
    reasons = []
    for tag in tags:
        remote, local = on_origin.get(f"refs/tags/{tag}"), rev_parse(public, f"refs/tags/{tag}")
        if remote and remote != commit:
            reasons.append(f"公开 origin 上已有 tag {tag}，指向 {_short(remote)}：同一版本只打一次 tag，先在私有仓库升版本")
        if local and local not in (commit, remote):
            delete = f"git -C {shlex.quote(str(public))} tag -d {tag}"
            reasons.append(f"公开克隆本地有 tag {tag}，指向 {_short(local)}，没有推上去，多半是上次准备后放弃的发布留下的："
                           f"确认后删掉（{delete}）再重跑")
    if reasons:
        raise PublishRefused(reasons)


def _top_entries(repo: Path, rev: str | None) -> dict[str, str]:
    """`rev` 根目录下每一项的名字到对象 sha，没有 `rev` 时为空。内容相同的子树在两个仓库里 sha 相同。"""
    if rev is None:
        return {}
    listed = filter(None, git_bytes(repo, "ls-tree", "-z", rev).decode().split("\0"))
    return {path: meta.split()[2] for meta, path in (entry.split("\t", 1) for entry in listed)}


def _changed(public: Path, parent: str | None, private: Path, tree: str) -> list[str]:
    """私有 `tree` 与公开 `parent` 根目录下不同的条目名（新增、改动或删掉的），按名字排序。"""
    before, after = _top_entries(public, parent), _top_entries(private, tree)
    return sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))


def _previous_versions(public: Path, parent: str | None, changed: Sequence[str]) -> dict[str, Version | None]:
    """有改动的插件（按 PLUGINS 的顺序）到它在公开 `parent` 上的版本，新插件为 None。"""
    return {plugin: _version_at(public, parent, plugin) for plugin in PLUGINS if plugin in changed}


def _check_versions(release: Release, previous: dict[str, Version | None], changed: Sequence[str]) -> None:
    reasons = [f"{plugin} 有改动，版本 {release.versions[plugin]} 却不大于公开仓库已有的 {before}："
               "宿主只在版本串变大时才下发，先在私有仓库升版本"
               for plugin, before in previous.items() if before is not None and release.versions[plugin] <= before]
    if not previous:
        reasons.append(f"只有根目录的 {'、'.join(changed)} 有改动，没有插件要下发：宿主只在插件版本变大时才更新，"
                       "至少给一个插件升版本")
    if reasons:
        raise PublishRefused(reasons)


def _tags(release: Release, shipped: Iterable[str]) -> list[str]:
    return [f"{plugin}-v{release.versions[plugin]}" for plugin in shipped]


def _title(release: Release, shipped: Iterable[str]) -> str:
    return "、".join(f"{plugin} 插件 {release.versions[plugin]}" for plugin in shipped)


def _push_command(public: Path, tags: Sequence[str]) -> str:
    return " ".join([f"git -C {shlex.quote(str(public))} push --atomic origin {BRANCH}",
                     *(f"refs/tags/{tag}" for tag in tags)])


def _commit_tree(private: Path, public: Path, source: str, tree: str, title: str, parent: str | None) -> str:
    objects = git(private, "rev-list", "--objects", tree)
    git(public, "unpack-objects", "-q", input=git_bytes(private, "pack-objects", "--stdout", "-q", input=objects.encode()))
    stamp = git(private, "show", "-s", "--format=%cI", source)
    name, email = PUBLIC_IDENTITY
    env = {**os.environ,
           "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_AUTHOR_DATE": stamp,
           "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email, "GIT_COMMITTER_DATE": stamp}
    return git(public, "-c", "commit.gpgsign=false", "commit-tree", tree, *(["-p", parent] if parent else []),
               "-m", title, env=env)


def publish(private: Path, public: Path, *, commit: str, deployed: str, validate: Validator = claude_validate) -> Outcome:
    """准备一次发布：成功时公开克隆的 HEAD 是一个只含 `<commit>:plugins` 的提交。私有仓库只读，不 push。"""
    source = rev_parse(private, f"{commit}^{{commit}}")
    shipped = rev_parse(private, f"{deployed}^{{commit}}")
    unknown = [f"{flag} {value!r} 不是私有仓库里的提交" for flag, value, sha in
               (("--commit", commit, source), ("--deployed", deployed, shipped)) if sha is None]
    if unknown:
        raise PublishRefused(unknown)
    release, tree = _vet_source(private, public, source, shipped, validate)
    _require_ready_clone(public)

    head = rev_parse(public, "HEAD")
    upstream = rev_parse(public, f"origin/{BRANCH}")
    if head and rev_parse(public, "HEAD^{tree}") == tree:
        parent = rev_parse(public, f"{head}^")
        previous = _previous_versions(public, parent, _changed(public, parent, private, tree))
        tags = _tags(release, previous)
        push = _push_command(public, tags)
        if head == upstream:
            return Outcome("published", release, previous, source, head, push)
        if upstream is None or _run(public, "merge-base", "--is-ancestor", upstream, head).returncode == 0:
            _check_tags(public, tags, head)
            for tag in tags:
                if rev_parse(public, f"refs/tags/{tag}") is None:
                    git(public, "-c", "tag.gpgSign=false", "tag", tag, head)
            return Outcome("pending", release, previous, source, head, push)
    if head != upstream:
        raise PublishRefused([f"公开克隆 HEAD（{_short(head)}）与 origin/{BRANCH}（{_short(upstream)}）不一致：先 push "
                              f"上一个准备好的发布，或让克隆回到 origin/{BRANCH}（git reset --hard origin/{BRANCH}）"])
    changed = _changed(public, upstream, private, tree)
    previous = _previous_versions(public, upstream, changed)
    _check_versions(release, previous, changed)
    tags = _tags(release, previous)
    _check_tags(public, tags, None)
    created = _commit_tree(private, public, source, tree, _title(release, previous), head)
    git(public, "merge", "--ff-only", "-q", created)
    for tag in tags:
        git(public, "-c", "tag.gpgSign=false", "tag", tag, created)
    return Outcome("prepared", release, previous, source, created, _push_command(public, tags))


def main(argv: Sequence[str] | None = None, *, private: Path = REPO_ROOT, validate: Validator = claude_validate) -> int:
    parser = argparse.ArgumentParser(description="把 plugins/ 在某个已合并提交上的内容，准备成公开市场仓库克隆里的一个提交。不 push。")
    parser.add_argument("--public", required=True, type=Path, help="公开市场仓库的本地克隆（根目录）")
    parser.add_argument("--deployed", required=True, help="线上服务当前所在的私有提交，从发布记录里查")
    parser.add_argument("--commit", default="HEAD", help="要发布的私有提交，默认 HEAD")
    args = parser.parse_args(argv)
    public = args.public.expanduser().resolve()
    try:
        outcome = publish(private, public, commit=args.commit, deployed=args.deployed, validate=validate)
    except PublishRefused as refused:
        print("拒绝发布：", file=sys.stderr)
        for reason in refused.reasons:
            print(f"- {reason}", file=sys.stderr)
        return 1
    release = outcome.release
    for plugin, before in outcome.previous.items():
        print(f"{plugin} 插件 {before or '无（首发）'} -> {release.versions[plugin]}")
    print(f"源 {_short(outcome.source_commit)}   服务端代码与已部署 {args.deployed} 一致")
    print(f"{SERVICE_PLUGIN} 插件需要 world 服务 v{release.service} 及以上，与已部署 {args.deployed} 的 pyproject.toml 一致")
    print("claude plugin validate：通过（导出树）")
    if outcome.state == "published":
        print(f"公开 origin/{BRANCH} 已是这棵树，无事可做。")
        return 0
    note = "本次新做的本地提交" if outcome.state == "prepared" else "此前已准备好、尚未 push 的本地提交"
    shipped = outcome.previous
    print(f"公开克隆 {BRANCH} {_short(outcome.public_head)} \"{_title(release, shipped)}\" "
          f"tag {' '.join(_tags(release, shipped))}：{note}，未 push")
    print(git(public, "show", "--stat", "--format=", "HEAD"))
    print(f"审过后由你执行：{outcome.push_command}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
