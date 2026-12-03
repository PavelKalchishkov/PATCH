"""Run the stage-seven acceptance and recovery exercise with Docker Compose."""
import json
import os
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]


def main():
    prefix = "patch-accept-" + secrets.token_hex(8)
    source, target = prefix + "-source", prefix + "-restore"
    env = {**os.environ, "PATCH_OWNER_PASSWORD": secrets.token_hex(24), "PATCH_APP_PASSWORD": secrets.token_hex(24)}

    def run(*args, **kwargs):
        return subprocess.run(["docker", *args], cwd=ROOT, env=env, check=True, **kwargs)

    def compose(project, *args, **kwargs):
        return run("compose", "-p", project, *args, **kwargs)

    def manage(project, service, *args, db=None, **kwargs):
        options = ["-e", "DB_NAME=" + db] if db else []
        return compose(project, "run", "--rm", "-T", "--no-deps", *options, service, "python", "manage.py", *args,
                       **kwargs)

    def demo(project, name, db=None):
        code = f"import runpy; runpy.run_path('scripts/acceptance_demo.py')['{name}']()"
        result = manage(project, "web", "shell", "--no-imports", "-c", code, db=db, stdout=subprocess.PIPE)
        return result.stdout.decode().strip()

    def volume_tar(project, mode, stream):
        # GNU tar preserves the extended attributes used by VersityGW's POSIX backend.
        readonly = ":ro" if mode == "save" else ""
        command = ["--xattrs", "--xattrs-include=*", "-C", "/objects"]
        if mode == "save":
            command += ["-cpf", "-", "."]
        else:
            command += ["-xpf", "-"]
        run("run", "--rm", "-i", "-v", project + "_objects:/objects" + readonly,
            "--entrypoint", "tar", "postgis/postgis:18-3.6", *command,
            **({"stdout": stream} if mode == "save" else {"stdin": stream}))

    try:
        compose(source, "build", "migrate")
        compose(source, "up", "-d", "--wait", "db", "storage")
        manage(source, "storage-bucket", "init_photo_bucket")
        manage(source, "migrate", "migrate", "--noinput")
        for seed in ("seed_patch", "seed_geography", "import_prices"):
            manage(source, "migrate", seed)
        manage(source, "migrate", "test", "--noinput")
        print(demo(source, "demonstrate"), flush=True)
        before = json.loads(demo(source, "snapshot"))
        with TemporaryDirectory(prefix="patch-recovery-") as directory:
            dump = Path(directory) / "database.dump"
            objects = Path(directory) / "objects.tar"
            # No web servers or background writers run in these projects.
            compose(source, "stop", "storage")
            with dump.open("wb") as stream:
                compose(source, "exec", "-T", "db", "pg_dump", "-U", "postgres", "-Fc", "patch", stdout=stream)
            with objects.open("wb") as stream:
                volume_tar(source, "save", stream)
            compose(target, "up", "-d", "--wait", "db")
            compose(target, "exec", "-T", "db", "createdb", "-U", "postgres", "-T", "template0", "patch_recovery")
            with dump.open("rb") as stream:
                compose(target, "exec", "-T", "db", "pg_restore", "-U", "postgres", "--exit-on-error",
                        "--single-transaction", "-d", "patch_recovery", stdin=stream)
            compose(target, "create", "storage")
            with objects.open("rb") as stream:
                volume_tar(target, "restore", stream)
            compose(target, "up", "-d", "--wait", "storage")
            after = json.loads(demo(target, "snapshot", db="patch_recovery"))
            if before != after:
                raise RuntimeError("Restored database or photo content differs from the source")
            manage(target, "migrate", "migrate", "--check", db="patch_recovery")
            manage(target, "migrate", "shell", "-c",
                   "import runpy; runpy.run_path('scripts/acceptance_demo.py')['check_access']()", db="patch_recovery")
            server = compose(target, "run", "--rm", "-d", "--no-deps", "-e", "DB_NAME=patch_recovery", "web",
                             stdout=subprocess.PIPE, text=True).stdout.strip()
            try:
                run("exec", server, "python", "manage.py", "shell", "-c",
                    "import runpy; runpy.run_path('scripts/acceptance_demo.py')['check_restored_site']()")
            finally:
                run("stop", server)
            print(f"Restore verified: {len(after['tables'])} tables and {len(after['photos'])} private photos.")
    finally:
        for project in (target, source):
            compose(project, "down", "-v")


if __name__ == "__main__":
    main()
