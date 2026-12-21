"""world 与 world-capture 插件包：整棵公开树通过发布检查，每个技能目录都有同名 SKILL.md，world 不带钩子，world-capture 的钩子配置各自固定。"""
import importlib.util
import json
import re
import shutil
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/world"
CAPTURE = ROOT / "plugins/world-capture"

spec = importlib.util.spec_from_file_location("publish_world_marketplace", ROOT / "scripts/publish_world_marketplace.py")
publish = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(publish)


def test_the_plugins_directory_passes_the_publish_checks_for_the_versions_in_plugin_json(tmp_path):
    """每个插件的三份清单、两份市场清单、根目录条目、README 版本句与私有标记，都由发布脚本的同一份规则检查。
    检查的是 plugins/ 的副本，去掉本机杂物 .DS_Store 和 __pycache__（git 忽略它们，不会进提交）。"""
    versions = {plugin.name: json.loads((plugin / "plugin.json").read_text(encoding="utf-8"))["version"]
                for plugin in (PLUGIN, CAPTURE)}
    shutil.copytree(ROOT / "plugins", tmp_path / "tree", ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
    release = publish.check_public_tree(tmp_path / "tree")
    assert release.versions == {name: publish.Version.parse(version) for name, version in versions.items()}
    source = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert release.service <= publish.Version.parse(source), "插件不声明需要比本源码更新的服务"
    readme = (ROOT / "plugins/README.md").read_text(encoding="utf-8")
    for version in versions.values():
        assert version not in readme, "公开 README 不写版本号"


def test_the_zip_command_in_the_connection_doc_names_the_plugin_version():
    version = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))["version"]
    assert re.findall(r"world-(\d+\.\d+\.\d+)\.zip", (ROOT / "docs/world-plugin-connection.md").read_text(encoding="utf-8")) == [version]


def test_every_packaged_world_skill_names_its_directory():
    skills = sorted(path for path in (PLUGIN / "skills").iterdir() if path.is_dir())
    assert "world-source-extract" in [path.name for path in skills]
    for path in skills:
        front = (path / "SKILL.md").read_text(encoding="utf-8").split("---")[1]
        assert re.search(rf"^name: {re.escape(path.name)}$", front, re.M)
        assert re.search(r"^description: \S", front, re.M)


def test_skills_and_readme_point_only_at_packaged_skills():
    """技能之间互相指路（「交给 `world-personal`」），指到的都随包带着。"""
    packaged = {path.name for path in (PLUGIN / "skills").iterdir() if path.is_dir()}
    assert {"world-ask", "world-daily"} <= packaged
    for path in (PLUGIN / "README.md", *sorted((PLUGIN / "skills").glob("*/**/*.md"))):
        named = set(re.findall(r"`(world-[a-z-]+)`", path.read_text(encoding="utf-8")))
        assert named <= packaged, (path.relative_to(PLUGIN), named - packaged)


def test_world_plugin_brings_no_hooks():
    """world 插件不带钩子：Codex 装上或更新 world 不用再审核信任 hook，会话里也不空跑脚本。
    清单里没写 hooks 时 Claude Code 仍会加载默认的 hooks/hooks.json，所以整个 hooks/ 目录都不能有。"""
    assert not (PLUGIN / "hooks").exists()
    for name in ("plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
        assert "hooks" not in json.loads((PLUGIN / name).read_text(encoding="utf-8")), name


def _servers(path: Path) -> dict[str, dict]:
    return json.loads(path.read_text(encoding="utf-8"))["mcpServers"]


def test_one_mcp_server_key_world_in_every_config_and_all_point_at_one_url():
    """Claude Code 把连接叫 plugin:<插件>:<键>，桌面端的连接器列表显示的就是这个键。
    键改名就是换一个连接，所有成员都要重新登录一次。Claude Code 只读插件根的 .mcp.json，
    Codex 读自己清单指向的文件，两份清单指向同一份。"""
    claude = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    codex = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    assert claude["mcpServers"] == "./.mcp.json"
    assert codex["mcpServers"] == "./.mcp.json"
    configs = {name: _servers(PLUGIN / name) for name in (".mcp.json", "mcp.json")}
    for name, servers in configs.items():
        assert list(servers) == ["world"], f"{name} 的服务键必须是 'world'：改键会让所有成员重新登录一次，要改先通知成员"
    assert {servers["world"]["url"] for servers in configs.values()} == {"https://world.iamyoshi.com/app/mcp"}


def test_only_the_agent_plugins_config_codex_reads_selects_the_default_toolsets():
    """#25：根目录有 Agent Plugins 的 plugin.json 时 Codex 读根目录的 mcp.json，工具定义按 64,000 字节的预算计；
    Claude Code 读 .mcp.json，没有这条限制。所以只有 mcp.json 带请求头选默认组，.mcp.json 不带，照旧拿全部工具。
    选组放在请求头而不放进地址：Codex 按服务名与地址存登录令牌（请求头不算），World Capture 也按这个地址找令牌。"""
    from world_mcp import toolsets

    root = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    assert root["$schema"].startswith("https://agent-plugins.org/")
    assert _servers(PLUGIN / "mcp.json")["world"]["headers"] == {toolsets.HEADER: "default"}
    assert "headers" not in _servers(PLUGIN / ".mcp.json")["world"]


CAPTURE_EVENTS = ["SessionStart", "Stop", "SessionEnd"]


def test_world_capture_manifests_load_only_their_own_hook_files_and_bring_no_skills_or_mcp_server():
    """world-capture 只带钩子：后台那一轮用 world 插件的连接和技能，所以它自己不带技能、不连 MCP。"""
    claude = json.loads((CAPTURE / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    codex = json.loads((CAPTURE / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    assert claude["hooks"] == "./hooks/claude.json"
    assert codex["hooks"] == "./hooks/codex.json"
    for manifest in (claude, codex):
        assert "skills" not in manifest and "mcpServers" not in manifest
    for name in (".mcp.json", "mcp.json", "skills"):
        assert not (CAPTURE / name).exists(), name


def test_world_capture_claude_hooks_run_the_powershell_wrapper_then_the_sh_wrapper_as_claude():
    hooks = json.loads((CAPTURE / "hooks/claude.json").read_text(encoding="utf-8"))["hooks"]
    assert list(hooks) == CAPTURE_EVENTS
    assert hooks["SessionStart"][0]["matcher"] == "startup|resume"
    for event, groups in hooks.items():
        [group] = groups
        [hook] = group["hooks"]
        assert hook["command"] == (
            f'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "${{CLAUDE_PLUGIN_ROOT}}/bin/run.ps1" claude {event}; '
            f'sh "${{CLAUDE_PLUGIN_ROOT}}/bin/run.sh" claude {event}; exit 0')
        assert hook["timeout"] == 10


def test_world_capture_codex_hooks_run_the_sh_wrapper_and_on_windows_the_program_directly_as_codex():
    """Codex 的 commandWindows 本来就在 PowerShell 里跑（ADR-0024 核查 4），直接调这台机器架构的程序，不再起第二个 PowerShell（ADR-0026 决定二）。"""
    hooks = json.loads((CAPTURE / "hooks/codex.json").read_text(encoding="utf-8"))["hooks"]
    assert list(hooks) == CAPTURE_EVENTS
    for event, groups in hooks.items():
        [group] = groups
        assert group["matcher"] == ("startup|resume" if event == "SessionStart" else "*")
        [hook] = group["hooks"]
        assert hook["command"] == f'sh "${{PLUGIN_ROOT}}/bin/run.sh" codex {event}'
        assert hook["commandWindows"] == (
            f'& "${{PLUGIN_ROOT}}/bin/capture-windows-$(if ($env:PROCESSOR_ARCHITECTURE -eq \'ARM64\') {{ \'arm64\' }} else {{ \'amd64\' }}).exe" codex {event}')
    assert (CAPTURE / "bin/run.sh").is_file() and (CAPTURE / "bin/run.ps1").is_file()


def test_world_capture_hooks_directory_holds_only_the_two_named_hook_files_never_a_default_hooks_json():
    assert sorted(path.name for path in (CAPTURE / "hooks").glob("*.json")) == ["claude.json", "codex.json"]
