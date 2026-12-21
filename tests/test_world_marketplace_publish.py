import importlib.util
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("publish_world_marketplace", ROOT / "scripts/publish_world_marketplace.py")
publish = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(publish)

def version_of(plugin: str) -> str:
    return json.loads((ROOT / "plugins" / plugin / "plugin.json").read_text(encoding="utf-8"))["version"]


def next_patch(version: str) -> str:
    return re.sub(r"\d+$", lambda m: str(int(m.group()) + 1), version)


V = publish.Version.parse
PLUGIN_VERSION = version_of("world")
NEXT_VERSION = next_patch(PLUGIN_VERSION)
CAPTURE_VERSION = version_of("world-capture")
NEXT_CAPTURE_VERSION = next_patch(CAPTURE_VERSION)
SERVICE = publish.SERVICE_REQUIREMENT.search((ROOT / "plugins/world/README.md").read_text(encoding="utf-8")).group(1)
REQUIREMENT = f"需要 world 服务 v{SERVICE} 及以上"
TAG = f"world-v{PLUGIN_VERSION}"
CAPTURE_TAG = f"world-capture-v{CAPTURE_VERSION}"
FIRST_TITLE = f"world 插件 {PLUGIN_VERSION}、world-capture 插件 {CAPTURE_VERSION}"
SKILL = "world/skills/world-ask/SKILL.md"
PRIVATE_SKILL = f"plugins/{SKILL}"
CAPTURE_README = "world-capture/README.md"
PRIVATE_CAPTURE_README = f"plugins/{CAPTURE_README}"


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    shutil.copytree(ROOT / "plugins", root, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
    return root


def edit_text(path: Path, change) -> None:
    path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")


def edit_json(path: Path, change) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def refusal(tree: Path) -> str:
    with pytest.raises(publish.PublishRefused) as refused:
        publish.check_public_tree(tree)
    return "\n".join(refused.value.reasons)


def test_a_copy_of_the_real_plugins_directory_passes_and_names_every_plugin_version(tree):
    assert publish.check_public_tree(tree) == publish.Release(
        {"world": V(PLUGIN_VERSION), "world-capture": V(CAPTURE_VERSION)}, V(SERVICE))


def test_versions_compare_by_number_and_reject_anything_but_three_integers():
    assert publish.Version.parse("0.12.10") > publish.Version.parse("0.12.9")
    assert publish.Version.parse("1.0.0") > publish.Version.parse("0.99.99")
    assert str(publish.Version.parse("0.12.1")) == "0.12.1"
    for bad in ("1.2", "v1.2.3", "1.2.3-beta", "1.2.3.4", "", 12):
        with pytest.raises(ValueError):
            publish.Version.parse(bad)


BREAKAGES = {
    "one manifest has another version": (
        lambda t: edit_json(t / "world/.codex-plugin/plugin.json", lambda d: d.update(version="0.0.1")),
        "world/.codex-plugin/plugin.json",
    ),
    "a manifest version is not three integers": (
        lambda t: edit_json(t / "world/plugin.json", lambda d: d.update(version="1.2")),
        "world/plugin.json",
    ),
    "a manifest names another plugin": (
        lambda t: edit_json(t / "world/.claude-plugin/plugin.json", lambda d: d.update(name="other")),
        "world/.claude-plugin/plugin.json",
    ),
    "the plugin README names another version": (
        lambda t: (t / "world/README.md").write_text("工程包版本：0.0.1。\n", encoding="utf-8"),
        "world/README.md",
    ),
    "the plugin README does not say which world service it needs": (
        lambda t: edit_text(t / "world/README.md", lambda s: s.replace(REQUIREMENT, "")),
        "world/README.md",
    ),
    "the plugin README names two different world service versions": (
        lambda t: edit_text(t / "world/README.md", lambda s: s + "\n需要 world 服务 v99.0.0 及以上。\n"),
        "world/README.md",
    ),
    "a world-capture manifest has another version": (
        lambda t: edit_json(t / "world-capture/.codex-plugin/plugin.json", lambda d: d.update(version="9.9.9")),
        "world-capture/.codex-plugin/plugin.json",
    ),
    "a world-capture manifest names another plugin": (
        lambda t: edit_json(t / "world-capture/plugin.json", lambda d: d.update(name="world")),
        "world-capture/plugin.json",
    ),
    "the world-capture README names another version": (
        lambda t: (t / CAPTURE_README).write_text("工程包版本：9.9.9。\n", encoding="utf-8"),
        CAPTURE_README,
    ),
    "the world-capture directory is missing": (lambda t: shutil.rmtree(t / "world-capture"), "world-capture/plugin.json"),
    "a marketplace entry pins a version": (
        lambda t: edit_json(t / ".claude-plugin/marketplace.json", lambda d: d["plugins"][0].update(version="1.0.0")),
        ".claude-plugin/marketplace.json",
    ),
    "a marketplace has another name": (
        lambda t: edit_json(t / ".agents/plugins/marketplace.json", lambda d: d.update(name="other")),
        ".agents/plugins/marketplace.json",
    ),
    "the two marketplaces list different directories": (
        lambda t: edit_json(t / ".agents/plugins/marketplace.json",
                            lambda d: d["plugins"][0]["source"].update(path="./elsewhere")),
        "Codex",
    ),
    "a marketplace lists an unregistered plugin": (
        lambda t: edit_json(t / ".claude-plugin/marketplace.json",
                            lambda d: d["plugins"].append({"name": "second", "source": "./second"})),
        (".claude-plugin/marketplace.json", "second"),
    ),
    "both marketplaces miss world-capture": (
        lambda t: [edit_json(t / relative, lambda d: d.update(plugins=d["plugins"][:1]))
                   for relative in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json")],
        (".claude-plugin/marketplace.json", "world-capture"),
    ),
    "a marketplace lists world twice": (
        lambda t: edit_json(t / ".claude-plugin/marketplace.json",
                            lambda d: d["plugins"].append({"name": "world", "source": "./world"})),
        ".claude-plugin/marketplace.json",
    ),
    "world-capture's entry points at the world directory in both marketplaces": (
        lambda t: (edit_json(t / ".claude-plugin/marketplace.json", lambda d: d["plugins"][1].update(source="./world")),
                   edit_json(t / ".agents/plugins/marketplace.json",
                             lambda d: d["plugins"][1]["source"].update(path="./world"))),
        "world-capture",
    ),
    "a marketplace is missing": (lambda t: (t / ".agents/plugins/marketplace.json").unlink(), ".agents/plugins/marketplace.json"),
    "the LICENSE is missing": (lambda t: (t / "LICENSE").unlink(), "LICENSE"),
    "a stray file sits at the root": (lambda t: (t / "NOTES.md").write_text("草稿", encoding="utf-8"), "NOTES.md"),
    "a stray directory sits at the root": (lambda t: (t / "draft").mkdir(), "draft"),
}


@pytest.mark.parametrize("break_it,mentioned", BREAKAGES.values(), ids=BREAKAGES.keys())
def test_each_breakage_is_refused_and_names_where(tree, break_it, mentioned):
    """`mentioned` 的每一段都出现在同一条原因里。"""
    break_it(tree)
    reasons = refusal(tree).splitlines()
    parts = (mentioned,) if isinstance(mentioned, str) else mentioned
    assert any(all(part in reason for part in parts) for reason in reasons), reasons


@pytest.mark.parametrize("where", [SKILL, CAPTURE_README])
@pytest.mark.parametrize("text,marker", [
    ("world-ontology", "world-ontology"),
    ("负责人于斯一", "于斯一"),
    ("见 ADR-0018", "ADR-0018"),
    ("见 #346 的讨论", "#346"),
    ("(#12)", "#12"),
])
def test_private_markers_anywhere_in_the_tree_are_refused(tree, text, marker, where):
    path = tree / where
    path.write_text(path.read_text(encoding="utf-8") + f"\n{text}\n", encoding="utf-8")
    reasons = refusal(tree)
    assert where in reasons
    assert marker in reasons


@pytest.mark.parametrize("harmless", ["color: #00ff00", "&#8203;", "world", "#标题"])
def test_text_that_only_looks_like_a_private_marker_is_not_refused(tree, harmless):
    path = tree / SKILL
    path.write_text(path.read_text(encoding="utf-8") + f"\n{harmless}\n", encoding="utf-8")
    publish.check_public_tree(tree)


def test_binary_files_are_not_scanned_for_markers(tree):
    (tree / "world/skills/blob.bin").write_bytes(b"\xff\xfe world-ontology \x00")
    publish.check_public_tree(tree)


def test_every_problem_is_reported_in_one_refusal(tree):
    edit_json(tree / "world/.codex-plugin/plugin.json", lambda d: d.update(version="0.0.1"))
    edit_json(tree / "world-capture/plugin.json", lambda d: d.update(version="9.9.9"))
    (tree / "NOTES.md").write_text("草稿", encoding="utf-8")
    path = tree / SKILL
    path.write_text(path.read_text(encoding="utf-8") + "\nworld-ontology\n", encoding="utf-8")
    reasons = refusal(tree)
    for mentioned in ("world/.codex-plugin/plugin.json", "world-capture/plugin.json", "NOTES.md", SKILL):
        assert mentioned in reasons


PUBLIC_IDENTITY = "yusiyi0429|yusiyi0429@users.noreply.github.com"


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def accept(root: Path) -> None:
    return None


def snapshot(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


@pytest.fixture(autouse=True)
def isolated_git_config(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


class World:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.private = base / "private"
        shutil.copytree(ROOT / "plugins", self.private / "plugins", ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
        for relative, text in publish._texts(self.private / "plugins"):  # 照发版时那样填上 main 上留的占位
            (self.private / "plugins" / relative).write_text(text.replace(publish.PLACEHOLDER, "0.0.0"), encoding="utf-8")
        git(self.private, "init", "-q", "-b", "main")
        git(self.private, "config", "user.name", "Private Dev")
        git(self.private, "config", "user.email", "dev@private.example")
        self.write("src/service.py", "v1\n")
        self.write("pyproject.toml", f'[project]\nversion = "{SERVICE}"\n')
        self.write("uv.lock", "lock\n")
        self.write("docs/notes.md", "notes\n")
        self.clock = 0
        self.deployed = self.commit("feat(world): 内部说明，于斯一，#346", push=False)
        origin = base / "private-origin.git"
        git(base, "init", "-q", "--bare", "-b", "main", str(origin))
        git(self.private, "remote", "add", "origin", str(origin))
        git(self.private, "push", "-q", "origin", "main")
        self.bare, self.public = self.new_public("public")

    def new_public(self, name: str) -> tuple[Path, Path]:
        bare = self.base / f"{name}.git"
        git(self.base, "init", "-q", "--bare", "-b", "main", str(bare))
        return bare, self.clone(bare, name)

    def clone(self, bare: Path, name: str) -> Path:
        clone = self.base / name
        git(self.base, "clone", "-q", str(bare), str(clone))
        git(clone, "config", "user.name", "Someone Else")
        git(clone, "config", "user.email", "someone@example.com")
        return clone

    def write(self, relative: str, text: str) -> None:
        path = self.private / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def append(self, relative: str, text: str) -> None:
        path = self.private / relative
        path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")

    def bump(self, version: str, plugin: str = "world") -> None:
        root = self.private / "plugins" / plugin
        current = json.loads((root / "plugin.json").read_text(encoding="utf-8"))["version"]
        for relative in ("plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
            edit_text(root / relative, lambda s: s.replace(f'"version": "{current}"', f'"version": "{version}"'))
        edit_text(root / "README.md", lambda s: s.replace(f"工程包版本：{current}。", f"工程包版本：{version}。"))

    def commit(self, message: str, *, push: bool = True) -> str:
        self.clock += 1
        date = f"2026-01-02T03:{self.clock:02d}:05+00:00"
        git(self.private, "add", "-A")
        subprocess.run(["git", "-C", str(self.private), "commit", "-q", "-m", message], check=True, capture_output=True,
                       env={**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})
        if push:
            git(self.private, "push", "-q", "origin", "main")
        return git(self.private, "rev-parse", "HEAD")

    def ship(self, *, commit: str = "HEAD", deployed: str | None = None, validate=accept, public: Path | None = None):
        return publish.publish(self.private, public or self.public, commit=commit, deployed=deployed or self.deployed,
                               validate=validate)

    def push(self, outcome) -> None:
        subprocess.run(shlex.split(outcome.push_command), check=True, capture_output=True)

    def public_head(self, clone: Path | None = None) -> str | None:
        done = subprocess.run(["git", "-C", str(clone or self.public), "rev-parse", "--verify", "-q", "HEAD"],
                              capture_output=True, text=True)
        return done.stdout.strip() or None

    def public_state(self) -> tuple:
        refs = "--format=%(refname) %(objectname)"
        return (self.public_head(), git(self.public, "status", "--porcelain"),
                git(self.public, "for-each-ref", refs, "refs/heads", "refs/tags"), git(self.bare, "for-each-ref", refs))

    def refused(self, **kwargs) -> str:
        before = self.public_state()
        with pytest.raises(publish.PublishRefused) as raised:
            self.ship(**kwargs)
        assert self.public_state() == before
        return "\n".join(raised.value.reasons)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path / "world")


def test_first_release_is_one_neutral_commit_holding_the_private_tree_and_nothing_is_pushed(world):
    seen = []
    outcome = world.ship(validate=lambda root: seen.append(snapshot(root)))
    release = publish.Release({"world": V(PLUGIN_VERSION), "world-capture": V(CAPTURE_VERSION)}, V(SERVICE))
    assert (outcome.state, outcome.release) == ("prepared", release)
    assert outcome.previous == {"world": None, "world-capture": None}
    assert outcome.source_commit == git(world.private, "rev-parse", "HEAD")
    assert outcome.public_head == world.public_head()
    assert git(world.public, "rev-parse", "HEAD^{tree}") == git(world.private, "rev-parse", "HEAD:plugins")
    assert git(world.public, "rev-list", "--count", "HEAD") == "1"
    assert git(world.public, "log", "-1", "--format=%B") == FIRST_TITLE
    assert git(world.public, "log", "-1", "--format=%an|%ae") == PUBLIC_IDENTITY
    assert git(world.public, "log", "-1", "--format=%cn|%ce") == PUBLIC_IDENTITY
    source_date = git(world.private, "log", "-1", "--format=%cI")
    assert source_date.startswith("2026-01-02T03:")
    assert git(world.public, "log", "-1", "--format=%aI") == git(world.public, "log", "-1", "--format=%cI") == source_date
    assert git(world.public, "status", "--porcelain") == ""
    assert (world.public / "world/plugin.json").is_file()
    assert (world.public / "world-capture/plugin.json").is_file()
    assert git(world.bare, "for-each-ref") == "", "脚本从不 push"
    assert seen == [snapshot(world.private / "plugins")], "校验器拿到的是导出的整棵公开树，字节与提交一致"


def test_the_first_release_tags_every_plugin_and_the_push_command_sends_main_and_the_tags_together(world):
    outcome = world.ship()
    head = world.public_head()
    assert git(world.public, "tag", "--points-at", head).splitlines() == sorted([TAG, CAPTURE_TAG])
    assert git(world.public, "rev-parse", f"{TAG}^{{tree}}") == git(world.private, "rev-parse", "HEAD:plugins")
    assert outcome.push_command.endswith(f" push --atomic origin main refs/tags/{TAG} refs/tags/{CAPTURE_TAG}")
    assert git(world.bare, "for-each-ref") == "", "脚本从不 push"
    world.push(outcome)
    for ref in ("refs/heads/main", f"refs/tags/{TAG}", f"refs/tags/{CAPTURE_TAG}"):
        assert git(world.bare, "rev-parse", ref) == head


def other_commit(repo: Path) -> str:
    empty_tree = subprocess.run(["git", "-C", str(repo), "mktree"], input="", capture_output=True, text=True, check=True)
    return git(repo, "-c", "user.name=Someone Else", "-c", "user.email=someone@example.com",
               "commit-tree", empty_tree.stdout.strip(), "-m", "别处的提交")


@pytest.mark.parametrize("tag", [TAG, CAPTURE_TAG])
@pytest.mark.parametrize("pending", [False, True], ids=["not prepared", "pending"])
@pytest.mark.parametrize("where", ["公开克隆", "公开 origin"])
def test_a_tag_for_this_version_that_already_points_elsewhere_is_refused(world, where, pending, tag):
    if pending:
        world.ship()
    repo = world.public if where == "公开克隆" else world.bare
    elsewhere = other_commit(repo)
    git(repo, "tag", "-f", tag, elsewhere)
    reasons = world.refused()
    assert where in reasons and tag in reasons and elsewhere[:7] in reasons
    assert ("tag -d" in reasons) == (where == "公开克隆")
    assert ("升版本" in reasons) == (where == "公开 origin")


def test_a_local_tag_left_by_an_abandoned_preparation_is_refused_with_the_command_to_delete_it(world):
    world.push(world.ship())
    world.bump(NEXT_VERSION)
    world.commit(f"chore: {NEXT_VERSION}")
    assert world.ship().state == "prepared"
    world.append(PRIVATE_SKILL, "\n又改了一句，没升版本。\n")
    world.commit("feat: 改了技能但没升版本")
    assert "git reset --hard origin/main" in world.refused()
    git(world.public, "reset", "-q", "--hard", "origin/main")
    reasons = world.refused()
    delete = f"git -C {shlex.quote(str(world.public))} tag -d world-v{NEXT_VERSION}"
    assert delete in reasons and "升版本" not in reasons
    subprocess.run(shlex.split(delete), check=True, capture_output=True)
    assert world.ship().state == "prepared"


def test_tags_stay_lightweight_when_the_clone_signs_tags_by_default(world, monkeypatch):
    git(world.public, "config", "tag.gpgSign", "true")
    monkeypatch.setenv("GIT_EDITOR", "false")
    assert world.ship().state == "prepared"
    for tag in (TAG, CAPTURE_TAG):
        assert git(world.public, "cat-file", "-t", f"refs/tags/{tag}") == "commit"
    git(world.public, "tag", "-d", TAG, CAPTURE_TAG)
    assert world.ship().state == "pending"
    for tag in (TAG, CAPTURE_TAG):
        assert git(world.public, "cat-file", "-t", f"refs/tags/{tag}") == "commit"


@pytest.mark.parametrize("missing", [(TAG,), (CAPTURE_TAG,), (TAG, CAPTURE_TAG)], ids=["world", "world-capture", "both"])
def test_rerunning_a_pending_release_keeps_its_tags_and_restores_missing_ones(world, missing):
    first = world.ship()
    assert world.ship().state == "pending"
    assert git(world.public, "tag", "--points-at", first.public_head).splitlines() == sorted([TAG, CAPTURE_TAG])
    git(world.public, "tag", "-d", *missing)
    assert world.ship().state == "pending"
    assert git(world.public, "tag", "--points-at", first.public_head).splitlines() == sorted([TAG, CAPTURE_TAG])


def test_a_version_published_before_tags_existed_stays_untagged(world):
    world.ship()
    git(world.public, "push", "-q", "origin", "main")
    git(world.public, "tag", "-d", TAG, CAPTURE_TAG)
    assert world.ship().state == "published"
    assert git(world.public, "for-each-ref", "refs/tags") == git(world.bare, "for-each-ref", "refs/tags") == ""


def test_the_same_source_gives_the_same_public_commit_in_any_clone(world):
    _, other = world.new_public("other")
    assert world.ship().public_head == world.ship(public=other).public_head


def test_rerunning_reports_pending_until_the_human_pushes_then_published_without_new_commits(world):
    first = world.ship()
    again = world.ship()
    assert (again.state, again.public_head) == ("pending", first.public_head)
    assert again.previous == {"world": None, "world-capture": None}
    assert git(world.public, "rev-list", "--count", "HEAD") == "1"
    world.push(first)
    done = world.ship()
    assert (done.state, done.public_head) == ("published", first.public_head)
    assert git(world.public, "rev-list", "--count", "HEAD") == "1"
    assert git(world.bare, "rev-parse", "main") == first.public_head


def test_second_release_chains_onto_the_first_and_versions_compare_by_number(world):
    # 先发 .9 再发 .10：版本按数比，不按字符串。次版本号加一，不管仓库里现在是哪一版都比它大。
    major, minor, _ = PLUGIN_VERSION.split(".")
    first_version, second_version = f"{major}.{int(minor) + 1}.9", f"{major}.{int(minor) + 1}.10"
    world.bump(first_version)
    world.commit(f"chore: {first_version}")
    first = world.ship()
    world.push(first)
    world.bump(second_version)
    private_head = world.commit(f"chore: {second_version}，内部票 #350")
    second = world.ship()
    assert (second.state, second.previous) == ("prepared", {"world": V(first_version)})
    assert second.release.versions["world"] == V(second_version)
    assert git(world.public, "rev-list", "--count", "HEAD") == "2"
    assert git(world.public, "rev-parse", "HEAD^") == first.public_head
    assert git(world.public, "rev-parse", "HEAD^{tree}") == git(world.private, "rev-parse", "HEAD:plugins")
    assert git(world.public, "rev-parse", f"refs/tags/world-v{first_version}") == first.public_head
    assert git(world.public, "rev-parse", f"refs/tags/world-v{second_version}") == git(world.public, "rev-parse", "HEAD")
    assert git(world.public, "rev-parse", f"world-v{second_version}^{{tree}}") == git(world.private, "rev-parse", "HEAD:plugins")
    history = git(world.public, "log", "--format=%B")
    assert history == f"world 插件 {second_version}\n\nworld 插件 {first_version}、world-capture 插件 {CAPTURE_VERSION}"
    assert private_head[:7] not in history


def test_an_unchanged_world_capture_keeps_its_version_and_gets_no_new_tag_when_only_world_is_bumped(world):
    world.push(world.ship())
    world.bump(NEXT_VERSION)
    world.commit(f"chore: world {NEXT_VERSION}")
    for state in ("prepared", "pending"):
        outcome = world.ship()
        assert (outcome.state, outcome.previous) == (state, {"world": V(PLUGIN_VERSION)})
        assert outcome.release.versions["world-capture"] == V(CAPTURE_VERSION)
        assert outcome.push_command.endswith(f" push --atomic origin main refs/tags/world-v{NEXT_VERSION}")
    assert git(world.public, "log", "-1", "--format=%B") == f"world 插件 {NEXT_VERSION}"
    assert git(world.public, "tag", "--points-at", "HEAD") == f"world-v{NEXT_VERSION}"
    assert git(world.public, "rev-parse", f"refs/tags/{CAPTURE_TAG}") == git(world.public, "rev-parse", "HEAD^")
    assert git(world.public, "rev-parse", "HEAD:world-capture") == git(world.public, "rev-parse", "HEAD^:world-capture")
    world.push(outcome)
    assert world.ship().previous == {"world": V(PLUGIN_VERSION)}
    assert git(world.bare, "for-each-ref", "--format=%(refname:short)", "refs/tags").splitlines() == sorted(
        [TAG, CAPTURE_TAG, f"world-v{NEXT_VERSION}"])


@pytest.mark.parametrize("version", [PLUGIN_VERSION, "0.0.1"])
def test_a_release_whose_version_does_not_go_up_is_refused(world, version):
    world.push(world.ship())
    world.bump(version)
    world.append(PRIVATE_SKILL, "\n新增一句。\n")
    world.commit("feat: 改了技能但没升版本")
    reasons = world.refused()
    assert PLUGIN_VERSION in reasons


@pytest.mark.parametrize("bump_world", [False, True], ids=["alone", "next to a world bump"])
def test_a_changed_world_capture_whose_version_does_not_go_up_is_refused_naming_it(world, bump_world):
    world.push(world.ship())
    world.append(PRIVATE_CAPTURE_README, "\n新增一句。\n")
    if bump_world:
        world.bump(NEXT_VERSION)
    world.commit("feat: 改了 world-capture 但没升版本")
    [reason] = world.refused().splitlines()
    assert "world-capture" in reason and CAPTURE_VERSION in reason
    world.bump(NEXT_CAPTURE_VERSION, "world-capture")
    world.commit(f"chore: world-capture {NEXT_CAPTURE_VERSION}")
    outcome = world.ship()
    shipped = {"world": V(PLUGIN_VERSION)} if bump_world else {}
    assert (outcome.state, outcome.previous) == ("prepared", {**shipped, "world-capture": V(CAPTURE_VERSION)})
    title = f"world-capture 插件 {NEXT_CAPTURE_VERSION}"
    expected = f"world 插件 {NEXT_VERSION}、{title}" if bump_world else title
    assert git(world.public, "log", "-1", "--format=%B") == expected


def test_a_change_only_at_the_public_root_is_refused_until_a_plugin_version_goes_up(world):
    world.push(world.ship())
    world.append("plugins/README.md", "\n新增一句。\n")
    world.commit("docs: 只改公开 README")
    reasons = world.refused()
    assert "README.md" in reasons and "升版本" in reasons
    world.bump(NEXT_VERSION)
    world.commit(f"chore: world {NEXT_VERSION}")
    outcome = world.ship()
    assert (outcome.state, outcome.previous) == ("prepared", {"world": V(PLUGIN_VERSION)})
    assert git(world.public, "diff", "--name-only", "HEAD^", "HEAD", "--", "README.md") == "README.md"


@pytest.mark.parametrize("stated", ["0.0.1", "99.0.0"], ids=["lower", "higher"])
def test_a_readme_that_names_another_world_service_version_than_the_deployed_one_is_refused(world, stated):
    edit_text(world.private / "plugins/world/README.md", lambda s: s.replace(REQUIREMENT, f"需要 world 服务 v{stated} 及以上"))
    world.commit("docs: 服务版本写错")
    reasons = world.refused()
    assert f"v{stated}" in reasons and SERVICE in reasons and "pyproject.toml" in reasons


@pytest.mark.parametrize("where", ["world/README.md", "world-capture/README.md"])
def test_a_placeholder_left_for_the_release_is_refused_naming_the_file(world, where):
    world.append(f"plugins/{where}", f"\n从 world 服务 v{publish.PLACEHOLDER} 起\n")
    world.commit("docs: 留了发版时要填的占位")
    reasons = world.refused()
    assert any(where in reason and publish.PLACEHOLDER in reason for reason in reasons.splitlines()), reasons


def test_a_placeholder_does_not_fail_the_tree_check_that_ci_runs_on_main(tree):
    path = tree / SKILL
    path.write_text(path.read_text(encoding="utf-8") + f"\nv{publish.PLACEHOLDER}\n", encoding="utf-8")
    publish.check_public_tree(tree)


@pytest.mark.parametrize("pyproject", ["[project]\n", "[project\nversion = \n"], ids=["no version", "not toml"])
def test_a_deployed_commit_whose_pyproject_has_no_readable_version_is_refused(world, pyproject):
    world.write("pyproject.toml", pyproject)
    deployed = world.commit("chore: pyproject 读不出版本")
    reasons = world.refused(deployed=deployed)
    assert "pyproject.toml" in reasons and deployed[:7] in reasons


def test_a_prepared_release_that_is_not_pushed_yet_blocks_the_next_one(world):
    world.ship()
    world.bump(NEXT_VERSION)
    world.commit(f"chore: {NEXT_VERSION}")
    world.refused()


def test_a_public_repo_that_already_has_a_commit_gets_the_release_on_top_of_it(world):
    (world.public / "README.md").write_text("# 新仓库\n", encoding="utf-8")
    git(world.public, "add", "-A")
    git(world.public, "commit", "-q", "-m", "Initial commit")
    git(world.public, "push", "-q", "origin", "main")
    initial = world.public_head()
    outcome = world.ship()
    assert (outcome.state, outcome.previous) == ("prepared", {"world": None, "world-capture": None})
    assert git(world.public, "rev-parse", "HEAD^") == initial
    assert git(world.public, "rev-parse", "HEAD^{tree}") == git(world.private, "rev-parse", "HEAD:plugins")


@pytest.mark.parametrize("path", ["src/service.py", "pyproject.toml", "uv.lock"])
def test_server_code_that_differs_from_the_deployed_commit_blocks_the_release(world, path):
    world.append(path, "changed\n")
    world.commit("feat: 服务端改动，还没部署")
    assert path in world.refused()


def test_a_commit_that_matches_the_deployed_server_can_still_be_published_after_later_server_changes(world):
    world.append("src/service.py", "changed\n")
    world.commit("feat: 服务端改动，还没部署")
    outcome = world.ship(commit=world.deployed)
    assert outcome.state == "prepared"
    assert git(world.public, "rev-parse", "HEAD^{tree}") == git(world.private, "rev-parse", f"{world.deployed}:plugins")


def test_changes_outside_the_server_paths_do_not_block_a_release_after_deployment(world):
    world.append("docs/notes.md", "更多说明\n")
    world.append(PRIVATE_SKILL, "\n新增一句。\n")
    world.bump(NEXT_VERSION)
    world.commit("feat: 只改插件和文档")
    assert world.ship().state == "prepared"


def test_every_private_side_problem_is_reported_together_and_the_public_clone_is_untouched(world):
    world.append("src/service.py", "changed\n")
    world.write("plugins/NOTES.md", "草稿\n")
    world.append(PRIVATE_SKILL, "\nworld-ontology\n")
    world.commit("feat: 一次带多个问题的提交")
    reasons = world.refused()
    for mentioned in ("src/service.py", "NOTES.md", SKILL):
        assert mentioned in reasons


def test_uncommitted_plugin_changes_are_refused_but_other_uncommitted_changes_are_not(world):
    world.append("docs/notes.md", "还没提交的文档改动\n")
    assert world.ship().state == "prepared"
    world.append(PRIVATE_SKILL, "\n还没提交的改动\n")
    assert SKILL in world.refused()


def test_a_commit_that_is_not_on_origin_main_is_refused(world):
    world.bump(NEXT_VERSION)
    local_only = world.commit("chore: 还没合并", push=False)
    assert "origin/main" in world.refused(commit=local_only)


def test_a_validator_failure_is_refused_with_its_message(world):
    assert "清单有问题" in world.refused(validate=lambda root: "清单有问题")


def test_the_real_validator_refuses_when_claude_is_missing(world, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda command, *args, **kwargs: None)
    assert "claude" in world.refused(validate=publish.claude_validate)


@pytest.mark.skipif(shutil.which("claude") is None, reason="本机没有 claude")
def test_the_real_validator_accepts_the_real_plugins_directory():
    assert publish.claude_validate(ROOT / "plugins") is None


def test_the_public_path_must_be_a_clone_other_than_the_private_repo(world, tmp_path):
    before = git(world.private, "rev-parse", "HEAD")
    for public in (world.private, tmp_path):
        with pytest.raises(publish.PublishRefused):
            world.ship(public=public)
    assert git(world.private, "rev-parse", "HEAD") == before


def test_an_unknown_deployed_commit_is_refused(world):
    assert "--deployed" in world.refused(deployed="no-such-commit")


def test_a_dirty_public_clone_is_refused(world):
    (world.public / "stray.txt").write_text("x", encoding="utf-8")
    world.refused()


def test_a_public_clone_on_another_branch_is_refused(world):
    git(world.public, "symbolic-ref", "HEAD", "refs/heads/other")
    world.refused()


def test_a_clone_that_missed_another_publication_is_refused(world):
    world.push(world.ship(public=world.clone(world.bare, "other")))
    world.refused()


def test_the_cli_prints_the_push_command_and_a_stat_and_exits_zero_in_every_success_state(world, capsys):
    args = ["--public", str(world.public), "--deployed", world.deployed]
    assert publish.main(args, private=world.private, validate=accept) == 0
    first = capsys.readouterr().out
    assert f"git -C {world.public} push --atomic origin main refs/tags/{TAG} refs/tags/{CAPTURE_TAG}\n" in first
    assert f"world 插件 无（首发） -> {PLUGIN_VERSION}\n" in first
    assert f"world-capture 插件 无（首发） -> {CAPTURE_VERSION}\n" in first
    assert git(world.private, "rev-parse", "--short=7", "HEAD") in first
    assert "world/plugin.json" in first and "world-capture/plugin.json" in first
    assert publish.main(args, private=world.private, validate=accept) == 0
    assert f"push --atomic origin main refs/tags/{TAG} refs/tags/{CAPTURE_TAG}\n" in capsys.readouterr().out
    git(world.public, "push", "-q", "--atomic", "origin", "main", f"refs/tags/{TAG}", f"refs/tags/{CAPTURE_TAG}")
    assert publish.main(args, private=world.private, validate=accept) == 0
    assert "push --atomic" not in capsys.readouterr().out
    world.bump(NEXT_VERSION)
    world.commit(f"chore: world {NEXT_VERSION}")
    assert publish.main(args, private=world.private, validate=accept) == 0
    second = capsys.readouterr().out
    assert f"world 插件 {PLUGIN_VERSION} -> {NEXT_VERSION}\n" in second
    assert "world-capture 插件" not in second
    assert f"push --atomic origin main refs/tags/world-v{NEXT_VERSION}\n" in second


def test_the_cli_lists_every_refusal_reason_and_exits_one(world, capsys):
    world.write("plugins/NOTES.md", "草稿\n")
    world.append(PRIVATE_SKILL, "\nworld-ontology\n")
    world.commit("feat: 带问题的提交")
    code = publish.main(["--public", str(world.public), "--deployed", world.deployed], private=world.private, validate=accept)
    captured = capsys.readouterr()
    assert code == 1
    assert "NOTES.md" in captured.err and SKILL in captured.err
    assert world.public_head() is None


def test_the_cli_requires_the_deployed_commit(world):
    with pytest.raises(SystemExit) as exited:
        publish.main(["--public", str(world.public)], private=world.private)
    assert exited.value.code == 2
