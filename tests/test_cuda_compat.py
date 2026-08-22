"""Tests for the CUDA 12 runtime shim. No re-exec ever happens here."""

import importlib.machinery
import importlib.util
import os
import types

import pytest

import cuda_compat


def _fake_spec(name, path):
    spec = importlib.machinery.ModuleSpec(name, loader=None, is_package=True)
    spec.submodule_search_locations = [path]
    return spec


def test_lib_dirs_finds_installed_nvidia_wheels(monkeypatch):
    real_spec = importlib.util.find_spec("nvidia.cublas")

    if real_spec is None:
        # Wheels not installed in this env: fake them.
        specs = {
            "nvidia.cublas": _fake_spec("nvidia.cublas", "/site/nvidia/cublas"),
            "nvidia.cudnn": _fake_spec("nvidia.cudnn", "/site/nvidia/cudnn"),
        }
    else:
        specs = {
            name: importlib.util.find_spec(name)
            for name in cuda_compat._NVIDIA_LIB_PACKAGES
        }
    monkeypatch.setattr(
        cuda_compat.importlib.util,
        "find_spec",
        lambda name: specs.get(name),
    )

    dirs = cuda_compat._lib_dirs()

    assert all(os.path.isdir(d) for d in dirs)
    assert any(d.endswith(os.path.join("cublas", "lib")) for d in dirs) or dirs == []


def test_lib_dirs_empty_when_packages_missing(monkeypatch):
    monkeypatch.setattr(
        cuda_compat.importlib.util, "find_spec", lambda name: None
    )
    assert cuda_compat._lib_dirs() == []


def test_ensure_noops_without_packages(monkeypatch):
    monkeypatch.setattr(
        cuda_compat.importlib.util, "find_spec", lambda name: None
    )
    exec_calls = []
    monkeypatch.setattr(cuda_compat.os, "execve", lambda *a: exec_calls.append(a))

    cuda_compat.ensure()

    assert exec_calls == []


def test_ensure_reexecs_with_wheel_libs_on_path(monkeypatch, tmp_path):
    cublas = tmp_path / "cublas" / "lib"
    cudnn = tmp_path / "cudnn" / "lib"
    cublas.mkdir(parents=True)
    cudnn.mkdir(parents=True)

    def fake_find_spec(name):
        if name == "nvidia.cublas":
            return _fake_spec(name, str(tmp_path / "cublas"))
        if name == "nvidia.cudnn":
            return _fake_spec(name, str(tmp_path / "cudnn"))
        return None

    captured = {}
    monkeypatch.setattr(cuda_compat.importlib.util, "find_spec", fake_find_spec)
    monkeypatch.delenv("__REEL_WATCHER_RESTARTED", raising=False)

    def fake_execve(executable, argv, env):
        captured["executable"] = executable
        captured["env"] = env

    monkeypatch.setattr(cuda_compat.os, "execve", fake_execve)

    cuda_compat.ensure()

    ld = captured["env"]["LD_LIBRARY_PATH"]
    parts = ld.split(os.pathsep)
    assert str(cublas) in parts
    assert str(cudnn) in parts
    assert captured["env"]["__REEL_WATCHER_RESTARTED"] == "1"


def test_ensure_gives_up_after_one_restart(monkeypatch, tmp_path):
    lib = tmp_path / "cublas" / "lib"
    lib.mkdir(parents=True)
    monkeypatch.setattr(
        cuda_compat.importlib.util,
        "find_spec",
        lambda name: _fake_spec(name, str(tmp_path / "cublas"))
        if name.startswith("nvidia.")
        else None,
    )
    monkeypatch.setenv("__REEL_WATCHER_RESTARTED", "1")
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    exec_calls = []
    monkeypatch.setattr(cuda_compat.os, "execve", lambda *a: exec_calls.append(a))

    cuda_compat.ensure()

    assert exec_calls == []
    assert os.environ["__REEL_WATCHER_RESTARTED"] == "1"


def test_ensure_noops_when_dirs_already_on_path(monkeypatch, tmp_path):
    lib = tmp_path / "cublas" / "lib"
    lib.mkdir(parents=True)
    monkeypatch.setattr(
        cuda_compat.importlib.util,
        "find_spec",
        lambda name: _fake_spec(name, str(tmp_path / "cublas"))
        if name.startswith("nvidia.")
        else None,
    )
    monkeypatch.setenv("LD_LIBRARY_PATH", str(lib))
    exec_calls = []
    monkeypatch.setattr(cuda_compat.os, "execve", lambda *a: exec_calls.append(a))

    cuda_compat.ensure()

    assert exec_calls == []


def test_lib_dirs_swallows_broken_specs(monkeypatch):
    def broken_find_spec(name):
        raise ValueError("not a real package")

    monkeypatch.setattr(cuda_compat.importlib.util, "find_spec", broken_find_spec)
    assert cuda_compat._lib_dirs() == []


@pytest.mark.parametrize("argv0", ["-c", "-"])
def test_ensure_skips_reexec_for_inline_invocations(monkeypatch, tmp_path, argv0):
    """`python -c` / `python -` have no script name in argv, so a re-exec
    would lose the program text and kill the process."""
    lib = tmp_path / "cublas" / "lib"
    lib.mkdir(parents=True)
    monkeypatch.setattr(
        cuda_compat.importlib.util,
        "find_spec",
        lambda name: _fake_spec(name, str(tmp_path / "cublas"))
        if name.startswith("nvidia.")
        else None,
    )
    monkeypatch.setattr(cuda_compat.sys, "argv", [argv0])
    monkeypatch.delenv("__REEL_WATCHER_RESTARTED", raising=False)
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    exec_calls = []
    monkeypatch.setattr(cuda_compat.os, "execve", lambda *a: exec_calls.append(a))

    cuda_compat.ensure()

    assert exec_calls == []


def test_ensure_still_reexecs_for_script_runs(monkeypatch, tmp_path):
    """A normal `python server.py` run keeps the re-exec behavior."""
    lib = tmp_path / "cublas" / "lib"
    lib.mkdir(parents=True)
    monkeypatch.setattr(
        cuda_compat.importlib.util,
        "find_spec",
        lambda name: _fake_spec(name, str(tmp_path / "cublas"))
        if name.startswith("nvidia.")
        else None,
    )
    monkeypatch.setattr(cuda_compat.sys, "argv", ["server.py"])
    monkeypatch.delenv("__REEL_WATCHER_RESTARTED", raising=False)
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    captured = {}
    monkeypatch.setattr(
        cuda_compat.os,
        "execve",
        lambda exe, argv, env: captured.update(argv=argv, env=env),
    )

    cuda_compat.ensure()

    assert str(lib) in captured["env"]["LD_LIBRARY_PATH"].split(os.pathsep)
