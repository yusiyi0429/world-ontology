"""用专用库的私有 env 跑命令：ondb.py <env.json> app|owner <工作树> <命令...>。不打印连接串。
app：DATABASE_URL 是应用角色；owner：DATABASE_URL 换成迁移所有者。PYTHONPATH 是 $ONDB_SRC（默认 <工作树>/src）加工作树，
工作目录是工作树；量基线时把 ONDB_SRC 指向基线提交的 src。"""
import json
import os
import sys

env_file, role, worktree, *command = sys.argv[1:]
values = json.load(open(env_file))
env = dict(os.environ)
env.update({key: value for key, value in values.items() if isinstance(value, str)})
if role == "owner":
    env["DATABASE_URL"] = values["MIGRATION_DATABASE_URL"]
elif role != "app":
    sys.exit("role must be app or owner")
env["PYTHONPATH"] = f"{os.environ.get('ONDB_SRC', worktree + '/src')}:{worktree}"
os.chdir(worktree)
os.execvpe(command[0], command, env)
