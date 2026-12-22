# What a portable backup archive (raw, oci) leaves out, how the image is
# named, and which settings of a container's manifest.json it takes over.

import os
import stat
from types import SimpleNamespace

import pytest

import _builders as builders
from proot_distro.helpers import rootfs as rootfs_mod
from proot_distro.helpers.docker import fit_path_component, parse_reference
from proot_distro.l2s import is_l2s_store_name
from proot_distro.operation_errors import OperationFailure
from proot_distro.operations import backup_image

_FILE = SimpleNamespace(st_mode=stat.S_IFREG | 0o644)
_LINK = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)
_DIR = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755)


# --- the image's name ------------------------------------------------------

@pytest.mark.parametrize("container, expected", [
    ("ubuntu", "localhost/ubuntu:latest"),
    ("Debian-12", "localhost/debian-12:latest"),
    ("My.Box_1", "localhost/my.box_1:latest"),
    ("a..b", "localhost/a-b:latest"),
    ("a___b", "localhost/a-b:latest"),
    ("box_", "localhost/box:latest"),
])
def test_the_default_name_is_the_containers_made_to_fit(container, expected):
    assert backup_image.default_image_name(container) == expected
    assert parse_reference(expected).registry == "localhost"


@pytest.mark.parametrize("container", [
    "x" * 255, "a" * 244 + "-" * 5 + "b" * 6, "f" * 64,
])
def test_the_default_name_of_any_container_is_a_valid_reference(container):
    parsed = parse_reference(backup_image.default_image_name(container))
    assert (parsed.registry, parsed.tag) == ("localhost", "latest")
    assert parsed.repo.startswith(container[0])


def test_the_default_name_never_is_one_on_docker_hub():
    # Loading it would take over the tag of the real image.
    assert parse_reference("ubuntu").registry == ""
    assert backup_image.image_name("ubuntu") != "ubuntu:latest"


@pytest.mark.parametrize("tag, expected", [
    ("app", "app:latest"),
    ("user/app:2", "user/app:2"),
    ("ghcr.io/user/app:v1", "ghcr.io/user/app:v1"),
])
def test_a_given_tag_is_used_as_written(tag, expected):
    assert backup_image.image_name("box", tag) == expected


@pytest.mark.parametrize("tag", [
    "", "Upper/Case", "a b", "app:", "app@sha256:" + "0" * 64, 5,
])
def test_a_tag_that_is_no_reference_is_refused(tag):
    with pytest.raises(OperationFailure, match="is not valid"):
        backup_image.image_name("box", tag)


def test_fit_path_component_can_come_to_nothing():
    assert fit_path_component("._-") == ""


# --- what is left out ------------------------------------------------------

@pytest.mark.parametrize("name", [
    ".proot.l2s.bash0001", ".proot.l2s.bash0001.0002",
    ".l2s.a b0003", ".l2s.x\ny0001.0001",
])
def test_the_files_behind_a_hard_link_are_left_out(name):
    assert is_l2s_store_name(name)
    assert backup_image.is_left_out(f"usr/bin/{name}", _FILE)
    assert backup_image.is_left_out(f"usr/bin/{name}", _LINK)
    # proot makes files under such a name, never a directory.
    assert not backup_image.is_left_out(f"usr/bin/{name}", _DIR)


@pytest.mark.parametrize("arcname", [
    "usr/share/.l2s.notes", "usr/share/.proot.l2s.", "usr/x.l2s.a0001",
    "etc/profile.d/other.sh", "termux-profile.sh",
    "opt/etc/profile.d/termux-profile.sh",
])
def test_a_file_that_only_looks_alike_is_kept(arcname):
    assert not backup_image.is_left_out(arcname, _FILE)


@pytest.mark.parametrize("name", ["termux-profile.sh", "termux-prefix.sh"])
def test_the_session_snippets_are_left_out(name):
    assert backup_image.is_left_out(f"etc/profile.d/{name}", _FILE)


def test_only_the_id_files_have_their_content_changed():
    for name in ("passwd", "shadow", "group", "gshadow"):
        assert backup_image.content_filter(f"etc/{name}") is not None
        assert backup_image.content_filter(f"etc/{name}-") is not None
        assert backup_image.content_filter(f"opt/etc/{name}") is None
    assert backup_image.content_filter("etc/hosts") is None


# --- the entries `install` adds, taken out again ---------------------------

def test_stripping_undoes_what_install_registered(tmp_path):
    """Held to the real writer, so the two cannot drift apart."""
    before = {
        "passwd": b"root:x:0:0:root:/root:/bin/sh\n",
        "shadow": b"root:*:19000:0:99999:7:::\n",
        "group": b"root:x:0:\nusers:x:100:tester\n",
        "gshadow": b"root:*::\n",
    }
    for name, content in before.items():
        (tmp_path / name).write_bytes(content)
    with builders.dir_fd(str(tmp_path)) as etc_fd:
        rootfs_mod.register_android_ids_at(etc_fd)

    for name, content in before.items():
        after = (tmp_path / name).read_bytes()
        assert b"aid_" in after, name
        assert rootfs_mod.strip_android_ids(name, after) == content


def test_stripping_finds_an_entry_edited_since():
    strip = rootfs_mod.strip_android_ids
    # A user added to one of the groups, `root` taken out of it, and a
    # gshadow made anew out of group by grpconv.
    assert strip("group", b"aid_inet:x:3003:root,aid_me,postgres\n") == b""
    assert strip("group-", b"aid_inet:x:3003:aid_me\n") == b""
    assert strip("gshadow", b"aid_inet:!::root,aid_me\n") == b""
    # The last line of a file that does not end in a newline.
    assert strip("passwd", b"a:x:1:1::/:/bin/sh\n"
                 b"aid_me:x:10:10:Termux:/:/sbin/nologin") == (
                     b"a:x:1:1::/:/bin/sh\n")


@pytest.mark.parametrize("name, line", [
    # Groups an image or the user made: a common way to give a service
    # network access on Android.
    ("group", b"aid_inet:x:3003:\n"),
    ("group", b"aid_inet:x:3003:postgres,www-data\n"),
    ("gshadow", b"aid_inet:!::postgres\n"),
    ("passwd", b"aid_app:x:500:500:An app:/:/bin/sh\n"),
    ("passwd", b"said_me:x:10:10:Termux:/:/sbin/nologin\n"),
    ("shadow", b"aid_app:$6$x$y:20000:0:99999:7:::\n"),
    ("passwd", b"\xff\xfe not a passwd line\r\naid_\n"),
])
def test_stripping_keeps_every_other_line(name, line):
    assert rootfs_mod.strip_android_ids(name, line) == line


# --- the settings ----------------------------------------------------------

_VALID = {
    "Cmd": ["/bin/sh"],
    "Entrypoint": ["/init", "--"],
    "Env": ["PATH=/bin", "EMPTY="],
    "ExposedPorts": {"80/tcp": {}},
    "Healthcheck": {"Test": ["CMD", "true"], "Interval": 5, "Retries": 3},
    "Labels": {"a": "b"},
    "OnBuild": ["RUN true"],
    "Shell": ["/bin/bash", "-c"],
    "StopSignal": "SIGQUIT",
    "User": "app",
    "Volumes": {"/data": {}},
    "WorkingDir": "/srv",
}


def _read(manifest, arch="aarch64"):
    """(config document, warnings) for a container with *manifest*."""
    builders.make_container("box", manifest=manifest, arch=arch)
    from proot_distro.paths import container_rootfs, open_container_pair

    warnings = []
    container_fd, rootfs_fd = open_container_pair("box")
    try:
        settings = backup_image.read_settings(
            container_fd, container_rootfs("box"), rootfs_fd,
            warnings.append,
        )
    finally:
        os.close(rootfs_fd)
        os.close(container_fd)
    layer = {"digest": "sha256:" + "a" * 64, "size": 1,
             "diff_id": "sha256:" + "b" * 64, "media_type": "x/y"}
    manifest, config = settings.documents(layer)
    assert manifest["layers"] == [
        {"mediaType": "x/y", "digest": layer["digest"], "size": 1}
    ]
    assert config["rootfs"]["diff_ids"] == [layer["diff_id"]]
    # One entry for the one layer, as the specification asks.
    assert [h.get("empty_layer", False) for h in config["history"]] == [False]
    return config, warnings


def test_every_setting_is_taken_over():
    config, warnings = _read({
        "arch": "x86_64", "image_config": {"config": dict(_VALID)},
    })
    assert config["config"] == _VALID
    assert warnings == []


def test_what_is_no_setting_is_not():
    config, warnings = _read({
        "arch": "x86_64",
        "image_config": {
            "author": "me", "container": "abc",
            "config": {"Hostname": "host", "Image": "sha256:1", "User": None},
        },
    })
    assert config["config"] == {}
    assert "author" not in config and "container" not in config
    assert warnings == []


@pytest.mark.parametrize("key, value", [
    ("Cmd", "/bin/sh"), ("Entrypoint", [1]), ("Env", {"A": "B"}),
    ("ExposedPorts", ["80/tcp"]), ("Labels", {"a": 1}), ("OnBuild", 5),
    ("Shell", [None]), ("StopSignal", 9), ("User", ["root"]),
    ("Volumes", "/data"), ("WorkingDir", {}), ("Healthcheck", []),
    ("Healthcheck", {"Test": "true"}), ("Healthcheck", {"Retries": True}),
    ("Healthcheck", {"Interval": 1 << 63}),
])
def test_a_setting_of_another_shape_is_left_out_and_named(key, value):
    config, warnings = _read({
        "arch": "x86_64",
        "image_config": {"config": {**_VALID, key: value}},
    })
    assert config["config"] == {
        k: v for k, v in _VALID.items() if k != key
    }
    assert len(warnings) == 1
    assert warnings[0].endswith(f"left out of the image: {key}.")


@pytest.mark.parametrize("manifest, named", [
    ({"image_config": "x"}, "image_config"),
    ({"image_config": {"config": ["x"]}}, "config"),
])
def test_settings_that_are_no_object_are_named(manifest, named):
    config, warnings = _read(manifest)
    assert config["config"] == {}
    assert warnings[0].endswith(f": {named}.")


def test_an_env_entry_no_process_can_be_given_is_dropped():
    config, warnings = _read({"image_config": {"config": {
        "Env": ["A=1", "no-equals-sign", "NUL=\x00", "B=2"],
    }}})
    assert config["config"]["Env"] == ["A=1", "B=2"]
    assert warnings == []


@pytest.mark.parametrize("recorded, docker, variant", [
    ("aarch64", "arm64", None), ("x86_64", "amd64", None),
    ("i686", "386", None), ("arm", "arm", "v7"),
    ("riscv64", "riscv64", None),
])
def test_the_recorded_architecture_is_the_images(recorded, docker, variant):
    config, _warnings = _read({"arch": recorded}, arch="x86_64")
    assert config["architecture"] == docker
    assert config.get("variant") == variant
    assert config["os"] == "linux"


@pytest.mark.parametrize("recorded", [None, 5, "", "sparc", ["arm"]])
def test_an_unknown_architecture_is_read_off_the_programs(recorded):
    config, _warnings = _read({"arch": recorded}, arch="aarch64")
    assert config["architecture"] == "arm64"


@pytest.mark.parametrize("image, variant", [
    ({"architecture": "arm", "variant": "v6"}, "v6"),
    ({"architecture": "arm", "variant": 6}, "v7"),
    ({"architecture": "arm", "variant": "v6\n"}, "v7"),
    ({"architecture": "arm64", "variant": "v8"}, "v7"),
])
def test_the_images_own_variant_is_kept_if_it_is_one(image, variant):
    config, _warnings = _read({"arch": "arm", "image_config": image})
    assert config["variant"] == variant


def test_a_container_without_a_manifest_makes_an_image_without_settings():
    config, warnings = _read(None, arch="aarch64")
    assert config["config"] == {}
    assert config["architecture"] == "arm64"
    assert warnings == []
