"""外接版 compose（ADR-0019）的形状：只有三个常驻服务、没有数据服务、规范名经兼容层 v1 映射、每个服务有资源上限。

不需要数据库，也不起容器；装了 docker compose 时再用它渲染一遍。旧的自带库 compose.yaml 不受影响（另有用例守）。
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "deploy" / "offline-release"
COMPOSE_TEXT = (RELEASE / "compose.external.yaml").read_text(encoding="utf-8")
COMPOSE = yaml.safe_load(COMPOSE_TEXT)
ENV_EXAMPLE = ROOT / "deploy" / "world-02" / "world-ontology-prod.env.example"
ENV = dict(line.split("=", 1) for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
           if line and not line.startswith("#"))
SERVICES = COMPOSE["services"]
RESIDENT = {"runtime-api", "runtime-worker", "world-mcp"}
ONE_SHOT = {"db-preflight", "migrate", "db-grants", "control", "db-fingerprint", "db-backup", "object-inventory"}
# 程序或 db_admin.py 现在读的旧名：只许出现在 compose 的 environment 键上（兼容层 v1），不许出现在 .env 里。
LEGACY = re.compile(r"^(DATABASE_URL|MIGRATION_DATABASE_URL|DATABASE_EXPECTED_[A-Z_]+|POSTGRES_ADMIN_[A-Z_]+|"
                    r"POSTGRES_OWNER_[A-Z_]+|POSTGRES_APP_USER|POSTGRES_APP_PASSWORD|POSTGRES_DB|POSTGRES_IMAGE|"
                    r"MINIO_[A-Z_]+|WORLD_OBJECT_STORE_[A-Z_]+)$")


def test_only_the_three_resident_services_and_the_one_shot_ops_remain():
    assert set(SERVICES) == RESIDENT | ONE_SHOT
    assert not {"postgres", "minio", "minio-init", "db-admin"} & set(SERVICES)
    assert {name for name, service in SERVICES.items() if "ops" in service.get("profiles", [])} == ONE_SHOT
    assert SERVICES["world-mcp"]["profiles"] == ["remote-mcp"]
    assert "profiles" not in SERVICES["runtime-api"] and "profiles" not in SERVICES["runtime-worker"]


def test_no_container_name_and_no_data_volumes():
    assert "container_name" not in COMPOSE_TEXT
    assert set(COMPOSE.get("volumes", {})) == {"world-mcp-runs", "runtime-api-logs"}
    assert all("depends_on" not in SERVICES[name] or set(SERVICES[name]["depends_on"]) <= {"runtime-api"}
               for name in SERVICES)


def test_every_service_has_cpu_and_memory_limits():
    for name, service in SERVICES.items():
        assert float(service["cpus"]) > 0, name
        assert re.fullmatch(r"\d+[mg]", str(service["mem_limit"])), name


def test_the_network_can_leave_the_host():
    assert COMPOSE["networks"] == {"egress": {}}
    assert all(service.get("networks", ["egress"]) == ["egress"] for service in SERVICES.values())


def test_compatibility_layer_v1_maps_the_standard_names_to_what_the_program_reads():
    api = SERVICES["runtime-api"]["environment"]
    assert api["DATABASE_URL"].startswith("${POSTGRES_APP_URL:?")
    assert api["DATABASE_EXPECTED_DBNAME"].startswith("${POSTGRES_EXPECTED_DB:?")
    assert api["DATABASE_EXPECTED_USER"].startswith("${POSTGRES_EXPECTED_ROLE_APP:?")
    assert api["WORLD_OBJECT_STORE_ENDPOINT"].startswith("${OBJECT_STORE_ENDPOINT:?")
    assert api["WORLD_OBJECT_STORE_BUCKET"].startswith("${OBJECT_STORE_BUCKET:?")
    assert api["WORLD_OBJECT_STORE_CA_FILE"] == "${OBJECT_STORE_CA_FILE:+/run/secrets/object-store-ca}"
    assert SERVICES["runtime-worker"]["environment"]["DATABASE_URL"] == api["DATABASE_URL"]
    assert SERVICES["migrate"]["environment"]["DATABASE_URL"].startswith("${POSTGRES_MIGRATION_URL:?")
    control = SERVICES["control"]
    assert control["entrypoint"] == ["world-control"]
    assert control["environment"]["MIGRATION_DATABASE_URL"].startswith("${POSTGRES_MIGRATION_URL:?")
    assert "DATABASE_URL" not in control["environment"]
    grants = SERVICES["db-grants"]["environment"]
    assert grants["POSTGRES_MIGRATION_URL"].startswith("${POSTGRES_MIGRATION_URL:?")
    assert "POSTGRES_ADMIN_URL" not in grants and "POSTGRES_BACKUP_URL" not in grants
    for name in ("db-fingerprint", "db-backup"):
        assert set(SERVICES[name]["environment"]) & {"POSTGRES_APP_URL", "POSTGRES_MIGRATION_URL"} == set()
    inventory = SERVICES["object-inventory"]
    assert not any(name.startswith("POSTGRES_") for name in inventory["environment"])
    assert inventory["environment"]["WORLD_OBJECT_STORE_ACCESS_KEY_FILE"] == "/run/secrets/object-store-backup-access-key"
    assert COMPOSE_TEXT.count("兼容层 v1") >= 6
    # 只有预检同时拿三个连接串；常驻服务只拿应用身份。
    for name in RESIDENT:
        assert {"POSTGRES_MIGRATION_URL", "POSTGRES_BACKUP_URL"} & set(SERVICES[name]["environment"]) == set()


def test_object_store_credentials_are_files_and_both_ca_files_are_optional():
    api = SERVICES["runtime-api"]["environment"]
    assert api["WORLD_OBJECT_STORE_ACCESS_KEY_FILE"] == "/run/secrets/object-store-access-key"
    assert api["WORLD_OBJECT_STORE_SECRET_KEY_FILE"] == "/run/secrets/object-store-secret-key"
    assert "WORLD_OBJECT_STORE_ACCESS_KEY" not in api and "WORLD_OBJECT_STORE_SECRET_KEY" not in api
    secrets = COMPOSE["secrets"]
    assert secrets["object-store-access-key"]["file"] == "./secrets/object-store-access-key"
    assert secrets["object-store-ca"]["file"] == "${OBJECT_STORE_CA_FILE:-/dev/null}"
    assert secrets["postgres-ca"]["file"] == "${POSTGRES_CA_FILE:-/dev/null}"


TRACED = ("runtime-api", "world-mcp")
# 每个服务各自的 Langfuse 钥匙（O3a，11/19 本人定）：变量前缀，私钥在 compose 里的 secret 名。
OWN_KEY = {"runtime-api": ("RUNTIME_API", "runtime-api-langfuse-secret-key"),
           "world-mcp": ("WORLD_MCP", "world-mcp-langfuse-secret-key")}


def test_tracing_is_off_by_default_and_its_secret_key_is_an_optional_file():
    mcp = SERVICES["world-mcp"]["environment"]
    assert mcp["WORLD_MCP_TRACING"] == "${WORLD_MCP_TRACING:-}" and ENV["WORLD_MCP_TRACING"] == ""
    assert ENV["LANGFUSE_BASE_URL"] == "http://192.0.2.65:3000" and ENV["LANGFUSE_SECRET_KEY_FILE"] == ""
    # runtime-api 也追踪（A23）：自己的开关，默认关；地址、环境名和 world-mcp 是同一套。Worker 不拿任何配置。
    api = SERVICES["runtime-api"]["environment"]
    assert api["WORLD_RUNTIME_API_TRACING"] == "${RUNTIME_API_TRACING:-}" and ENV["RUNTIME_API_TRACING"] == ""
    assert api["WORLD_RUNTIME_API_TRACING_CALLERS"] == "${RUNTIME_API_TRACING_CALLERS:-}"
    assert ENV["RUNTIME_API_TRACING_CALLERS"] == ""
    assert api["WORLD_RUNTIME_API_TRACING_READ_SAMPLE_RATE"] == "${RUNTIME_API_TRACING_READ_SAMPLE_RATE:-}"
    assert ENV["RUNTIME_API_TRACING_READ_SAMPLE_RATE"] == ""  # 空着是程序里的默认 0.02
    for name in TRACED:
        environment = SERVICES[name]["environment"]
        assert environment["WORLD_LANGFUSE_BASE_URL"] == "${LANGFUSE_BASE_URL:-}"
        assert environment["WORLD_LANGFUSE_ENVIRONMENT"] == "${LANGFUSE_ENVIRONMENT:-}"
        # 私钥只走 secret 文件：环境里只有容器内的路径，没有私钥本身
        assert environment["WORLD_LANGFUSE_SECRET_KEY_FILE"] == "/run/secrets/langfuse-secret-key"
        assert not [key for key in environment if "SECRET_KEY" in key and not key.endswith("_FILE")]
    assert not [key for key in SERVICES["runtime-worker"]["environment"] if "LANGFUSE" in key or "TRACING" in key]
    assert not [item for item in SERVICES["runtime-worker"]["secrets"] if "langfuse" in str(item)]


def test_each_traced_service_has_its_own_optional_langfuse_key_that_falls_back_to_the_shared_one():
    for name, (prefix, secret) in OWN_KEY.items():
        environment = SERVICES[name]["environment"]
        assert environment["WORLD_LANGFUSE_PUBLIC_KEY"] == \
            f"${{{prefix}_LANGFUSE_PUBLIC_KEY:-${{LANGFUSE_PUBLIC_KEY:-}}}}"
        # 挂到容器里还是原来的路径，程序不用改
        assert {"source": secret, "target": "langfuse-secret-key"} in SERVICES[name]["secrets"]
        assert COMPOSE["secrets"][secret]["file"] == \
            f"${{{prefix}_LANGFUSE_SECRET_KEY_FILE:-${{LANGFUSE_SECRET_KEY_FILE:-/dev/null}}}}"
        assert ENV[f"{prefix}_LANGFUSE_PUBLIC_KEY"] == "" and ENV[f"{prefix}_LANGFUSE_SECRET_KEY_FILE"] == ""
        # 别的服务不挂这个私钥
        assert [other for other, service in SERVICES.items()
                if secret in [item if isinstance(item, str) else item["source"]
                              for item in service.get("secrets", [])]] == [name]
    # 共用的那个 secret 不再有人挂，删掉了
    assert "langfuse-secret-key" not in COMPOSE["secrets"]
    release_env = dict(line.split("=", 1) for line in (RELEASE / "external.env.example").read_text(encoding="utf-8")
                       .splitlines() if line and not line.startswith("#"))
    for prefix, _ in OWN_KEY.values():
        assert release_env[f"{prefix}_LANGFUSE_PUBLIC_KEY"] == ""
        assert release_env[f"{prefix}_LANGFUSE_SECRET_KEY_FILE"] == ""


def test_feishu_login_is_off_by_default_only_runtime_api_gets_it_and_its_secret_is_an_optional_file():
    api = SERVICES["runtime-api"]["environment"]
    assert api["WORLD_FEISHU_APP_ID"] == "${FEISHU_APP_ID:-}" and ENV["FEISHU_APP_ID"] == ""
    assert api["WORLD_FEISHU_TENANT_KEY"] == "${FEISHU_TENANT_KEY:-}" and ENV["FEISHU_TENANT_KEY"] == ""
    assert api["WORLD_FEISHU_APP_SECRET_FILE"] == "${FEISHU_APP_SECRET_FILE:+/run/secrets/feishu-app-secret}"
    assert ENV["FEISHU_APP_SECRET_FILE"] == "" and "WORLD_FEISHU_APP_SECRET" not in api
    assert "feishu-app-secret" in SERVICES["runtime-api"]["secrets"]
    assert COMPOSE["secrets"]["feishu-app-secret"]["file"] == "${FEISHU_APP_SECRET_FILE:-/dev/null}"
    assert [name for name in SERVICES if name != "runtime-api"
            and ("feishu-app-secret" in SERVICES[name].get("secrets", [])
                 or any("FEISHU" in key for key in SERVICES[name].get("environment") or {}))] == []


def _env_file(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines()
                if line and not line.startswith("#"))


@pytest.mark.parametrize("compose_file, env_files", [
    ("compose.yaml", (RELEASE / ".env.example",)),
    ("compose.external.yaml", (ENV_EXAMPLE, RELEASE / "external.env.example")),
])
def test_google_and_microsoft_login_are_off_by_default_and_only_for_runtime_api(compose_file, env_files):
    """ADR-0032：自带库与外接版两份 compose，和它们的 .env 样例。"""
    compose = yaml.safe_load((RELEASE / compose_file).read_text(encoding="utf-8"))
    services = compose["services"]
    api = services["runtime-api"]["environment"]
    for name, secret in (("GOOGLE", "google-client-secret"), ("MICROSOFT", "microsoft-client-secret")):
        assert api[f"WORLD_{name}_CLIENT_ID"] == f"${{{name}_CLIENT_ID:-}}"
        assert api[f"WORLD_{name}_CLIENT_SECRET_FILE"] == f"${{{name}_CLIENT_SECRET_FILE:+/run/secrets/{secret}}}"
        assert f"WORLD_{name}_CLIENT_SECRET" not in api
        assert secret in services["runtime-api"]["secrets"]
        assert compose["secrets"][secret]["file"] == f"${{{name}_CLIENT_SECRET_FILE:-/dev/null}}"
        assert [service for service, spec in services.items() if service != "runtime-api"
                and (secret in spec.get("secrets", []) or any(name in key for key in spec.get("environment") or {}))] == []
        for env_file in env_files:
            env = _env_file(env_file)
            assert env[f"{name}_CLIENT_ID"] == "" and env[f"{name}_CLIENT_SECRET_FILE"] == "", env_file


def test_the_env_example_gives_every_variable_and_only_standard_names():
    used = set(re.findall(r"(?<!\$)\$\{([A-Z_]+)(?::?[-?+][^}]*)?\}", COMPOSE_TEXT))
    assert used <= set(ENV), sorted(used - set(ENV))
    assert [name for name in ENV if LEGACY.match(name)] == []
    assert ENV["COMPOSE_PROJECT_NAME"] == "world-ontology-prod"
    assert ENV["POSTGRES_EXPECTED_HOST"] == "192.0.2.64"
    assert ENV["POSTGRES_EXPECTED_DB"] == "world_ontology_prod"
    assert {ENV[f"POSTGRES_EXPECTED_ROLE_{kind}"] for kind in ("APP", "MIGRATION", "BACKUP")} == {
        "world_ontology_prod_app", "world_ontology_prod_migration", "world_ontology_prod_backup"}
    assert ENV["OBJECT_STORE_BUCKET"] == "world-ontology-prod-evidence"
    for kind in ("APP", "MIGRATION", "BACKUP"):
        role = ENV[f"POSTGRES_EXPECTED_ROLE_{kind}"]
        assert ENV[f"POSTGRES_{kind}_URL"].startswith(f"postgresql://{role}:CHANGE_ME_")
        assert ENV[f"POSTGRES_{kind}_URL"].endswith("@192.0.2.64:5432/world_ontology_prod")
    # 数据里的标识跟着库走，不随项目改名。
    assert (ENV["MEMORY_TENANT"], ENV["MEMORY_ORG"], ENV["RUNTIME_WORKER_ID"]) == ("example", "world-02", "world02-worker-1")


def test_the_env_example_urls_pass_the_preflight_shape_once_passwords_are_filled():
    import importlib.util

    spec = importlib.util.spec_from_file_location("release_db_admin_shape", RELEASE / "db_admin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for kind in ("app", "migration", "backup"):
        url = ENV[f"POSTGRES_{kind.upper()}_URL"].replace(f"CHANGE_ME_{kind.upper()}_PASSWORD", "Synthetic123")
        expected = {"host": ENV["POSTGRES_EXPECTED_HOST"], "port": ENV["POSTGRES_EXPECTED_PORT"],
                    "dbname": ENV["POSTGRES_EXPECTED_DB"], "user": ENV[f"POSTGRES_EXPECTED_ROLE_{kind.upper()}"]}
        assert module.url_problems(kind, url, expected) == []
        assert module.url_problems(kind, ENV[f"POSTGRES_{kind.upper()}_URL"], expected) == [f"{kind}_url_placeholder"]


def test_world_mcp_runs_the_api_image_under_its_own_name():
    # 本人 11/16 定：同一个镜像再打一个 world-ontology/mcp 的标签，只有 world-mcp 用；.env 没这一行就用 API 那一行
    assert SERVICES["world-mcp"]["image"] == "${WORLD_MCP_IMAGE:-${RUNTIME_API_IMAGE}}"
    others = {name: service["image"] for name, service in SERVICES.items() if name != "world-mcp"}
    assert set(others.values()) == {"${RUNTIME_API_IMAGE}", "${RUNTIME_WORKER_IMAGE}"}
    assert others["runtime-worker"] == "${RUNTIME_WORKER_IMAGE}"
    assert ENV["WORLD_MCP_IMAGE"] == "world-ontology/mcp:v__VERSION__-amd64@sha256:__RUNTIME_IMAGE_ID__"


def test_the_self_hosted_compose_is_untouched_by_the_external_variant():
    old = yaml.safe_load((RELEASE / "compose.yaml").read_text(encoding="utf-8"))
    assert {"postgres", "minio", "minio-init", "db-admin", "migrate"} <= set(old["services"])
    assert old["networks"]["data-internal"] == {"internal": True}


RUNTIME_ID, WORKER_ID, VERSION = "a" * 64, "b" * 64, "0.12.2"
SHOWN = {"runtime": f"world-ontology/runtime:v{VERSION}-amd64@sha256:{RUNTIME_ID}",
         "worker": f"world-ontology/worker:v{VERSION}-amd64@sha256:{WORKER_ID}",
         "mcp": f"world-ontology/mcp:v{VERSION}-amd64@sha256:{RUNTIME_ID}"}


def filled_example() -> str:
    """样例 .env 的镜像占位换成版本号与镜像 id。"""
    return ENV_EXAMPLE.read_text(encoding="utf-8").replace("__VERSION__", VERSION).replace(
        "__RUNTIME_IMAGE_ID__", RUNTIME_ID).replace("__WORKER_IMAGE_ID__", WORKER_ID)


def test_the_example_image_lines_are_what_the_swap_kit_writes_and_accepts(tmp_path):
    # 11/17 本人定：样例三行与 h6 写的同一种写法 <仓库>:v<版本>-amd64@sha256:<镜像 id>，照样例手填 h1、h6 也认
    refs = _load("image_refs", ROOT / "deploy" / "world-02" / "external-swap" / "image_refs.py")
    env = tmp_path / ".env"
    env.write_text(filled_example(), encoding="utf-8")
    assert refs.env_problems(str(env), SHOWN) == []


def render(tmp_path: Path, drop: tuple[str, ...] = (), values: dict[str, str] | None = None) -> dict:
    """在临时固定目录里用样例 .env（占位换成镜像 id；drop 里的键整行删掉，values 里的键改成给的值）渲染 compose。"""
    for name in ("db_admin.py", "db_backup.sh"):
        shutil.copy2(RELEASE / name, tmp_path / name)
    shutil.copy2(RELEASE / "compose.external.yaml", tmp_path / "compose.yaml")
    values = values or {}
    lines = []
    for line in filled_example().splitlines(keepends=True):
        key = line.split("=", 1)[0]
        if key in drop:
            continue
        lines.append(f"{key}={values[key]}\n" if key in values and not line.startswith("#") else line)
    assert not set(values) - {line.split("=", 1)[0] for line in lines}, "values 里有样例 .env 没有的键"
    (tmp_path / ".env").write_text("".join(lines), encoding="utf-8")
    (tmp_path / "secrets").mkdir(exist_ok=True)
    for name in ("object-store-access-key", "object-store-secret-key"):
        (tmp_path / "secrets" / name).write_text("synthetic", encoding="utf-8")
    result = subprocess.run(
        ["docker", "compose", "--project-directory", str(tmp_path), "-p", "world-ontology-prod",
         "-f", "compose.yaml", "--env-file", ".env", "--profile", "ops", "--profile", "remote-mcp",
         "config", "--format", "json"],
        cwd=tmp_path, capture_output=True, text=True, check=False)
    if result.returncode and "is not a docker command" in result.stderr:
        pytest.skip("没有 docker compose 插件")
    assert result.returncode == 0, result.stderr[-500:]
    return yaml.safe_load(result.stdout)


@pytest.mark.skipif(shutil.which("docker") is None, reason="没有 docker")
def test_docker_compose_renders_it_with_the_example_env(tmp_path):
    rendered = render(tmp_path)
    assert rendered["name"] == "world-ontology-prod"
    assert set(rendered["services"]) == RESIDENT | ONE_SHOT
    api = rendered["services"]["runtime-api"]
    assert api["environment"]["WORLD_OBJECT_STORE_CA_FILE"] == ""
    assert api["environment"]["DATABASE_EXPECTED_USER"] == "world_ontology_prod_app"
    # 新命名的镜像，标签 v<版本>-amd64 给 docker ps 看，内容按 digest 锁定
    assert api["image"] == SHOWN["runtime"]
    assert rendered["services"]["runtime-worker"]["image"] == SHOWN["worker"]
    assert rendered["services"]["world-mcp"]["image"] == SHOWN["mcp"]
    assert {rendered["services"][name]["image"] for name in ONE_SHOT} == {api["image"]}


@pytest.mark.skipif(shutil.which("docker") is None, reason="没有 docker")
def test_an_env_without_the_world_mcp_line_still_starts_world_mcp_on_the_api_image(tmp_path):
    # 回退拷回的旧 .env、离线包的老用户：没有 WORLD_MCP_IMAGE 照旧能起
    rendered = render(tmp_path, drop=("WORLD_MCP_IMAGE",))
    assert rendered["services"]["world-mcp"]["image"] == rendered["services"]["runtime-api"]["image"] == \
        SHOWN["runtime"]


def langfuse_view(rendered: dict, tmp_path: Path) -> dict[str, tuple[str, str, str]]:
    """两个追踪服务最终拿到的：(公钥, 容器里的私钥路径, 那个路径上挂的主机文件，相对固定目录)。"""
    view = {}
    for name in TRACED:
        service = rendered["services"][name]
        # 短写法的 secret 挂在 /run/secrets/<名字>，长写法的 target 没写全路径时也在那下面
        mounted = {str(Path("/run/secrets") / item.get("target", item["source"])):
                   rendered["secrets"][item["source"]]["file"] for item in service["secrets"]}
        path = service["environment"]["WORLD_LANGFUSE_SECRET_KEY_FILE"]
        source = mounted[path]
        view[name] = (service["environment"]["WORLD_LANGFUSE_PUBLIC_KEY"], path,
                      source if source == "/dev/null" else str(Path(source).relative_to(tmp_path)))
    return view


def synthetic_keys(tmp_path: Path, *names: str) -> None:
    (tmp_path / "secrets").mkdir(exist_ok=True)
    for name in names:
        (tmp_path / "secrets" / name).write_text(f"sk-lf-synthetic-{name}", encoding="utf-8")


def no_secret_in(rendered: dict, tmp_path: Path) -> None:
    """私钥只走 secret 文件：渲染结果里（环境、命令、所有服务）找不到任何私钥的内容。"""
    text = json.dumps(rendered, ensure_ascii=False)
    for path in (tmp_path / "secrets").glob("*langfuse*"):
        assert path.read_text(encoding="utf-8") not in text


SHARED = {"LANGFUSE_PUBLIC_KEY": "pk-lf-shared", "LANGFUSE_SECRET_KEY_FILE": "./secrets/langfuse-secret-key"}


@pytest.mark.skipif(shutil.which("docker") is None, reason="没有 docker")
def test_a_shared_only_env_gives_both_services_the_shared_key_at_the_old_path(tmp_path):
    # 现在 app-host-1 的 .env 就是这样：新变量没有。两个服务拿到的和改之前一样：共用公钥，共用私钥挂在 /run/secrets/langfuse-secret-key
    synthetic_keys(tmp_path, "langfuse-secret-key")
    rendered = render(tmp_path, values=SHARED)
    shared = ("pk-lf-shared", "/run/secrets/langfuse-secret-key", "secrets/langfuse-secret-key")
    assert langfuse_view(rendered, tmp_path) == {"runtime-api": shared, "world-mcp": shared}
    no_secret_in(rendered, tmp_path)


@pytest.mark.skipif(shutil.which("docker") is None, reason="没有 docker")
def test_an_env_without_the_new_lines_renders_like_one_with_them_empty(tmp_path):
    # 回退拷回的旧 .env、离线包的老用户：四行新变量整行没有，也和空着一样退回共用的
    synthetic_keys(tmp_path, "langfuse-secret-key")
    with_empty = langfuse_view(render(tmp_path, values=SHARED), tmp_path)
    new_lines = tuple(f"{prefix}_LANGFUSE_{kind}" for prefix, _ in OWN_KEY.values()
                      for kind in ("PUBLIC_KEY", "SECRET_KEY_FILE"))
    assert langfuse_view(render(tmp_path, drop=new_lines, values=SHARED), tmp_path) == with_empty


@pytest.mark.skipif(shutil.which("docker") is None, reason="没有 docker")
def test_with_nothing_configured_both_services_get_no_public_key_and_an_empty_file(tmp_path):
    rendered = render(tmp_path)
    nothing = ("", "/run/secrets/langfuse-secret-key", "/dev/null")
    assert langfuse_view(rendered, tmp_path) == {"runtime-api": nothing, "world-mcp": nothing}


@pytest.mark.skipif(shutil.which("docker") is None, reason="没有 docker")
def test_each_service_gets_its_own_key_when_given_and_the_shared_one_is_ignored(tmp_path):
    synthetic_keys(tmp_path, "langfuse-secret-key", "runtime-api-langfuse-secret-key", "world-mcp-langfuse-secret-key")
    rendered = render(tmp_path, values={
        **SHARED,
        "RUNTIME_API_LANGFUSE_PUBLIC_KEY": "pk-lf-runtime-api",
        "RUNTIME_API_LANGFUSE_SECRET_KEY_FILE": "./secrets/runtime-api-langfuse-secret-key",
        "WORLD_MCP_LANGFUSE_PUBLIC_KEY": "pk-lf-world-mcp",
        "WORLD_MCP_LANGFUSE_SECRET_KEY_FILE": "./secrets/world-mcp-langfuse-secret-key"})
    assert langfuse_view(rendered, tmp_path) == {
        "runtime-api": ("pk-lf-runtime-api", "/run/secrets/langfuse-secret-key",
                        "secrets/runtime-api-langfuse-secret-key"),
        "world-mcp": ("pk-lf-world-mcp", "/run/secrets/langfuse-secret-key", "secrets/world-mcp-langfuse-secret-key")}
    no_secret_in(rendered, tmp_path)
    # 共用的私钥文件哪个服务都不挂
    assert [secret for secret in rendered["secrets"].values()
            if secret["file"] == str(tmp_path / "secrets" / "langfuse-secret-key")] == []


@pytest.mark.skipif(shutil.which("docker") is None, reason="没有 docker")
def test_a_service_without_its_own_key_keeps_the_shared_one_while_the_other_switches(tmp_path):
    # 换版时可以一个一个切：只给了 runtime-api 的，world-mcp 照旧用共用的；不共用的那个服务不需要共用变量
    synthetic_keys(tmp_path, "langfuse-secret-key", "runtime-api-langfuse-secret-key", "world-mcp-langfuse-secret-key")
    view = langfuse_view(render(tmp_path, values={
        **SHARED,
        "RUNTIME_API_LANGFUSE_PUBLIC_KEY": "pk-lf-runtime-api",
        "RUNTIME_API_LANGFUSE_SECRET_KEY_FILE": "./secrets/runtime-api-langfuse-secret-key"}), tmp_path)
    assert view == {"runtime-api": ("pk-lf-runtime-api", "/run/secrets/langfuse-secret-key",
                                    "secrets/runtime-api-langfuse-secret-key"),
                    "world-mcp": ("pk-lf-shared", "/run/secrets/langfuse-secret-key", "secrets/langfuse-secret-key")}
    (tmp_path / "compose.yaml").unlink()
    view = langfuse_view(render(tmp_path, values={
        "WORLD_MCP_LANGFUSE_PUBLIC_KEY": "pk-lf-world-mcp",
        "WORLD_MCP_LANGFUSE_SECRET_KEY_FILE": "./secrets/world-mcp-langfuse-secret-key"}), tmp_path)
    assert view == {"runtime-api": ("", "/run/secrets/langfuse-secret-key", "/dev/null"),
                    "world-mcp": ("pk-lf-world-mcp", "/run/secrets/langfuse-secret-key",
                                  "secrets/world-mcp-langfuse-secret-key")}


def _load(name: str, path: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_passwords_are_filled_into_the_env_from_files_without_touching_anything_else(tmp_path):
    filler = _load("fill_env_passwords", RELEASE / "fill_env_passwords.py")
    (tmp_path / "secrets").mkdir()
    example = ENV_EXAMPLE.read_text(encoding="utf-8")
    (tmp_path / ".env").write_text(example, encoding="utf-8")
    for kind in ("app", "migration", "backup"):
        (tmp_path / "secrets" / f"postgres-{kind}.password").write_text(f"Synthetic{kind}123\n", encoding="utf-8")
    assert filler.fill(tmp_path) == ["app", "migration", "backup"]
    filled = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "CHANGE_ME_APP_PASSWORD" not in filled and "Syntheticbackup123@192.0.2.64" in filled
    assert filled.replace("Syntheticapp123", "CHANGE_ME_APP_PASSWORD").replace(
        "Syntheticmigration123", "CHANGE_ME_MIGRATION_PASSWORD").replace(
        "Syntheticbackup123", "CHANGE_ME_BACKUP_PASSWORD") == example
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600
    assert filler.fill(tmp_path) == []


def test_a_password_that_is_not_alphanumeric_leaves_the_env_untouched(tmp_path):
    filler = _load("fill_env_passwords_bad", RELEASE / "fill_env_passwords.py")
    (tmp_path / "secrets").mkdir()
    (tmp_path / ".env").write_text(ENV_EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "secrets" / "postgres-app.password").write_text("Fine123", encoding="utf-8")
    (tmp_path / "secrets" / "postgres-migration.password").write_text("has/slash", encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        filler.fill(tmp_path)
    assert "has/slash" not in str(stopped.value)
    assert (tmp_path / ".env").read_text(encoding="utf-8") == ENV_EXAMPLE.read_text(encoding="utf-8")


def test_vector_versions_compare_numerically():
    admin = _load("release_db_admin_versions", RELEASE / "db_admin.py")
    assert admin._version_key("0.8.6") > admin._version_key("0.7.0") > admin._version_key("0.6.2")
    assert admin._version_key("0.10.0") > admin._version_key("0.7")


def test_only_runtime_api_writes_its_structured_log_to_a_volume_that_outlives_the_container():
    api = SERVICES["runtime-api"]
    assert api["environment"]["WORLD_RUNTIME_LOG_DIR"] == "/var/log/world-runtime"
    assert api["volumes"] == ["runtime-api-logs:/var/log/world-runtime"]
    assert all("WORLD_RUNTIME_LOG_DIR" not in (SERVICES[name].get("environment") or {})
               for name in SERVICES if name != "runtime-api")


def test_runtime_api_trusts_only_the_proxies_named_in_the_env_for_the_client_address():
    """登录、领取邀请码与飞书登录按来源限流，来源取 ASGI 的 client。宿主机 nginx 经 Docker 发布端口进来时，容器看到的
    对端是 compose 网络的网关（app-host-1 上 172.31.0.1），不是 127.0.0.1；只信 127.0.0.1 就不看 nginx 给的 X-Forwarded-For，
    所有人共用一个限流桶（ADR-0023「接受的风险」）。信任哪些代理由 .env 给，默认仍只信 127.0.0.1。"""
    api = SERVICES["runtime-api"]["environment"]
    assert api["FORWARDED_ALLOW_IPS"] == "${RUNTIME_FORWARDED_ALLOW_IPS:-127.0.0.1}"
    assert ENV["RUNTIME_FORWARDED_ALLOW_IPS"] == "172.31.0.1"
    release_env = dict(line.split("=", 1) for line in (RELEASE / "external.env.example").read_text(encoding="utf-8")
                       .splitlines() if line and not line.startswith("#"))
    assert release_env["RUNTIME_FORWARDED_ALLOW_IPS"] == ""
    assert not [name for name in SERVICES if name != "runtime-api"
                and "FORWARDED_ALLOW_IPS" in (SERVICES[name].get("environment") or {})]
    # runtime-api 用镜像的启动命令；在这里另写 command 并带上 --forwarded-allow-ips，又会盖过上面的环境变量。
    assert "command" not in SERVICES["runtime-api"] and "entrypoint" not in SERVICES["runtime-api"]


def test_the_image_leaves_the_trusted_proxies_to_the_environment():
    """镜像的启动命令只开 --proxy-headers，不写死 --forwarded-allow-ips：写死了命令行参数会盖过 FORWARDED_ALLOW_IPS。
    不给这个环境变量时 uvicorn 默认只信 127.0.0.1，和改之前一样。"""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmd = [line for line in dockerfile.splitlines() if line.startswith("CMD ") and "uvicorn" in line]
    assert len(cmd) == 1 and "--proxy-headers" in cmd[0] and "--forwarded-allow-ips" not in cmd[0]


def test_uvicorn_reads_the_trusted_proxies_from_the_environment_only_without_the_flag(monkeypatch):
    """改法的前提：没给 --forwarded-allow-ips 时 uvicorn 读 FORWARDED_ALLOW_IPS，给了就以参数为准。升级 uvicorn 改了
    这条，这里先报。"""
    from uvicorn.config import Config

    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "172.31.0.1")
    assert Config(app="memory_service_app.main:app").forwarded_allow_ips == "172.31.0.1"
    assert Config(app="memory_service_app.main:app", forwarded_allow_ips="127.0.0.1").forwarded_allow_ips == "127.0.0.1"
    monkeypatch.delenv("FORWARDED_ALLOW_IPS")
    assert Config(app="memory_service_app.main:app").forwarded_allow_ips == "127.0.0.1"


def test_with_the_gateway_trusted_the_client_is_the_address_nginx_appended():
    """nginx 用 $proxy_add_x_forwarded_for 追加它看到的对端；调用方自己塞的 X-Forwarded-For 排在前面，不被采信。
    对端不是信任的代理时，X-Forwarded-For 整个不看。走一遍 uvicorn 的 ProxyHeadersMiddleware，看应用拿到的 client。"""
    import asyncio

    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    def client_seen(peer: str, forwarded_for: bytes) -> str:
        seen = {}

        async def app(scope, receive, send):
            seen["client"] = scope["client"][0]

        scope = {"type": "http", "scheme": "http", "client": (peer, 33438), "server": ("172.31.0.3", 8010),
                 "headers": [(b"x-forwarded-for", forwarded_for)]}
        asyncio.run(ProxyHeadersMiddleware(app, trusted_hosts="172.31.0.1")(scope, None, None))
        return seen["client"]

    assert client_seen("172.31.0.1", b"198.51.100.7, 203.0.113.9") == "203.0.113.9"
    assert client_seen("172.31.0.5", b"198.51.100.7, 203.0.113.9") == "172.31.0.5"
