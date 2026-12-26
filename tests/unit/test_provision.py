"""The one-shot init that makes a fresh bind mount usable by the unprivileged app.

Chown needs root, which tests do not have, so `os.chown` is stubbed and the calls are
recorded. What matters here is the DECISIONS — whether a key is generated, whether the
recursive pass runs, whether a lost key stops the start — not the syscall.
"""

from __future__ import annotations

import base64
import os
import re
from pathlib import Path

import pytest

from app.core import provision
from app.core.crypto import KEY_LENGTH_BYTES, load_key


@pytest.fixture
def owned(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Records every chown, since a test process cannot make a real one."""
    calls: list[Path] = []

    def _chown(path, uid: int, gid: int, **_: bool) -> None:  # noqa: ANN001
        if (uid, gid) == (os.getuid(), os.getgid()):
            return  # init taking a directory back for the length of its own work
        assert (uid, gid) == (provision.APP_UID, provision.APP_GID)
        calls.append(Path(path))

    monkeypatch.setattr(provision.os, "chown", _chown)
    return calls


def test_the_app_uid_matches_the_image_it_runs_in() -> None:
    """65532 is distroless's `nonroot`, written out in the Dockerfile's USER line. If one
    moves without the other, the app lands on a directory it cannot write."""
    dockerfile = Path(__file__).resolve().parents[2] / "Dockerfile"
    assert f"USER {provision.APP_UID}:{provision.APP_GID}" in dockerfile.read_text()


def test_a_missing_data_dir_is_created_and_handed_over(tmp_path: Path, owned) -> None:
    data = tmp_path / "data"

    assert provision.prepare_data_dir(data) is True
    assert data.is_dir()
    assert data in owned


def test_existing_content_is_handed_over_too(tmp_path: Path, owned) -> None:
    """The first run is not the only root-owned case: a restore that copied files back
    as root leaves the same trap one level down."""
    data = tmp_path / "data"
    (data / "config").mkdir(parents=True)
    (data / "config" / "user.yml").write_text("x", encoding="utf-8")

    provision.prepare_data_dir(data)

    assert {path.name for path in owned} >= {"data", "config", "user.yml"}


@pytest.fixture
def followed(monkeypatch: pytest.MonkeyPatch) -> dict[Path, bool]:
    """Whether each hand-over to the app followed links, by path."""
    calls: dict[Path, bool] = {}

    def _chown(path, uid: int, gid: int, *, follow_symlinks: bool = True) -> None:  # noqa: ANN001
        if uid == provision.APP_UID:
            calls[Path(path)] = follow_symlinks

    monkeypatch.setattr(provision.os, "chown", _chown)
    return calls


def test_a_link_in_the_data_directory_is_not_followed(tmp_path: Path, followed) -> None:
    """Init is root and walks everything under /data. Following a link there handed the app
    whatever the link pointed at, which was never in the data directory."""
    data = tmp_path / "data"
    data.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("not the app's", encoding="utf-8")
    (data / "link").symlink_to(outside)
    (data / "real.yml").write_text("x", encoding="utf-8")

    provision.prepare_data_dir(data)

    assert followed == {data: False, data / "link": False, data / "real.yml": False}


def test_a_key_the_admin_made_a_link_is_still_handed_over(tmp_path: Path, followed) -> None:
    """The one path followed: handing over only the link would leave the key unreadable."""
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "real.key").write_bytes(b"key")
    (secrets / "boxmedia.key").symlink_to(secrets / "real.key")

    provision.prepare_key(secrets / "boxmedia.key", tmp_path / "data")

    assert followed[secrets / "boxmedia.key"] is True
    assert followed[secrets] is False


def test_a_directory_already_owned_by_the_app_is_left_alone(
    tmp_path: Path, owned, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The steady state. A recursive chown every start would grow with the poster cache,
    which is the one directory here that keeps growing."""
    data = tmp_path / "data"
    (data / "cache").mkdir(parents=True)
    # The directory really is owned by this process, so the check runs against a real
    # stat rather than a stub that would also have to fake mkdir's own probing.
    monkeypatch.setattr(provision, "APP_UID", os.getuid())

    assert provision.prepare_data_dir(data) is False
    assert owned == []


def test_the_key_directory_is_handed_over_so_a_rotation_can_create_its_key(
    tmp_path: Path, owned
) -> None:
    """Docker creates a missing mount source as root. Handing over only the key left the
    README's `genkey` next to it failing with PermissionError as uid 65532."""
    key_file = tmp_path / "secrets" / "boxmedia.key"

    provision.prepare_key(key_file, tmp_path / "data")

    assert key_file.parent in owned


def test_the_key_directory_is_held_while_writing_and_handed_over_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Init is root without DAC_OVERRIDE, so it cannot write into a directory it does not
    own. Handing it over first failed every fresh install, and only a real container showed
    that, because a stubbed chown cannot refuse anything. This pins the order that needs."""
    key_file = tmp_path / "secrets" / "boxmedia.key"
    events: list[str] = []
    real_write = provision._write_new_key

    def chown(path, uid: int, gid: int, **_: bool) -> None:  # noqa: ANN001
        if Path(path) == key_file.parent:
            events.append("held" if uid == os.getuid() else "handed-over")

    def write(path: Path) -> None:
        events.append("written")
        real_write(path)

    monkeypatch.setattr(provision.os, "chown", chown)
    monkeypatch.setattr(provision, "_write_new_key", write)
    monkeypatch.setattr(provision, "APP_UID", os.getuid() + 1)

    provision.prepare_key(key_file, tmp_path / "data")

    assert events == ["held", "written", "handed-over"]


def test_the_key_directory_is_handed_back_even_when_the_key_is_lost(
    tmp_path: Path, owned
) -> None:
    key_file = tmp_path / "secrets" / "boxmedia.key"
    (tmp_path / "data" / "config").mkdir(parents=True)
    (tmp_path / "data" / "config" / "user.yml").write_text("x", encoding="utf-8")

    with pytest.raises(SystemExit):
        provision.prepare_key(key_file, tmp_path / "data")

    assert key_file.parent in owned


def test_an_existing_install_gets_its_key_directory_handed_over_too(
    tmp_path: Path, owned
) -> None:
    key_file = tmp_path / "secrets" / "boxmedia.key"
    key_file.parent.mkdir()
    key_file.write_bytes(b"existing")

    provision.prepare_key(key_file, tmp_path / "data")

    assert key_file.parent in owned


def test_a_key_at_the_filesystem_root_does_not_take_the_root_with_it(owned, monkeypatch) -> None:
    key_file = Path("/boxmedia-test-that-is-not-created.key")
    monkeypatch.setattr(provision, "_write_new_key", lambda _: None)

    provision.prepare_key(key_file, Path("/nonexistent-data"))

    assert Path("/") not in owned


def test_a_first_run_gets_a_usable_key(tmp_path: Path, owned) -> None:
    key = tmp_path / "secrets" / "boxmedia.key"

    assert provision.prepare_key(key, tmp_path / "data") is True
    assert len(load_key(key)) == KEY_LENGTH_BYTES  # the app's own loader accepts it
    assert key.stat().st_mode & 0o777 == provision.KEY_MODE
    assert key in owned


def test_a_new_key_is_never_readable_by_anyone_else(
    tmp_path: Path, owned, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It used to be written with the default mode and tightened on the next line. With the
    tightening taken away and nothing masked, the mode it is CREATED with is what is left."""
    monkeypatch.setattr(Path, "chmod", lambda self, mode: None)
    key = tmp_path / "secrets" / "boxmedia.key"
    previous_umask = os.umask(0)
    try:
        assert provision.prepare_key(key, tmp_path / "data") is True
    finally:
        os.umask(previous_umask)

    assert key.stat().st_mode & 0o777 == provision.KEY_MODE
    assert len(load_key(key)) == KEY_LENGTH_BYTES


def test_a_new_key_is_not_written_through_a_link(tmp_path: Path, owned) -> None:
    """A dangling link at the key path reads as "no key", and a plain write followed it."""
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    elsewhere = tmp_path / "elsewhere.txt"
    (secrets / "boxmedia.key").symlink_to(elsewhere)

    with pytest.raises(FileExistsError):
        provision.prepare_key(secrets / "boxmedia.key", tmp_path / "data")

    assert not elsewhere.exists()


def test_an_existing_key_is_never_rewritten(tmp_path: Path, owned) -> None:
    """The bytes are the one thing here nobody can reissue."""
    key = tmp_path / "secrets" / "boxmedia.key"
    key.parent.mkdir(parents=True)
    key.write_bytes(base64.urlsafe_b64encode(b"k" * KEY_LENGTH_BYTES))
    before = key.read_bytes()

    assert provision.prepare_key(key, tmp_path / "data") is False
    assert key.read_bytes() == before


def test_an_existing_key_is_handed_to_the_app_even_so(tmp_path: Path, owned) -> None:
    """Present is not the same as readable, and the app cannot fix it.

    A key generated on the host — a manual setup, a restored backup, a file copied
    between checkouts — belongs to whoever made it, while the app runs as uid 65532
    against a read-only mount. It died on a bare `PermissionError` with none of the
    guidance the missing-key path gives, which is a first `up -d` failing for exactly
    the reason this service exists to prevent. Init is root; it simply fixes it.
    """
    key = tmp_path / "secrets" / "boxmedia.key"
    key.parent.mkdir(parents=True)
    key.write_bytes(base64.urlsafe_b64encode(b"k" * KEY_LENGTH_BYTES))

    assert provision.prepare_key(key, tmp_path / "data") is False
    assert key in owned


@pytest.mark.parametrize("marker", provision.EXISTING_INSTALL_MARKERS)
def test_a_lost_key_stops_the_start_rather_than_making_a_new_one(
    tmp_path: Path, owned, marker: str
) -> None:
    """The failure this exists to prevent: a fresh key against existing data turns
    recoverable ciphertext into permanent noise, silently, on the next start."""
    data = tmp_path / "data"
    (data / marker).parent.mkdir(parents=True, exist_ok=True)
    (data / marker).write_text("x", encoding="utf-8")
    key = tmp_path / "secrets" / "boxmedia.key"

    with pytest.raises(SystemExit) as raised:
        provision.prepare_key(key, data)

    assert "Restore it from your backup" in str(raised.value)
    assert not key.exists(), "a key was written despite the refusal"


def test_the_markers_are_files_an_install_really_writes() -> None:
    """Pinned against the stores that own them, so a renamed file cannot silently turn
    every existing install into a 'first run'."""
    from app.services.apps import APPS_FILENAME
    from app.services.users import USER_FILENAME

    assert f"config/{APPS_FILENAME}" in provision.EXISTING_INSTALL_MARKERS
    assert f"config/{USER_FILENAME}" in provision.EXISTING_INSTALL_MARKERS


def test_a_key_path_docker_turned_into_a_directory_is_cleared(
    tmp_path: Path, owned
) -> None:
    """A file bind-mount whose source does not exist makes Docker create a DIRECTORY of
    that name — which is what the first published compose file did to boxmedia.key."""
    key = tmp_path / "secrets" / "boxmedia.key"
    key.mkdir(parents=True)

    assert provision.prepare_key(key, tmp_path / "data") is True
    assert key.is_file()


def test_a_key_path_naming_a_full_directory_deletes_nothing(tmp_path: Path, owned) -> None:
    """BM_ENCRYPTION_KEY_FILE pointed at the key's FOLDER by mistake. Init runs as root, and
    clearing that directory deleted the only copy of the key before reporting it missing."""
    folder = tmp_path / "secrets" / "keys"
    folder.mkdir(parents=True)
    (folder / "boxmedia.key").write_text("the-only-copy\n")
    data = tmp_path / "data"
    (data / "config").mkdir(parents=True)
    (data / "config" / "user.yml").write_text("username: admin\n")

    with pytest.raises(SystemExit, match="not empty"):
        provision.prepare_key(folder, data)

    assert (folder / "boxmedia.key").read_text() == "the-only-copy\n"


# --- what the app says when nothing prepared its data directory ---


def test_an_unwritable_data_dir_explains_itself_instead_of_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported failure, twice: a forty-line traceback ending in `os.mkdir` that
    names pathlib and blames nothing. It must name the directory, both uids, and the
    two things that actually cause it."""
    from app.core.config import Settings

    data = tmp_path / "data"
    data.mkdir()
    data.chmod(0o500)  # readable, not writable — what a root-owned mount looks like
    settings = Settings(
        _env_file=None, session_secret="s" * 40,
        encryption_key_file=tmp_path / "k.key", data_dir=data,
    )

    with pytest.raises(SystemExit) as raised:
        settings.ensure_data_dirs()

    message = str(raised.value)
    assert str(data) in message
    assert str(provision.APP_UID) in message
    assert "init" in message                    # the compose service that prepares it
    assert "BM_DATA_PATH" in message            # the desync cause
    assert "chown" in message                   # the manual escape hatch
    assert "Traceback" not in message


def _compose() -> dict:
    """The published compose file, with YAML anchors expanded — which the parser does
    natively, so this needs no Docker and runs anywhere the suite does. The `${VAR}`
    strings stay unexpanded, which is exactly right: two services agree when they name
    the same variable, whatever it resolves to on a given host."""
    import yaml

    path = Path(__file__).resolve().parents[2] / "docker-compose.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _mount(service: dict, target: str) -> str:
    return next(entry for entry in service["volumes"] if entry.endswith(f":{target}"))


def test_the_compose_services_cannot_be_pointed_at_different_directories() -> None:
    """init preparing one path while the app mounts another fails IDENTICALLY to an
    unprepared install — a footgun this file's own fix introduced. However the YAML is
    written, both services must name the same data directory."""
    services = _compose()["services"]

    assert _mount(services["init"], "/data") == _mount(services["boxmedia"], "/data")
    # And no bare host path, which is how they drifted apart in the first place.
    assert "./data:/data" not in _mount(services["boxmedia"], "/data")


def test_both_services_run_the_same_build() -> None:
    """Two image references meant two places to bump by hand every release. An app
    running against an init from another version is a failure nobody would look for."""
    services = _compose()["services"]

    assert services["init"]["image"] == services["boxmedia"]["image"]


def test_only_the_init_may_write_the_key() -> None:
    """The key is created once and never touched again. Read-only on the app is what
    stops a compromised app rewriting the thing that decrypts its own backups."""
    services = _compose()["services"]

    assert _mount(services["init"], "/secrets").endswith(":/secrets")
    assert _mount(services["boxmedia"], "/secrets:ro").endswith(":ro")


def _dev_compose() -> dict:
    import yaml

    path = Path(__file__).resolve().parents[2] / "docker-compose.dev.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_the_dev_stack_cannot_adopt_the_published_stacks_container() -> None:
    """A container name is GLOBAL to the Docker daemon, not scoped to its compose
    project — so two checkouts whose compose files both say `container_name: boxmedia`
    fight over one container, and the second `up` adopts and recreates the first's.
    That has happened here. The dev stack must therefore share NOTHING nameable with
    the published one: not the container names, not the image tag, not the host port."""
    dev, published = _dev_compose(), _compose()

    dev_names = {s["container_name"] for s in dev["services"].values()}
    published_names = {s["container_name"] for s in published["services"].values()}
    assert not dev_names & published_names

    assert {s["image"] for s in dev["services"].values()}.isdisjoint(
        {s["image"] for s in published["services"].values()}
    )
    assert _host_port(dev) != _host_port(published)


def _host_port(compose: dict) -> str:
    """The published side of the app's port mapping, however the address is written."""
    mapping = compose["services"]["boxmedia"]["ports"][0]
    return mapping.rsplit(":", 2)[-2]


LOOPBACK_BIND = "127.0.0.1"
TRUST_EVERY_PEER = "*"
# Who connects in the proxy-header tests: the reverse proxy as the container sees it, a
# machine on the LAN, and the visitor the proxy is forwarding for.
DOCKER_BRIDGE_GATEWAY = "172.18.0.1"
LAN_PEER = "192.168.1.50"
REAL_CLIENT = "203.0.113.9"
PROXY_PORT = 51000


def _bind_address(compose: dict) -> str:
    """The interface the app's port is published on.

    Everything before the first colon: the mapping is `<interface>:<host>:<container>`,
    and the host part carries a `${VAR:-default}` whose own colon defeats an rsplit. A
    mapping that names no interface yields its port number here, which matches no
    loopback address — so the rule below then demands the narrow default, which is the
    safe direction to fail in.
    """
    return compose["services"]["boxmedia"]["ports"][0].split(":", 1)[0]


def _forwarded_allow_ips_default(compose: dict) -> str:
    """What uvicorn is given when BM_FORWARDED_ALLOW_IPS is unset."""
    setting = compose["services"]["boxmedia"]["environment"]["FORWARDED_ALLOW_IPS"]
    variable, separator, default = setting.partition(":-")
    assert variable in {"${BM_FORWARDED_ALLOW_IPS", "${BM_DEV_FORWARDED_ALLOW_IPS"}, setting
    assert separator, f"no default to fall back on: {setting}"
    return default.rstrip("}")


# What the app was measured at when the ceiling was set: its thread pool stops at 40, and it
# peaked at 22 processes and threads under a sign-in burst.
THREAD_POOL_SIZE = 40


def test_both_stacks_cap_how_many_processes_the_app_may_start() -> None:
    """Without a ceiling, anything running in the container can fork until the host has no
    process ids left. Low enough to stop that, and well clear of what the app really uses."""
    for name, compose in (("published", _compose()), ("dev", _dev_compose())):
        limit = compose["services"]["boxmedia"]["deploy"]["resources"]["limits"].get("pids")
        assert limit is not None, f"{name} stack has no process limit"
        assert THREAD_POOL_SIZE * 2 <= limit <= 1024, f"{name}: {limit}"


def test_no_stack_trusts_every_peer() -> None:
    """`*` makes uvicorn believe the LEFTMOST X-Forwarded-For entry, and the client writes
    that one itself — nginx and most proxies append the real address after whatever
    arrived. That held even on the published stack's loopback bind, where only the proxy
    can connect: the proxy forwards the client's header. A fresh lockout bucket per guess,
    and a forged address in the audit log."""
    # Both files are checked, and they bind differently on purpose.
    assert _bind_address(_compose()) == LOOPBACK_BIND
    assert _bind_address(_dev_compose()) != LOOPBACK_BIND
    for name, compose in (("published", _compose()), ("dev", _dev_compose())):
        assert TRUST_EVERY_PEER not in _forwarded_allow_ips_default(compose).split(","), name


async def _client_seen(trusted: str, peer: str, forwarded_for: str) -> str:
    """The client address uvicorn hands the app, given who connected and what they sent."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    seen: dict[str, tuple[str, int]] = {}

    async def app(scope, receive, send) -> None:  # noqa: ANN001
        seen["client"] = scope["client"]

    scope = {
        "type": "http", "scheme": "http", "client": (peer, PROXY_PORT),
        "headers": [(b"x-forwarded-for", forwarded_for.encode())],
    }
    await ProxyHeadersMiddleware(app, trusted_hosts=trusted)(scope, None, None)
    return seen["client"][0]


async def test_the_published_default_believes_only_what_the_proxy_appended() -> None:
    trusted = _forwarded_allow_ips_default(_compose())
    header = f"forged-by-the-client, {REAL_CLIENT}"

    assert await _client_seen(trusted, DOCKER_BRIDGE_GATEWAY, header) == REAL_CLIENT
    # Anything that is not the proxy cannot speak for the client at all.
    assert await _client_seen(trusted, LAN_PEER, header) == LAN_PEER


async def test_the_proxy_itself_is_never_taken_for_the_client() -> None:
    """The failure the old 127.0.0.1 default had: the proxy reaches the container as the
    bridge gateway, and an untrusted gateway keyed every visitor to one bucket."""
    trusted = _forwarded_allow_ips_default(_compose())

    assert await _client_seen(trusted, DOCKER_BRIDGE_GATEWAY, REAL_CLIENT) == REAL_CLIENT


def test_the_reported_policy_matches_the_compose_that_applies_it() -> None:
    """`python -m app.core.config` exists to prove the deployed policy is the intended
    one, so its default mirrors the file that actually hands the value to uvicorn — and
    is pinned equal here, the way every other deliberate mirror in this app is."""
    from app.core.config import DEFAULT_FORWARDED_ALLOW_IPS

    assert DEFAULT_FORWARDED_ALLOW_IPS == _forwarded_allow_ips_default(_compose())


def test_the_dev_services_cannot_be_pointed_at_different_directories() -> None:
    """The same desync the published file is pinned against, on the file the dev stack
    actually runs from — init preparing one path while the app mounts another fails
    identically to an unprepared install."""
    services = _dev_compose()["services"]
    if "init" not in services:
        pytest.skip("this dev stack has no init service to disagree with")

    assert _mount(services["init"], "/data") == _mount(services["boxmedia"], "/data")
    assert "./data:/data" not in _mount(services["boxmedia"], "/data")
    assert _mount(services["init"], "/secrets").endswith(":/secrets")
    assert _mount(services["boxmedia"], "/secrets:ro").endswith(":ro")


# --- the dev stack shares no persisted state with the published one ---

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_VARIABLE = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")
DEV_VARIABLE_PREFIX = "BM_DEV_"
DEV_ENV_FILE = ".env.dev"


def _template(name: str) -> dict[str, str]:
    """A KEY=value env template, as Compose would load it."""
    lines = (REPO_ROOT / name).read_text(encoding="utf-8").splitlines()
    pairs = (line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
    return {key: value for key, value in pairs}


def _render(value: str, env: dict[str, str]) -> str:
    """Compose's `${VAR:-default}`: the default applies when VAR is unset or empty."""
    return COMPOSE_VARIABLE.sub(lambda m: env.get(m[1]) or m[2] or "", value)


def _host_state(compose: dict, env: dict[str, str]) -> dict[str, str]:
    app = compose["services"]["boxmedia"]
    return {
        "data": _render(_mount(app, "/data"), env).split(":")[0],
        "secrets": _render(_mount(app, "/secrets:ro"), env).split(":")[0],
        "port": _render(app["ports"][0], env).rsplit(":", 2)[-2],
    }


@pytest.mark.parametrize(
    "dev_env",
    [
        pytest.param(".env.dev.example", id="with the dev env file passed"),
        pytest.param(".env.example", id="with only a production .env beside it"),
    ],
)
def test_the_two_stacks_render_to_different_data_keys_and_ports(dev_env: str) -> None:
    """The second case is the trap: Compose loads a `.env` beside the file whether asked or
    not, and the template's port and paths used to override every dev default. Sharing them
    means two processes and two schedulers writing one set of flat files."""
    published = _host_state(_compose(), _template(".env.example"))
    dev = _host_state(_dev_compose(), _template(dev_env))

    for what in ("data", "secrets", "port"):
        assert dev[what] != published[what], what


def test_a_production_env_cannot_steer_the_dev_stack() -> None:
    """Whatever production has been configured to, including trusting every proxy peer,
    which on the dev stack's 0.0.0.0 bind would let anyone forge X-Forwarded-For."""
    text = (REPO_ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))

    variables = {match[0] for match in COMPOSE_VARIABLE.findall(code)}
    assert variables
    assert {name for name in variables if not name.startswith(DEV_VARIABLE_PREFIX)} == set()


def test_the_dev_stack_cannot_inherit_production_credentials() -> None:
    """`env_file` is what reaches the app, session secret included."""
    for name, service in _dev_compose()["services"].items():
        assert service["env_file"] == DEV_ENV_FILE, name


def test_the_dev_template_starts_clean_and_runs_over_plain_http() -> None:
    template = _template(".env.dev.example")

    assert template["BM_SESSION_SECRET"] == ""
    assert template["BM_SECURE_COOKIES"] == "false"
    assert template["BM_DEV_FORWARDED_ALLOW_IPS"] != TRUST_EVERY_PEER


@pytest.mark.parametrize("ignore_file", [".gitignore", ".dockerignore"])
@pytest.mark.parametrize("entry", ["/data-dev/", "/secrets-dev/", DEV_ENV_FILE])
def test_dev_state_stays_out_of_git_and_image_layers(ignore_file: str, entry: str) -> None:
    lines = (REPO_ROOT / ignore_file).read_text(encoding="utf-8").splitlines()
    assert entry in lines
